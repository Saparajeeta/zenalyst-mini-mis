"""Step 2: resolve parties across SAP / Tally / Bank and learn TDS rates per party.

No party IDs or vendor names are hard-coded:
- SAP supplies canonical parties (ID, name, kind) and bill-number prefixes.
- Tally ledgers map to SAP parties by bill prefix or normalised name similarity;
  non-SAP ledgers (salaries, GST, rent, etc.) become book categories.
- Bank descriptions carry truncated names; they are matched as prefixes against
  SAP names and the Tally aliases confirmed above, with a uniqueness margin.
- Each party's TDS rate is learned by majority vote from full-bill references.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher

from .common import ROUNDING_TOLERANCE_PAISE, expected_cash_paise, norm_text

CANDIDATE_TDS_RATES = (
    Decimal("0"), Decimal("0.001"), Decimal("0.01"), Decimal("0.02"), Decimal("0.05"), Decimal("0.10"),
)

STOPWORDS = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "AND", "THE", "OF", "CO"}
GENERIC_WORDS = {
    "SRI", "STORES", "SUPPLIES", "SUPPLIERS", "CONTRACTOR", "CONTRACTORS", "WORKS",
    "SERVICES", "SERVICE", "TRADERS", "RENTALS", "HIRE", "EQUIPMENT", "SOLUTIONS",
    "INDUSTRIES", "ENTERPRISES", "ASSOCIATES", "COMPANY", "DEPOT",
}

# Non-SAP cash flows recognised from wording, checked BEFORE party-name matching.
INTERNAL_CATEGORY_PATTERNS = (
    ("bank_charges", re.compile(r"\b(RTGS CHGS|NEFT CHGS|IMPS CHGS|SMS ALERT CHGS|ECS RTN CHGS|CHQ BOOK.*CHGS|BANK CHARGES|CHARGES FOR)\b", re.I)),
    ("interest", re.compile(r"\b(INTEREST ON FD|FD SWEEP INTEREST|SWEEP FD INT)\b", re.I)),
    ("salaries", re.compile(r"\b(SALARIES|SALARY|BULK SAL UPLOAD|PAYROLL)\b", re.I)),
    ("gst", re.compile(r"\b(GST ELECTRONIC CASH|GST PAID|GST PMT|GSTR-?3B)\b", re.I)),
    ("tds", re.compile(r"\b(TDS PAYABLE|TDS DEPOSITED|TAX PMT CBDT|ITNS ?281|CHALLAN 281)\b", re.I)),
    ("pf_esi", re.compile(r"\b(PF\s*&\s*ESI|PF AND ESI|EPFO ECR|ESIC)\b", re.I)),
    ("rent", re.compile(r"\b(OFFICE RENT|RENT\s*-|PROPERTIES RENT|\bRENT\b\s*(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC))\b", re.I)),
    ("loan_emi", re.compile(r"\b(EQUIPMENT LOAN|\bEMI\b|BANK LOAN \d+|TERM LOAN)\b", re.I)),
)

BANK_LINE_RE = re.compile(
    r"^(?P<mode>NEFT|RTGS|IMPS|UPI|CLG|CHQ PAID|CHQ)\s+(?P<crdr>CR|DR)?-?(?P<bankref>[A-Z0-9]{4,15})?-?(?P<rest>.*)$",
    re.I,
)


def detect_internal_category(*texts: str) -> str | None:
    joined = " | ".join(t for t in texts if t)
    for category, pattern in INTERNAL_CATEGORY_PATTERNS:
        if pattern.search(joined):
            return category
    return None


def extract_references(text: str) -> list[str]:
    """Pull invoice references from narrations/descriptions in canonical SAP form.

    Handles 'INV-2113', 'Inv 2113', 'INV2113' and 'SBC/897/26-27', 'SBC-897/26-27'.
    Mistyped years (e.g. /24-27) are returned as written; validation happens against SAP.
    """
    out: list[str] = []
    for m in re.finditer(r"\b([A-Za-z]{2,6})[/-](\d{3,5})/(\d{2}-\d{2})\b", text or ""):
        out.append(f"{m.group(1).upper()}/{m.group(2)}/{m.group(3)}")
    for m in re.finditer(r"\bINV[\s-]?(\d{4})(?P<tail>(?:\s*(?:,|and|&)\s*(?:INV[\s-]?)?\d{4}\b)*)", text or "", re.I):
        out.append(f"INV-{m.group(1)}")
        for num in re.findall(r"\d{4}", m.group("tail") or ""):
            out.append(f"INV-{num}")
    # Preserve first-seen order, drop duplicates.
    return list(dict.fromkeys(out))


def extract_cheque_no(text: str) -> str | None:
    m = re.search(r"\bch(?:e)?q(?:ue)?\s*(?:no\.?\s*)?(\d{4,8})\b", text or "", re.I)
    return m.group(1) if m else None


def _tokens(name: str) -> list[str]:
    # Drop parenthetical legal tags like '(P) Ltd' but keep '(Sri)' / '(Labour)' words.
    name = re.sub(r"\(\s*P\s*\)", " ", name or "", flags=re.I)
    return [t for t in norm_text(name).split() if t not in STOPWORDS and len(t) > 1 or (t not in STOPWORDS and t.isdigit())]


def _compact_variants(name: str) -> set[str]:
    raw = re.sub(r"\(\s*P\s*\)", " ", name or "", flags=re.I)
    no_paren = re.sub(r"\([^)]*\)", " ", raw)
    variants = set()
    for text in (raw, no_paren):
        all_toks = norm_text(text).split()
        toks = [t for t in all_toks if t not in STOPWORDS]
        if all_toks:
            # Keep legal tails (PVT LTD / LLP / AND) because bank truncates mid-word: 'PVT LT', 'BUILDERS L'.
            variants.add("".join(all_toks))
        if toks:
            variants.add("".join(toks))
            variants.add("".join(t for t in toks if t != "AND"))
    return {v for v in variants if len(v) >= 4}


def _initialisms(tokens: list[str]) -> set[str]:
    """Acronyms of 2..4 consecutive words (e.g. Owners Association -> OA)."""
    out = set()
    for i in range(len(tokens)):
        for size in (2, 3, 4):
            window = tokens[i : i + size]
            if len(window) == size:
                out.add("".join(w[0] for w in window if w))
    return out


def _name_score(alias: str, sap_name: str) -> float:
    """0..1 similarity tolerant of word order, abbreviations and compound words."""
    a_toks = [t for t in norm_text(alias).split() if t not in STOPWORDS]
    s_toks = [t for t in norm_text(sap_name).split() if t not in STOPWORDS]
    if not a_toks or not s_toks:
        return 0.0
    a_comp = "".join(a_toks)
    s_comp = "".join(s_toks)
    if a_comp == s_comp:
        return 1.0
    a_comp_noand = "".join(t for t in a_toks if t != "AND")
    s_comp_noand = "".join(t for t in s_toks if t != "AND")
    if a_comp_noand == s_comp_noand:
        return 0.98

    s_join = set(s_toks)
    s_inits = _initialisms([t for t in s_toks if t not in STOPWORDS])
    matched = 0
    for tok in a_toks:
        if tok == "AND":
            continue
        if tok in s_join:
            matched += 1
        elif len(tok) >= 3 and any(st.startswith(tok) or tok.startswith(st) for st in s_join if len(st) >= 3):
            matched += 0.9  # EDU~EDUCATIONAL, COMM~COMMERCIAL, PAINTERS~PAINTING, LABS~LABORATORIES
        elif len(tok) >= 2 and tok in s_inits:
            matched += 0.9  # OA ~ Owners Association
    coverage = matched / max(1, len([t for t in a_toks if t != "AND"]))
    seq = max(
        SequenceMatcher(None, a_comp, s_comp).ratio(),
        SequenceMatcher(None, " ".join(sorted(a_toks)), " ".join(sorted(s_toks))).ratio(),
    )
    return max(0.55 * coverage + 0.40 * seq if coverage >= 0.99 else 0.65 * coverage + 0.25 * seq, seq * 0.85)


def _distinctive_overlap(alias: str, sap_name: str) -> bool:
    a = {t for t in norm_text(alias).split() if t not in STOPWORDS | GENERIC_WORDS and len(t) >= 3}
    s = {t for t in norm_text(sap_name).split() if t not in STOPWORDS | GENERIC_WORDS and len(t) >= 3}
    for x in a:
        for y in s:
            if x == y or (min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x))):
                return True
    return False


@dataclass
class BankParse:
    category: str
    name_part: str
    refs: list[str]
    cheque_no: str | None
    is_part: bool = False


def parse_bank_description(desc: str, ref_no: str = "") -> BankParse:
    cat = detect_internal_category(desc)
    chq = None
    if ref_no and re.fullmatch(r"\d{4,8}", ref_no.strip()) and ("CHQ" in desc.upper() or "CLG" in desc.upper()):
        chq = ref_no.strip()
    chq = chq or extract_cheque_no(desc)
    refs = extract_references(desc)
    is_part = bool(re.search(r"\bPART(?:\s+PMT|\s+PAYMENT)?\b", desc, re.I))
    if cat:
        return BankParse(cat, "", refs, chq, is_part)

    m = BANK_LINE_RE.match(desc.strip())
    rest = m.group("rest") if m else desc
    if m and m.group("crdr") is None and m.group("mode").upper() in ("NEFT", "RTGS", "IMPS"):
        # Should not happen on valid statements; keep rest conservative.
        rest = desc.split("-", 2)[-1] if "-" in desc else desc

    # Strip trailing reference tokens from the (possibly mid-word truncated) party name.
    cleaned = rest
    cleaned = re.sub(r"\b[A-Za-z]{2,6}[/-]\d{3,5}/\d{2}-\d{2}\b", " ", cleaned)
    cleaned = re.sub(r"\bINV[\s-]?\d{4}\b", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\b[A-Za-z]{2,6}[/-]\d{3,5}\b", " ", cleaned)   # SBC-975, GPS/636
    cleaned = re.sub(r"\b[A-Za-z]{2,6}\d{3,5}\b", " ", cleaned)       # HEH712, INV2110
    cleaned = re.sub(r"\b[A-Za-z]/\d+\b", " ", cleaned)
    cleaned = re.sub(r"\s+\d{1,5}\b", " ", cleaned)                   # trailing ' 636' / ' 901'
    cleaned = re.sub(r"\s+\d{1,3}$", "", cleaned)                     # truncated ref at very end ('SBC-990 99')
    cleaned = re.sub(r"\b(PART(?:\s+(?:PMT|PAYMENT))?|TDS|AGAINST|BILL\s+NO)\b.*$", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+\d{1,4}\b", " ", cleaned)
    name_part = " ".join(re.findall(r"[A-Za-z.&]+", cleaned)).strip(" .")
    return BankParse("party", name_part, refs, chq, is_part)


def resolve_parties(conn: sqlite3.Connection) -> dict:
    parties = {
        r["party_id"]: dict(r)
        for r in conn.execute("SELECT party_id, name, kind FROM parties ORDER BY party_id")
    }
    # Learn each vendor's normal bill prefix from well-formed SAP references (>=3 rows preferred).
    prefix_votes: dict[str, Counter] = defaultdict(Counter)
    for r in conn.execute("SELECT party_id, reference, ref_prefix FROM invoices"):
        if re.fullmatch(r"[A-Z]{2,6}/\d{3,5}/\d{2}-\d{2}", r["reference"]):
            prefix_votes[r["ref_prefix"]][r["party_id"]] += 1
    prefix_to_party = {}
    for prefix, counts in prefix_votes.items():
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if len(top) == 1 or top[0][1] > top[1][1]:
            prefix_to_party[prefix] = top[0][0]

    # --- 2a. Tally ledgers ---
    tally_map: dict[str, tuple[str | None, str, str]] = {}
    low_confidence = []
    ledgers = [r[0] for r in conn.execute("SELECT DISTINCT ledger FROM vouchers ORDER BY ledger")]
    for ledger in ledgers:
        sample_narr = conn.execute(
            "SELECT narration FROM vouchers WHERE ledger = ? LIMIT 20", (ledger,)
        ).fetchall()
        joined_narr = " ".join(r[0] for r in sample_narr)
        cat = detect_internal_category(ledger, joined_narr)
        if cat:
            tally_map[ledger] = (None, cat, f"Internal book category: {cat}")
            continue

        # Bill-prefix evidence on this ledger's rows.
        pref_hits = Counter()
        for (narr,) in sample_narr:
            for ref in extract_references(narr):
                pref = ref.split("/")[0]
                if "/" in ref and pref in prefix_to_party:
                    pref_hits[prefix_to_party[pref]] += 1

        scored = []
        for pid, p in parties.items():
            sc = _name_score(ledger, p["name"])
            if _distinctive_overlap(ledger, p["name"]):
                sc += 0.05
            if pref_hits and pref_hits[pid] == max(pref_hits.values()) and list(pref_hits.values()).count(pref_hits[pid]) == 1:
                sc += 0.25
            scored.append((sc, pid))
        scored.sort(reverse=True)
        best_sc, best_pid = scored[0]
        second_sc = scored[1][0] if len(scored) > 1 else 0.0
        if best_sc >= 0.72 and (best_sc - second_sc >= 0.06 or (pref_hits and best_sc >= 0.60)):
            kind = parties[best_pid]["kind"]
            rule = f"Name match '{ledger}' -> {parties[best_pid]['name']} ({kind}, score {best_sc:.2f})"
            if pref_hits:
                rule += f"; bill prefix -> {best_pid}"
            tally_map[ledger] = (best_pid, "party", rule)
        else:
            low_confidence.append((ledger, best_pid, round(best_sc, 3), round(second_sc, 3)))
            tally_map[ledger] = (None, "unresolved", f"Ambiguous ledger '{ledger}'")

    conn.executemany(
        "INSERT OR REPLACE INTO party_aliases(source, alias, party_id, category, rule) VALUES ('tally',?,?,?,?)",
        [(led, pid, cat, rule) for led, (pid, cat, rule) in tally_map.items()],
    )
    conn.execute(
        """UPDATE vouchers SET party_id = (SELECT party_id FROM party_aliases a
             WHERE a.source='tally' AND a.alias = vouchers.ledger),
             category = COALESCE((SELECT category FROM party_aliases a
             WHERE a.source='tally' AND a.alias = vouchers.ledger), 'party')"""
    )

    # --- 2b. Bank descriptions: match against SAP names + confirmed Tally aliases ---
    alias_variants: list[tuple[str, str, str]] = []  # (pid, variant, label)
    for pid, p in parties.items():
        for v in _compact_variants(p["name"]):
            alias_variants.append((pid, v, p["name"]))
    for led, (pid, cat, _) in tally_map.items():
        if pid and cat == "party":
            for v in _compact_variants(led):
                alias_variants.append((pid, v, led))

    bank_unresolved = []
    parsed_cache: dict[str, BankParse] = {}
    bank_rows = conn.execute("SELECT txn_id, description, ref_no, direction, amount_paise FROM bank_lines ORDER BY seq_no").fetchall()
    for b in bank_rows:
        desc, ref_no = b["description"], b["ref_no"]
        bp = parse_bank_description(desc, ref_no)
        parsed_cache[b["txn_id"]] = bp
        if bp.category != "party":
            conn.execute(
                "UPDATE bank_lines SET category = ?, party_id = NULL WHERE txn_id = ?",
                (bp.category, b["txn_id"]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO party_aliases(source, alias, party_id, category, rule) VALUES ('bank',?,?,?,?)",
                (desc, None, bp.category, f"Description pattern -> {bp.category}"),
            )
            continue

        raw_toks = norm_text(bp.name_part).split()
        query_full = "".join(raw_toks)
        query_toks = [t for t in raw_toks if t not in STOPWORDS]
        query = "".join(t for t in query_toks if t != "AND")
        best: list[tuple[int, str]] = []
        if len(query_full) >= 4:
            for pid, variant, label in alias_variants:
                # Full-token prefix handles mid-word legal tails: 'PVT LT', 'BUILDERS L', 'FABRICATION AN'.
                if variant.startswith(query_full):
                    best.append((len(query_full), pid))
                # Stopword-stripped prefix handles 'COASTAL FABRICATION AN' -> 'COASTAL FABRICATION [AND]'.
                elif len(query) >= 4 and variant.startswith(query):
                    best.append((len(query) - 1, pid))
                elif len(query) > len(variant) + 2 and query.startswith(variant):
                    best.append((len(variant) - 1, pid))
        if best:
            by_pid = {}
            for mlen, pid in best:
                by_pid[pid] = max(by_pid.get(pid, 0), mlen)
            ranked = sorted(by_pid.items(), key=lambda kv: (-kv[1], kv[0]))
            top_pid, top_len = ranked[0][0], ranked[0][1]
            second_len = ranked[1][1] if len(ranked) > 1 else 0
            # A bare generic prefix (e.g. 'SRI') is not enough; require distinctive length and margin.
            if top_len >= 6 and (second_len == 0 or top_len >= second_len + 2):
                rule = f"Truncated bank name '{bp.name_part}' prefix-matches {parties[top_pid]['name']}"
                conn.execute("UPDATE bank_lines SET party_id = ?, category = 'party' WHERE txn_id = ?", (top_pid, b["txn_id"]))
                conn.execute(
                    "INSERT OR REPLACE INTO party_aliases(source, alias, party_id, category, rule) VALUES ('bank',?,?,?,?)",
                    (desc, top_pid, "party", rule),
                )
                continue
        # Reference-prefix fallback when name was over-truncated but full bill ref is present.
        ref_pids = {
            r[0]
            for ref in bp.refs
            for r in conn.execute("SELECT party_id FROM invoices WHERE reference = ?", (ref,))
        }
        if len(ref_pids) == 1:
            pid = next(iter(ref_pids))
            conn.execute("UPDATE bank_lines SET party_id = ?, category = 'party' WHERE txn_id = ?", (pid, b["txn_id"]))
            conn.execute(
                "INSERT OR REPLACE INTO party_aliases(source, alias, party_id, category, rule) VALUES ('bank',?,?,?,?)",
                (desc, pid, "party", "Resolved via full SAP reference in bank description"),
            )
        else:
            bank_unresolved.append((b["txn_id"], desc, bp.name_part))
            conn.execute("UPDATE bank_lines SET party_id = NULL, category = 'unresolved' WHERE txn_id = ?", (b["txn_id"],))

    tds_summary = learn_tds_rates(conn)
    return {
        "sap_parties": len(parties),
        "tally_ledgers": len(tally_map),
        "tally_party_ledgers": sum(1 for v in tally_map.values() if v[1] == "party"),
        "tally_unresolved": low_confidence,
        "bank_unresolved": bank_unresolved,
        "tds_rates": tds_summary,
        "parsed_bank": parsed_cache,
    }


def learn_tds_rates(conn: sqlite3.Connection) -> dict:
    """Vote for each party's TDS rate using unambiguous full bill references.

    A voucher votes only when its single/multi referenced open-or-closed invoices
    explain the voucher amount under exactly one candidate rate (within Rs 1).
    """
    inv_by_ref = {
        r["reference"]: dict(r)
        for r in conn.execute("SELECT * FROM invoices")
    }
    votes: dict[str, Counter] = defaultdict(Counter)
    for v in conn.execute(
        """SELECT voucher_no, txn_date, ledger, narration, amount_paise, party_id, eff_direction
           FROM vouchers WHERE category = 'party' AND party_id IS NOT NULL AND voucher_type != 'Journal'"""
    ):
        pid = v["party_id"]
        refs = extract_references(v["narration"])
        if not refs:
            continue
        invs = [inv_by_ref[r] for r in dict.fromkeys(refs) if r in inv_by_ref and inv_by_ref[r]["party_id"] == pid]
        if len(invs) != len(set(refs)) or not invs:
            continue  # mistyped or foreign reference: not clean evidence
        if any(inv["posting_date"] > v["txn_date"] for inv in invs):
            continue
        if len(invs) == 1 and "part" in v["narration"].lower() and v["amount_paise"] < invs[0]["gross_paise"]:
            # Could be part payment; only counts if it equals full net-of-TDS.
            pass
        matching_rates = []
        for rate in CANDIDATE_TDS_RATES:
            expected = sum(expected_cash_paise(i["net_paise"], i["gross_paise"], rate) for i in invs)
            if abs(expected - v["amount_paise"]) <= ROUNDING_TOLERANCE_PAISE:
                matching_rates.append(rate)
        if len(matching_rates) == 1:
            votes[pid][matching_rates[0]] += 1

    summary = {}
    for p in conn.execute("SELECT party_id, name, kind FROM parties ORDER BY party_id"):
        pid = p["party_id"]
        vc = votes.get(pid, Counter())
        if vc:
            top = sorted(vc.items(), key=lambda kv: (-kv[1], kv[0]))
            rate, n = top[0]
            evidence = f"learned from {n} referenced voucher(s)"
            if len(top) > 1:
                evidence += f"; votes: { {str(k): v for k, v in vc.items()} }"
        else:
            rate = None
            evidence = "no full referenced payment yet; rate tested on first payment"
        conn.execute(
            "UPDATE parties SET tds_rate = ?, tds_evidence = ? WHERE party_id = ?",
            (str(rate) if rate is not None else None, evidence, pid),
        )
        summary[pid] = {"name": p["name"], "rate": str(rate) if rate is not None else None, "evidence": evidence}
    return summary


def party_rate(conn: sqlite3.Connection, party_id: str) -> Decimal | None:
    row = conn.execute("SELECT tds_rate FROM parties WHERE party_id = ?", (party_id,)).fetchone()
    return Decimal(row[0]) if row and row[0] is not None else None
