"""Stdlib LLM compiler: plain-English rules -> validated IR (+ batched party bindings).

Rule-compiler contract:
  * Read an API key from an environment variable (never from CLI args or files).
  * Compile the rules ONCE into an inspectable JSON artifact, not an LLM call per row.
  * Validate model output locally against ``mis.rules_ir.validate_ir`` and run a
    bounded repair loop on schema/semantic errors; lint contradictions afterwards.
  * Bind SAP party masters in ONE batched call only where deterministic lexical
    grounding is unsure; transaction application then needs zero model calls.

Supported providers (auto-detected, overridable via LLM_PROVIDER / LLM_MODEL / LLM_BASE_URL):
  * OpenAI / OpenAI-compatible : OPENAI_API_KEY (+ OPENAI_BASE_URL, OPENAI_MODEL)
  * Anthropic                  : ANTHROPIC_API_KEY (+ ANTHROPIC_MODEL)
  * Google Gemini              : GEMINI_API_KEY or GOOGLE_API_KEY (+ GEMINI_MODEL)
  * Generic                    : LLM_API_KEY or ZENALYST_LLM_API_KEY (+ LLM_PROVIDER)
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from .rules_bind import bind_parties, taxonomy_concepts
from .rules_context import MasterIndex
from .rules_ir import (
    ALLOWED_FIELDS,
    IR_VERSION,
    PROMPT_VERSION,
    RuleIRError,
    analyze_ir,
    sha256_text,
    validate_ir,
)

Transport = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]


class LLMCompilerError(RuntimeError):
    """Sanitised compiler/transport failure (never includes request headers/keys)."""


@dataclass
class LLMConfig:
    provider: str
    api_key: str
    model: str
    base_url: str
    timeout: float = 60.0
    max_retries: int = 2
    temperature: float | None = 0.0

    @property
    def compiler_key(self) -> str:
        return f"llm:{self.provider}:{self.model}"

    def public_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "model": self.model, "base_url": self.base_url}


def detect_llm_config(env: dict[str, str] | None = None) -> LLMConfig | None:
    env = dict(os.environ if env is None else env)
    provider = (env.get("LLM_PROVIDER") or env.get("ZENALYST_LLM_PROVIDER") or "").strip().lower()
    generic_key = env.get("LLM_API_KEY") or env.get("ZENALYST_LLM_API_KEY") or ""
    base_override = env.get("LLM_BASE_URL") or env.get("ZENALYST_LLM_BASE_URL") or ""
    model_override = env.get("LLM_MODEL") or env.get("ZENALYST_LLM_MODEL") or ""
    timeout = float(env.get("LLM_TIMEOUT") or 60)
    retries = int(env.get("LLM_MAX_RETRIES") or 3)
    temp_env = env.get("LLM_TEMPERATURE")
    temperature = float(temp_env) if temp_env not in (None, "") else 0.0

    def pick(prov: str, key: str, default_url: str, default_model: str, env_url: str = "", env_model: str = "") -> LLMConfig | None:
        if not key:
            return None
        return LLMConfig(
            provider=prov, api_key=key.strip(),
            model=(model_override or env_model or default_model).strip(),
            base_url=(base_override or env_url or default_url).strip().rstrip("/"),
            timeout=timeout, max_retries=retries, temperature=temperature,
        )

    if not provider and generic_key and base_override:
        order = ["openai"]  # Generic key + custom base URL conventionally means OpenAI-compatible.
    elif not provider and generic_key:
        order = ["openai", "anthropic", "gemini"]
    else:
        order = [provider] if provider else ["openai", "anthropic", "gemini", "openrouter", "azure_openai"]
    for prov in order:
        if prov in ("openai", "openai_compatible"):
            cfg = pick("openai", generic_key or env.get("OPENAI_API_KEY", ""),
                       "https://api.openai.com/v1", "gpt-4.1-mini",
                       env.get("OPENAI_BASE_URL", ""), env.get("OPENAI_MODEL", ""))
        elif prov == "openrouter":
            cfg = pick("openai", generic_key or env.get("OPENROUTER_API_KEY", ""),
                       "https://openrouter.ai/api/v1", "openai/gpt-4.1-mini",
                       env.get("OPENROUTER_BASE_URL", ""), env.get("OPENAI_MODEL", ""))
        elif prov == "azure_openai":
            cfg = pick("openai", generic_key or env.get("AZURE_OPENAI_API_KEY", "") or env.get("OPENAI_API_KEY", ""),
                       env.get("AZURE_OPENAI_ENDPOINT", "https://api.openai.com/v1"), "gpt-4.1-mini",
                       env.get("OPENAI_BASE_URL", ""), env.get("AZURE_OPENAI_DEPLOYMENT", "") or env.get("OPENAI_MODEL", ""))
        elif prov == "anthropic":
            cfg = pick("anthropic", generic_key or env.get("ANTHROPIC_API_KEY", ""),
                       "https://api.anthropic.com/v1", "claude-sonnet-4-5",
                       env.get("ANTHROPIC_BASE_URL", ""), env.get("ANTHROPIC_MODEL", ""))
        elif prov in ("gemini", "google"):
            cfg = pick("gemini", generic_key or env.get("GEMINI_API_KEY", "") or env.get("GOOGLE_API_KEY", "")
                       or env.get("GOOGLE_GENAI_API_KEY", ""),
                       "https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-flash",
                       env.get("GEMINI_BASE_URL", ""), env.get("GEMINI_MODEL", "") or env.get("GOOGLE_GEMINI_MODEL", ""))
        else:
            raise LLMCompilerError(f"Unsupported LLM_PROVIDER={prov!r} (use openai, anthropic or gemini)")
        if cfg:
            if re.match(r"^(?:o[134](?:-|$)|gpt-5)", cfg.model, re.I) and temp_env in (None, ""):
                # Reasoning models reject non-default sampling temperature.
                cfg.temperature = None
            return cfg
    return None


def detect_all_llm_configs(env: dict[str, str] | None = None) -> list[LLMConfig]:
    """All configured providers in priority order (for multi-key harness failover)."""
    env = dict(os.environ if env is None else env)
    if (env.get("LLM_PROVIDER") or env.get("ZENALYST_LLM_PROVIDER") or "").strip() or (
        (env.get("LLM_API_KEY") or env.get("ZENALYST_LLM_API_KEY"))
        and (env.get("LLM_BASE_URL") or env.get("ZENALYST_LLM_BASE_URL"))
    ):
        cfg = detect_llm_config(env)
        return [cfg] if cfg else []
    out: list[LLMConfig] = []
    seen: set[tuple[str, str]] = set()
    order = ["openai", "anthropic", "gemini"] if (env.get("LLM_API_KEY") or env.get("ZENALYST_LLM_API_KEY")) else [
        "openai", "anthropic", "gemini", "openrouter", "azure_openai"
    ]
    for prov in order:
        cfg = detect_llm_config({**env, "LLM_PROVIDER": prov})
        if cfg and (cfg.provider, cfg.base_url) not in seen:
            seen.add((cfg.provider, cfg.base_url))
            out.append(cfg)
    return out


def default_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except OSError:
            pass
        ra = None
        try:
            raw_ra = exc.headers.get("Retry-After") if exc.headers else None
            ra = min(10.0, max(0.0, float(raw_ra))) if raw_ra else None
        except (TypeError, ValueError):
            ra = None
        raise _HTTPStatusError(exc.code, f"HTTP {exc.code}: {detail}", ra) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LLMCompilerError(f"LLM endpoint unreachable ({type(exc).__name__})") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMCompilerError("LLM endpoint returned non-JSON response") from exc


class _HTTPStatusError(LLMCompilerError):
    def __init__(self, status: int, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _extract_json(text: str) -> dict[str, Any]:
    s = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S)
    if fence:
        s = fence.group(1)
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        start, end = s.find("{"), s.rfind("}")
        if start < 0 or end <= start:
            raise LLMCompilerError("Model response did not contain a JSON object")
        try:
            obj = json.loads(s[start:end + 1])
        except json.JSONDecodeError as exc:
            raise LLMCompilerError(f"Model response JSON parse failed at char {exc.pos}") from exc
    if not isinstance(obj, dict):
        raise LLMCompilerError("Model JSON root must be an object")
    return obj


def build_compiler_system_prompt() -> str:
    fields_doc = ", ".join(f"{k}:{'/'.join(t.__name__ for t in v) if isinstance(v, tuple) else v.__name__}"
                           for k, v in sorted(ALLOWED_FIELDS.items()))
    return f"""You compile finance data rules written in plain English into a deterministic JSON rule IR (version {IR_VERSION}).
Return ONLY one JSON object matching the contract below. Do not output code, prose or markdown fences.

HARD RULES
1. Ground every category label, flag name, amount threshold, separator and reference format in the supplied rules text.
   Copy output labels with their exact spelling and case. Never invent categories or thresholds.
2. Compile meaning, not sample data: never hard-code specific SAP party IDs, document numbers or vendor names from examples.
3. Preserve rupee thresholds as integer paise (1 rupee = 100 paise; 1 lakh = 100,000; 1 crore = 10,000,000).
   "X or more" / "at least" -> gte; "more than"/"above" -> gt; "below"/"less than" -> lt; "up to"/"at most" -> lte.
4. Category rules are an ORDERED first-match decision list: put specific SAP/customer rules first, then vendor
   party_category, then non-party flows. Guard non-party flow rules with has_party=false; when using internal_kind
   plus a text fallback, guard the text fallback with internal_kind empty so incidental words cannot hijack a classified flow.
5. If any rule is ambiguous, contradicts another rule, or requests something this IR cannot express deterministically,
   record it in diagnostics (severity 'error' or 'review', code, message, rule_refs) rather than guessing.

EXPRESSION AST (no other operators)
- {{"op":"true"}}
- {{"op":"and"|"or","args":[<expr>,...]}} ; {{"op":"not","args":[<expr>]}}
- {{"op":"eq"|"ne","field":F,"value":scalar}}
- {{"op":"in"|"not_in","field":F,"value":[scalar,...]}}
- {{"op":"gte"|"gt"|"lte"|"lt","field":NUMERIC_F,"value":number}}
- {{"op":"truthy"|"empty","field":F}}
- {{"op":"contains_any"|"contains_all"|"not_contains_any"|"prefix"|"suffix","field":STRING_F,"value":[string,...]}}
- {{"op":"regex","field":STRING_F,"value":"pattern"}}
- {{"op":"month_in","field":"txn_month","value":["YYYY-MM",...]}}

ALLOWED FIELDS & DOMAINS
{fields_doc}
- doc_type: "Sales" or "Purchase" on sap; "" on tally/bank.
- voucher_type: "Receipt", "Payment" or "Journal" on tally; "" on sap/bank.
- raw_side: book column side: tally "debit" (money in) / "credit" (money out); bank "credit" (money in) / "debit" (money out); "" on sap.
- party_kind: "customer", "vendor" or ""; has_party: true only when a SAP party is resolved (party_id != "").
- party_category: exact bound party_taxonomy label, or "" when unbound/needs review.
- internal_kind: input-wording evidence only: "bank_charges", "interest", "salaries", "gst", "tds", "pf_esi", "rent", "loan_emi", or "".
- tds_rate: learned decimal string (e.g. "0.02", "0.001") or ""; weekday: Monday=0..Sunday=6; day: 1..31.
- reference / reference_count / has_reference: refreshed AFTER reference standardisation, before flags.
- String eq/ne/in/not_in compare case-insensitively; contains_* match case-insensitive word-boundary phrases;
  regex uses case-insensitive re.search; in/not_in always take a non-empty list "value".

EVALUATION ORDER (per record)
1) txn_date from sources.<src>.date_field (updates txn_month, weekday, day, year)
2) direction: first matching sources.<src>.direction rule sets "in" or "out" (use doc_type/voucher_type/raw_side, never direction itself)
3) amount: abs(sources.<src>.amount.field) -> positive paise in amount_paise
4) party_id: resolved SAP ID, blanked for non-party rows when party.blank_for_internal is true
5) category: first matching category_rules item; "set_from":"party_category" copies the bound taxonomy label (may be "" if unbound)
6) reference: text-mentioned bill numbers grounded against SAP bills (validate="same_party_sap" or "any_sap") and rendered with formats
7) flags: EVERY matching flag_rules item fires; flag names are sorted alphabetically and joined with flag_separator

IR SHAPE
{{
  "ir_version": "{IR_VERSION}",
  "sources": {{
    "sap":   {{"date_field":"posting_date|due_date|txn_date","direction":[{{"id":"...","when":<expr>,"set":"in|out","rule_ref":"2","quote":"exact sentence"}}],"amount":{{"field":"gross_paise|net_paise|gst_paise|amount_paise","abs":true}}}},
    "tally": {{"date_field":"txn_date","direction":[...],"amount":{{"field":"amount_paise","abs":true}}}},
    "bank":  {{"date_field":"txn_date|value_date","direction":[...],"amount":{{"field":"amount_paise","abs":true}}}}
  }},
  "party": {{"mode":"sap_master","blank_for_internal":true,"rule_ref":"4"}},
  "party_taxonomy": [{{"id":"...","label":"exact vendor category","applies_to":"vendor","terms":["term",...],"exclude_terms":[],"description":"rule text","rule_ref":"5","quote":"..."}}],
  "category_rules": [{{"id":"...","when":<expr>,"set":"Exact Label","rule_ref":"5","quote":"..."}},
                     {{"id":"...","when":<expr>,"set_from":"party_category","rule_ref":"5","quote":"..."}}],
  "reference": {{"enabled":true,"validate":"same_party_sap|any_sap|none","allow_bare_numbers":true,"allow_continuation":true,
                 "sort":true,"separator":";",
                 "formats":{{"customer":{{"template":"PREFIX-{{number}} e.g. INV-{{number}}","example":"...","rule_ref":"6"}},
                             "vendor":{{"template":"e.g. {{prefix}}/{{number}}/{{fy}} or {{prefix}}-{{number}}","default_fy":null,"example":"...","rule_ref":"6"}}}}}},
  "flag_rules": [{{"id":"...","flag":"exact_flag","when":<expr>,"rule_ref":"7","quote":"..."}}],
  "flag_separator": ";",
  "diagnostics": []
}}
Reference templates may use {{prefix}}, {{number}}, {{fy}}, {{doc_no}}, {{raw}} and MUST contain {{number}}, {{doc_no}} or {{raw}}.
Optional reference keys: "disabled_scopes" (subset of ["customer","vendor","default","sap","tally","bank"]) and "max_items" (positive int).
When rules add conditional categories (e.g. by amount, month or direction), insert them BEFORE broader party_category or source fallbacks.
Omit rules_sha256 and compiler: the host fills them deterministically."""


def build_repair_prompt(rules_text: str, bad_ir: dict | None, errors: list[str], raw_error: str = "") -> str:
    return (
        "Your previous compiled IR failed local validation. Fix ALL errors below and return the complete corrected IR JSON only.\n\n"
        f"Parse error: {raw_error or 'none'}\n"
        "Validation errors:\n- " + "\n- ".join(errors[:30]) + "\n\n"
        "Previous output:\n" + json.dumps(bad_ir or {}, ensure_ascii=False)[:24000]
        + "\n\nOriginal rules:\n" + rules_text[:24000]
    )


def _call_chat(cfg: LLMConfig, system: str, user: str, transport: Transport, *, tool_mode: bool = False) -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(cfg.max_retries + 1):
        try:
            if cfg.provider == "openai":
                url = cfg.base_url if cfg.base_url.endswith("/chat/completions") else cfg.base_url + "/chat/completions"
                headers = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"}
                payload: dict[str, Any] = {
                    "model": cfg.model,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    "response_format": {"type": "json_object"},
                }
                if cfg.temperature is not None:
                    payload["temperature"] = cfg.temperature
                resp = transport(url, headers, payload, cfg.timeout)
                text = resp["choices"][0]["message"]["content"]
                if not isinstance(text, str):
                    text = json.dumps(text)
                return _extract_json(text)
            if cfg.provider == "anthropic":
                url = cfg.base_url if cfg.base_url.endswith("/messages") else cfg.base_url + "/messages"
                headers = {
                    "Content-Type": "application/json", "x-api-key": cfg.api_key,
                    "anthropic-version": "2023-06-01",
                }
                payload = {
                    "model": cfg.model, "max_tokens": 8192,
                    "system": system,
                    "messages": [{"role": "user", "content": user}],
                }
                if cfg.temperature is not None:
                    payload["temperature"] = cfg.temperature
                if tool_mode:
                    payload["tools"] = [{
                        "name": "emit_json",
                        "description": "Emit the compiled rule artifact as a single JSON object.",
                        "input_schema": {"type": "object"},
                    }]
                    payload["tool_choice"] = {"type": "tool", "name": "emit_json"}
                resp = transport(url, headers, payload, cfg.timeout)
                blocks = resp.get("content") or []
                for b in blocks:
                    if b.get("type") == "tool_use" and isinstance(b.get("input"), dict) and b["input"]:
                        return b["input"]
                text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
                return _extract_json(text)
            if cfg.provider == "gemini":
                url = f"{cfg.base_url}/models/{cfg.model}:generateContent"
                headers = {"Content-Type": "application/json", "x-goog-api-key": cfg.api_key}
                gen_cfg: dict[str, Any] = {"responseMimeType": "application/json"}
                if cfg.temperature is not None:
                    gen_cfg["temperature"] = cfg.temperature
                payload = {
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": gen_cfg,
                }
                resp = transport(url, headers, payload, cfg.timeout)
                parts = ((resp.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts)
                return _extract_json(text)
            raise LLMCompilerError(f"Unknown provider {cfg.provider!r}")
        except _HTTPStatusError as exc:
            last_exc = exc
            retryable = exc.status in (408, 409, 429) or exc.status >= 500
            if not retryable or attempt >= cfg.max_retries:
                reason = re.sub(r"\s+", " ", redact(str(exc), cfg)).strip()
                reason = re.sub(r"""(?i)(bearer\s+|x-api-key["']?\s*[:=]\s*["']?)[^\s,"']+""", r"\1***", reason)
                reason = re.sub(r"\b(sk-[A-Za-z0-9_-]{8,}|sk-ant-[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{8,})\b",
                                "***REDACTED***", reason)
                if len(reason) > 220:
                    reason = reason[:217] + "..."
                raise LLMCompilerError(f"{cfg.provider} API rejected request: {reason or f'HTTP {exc.status}'}") from exc
        except LLMCompilerError as exc:
            # JSON extraction errors are not retried at HTTP layer; repair loop handles them.
            raise
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMCompilerError(f"Unexpected {cfg.provider} response shape ({type(exc).__name__})") from exc
        if attempt < cfg.max_retries:
            delay = last_exc.retry_after if isinstance(last_exc, _HTTPStatusError) and last_exc.retry_after else min(4.0, 0.5 * (2 ** attempt))
            time.sleep(delay)
    raise LLMCompilerError(f"{cfg.provider} request failed after retries: {last_exc}")


def normalize_ir(cand: dict[str, Any]) -> dict[str, Any]:
    """Harmless type normalisation (null optional lists, integral floats) before strict validation."""
    for k in ("party_taxonomy", "flag_rules", "diagnostics"):
        if cand.get(k) is None:
            cand[k] = []
    for t in cand.get("party_taxonomy") or []:
        if isinstance(t, dict):
            for k in ("terms", "exclude_terms", "service_heads", "goods_heads"):
                if t.get(k) is None:
                    t[k] = []

    def coerce(x: Any, ftype: Any) -> Any:
        if ftype is int:
            if isinstance(x, float) and x.is_integer():
                return int(x)
            if isinstance(x, str) and re.fullmatch(r"[+-]?\d+(?:\.0+)?", x.strip()):
                return int(Decimal(x.strip()))
        elif ftype is bool and isinstance(x, str) and x.strip().lower() in ("true", "false"):
            return x.strip().lower() == "true"
        return x

    def walk(e: Any) -> None:
        if isinstance(e, dict):
            ftype = ALLOWED_FIELDS.get(e.get("field"))
            v = e.get("value")
            if isinstance(v, list):
                e["value"] = [coerce(x, ftype) for x in v]
            else:
                e["value"] = coerce(v, ftype)
            for sub in e.get("args") or []:
                walk(sub)

    for sp in (cand.get("sources") or {}).values():
        if isinstance(sp, dict):
            for r in sp.get("direction") or []:
                if isinstance(r, dict):
                    walk(r.get("when"))
    for r in (cand.get("category_rules") or []) + (cand.get("flag_rules") or []):
        if isinstance(r, dict):
            walk(r.get("when"))
    return cand


def redact(text: str, cfg: LLMConfig | None = None) -> str:
    out = text or ""
    secrets = [cfg.api_key] if cfg else []
    secrets += [os.environ.get(k, "") for k in (
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
        "LLM_API_KEY", "ZENALYST_LLM_API_KEY", "OPENROUTER_API_KEY", "AZURE_OPENAI_API_KEY", "GOOGLE_GENAI_API_KEY",
    )]
    for sec in secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "***REDACTED***")
    return out


def _needs_master_llm(taxonomy: list[dict], master: MasterIndex, bindings: dict[str, dict]) -> list[dict]:
    if not taxonomy:
        return []
    non_lexical = any(not taxonomy_concepts(t) for t in taxonomy)
    out = []
    for pid, party in sorted(master.parties.items()):
        if not any(t.get("applies_to", "vendor") in ("any", party["kind"]) for t in taxonomy):
            continue
        b = bindings.get(pid) or {}
        if non_lexical or b.get("needs_review") or b.get("method") in ("unresolved", "not_applicable"):
            out.append(party)
    return out


def bind_masters_with_llm(
    cfg: LLMConfig,
    rules_text: str,
    taxonomy: list[dict],
    parties: list[dict],
    transport: Transport,
) -> tuple[dict[str, dict], int]:
    """ONE batched call for all parties needing semantic binding (never per-row)."""
    if not parties:
        return {}, 0
    tax_view = [
        {"id": t.get("id"), "label": t["label"], "applies_to": t.get("applies_to", "vendor"),
         "terms": t.get("terms") or [], "description": t.get("description") or t.get("quote") or ""}
        for t in taxonomy
    ]
    system = (
        "You classify SAP customer/vendor master names into the EXACT labels of a rule-defined party taxonomy. "
        "Return ONLY JSON: {\"bindings\":[{\"party_id\":\"...\",\"label\":\"exact label or empty if genuinely ambiguous\","
        "\"confidence\":0.0-1.0,\"needs_review\":false,\"rationale\":\"short evidence\"}],\"diagnostics\":[]}. "
        "Never invent labels. If a name fits two labels or the rules contradict, set needs_review=true and explain."
    )
    user = json.dumps({
        "taxonomy": tax_view,
        "parties": parties,
        "rules_excerpt": rules_text[:8000],
    }, ensure_ascii=False)
    obj = _call_chat(cfg, system, user, transport, tool_mode=True)
    out: dict[str, dict] = {}
    for item in obj.get("bindings") or []:
        if isinstance(item, dict) and isinstance(item.get("party_id"), str):
            out[item["party_id"]] = {
                "label": str(item.get("label") or ""),
                "confidence": max(0.0, min(1.0, float(item.get("confidence") or 0.0))),
                "needs_review": bool(item.get("needs_review")),
                "rationale": str(item.get("rationale") or "")[:300],
            }
    return out, 1


def compile_with_llm(
    rules_text: str,
    master: MasterIndex,
    cfg: LLMConfig,
    *,
    transport: Transport | None = None,
    max_repairs: int = 2,
    compiled_at: str | None = None,
) -> tuple[dict, dict[str, dict], dict[str, Any]]:
    """Compile rules -> validated IR + party bindings + telemetry {llm_calls, repairs}."""
    transport = transport or default_transport
    normalized = rules_text.replace("\r\n", "\n")
    rhash = sha256_text(normalized)
    system = build_compiler_system_prompt()
    user = (
        "Compile the following rules document into IR JSON.\n"
        f"Input master summary: {len(master.parties)} SAP parties; rules SHA-256={rhash}.\n\n"
        "<rules>\n" + normalized + "\n</rules>"
    )

    calls = 0
    repairs = 0
    ir: dict[str, Any] | None = None
    errors: list[str] = []
    raw_err = ""
    for attempt in range(max_repairs + 1):
        prompt = user if attempt == 0 else build_repair_prompt(normalized, ir, errors, raw_err)
        calls += 1
        try:
            cand = _call_chat(cfg, system, prompt, transport, tool_mode=True)
            raw_err = ""
        except LLMCompilerError as exc:
            if "JSON" in str(exc) and attempt < max_repairs:
                repairs += 1
                raw_err = str(exc)
                errors = ["Response was not a single valid JSON object"]
                continue
            raise
        # Host owns identity fields; model cannot spoof them.
        cand = normalize_ir(cand)
        cand["ir_version"] = IR_VERSION
        cand["rules_sha256"] = rhash
        cand.pop("compiler", None)
        errors = validate_ir(cand, require_hash=True)
        if not errors:
            ir = cand
            break
        ir = cand
        if attempt < max_repairs:
            repairs += 1
    if ir is None or errors:
        raise RuleIRError("LLM IR failed validation after repairs: " + "; ".join(errors[:8]))

    ir["compiler"] = {
        "mode": cfg.compiler_key,
        "model": cfg.model,
        "provider": cfg.provider,
        "prompt_version": PROMPT_VERSION,
        "compiled_at": compiled_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "cached": False,
        "temperature": cfg.temperature,
        "deterministic_apply": True,
    }
    ir["diagnostics"] = analyze_ir(ir)

    # Deterministic lexical binding first; one batched master call only if needed.
    bindings, bdiags = bind_parties(ir.get("party_taxonomy") or [], master)
    todo = _needs_master_llm(ir.get("party_taxonomy") or [], master, bindings)
    master_calls = 0
    if todo:
        llm_binds, master_calls = bind_masters_with_llm(cfg, normalized, ir.get("party_taxonomy") or [], todo, transport)
        calls += master_calls
        bindings, bdiags = bind_parties(ir.get("party_taxonomy") or [], master, llm_binds)
    ir["diagnostics"] = analyze_ir(ir) + [d for d in bdiags if d not in ir["diagnostics"]]

    telemetry = {
        "llm_calls": calls,
        "repairs": repairs,
        "master_batch_calls": master_calls,
        "master_parties_sent": len(todo),
        "provider": cfg.provider,
        "model": cfg.model,
    }
    return ir, bindings, telemetry
