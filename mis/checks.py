"""Built-in correctness gates (10 DB gates + export read-back parity).

`evaluate_db_checks` returns per-gate results without raising so the CLI can still
publish best-effort outputs on unexpected data; `run_db_checks` (and `--strict`)
preserves fail-fast `CheckError` semantics.

Every run checks:
- no silent row drops between raw staging and typed tables;
- bank running balance from opening_balances.json;
- link foreign keys, directions, duplicate exclusion and group-sum capacity;
- voucher allocations never lose or invent money;
- every Tally voucher / bank line has a link or an exception; <=1 exception per record;
- monthly bank identity: opening + net_cash_flow == closing;
- BRS closes to 0 paise every month;
- SQL recomputation agrees with the Python MIS calculation;
- exported files on disk match database contents.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from decimal import Decimal
from pathlib import Path

from .common import (
    ROUNDING_TOLERANCE_PAISE,
    expected_cash_paise,
    json_rupees_to_paise,
)
from .export import EXC_COLUMNS, MATCH_COLUMNS
from .reconcile import MISMATCH_MAX_PAISE


class CheckError(AssertionError):
    pass


def _require(cond: bool, msg: str, failures: list[str]) -> None:
    if not cond:
        failures.append(msg)


DB_GATE_NAMES = [
    "raw_to_clean_counts",
    "bank_running_balance",
    "link_foreign_keys_and_directions",
    "duplicates_excluded_from_links",
    "group_sum_capacity",
    "voucher_allocation_conservation",
    "one_specific_exception_and_full_coverage",
    "monthly_opening_plus_ncf_equals_closing",
    "brs_closes_to_zero",
    "sql_vs_python_mis_recomputation",
]
EXPORT_GATE = "export_readback_parity"
MIS_MONEY_KEYS = (
    ("revenue_paise", "revenue"),
    ("expenses_paise", "expenses"),
    ("net_cash_flow_paise", "net_cash_flow"),
    ("closing_bank_balance_paise", "closing_bank_balance"),
    ("receivables_outstanding_paise", "receivables_outstanding"),
    ("payables_outstanding_paise", "payables_outstanding"),
    ("unreconciled_amount_paise", "unreconciled_amount"),
)
MIS_ALL_KEYS = {k for _, k in MIS_MONEY_KEYS} | {"top_5_vendors", "unreconciled_count"}


def evaluate_db_checks(conn: sqlite3.Connection, ingest_report: dict, mis_result: dict) -> list[dict]:
    """Run all 10 DB gates; never raises on gate failure (only on SQL programming errors)."""
    buckets: dict[str, list[str]] = {name: [] for name in DB_GATE_NAMES}
    failures: list[str] = buckets["raw_to_clean_counts"]

    # 1. Raw -> clean completeness.
    for src, table in (("sap", "invoices"), ("tally", "vouchers"), ("bank", "bank_lines")):
        raw_n = conn.execute("SELECT COUNT(*) FROM raw_rows WHERE source=?", (src,)).fetchone()[0]
        clean_n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        file_n = ingest_report["sources"][src]["rows"]
        _require(raw_n == file_n == clean_n, f"{src}: raw={raw_n}, file={file_n}, clean={clean_n} differ", failures)

    failures = buckets["bank_running_balance"]
    breaks = ingest_report["sources"]["bank"]["running_balance_breaks"]
    _require(not breaks, f"Bank running balance breaks: {breaks[:3]}", failures)

    # 2. Link referential integrity + direction + duplicate exclusion.
    failures = buckets["link_foreign_keys_and_directions"]
    orphan = conn.execute(
        """SELECT COUNT(*) FROM links l
           WHERE (l.left_source='sap' AND NOT EXISTS (SELECT 1 FROM invoices i WHERE i.doc_no=l.left_id))
              OR (l.left_source='tally' AND NOT EXISTS (SELECT 1 FROM vouchers v WHERE v.voucher_no=l.left_id))
              OR (l.right_source='tally' AND NOT EXISTS (SELECT 1 FROM vouchers v WHERE v.voucher_no=l.right_id))
              OR (l.right_source='bank' AND NOT EXISTS (SELECT 1 FROM bank_lines b WHERE b.txn_id=l.right_id))"""
    ).fetchone()[0]
    _require(orphan == 0, f"{orphan} links reference missing records", failures)

    failures = buckets["duplicates_excluded_from_links"]
    dup_links = conn.execute(
        """SELECT COUNT(*) FROM links l JOIN duplicate_vouchers d
             ON (l.left_source='tally' AND l.left_id=d.voucher_no)
             OR (l.right_source='tally' AND l.right_id=d.voucher_no)"""
    ).fetchone()[0]
    _require(dup_links == 0, f"{dup_links} links touch duplicate vouchers", failures)

    failures = buckets["link_foreign_keys_and_directions"]
    bad_st_dir = conn.execute(
        """SELECT COUNT(*) FROM links l
           JOIN invoices i ON i.doc_no=l.left_id JOIN vouchers v ON v.voucher_no=l.right_id
           WHERE l.left_source='sap' AND l.match_type!='review'
             AND ((i.doc_type='Sales' AND v.eff_direction!='in')
               OR (i.doc_type='Purchase' AND v.eff_direction!='out')
               OR (i.party_id != v.party_id)
               OR (i.posting_date > v.txn_date))"""
    ).fetchone()[0]
    _require(bad_st_dir == 0, f"{bad_st_dir} confirmed SAP-Tally links violate type/party/date", failures)

    bad_tb_dir = conn.execute(
        """SELECT COUNT(*) FROM links l
           JOIN vouchers v ON v.voucher_no=l.left_id JOIN bank_lines b ON b.txn_id=l.right_id
           WHERE l.left_source='tally' AND l.match_type!='review'
             AND (v.eff_direction != b.direction OR v.direction != v.eff_direction)"""
    ).fetchone()[0]
    _require(bad_tb_dir == 0, f"{bad_tb_dir} confirmed Tally-Bank links violate direction", failures)

    failures = buckets["group_sum_capacity"]
    # 3. Group sums: when many vouchers share one bank line (or reverse), amounts must tie.
    for r in conn.execute(
        """SELECT l.right_id AS tid, COUNT(*) AS n, SUM(v.amount_paise) AS vsum,
                  MAX(b.amount_paise) AS bamt, MAX(b.direction) AS dir
           FROM links l JOIN vouchers v ON v.voucher_no=l.left_id
           JOIN bank_lines b ON b.txn_id=l.right_id
           WHERE l.left_source='tally' AND l.match_type!='review' AND v.voucher_type!='Journal'
           GROUP BY l.right_id HAVING COUNT(*) > 1"""
    ):
        _require(abs(r["vsum"] - r["bamt"]) <= MISMATCH_MAX_PAISE,
                 f"Bank {r['tid']}: {r['n']} vouchers sum {r['vsum']} != bank {r['bamt']}", failures)
    for r in conn.execute(
        """SELECT l.left_id AS vno, COUNT(*) AS n, SUM(b.amount_paise) AS bsum, MAX(v.amount_paise) AS vamt
           FROM links l JOIN vouchers v ON v.voucher_no=l.left_id
           JOIN bank_lines b ON b.txn_id=l.right_id
           WHERE l.left_source='tally' AND l.match_type!='review' AND v.voucher_type!='Journal'
           GROUP BY l.left_id HAVING COUNT(*) > 1"""
    ):
        _require(abs(r["bsum"] - r["vamt"]) <= MISMATCH_MAX_PAISE,
                 f"Voucher {r['vno']}: bank sum {r['bsum']} != voucher {r['vamt']}", failures)

    failures = buckets["voucher_allocation_conservation"]
    # 4. Allocations: present iff confirmed SAP-Tally link; never lose > mismatch tolerance.
    alloc_mismatch = conn.execute(
        """SELECT v.voucher_no, v.amount_paise,
                  (SELECT COALESCE(SUM(a.amount_paise),0) FROM allocations a
                   WHERE a.voucher_no=v.voucher_no AND a.confirmed=1) AS asum
           FROM vouchers v
           WHERE EXISTS (SELECT 1 FROM links l
                         WHERE l.right_source='tally' AND l.right_id=v.voucher_no AND l.match_type!='review')"""
    )
    for r in alloc_mismatch:
        gap = r["amount_paise"] - r["asum"]
        _require(0 <= gap <= MISMATCH_MAX_PAISE,
                 f"Voucher {r['voucher_no']}: amount {r['amount_paise']} vs allocated {r['asum']}", failures)

    failures = buckets["one_specific_exception_and_full_coverage"]
    # 5. Exceptions: <=1 per record (PK), no contradiction, full Tally/Bank coverage.
    bad_exc = conn.execute(
        """SELECT COUNT(*) FROM exceptions e
           WHERE (e.source='bank' AND e.exception_type='unmatched'
                  AND EXISTS (SELECT 1 FROM links l WHERE l.right_source='bank' AND l.right_id=e.record_id))
              OR (e.source='tally' AND e.exception_type='unmatched'
                  AND EXISTS (SELECT 1 FROM links l WHERE l.left_source='tally' AND l.left_id=e.record_id))
              OR (e.source='sap' AND e.exception_type='unmatched')"""
    ).fetchone()[0]
    _require(bad_exc == 0, f"{bad_exc} contradictory exceptions", failures)

    uncovered = conn.execute(
        """SELECT
             (SELECT COUNT(*) FROM vouchers v
               WHERE NOT EXISTS (SELECT 1 FROM links l WHERE (l.left_source='tally' AND l.left_id=v.voucher_no)
                                                          OR (l.right_source='tally' AND l.right_id=v.voucher_no))
                 AND NOT EXISTS (SELECT 1 FROM exceptions e WHERE e.source='tally' AND e.record_id=v.voucher_no))
           + (SELECT COUNT(*) FROM bank_lines b
               WHERE NOT EXISTS (SELECT 1 FROM links l WHERE l.right_source='bank' AND l.right_id=b.txn_id)
                 AND NOT EXISTS (SELECT 1 FROM exceptions e WHERE e.source='bank' AND e.record_id=b.txn_id))"""
    ).fetchone()[0]
    _require(uncovered == 0, f"{uncovered} Tally/Bank records have neither link nor exception", failures)

    # 6. Monthly bank identity + BRS zero difference + independent SQL recomputation.
    opening = ingest_report.get("opening") or {}
    prev_close = opening.get("bank_paise")
    if prev_close is None:
        first = conn.execute("SELECT balance_paise, direction, amount_paise FROM bank_lines ORDER BY seq_no LIMIT 1").fetchone()
        prev_close = first["balance_paise"] - (first["amount_paise"] if first["direction"] == "in" else -first["amount_paise"]) if first else 0

    for m, figures in mis_result["summary"].items():
        aud = mis_result["audit"][m]
        ncf = json_rupees_to_paise(figures["net_cash_flow"])
        close = json_rupees_to_paise(figures["closing_bank_balance"])
        failures = buckets["monthly_opening_plus_ncf_equals_closing"]
        _require(prev_close + ncf == close,
                 f"{m}: bank opening {prev_close} + NCF {ncf} != closing {close}", failures)
        prev_close = close
        failures = buckets["brs_closes_to_zero"]
        _require(aud["brs"]["difference_paise"] == 0,
                 f"{m}: BRS off by {aud['brs']['difference_paise']} paise", failures)

        failures = buckets["sql_vs_python_mis_recomputation"]
        sql_rev = conn.execute(
            "SELECT COALESCE(SUM(net_paise),0) FROM invoices WHERE doc_type='Sales' AND substr(posting_date,1,7)=?", (m,)
        ).fetchone()[0]
        sql_exp = conn.execute(
            "SELECT COALESCE(SUM(net_paise),0) FROM invoices WHERE doc_type='Purchase' AND substr(posting_date,1,7)=?", (m,)
        ).fetchone()[0]
        sql_ncf = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN direction='in' THEN amount_paise ELSE -amount_paise END),0) FROM bank_lines WHERE substr(txn_date,1,7)=?", (m,)
        ).fetchone()[0]
        _require(sql_rev == json_rupees_to_paise(figures["revenue"]), f"{m}: SQL revenue differs", failures)
        _require(sql_exp == json_rupees_to_paise(figures["expenses"]), f"{m}: SQL expenses differs", failures)
        _require(sql_ncf == ncf, f"{m}: SQL net_cash_flow differs", failures)

        # Independent SQL AR/AP using per-invoice paid subquery.
        for doc_type, field in (("Sales", "receivables_outstanding"), ("Purchase", "payables_outstanding")):
            total = 0
            rows = conn.execute(
                """SELECT i.doc_no, i.net_paise, i.gross_paise, p.tds_rate,
                          COALESCE((SELECT SUM(a.amount_paise) FROM allocations a
                                    JOIN vouchers v ON v.voucher_no=a.voucher_no
                                    LEFT JOIN duplicate_vouchers d ON d.voucher_no=v.voucher_no
                                    WHERE a.doc_no=i.doc_no AND a.confirmed=1 AND d.voucher_no IS NULL
                                      AND v.direction=v.eff_direction AND v.txn_date <= ?), 0) AS paid
                   FROM invoices i JOIN parties p ON p.party_id=i.party_id
                   WHERE i.doc_type=? AND i.posting_date <= ?""",
                (aud["brs"]["as_of"], doc_type, aud["brs"]["as_of"]),
            )
            for r in rows:
                if r["tds_rate"] is None:
                    total += r["gross_paise"]
                else:
                    need = expected_cash_paise(r["net_paise"], r["gross_paise"], Decimal(r["tds_rate"]))
                    if r["paid"] < need - ROUNDING_TOLERANCE_PAISE:
                        total += r["gross_paise"]
            _require(total == json_rupees_to_paise(figures[field]), f"{m}: SQL {field} differs ({total})", failures)

    return [
        {"name": name, "passed": not buckets[name], "failures": buckets[name]}
        for name in DB_GATE_NAMES
    ]


def run_db_checks(
    conn: sqlite3.Connection, ingest_report: dict, mis_result: dict, *, strict: bool = True
) -> list[str]:
    """Backward-compatible wrapper: raises CheckError on any failed gate unless strict=False."""
    results = evaluate_db_checks(conn, ingest_report, mis_result)
    messages = [msg for g in results for msg in g["failures"]]
    if messages and strict:
        raise CheckError("Built-in checks failed:\n - " + "\n - ".join(messages))
    return [g["name"] for g in results if g["passed"]]


def check_exports(conn: sqlite3.Connection, out_dir: str | Path) -> None:
    """Gate 11: re-read the 3 scored files from disk and verify schema, domains and DB parity."""
    out = Path(out_dir)
    with (out / "matches.csv").open(newline="", encoding="utf-8") as f:
        r = csv.reader(f)
        match_header = next(r, None)
        match_rows = list(r)
    with (out / "exceptions.csv").open(newline="", encoding="utf-8") as f:
        r = csv.reader(f)
        exc_header = next(r, None)
        exc_rows = list(r)
    if match_header != MATCH_COLUMNS:
        raise CheckError(f"matches.csv header differs from required format: {match_header}")
    if exc_header != EXC_COLUMNS:
        raise CheckError(f"exceptions.csv header differs from required format: {exc_header}")
    matches = [dict(zip(MATCH_COLUMNS, row)) for row in match_rows]
    excs = [dict(zip(EXC_COLUMNS, row)) for row in exc_rows]
    if any(len(row) != len(MATCH_COLUMNS) for row in match_rows):
        raise CheckError("matches.csv has rows with the wrong column count")
    if any(len(row) != len(EXC_COLUMNS) for row in exc_rows):
        raise CheckError("exceptions.csv has rows with the wrong column count")

    db_links = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    db_exc = conn.execute("SELECT COUNT(*) FROM exceptions").fetchone()[0]
    if len(matches) != db_links or len(excs) != db_exc:
        raise CheckError(f"Export row count mismatch: matches {len(matches)}/{db_links}, exceptions {len(excs)}/{db_exc}")

    for m in matches:
        if (m["left_source"], m["right_source"]) not in (("sap", "tally"), ("tally", "bank")):
            raise CheckError(f"matches.csv invalid source pair: {m['left_source']}->{m['right_source']}")
        if m["match_type"] not in ("exact", "fuzzy", "review"):
            raise CheckError(f"matches.csv invalid match_type {m['match_type']!r} on {m['left_id']}->{m['right_id']}")
        try:
            conf = float(m["confidence"])
        except ValueError as exc:
            raise CheckError(f"matches.csv non-numeric confidence {m['confidence']!r}") from exc
        if not (0.0 <= conf <= 1.0) or not m["left_id"] or not m["right_id"]:
            raise CheckError(f"matches.csv bad confidence/blank ID on {m}")

    seen_exc: set[tuple[str, str]] = set()
    for e in excs:
        key = (e["source"], e["record_id"])
        if e["source"] not in ("sap", "tally", "bank") or not e["record_id"]:
            raise CheckError(f"exceptions.csv invalid source/record_id: {key}")
        if e["exception_type"] not in ("unmatched", "duplicate", "amount_mismatch", "needs_review"):
            raise CheckError(f"exceptions.csv invalid type {e['exception_type']!r} on {key}")
        if key in seen_exc:
            raise CheckError(f"exceptions.csv repeats record {key}")
        seen_exc.add(key)
        if not e["note"].strip():
            raise CheckError(f"exceptions.csv blank note on {key}")

    try:
        summary = json.loads((out / "mis_summary.json").read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CheckError(f"mis_summary.json is not valid JSON: {exc}") from exc
    if not isinstance(summary, dict):
        raise CheckError("mis_summary.json must be an object keyed by YYYY-MM")

    db_rows = {r["month"]: r for r in conn.execute("SELECT * FROM mis_monthly ORDER BY month")}
    if set(summary) != set(db_rows):
        raise CheckError(f"mis_summary.json months {sorted(summary)} != DB months {sorted(db_rows)}")
    for m, r in db_rows.items():
        got = summary[m]
        if not isinstance(got, dict) or set(got) != MIS_ALL_KEYS:
            missing = sorted(MIS_ALL_KEYS - set(got)) if isinstance(got, dict) else []
            extra = sorted(set(got) - MIS_ALL_KEYS) if isinstance(got, dict) else []
            raise CheckError(f"{m}: mis_summary keys differ (missing={missing}, extra={extra})")
        for col, key in MIS_MONEY_KEYS:
            try:
                paise = json_rupees_to_paise(got[key], where=f"{m}.{key}")
            except (ValueError, ArithmeticError) as exc:
                raise CheckError(f"{m}.{key}: non-2-decimal amount {got[key]!r}") from exc
            if paise != r[col]:
                raise CheckError(f"{m}.{key}: JSON {got[key]} != DB {r[col]}")
        if not isinstance(got["unreconciled_count"], int) or got["unreconciled_count"] != r["unreconciled_count"]:
            raise CheckError(f"{m}.unreconciled_count mismatch: {got['unreconciled_count']} != {r['unreconciled_count']}")
        top = got["top_5_vendors"]
        if not isinstance(top, list) or len(top) > 5:
            raise CheckError(f"{m}.top_5_vendors must be a list of at most 5 entries")
        try:
            got_top = [(v["vendor"], json_rupees_to_paise(v["net_amount"])) for v in top]
            db_top = [(v["vendor"], json_rupees_to_paise(v["net_amount"])) for v in json.loads(r["top_5_vendors_json"])]
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise CheckError(f"{m}.top_5_vendors malformed: {top!r}") from exc
        if any(set(v) != {"vendor", "net_amount"} for v in top) or got_top != db_top:
            raise CheckError(f"{m}.top_5_vendors differs from DB order/names/amounts")
