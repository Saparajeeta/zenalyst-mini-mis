"""Versioned, inspectable intermediate representation (IR) for natural-language rules.

Design rule: an LLM (or the offline structured compiler) translates a
rules document ONCE into this small declarative JSON IR. Applying the IR to any
number of transaction rows is 100% deterministic Python -- no ``eval``, no network,
no per-row model calls. Every emitted value carries ``rule_ref`` + ``quote`` lineage.

Nothing in this module names sample categories, thresholds, reference formats or
flags; those live only in the compiled IR derived from the supplied rules file.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .common import DataError

IR_VERSION = "1.0"
PROMPT_VERSION = "rules-compiler-2026-12-2"
STANDARD_COLUMNS = [
    "source", "source_id", "txn_date", "party_id", "direction",
    "amount", "category", "reference", "flags",
]

SOURCE_ORDER = {"sap": 0, "tally": 1, "bank": 2}

ALLOWED_FIELDS: dict[str, type | tuple[type, ...]] = {
    "source": str,
    "source_id": str,
    "doc_type": str,
    "voucher_type": str,
    "raw_side": str,
    "direction": str,
    "eff_direction": str,
    "amount_paise": int,
    "gross_paise": int,
    "net_paise": int,
    "gst_paise": int,
    "has_party": bool,
    "party_id": str,
    "party_kind": str,
    "party_name": str,
    "party_category": str,
    "party_needs_review": bool,
    "category": str,
    "posting_month": str,
    "internal_kind": str,
    "is_internal": bool,
    "text": str,
    "narration": str,
    "description": str,
    "ledger": str,
    "ref_no": str,
    "raw_reference": str,
    "reference": str,
    "reference_count": int,
    "has_reference": bool,
    "is_cheque": bool,
    "cheque_no": str,
    "is_part_payment": bool,
    "is_duplicate": bool,
    "has_amount_mismatch": bool,
    "tds_rate": str,
    "txn_date": str,
    "txn_month": str,
    "weekday": int,
    "day": int,
    "year": int,
    "clearing_lag_days": (int, type(None)),
    "linked_voucher_count": int,
    "linked_bank_count": int,
    "linked_invoice_count": int,
}

AMOUNT_FIELDS = {"gross_paise", "net_paise", "gst_paise", "amount_paise"}
DATE_FIELDS = {"txn_date", "posting_date", "value_date", "due_date"}
TEMPLATE_VARS = {"prefix", "number", "fy", "doc_no", "raw"}

COMPARE_OPS = {"eq", "ne", "in", "not_in", "gte", "gt", "lte", "lt"}
TEXT_OPS = {"contains_any", "contains_all", "not_contains_any", "regex", "prefix", "suffix"}
UNARY_FIELD_OPS = {"truthy", "empty"}


class RuleIRError(DataError):
    """Raised when a compiled rule document violates the IR contract."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def diag(severity: str, code: str, message: str, rule_refs: list[str] | None = None) -> dict:
    assert severity in ("error", "review", "warning", "info")
    return {
        "severity": severity,
        "code": code,
        "message": message,
        "rule_refs": sorted(set(rule_refs or [])),
    }


def ir_used_fields(ir: dict) -> set[str]:
    """Fields whose values can affect any rule decision (drives incremental fingerprints)."""
    used: set[str] = {"source", "source_id", "party_id", "party_kind"}
    for src, sp in (ir.get("sources") or {}).items():
        df = sp.get("date_field")
        if df in ("posting_date", "due_date", "value_date"):
            used.add({"posting_date": "_posting_date", "due_date": "_due_date", "value_date": "_value_date"}[df])
        used.add("txn_date")
        af = (sp.get("amount") or {}).get("field")
        if af:
            used.add(af)
        for r in sp.get("direction") or []:
            used |= _expr_fields(r.get("when"))
    for r in (ir.get("category_rules") or []) + (ir.get("flag_rules") or []):
        used |= _expr_fields(r.get("when"))
    if (ir.get("reference") or {}).get("enabled", True):
        used.add("_reference_grounding")
    return used


def _expr_fields(expr: Any) -> set[str]:
    if not isinstance(expr, dict):
        return set()
    out = {expr["field"]} if isinstance(expr.get("field"), str) else set()
    for sub in expr.get("args") or []:
        out |= _expr_fields(sub)
    return out


def validate_expr(expr: Any, where: str, errors: list[str]) -> None:
    if not isinstance(expr, dict) or not isinstance(expr.get("op"), str):
        errors.append(f"{where}: expression must be an object with an 'op'")
        return
    op = expr["op"]
    if op in ("and", "or"):
        args = expr.get("args")
        if not isinstance(args, list) or not args:
            errors.append(f"{where}: '{op}' needs a non-empty 'args' list")
            return
        for i, sub in enumerate(args):
            validate_expr(sub, f"{where}.{op}[{i}]", errors)
        return
    if op == "not":
        args = expr.get("args")
        if not isinstance(args, list) or len(args) != 1:
            errors.append(f"{where}: 'not' needs exactly one arg")
            return
        validate_expr(args[0], f"{where}.not", errors)
        return
    if op == "true":
        return

    field = expr.get("field")
    if field not in ALLOWED_FIELDS:
        errors.append(f"{where}: unknown field {field!r} (allowed: {sorted(ALLOWED_FIELDS)})")
        return
    ftype = ALLOWED_FIELDS[field]
    val = expr.get("value")
    if op in UNARY_FIELD_OPS:
        return
    if op in COMPARE_OPS:
        if op in ("in", "not_in"):
            if not isinstance(val, list) or not val:
                errors.append(f"{where}: '{op}' needs a non-empty list 'value'")
            else:
                for item in val:
                    if ftype is int and (isinstance(item, bool) or not isinstance(item, int)):
                        errors.append(f"{where}: field {field!r} requires integer list items, got {item!r}")
                        break
                    if ftype is bool and not isinstance(item, bool):
                        errors.append(f"{where}: field {field!r} requires boolean list items, got {item!r}")
                        break
                    if ftype is str and not isinstance(item, str):
                        errors.append(f"{where}: field {field!r} requires string list items, got {item!r}")
                        break
        elif op in ("gte", "gt", "lte", "lt"):
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                errors.append(f"{where}: '{op}' needs a numeric 'value'")
            elif field not in ("amount_paise", "gross_paise", "net_paise", "gst_paise",
                               "reference_count", "weekday", "day", "year", "clearing_lag_days",
                               "linked_voucher_count", "linked_bank_count", "linked_invoice_count"):
                errors.append(f"{where}: '{op}' is not valid on non-numeric field {field!r}")
        else:  # eq / ne
            if val is None and field != "clearing_lag_days":
                errors.append(f"{where}: null comparison only allowed for clearing_lag_days")
            elif val is not None:
                if ftype is int and (isinstance(val, bool) or not isinstance(val, int)):
                    errors.append(f"{where}: field {field!r} requires integer value, got {val!r}")
                elif ftype is bool and not isinstance(val, bool):
                    errors.append(f"{where}: field {field!r} requires boolean value, got {val!r}")
                elif ftype is str and not isinstance(val, str):
                    errors.append(f"{where}: field {field!r} requires string value, got {val!r}")
        return
    if op in TEXT_OPS:
        if ftype is not str:
            errors.append(f"{where}: text op '{op}' needs a string field, {field!r} is not")
        if op == "regex":
            if not isinstance(val, str):
                errors.append(f"{where}: regex needs a string 'value'")
            else:
                try:
                    re.compile(val, re.I)
                except re.error as exc:
                    errors.append(f"{where}: invalid regex {val!r}: {exc}")
        else:
            if not isinstance(val, list) or not val or not all(isinstance(x, str) and x for x in val):
                errors.append(f"{where}: '{op}' needs a non-empty list of non-empty strings")
        return
    if op == "month_in":
        if field not in ("txn_month", "posting_month") and field != "txn_date":
            errors.append(f"{where}: month_in requires txn_month or txn_date")
        if not isinstance(val, list) or not all(isinstance(m, str) and re.fullmatch(r"\d{4}-\d{2}", m) for m in val):
            errors.append(f"{where}: month_in needs YYYY-MM strings")
        return
    errors.append(f"{where}: unsupported op {op!r}")


def _canon_expr_values(expr: Any) -> Any:
    if not isinstance(expr, dict):
        return expr
    out = dict(expr)
    if isinstance(out.get("args"), list):
        out["args"] = [_canon_expr_values(x) for x in out["args"]]
    if ALLOWED_FIELDS.get(out.get("field")) is str:
        v = out.get("value")
        if isinstance(v, str):
            out["value"] = v.lower()
        elif isinstance(v, list) and out.get("op") in ("in", "not_in"):
            out["value"] = sorted(x.lower() if isinstance(x, str) else x for x in v)
    return out


def _norm_expr(expr: Any) -> str:
    return canonical_json(_canon_expr_values(expr))


def _contradicts(a: Any, b: Any) -> str | None:
    """Detect direct contradictions between two predicates on the same field."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return None
    a, b = _canon_expr_values(a), _canon_expr_values(b)
    if a.get("op") in ("eq", "in") and b.get("op") in ("eq", "in") and a.get("field") == b.get("field"):
        va = {a["value"]} if a["op"] == "eq" else set(a.get("value") or [])
        vb = {b["value"]} if b["op"] == "eq" else set(b.get("value") or [])
        if va.isdisjoint(vb):
            return f"{a.get('field')} cannot be both {sorted(va)} and {sorted(vb)}"
    return None


def validate_ir(ir: dict, *, require_hash: bool = False) -> list[str]:
    """Return structural errors (empty list == valid). Never raises on model output."""
    errors: list[str] = []
    if not isinstance(ir, dict):
        return ["IR root must be a JSON object"]
    if ir.get("ir_version") != IR_VERSION:
        errors.append(f"ir_version must be {IR_VERSION!r}, got {ir.get('ir_version')!r}")
    if require_hash and not re.fullmatch(r"[0-9a-f]{64}", str(ir.get("rules_sha256") or "")):
        errors.append("rules_sha256 must be a 64-char lowercase hex digest")

    sources = ir.get("sources")
    if not isinstance(sources, dict):
        errors.append("'sources' must be an object with sap, tally, bank")
        sources = {}
    for src in ("sap", "tally", "bank"):
        spec = sources.get(src)
        if not isinstance(spec, dict):
            errors.append(f"sources.{src} missing")
            continue
        if spec.get("date_field") not in DATE_FIELDS:
            errors.append(f"sources.{src}.date_field must be one of {sorted(DATE_FIELDS)}")
        dirs = spec.get("direction")
        if not isinstance(dirs, list) or not dirs:
            errors.append(f"sources.{src}.direction must be a non-empty decision list")
        else:
            seen: dict[str, str] = {}
            for i, rule in enumerate(dirs):
                w = f"sources.{src}.direction[{i}]"
                if not isinstance(rule, dict) or rule.get("set") not in ("in", "out"):
                    errors.append(f"{w}: needs set 'in' or 'out'")
                    continue
                validate_expr(rule.get("when"), w, errors)
                key = _norm_expr(rule.get("when"))
                if key in seen and seen[key] != rule["set"]:
                    errors.append(f"{w}: identical condition mapped to both '{seen[key]}' and '{rule['set']}'")
                seen[key] = rule["set"]
        amt = spec.get("amount")
        if not isinstance(amt, dict) or amt.get("field") not in AMOUNT_FIELDS:
            errors.append(f"sources.{src}.amount.field must be one of {sorted(AMOUNT_FIELDS)}")
        elif amt.get("abs") is not True:
            errors.append(f"sources.{src}.amount.abs must be true (amounts are stored positive)")

    tax = ir.get("party_taxonomy", [])
    if not isinstance(tax, list):
        errors.append("party_taxonomy must be a list")
        tax = []
    for i, t in enumerate(tax):
        w = f"party_taxonomy[{i}]"
        if not isinstance(t, dict) or not isinstance(t.get("label"), str) or not t.get("label").strip():
            errors.append(f"{w}: needs non-empty 'label'")
        if t.get("applies_to", "vendor") not in ("vendor", "customer", "any"):
            errors.append(f"{w}: applies_to must be vendor/customer/any")
        for k in ("terms", "exclude_terms", "service_heads", "goods_heads"):
            if k in t and (not isinstance(t[k], list) or not all(isinstance(x, str) for x in t[k])):
                errors.append(f"{w}.{k} must be a list of strings")

    cats = ir.get("category_rules")
    if not isinstance(cats, list) or not cats:
        errors.append("category_rules must be a non-empty decision list")
        cats = []
    for i, rule in enumerate(cats):
        w = f"category_rules[{i}]"
        if not isinstance(rule, dict):
            errors.append(f"{w}: must be an object")
            continue
        if not isinstance(rule.get("id"), str) or not rule["id"]:
            errors.append(f"{w}: missing id")
        has_set = isinstance(rule.get("set"), str) and bool(rule["set"].strip())
        has_from = rule.get("set_from") == "party_category"
        if has_set == has_from:
            errors.append(f"{w}: provide exactly one of non-empty 'set' or set_from='party_category'")
        validate_expr(rule.get("when"), w, errors)

    ref = ir.get("reference")
    if not isinstance(ref, dict):
        errors.append("reference spec missing")
    else:
        if ref.get("validate", "same_party_sap") not in ("same_party_sap", "any_sap", "none"):
            errors.append("reference.validate must be same_party_sap / any_sap / none")
        if not isinstance(ref.get("separator", ";"), str) or not ref.get("separator", ";"):
            errors.append("reference.separator must be a non-empty string")
        if ref.get("max_items") is not None and (
            isinstance(ref.get("max_items"), bool) or not isinstance(ref.get("max_items"), int) or ref["max_items"] < 1
        ):
            errors.append("reference.max_items must be a positive integer when set")
        ds = ref.get("disabled_scopes") or []
        if not isinstance(ds, list) or not all(x in ("customer", "vendor", "default", "sap", "tally", "bank") for x in ds):
            errors.append("reference.disabled_scopes must be a subset of customer/vendor/default/sap/tally/bank")
        fmts = ref.get("formats") or {}
        if not isinstance(fmts, dict) or not fmts:
            errors.append("reference.formats must be a non-empty object (e.g. customer/vendor/default)")
        else:
            for scope, fs in fmts.items():
                tpl = fs.get("template") if isinstance(fs, dict) else None
                if not isinstance(tpl, str) or not any(ph in tpl for ph in ("{number}", "{doc_no}", "{raw}")):
                    errors.append(f"reference.formats.{scope}.template must contain '{{number}}', '{{doc_no}}' or '{{raw}}'")
                    continue
                used = set(re.findall(r"\{([a-z_]+)\}", tpl))
                bad = used - TEMPLATE_VARS
                if bad:
                    errors.append(f"reference.formats.{scope}.template uses unknown placeholders {sorted(bad)}")

    flags = ir.get("flag_rules", [])
    if not isinstance(flags, list):
        errors.append("flag_rules must be a list")
        flags = []
    for i, rule in enumerate(flags):
        w = f"flag_rules[{i}]"
        if not isinstance(rule, dict) or not isinstance(rule.get("flag"), str) or not rule.get("flag").strip():
            errors.append(f"{w}: needs non-empty 'flag'")
            continue
        if ";" in rule["flag"]:
            errors.append(f"{w}: flag name cannot contain ';'")
        validate_expr(rule.get("when"), w, errors)

    for d in ir.get("diagnostics") or []:
        if not isinstance(d, dict) or d.get("severity") not in ("error", "review", "warning", "info"):
            errors.append("each diagnostic needs severity in error/review/warning/info")
    return errors


def analyze_ir(ir: dict) -> list[dict]:
    """Static contradiction / ambiguity lint, separate from structural validity.

    Contradiction policy: ambiguous or contradictory rules are surfaced for a human rather
    than silently guessed away.
    """
    out: list[dict] = list(ir.get("diagnostics") or [])

    # 1. Category rules: identical condition -> different outputs; or directly contradictory pair.
    cats = ir.get("category_rules") or []
    by_cond: dict[str, dict] = {}
    for r in cats:
        key = _norm_expr(r.get("when"))
        target = r.get("set") if "set" in r else f"from:{r.get('set_from')}"
        if key in by_cond and by_cond[key]["target"] != target:
            prev = by_cond[key]
            out.append(diag(
                "error", "contradictory_category_rules",
                f"Identical condition assigns both '{prev['target']}' ({prev['id']}) and '{target}' ({r['id']}).",
                [prev.get("rule_ref", prev["id"]), r.get("rule_ref", r["id"])],
            ))
        else:
            by_cond[key] = {"target": target, "id": r["id"], "rule_ref": r.get("rule_ref", r["id"])}

    # 2. Same flag defined more than once with different predicates / thresholds.
    flag_defs: dict[str, list[dict]] = {}
    for r in ir.get("flag_rules") or []:
        flag_defs.setdefault(r["flag"], []).append(r)
    for flag, defs in sorted(flag_defs.items()):
        conds = {_norm_expr(d.get("when")) for d in defs}
        if len(conds) > 1:
            thresholds = {
                (e.get("op"), e.get("value"))
                for d in defs for e in [d.get("when") or {}]
                if e.get("op") in ("gte", "gt", "lte", "lt") and e.get("field") == "amount_paise"
            }
            sev = "error" if len(thresholds) > 1 else "review"
            out.append(diag(
                sev, "conflicting_flag_definitions",
                f"Flag '{flag}' has {len(conds)} different conditions"
                + (f" with different amount thresholds {sorted(thresholds)}" if len(thresholds) > 1 else ""),
                [d.get("rule_ref", d.get("id", flag)) for d in defs],
            ))

    # 3. Taxonomy: identical full definitions under two labels = direct contradiction;
    #    partial shared terms = one info per label pair (bindings still refuse low-margin ties).
    tax = [t for t in (ir.get("party_taxonomy") or []) if isinstance(t, dict) and t.get("label")]
    seen_defs: dict[tuple[str, tuple[str, ...]], dict] = {}
    pair_terms: dict[tuple[str, str], set[str]] = {}
    pair_refs: dict[tuple[str, str], list[str]] = {}
    term_sets = {
        t["label"]: {str(x).strip().lower() for x in (t.get("terms") or []) if str(x).strip()}
        for t in tax
    }
    for t in tax:
        scope = t.get("applies_to", "vendor")
        tset = term_sets[t["label"]]
        if tset:
            dkey = (scope, tuple(sorted(tset)))
            if dkey in seen_defs and seen_defs[dkey]["label"] != t["label"]:
                prev = seen_defs[dkey]
                out.append(diag(
                    "error", "contradictory_taxonomy_labels",
                    f"Labels '{prev['label']}' and '{t['label']}' define the identical {scope} term set; "
                    "affected parties are left unbound (needs_review) rather than guessed.",
                    [prev.get("rule_ref", prev.get("id", prev["label"])), t.get("rule_ref", t.get("id", t["label"]))],
                ))
            else:
                seen_defs[dkey] = t
    for i, a in enumerate(tax):
        for b in tax[i + 1:]:
            if a["label"] == b["label"] or a.get("applies_to", "vendor") != b.get("applies_to", "vendor"):
                continue
            shared = term_sets[a["label"]] & term_sets[b["label"]]
            if shared:
                pair = (a["label"], b["label"])
                pair_terms.setdefault(pair, set()).update(shared)
                pair_refs[pair] = [a.get("rule_ref", a.get("id", a["label"])), b.get("rule_ref", b.get("id", b["label"]))]
    for (la, lb), shared in sorted(pair_terms.items()):
        shown = sorted(shared)[:3]
        out.append(diag(
            "info", "overlapping_taxonomy_term",
            f"Shared term(s) {', '.join(repr(x) for x in shown)} under both '{la}' and '{lb}'; "
            "party bindings rely on full-name evidence and ambiguous parties are flagged.",
            pair_refs[(la, lb)],
        ))

    # Deduplicate identical (code, message).
    uniq: list[dict] = []
    seen = set()
    for d in out:
        k = (d["code"], d["message"])
        if k not in seen:
            seen.add(k)
            uniq.append(d)
    return uniq


def eval_expr(expr: dict, facts: dict[str, Any]) -> bool:
    """Total, deterministic predicate evaluation over a record fact dictionary."""
    op = expr["op"]
    if op == "true":
        return True
    if op == "and":
        return all(eval_expr(s, facts) for s in expr["args"])
    if op == "or":
        return any(eval_expr(s, facts) for s in expr["args"])
    if op == "not":
        return not eval_expr(expr["args"][0], facts)

    fv = facts.get(expr["field"])
    val = expr.get("value")
    if op == "truthy":
        return bool(fv)
    if op == "empty":
        return fv in ("", None, [], ())
    if op in ("eq", "ne", "in", "not_in"):
        # Enum/text predicates compare case-insensitively; ints/bools stay strictly typed.
        if isinstance(fv, str) and not isinstance(fv, bool):
            low_fv = fv.lower()
            if op in ("eq", "ne"):
                hit = isinstance(val, str) and low_fv == val.lower()
            else:
                hit = any(isinstance(x, str) and low_fv == x.lower() for x in val)
            return hit if op in ("eq", "in") else not hit
        same_kind = lambda x: isinstance(x, bool) == isinstance(fv, bool)  # noqa: E731 (1 != True here)
        if op == "eq":
            return same_kind(val) and fv == val
        if op == "ne":
            return not (same_kind(val) and fv == val)
        if op == "in":
            return any(same_kind(x) and fv == x for x in val)
        return not any(same_kind(x) and fv == x for x in val)
    if op in ("gte", "gt", "lte", "lt"):
        if fv is None or isinstance(fv, bool) or not isinstance(fv, (int, float)):
            return False
        if op == "gte":
            return fv >= val
        if op == "gt":
            return fv > val
        if op == "lte":
            return fv <= val
        return fv < val

    s = "" if fv is None else str(fv)
    low = s.lower()
    if op == "contains_any":
        return any(_phrase_in(low, v.lower()) for v in val)
    if op == "contains_all":
        return all(_phrase_in(low, v.lower()) for v in val)
    if op == "not_contains_any":
        return not any(_phrase_in(low, v.lower()) for v in val)
    if op == "regex":
        return re.search(val, s, re.I) is not None
    if op == "prefix":
        return any(low.startswith(v.lower()) for v in val)
    if op == "suffix":
        return any(low.endswith(v.lower()) for v in val)
    if op == "month_in":
        return s[:7] in set(val)
    raise RuleIRError(f"Unknown IR op at runtime: {op!r}")


def _phrase_in(haystack_lower: str, needle_lower: str) -> bool:
    """Word-boundary phrase match for alphanumeric terms; substring for symbols."""
    if not needle_lower:
        return False
    if re.search(r"[a-z0-9]$", needle_lower) and re.match(r"^[a-z0-9]", needle_lower):
        return re.search(r"(?<![a-z0-9])" + re.escape(needle_lower) + r"(?![a-z0-9])", haystack_lower) is not None
    return needle_lower in haystack_lower


def decide(rules: list[dict], facts: dict[str, Any], *, target_key: str = "set") -> tuple[Any, dict | None]:
    """First-match decision list returning (value, matched_rule)."""
    for rule in rules:
        if eval_expr(rule["when"], facts):
            val = facts.get(rule["set_from"], "") if "set_from" in rule else rule[target_key]
            return val, rule
    return None, None


def format_reference(parts: dict[str, str], fmt: dict) -> str:
    tpl = fmt["template"]
    fy = parts.get("fy") or fmt.get("default_fy") or ""
    if "{fy}" in tpl and not fy:
        # If a template requires a fiscal year that SAP did not carry, do not invent one.
        raise ValueError(f"Missing fiscal year for template {tpl!r} on {parts.get('raw')!r}")
    mapping = {
        "prefix": parts.get("prefix", ""),
        "number": parts.get("number", ""),
        "fy": fy,
        "doc_no": parts.get("doc_no", ""),
        "raw": parts.get("raw", ""),
    }
    out = tpl.format(**mapping)
    if fmt.get("uppercase", True):
        out = out.upper()
    return out


def expr_to_text(expr: Any) -> str:
    if not isinstance(expr, dict):
        return repr(expr)
    op = expr.get("op")
    if op == "true":
        return "always"
    if op in ("and", "or"):
        joiner = f" {op.upper()} "
        return "(" + joiner.join(expr_to_text(s) for s in expr.get("args") or []) + ")"
    if op == "not":
        return "NOT " + expr_to_text((expr.get("args") or [{}])[0])
    f = expr.get("field", "?")
    if op in ("truthy", "empty"):
        return f"{f} is {'present' if op == 'truthy' else 'blank'}"
    v = expr.get("value")
    if isinstance(v, list):
        v = ", ".join(str(x) for x in v)
    return f"{f} {op} {v!r}"


def render_review_markdown(ir: dict, bindings: list[dict] | None = None, run_stats: dict | None = None) -> str:
    """Human-checkable view of the compiled artifact + provenance summary."""
    comp = ir.get("compiler") or {}
    diags = ir.get("diagnostics") or []
    lines = [
        "# Compiled rules — human review",
        "",
        f"- **IR version:** `{ir.get('ir_version')}` · **Prompt:** `{comp.get('prompt_version', PROMPT_VERSION)}`",
        f"- **Rules SHA-256:** `{ir.get('rules_sha256', '')}`",
        f"- **Compiler:** `{comp.get('mode', 'unknown')}`"
        + (f" (`{comp['model']}`)" if comp.get("model") else "")
        + f" · compiled_at `{comp.get('compiled_at', '')}` · cache_hit=`{bool(comp.get('cached'))}`",
        f"- **Determinism:** transaction evaluation makes **0** model calls; identical IR + inputs => byte-identical `standard_records.csv`.",
        "",
        "## Diagnostics (ambiguity / contradiction check)",
        "",
    ]
    if not diags:
        lines.append("- None: no structural errors or rule contradictions detected.")
    else:
        for d in diags:
            refs = ", ".join(d.get("rule_refs") or []) or "-"
            lines.append(f"- **{d['severity'].upper()} · `{d['code']}`** (rules {refs}): {d['message']}")
    lines += ["", "## Source date, direction & amount", ""]
    for src in ("sap", "tally", "bank"):
        sp = (ir.get("sources") or {}).get(src) or {}
        lines.append(f"### `{src}`")
        lines.append(f"- Date field: `{sp.get('date_field')}` → `YYYY-MM-DD`")
        lines.append(f"- Amount: `abs({(sp.get('amount') or {}).get('field')})` → positive 2-decimal rupees")
        for r in sp.get("direction") or []:
            lines.append(f"- Direction `{r['set']}` when {expr_to_text(r['when'])} · `{r.get('id', '')}` — _{r.get('quote', '')}_")
        lines.append("")

    lines += ["## Category decision list (first match wins)", ""]
    for i, r in enumerate(ir.get("category_rules") or [], 1):
        target = r["set"] if "set" in r else "`<party_category>`"
        lines.append(f"{i}. **{target}** — when {expr_to_text(r['when'])} · id `{r['id']}` · rule `{r.get('rule_ref', '')}`")
        if r.get("quote"):
            lines.append(f"   > {r['quote']}")
    lines.append("")

    tax = ir.get("party_taxonomy") or []
    if tax:
        lines += ["## Party taxonomy from rules", ""]
        for t in tax:
            lines.append(
                f"- **{t['label']}** ({t.get('applies_to', 'vendor')}): {', '.join(t.get('terms') or [])}"
                + (f" · exclude: {', '.join(t['exclude_terms'])}" if t.get("exclude_terms") else "")
                + f" · rule `{t.get('rule_ref', '')}`"
            )
        lines.append("")

    if bindings is not None:
        lines += [
            "## SAP party bindings (compile-time, versioned by rules + master hash)",
            "",
            "| Party ID | Kind | SAP name | Bound category | Method | Confidence | Review | Rationale |",
            "|---|---|---|---|---|---:|---|---|",
        ]
        for b in bindings:
            lines.append(
                f"| {b['party_id']} | {b['kind']} | {b['name']} | {b.get('label') or '—'} | {b.get('method', '')} "
                f"| {float(b.get('confidence') or 0):.2f} | {'YES' if b.get('needs_review') else 'no'} | {b.get('rationale', '')} |"
            )
        lines.append("")

    ref = ir.get("reference") or {}
    lines += [
        "## Reference standardisation",
        "",
        f"- Validation: `{ref.get('validate', 'same_party_sap')}` · bare numbers: `{bool(ref.get('allow_bare_numbers', True))}`"
        f" · continuation lists: `{bool(ref.get('allow_continuation', True))}`",
        f"- Output: {'sorted, de-duplicated, ' if ref.get('sort', True) else 'first-seen, '}joined with `{ref.get('separator', ';')}`",
    ]
    for scope, fs in (ref.get("formats") or {}).items():
        lines.append(f"- `{scope}` template: `{fs.get('template')}` (e.g. `{fs.get('example', '')}`) · rule `{fs.get('rule_ref', '')}`")
    lines += ["", "## Flag rules (all matches; sorted & `;`-joined)", ""]
    fl = ir.get("flag_rules") or []
    if not fl:
        lines.append("- No flag rules in this rules file.")
    for r in fl:
        lines.append(f"- `{r['flag']}` when {expr_to_text(r['when'])} · id `{r.get('id', '')}` · rule `{r.get('rule_ref', '')}` — _{r.get('quote', '')}_")

    if run_stats:
        lines += [
            "",
            "## Incremental run & rule-change lineage",
            "",
            f"- Rows in export: **{run_stats.get('rows_exported', 0)}** "
            f"(evaluated now: **{run_stats.get('evaluated', 0)}**, reused unchanged: **{run_stats.get('reused', 0)}**, "
            f"pruned missing: **{run_stats.get('pruned', 0)}**)",
            f"- Records changed vs previous stored run: **{run_stats.get('changed_vs_previous', 0)}** "
            f"(new: **{run_stats.get('new_records', 0)}**; rules hash changed: `{run_stats.get('rules_changed', False)}`)",
            "",
            "Per-record lineage (`source`, `source_id`, each field's `rule_id`, matched SAP `doc_no`s for references, "
            "rules hash and facts hash) is stored in `standard_record_provenance` inside SQLite and summarised in "
            "`run_report.json` → `bonus_rules`.",
        ]
        changes = run_stats.get("sample_changes") or []
        if changes:
            lines += ["", "Sample field changes vs prior run:", ""]
            for c in changes[:15]:
                lines.append(f"- `{c['key']}`: {c['detail']}")
    return "\n".join(lines) + "\n"
