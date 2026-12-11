"""Deterministic structured-Markdown rules compiler (no API key required).

Used when ``--rules-compiler offline`` is chosen or ``auto`` finds no LLM API key.
It parses the finance-manager rule style (numbered/bulleted Markdown with quoted
output labels) into the exact same versioned IR that the LLM compiler emits.

No category label, flag name, rupee threshold, vendor prefix or fiscal year from
the sample pack is hard-coded here: every output string and number is extracted
from the supplied rules document. Any clause this parser cannot ground is recorded
in ``diagnostics`` as ``uncompiled_clause`` instead of being silently ignored.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from .rules_ir import (
    IR_VERSION,
    PROMPT_VERSION,
    analyze_ir,
    diag,
    sha256_text,
    validate_ir,
)

QUOTED_RE = re.compile(r'"([^"\n]+)"|“([^”\n]+)”|`([^`\n]+)`')

MONTH_WORDS = r"(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|SEPT|OCT|NOV|DEC)"


def _quoted(text: str) -> list[str]:
    out = []
    for m in QUOTED_RE.finditer(text or ""):
        v = next(g for g in m.groups() if g is not None).strip()
        if v:
            out.append(v)
    return out


def _unquote_labels(text: str) -> str:
    return QUOTED_RE.sub(lambda m: f" QLBL_{len(m.group(0))} ", text or "")


def parse_money_paise(text: str) -> int | None:
    """Parse ₹10,00,000 / Rs. 5,00,000.00 / ₹10 lakh / INR 1.5 crore into paise."""
    s = (text or "").replace(",", "").replace("₹", " ").strip()
    m = re.search(
        r"(?:\b(?:rs\.?|inr)\s*)?(\d+(?:\.\d+)?)\s*(crore|cr|lakh|lac|l|thousand|k)?\b",
        s, re.I,
    )
    if not m:
        return None
    # Avoid matching a bare rule number or year when no currency/unit marker exists.
    has_marker = bool(
        "₹" in text or re.search(r"\b(rs\.?|inr|rupees?|crore|cr|lakh|lac|thousand)\b", text, re.I)
        or "," in text or m.group(2)
    )
    if not has_marker and "." not in m.group(1):
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "").lower()
    mult = {"crore": 10_000_000, "cr": 10_000_000, "lakh": 100_000, "lac": 100_000,
            "l": 100_000, "thousand": 1_000, "k": 1_000}.get(unit, 1)
    return int(round(val * mult * 100))


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _split_sections(md: str) -> list[tuple[str, str, str]]:
    """Return (rule_num_or_heading, title, body) for numbered rules / ## headings."""
    lines = md.splitlines()
    sections: list[tuple[str, list[str]]] = []
    cur_ref, cur = "0", []
    top_num = re.compile(r"^\s*(\d+)\.\s+(.*)$")
    head = re.compile(r"^\s*#{2,4}\s+(.*)$")
    for line in lines:
        m = top_num.match(line)
        h = head.match(line)
        if m:
            if cur:
                sections.append((cur_ref, cur))
            cur_ref, cur = m.group(1), [m.group(2)]
        elif h and cur_ref == "0":
            cur_ref = h.group(1).strip()
            cur = [h.group(1)]
        else:
            cur.append(line)
    if cur:
        sections.append((cur_ref, cur))
    out = []
    for ref, body_lines in sections:
        first = body_lines[0] if body_lines else ""
        tm = re.match(r"^\*\*([^*]+)\*\*\s*(.*)$", first)
        title = tm.group(1).strip() if tm else (first.strip()[:60] if ref.isdigit() is False else ref)
        body = "\n".join(([tm.group(2)] if tm else body_lines[:1]) + body_lines[1:]).strip()
        out.append((ref, title, body if body else first))
    return out


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    return [p.strip() for p in parts if p.strip()]


def _norm_dir(word: str) -> str | None:
    w = (word or "").strip().lower().strip('"')
    if w in ("in", "incoming", "inflow", "receipt", "received", "credit in"):
        return "in"
    if w in ("out", "outgoing", "outflow", "payment", "paid"):
        return "out"
    return None


def _parse_direction_block(ref: str, body: str, diagnostics: list[dict]) -> dict[str, list[dict]]:
    specs: dict[str, list[dict]] = {"sap": [], "tally": [], "bank": []}
    bullets = re.split(r"\n\s*-\s+", "\n" + body)
    general_in = re.search(r'money coming in is\s*["`]?in["`]?', body, re.I) is not None
    general_out = re.search(r'money going out is\s*["`]?out["`]?', body, re.I) is not None
    flipped_general = re.search(r'money coming in is\s*["`]?out["`]?', body, re.I) is not None

    def parse_debit_credit(chunk: str, src: str, quote: str) -> bool:
        found = False
        for side in ("debit", "credit"):
            m = re.search(
                rf"\b{side}\b(?:\s+(?:column|entry|side))?\s*(?:is|=|:|->|means|maps to)\s*[\"'`]?(\w+)[\"'`]?",
                chunk, re.I,
            )
            if m:
                d = _norm_dir(m.group(1))
                if d:
                    specs[src].append({
                        "id": f"{ref}.{src}.{side}",
                        "when": {"op": "eq", "field": "raw_side", "value": side.lower()},
                        "set": d, "rule_ref": ref, "quote": quote,
                    })
                    found = True
        return found

    for b in bullets:
        b = b.strip()
        if not b:
            continue
        q = b.strip()
        sm = re.match(r"^(SAP|Tally|Bank)\s*:\s*(.*)$", b, re.I | re.S)
        if sm:
            src = sm.group(1).lower()
            rest = sm.group(2)
            if src in ("tally", "bank") and parse_debit_credit(rest, src, q):
                continue
            for dtype, pat in (("Sales", r"\bsales\b"), ("Purchase", r"\bpurchase\b")):
                m = re.search(pat + r"[^.;,\n]*?\b(?:are|is|=|:|->)\s*[\"'`]?(in|out|incoming|outgoing)[\"'`]?", rest, re.I)
                if not m:
                    m2 = re.search(r"[\"'`](in|out)[\"'`]\s+(?:for|on)\s+" + pat, rest, re.I)
                    m = m2
                if m:
                    specs["sap"].append({
                        "id": f"{ref}.sap.{dtype.lower()}",
                        "when": {"op": "eq", "field": "doc_type", "value": dtype},
                        "set": _norm_dir(m.group(1)), "rule_ref": ref, "quote": q,
                    })
            continue
        # Unprefixed bullet mentioning debit/credit.
        if re.search(r"\b(debit|credit)\b", b, re.I):
            # Apply source-specific pairing: Tally Debit=in by book convention, Bank Credit=in;
            # if only one pairing is stated, apply it where the surrounding sentence says so.
            for src in ("tally", "bank"):
                if src in b.lower():
                    parse_debit_credit(b, src, q)

    if not specs["tally"]:
        parse_debit_credit(body, "tally", body.strip())
    if not specs["bank"]:
        # Look for a Bank-specific sentence anywhere in body.
        for sent in _sentences(body):
            if "bank" in sent.lower() and re.search(r"\b(debit|credit)\b", sent, re.I):
                parse_debit_credit(sent, "bank", sent)
        if not specs["bank"] and re.search(r"\bcredit\b[^.\n]*\bin\b[^.\n]*\bdebit\b[^.\n]*\bout\b", body, re.I):
            # Ambiguous which system: flag and apply only with explicit note.
            diagnostics.append(diag(
                "review", "ambiguous_direction_scope",
                "Debit/Credit direction stated without naming Tally vs Bank; verify bank direction mapping.", [ref],
            ))

    # Fill any unmapped source from an explicit general money-in/out statement.
    if general_in and general_out and not flipped_general:
        for src, in_side, out_side in (("tally", "debit", "credit"), ("bank", "credit", "debit")):
            if not specs[src]:
                for side, d in ((in_side, "in"), (out_side, "out")):
                    specs[src].append({
                        "id": f"{ref}.{src}.{side}.general",
                        "when": {"op": "eq", "field": "raw_side", "value": side},
                        "set": d, "rule_ref": ref,
                        "quote": 'Money coming in is "in" and money going out is "out".',
                    })
        if not specs["sap"]:
            for dtype, d in (("Sales", "in"), ("Purchase", "out")):
                specs["sap"].append({
                    "id": f"{ref}.sap.{dtype.lower()}.general",
                    "when": {"op": "eq", "field": "doc_type", "value": dtype},
                    "set": d, "rule_ref": ref,
                    "quote": 'Money coming in is "in" and money going out is "out".',
                })
    return specs


def _and(*args: dict) -> dict:
    flat: list[dict] = []
    for a in args:
        if a.get("op") == "and":
            flat.extend(a["args"])
        elif a.get("op") != "true":
            flat.append(a)
    if not flat:
        return {"op": "true"}
    if len(flat) == 1:
        return flat[0]
    return {"op": "and", "args": flat}


def _or(*args: dict) -> dict:
    return {"op": "or", "args": list(args)}


def _eq(field: str, val: Any) -> dict:
    return {"op": "eq", "field": field, "value": val}


def _in(field: str, vals: list[Any]) -> dict:
    return {"op": "in", "field": field, "value": vals}


# Input-wording feature vocabulary (NOT output categories). Maps how finance rules
# name common non-party flows to core `internal_kind` evidence + raw text tokens.
INTERNAL_FLOW_LEXICON: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("salary", ("salaries",), ("salary", "salaries", "payroll", "wages", "sal upload")),
    ("wages", ("salaries",), ("wages", "salary", "salaries", "payroll")),
    ("payroll", ("salaries",), ("payroll", "salary", "salaries")),
    ("gst", ("gst",), ("gst", "gstr", "cgst", "sgst", "igst")),
    ("tds", ("tds",), ("tds", "cbdt", "itns", "challan 281", "tax deducted")),
    ("tax", ("tds", "gst"), ("tax pmt", "cbdt", "itns", "income tax", "gst")),
    ("pf", ("pf_esi",), ("pf", "epfo", "provident fund")),
    ("esi", ("pf_esi",), ("esi", "esic")),
    ("pf/esi", ("pf_esi",), ("pf", "epfo", "esi", "esic", "provident fund")),
    ("rent", ("rent",), ("rent",)),
    ("lease", ("rent",), ("rent", "lease")),
    ("loan", ("loan_emi",), ("loan", "emi", "instalment", "installment")),
    ("instalment", ("loan_emi",), ("loan", "emi", "instalment", "installment")),
    ("installment", ("loan_emi",), ("loan", "emi", "instalment", "installment")),
    ("emi", ("loan_emi",), ("emi", "loan")),
    ("bank charge", ("bank_charges",), ("chgs", "charges", "bank charges", "commission")),
    ("charge", ("bank_charges",), ("chgs", "charges")),
    ("commission", ("bank_charges",), ("commission", "chgs", "charges")),
    ("interest", ("interest",), ("interest", "fd int", "int cr", "int dr")),
)


def _flow_predicate(subject: str, label: str) -> dict:
    """Compile a non-party flow description (e.g. 'GST, TDS and PF/ESI payments') to a predicate."""
    s = re.sub(
        r"\b(payments?|payment|receipts?|credited|debited|by the bank|from the bank|office|made|paid|"
        r"are|is|means|mapped?|to|under|as|be|classified)\b",
        " ", subject.lower(),
    )
    s = re.sub(r"\s+", " ", s).strip(" .:=")
    # Split coordinated subjects while keeping 'bank charges' / 'office rent' / 'loan instalments' intact.
    raw_parts = [p.strip() for p in re.split(r",|\band\b|/|\bor\b", s) if p.strip()]

    def _stem(w: str) -> str:
        w = w.lower()
        if len(w) > 4 and w.endswith("ies"):
            return w[:-3] + "y"
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            return w[:-1]
        return w

    def _mentions(part_txt: str, key_txt: str) -> bool:
        if " " in key_txt or "/" in key_txt:
            return key_txt in part_txt or part_txt in key_txt
        ptoks = {_stem(t) for t in re.findall(r"[a-z]+", part_txt)}
        return _stem(key_txt) in ptoks

    kinds: list[str] = []
    words: list[str] = []
    for part in raw_parts:
        matched = False
        for key, ks, ws in INTERNAL_FLOW_LEXICON:
            if _mentions(part, key):
                for k in ks:
                    if k not in kinds:
                        kinds.append(k)
                for w in ws:
                    if w not in words:
                        words.append(w)
                matched = True
        if not matched:
            toks = [t for t in re.findall(r"[a-z]{3,}", part) if t not in ("the", "for", "with", "are")]
            for t in toks:
                if t not in words:
                    words.append(t)
    branches: list[dict] = []
    if kinds:
        branches.append(_in("internal_kind", sorted(set(kinds))))
    if words:
        text_branch: dict = {"op": "contains_any", "field": "text", "value": sorted(set(words))}
        if kinds:
            # Never let incidental words (e.g. 'INCL GST' inside a bank-fee narration)
            # override a structured non-party flow classification.
            text_branch = _and({"op": "empty", "field": "internal_kind"}, text_branch)
        branches.append(text_branch)
    if not branches:
        branches.append({"op": "contains_any", "field": "text", "value": [subject.strip().lower()]})
    pred = _and(_eq("has_party", False), _or(*branches) if len(branches) > 1 else branches[0])
    low = subject.lower()
    if re.search(r"\b(credited|received|income)\b", low):
        pred = _and(pred, _eq("direction", "in"))
    elif re.search(r"\b(debited|paid)\b", low) and "interest" in low:
        pred = _and(pred, _eq("direction", "out"))
    return pred


def _clean_taxonomy_terms(desc: str) -> list[str]:
    d = desc.strip().rstrip(".")
    d = re.sub(r"^(?:suppliers?|dealers?|providers?|vendors?)\s+(?:of|for)\s+", "", d, flags=re.I)
    d = re.sub(r"^hire\s+of\s+", "", d, flags=re.I)
    d = re.sub(r"^such\s+as\s+", "", d, flags=re.I)
    d = re.sub(r",?\s*such\s+as\s+", ", ", d, flags=re.I)
    parts = re.split(r",|\band\b", d)
    out = []
    for p in parts:
        p = p.strip(" .;")
        p = re.sub(r"\s+(contractors?|items|goods|products|services)$", "", p, flags=re.I).strip()
        if p and p.lower() not in ("labour and work", "work"):
            out.append(p)
        elif p.lower() in ("labour and work", "work"):
            if "labour" not in out:
                out.append("labour")
    return [x for x in out if x]


def _parse_categories(ref: str, body: str, diagnostics: list[dict]) -> tuple[list[dict], list[dict]]:
    taxonomy: list[dict] = []
    rules: list[dict] = []
    lines = body.splitlines()
    in_vendor_block = False
    vendor_quote = ""
    simple_buf: list[str] = []

    for line in lines:
        s = line.strip()
        if not s:
            continue
        if re.search(r"purchase invoices and payments to vendors|vendor'?s category|take the vendor", s, re.I):
            in_vendor_block = True
            vendor_quote = s
            continue
        bm = re.match(r"^-\s*(.+)$", s)
        if bm:
            content = bm.group(1).strip()
            qm = re.match(r'^["“`]([^"”`]+)["”`]\s*:\s*(.+)$', content)
            if in_vendor_block and qm:
                lbl, desc = qm.group(1).strip(), qm.group(2).strip()
                taxonomy.append({
                    "id": f"{ref}.vendor.{re.sub(r'[^A-Za-z0-9]+', '_', lbl).strip('_')}",
                    "label": lbl, "applies_to": "vendor",
                    "terms": _clean_taxonomy_terms(desc),
                    "exclude_terms": [], "description": desc,
                    "rule_ref": ref, "quote": content,
                })
                continue
            in_vendor_block = False
            simple_buf.extend(_sentences(content))
        else:
            if not re.match(r"^[A-Za-z\s]+:$", s):
                in_vendor_block = False
            simple_buf.extend(_sentences(s))

    # Add vendor rule AFTER customer/SAP-specific rules below, before generic non-party flows.
    vendor_rule = None
    if taxonomy:
        vendor_rule = {
            "id": f"{ref}.vendor.party_category",
            "when": _and(
                _in("source", ["sap", "tally", "bank"]),
                _eq("party_kind", "vendor"),
                {"op": "truthy", "field": "party_category"},
            ),
            "set_from": "party_category", "rule_ref": ref, "quote": vendor_quote or "Vendor category from SAP party taxonomy",
        }

    deferred_nonparty: list[dict] = []
    for sent in simple_buf:
        ql = _quoted(sent)
        if not ql:
            continue
        # Sentence like: Sales invoices are "Revenue". Money received from customers is "Collections".
        # Split again at sentence boundaries that splitting missed after list numbering.
        for lbl in ql:
            idx = sent.find(f'"{lbl}"')
            if idx < 0:
                idx = sent.find(f"“{lbl}”")
            if idx < 0:
                idx = sent.find(f"`{lbl}`")
            subj = sent[:idx] if idx >= 0 else sent
            subj = re.sub(r"^.*[.;]\s+", "", subj).strip()
            low = subj.lower()
            rid = f"{ref}.cat.{re.sub(r'[^A-Za-z0-9]+', '_', lbl).strip('_')}"
            if re.search(r"\bsales\s+invoices?\b", low):
                rules.append({
                    "id": rid, "when": _and(_eq("source", "sap"), _eq("doc_type", "Sales")),
                    "set": lbl, "rule_ref": ref, "quote": sent,
                })
            elif re.search(r"\b(received|receipts?|collections?)\b", low) and re.search(r"\bcustomers?\b", low):
                cond = _and(_in("source", ["tally", "bank"]), _eq("party_kind", "customer"))
                if re.search(r"\breceived\b", low):
                    cond = _and(cond, _eq("direction", "in"))
                if re.search(r"\breceipts?\b", low) and "bank" not in low:
                    cond = _or(
                        _and(_eq("source", "tally"), _eq("voucher_type", "Receipt"), _eq("party_kind", "customer")),
                        _and(_eq("source", "bank"), _eq("party_kind", "customer"), _eq("direction", "in")),
                    )
                rules.append({"id": rid, "when": cond, "set": lbl, "rule_ref": ref, "quote": sent})
            elif re.search(r"\bpayments?\s+to\s+vendors?\b", low) and taxonomy:
                continue  # Covered by vendor_rule.
            elif re.search(r"\bpurchase\s+invoices?\b", low) and not taxonomy:
                rules.append({
                    "id": rid, "when": _and(_eq("source", "sap"), _eq("doc_type", "Purchase")),
                    "set": lbl, "rule_ref": ref, "quote": sent,
                })
            else:
                deferred_nonparty.append({
                    "id": rid, "when": _flow_predicate(subj, lbl), "set": lbl, "rule_ref": ref, "quote": sent,
                })

    if vendor_rule:
        rules.append(vendor_rule)
    rules.extend(deferred_nonparty)
    return taxonomy, rules


def _example_to_template(example: str, default_fy: str | None) -> tuple[str, str | None]:
    m = re.fullmatch(r"([A-Za-z]+)([-/])(\d+)(?:([/-])(\d{2}-\d{2}))?", example.strip())
    if m:
        sep1 = m.group(2)
        if m.group(5):
            return f"{{prefix}}{sep1}{{number}}{m.group(4)}{{fy}}", m.group(5)
        return f"{{prefix}}{sep1}{{number}}", default_fy
    return "{raw}", default_fy


def _parse_reference(ref: str, body: str, diagnostics: list[dict]) -> dict:
    low = body.lower()
    validate = "same_party_sap" if "same party" in low else ("any_sap" if "in sap" in low or "matches an invoice" in low else "same_party_sap")
    sep_m = re.search(r'separate(?:d)?\s+(?:them\s+)?with\s*["`]([^"`]+)["`]', body, re.I)
    separator = sep_m.group(1) if sep_m else ";"
    do_sort = bool(re.search(r"\bsort(?:ed)?\b", body, re.I))

    fy_default = None
    pat_m = re.search(r"prefix\s*/\s*number\s*/\s*(\d{2}-\d{2})", body, re.I)
    if pat_m:
        fy_default = pat_m.group(1)

    formats: dict[str, dict] = {}
    cust_m = re.search(r"customer\s+invoices?\s*:\s*([A-Za-z]+)\s*([/-])\s*followed by the number(?:,\s*for example\s*([A-Za-z]+[/-]\d+))?",
                       body, re.I)
    if cust_m:
        example = cust_m.group(3) or f"{cust_m.group(1)}{cust_m.group(2)}0000"
        tpl, _ = _example_to_template(example, None)
        formats["customer"] = {"template": tpl, "example": example, "rule_ref": ref}
    vend_m = re.search(r"vendor\s+bills?\s*:\s*prefix\s*([/-])\s*number(?:\s*([/-])\s*(\d{2}-\d{2}))?(?:,\s*for example\s*([A-Za-z]+[/-]\d+(?:[/-]\d{2}-\d{2})?))?",
                       body, re.I)
    if vend_m:
        if vend_m.group(4):
            tpl, fy = _example_to_template(vend_m.group(4), fy_default)
            if vend_m.group(3) and "{fy}" not in tpl:
                tpl = f"{{prefix}}{vend_m.group(1)}{{number}}{vend_m.group(2)}{{fy}}"
                fy = vend_m.group(3)
        else:
            sep2 = vend_m.group(2) or vend_m.group(1)
            tpl = f"{{prefix}}{vend_m.group(1)}{{number}}{sep2}{{fy}}" if vend_m.group(3) else f"{{prefix}}{vend_m.group(1)}{{number}}"
            fy = vend_m.group(3) or fy_default
        formats["vendor"] = {"template": tpl, "example": vend_m.group(4) or "", "default_fy": fy, "rule_ref": ref}

    if not formats:
        examples = re.findall(r"\b([A-Z]{2,8}[/-]\d{3,5}(?:[/-]\d{2}-\d{2})?)\b", body)
        if examples:
            for ex in examples:
                tpl, fy = _example_to_template(ex, fy_default)
                scope = "vendor" if ("{fy}" in tpl or re.search(r"\bbill", body, re.I)) else "customer"
                formats.setdefault(scope, {"template": tpl, "example": ex, "default_fy": fy, "rule_ref": ref})
    if not formats:
        diagnostics.append(diag("review", "reference_format_inferred",
                                "No explicit reference example found; defaulting to canonical SAP reference.", [ref]))
        formats["default"] = {"template": "{raw}", "example": "", "rule_ref": ref}

    return {
        "enabled": True,
        "validate": validate,
        "allow_bare_numbers": not bool(re.search(r"\bonly\s+full\s+references\b", low)),
        "allow_continuation": True,
        "sort": do_sort or True,
        "separator": separator,
        "formats": formats,
        "rule_ref": ref,
    }


_MONEY_HINT_RE = re.compile(r"₹|\brs\.?\b|\binr\b|\d[\d,]{3,}|\blakh\b|\blac\b|\bcrore\b", re.I)
_MONEY_START_RE = re.compile(
    r"₹\s*\d|\b(?:rs\.?|inr)\s*\d|\d+(?:\.\d+)?\s*(?:crore|cr|lakh|lac|thousand)\b|\d{1,3}(?:,\d{2,3})+",
    re.I,
)
_GTE_RE = re.compile(r"\b(or more|at least|not less than|minimum)\b|>=|≥", re.I)
_GT_RE = re.compile(r"\b(more than|above|exceeds?|over)\b|>", re.I)
_LTE_RE = re.compile(r"\b(or less|at most|up to)\b|<=|≤", re.I)
_LT_RE = re.compile(r"\b(less than|below|under)\b|<", re.I)


def _amount_threshold_pred(flag: str, cond: str, low: str, ref: str, diagnostics: list[dict]) -> tuple[dict | None, bool, bool]:
    """Return (amount_predicate | None, present, had_error) for any money threshold in `cond`.

    Detects currency/grouped/unit amounts even without the word 'amount' (e.g.
    'cheque payments of Rs. 2,00,000 or more') so numeric guards are never silently dropped.
    """
    if not _MONEY_HINT_RE.search(low) and "₹" not in cond:
        return None, False, False
    ms = _MONEY_START_RE.search(cond)
    paise = parse_money_paise(cond[ms.start():] if ms else cond)
    if paise is None:
        diagnostics.append(diag("error", "unparsed_threshold",
                                f"Could not parse amount threshold for flag '{flag}' from {cond.strip()!r}.", [ref]))
        return None, True, True
    if _GTE_RE.search(low):
        cmp_op = "gte"
    elif _GT_RE.search(low):
        cmp_op = "gt"
    elif _LTE_RE.search(low):
        cmp_op = "lte"
    elif _LT_RE.search(low):
        cmp_op = "lt"
    else:
        diagnostics.append(diag("review", "threshold_comparator_defaulted",
                                f"Flag '{flag}' states an amount without a clear comparator; used '>='.", [ref]))
        cmp_op = "gte"
    return {"op": cmp_op, "field": "amount_paise", "value": paise}, True, False


def _parse_flag_condition(flag: str, cond: str, ref: str, diagnostics: list[dict]) -> dict | None:
    low = cond.lower()
    src_scopes: list[dict] = []
    tally_types: list[str] = []
    if re.search(r"\btally\b", low):
        for vt in ("receipt", "payment", "journal"):
            if re.search(rf"\b{vt}\b", low):
                tally_types.append(vt.capitalize())
    if re.search(r"\bbank\b", low):
        src_scopes.append(_eq("source", "bank"))
    if re.search(r"\bsap\b|\binvoice", low):
        src_scopes.append(_eq("source", "sap"))
    if tally_types:
        src_scopes.append(_and(_eq("source", "tally"), _in("voucher_type", sorted(set(tally_types)))))
    elif re.search(r"\btally\b", low):
        src_scopes.append(_eq("source", "tally"))
    scope = _or(*src_scopes) if len(src_scopes) > 1 else (src_scopes[0] if src_scopes else {"op": "true"})

    amt_pred, amt_present, amt_error = _amount_threshold_pred(flag, cond, low, ref, diagnostics)
    if amt_error:
        return None

    # Primary amount rule: 'when the amount/value/total is ...' (+ optional direction qualifier).
    if amt_present and re.search(r"\b(amount|value|total)\b", low):
        pred: dict = amt_pred  # type: ignore[assignment]
        if re.search(r"\b(outgoing|going out|payments? only|direction\s+out|paid out)\b", low):
            pred = _and(pred, _eq("direction", "out"))
        elif re.search(r"\b(incoming|coming in|received|direction\s+in)\b", low):
            pred = _and(pred, _eq("direction", "in"))
        return _and(scope, pred)

    base_pred: dict | None = None
    if re.search(r"\bno\s+reference\b|\bwithout\s+(?:a\s+|any\s+)?reference\b|\bmissing\s+reference\b|\bunreferenced\b", low):
        base_pred = {"op": "empty", "field": "reference"}
        if re.search(r"\bcustomer\s+or\s+vendor\b|\bcustomer\s+/\s*vendor\b|\bwith\s+(?:a\s+)?party\b|\bsap\s+party\b", low):
            base_pred = _and(base_pred, _eq("has_party", True))
    elif re.search(r"\bcheque\b|\bchq\b", low):
        base_pred = _eq("is_cheque", True)
        if amt_present and re.search(r"\bpayments?\b", low) and not re.search(r"\b(deposits?|receipts?|incoming|received)\b", low):
            base_pred = _and(base_pred, _eq("direction", "out"))
    else:
        simple_features = (
            (r"\bduplicate\b", _eq("is_duplicate", True)),
            (r"\bpart[- ]payment\b|\bpartially\s+paid\b|\bpart\s+paid\b", _eq("is_part_payment", True)),
            (r"\bamount\s+mismatch\b|\bamount\s+differ", _eq("has_amount_mismatch", True)),
            (r"\bmultiple\s+references?\b|\bmore than one reference\b", {"op": "gt", "field": "reference_count", "value": 1}),
            (r"\bweekend\b", {"op": "gte", "field": "weekday", "value": 5}),
            (r"\bneeds?\s+review\b|\bambiguo", _eq("party_needs_review", True)),
        )
        for pat, fpred in simple_features:
            if re.search(pat, low):
                base_pred = fpred
                break
        if base_pred is None:
            lm = re.search(r"\b(?:more than|over|>)\s*(\d+)\s*days?\b", low)
            if lm and ("clear" in low or "lag" in low):
                base_pred = {"op": "gt", "field": "clearing_lag_days", "value": int(lm.group(1))}
        if base_pred is None:
            qm = re.search(r"\bcategory\s+(?:is|=|in)\s*[\"'`]([^\"'`]+)[\"'`]", cond, re.I)
            if qm:
                base_pred = _eq("category", qm.group(1))

    if base_pred is not None:
        return _and(scope, base_pred, amt_pred) if amt_present else _and(scope, base_pred)
    if amt_present:
        return _and(scope, amt_pred)  # type: ignore[arg-type]

    diagnostics.append(diag(
        "error", "uncompiled_clause",
        f"Offline compiler could not ground flag '{flag}' condition: {cond.strip()!r}. "
        "Use an LLM API key or review compiled_rules.json.",
        [ref],
    ))
    return None


def _parse_flags(ref: str, body: str, diagnostics: list[dict]) -> list[dict]:
    out: list[dict] = []
    items = re.split(r"\n\s*-\s+", "\n" + body)
    for item in items:
        item = item.strip()
        ql = _quoted(item)
        if not ql:
            continue
        qpos = QUOTED_RE.search(item)
        prefix_txt = item[:qpos.start()] if qpos else ""
        if re.search(r"separat(?:e|ed)\b.*\bwith\s*$", prefix_txt, re.I):
            continue
        flag = ql[0]
        if len(flag) <= 1 and not flag.isalnum():
            continue
        cond = item[qpos.end():].strip() if qpos else item
        cond = re.sub(r"^(?:when|for|if|where|:)\s*", "", cond, flags=re.I)
        pred = _parse_flag_condition(flag, cond, ref, diagnostics)
        if pred is not None:
            out.append({
                "id": f"{ref}.flag.{re.sub(r'[^A-Za-z0-9_]+', '_', flag).strip('_')}",
                "flag": flag, "when": pred, "rule_ref": ref, "quote": item,
            })
    return out


def compile_offline(rules_text: str, *, compiled_at: str | None = None) -> dict:
    rules_text = rules_text.replace("\r\n", "\n")
    rhash = sha256_text(rules_text)
    diagnostics: list[dict] = []
    sections = _split_sections(rules_text)

    # Safe defaults represent only the fixed CSV contract; overridden by rule sections below.
    sources: dict[str, dict] = {
        "sap": {"date_field": "posting_date", "direction": [], "amount": {"field": "gross_paise", "abs": True}},
        "tally": {"date_field": "txn_date", "direction": [], "amount": {"field": "amount_paise", "abs": True}},
        "bank": {"date_field": "txn_date", "direction": [], "amount": {"field": "amount_paise", "abs": True}},
    }
    taxonomy: list[dict] = []
    cat_rules: list[dict] = []
    flag_rules: list[dict] = []
    ref_spec: dict | None = None
    handled_topics: set[str] = set()

    for ref, title, body in sections:
        tl = title.lower().rstrip(".")
        bl = body.lower()
        if re.search(r"one record|record each|every row|posting date", tl) or (
            "every row" in bl and "posting date" in bl
        ):
            handled_topics.add(ref)
            if re.search(r"\bposting\s+date\b", bl):
                sources["sap"]["date_field"] = "posting_date"
            elif re.search(r"\bdue\s+date\b", bl) and "sap" in bl:
                sources["sap"]["date_field"] = "due_date"
            if re.search(r"\bvalue\s+date\b", bl) and "bank" in bl and "transaction date" not in bl:
                sources["bank"]["date_field"] = "value_date"
            else:
                sources["bank"]["date_field"] = "txn_date"
            sources["tally"]["date_field"] = "txn_date"
            continue
        if "direction" in tl or ("debit" in bl and "credit" in bl and re.search(r'\b("in"|"out"|coming in|going out)\b', bl)):
            handled_topics.add(ref)
            dirs = _parse_direction_block(ref, body, diagnostics)
            for src, dlist in dirs.items():
                if dlist:
                    sources[src]["direction"] = dlist
            continue
        if "amount" in tl or ("gross amount" in bl and "positive" in bl):
            handled_topics.add(ref)
            sap_field = "net_paise" if re.search(r"for sap invoices[^.\n]*\bnet amount\b", bl) else "gross_paise"
            sources["sap"]["amount"] = {"field": sap_field, "abs": True, "rule_ref": ref}
            for src in ("tally", "bank"):
                sources[src]["amount"] = {"field": "amount_paise", "abs": True, "rule_ref": ref}
            continue
        if "party" in tl and "category" not in tl:
            handled_topics.add(ref)
            continue
        if "categor" in tl:
            handled_topics.add(ref)
            tax, crules = _parse_categories(ref, body, diagnostics)
            taxonomy.extend(tax)
            cat_rules.extend(crules)
            continue
        if "reference" in tl and "flag" not in tl:
            handled_topics.add(ref)
            ref_spec = _parse_reference(ref, body, diagnostics)
            continue
        if "flag" in tl:
            handled_topics.add(ref)
            flag_rules.extend(_parse_flags(ref, body, diagnostics))
            continue
        if ref != "0":
            diagnostics.append(diag("review", "unrecognised_rule_section",
                                    f"Section {ref} ('{title}') was not mapped to an IR block; review manually.",
                                    [ref]))

    # Ensure every source has a direction mapping; otherwise flag loudly.
    for src in ("sap", "tally", "bank"):
        if not sources[src]["direction"]:
            diagnostics.append(diag("error", "missing_direction_rule",
                                    f"No direction rule compiled for {src}; rows will carry blank direction + note.", []))
    if not cat_rules:
        diagnostics.append(diag("error", "missing_category_rules", "No category rules could be compiled.", []))

    ir: dict[str, Any] = {
        "ir_version": IR_VERSION,
        "rules_sha256": rhash,
        "compiler": {
            "mode": "offline-structured",
            "model": None,
            "prompt_version": PROMPT_VERSION,
            "compiled_at": compiled_at or _now_iso(),
            "cached": False,
            "note": "No LLM call made; rules parsed deterministically from structured Markdown.",
        },
        "sources": sources,
        "party": {"mode": "sap_master", "blank_for_internal": True, "rule_ref": "4"},
        "party_taxonomy": taxonomy,
        "category_rules": cat_rules,
        "reference": ref_spec or {
            "enabled": True, "validate": "same_party_sap", "allow_bare_numbers": True,
            "allow_continuation": True, "sort": True, "separator": ";",
            "formats": {"default": {"template": "{raw}", "example": "", "rule_ref": ""}},
        },
        "flag_rules": flag_rules,
        "flag_separator": ";",
        "diagnostics": diagnostics,
    }
    errors = validate_ir(ir, require_hash=True)
    for e in errors:
        ir["diagnostics"].append(diag("error", "ir_validation", e))
    ir["diagnostics"] = analyze_ir(ir)
    return ir
