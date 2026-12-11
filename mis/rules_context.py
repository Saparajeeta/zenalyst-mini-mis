"""Deterministic record facts, SAP-grounded reference extraction and IR evaluation.

The rule *meaning* comes solely from ``compiled_rules.json`` (the IR). This module
only supplies structured facts from the ingested database and SAP master data:
dates, positive paise amounts, raw book sides, resolved SAP party IDs, bill-number
candidates grounded in same-party SAP invoices, and core reconciliation context.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Iterator

from .common import DataError
from .parties import extract_cheque_no
from .rules_ir import (
    SOURCE_ORDER,
    canonical_json,
    decide,
    eval_expr,
    format_reference,
)

FULL_REF_RE = re.compile(r"\b([A-Za-z]{1,10})[/-](\d{1,6})/(\d{2}-\d{2})\b")
ALPHA_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]{1,10})[\s/-]?(\d{2,6})(?![0-9])(?!\s*/\s*\d{2}-\d{2})"
)
BARE_NUM_RE = re.compile(r"(?<![A-Za-z0-9/-])(\d{2,8})(?![0-9/-])")
MONTH_NUM_RE = re.compile(
    r"\b(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|SEPT|OCT|NOV|DEC)[A-Z]*\s*-?\s*\d{2,4}\b", re.I
)
CHEQUE_CTX_RES = (
    re.compile(r"\b(?:CHQ|CHEQUE|CLG)\s*(?:PAID|DEP|CR|DR|NO\.?|NUMBER)?\s*[-:/]?\s*(\d{4,8})\b", re.I),
    re.compile(r"\bch(?:e)?q(?:ue)?\s*(?:no\.?\s*)?(\d{4,8})\b", re.I),
)
ACCT_CTX_RE = re.compile(r"\b(?:A/C|ACCT|ACCOUNT|CPIN|CIN|TRRN|ITNS|UTR)\s*[-:]?\s*[A-Z0-9]*\d{3,}[A-Z0-9]*\b", re.I)
LONG_ALNUM_RE = re.compile(r"\b[A-Z0-9]*\d{7,}[A-Z0-9]*\b")


def norm_num(digits: str) -> str:
    digits = re.sub(r"\D", "", digits or "")
    return digits.lstrip("0") or ("0" if digits else "")


def split_reference(raw: str, doc_no: str = "") -> dict[str, str]:
    """Split an SAP reference into {prefix, number, fy, raw, doc_no} without losing zeros."""
    s = (raw or "").strip()
    m = re.search(r"([A-Za-z]{1,10})\s*[/-]\s*(\d+)(?:\s*/\s*(\d{2}-\d{2}))", s)
    if not m:
        m2 = re.match(r"^([A-Za-z]+)[\s-]*(\d+)$", s)
        if m2:
            return {"prefix": m2.group(1).upper(), "number": m2.group(2), "fy": "", "raw": s, "doc_no": doc_no}
        m3 = re.search(r"(\d+)(?:\s*/\s*(\d{2}-\d{2}))?", s)
        if m3:
            return {"prefix": "", "number": m3.group(1), "fy": m3.group(2) or "", "raw": s, "doc_no": doc_no}
        return {"prefix": "", "number": s, "fy": "", "raw": s, "doc_no": doc_no}
    return {
        "prefix": m.group(1).upper(),
        "number": m.group(2),
        "fy": m.group(3) or "",
        "raw": s,
        "doc_no": doc_no,
    }


class MasterIndex:
    """Immutable per-run view of SAP parties and their invoice references."""

    def __init__(self) -> None:
        self.parties: dict[str, dict] = {}
        self.refs_by_party: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
        self.num_index: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.num_lengths: dict[str, set[int]] = defaultdict(set)
        self.ref_to_parties: dict[str, set[str]] = defaultdict(set)
        self.ref_parts_global: dict[str, dict[str, str]] = {}
        self.party_ref_hash: dict[str, str] = {}
        self.master_sha256 = ""

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> "MasterIndex":
        idx = cls()
        master_rows: list[Any] = []
        for r in conn.execute("SELECT party_id, name, kind FROM parties ORDER BY party_id"):
            idx.parties[r["party_id"]] = {"party_id": r["party_id"], "name": r["name"], "kind": r["kind"]}
            master_rows.append((r["party_id"], r["name"], r["kind"]))
        for r in conn.execute(
            "SELECT doc_no, party_id, doc_type, reference, posting_date FROM invoices "
            "ORDER BY party_id, reference, doc_no"
        ):
            parts = split_reference(r["reference"], r["doc_no"])
            parts["doc_type"] = r["doc_type"]
            parts["posting_date"] = r["posting_date"]
            pid = r["party_id"]
            canon = r["reference"].strip()
            idx.refs_by_party[pid][canon] = parts
            nn = norm_num(parts["number"])
            if nn:
                idx.num_index[pid][nn].add(canon)
                idx.num_lengths[pid].add(len(parts["number"]))
                idx.num_lengths[pid].add(len(nn))
            idx.ref_to_parties[canon].add(pid)
            idx.ref_parts_global[canon] = parts
            master_rows.append((r["doc_no"], pid, r["doc_type"], canon, r["posting_date"]))
        for pid, refs in idx.refs_by_party.items():
            idx.party_ref_hash[pid] = hashlib.sha256(
                canonical_json(sorted(refs)).encode("utf-8")
            ).hexdigest()[:16]
        idx.master_sha256 = hashlib.sha256(canonical_json(master_rows).encode("utf-8")).hexdigest()
        return idx


def _mask_spans(text: str, spans: list[tuple[int, int]], extra_res: list[re.Pattern] | None = None) -> str:
    chars = list(text)
    all_spans = list(spans)
    for rx in extra_res or []:
        all_spans.extend(m.span() for m in rx.finditer(text))
    for a, b in all_spans:
        for i in range(max(0, a), min(len(chars), b)):
            chars[i] = " "
    return "".join(chars)


def _pick_candidate(cands: set[str], refs: dict[str, dict[str, str]], prefix: str = "") -> str | None:
    if not cands:
        return None
    if prefix:
        pref = prefix.upper()
        narrowed = {c for c in cands if refs[c]["prefix"].upper() == pref}
        if narrowed:
            cands = narrowed
    if len(cands) == 1:
        return next(iter(cands))
    return None


def find_references(
    texts: list[str],
    party_id: str,
    party_kind: str,
    master: MasterIndex,
    ref_spec: dict,
) -> tuple[list[str], list[str], list[str]]:
    """Return (formatted_refs, matched_sap_doc_nos, ambiguity_notes).

    Explicit ``PREFIX/NUM/FY`` mentions are matched only in their complete form first
    and masked out afterwards, so a wrong fiscal-year suffix (e.g. ``/27-27`` when
    SAP holds ``/26-27``) is never silently repaired into a reference the record did
    not validly state. Shorter forms (``SBC-897``, ``DPC424``, ``Inv 2113``,
    continuation lists and bare trailing bill numbers) must resolve unambiguously
    against SAP invoices of the same party.
    """
    mode = ref_spec.get("validate", "same_party_sap")
    disabled = set(ref_spec.get("disabled_scopes") or [])
    if party_kind in disabled or (not party_kind and "default" in disabled):
        return [], [], []
    joined = " | ".join(t for t in texts if t)
    if not joined:
        return [], [], []
    if mode == "same_party_sap":
        if not party_id:
            return [], [], []
        valid = master.refs_by_party.get(party_id) or {}
        num_idx = master.num_index.get(party_id) or {}
        lengths = master.num_lengths.get(party_id) or set()
    else:
        valid = master.ref_parts_global
        num_idx: dict[str, set[str]] = defaultdict(set)
        lengths: set[int] = set()
        for canon, parts in valid.items():
            if mode == "any_sap" and party_id and party_id not in master.ref_to_parties.get(canon, set()):
                continue
            nn = norm_num(parts["number"])
            num_idx[nn].add(canon)
            lengths.add(len(parts["number"]))
            lengths.add(len(nn))
    if not valid:
        return [], [], []

    found: set[str] = set()
    notes: list[str] = []
    full_spans: list[tuple[int, int]] = []
    for m in FULL_REF_RE.finditer(joined):
        full_spans.append(m.span())
        canon = f"{m.group(1).upper()}/{m.group(2)}/{m.group(3)}"
        if canon in valid:
            found.add(canon)
        else:
            # Tolerate leading-zero padding only when prefix+number+FY is unambiguous.
            nn = norm_num(m.group(2))
            padded = {
                c for c in num_idx.get(nn, set())
                if valid[c]["prefix"].upper() == m.group(1).upper() and valid[c]["fy"] == m.group(3)
            }
            if len(padded) == 1:
                found.add(next(iter(padded)))

    masked = _mask_spans(
        joined,
        full_spans,
        [MONTH_NUM_RE, ACCT_CTX_RE, LONG_ALNUM_RE] + list(CHEQUE_CTX_RES),
    )

    # Alpha + number mentions (INV-2113, Inv 2113, INV2110, VST-710, DPC424).
    consumed: list[tuple[int, int]] = []
    for m in ALPHA_NUM_RE.finditer(masked):
        alpha, digits = m.group(1), m.group(2)
        nn = norm_num(digits)
        cands = num_idx.get(nn, set())
        pick = _pick_candidate(cands, valid, alpha)
        if pick is None and alpha.upper() in ("INV", "BILL", "BILLS", "REF", "NO"):
            pick = _pick_candidate(cands, valid)
        if pick:
            found.add(pick)
            consumed.append(m.span())
        elif len(cands) > 1:
            notes.append(f"Ambiguous bill number {digits} for {party_id or 'any party'}")
        # Continuation list: 'Inv 2129, 2144' / 'against Inv 2133 and 2168'.
        tail = masked[m.end():]
        tm = re.match(r"^(\s*(?:,|and|&)\s*(?:[A-Za-z]{1,10}[\s/-]?)?(\d{2,6})(?![0-9]))+", tail, re.I)
        if tm and ref_spec.get("allow_continuation", True):
            for n2 in re.findall(r"\d{2,6}", tm.group(0)):
                p2 = _pick_candidate(num_idx.get(norm_num(n2), set()), valid)
                if p2:
                    found.add(p2)
            consumed.append((m.end(), m.end() + tm.end()))

    if ref_spec.get("allow_bare_numbers", True):
        bare_text = _mask_spans(masked, consumed)
        for m in BARE_NUM_RE.finditer(bare_text):
            digits = m.group(1)
            nn = norm_num(digits)
            if lengths and len(digits) not in lengths and len(nn) not in lengths:
                continue
            cands = num_idx.get(nn, set())
            pick = _pick_candidate(cands, valid)
            if pick:
                found.add(pick)

    if mode == "none":
        # Without SAP validation, normalise explicit mentions using rule formats only.
        for m in re.finditer(r"\b([A-Za-z]{1,10})[\s/-]?(\d{2,6})(?:/(\d{2}-\d{2}))?\b", joined, re.I):
            parts = {"prefix": m.group(1).upper(), "number": m.group(2), "fy": m.group(3) or "",
                     "raw": m.group(0), "doc_no": ""}
            canon = parts["raw"]
            valid[canon] = parts
            found.add(canon)

    fmts = ref_spec.get("formats") or {}
    fmt = fmts.get(party_kind) or fmts.get("default") or next(iter(fmts.values()))
    rendered: list[str] = []
    docs: list[str] = []
    for canon in sorted(found):
        parts = valid[canon]
        try:
            out = format_reference(parts, fmt)
        except (KeyError, ValueError) as exc:
            notes.append(str(exc))
            continue
        rendered.append(out)
        if parts.get("doc_no"):
            docs.append(parts["doc_no"])
    rendered = sorted(set(rendered)) if ref_spec.get("sort", True) else list(dict.fromkeys(rendered))
    docs = sorted(set(docs))
    if ref_spec.get("max_items"):
        rendered = rendered[:ref_spec["max_items"]]
        docs = docs[:ref_spec["max_items"]]
    return rendered, docs, notes


class RecordContext:
    """Preloaded link/exception context + deterministic per-record fact stream."""

    def __init__(self, conn: sqlite3.Connection, master: MasterIndex, bindings: dict[str, dict],
                 used_fields: set[str] | None = None) -> None:
        self.used_fields = used_fields
        self.conn = conn
        self.master = master
        self.bindings = bindings
        self.st_docs_by_v: dict[str, set[str]] = defaultdict(set)
        self.v_by_doc: dict[str, set[str]] = defaultdict(set)
        self.b_by_v: dict[str, set[str]] = defaultdict(set)
        self.v_by_b: dict[str, set[str]] = defaultdict(set)
        for r in conn.execute("SELECT left_source, left_id, right_source, right_id FROM links"):
            if r["left_source"] == "sap":
                self.st_docs_by_v[r["right_id"]].add(r["left_id"])
                self.v_by_doc[r["left_id"]].add(r["right_id"])
            else:
                self.b_by_v[r["left_id"]].add(r["right_id"])
                self.v_by_b[r["right_id"]].add(r["left_id"])
        self.duplicates = {r[0] for r in conn.execute("SELECT voucher_no FROM duplicate_vouchers")}
        self.mismatches = {
            (r["source"], r["record_id"])
            for r in conn.execute("SELECT source, record_id FROM finding_notes WHERE kind='amount_mismatch'")
        }
        self.vouchers = {
            r["voucher_no"]: dict(r)
            for r in conn.execute("SELECT voucher_no, txn_date, voucher_type, ledger, narration, direction, "
                                  "eff_direction, amount_paise, party_id, category FROM vouchers ORDER BY voucher_no")
        }
        self.bank = {
            r["txn_id"]: dict(r)
            for r in conn.execute("SELECT txn_id, txn_date, value_date, description, ref_no, direction, "
                                  "amount_paise, balance_paise, party_id, category FROM bank_lines ORDER BY txn_id")
        }
        self.invoices = {
            r["doc_no"]: dict(r)
            for r in conn.execute("SELECT i.doc_no, i.posting_date, i.due_date, i.doc_type, i.party_id, i.reference, "
                                  "i.net_paise, i.gst_paise, i.gross_paise, p.tds_rate "
                                  "FROM invoices i JOIN parties p ON p.party_id=i.party_id ORDER BY i.doc_no")
        }
        self.tds_by_party = {
            r["party_id"]: r["tds_rate"] or ""
            for r in conn.execute("SELECT party_id, tds_rate FROM parties ORDER BY party_id")
        }

    def _party_fields(self, pid: str) -> dict[str, Any]:
        p = self.master.parties.get(pid) if pid else None
        b = self.bindings.get(pid) if pid else None
        kind = p["kind"] if p else ""
        label = (b or {}).get("label") or ""
        needs = bool((b or {}).get("needs_review")) if b else False
        # Only vendor taxonomy labels feed party_category unless a customer binding exists.
        if b and b.get("applies_to") not in (None, "any", kind):
            label = ""
        return {
            "has_party": bool(p),
            "party_id": pid or "",
            "party_kind": kind,
            "party_name": p["name"] if p else "",
            "party_category": "" if needs else label,
            "party_needs_review": needs,
            "tds_rate": self.tds_by_party.get(pid, "") if pid else "",
        }

    def iter_base_facts(self) -> Iterator[tuple[tuple[str, str], dict[str, Any], str]]:
        for doc_no, r in self.invoices.items():
            pid = r["party_id"]
            d = date.fromisoformat(r["posting_date"])
            pf = self._party_fields(pid)
            facts: dict[str, Any] = {
                "source": "sap", "source_id": doc_no,
                "doc_type": r["doc_type"], "voucher_type": "",
                "raw_side": "", "direction": "", "eff_direction": "",
                "amount_paise": r["gross_paise"], "gross_paise": r["gross_paise"],
                "net_paise": r["net_paise"], "gst_paise": r["gst_paise"],
                **pf,
                "internal_kind": "", "is_internal": False,
                "text": f"{pf['party_name']} {r['reference']}".strip(),
                "narration": "", "description": "", "ledger": "",
                "ref_no": "", "raw_reference": r["reference"],
                "reference": "", "reference_count": 0, "has_reference": bool(r["reference"]),
                "is_cheque": False, "cheque_no": "",
                "is_part_payment": False, "is_duplicate": False, "has_amount_mismatch": False,
                "_posting_date": r["posting_date"], "_due_date": r["due_date"],
                "txn_date": r["posting_date"], "txn_month": r["posting_date"][:7], "posting_month": r["posting_date"][:7],
                "weekday": d.weekday(), "day": d.day, "year": d.year,
                "clearing_lag_days": None,
                "linked_voucher_count": len(self.v_by_doc.get(doc_no, ())),
                "linked_bank_count": 0, "linked_invoice_count": 0,
                "_own_parts": split_reference(r["reference"], doc_no),
                "_texts": [r["reference"]],
            }
            yield ("sap", doc_no), facts, self._facts_hash(facts)

        for vno, r in self.vouchers.items():
            pid = r["party_id"] or ""
            d = date.fromisoformat(r["txn_date"])
            pf = self._party_fields(pid)
            raw_side = "debit" if r["direction"] == "in" else "credit"
            internal = (r["category"] or "") if not pid else ""
            if internal in ("party", "unresolved", ""):
                internal = ""
            chq = extract_cheque_no(r["narration"]) or ""
            bdates = [date.fromisoformat(self.bank[b]["txn_date"]) for b in self.b_by_v.get(vno, ()) if b in self.bank]
            lag = min((abs((bd - d).days) for bd in bdates), default=None)
            facts = {
                "source": "tally", "source_id": vno,
                "doc_type": "", "voucher_type": r["voucher_type"],
                "raw_side": raw_side, "direction": "", "eff_direction": r["eff_direction"] or r["direction"],
                "amount_paise": r["amount_paise"], "gross_paise": r["amount_paise"],
                "net_paise": r["amount_paise"], "gst_paise": 0,
                **pf,
                "internal_kind": internal, "is_internal": bool(internal),
                "text": f"{r['ledger']} {r['narration']}".strip(),
                "narration": r["narration"], "description": "", "ledger": r["ledger"],
                "ref_no": "", "raw_reference": "",
                "reference": "", "reference_count": 0, "has_reference": False,
                "is_cheque": bool(chq), "cheque_no": chq,
                "is_part_payment": bool(re.search(r"\bpart(?:\s+payment|\s+pmt)?\b", r["narration"], re.I)),
                "is_duplicate": vno in self.duplicates,
                "has_amount_mismatch": ("tally", vno) in self.mismatches,
                "_posting_date": "", "_due_date": "",
                "txn_date": r["txn_date"], "txn_month": r["txn_date"][:7], "posting_month": r["txn_date"][:7],
                "weekday": d.weekday(), "day": d.day, "year": d.year,
                "clearing_lag_days": lag,
                "linked_voucher_count": 0,
                "linked_bank_count": len(self.b_by_v.get(vno, ())),
                "linked_invoice_count": len(self.st_docs_by_v.get(vno, ())),
                "_own_parts": None,
                "_texts": [r["ledger"], r["narration"]],
            }
            yield ("tally", vno), facts, self._facts_hash(facts)

        for tid, r in self.bank.items():
            pid = r["party_id"] or ""
            d = date.fromisoformat(r["txn_date"])
            pf = self._party_fields(pid)
            raw_side = "credit" if r["direction"] == "in" else "debit"
            internal = (r["category"] or "") if not pid else ""
            if internal in ("party", "unresolved", ""):
                internal = ""
            desc = r["description"]
            chq = extract_cheque_no(desc) or ""
            if not chq and r["ref_no"] and re.fullmatch(r"\d{4,8}", r["ref_no"].strip()) and re.match(r"^(CHQ|CLG)\b", desc, re.I):
                chq = r["ref_no"].strip()
            is_chq = bool(chq) or bool(re.match(r"^(?:CHQ\s+(?:PAID|DEP|ISSUED)|CLG\s+(?:CR|DR)|CHEQUE)\b", desc, re.I))
            vlinks = sorted(self.v_by_b.get(tid, ()))
            lag = None
            if vlinks:
                candidates = [abs((d - date.fromisoformat(self.vouchers[v]["txn_date"])).days) for v in vlinks if v in self.vouchers]
                lag = min(candidates) if candidates else None
            facts = {
                "source": "bank", "source_id": tid,
                "doc_type": "", "voucher_type": "",
                "raw_side": raw_side, "direction": "", "eff_direction": r["direction"],
                "amount_paise": r["amount_paise"], "gross_paise": r["amount_paise"],
                "net_paise": r["amount_paise"], "gst_paise": 0,
                **pf,
                "internal_kind": internal, "is_internal": bool(internal),
                "text": f"{desc} {r['ref_no']}".strip(),
                "narration": "", "description": desc, "ledger": "",
                "ref_no": r["ref_no"], "raw_reference": "",
                "reference": "", "reference_count": 0, "has_reference": False,
                "is_cheque": is_chq, "cheque_no": chq,
                "is_part_payment": bool(re.search(r"\bPART(?:\s+(?:PMT|PAYMENT))?\b", desc, re.I)),
                "is_duplicate": False,
                "has_amount_mismatch": ("bank", tid) in self.mismatches,
                "_posting_date": "", "_due_date": "", "_value_date": r["value_date"],
                "txn_date": r["txn_date"], "txn_month": r["txn_date"][:7], "posting_month": r["txn_date"][:7],
                "weekday": d.weekday(), "day": d.day, "year": d.year,
                "clearing_lag_days": lag,
                "linked_voucher_count": len(vlinks),
                "linked_bank_count": 0, "linked_invoice_count": 0,
                "_own_parts": None,
                "_texts": [desc, r["ref_no"]],
            }
            yield ("bank", tid), facts, self._facts_hash(facts)

    def _facts_hash(self, facts: dict[str, Any]) -> str:
        if self.used_fields is None:
            pub = {k: v for k, v in facts.items() if not k.startswith("_")}
            pub["_party_ref_hash"] = self.master.party_ref_hash.get(facts.get("party_id") or "", "")
        else:
            pub = {k: facts.get(k) for k in sorted(self.used_fields) if not k.startswith("_")}
            if "_posting_date" in self.used_fields:
                pub["_posting_date"] = facts.get("_posting_date")
            if "_due_date" in self.used_fields:
                pub["_due_date"] = facts.get("_due_date")
            if "_value_date" in self.used_fields:
                pub["_value_date"] = facts.get("_value_date")
            if "_reference_grounding" in self.used_fields:
                pub["_party_ref_hash"] = self.master.party_ref_hash.get(facts.get("party_id") or "", "")
        return hashlib.sha256(canonical_json(pub).encode("utf-8")).hexdigest()


def evaluate_record(
    ir: dict,
    key: tuple[str, str],
    facts: dict[str, Any],
    master: MasterIndex,
    bindings: dict[str, dict],
) -> tuple[dict[str, str], dict[str, Any]]:
    """Apply a validated IR to one fact dictionary; return (CSV row, provenance)."""
    src, sid = key
    sp = ir["sources"][src]
    prov: dict[str, Any] = {"rules_sha256": ir.get("rules_sha256", ""), "fields": {}, "notes": []}
    f = dict(facts)

    # 1. Date
    dfield = sp["date_field"]
    if dfield == "value_date" and src == "bank":
        iso = f.get("_value_date") or f["txn_date"]
    elif dfield == "posting_date":
        iso = f.get("_posting_date") or f["txn_date"]
    elif dfield == "due_date":
        iso = f.get("_due_date") or f["txn_date"]
    else:
        iso = f["txn_date"]
    try:
        dd = date.fromisoformat(iso)
    except ValueError as exc:
        raise DataError(f"{src}:{sid} has invalid rule-selected date {iso!r}") from exc
    f["txn_date"] = dd.isoformat()
    f["txn_month"] = dd.isoformat()[:7]
    f["weekday"], f["day"], f["year"] = dd.weekday(), dd.day, dd.year
    prov["fields"]["txn_date"] = {"rule_id": f"{src}.date", "date_field": dfield, "quote": sp.get("date_quote", "")}

    # 2. Direction
    direction, drule = decide(sp["direction"], f)
    if direction not in ("in", "out"):
        direction = ""
        prov["notes"].append(f"No direction rule matched {src}:{sid}")
    f["direction"] = direction or ""
    prov["fields"]["direction"] = {
        "rule_id": (drule or {}).get("id", f"{src}.direction.unmatched"),
        "rule_ref": (drule or {}).get("rule_ref", ""),
        "quote": (drule or {}).get("quote", ""),
    }

    # 3. Amount (always positive, 2 decimals)
    afield = sp["amount"]["field"]
    paise = abs(int(f[afield]))
    f["amount_paise"] = paise
    amt_str = f"{Decimal(paise) / Decimal(100):.2f}"
    prov["fields"]["amount"] = {"rule_id": f"{src}.amount", "amount_field": afield, "abs": True, "quote": sp.get("amount_quote", "")}

    # 4. Party policy
    party_spec = ir.get("party") or {}
    pid = f["party_id"]
    if party_spec.get("blank_for_internal", True) and not f["has_party"]:
        pid = ""
    elif party_spec.get("mode") not in (None, "sap_master"):
        prov["notes"].append(f"Unknown party mode {party_spec.get('mode')!r}; used sap_master")
    f["party_id"] = pid
    prov["fields"]["party_id"] = {
        "rule_id": "4.sap_master" if pid else "4.non_party",
        "method": "sap_id" if src == "sap" else ("resolved_alias_or_link" if pid else "blank_non_party"),
    }

    # 5. Category
    cat, crule = decide(ir["category_rules"], f)
    cat = (cat or "").strip()
    f["category"] = cat
    cprov = {
        "rule_id": (crule or {}).get("id", "category.unmatched"),
        "rule_ref": (crule or {}).get("rule_ref", ""),
        "quote": (crule or {}).get("quote", ""),
    }
    if crule and "set_from" in crule:
        b = bindings.get(pid) or {}
        cprov["party_binding"] = {
            "party_id": pid, "label": b.get("label", ""), "method": b.get("method", ""),
            "taxonomy_id": b.get("taxonomy_id", ""), "needs_review": bool(b.get("needs_review")),
        }
    if not cat:
        prov["notes"].append(f"No category rule produced a value for {src}:{sid}")
    prov["fields"]["category"] = cprov

    # 6. Reference
    ref_spec = ir.get("reference") or {}
    if ref_spec.get("enabled", True):
        disabled = set(ref_spec.get("disabled_scopes") or [])
        if src in disabled or f["party_kind"] in disabled or (not f["party_kind"] and "default" in disabled):
            refs, rdocs, rnotes = [], [], []
            f["reference"], f["reference_count"], f["has_reference"] = "", 0, False
        elif src == "sap" and f.get("_own_parts") and ref_spec.get("validate", "same_party_sap") in ("same_party_sap", "any_sap"):
            fmts = ref_spec.get("formats") or {}
            fmt = fmts.get(f["party_kind"]) or fmts.get("default") or next(iter(fmts.values()))
            try:
                refs = [format_reference(f["_own_parts"], fmt)]
                rdocs = [sid]
                rnotes: list[str] = []
            except (KeyError, ValueError) as exc:
                refs, rdocs, rnotes = [], [], [str(exc)]
        else:
            refs, rdocs, rnotes = find_references(
                f.get("_texts") or [f.get("text", "")], pid, f["party_kind"], master, ref_spec
            )
        sep = ref_spec.get("separator", ";")
        f["reference"] = sep.join(refs)
        f["reference_count"] = len(refs)
        f["has_reference"] = bool(refs)
        prov["fields"]["reference"] = {
            "rule_id": f"reference.{f['party_kind'] or 'default'}",
            "rule_ref": ((ref_spec.get("formats") or {}).get(f["party_kind"]) or {}).get("rule_ref", ""),
            "matched_sap_docs": rdocs,
            "notes": rnotes,
        }
    else:
        f["reference"], f["reference_count"], f["has_reference"] = "", 0, False
        prov["fields"]["reference"] = {"rule_id": "reference.disabled", "matched_sap_docs": []}

    # 7. Flags
    flag_hits: dict[str, dict] = {}
    for rule in ir.get("flag_rules") or []:
        if eval_expr(rule["when"], f):
            flag_hits[rule["flag"]] = {
                "rule_id": rule.get("id", rule["flag"]),
                "rule_ref": rule.get("rule_ref", ""),
                "quote": rule.get("quote", ""),
            }
    sep = (ir.get("flag_separator") or ";")
    flags_sorted = sorted(flag_hits)
    prov["fields"]["flags"] = flag_hits
    if f["party_needs_review"]:
        prov["notes"].append(f"Party {pid} has an ambiguous taxonomy binding; flagged in rule_review.md")

    row = {
        "source": src,
        "source_id": sid,
        "txn_date": f["txn_date"],
        "party_id": pid,
        "direction": direction or "",
        "amount": amt_str,
        "category": cat,
        "reference": f["reference"],
        "flags": sep.join(flags_sorted),
    }
    return row, prov


def sort_key_for_row(row: dict[str, str]) -> tuple[int, str]:
    return SOURCE_ORDER.get(row["source"], 99), row["source_id"]
