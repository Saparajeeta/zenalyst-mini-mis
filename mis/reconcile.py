"""Step 3: multi-pass reconciliation SAP <-> Tally <-> Bank.

Design rules:
- Surest evidence goes first (cheque no / full reference + amount), then exact
  amount + party + date window, then group sums, then small amount differences.
- Every pass only consumes records that are still free (1:1 capacity enforced;
  group passes are explicit).
- A tie between equally good candidates is marked 'review', never guessed.
- Every link stores both a machine rule name and a plain-English reason.
"""

from __future__ import annotations

import itertools
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .common import (
    ROUNDING_TOLERANCE_PAISE,
    RUPEE_PAISE,
    expected_cash_paise,
    format_indian,
    month_key,
    norm_text,
)
from .parties import (
    CANDIDATE_TDS_RATES,
    extract_cheque_no,
    extract_references,
    parse_bank_description,
)

# Date windows (bank_date - tally_date, in days).
ELEC_LAG_MIN, ELEC_LAG_MAX = -4, 3   # observed: -4 (late book entry) to +2; buffer +3
CHEQUE_LAG_MIN, CHEQUE_LAG_MAX = -1, 7  # observed: +4 to +6 days clearing
DUPLICATE_WINDOW_DAYS = 7
MISMATCH_MAX_PAISE = 100 * RUPEE_PAISE  # Rs 100 covers bank fees (<= Rs 29.50) and digit typos (Rs 18)
MAX_GROUP_SIZE = 4
SUBSET_POOL_LIMIT = 18


@dataclass
class Invoice:
    doc_no: str
    party_id: str
    doc_type: str
    posting: date
    due: date
    reference: str
    ref_prefix: str
    ref_number: str
    net: int
    gross: int
    expected: int | None  # cash net of TDS; None if party rate not yet learned
    allocated: int = 0

    @property
    def remaining(self) -> int | None:
        return None if self.expected is None else max(0, self.expected - self.allocated)

    def is_open(self) -> bool:
        return self.remaining is None or self.remaining > ROUNDING_TOLERANCE_PAISE


@dataclass
class Voucher:
    vno: str
    txn_date: date
    vtype: str
    ledger: str
    narration: str
    direction: str
    eff_direction: str
    amount: int
    party_id: str | None
    category: str
    seq: int
    refs: list[str] = field(default_factory=list)
    chq_no: str | None = None
    part_hint: bool = False
    dup_of: str | None = None


@dataclass
class BankLine:
    tid: str
    txn_date: date
    description: str
    ref_no: str
    direction: str
    amount: int
    party_id: str | None
    category: str
    seq: int
    is_cheque: bool
    refs: list[str] = field(default_factory=list)
    chq_no: str | None = None
    part_hint: bool = False


@dataclass
class Link:
    lsrc: str
    lid: str
    rsrc: str
    rid: str
    mtype: str
    confidence: float
    rule: str
    reason: str


@dataclass
class Mismatch:
    voucher_nos: list[str]
    bank_id: str
    book_sum: int
    bank_amount: int
    group_vouchers: list[str]

    @property
    def diff(self) -> int:
        return self.book_sum - self.bank_amount


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _find_subsets(items: list[tuple[str, int]], target: int, tol: int = 0, max_size: int = MAX_GROUP_SIZE, telemetry: dict | None = None) -> list[tuple[str, ...]]:
    """Bounded exact subset-sum for positive amounts, deterministic order.

    Prunes any item whose value alone exceeds target + tol (all amounts > 0).
    Caps results at 2 distinct solutions: 1 = unique, 2 = ambiguous (stop early).
    """
    eligible = [(k, v) for k, v in items if 0 < v <= target + tol]
    if telemetry is not None:
        telemetry["subset_calls"] = telemetry.get("subset_calls", 0) + 1
        telemetry["subset_max_eligible"] = max(telemetry.get("subset_max_eligible", 0), len(eligible))
        if len(eligible) > SUBSET_POOL_LIMIT:
            telemetry["subset_pool_capped"] = telemetry.get("subset_pool_capped", 0) + 1
    pool = eligible[:SUBSET_POOL_LIMIT]
    # Ascending order: once val > remaining target, every later item is larger too -> safe to break.
    pool.sort(key=lambda kv: (kv[1], kv[0]))
    solutions: list[tuple[str, ...]] = []
    seen = set()
    n = len(pool)
    for size in range(2, min(max_size, n) + 1):
        def dfs(start: int, left: int, rem_target: int, chosen: list[str]) -> None:
            if len(solutions) >= 2:
                return
            if left == 0:
                if abs(rem_target) <= tol:
                    key = tuple(sorted(chosen))
                    if key not in seen:
                        seen.add(key)
                        solutions.append(key)
                return
            if rem_target < -tol:
                return
            for idx in range(start, n - left + 1):
                k, val = pool[idx]
                if val > rem_target + tol:
                    break  # pool is ascending: no later item can fit either
                chosen.append(k)
                dfs(idx + 1, left - 1, rem_target - val, chosen)
                chosen.pop()
                if len(solutions) >= 2:
                    return
        dfs(0, size, target, [])
    return solutions


def _routine_charge(desc: str) -> bool:
    u = desc.upper()
    return u.startswith(("RTGS CHGS", "NEFT CHGS", "IMPS CHGS", "SMS ALERT CHGS"))


def reconcile_all(conn: sqlite3.Connection) -> dict:
    invoices = _load_invoices(conn)
    vouchers = _load_vouchers(conn)
    banks = _load_banks(conn)

    links: dict[tuple[str, str, str, str], Link] = {}
    allocations: list[tuple[str, str, int, int]] = []
    mismatches: list[Mismatch] = []
    review_notes: dict[tuple[str, str], str] = {}
    stats: dict[str, int] = defaultdict(int, subset_calls=0, subset_max_eligible=0, subset_pool_capped=0)

    used_v: set[str] = set()
    used_b: set[str] = set()

    def add_link(link: Link) -> None:
        key = (link.lsrc, link.lid, link.rsrc, link.rid)
        if key not in links:
            links[key] = link
            stats[link.rule] += 1

    def in_window(lag: int, cheque: bool) -> bool:
        if cheque:
            return CHEQUE_LAG_MIN <= lag <= CHEQUE_LAG_MAX
        return ELEC_LAG_MIN <= lag <= ELEC_LAG_MAX

    # Pre-pass: identical book copies (same counterparty, amount, direction and
    # same reference set or identical narration within 7 days) outnumbering bank
    # support: keep earliest voucher, mark later copies as duplicates up front.
    _premark_identical_duplicates(vouchers, banks, in_window, stats)

    # ------------------------------------------------------------------
    # Pass B0: exact Tally <-> Bank candidates (1:1 capacity), surest first.
    # Wrong-side vouchers (booked Dr/Cr opposite to narration) wait for B5.
    # ------------------------------------------------------------------
    def is_normal_voucher(v: Voucher) -> bool:
        if v.vtype == "Journal" or v.direction != v.eff_direction or v.category == "unresolved":
            return False
        if v.category == "party":
            return v.party_id is not None
        return True

    normal_v = [v for v in vouchers.values() if is_normal_voucher(v) and not v.dup_of]
    normal_b = [b for b in banks.values() if b.category != "unresolved"]

    # B1: cheque number + amount (strongest bank-side key).
    v_by_chq: dict[tuple[str, int], list[Voucher]] = defaultdict(list)
    b_by_chq: dict[tuple[str, int], list[BankLine]] = defaultdict(list)
    for v in normal_v:
        if v.chq_no:
            v_by_chq[(v.chq_no, v.amount)].append(v)
    for b in normal_b:
        if b.chq_no:
            b_by_chq[(b.chq_no, b.amount)].append(b)
    for key in sorted(set(v_by_chq) & set(b_by_chq)):
        vs, bs = v_by_chq[key], b_by_chq[key]
        pairs = [
            (v, b) for v in vs for b in bs
            if _same_counterparty(v, b) and v.eff_direction == b.direction
            and in_window((b.txn_date - v.txn_date).days, True)
        ]
        if len(pairs) == 1:
            v, b = pairs[0]
            used_v.add(v.vno); used_b.add(b.tid)
            add_link(Link("tally", v.vno, "bank", b.tid, "exact", 1.0, "B1_cheque_number",
                          f"Same amount, party and date window; cheque {key[0]}"))

    # B2: exact amount + party/category + direction + tight date window, mutual unique / closest.
    free_v = [v for v in normal_v if v.vno not in used_v]
    free_b = [b for b in normal_b if b.tid not in used_b]
    b_index: dict[tuple[str, str, int], list[BankLine]] = defaultdict(list)
    for b in free_b:
        cp = b.party_id if b.category == "party" else f"cat:{b.category}"
        b_index[(cp or "none", b.direction, b.amount)].append(b)

    cand_v: dict[str, list[tuple[int, BankLine]]] = defaultdict(list)
    cand_b: dict[str, list[tuple[int, Voucher]]] = defaultdict(list)
    for v in free_v:
        cp = v.party_id if v.category == "party" else f"cat:{v.category}"
        for b in b_index.get((cp or "none", v.eff_direction, v.amount), []):
            lag = (b.txn_date - v.txn_date).days
            if in_window(lag, b.is_cheque or bool(v.chq_no)):
                score = abs(lag)
                cand_v[v.vno].append((score, b))
                cand_b[b.tid].append((score, v))

    # Iterate mutual-best (unique closest on both sides); ties stay unmatched for review.
    for v in sorted(free_v, key=lambda x: (x.txn_date, x.vno)):
        if v.vno in used_v:
            continue
        vc = [(s, b) for s, b in cand_v[v.vno] if b.tid not in used_b]
        if not vc:
            continue
        vc.sort(key=lambda sb: (sb[0], sb[1].txn_date, sb[1].tid))
        best_s, best_b = vc[0]
        if len(vc) > 1 and vc[1][0] == best_s:
            continue  # two bank lines equally close: do not guess yet
        bc = [(s, x) for s, x in cand_b[best_b.tid] if x.vno not in used_v]
        bc.sort(key=lambda sx: (sx[0], sx[1].txn_date, sx[1].vno))
        if bc[0][1].vno != v.vno:
            continue
        if len(bc) > 1 and bc[1][0] == bc[0][0]:
            continue
        used_v.add(v.vno); used_b.add(best_b.tid)
        rule = "B2_internal_exact" if v.category != "party" else "B2_exact_amount_party_date"
        add_link(Link("tally", v.vno, "bank", best_b.tid, "exact", 1.0, rule,
                      "Same amount, party and date window"))

    # ------------------------------------------------------------------
    # Pass D: SAP <-> Tally in voucher date order (handles part payments).
    # Runs before group Tally<->Bank so SAP refs can inform receipt groups.
    # ------------------------------------------------------------------
    _match_sap_to_tally(conn, invoices, vouchers, banks, links, used_v, allocations, review_notes, stats)

    # ------------------------------------------------------------------
    # Pass B3: group sums (2..4 vouchers -> one bank line, or reverse).
    # ------------------------------------------------------------------
    _match_tb_groups(vouchers, banks, links, used_v, used_b, in_window, add_link, stats)

    # ------------------------------------------------------------------
    # Duplicate detection: an unlinked copy of an already bank-linked voucher
    # (same party, direction, amount and same reference set or narration <=7d).
    # ------------------------------------------------------------------
    _mark_duplicates(vouchers, used_v, stats)

    # ------------------------------------------------------------------
    # Pass B4: small amount differences (bank fee withheld / digit typo).
    # Only considers non-duplicate, still-unlinked records.
    # ------------------------------------------------------------------
    _match_tb_mismatches(vouchers, banks, links, used_v, used_b, in_window, add_link, mismatches)

    # ------------------------------------------------------------------
    # Pass B5: wrong-side book entry (e.g. vendor payment booked as Receipt).
    # Link as 'review' so a human confirms; never silently flip raw books.
    # ------------------------------------------------------------------
    for v in vouchers.values():
        if v.vno in used_v or v.dup_of or v.direction == v.eff_direction or v.vtype == "Journal":
            continue
        cands = [
            b for b in banks.values()
            if b.tid not in used_b and b.direction == v.eff_direction
            and b.amount == v.amount and b.party_id == v.party_id and v.party_id is not None
            and in_window((b.txn_date - v.txn_date).days, b.is_cheque)
        ]
        if len(cands) == 1:
            b = cands[0]
            used_v.add(v.vno); used_b.add(b.tid)
            add_link(Link("tally", v.vno, "bank", b.tid, "review", 0.5, "B5_wrong_side_book_entry",
                          f"Booked {v.vtype}/{v.direction} but narration and bank {b.direction} show {v.eff_direction}"))
            review_notes[("tally", v.vno)] = (
                f"Booked as {v.vtype} (bank {v.direction}) on {v.ledger} for Rs {format_indian(v.amount)}, "
                f"but narration says '{v.narration}' and bank {b.tid} is {b.direction}; "
                f"book balance is off by Rs {format_indian(2 * v.amount)} until reversed"
            )

    # ------------------------------------------------------------------
    # Pass C: Journals (monthly bank-charge bundle, FD interest, others).
    # ------------------------------------------------------------------
    _match_journals(vouchers, banks, links, used_v, used_b, add_link, stats)

    # Any voucher that got SAP allocations only after B-passes? Re-run SAP pass on
    # remaining free party vouchers so group bank refs can help if needed.
    _match_sap_to_tally(conn, invoices, vouchers, banks, links, used_v, allocations, review_notes, stats, final=True)

    _persist(conn, links, allocations, vouchers, mismatches, review_notes)
    stats["total_links"] = len(links)
    stats["sap_tally_links"] = sum(1 for l in links.values() if l.lsrc == "sap")
    stats["tally_bank_links"] = sum(1 for l in links.values() if l.lsrc == "tally")
    return dict(stats)


def _same_counterparty(v: Voucher, b: BankLine) -> bool:
    if v.category == "party" and b.category == "party":
        return v.party_id is not None and v.party_id == b.party_id
    return v.category == b.category and v.category not in ("party", "unresolved")


def _load_invoices(conn: sqlite3.Connection) -> dict[str, Invoice]:
    rates = {r["party_id"]: Decimal(r["tds_rate"]) for r in conn.execute("SELECT party_id, tds_rate FROM parties WHERE tds_rate IS NOT NULL")}
    out = {}
    for r in conn.execute("SELECT * FROM invoices ORDER BY posting_date, doc_no"):
        rate = rates.get(r["party_id"])
        exp = expected_cash_paise(r["net_paise"], r["gross_paise"], rate) if rate is not None else None
        out[r["doc_no"]] = Invoice(
            r["doc_no"], r["party_id"], r["doc_type"], _d(r["posting_date"]), _d(r["due_date"]),
            r["reference"], r["ref_prefix"], r["ref_number"], r["net_paise"], r["gross_paise"], exp,
        )
    return out


def _load_vouchers(conn: sqlite3.Connection) -> dict[str, Voucher]:
    out = {}
    for r in conn.execute("SELECT * FROM vouchers ORDER BY txn_date, voucher_no"):
        narr = r["narration"]
        out[r["voucher_no"]] = Voucher(
            r["voucher_no"], _d(r["txn_date"]), r["voucher_type"], r["ledger"], narr,
            r["direction"], r["eff_direction"] or r["direction"], r["amount_paise"],
            r["party_id"], r["category"], r["source_row"],
            refs=extract_references(narr), chq_no=extract_cheque_no(narr),
            part_hint=bool(re.search(r"\bpart(?:\s+payment)?\b", narr, re.I)),
        )
    return out


def _load_banks(conn: sqlite3.Connection) -> dict[str, BankLine]:
    out = {}
    for r in conn.execute("SELECT * FROM bank_lines ORDER BY txn_date, txn_id"):
        bp = parse_bank_description(r["description"], r["ref_no"])
        is_chq = r["description"].upper().startswith(("CHQ PAID", "CLG ", "CHQ ")) or bool(bp.cheque_no)
        out[r["txn_id"]] = BankLine(
            r["txn_id"], _d(r["txn_date"]), r["description"], r["ref_no"], r["direction"],
            r["amount_paise"], r["party_id"], r["category"], r["seq_no"], is_chq,
            refs=bp.refs, chq_no=bp.cheque_no, part_hint=bp.is_part,
        )
    return out


def _match_sap_to_tally(conn, invoices, vouchers, banks, links, used_v, allocations, review_notes, stats, final: bool = False) -> None:
    by_party: dict[str, list[Invoice]] = defaultdict(list)
    by_ref: dict[str, Invoice] = {}
    for inv in invoices.values():
        by_party[inv.party_id].append(inv)
        by_ref[inv.reference] = inv
    for lst in by_party.values():
        lst.sort(key=lambda i: (i.due, i.posting, i.doc_no))

    already_linked_v = {l.rid for l in links.values() if l.lsrc == "sap" and l.mtype != "review"}
    allocated_docs = {doc for doc, _, _, conf in allocations if conf}

    def v_bank_refs(vno: str) -> tuple[list[str], bool]:
        refs, part = [], False
        for l in links.values():
            if l.lsrc == "tally" and l.lid == vno and l.rsrc == "bank":
                b = banks[l.rid]
                refs.extend(b.refs)
                part = part or b.part_hint
        return list(dict.fromkeys(refs)), part

    def commit(v: Voucher, chosen: list[tuple[Invoice, int]], mtype: str, conf: float, rule: str, base_reason: str) -> None:
        for inv, amt in chosen:
            is_part = amt < (inv.remaining or amt) - ROUNDING_TOLERANCE_PAISE or inv.allocated > 0
            if mtype != "review":
                inv.allocated += amt
                allocations.append((inv.doc_no, v.vno, amt, 1))
                already_linked_v.add(v.vno)
            reason = base_reason + ("; part payment" if is_part else "")
            key = ("sap", inv.doc_no, "tally", v.vno)
            if key not in links:
                links[key] = Link("sap", inv.doc_no, "tally", v.vno, mtype, conf, rule, reason)
                stats[rule] += 1

    for v in sorted(vouchers.values(), key=lambda x: (x.txn_date, x.vno)):
        if v.vno in already_linked_v or v.dup_of or v.vtype == "Journal":
            continue
        if v.category != "party" or not v.party_id:
            continue
        wrong_side = v.direction != v.eff_direction
        if wrong_side and not final:
            continue
        want_type = "Sales" if v.eff_direction == "in" else "Purchase"
        pool = [
            i for i in by_party[v.party_id]
            if i.doc_type == want_type and i.posting <= v.txn_date and i.is_open()
        ]
        if not pool:
            continue

        brefs, bpart = v_bank_refs(v.vno)
        part_hint = v.part_hint or bpart

        # D1: valid full references in Tally narration.
        narr_refs = list(dict.fromkeys(v.refs))
        valid = [by_ref[r] for r in narr_refs if r in by_ref and by_ref[r].party_id == v.party_id and by_ref[r] in pool]
        if narr_refs and len(valid) == len(narr_refs) and not wrong_side:
            rem_sum = sum(i.remaining or 0 for i in valid)
            if abs(rem_sum - v.amount) <= ROUNDING_TOLERANCE_PAISE:
                chosen = [(i, i.remaining or 0) for i in valid]
                refs_txt = ", ".join(i.reference for i in valid)
                commit(v, chosen, "exact", 1.0, "D1_reference_full", f"Reference {refs_txt} in narration")
                continue
            if len(valid) == 1:
                inv = valid[0]
                rem = inv.remaining or 0
                if v.amount < rem - ROUNDING_TOLERANCE_PAISE:
                    if part_hint or _looks_like_part(v.amount, rem):
                        commit(v, [(inv, v.amount)], "exact", 1.0, "D1_reference_part",
                               f"Reference {inv.reference} in narration")
                        continue
                elif v.amount - rem <= MISMATCH_MAX_PAISE:
                    # Small over-recording typo in Tally (e.g. transposed paise); link exact, settle full need.
                    commit(v, [(inv, rem)], "exact", 1.0, "D1_reference_amount_typo",
                           f"Reference {inv.reference} in narration")
                    continue

        # If narration refs exist but are mistyped/foreign, D2-D5 resolve on party+amount+date.
        if wrong_side:
            continue

        # D2: unique single open invoice whose net-of-TDS (or part balance) equals voucher amount.
        singles = [i for i in pool if i.remaining is not None and abs(i.remaining - v.amount) <= ROUNDING_TOLERANCE_PAISE]
        if not singles:
            # Unseen party with no learned rate yet: test statutory rates without guessing between parties.
            unknown = [i for i in pool if i.remaining is None]
            for i in unknown:
                hit_rates = [
                    r for r in CANDIDATE_TDS_RATES
                    if abs(expected_cash_paise(i.net, i.gross, r) - v.amount) <= ROUNDING_TOLERANCE_PAISE
                ]
                if len(hit_rates) == 1:
                    i.expected = expected_cash_paise(i.net, i.gross, hit_rates[0])
                    singles.append(i)
        # Prefer invoice corroborated by bank reference when more than one fits.
        singles = _prefer_ref_candidates(singles, brefs + narr_refs)
        if len(singles) == 1:
            inv = singles[0]
            commit(v, [(inv, inv.remaining or 0)], "fuzzy", 0.85, "D2_single_net_of_tds",
                   "Party, amount (net of TDS) and date")
            continue
        if len(singles) > 1:
            _flag_review(v, singles, links, review_notes, stats, "Multiple open invoices have the same net-of-TDS amount")
            continue

        # D3: multi-invoice voucher (2..4 open invoices sum to voucher amount).
        known_pool = [i for i in pool if i.remaining is not None]
        subsets = _find_subsets([(i.doc_no, i.remaining) for i in known_pool], v.amount, tol=ROUNDING_TOLERANCE_PAISE, telemetry=stats)
        if len(subsets) > 1:
            subsets = _prefer_ref_subsets(subsets, by_ref, brefs + narr_refs)
        if len(subsets) == 1:
            chosen = [(by_doc(by_party, v.party_id, d), by_doc(by_party, v.party_id, d).remaining or 0) for d in subsets[0]]
            commit(v, chosen, "fuzzy", 0.85, "D3_multi_invoice_sum", "Party, amount (net of TDS) and date")
            continue
        if len(subsets) > 1:
            cands = [by_doc(by_party, v.party_id, d) for d in sorted(set().union(*map(set, subsets)))]
            _flag_review(v, cands, links, review_notes, stats, "More than one invoice combination sums to voucher amount")
            continue

        # D4: first leg of a part payment without a usable reference.
        if part_hint:
            part_cands = [i for i in known_pool if v.amount < (i.remaining or 0) and _looks_like_part(v.amount, i.remaining or 0)]
            part_cands = _prefer_ref_candidates(part_cands, brefs + narr_refs)
            if len(part_cands) == 1:
                commit(v, [(part_cands[0], v.amount)], "fuzzy", 0.85, "D4_part_payment",
                       "Party, amount (net of TDS) and date; part payment")
                continue

        # D5: small short/over difference against a unique open invoice (typo).
        near = [i for i in known_pool if 0 < abs((i.remaining or 0) - v.amount) <= MISMATCH_MAX_PAISE]
        near = [i for i in near if abs((i.remaining or 0) - v.amount) <= max(MISMATCH_MAX_PAISE // 100, (i.remaining or 0) // 1000)]
        if len(near) == 1:
            inv = near[0]
            commit(v, [(inv, min(v.amount, inv.remaining or 0))], "fuzzy", 0.80, "D5_amount_near_typo",
                   "Party, date and amount within small tolerance")


def by_doc(by_party: dict[str, list[Invoice]], pid: str, doc_no: str) -> Invoice:
    for i in by_party[pid]:
        if i.doc_no == doc_no:
            return i
    raise KeyError(doc_no)


def _looks_like_part(amount: int, remaining: int) -> bool:
    """First part legs are whole-Rs-100 chunks covering ~20-90% of net-of-TDS."""
    if amount <= 0 or remaining <= 0 or amount >= remaining:
        return False
    if amount % (100 * RUPEE_PAISE) != 0:
        return False
    ratio = amount / remaining
    return 0.20 <= ratio <= 0.92 and (remaining - amount) > RUPEE_PAISE


def _ref_similarity(inv: Invoice, refs: list[str]) -> bool:
    """True when a ref points to this invoice or shares its number with a minor typo."""
    for r in refs:
        if r == inv.reference:
            return True
        nums = re.findall(r"\d{3,4}", r.split("/")[0] if "/" not in r else r)
        if inv.ref_number and any(n[-3:] == inv.ref_number[-3:] and n != inv.ref_number for n in nums):
            # Same bill digits with wrong prefix/year or single leading-digit typo (e.g. 3259 vs 2259).
            if "/" in r and r.split("/")[0].upper() == inv.ref_prefix:
                return True
            if r.startswith("INV-") and inv.ref_prefix == "INV" and r[-3:] == inv.ref_number[-3:]:
                return True
    return False


def _prefer_ref_candidates(cands: list[Invoice], refs: list[str]) -> list[Invoice]:
    if len(cands) <= 1 or not refs:
        return cands
    hinted = [i for i in cands if _ref_similarity(i, refs)]
    return hinted if len(hinted) == 1 else cands


def _prefer_ref_subsets(subsets: list[tuple[str, ...]], by_ref: dict[str, Invoice], refs: list[str]):
    if len(subsets) <= 1 or not refs:
        return subsets
    # Map doc_no -> reference via by_ref once.
    ref_to_doc = {inv.reference: inv.doc_no for inv in by_ref.values()}
    doc_to_inv = {inv.doc_no: inv for inv in by_ref.values()}
    scored = []
    for sub in subsets:
        invs = [doc_to_inv[d] for d in sub]
        hit = sum(1 for inv in invs if _ref_similarity(inv, refs))
        scored.append((hit, sub))
    best_hit = max(h for h, _ in scored)
    best = [s for h, s in scored if h == best_hit and best_hit > 0]
    return best if best else subsets


def _flag_review(v: Voucher, cands: list[Invoice], links, review_notes, stats, why: str) -> None:
    for inv in cands[:6]:
        key = ("sap", inv.doc_no, "tally", v.vno)
        if key not in links:
            links[key] = Link("sap", inv.doc_no, "tally", v.vno, "review", 0.4, "D_review_ambiguous",
                              f"{why}: candidate {inv.reference}")
            stats["D_review_ambiguous"] += 1
    review_notes[("tally", v.vno)] = f"{why} for {v.vno} ({v.ledger}, Rs {format_indian(v.amount)})"


def _match_tb_groups(vouchers, banks, links, used_v, used_b, in_window, add_link, telemetry: dict | None = None) -> None:
    # Many vouchers -> one bank line (common when a customer pays several bills in one RTGS).
    for b in sorted(banks.values(), key=lambda b: (b.txn_date, b.tid)):
        if b.tid in used_b or b.category == "unresolved":
            continue
        cands = [
            v for v in vouchers.values()
            if v.vno not in used_v and v.vtype != "Journal" and v.direction == v.eff_direction
            and v.eff_direction == b.direction and _same_counterparty(v, b)
            and ELEC_LAG_MIN <= (v.txn_date - b.txn_date).days <= ELEC_LAG_MAX
            and v.amount < b.amount
        ]
        cands.sort(key=lambda v: (abs((v.txn_date - b.txn_date).days), v.txn_date, v.vno))
        subsets = _find_subsets([(v.vno, v.amount) for v in cands], b.amount, telemetry=telemetry)
        if len(subsets) == 1:
            # Prefer bank same-day/reference-corroborated groups only when unique.
            for vno in subsets[0]:
                used_v.add(vno)
                add_link(Link("tally", vno, "bank", b.tid, "fuzzy", 0.8, "B3_many_vouchers_one_bank",
                              "One bank line for several vouchers"))
            used_b.add(b.tid)

    # One voucher -> several bank lines (reverse split).
    for v in sorted(vouchers.values(), key=lambda x: (x.txn_date, x.vno)):
        if v.vno in used_v or v.dup_of or v.vtype == "Journal" or v.direction != v.eff_direction:
            continue
        cands = [
            b for b in banks.values()
            if b.tid not in used_b and b.direction == v.eff_direction and _same_counterparty(v, b)
            and in_window((b.txn_date - v.txn_date).days, b.is_cheque) and b.amount < v.amount
        ]
        subsets = _find_subsets([(b.tid, b.amount) for b in cands], v.amount, telemetry=telemetry)
        if len(subsets) == 1:
            used_v.add(v.vno)
            for tid in subsets[0]:
                used_b.add(tid)
                add_link(Link("tally", v.vno, "bank", tid, "fuzzy", 0.8, "B3_one_voucher_many_bank",
                              "Several bank lines for one voucher"))


def _norm_narration(narr: str) -> str:
    return norm_text(narr)


def _premark_identical_duplicates(vouchers: dict[str, Voucher], banks: dict[str, BankLine], in_window, stats: dict) -> None:
    """Catch same-day/near-day re-keyed vouchers before 1:1 bank matching ties on them.

    Safe guard: only marks copies when the copies share a non-empty reference set
    or identical normalised narration within DUPLICATE_WINDOW_DAYS AND exact-amount
    bank lines for that counterparty cannot support all copies.
    """
    buckets: dict[tuple, list[Voucher]] = defaultdict(list)
    for v in vouchers.values():
        if v.vtype == "Journal" or v.category == "unresolved":
            continue
        cp = v.party_id if v.category == "party" else f"cat:{v.category}"
        ref_key = ("refs", frozenset(v.refs)) if v.refs else ("narr", _norm_narration(v.narration))
        buckets[(cp, v.eff_direction, v.amount, ref_key)].append(v)

    for (cp, direction, amount, _), group in buckets.items():
        if len(group) < 2 or not cp:
            continue
        group.sort(key=lambda x: (x.txn_date, x.vno))
        kept: list[Voucher] = []
        for cand in group:
            dup_target = None
            for orig in kept:
                if abs((cand.txn_date - orig.txn_date).days) > DUPLICATE_WINDOW_DAYS:
                    continue
                # Count exact bank lines that can support orig (for party payments/receipts 1:1;
                # for customer combined credits, B3 backstop still runs if bank_support == 0).
                support = [
                    b for b in banks.values()
                    if b.direction == direction and b.amount == amount
                    and ((b.party_id == cp) if b.category == "party" else (f"cat:{b.category}" == cp))
                    and in_window((b.txn_date - orig.txn_date).days, b.is_cheque or bool(orig.chq_no))
                ]
                if len(support) < 2:
                    dup_target = orig
                    break
            if dup_target is not None:
                cand.dup_of = dup_target.vno
                stats["duplicates_flagged_pre"] += 1
            else:
                kept.append(cand)


def _mark_duplicates(vouchers: dict[str, Voucher], used_v: set[str], stats: dict) -> None:
    linked = [v for v in vouchers.values() if v.vno in used_v and v.vtype != "Journal"]
    unlinked = [v for v in vouchers.values() if v.vno not in used_v and v.vtype != "Journal" and not v.dup_of]
    for later in sorted(unlinked, key=lambda x: (x.txn_date, x.vno)):
        for earlier in sorted(linked + [x for x in vouchers.values() if x.dup_of is None and x.vno in used_v], key=lambda x: (x.txn_date, x.vno)):
            if earlier.vno == later.vno or earlier.dup_of:
                continue
            if (earlier.party_id, earlier.eff_direction, earlier.amount, earlier.category) != (
                later.party_id, later.eff_direction, later.amount, later.category
            ):
                continue
            if (earlier.txn_date, earlier.vno) > (later.txn_date, later.vno):
                continue
            gap = abs((later.txn_date - earlier.txn_date).days)
            if gap > DUPLICATE_WINDOW_DAYS:
                continue
            same_refs = bool(earlier.refs) and set(earlier.refs) == set(later.refs)
            same_narr = _norm_narration(earlier.narration) == _norm_narration(later.narration)
            if same_refs or same_narr:
                later.dup_of = earlier.vno
                stats["duplicates_flagged"] += 1
                break


def _mismatch_reason(diff_paise: int, incoming: bool) -> str:
    abs_rupees = format_indian(abs(diff_paise))
    if incoming and diff_paise > 0 and abs(diff_paise) <= 60 * RUPEE_PAISE:
        return f"Bank credit is Rs {abs_rupees} less than the voucher: customer's bank deducted charges"
    return f"Voucher and bank differ by Rs {abs_rupees}"


def _match_tb_mismatches(vouchers, banks, links, used_v, used_b, in_window, add_link, mismatches) -> None:
    # Single voucher <-> single bank line with small non-zero difference.
    for v in sorted(vouchers.values(), key=lambda x: (x.txn_date, x.vno)):
        if v.vno in used_v or v.dup_of or v.vtype == "Journal" or v.direction != v.eff_direction:
            continue
        cands = []
        for b in banks.values():
            if b.tid in used_b or b.direction != v.eff_direction or not _same_counterparty(v, b):
                continue
            if not in_window((b.txn_date - v.txn_date).days, b.is_cheque or bool(v.chq_no)):
                continue
            diff = v.amount - b.amount
            if 0 < abs(diff) <= MISMATCH_MAX_PAISE:
                cands.append((abs(diff), b))
        if len(cands) == 1:
            _, b = cands[0]
            # Make sure this bank line has no other equally plausible unmatched voucher.
            rivals = [
                x for x in vouchers.values()
                if x.vno != v.vno and x.vno not in used_v and not x.dup_of and x.vtype != "Journal"
                and x.eff_direction == b.direction and _same_counterparty(x, b)
                and in_window((b.txn_date - x.txn_date).days, b.is_cheque or bool(x.chq_no))
                and 0 < abs(x.amount - b.amount) <= MISMATCH_MAX_PAISE
            ]
            if rivals:
                continue
            used_v.add(v.vno); used_b.add(b.tid)
            add_link(Link("tally", v.vno, "bank", b.tid, "fuzzy", 0.8, "B4_amount_mismatch_single",
                          "Same transaction, amounts differ (see exceptions)"))
            mismatches.append(Mismatch([v.vno], b.tid, v.amount, b.amount, [v.vno]))

    # Group of 2..4 vouchers whose sum differs from one bank credit/debit by a small fee.
    for b in sorted(banks.values(), key=lambda b: (b.txn_date, b.tid)):
        if b.tid in used_b or b.category == "unresolved":
            continue
        cands = [
            v for v in vouchers.values()
            if v.vno not in used_v and not v.dup_of and v.vtype != "Journal" and v.direction == v.eff_direction
            and v.eff_direction == b.direction and _same_counterparty(v, b)
            and ELEC_LAG_MIN <= (v.txn_date - b.txn_date).days <= ELEC_LAG_MAX
        ]
        # Only combine vouchers that together exceed the bank line by a small fee (or fall short slightly).
        cands = [v for v in cands if v.amount < b.amount + MISMATCH_MAX_PAISE]
        cands.sort(key=lambda v: (abs((v.txn_date - b.txn_date).days), v.txn_date, v.vno))
        found = []
        pool = cands[:SUBSET_POOL_LIMIT]
        for size in range(2, min(MAX_GROUP_SIZE, len(pool)) + 1):
            for comb in itertools.combinations(pool, size):
                tot = sum(x.amount for x in comb)
                if 0 < abs(tot - b.amount) <= MISMATCH_MAX_PAISE:
                    found.append(comb)
                    if len(found) >= 2:
                        break
            if len(found) >= 2:
                break
        if len(found) == 1:
            comb = sorted(found[0], key=lambda x: (x.txn_date, x.vno))
            vnos = [x.vno for x in comb]
            used_v.update(vnos); used_b.add(b.tid)
            for vno in vnos:
                add_link(Link("tally", vno, "bank", b.tid, "fuzzy", 0.8, "B4_amount_mismatch_group",
                              "Same transaction, amounts differ (see exceptions)"))
            # Convention (documented): group-level shortfall is carried on the last voucher of the group.
            mismatches.append(Mismatch([comb[-1].vno], b.tid, sum(x.amount for x in comb), b.amount, vnos))


def _match_journals(vouchers, banks, links, used_v, used_b, add_link, telemetry: dict | None = None) -> None:
    for v in sorted(vouchers.values(), key=lambda x: (x.txn_date, x.vno)):
        if v.vtype != "Journal" or v.vno in used_v:
            continue
        m = month_key(v.txn_date)
        if v.category == "bank_charges":
            month_charges = [
                b for b in banks.values()
                if b.tid not in used_b and b.category == "bank_charges" and month_key(b.txn_date) == m
                and b.direction == v.direction
            ]
            routine = [b for b in month_charges if _routine_charge(b.description)]
            chosen: list[BankLine] = []
            if routine and sum(b.amount for b in routine) == v.amount:
                chosen = sorted(routine, key=lambda b: (b.txn_date, b.tid))
            elif month_charges and sum(b.amount for b in month_charges) == v.amount:
                chosen = sorted(month_charges, key=lambda b: (b.txn_date, b.tid))
            else:
                # One-off penalties (e.g. ECS return / cheque-book issue) may be unbooked;
                # routine fees first, then a bounded subset over the rest if needed.
                others = [b for b in month_charges if not _routine_charge(b.description)]
                rem = v.amount - sum(b.amount for b in routine)
                if rem > 0 and others:
                    subs = _find_subsets([(b.tid, b.amount) for b in others], rem, telemetry=telemetry)
                    if len(subs) == 1:
                        by_id = {b.tid: b for b in others}
                        chosen = sorted(routine + [by_id[t] for t in subs[0]], key=lambda b: (b.txn_date, b.tid))
            if chosen:
                used_v.add(v.vno)
                for b in chosen:
                    used_b.add(b.tid)
                    add_link(Link("tally", v.vno, "bank", b.tid, "fuzzy", 0.8, "C1_journal_bank_charges",
                                  "Monthly journal books this bank charge"))
            continue

        cands = [
            b for b in banks.values()
            if b.tid not in used_b and b.amount == v.amount and b.direction == v.direction
            and month_key(b.txn_date) == m and _same_counterparty(v, b)
        ]
        if len(cands) == 1:
            b = cands[0]
            used_v.add(v.vno); used_b.add(b.tid)
            reason = "Journal books this interest credit" if v.category == "interest" else "Journal books this bank entry"
            add_link(Link("tally", v.vno, "bank", b.tid, "fuzzy", 0.8, f"C2_journal_{v.category}", reason))


def _assign_match_ids(links: list[Link]) -> dict[tuple[str, str, str, str], str]:
    """Connected components share one match_id (all links of one payment trail)."""
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            if rb < ra:
                ra, rb = rb, ra
            parent[rb] = ra

    for l in links:
        union((l.lsrc, l.lid), (l.rsrc, l.rid))
    comp_links: dict[tuple[str, str], list[Link]] = defaultdict(list)
    for l in links:
        root = find((l.lsrc, l.lid))
        comp_links[root].append(l)
    ordered = sorted(
        comp_links.values(),
        key=lambda ls: min((l.lid if l.lsrc == "tally" else l.rid) for l in ls if "tally" in (l.lsrc, l.rsrc)) if any("tally" in (l.lsrc, l.rsrc) for l in ls) else "",
    )
    out = {}
    for idx, ls in enumerate(ordered, start=1):
        mid = f"M{idx:05d}"
        for l in ls:
            out[(l.lsrc, l.lid, l.rsrc, l.rid)] = mid
    return out


def _persist(conn: sqlite3.Connection, links, allocations, vouchers, mismatches, review_notes) -> None:
    link_list = sorted(
        links.values(),
        key=lambda l: (
            0 if l.lsrc == "sap" else 1,
            (vouchers[l.rid].txn_date, vouchers[l.rid].vno) if l.lsrc == "sap" else (vouchers[l.lid].txn_date, vouchers[l.lid].vno),
            l.lid, l.rid,
        ),
    )
    mids = _assign_match_ids(link_list)
    conn.executemany(
        """INSERT INTO links(left_source, left_id, right_source, right_id, match_type, confidence, rule, reason)
           VALUES (?,?,?,?,?,?,?,?)""",
        [(l.lsrc, l.lid, l.rsrc, l.rid, l.mtype, l.confidence, l.rule, l.reason) for l in link_list],
    )
    conn.executemany(
        "INSERT INTO match_groups(match_id, left_source, left_id, right_source, right_id) VALUES (?,?,?,?,?)",
        [(mids[(l.lsrc, l.lid, l.rsrc, l.rid)], l.lsrc, l.lid, l.rsrc, l.rid) for l in link_list],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO allocations(doc_no, voucher_no, amount_paise, confirmed) VALUES (?,?,?,?)",
        allocations,
    )
    for v in vouchers.values():
        if v.dup_of:
            kind = "payment" if v.eff_direction == "out" else "receipt"
            conn.execute(
                "INSERT INTO duplicate_vouchers(voucher_no, kept_no, reason) VALUES (?,?,?)",
                (v.vno, v.dup_of, f"Same {kind} entered twice (see {v.dup_of})"),
            )
    for mm in mismatches:
        v = vouchers[mm.voucher_nos[0]]
        if len(mm.group_vouchers) == 1:
            if v.eff_direction == "out":
                note = f"Voucher says {format_indian(mm.book_sum)}, bank paid {format_indian(mm.bank_amount)}"
            else:
                note = _mismatch_reason(mm.diff, True)
        else:
            others = ", ".join(mm.group_vouchers)
            note = (
                f"Combined vouchers {others} total Rs {format_indian(mm.book_sum)} vs bank {mm.bank_id} "
                f"Rs {format_indian(mm.bank_amount)}: Rs {format_indian(abs(mm.diff))} "
                f"{'less at bank (bank charges deducted)' if mm.diff > 0 else 'difference'}; carried on last voucher of group"
            )
        conn.execute(
            "INSERT OR REPLACE INTO finding_notes(source, record_id, kind, note) VALUES ('tally', ?, 'amount_mismatch', ?)",
            (v.vno, note),
        )
    for (src, rid), note in review_notes.items():
        conn.execute(
            "INSERT OR REPLACE INTO finding_notes(source, record_id, kind, note) VALUES (?, ?, 'needs_review', ?)",
            (src, rid, note),
        )
