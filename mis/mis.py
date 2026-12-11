"""Step 5: monthly MIS figures + book-to-bank BRS + open-item ageing.

All arithmetic is integer paise. Definitions follow the specification and data-pack README:
- revenue / expenses: SAP NET (before GST) posted in the month.
- net_cash_flow: bank credits - bank debits dated in the month.
- closing_bank_balance: Balance of the last bank line of the month (statement order).
- receivables / payables_outstanding: GROSS of invoices posted on/before month end
  not yet covered net-of-TDS by confirmed non-duplicate Tally vouchers <= month end.
  Part-paid invoices remain at full gross until fully covered (Rs 1 rounding tolerance).
- top_5_vendors: SAP vendor name by month net purchase amount, highest first (name tie-break).
- unreconciled_count / amount: bank lines dated in the month with no link to Tally;
  amount = sum of absolute bank amounts. Cumulative open bank items are also shown in BRS.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import date
from decimal import Decimal

from .common import (
    ROUNDING_TOLERANCE_PAISE,
    add_months,
    expected_cash_paise,
    format_signed_indian,
    month_end,
    month_start,
    paise_to_rupees_float,
)


def compute_mis(conn: sqlite3.Connection, opening: dict) -> dict:
    months = _period_months(conn, opening)
    rates = {
        r["party_id"]: Decimal(r["tds_rate"])
        for r in conn.execute("SELECT party_id, tds_rate FROM parties WHERE tds_rate IS NOT NULL")
    }
    invoices = [dict(r) for r in conn.execute("SELECT * FROM invoices ORDER BY posting_date, doc_no")]
    party_names = {r["party_id"]: r["name"] for r in conn.execute("SELECT party_id, name FROM parties")}

    # Confirmed allocations by invoice and date (duplicates & wrong-side review excluded).
    paid_by_inv: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
    for r in conn.execute(
        """SELECT a.doc_no, a.voucher_no, a.amount_paise, v.txn_date
           FROM allocations a JOIN vouchers v ON v.voucher_no = a.voucher_no
           LEFT JOIN duplicate_vouchers d ON d.voucher_no = a.voucher_no
           WHERE a.confirmed = 1 AND d.voucher_no IS NULL
             AND v.direction = v.eff_direction"""
    ):
        paid_by_inv[r["doc_no"]].append((r["txn_date"], r["amount_paise"], r["voucher_no"]))

    bank_open = opening.get("bank_paise")
    if bank_open is None:
        first = conn.execute("SELECT balance_paise, direction, amount_paise FROM bank_lines ORDER BY seq_no LIMIT 1").fetchone()
        bank_open = first["balance_paise"] - (first["amount_paise"] if first["direction"] == "in" else -first["amount_paise"]) if first else 0
    book_open = opening.get("tally_paise", bank_open)

    summary: dict[str, dict] = {}
    audit: dict[str, dict] = {}
    prev_bank = bank_open
    prev_book = book_open

    for m in months:
        m_start = month_start(m).isoformat()
        m_end = month_end(m).isoformat()

        rev = sum(i["net_paise"] for i in invoices if i["doc_type"] == "Sales" and i["posting_date"][:7] == m)
        exp = sum(i["net_paise"] for i in invoices if i["doc_type"] == "Purchase" and i["posting_date"][:7] == m)

        b_rows = conn.execute(
            "SELECT * FROM bank_lines WHERE txn_date BETWEEN ? AND ? ORDER BY txn_date, seq_no",
            (m_start, m_end),
        ).fetchall()
        ncf = sum((b["amount_paise"] if b["direction"] == "in" else -b["amount_paise"]) for b in b_rows)
        closing_bank = b_rows[-1]["balance_paise"] if b_rows else prev_bank

        vend_totals: dict[str, int] = defaultdict(int)
        for i in invoices:
            if i["doc_type"] == "Purchase" and i["posting_date"][:7] == m:
                vend_totals[party_names[i["party_id"]]] += i["net_paise"]
        top5 = [
            {"vendor": name, "net_amount": paise_to_rupees_float(val)}
            for name, val in sorted(vend_totals.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ]

        ar_total = ap_total = 0
        ar_items, ap_items = [], []
        for i in invoices:
            if i["posting_date"] > m_end:
                continue
            rate = rates.get(i["party_id"])
            paid = sum(a for dt, a, _ in paid_by_inv.get(i["doc_no"], []) if dt <= m_end)
            if rate is None:
                settled = False  # no learned rate; conservative until first payment identifies rate
                need = None
            else:
                need = expected_cash_paise(i["net_paise"], i["gross_paise"], rate)
                settled = paid >= need - ROUNDING_TOLERANCE_PAISE
            if not settled:
                age_days = (date.fromisoformat(m_end) - date.fromisoformat(i["posting_date"])).days
                overdue = i["due_date"] < m_end
                item = {
                    "doc_no": i["doc_no"],
                    "reference": i["reference"],
                    "party_id": i["party_id"],
                    "party": party_names[i["party_id"]],
                    "posting_date": i["posting_date"],
                    "due_date": i["due_date"],
                    "gross_paise": i["gross_paise"],
                    "expected_net_tds_paise": need,
                    "allocated_paise": paid,
                    "age_days": age_days,
                    "age_bucket": _age_bucket(age_days),
                    "overdue": overdue,
                }
                if i["doc_type"] == "Sales":
                    ar_total += i["gross_paise"]
                    ar_items.append(item)
                else:
                    ap_total += i["gross_paise"]
                    ap_items.append(item)

        unrec = conn.execute(
            """SELECT b.txn_id, b.amount_paise FROM bank_lines b
               WHERE b.txn_date BETWEEN ? AND ?
                 AND NOT EXISTS (SELECT 1 FROM links l WHERE l.right_source='bank' AND l.right_id=b.txn_id)""",
            (m_start, m_end),
        ).fetchall()
        unrec_count = len(unrec)
        unrec_amt = sum(abs(r["amount_paise"]) for r in unrec)

        brs = build_brs(conn, m, m_start, m_end, prev_book, closing_bank)
        book_close = brs["book_closing_paise"]

        summary[m] = {
            "revenue": paise_to_rupees_float(rev),
            "expenses": paise_to_rupees_float(exp),
            "net_cash_flow": paise_to_rupees_float(ncf),
            "closing_bank_balance": paise_to_rupees_float(closing_bank),
            "receivables_outstanding": paise_to_rupees_float(ar_total),
            "payables_outstanding": paise_to_rupees_float(ap_total),
            "top_5_vendors": top5,
            "unreconciled_count": unrec_count,
            "unreconciled_amount": paise_to_rupees_float(unrec_amt),
        }
        conn.execute(
            """INSERT OR REPLACE INTO mis_monthly(month, revenue_paise, expenses_paise, net_cash_flow_paise,
                 closing_bank_balance_paise, receivables_outstanding_paise, payables_outstanding_paise,
                 top_5_vendors_json, unreconciled_count, unreconciled_amount_paise, book_closing_paise, brs_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (m, rev, exp, ncf, closing_bank, ar_total, ap_total, json.dumps(top5),
             unrec_count, unrec_amt, book_close, json.dumps(brs, sort_keys=True)),
        )
        audit[m] = {
            "bank_opening_paise": prev_bank,
            "revenue_paise": rev,
            "expenses_paise": exp,
            "ar_open_count": len(ar_items),
            "ap_open_count": len(ap_items),
            "ar_overdue_gross_paise": sum(x["gross_paise"] for x in ar_items if x["overdue"]),
            "ap_overdue_gross_paise": sum(x["gross_paise"] for x in ap_items if x["overdue"]),
            "ar_part_paid_open_count": sum(1 for x in ar_items if x["allocated_paise"] > 0),
            "ap_part_paid_open_count": sum(1 for x in ap_items if x["allocated_paise"] > 0),
            "ar_ageing_paise": _ageing_totals(ar_items),
            "ap_ageing_paise": _ageing_totals(ap_items),
            "ar_items": ar_items,
            "ap_items": ap_items,
            "brs": brs,
        }
        prev_bank = closing_bank
        prev_book = book_close

    return {"summary": summary, "audit": audit}


def _period_months(conn: sqlite3.Connection, opening: dict) -> list[str]:
    lo = conn.execute("SELECT MIN(txn_date), MAX(txn_date) FROM bank_lines").fetchone()
    hi_v = conn.execute("SELECT MIN(txn_date), MAX(txn_date) FROM vouchers").fetchone()
    starts = [x for x in (lo[0], hi_v[0]) if x]
    ends = [x for x in (lo[1], hi_v[1]) if x]
    if not starts and not ends:
        return []
    start_m = min(starts)[:7] if starts else ends[0][:7]
    if opening.get("as_of"):
        start_m = max(start_m, opening["as_of"][:7])
    end_m = max(ends)[:7] if ends else start_m
    months = []
    cur = start_m
    while cur <= end_m:
        months.append(cur)
        cur = add_months(cur, 1)
    return months


def _age_bucket(days: int) -> str:
    if days <= 30:
        return "0-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


def _ageing_totals(items: list[dict]) -> dict[str, int]:
    out = {"0-30": 0, "31-60": 0, "61-90": 0, "90+": 0}
    for it in items:
        out[it["age_bucket"]] += it["gross_paise"]
    return out


def build_brs(conn: sqlite3.Connection, month: str, m_start: str, m_end: str, book_open: int, bank_close: int) -> dict:
    """Bridge raw Tally book closing balance to bank closing balance as at month_end.

    Works per connected Tally<->Bank component so 1:1, N:1 (combined receipts),
    1:N (monthly bank-charge journal) and unlinked items each net exactly once:
        component adjustment = sum(bank signed <= end) - sum(book signed <= end).
    """
    from .reconcile import MISMATCH_MAX_PAISE

    v_move = conn.execute(
        """SELECT COALESCE(SUM(CASE WHEN direction='in' THEN amount_paise ELSE -amount_paise END), 0)
           FROM vouchers WHERE txn_date BETWEEN ? AND ?""",
        (m_start, m_end),
    ).fetchone()[0]
    book_close = book_open + v_move

    vouchers = {
        r["voucher_no"]: dict(r)
        for r in conn.execute("SELECT * FROM vouchers ORDER BY txn_date, voucher_no")
    }
    banks = {
        r["txn_id"]: dict(r)
        for r in conn.execute("SELECT * FROM bank_lines ORDER BY txn_date, seq_no")
    }
    dups = {r["voucher_no"]: r["kept_no"] for r in conn.execute("SELECT voucher_no, kept_no FROM duplicate_vouchers")}

    def v_signed(v: dict) -> int:
        return v["amount_paise"] if v["direction"] == "in" else -v["amount_paise"]

    def b_signed(b: dict) -> int:
        return b["amount_paise"] if b["direction"] == "in" else -b["amount_paise"]

    # Connected components over non-duplicate vouchers and bank lines.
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
            parent[max(ra, rb)] = min(ra, rb)

    for vno in vouchers:
        if vno not in dups:
            find(("tally", vno))
    for tid in banks:
        find(("bank", tid))
    for l in conn.execute("SELECT left_id, right_id FROM links WHERE left_source='tally' AND right_source='bank'"):
        if l["left_id"] not in dups:
            union(("tally", l["left_id"]), ("bank", l["right_id"]))

    comps: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: {"v": [], "b": []})
    for (src, rid) in list(parent):
        comps[find((src, rid))]["v" if src == "tally" else "b"].append(rid)

    lines: list[dict] = []

    def add(cat: str, label: str, amount: int, ref: str) -> None:
        if amount == 0:
            return
        lines.append({
            "category": cat,
            "label": label,
            "adjustment_paise": amount,
            "amount": paise_to_rupees_float(amount),
            "abs_amount": paise_to_rupees_float(abs(amount)),
            "formatted": format_signed_indian(amount),
            "ref": ref,
        })

    # Duplicate vouchers are never linked to bank: reverse their extra book entry.
    for vno, kept in dups.items():
        v = vouchers[vno]
        if v["txn_date"] <= m_end:
            add("duplicate_book", f"Duplicate book vouchers not at bank (see {kept})", -v_signed(v), vno)

    for comp in comps.values():
        vs_all = [vouchers[x] for x in comp["v"]]
        bs_all = [banks[x] for x in comp["b"]]
        vs = [v for v in vs_all if v["txn_date"] <= m_end]
        bs = [b for b in bs_all if b["txn_date"] <= m_end]
        if not vs and not bs:
            continue
        adj = sum(b_signed(b) for b in bs) - sum(v_signed(v) for v in vs)
        if adj == 0:
            continue
        ref = ", ".join([v["voucher_no"] for v in vs[:3]] + [b["txn_id"] for b in bs[:2]])

        if any(v["direction"] != v["eff_direction"] for v in vs):
            add("wrong_side", "Wrong-side book entry (Dr/Cr reversed in Tally)", adj, ref)
        elif vs and not bs:
            out_amt = sum(v["amount_paise"] for v in vs if v["direction"] == "out")
            in_amt = sum(v["amount_paise"] for v in vs if v["direction"] == "in")
            if out_amt:
                add("unpresented_payments", "Payments/cheques in books not yet debited by bank", out_amt, ref)
            if in_amt:
                add("receipts_in_clearing", "Receipts in books not yet credited by bank", -in_amt, ref)
        elif bs and not vs:
            for b in bs:
                if vs_all:  # linked only to next-month vouchers
                    add("late_booking", "Bank movement awaiting Tally booking after month end", b_signed(b), b["txn_id"])
                elif b["direction"] == "out":
                    lbl = "Bank charges not booked in Tally" if b["category"] == "bank_charges" else "Bank debits not booked in Tally"
                    add("unbooked_bank_debit", lbl, b_signed(b), b["txn_id"])
                else:
                    add("unbooked_bank_credit", "Bank credits not yet booked in Tally", b_signed(b), b["txn_id"])
        elif len(vs_all) == len(vs) and len(bs_all) == len(bs) and abs(adj) <= MISMATCH_MAX_PAISE:
            add("amount_difference", "Amount differences (bank fee withheld / book typo)", adj, ref)
        else:
            # Partial clearing across month end inside a group.
            add("group_timing", "Group settlement timing / residual across month end", adj, ref)

    lines.sort(key=lambda x: (0 if x["adjustment_paise"] > 0 else 1, x["category"], -abs(x["adjustment_paise"]), x["ref"]))
    grouped: dict[str, int] = defaultdict(int)
    for l in lines:
        grouped[l["label"]] += l["adjustment_paise"]
    bridge = [
        {"label": lbl, "adjustment_paise": val, "amount": paise_to_rupees_float(val),
         "formatted": format_signed_indian(val),
         "count": sum(1 for l in lines if l["label"] == lbl)}
        for lbl, val in sorted(grouped.items(), key=lambda kv: (0 if kv[1] > 0 else 1, -abs(kv[1]), kv[0]))
    ]
    computed_bank = book_close + sum(l["adjustment_paise"] for l in lines)
    cum_unrec = conn.execute(
        """SELECT COUNT(*), COALESCE(SUM(amount_paise),0) FROM bank_lines b
           WHERE b.txn_date <= ? AND NOT EXISTS (SELECT 1 FROM links l WHERE l.right_source='bank' AND l.right_id=b.txn_id)""",
        (m_end,),
    ).fetchone()
    return {
        "month": month,
        "as_of": m_end,
        "book_opening_paise": book_open,
        "book_movement_paise": v_move,
        "book_closing_paise": book_close,
        "bridge": bridge,
        "lines": lines,
        "computed_bank_closing_paise": computed_bank,
        "actual_bank_closing_paise": bank_close,
        "difference_paise": computed_bank - bank_close,
        "book_closing": paise_to_rupees_float(book_close),
        "computed_bank_closing": paise_to_rupees_float(computed_bank),
        "actual_bank_closing": paise_to_rupees_float(bank_close),
        "cumulative_unreconciled_bank_count": cum_unrec[0],
        "cumulative_unreconciled_bank_amount": paise_to_rupees_float(cum_unrec[1]),
    }
