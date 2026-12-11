"""Step 4: one most-specific exception per record, with a note a finance user can act on.

Precedence (per data README):
  duplicate (later Tally copy) > amount_mismatch (Tally voucher) > needs_review > unmatched.
Unpaid SAP invoices are NOT exceptions.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from .common import format_indian
from .reconcile import CHEQUE_LAG_MAX

PRIORITY = {"duplicate": 1, "amount_mismatch": 2, "needs_review": 3, "unmatched": 4}


def build_exceptions(conn: sqlite3.Connection) -> dict:
    candidates: list[tuple[str, str, str, str, str]] = []  # source, id, type, rule, note

    for r in conn.execute("SELECT voucher_no, kept_no, reason FROM duplicate_vouchers"):
        candidates.append(("tally", r["voucher_no"], "duplicate", "X1_duplicate", r["reason"]))

    for r in conn.execute("SELECT source, record_id, kind, note FROM finding_notes"):
        candidates.append((r["source"], r["record_id"], r["kind"], f"X_{r['kind']}", r["note"]))

    linked_v = {
        r[0]
        for r in conn.execute(
            """SELECT right_id FROM links WHERE right_source='tally'
               UNION SELECT left_id FROM links WHERE left_source='tally'"""
        )
    }
    bank_linked_v = {r[0] for r in conn.execute("SELECT left_id FROM links WHERE left_source='tally' AND right_source='bank'")}
    linked_b = {r[0] for r in conn.execute("SELECT right_id FROM links WHERE right_source='bank'")}

    max_bank_row = conn.execute("SELECT MAX(txn_date) FROM bank_lines").fetchone()
    max_bank_date = date.fromisoformat(max_bank_row[0]) if max_bank_row and max_bank_row[0] else None

    # Tally vouchers with no bank partner (duplicates/mismatch/review already outrank this).
    for v in conn.execute("SELECT * FROM vouchers ORDER BY txn_date, voucher_no"):
        vno = v["voucher_no"]
        if vno in bank_linked_v:
            continue
        vdate = date.fromisoformat(v["txn_date"])
        amt = format_indian(v["amount_paise"])
        near_cutoff = max_bank_date is not None and 0 <= (max_bank_date - vdate).days <= CHEQUE_LAG_MAX + 2
        if v["voucher_type"] == "Journal":
            note = f"Journal for Rs {amt} not traced to bank lines in {v['txn_date'][:7]}"
            candidates.append(("tally", vno, "needs_review", "X_journal_unlinked", note))
        elif vno in linked_v:
            # Linked to SAP invoice(s), awaiting bank movement (in clearing at period end).
            if near_cutoff:
                note = (
                    f"{'Payment' if v['eff_direction']=='out' else 'Receipt'} of Rs {amt} ({v['ledger']}) booked {v['txn_date']} "
                    f"not on bank statement through {max_bank_date}; in clearing / cut-off timing"
                )
            else:
                note = f"Voucher of Rs {amt} ({v['ledger']}) linked to SAP but no bank line within clearing window"
            candidates.append(("tally", vno, "unmatched", "X_tally_in_clearing", note))
        elif v["category"] == "unresolved":
            candidates.append(("tally", vno, "needs_review", "X_unresolved_ledger",
                               f"Ledger '{v['ledger']}' could not be mapped uniquely (Rs {amt})"))
        elif vno not in linked_v and v["category"] == "party":
            # May already have amount_mismatch / duplicate / needs_review; unmatched is fallback.
            note = f"No SAP invoice or bank line matched {v['voucher_type']} Rs {amt} on {v['ledger']} ({v['txn_date']})"
            candidates.append(("tally", vno, "unmatched", "X_tally_unmatched", note))
        elif vno not in linked_v:
            note = f"Book {v['category']} entry of Rs {amt} on {v['txn_date']} has no matching bank line"
            candidates.append(("tally", vno, "unmatched", "X_internal_unmatched", note))

    # Bank lines with no link to the books.
    for b in conn.execute("SELECT * FROM bank_lines ORDER BY txn_date, seq_no"):
        tid = b["txn_id"]
        if tid in linked_b:
            continue
        amt = format_indian(b["amount_paise"])
        if b["category"] == "bank_charges":
            note = "Bank charge not booked in Tally"
            rule = "X_bank_charge_unbooked"
        elif b["category"] == "unresolved":
            note = f"Unmatched bank {b['direction']} Rs {amt}: counterparty unclear in '{b['description']}'"
            rule = "X_bank_unresolved"
        else:
            note = (
                f"Bank {b['direction']} of Rs {amt} on {b['txn_date']} ('{b['description']}') "
                f"has no Tally voucher through {max_bank_date}"
            )
            if max_bank_date is not None and 0 <= (max_bank_date - date.fromisoformat(b["txn_date"])).days <= 4:
                note += "; may be booked after cut-off"
            rule = "X_bank_unmatched"
        candidates.append(("bank", tid, "unmatched", rule, note))

    chosen: dict[tuple[str, str], tuple[int, str, str, str]] = {}
    for src, rid, etype, rule, note in candidates:
        key = (src, rid)
        pri = PRIORITY[etype]
        if key not in chosen or pri < chosen[key][0]:
            chosen[key] = (pri, etype, rule, note)

    rows = [
        (src, rid, etype, pri, rule, note)
        for (src, rid), (pri, etype, rule, note) in sorted(chosen.items())
    ]
    conn.executemany(
        "INSERT INTO exceptions(source, record_id, exception_type, priority, rule, note) VALUES (?,?,?,?,?,?)",
        rows,
    )
    summary: dict[str, int] = {}
    for _, _, etype, _, _, _ in rows:
        summary[etype] = summary.get(etype, 0) + 1
    summary["total"] = len(rows)
    return summary
