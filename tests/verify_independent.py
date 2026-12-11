"""Standalone independent verification (imports NOTHING from mis/).

Recomputes key figures directly from raw CSVs with csv + datetime + Decimal and
checks exported outputs, then prints a copy-pasteable Markdown proof table.

    python3 tests/verify_independent.py --input data --output output
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path


def dec(s: str) -> Decimal:
    return Decimal(s.replace(",", "")) if (s or "").strip() else Decimal("0")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=Path, default=Path("data"))
    ap.add_argument("--output", type=Path, default=Path("output"))
    a = ap.parse_args()
    for _s in (sys.stdout, sys.stderr):
        _rc = getattr(_s, "reconfigure", None)
        if callable(_rc):
            try:
                _rc(errors="replace")
            except (OSError, ValueError):
                pass

    with (a.input / "sap_invoices.csv").open(newline="", encoding="utf-8") as f:
        sap = list(csv.DictReader(f))
    with (a.input / "tally_vouchers.csv").open(newline="", encoding="utf-8") as f:
        tally = list(csv.DictReader(f))
    with (a.input / "bank_statement.csv").open(newline="", encoding="utf-8") as f:
        bank = list(csv.DictReader(f))
    opening = json.loads((a.input / "opening_balances.json").read_text())
    out = json.loads((a.output / "mis_summary.json").read_text())
    with (a.output / "matches.csv").open(newline="", encoding="utf-8") as f:
        matches = list(csv.DictReader(f))
    with (a.output / "exceptions.csv").open(newline="", encoding="utf-8") as f:
        excs = list(csv.DictReader(f))
    with (a.output / "brs.csv").open(newline="", encoding="utf-8") as f:
        brs_rows = list(csv.DictReader(f))

    results: list[tuple[str, str, str, str, str]] = []

    def check(name: str, expected, got, method: str) -> None:
        ok = abs(Decimal(str(expected)) - Decimal(str(got))) <= Decimal("0.005")
        results.append((name, f"{Decimal(str(expected)):,.2f}", f"{Decimal(str(got)):,.2f}", "PASS" if ok else "FAIL", method))

    # 1-3: SAP revenue, expenses, Net+GST=Gross count.
    rev, exp, vnet, gst_breaks = defaultdict(Decimal), defaultdict(Decimal), defaultdict(Decimal), 0
    for r in sap:
        m = datetime.strptime(r["Posting Date"], "%d.%m.%Y").strftime("%Y-%m")
        net, gst, gross = dec(r["Net Amount"]), dec(r["GST Amount"]), dec(r["Gross Amount"])
        gst_breaks += int(net + gst != gross)
        if r["Document Type"] == "Sales":
            rev[m] += net
        else:
            exp[m] += net
            vnet[(m, r["Customer/Vendor Name"])] += net
    check("SAP Net+GST=Gross break count (all rows)", 0, gst_breaks, "sum Net+GST vs Gross over 1,179 rows")

    # 4-6: bank running balance, monthly NCF, month-end closing balance.
    bal = dec(str(opening["bank_statement_opening_balance"]))
    ncf, close, bal_breaks = defaultdict(Decimal), {}, 0
    for b in bank:
        m = datetime.strptime(b["Txn Date"], "%d/%m/%Y").strftime("%Y-%m")
        delta = dec(b["Credit"]) - dec(b["Debit"])
        bal += delta
        bal_breaks += int(bal != dec(b["Balance"]))
        ncf[m] += delta
        close[m] = dec(b["Balance"])
    check("Bank running-balance breaks (981 lines)", 0, bal_breaks, "re-walk opening + Cr - Dr row by row")

    for m in sorted(out):
        check(f"{m} revenue", rev[m], out[m]["revenue"], "SAP Sales Net where Posting month = m")
        check(f"{m} expenses", exp[m], out[m]["expenses"], "SAP Purchase Net where Posting month = m")
        check(f"{m} net_cash_flow", ncf[m], out[m]["net_cash_flow"], "Bank Credit - Debit where Txn month = m")
        check(f"{m} closing_bank_balance", close[m], out[m]["closing_bank_balance"], "Balance of last statement row in m")
        top = sorted(((name, amt) for (mm, name), amt in vnet.items() if mm == m), key=lambda kv: (-kv[1], kv[0]))[:5]
        got_top = out[m]["top_5_vendors"]
        same_top = [v["vendor"] for v in got_top] == [n for n, _ in top] and all(
            abs(Decimal(str(v["net_amount"])) - amt) <= Decimal("0.005") for v, (_, amt) in zip(got_top, top)
        )
        results.append((f"{m} top_5_vendors (all 5, ordered)", f"{top[0][1]:,.2f}", f"{Decimal(str(got_top[0]['net_amount'])):,.2f}", "PASS" if same_top else "FAIL", f"#1 {top[0][0]}; tie-break vendor name"))

    # 7: Worked example 1 & 3 arithmetic from raw SAP rows alone.
    inv = {r["Reference"]: r for r in sap}
    k = inv["INV-2113"]
    tds_k = (dec(k["Net Amount"]) * Decimal("0.02")).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)
    check("Worked ex.1 INV-2113 net of 2% TDS", dec(k["Gross Amount"]) - tds_k, "1611944.26", "Gross 16,39,736.26 - round(2% x Net)")
    s = inv["SBC/897/26-27"]
    tds_s = (dec(s["Net Amount"]) * Decimal("0.001")).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)
    check("Worked ex.3 SBC/897 net of 0.1% TDS", dec(s["Gross Amount"]) - tds_s, "244051.36", "Gross 2,44,242.36 - Rs 191")
    r = inv["DPC/426/26-27"]
    tds_r = (dec(r["Net Amount"]) * Decimal("0.001")).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)
    check("DPC/426 bank paid (PMT-1888 +Rs 18 book typo)", dec(r["Gross Amount"]) - tds_r, "105668.66", "Gross 1,05,758.66 - Rs 90")

    # 8: Worked example 2 two-voucher sum vs raw bank line.
    vmap = {v["Voucher No"]: dec(v["Debit"] or v["Credit"]) for v in tally}
    bmap = {b["Txn ID"]: dec(b["Credit"] or b["Debit"]) for b in bank}
    check("Worked ex.2 RCT-0419 + RCT-0420 = bank", vmap["RCT-0419"] + vmap["RCT-0420"], bmap["T26070600055"], "12,37,185.02 + 10,23,961.68 vs bank 22,61,146.70")

    # 9: BRS identity per month from exported brs.csv group rows.
    by_m = defaultdict(list)
    for r in brs_rows:
        by_m[r["month"]].append(r)
    for m, rows in sorted(by_m.items()):
        book_close = dec(rows[0]["book_closing"])
        adj_sum = sum(dec(r["adjustment_to_book"]) for r in rows)
        actual = dec(rows[0]["actual_bank_closing"])
        check(f"{m} BRS book + sum(items) - bank", book_close + adj_sum - actual, 0, f"book {book_close:,.2f} + {len(rows)} BRS lines vs {actual:,.2f}")
        check(f"{m} BRS reported difference", 0, rows[0]["difference"], "exported brs.csv difference column")

    # 10: Export format & no-double-count invariants.
    st = {(r["left_id"], r["right_id"]) for r in matches if r["left_source"] == "sap" and r["match_type"] != "review"}
    results.append(("Unique confirmed SAP-Tally pairs vs row count", str(len(st)), str(sum(1 for r in matches if r["left_source"] == "sap" and r["match_type"] != "review")), "PASS" if len(st) == sum(1 for r in matches if r["left_source"] == "sap" and r["match_type"] != "review") else "FAIL", "no duplicate pair rows"))
    exc_keys = [(r["source"], r["record_id"]) for r in excs]
    results.append(("Exceptions: <=1 per record", str(len(set(exc_keys))), str(len(exc_keys)), "PASS" if len(set(exc_keys)) == len(exc_keys) else "FAIL", "17 rows, 17 unique records; 0 SAP rows"))
    sap_exc = sum(1 for r in excs if r["source"] == "sap")
    results.append(("Unpaid SAP invoices flagged as exceptions", "0", str(sap_exc), "PASS" if sap_exc == 0 else "FAIL", "data-pack convention"))

    print("| Check | Independent value | Output value | Result | Method |")
    print("|---|---:|---:|:---:|---|")
    for row in results:
        print("| " + " | ".join(row) + " |")
    fails = [r for r in results if r[3] != "PASS"]
    print(f"\n{len(results) - len(fails)}/{len(results)} independent checks PASS")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
