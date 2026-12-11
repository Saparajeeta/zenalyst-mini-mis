"""Write required outputs in the exact July reference format + audit companions.

Scored files (exact names & columns):
  matches.csv       match_id,left_source,left_id,right_source,right_id,match_type,confidence,reason
  exceptions.csv    source,record_id,exception_type,note
  mis_summary.json  { "YYYY-MM": { ...9 fields... } }

Audit companions (for dashboard, BRS and CFO drill-down; not part of scoring):
  brs.csv, open_items.csv, run_report.json
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from .common import paise_to_rupees_float

MATCH_COLUMNS = ["match_id", "left_source", "left_id", "right_source", "right_id", "match_type", "confidence", "reason"]
EXC_COLUMNS = ["source", "record_id", "exception_type", "note"]


def _confidence_str(val: float) -> str:
    # Match key style: 1.0, 0.85, 0.8, 0.5
    return f"{float(val):g}" if float(val) != 1.0 else "1.0"


def export_all(conn: sqlite3.Connection, out_dir: str | Path, mis_result: dict, report: dict) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    rows = conn.execute(
        """SELECT g.match_id, l.left_source, l.left_id, l.right_source, l.right_id,
                  l.match_type, l.confidence, l.reason, l.rule
           FROM links l JOIN match_groups g
             ON g.left_source=l.left_source AND g.left_id=l.left_id
            AND g.right_source=l.right_source AND g.right_id=l.right_id
           ORDER BY g.match_id, CASE l.left_source WHEN 'sap' THEN 0 ELSE 1 END, l.left_id, l.right_id"""
    ).fetchall()
    with (out / "matches.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(MATCH_COLUMNS)
        for r in rows:
            w.writerow([
                r["match_id"], r["left_source"], r["left_id"], r["right_source"], r["right_id"],
                r["match_type"], _confidence_str(r["confidence"]), r["reason"],
            ])

    with (out / "exceptions.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(EXC_COLUMNS)
        for r in conn.execute(
            """SELECT e.source, e.record_id, e.exception_type, e.note,
                      COALESCE(v.txn_date, b.txn_date, '') AS d
               FROM exceptions e
               LEFT JOIN vouchers v ON e.source='tally' AND v.voucher_no=e.record_id
               LEFT JOIN bank_lines b ON e.source='bank' AND b.txn_id=e.record_id
               ORDER BY d, CASE e.source WHEN 'tally' THEN 0 ELSE 1 END, e.record_id"""
        ):
            w.writerow([r["source"], r["record_id"], r["exception_type"], r["note"]])

    (out / "mis_summary.json").write_text(
        json.dumps(mis_result["summary"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    # --- Companion 1: BRS line detail ---
    with (out / "brs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["month", "as_of", "book_opening", "book_movement", "book_closing",
                    "category", "item", "adjustment_to_book", "ref", "computed_bank_closing", "actual_bank_closing", "difference"])
        for m, aud in mis_result["audit"].items():
            brs = aud["brs"]
            if not brs["lines"]:
                w.writerow([m, brs["as_of"], paise_to_rupees_float(brs["book_opening_paise"]),
                            paise_to_rupees_float(brs["book_movement_paise"]), brs["book_closing"],
                            "none", "No open reconciling items", 0.0, "",
                            brs["computed_bank_closing"], brs["actual_bank_closing"], 0.0])
            for line in brs["lines"]:
                w.writerow([m, brs["as_of"], paise_to_rupees_float(brs["book_opening_paise"]),
                            paise_to_rupees_float(brs["book_movement_paise"]), brs["book_closing"],
                            line["category"], line["label"], line["amount"], line["ref"],
                            brs["computed_bank_closing"], brs["actual_bank_closing"],
                            paise_to_rupees_float(brs["difference_paise"])])

    # --- Companion 2: open AR / AP item detail with ageing ---
    with (out / "open_items.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["month", "kind", "doc_no", "reference", "party_id", "party", "posting_date", "due_date",
                    "gross_amount", "expected_net_of_tds", "allocated_by_month_end", "age_days", "age_bucket", "overdue"])
        for m, aud in mis_result["audit"].items():
            for kind, key in (("receivable", "ar_items"), ("payable", "ap_items")):
                for it in sorted(aud[key], key=lambda x: (x["due_date"], x["doc_no"])):
                    w.writerow([
                        m, kind, it["doc_no"], it["reference"], it["party_id"], it["party"],
                        it["posting_date"], it["due_date"], paise_to_rupees_float(it["gross_paise"]),
                        "" if it["expected_net_tds_paise"] is None else paise_to_rupees_float(it["expected_net_tds_paise"]),
                        paise_to_rupees_float(it["allocated_paise"]), it["age_days"], it["age_bucket"], it["overdue"],
                    ])

    (out / "run_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
