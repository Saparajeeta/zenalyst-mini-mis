"""Standard-library unittest suite: python3 -m unittest discover -s tests -v

Covers:
- worked examples & rounding (whole-rupee half-even TDS; Decimal('1E+2') regression);
- strict date / amount parsing (no day-month guessing, single-digit day support);
- subset-sum pruning order and continuation reference lists;
- synthetic packs: single month, empty narration, duplicates, negative cash flow,
  rejected negative/corrupt inputs, idempotent second run;
- full data pack (skipped automatically if confidential data/ is absent):
  3 BRS months close to 0 paise, 7+ key numbers recomputed straight from raw CSVs
  with csv.DictReader + Decimal (no project code), July key comparison.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import random
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mis.checks import CheckError, check_exports  # noqa: E402
from mis.cli import main as cli_main, run_pipeline  # noqa: E402
from mis.common import (  # noqa: E402
    DataError,
    expected_cash_paise,
    format_indian,
    format_signed_indian,
    json_rupees_to_paise,
    parse_date,
    rupees_to_paise,
    tds_paise,
)
from mis.ingest import ingest_all  # noqa: E402
from mis.db import connect  # noqa: E402
from mis.parties import extract_references  # noqa: E402
from mis.reconcile import SUBSET_POOL_LIMIT, _find_subsets  # noqa: E402


class TestMoneyAndDates(unittest.TestCase):
    def test_worked_example_sbc_897(self):
        # Pack worked example: net 1,90,814.34 + GST = 2,44,242.36; TDS 0.1% = Rs 191.
        net, gst, gross = 19_081_434, 5_342_802, 24_424_236
        self.assertEqual(net + gst, gross)
        self.assertEqual(tds_paise(net, Decimal("0.001")), 19_100)
        self.assertEqual(expected_cash_paise(net, gross, Decimal("0.001")), 24_405_136)

    def test_worked_example_inv_2113(self):
        net = 138_960_700   # Rs 13,89,607.00 in paise
        gross = 163_973_626  # Rs 16,39,736.26 in paise; TDS 2% = Rs 27,792 -> Rs 16,11,944.26
        self.assertEqual(expected_cash_paise(net, gross, Decimal("0.02")), 161_194_426)

    def test_half_even_whole_rupee(self):
        # Net Rs 9,04,850 x 1% = Rs 9,048.50 -> 9,048 (even); Rs 9,049.50 -> 9,050 (even).
        self.assertEqual(tds_paise(90_485_000, Decimal("0.01")), 904_800)
        self.assertEqual(tds_paise(90_495_000, Decimal("0.01")), 905_000)
        # Regression guard: must round to whole rupees, not whole paise.
        self.assertNotEqual(tds_paise(19_081_434, Decimal("0.001")), 19_081)

    def test_indian_and_plain_paise(self):
        self.assertEqual(rupees_to_paise("1,05,686.66", indian=True), 10_568_666)
        self.assertEqual(rupees_to_paise("105686.66"), 10_568_666)
        self.assertEqual(json_rupees_to_paise("3,64,50,000.00"), 3_645_000_000)
        self.assertEqual(format_indian(-1_960_407_761), "-1,96,04,077.61")
        self.assertEqual(format_signed_indian(-59_000), "-590.00")
        self.assertEqual(format_signed_indian(19_222_254), "+1,92,222.54")
        self.assertEqual(format_signed_indian(0), "0.00")
        for bad in ("10,56,86.66", "1,23,456", "", "abc"):
            with self.assertRaises(DataError):
                rupees_to_paise(bad, indian=True)

    def test_strict_dates(self):
        self.assertEqual(parse_date("08.06.2026")[0], date(2026, 6, 8))
        self.assertEqual(parse_date("8-Jun-26")[0], date(2026, 6, 8))
        self.assertEqual(parse_date("01-Oct-2026")[0], date(2026, 10, 1))
        self.assertEqual(parse_date("1/10/2026")[0], date(2026, 10, 1))
        self.assertEqual(parse_date("2026-10-01")[0], date(2026, 10, 1))
        self.assertEqual(parse_date("4-Sept-26")[0], date(2026, 9, 4))
        for bad in ("31/02/2026", "2026-13-01", "", "06/08/26"):
            with self.assertRaises(DataError):
                parse_date(bad)


class TestMatchingPrimitives(unittest.TestCase):
    def test_subset_sum_ascending_prune(self):
        # Large item first in input must not prune smaller items that sum to target.
        items = [("BIG", 95_000), ("INV-B", 40_000), ("INV-C", 50_000)]
        self.assertEqual(_find_subsets(items, 90_000), [("INV-B", "INV-C")])

    def test_subset_sum_ambiguity_capped(self):
        items = [("A", 10), ("B", 20), ("C", 30), ("D", 30)]
        sols = _find_subsets(items, 50)
        self.assertEqual(len(sols), 2)  # A+B+D? (10+20+30 twice) -> ambiguous, never guessed

    def test_subset_pool_cap_telemetry(self):
        items = [(f"V{i:02d}", 100) for i in range(SUBSET_POOL_LIMIT + 5)]
        tele: dict = {}
        _find_subsets(items, 300, telemetry=tele)
        self.assertEqual(tele["subset_calls"], 1)
        self.assertEqual(tele["subset_max_eligible"], SUBSET_POOL_LIMIT + 5)
        self.assertEqual(tele["subset_pool_capped"], 1)

    def test_continuation_references(self):
        self.assertEqual(extract_references("Being receipt against Inv 2133, 2168"), ["INV-2133", "INV-2168"])
        self.assertEqual(extract_references("against Inv 2224, TDS deducted"), ["INV-2224"])
        self.assertEqual(extract_references(""), [])


SAP_HEADER = ["Posting Date", "Document No", "Document Type", "Customer/Vendor ID", "Customer/Vendor Name", "Reference", "Net Amount", "GST Amount", "Gross Amount", "Due Date"]
TALLY_HEADER = ["Date", "Voucher Type", "Voucher No", "Party Ledger", "Narration", "Debit", "Credit"]
BANK_HEADER = ["Txn Date", "Value Date", "Description", "Ref / Cheque No", "Debit", "Credit", "Balance", "Txn ID"]


def write_pack(folder: Path, sap: list[list[str]], tally: list[list[str]], bank: list[list[str]], opening: int = 1_000_000) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, header, rows in (
        ("sap_invoices.csv", SAP_HEADER, sap),
        ("tally_vouchers.csv", TALLY_HEADER, tally),
        ("bank_statement.csv", BANK_HEADER, bank),
    ):
        with (folder / name).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
    (folder / "opening_balances.json").write_text(json.dumps({
        "as_of": "2026-07-01",
        "tally_bank_ledger_opening_balance": opening / 100,
        "bank_statement_opening_balance": opening / 100,
    }), encoding="utf-8")


class TestIngestAndDashboardHardening(unittest.TestCase):
    def test_csv_quoted_embedded_newline_and_unicode_line_separators(self):
        with tempfile.TemporaryDirectory() as td:
            indir, outdir = Path(td) / "in", Path(td) / "out"
            narr = "Recd against Inv 1001\nsecond line\u0085nel\u2028para, TDS deducted"
            sap = [["01.07.2026", "S1", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1001", "1000.00", "180.00", "1180.00", "31.07.2026"]]
            tally = [["2026-07-05", "Receipt", "R1", "Alpha Infra", narr, "1,160.00", ""]]
            bank = [["05/07/2026", "05/07/2026", "NEFT CR-ICIC0000456-ALPHA INFRA", "U1", "", "1160.00", "11160.00", "B1"]]
            write_pack(indir, sap, tally, bank, opening=1_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                rep = run_pipeline(indir, outdir, strict=True)
            self.assertEqual(rep["sources"]["tally"]["rows"], 1)
            self.assertEqual(rep["checks_failed"], {})
            conn = connect(outdir / "mis.db")
            try:
                got = conn.execute("SELECT narration FROM vouchers WHERE voucher_no='R1'").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(got, narr)
            with (outdir / "matches.csv").open(newline="", encoding="utf-8") as f:
                self.assertEqual(len(list(csv.DictReader(f))), 2)

    def test_duplicate_sap_reference_names_both_documents(self):
        with tempfile.TemporaryDirectory() as td:
            indir, outdir = Path(td) / "in", Path(td) / "out"
            sap = [
                ["01.07.2026", "P1", "Purchase", "V1", "Beta Steels", "BTS/101/26-27", "100.00", "18.00", "118.00", "31.07.2026"],
                ["02.07.2026", "P2", "Purchase", "V1", "Beta Steels", "BTS/101/26-27", "100.00", "18.00", "118.00", "31.07.2026"],
            ]
            write_pack(indir, sap, [], [], opening=1_000_000)
            with self.assertRaises(DataError) as cm:
                run_pipeline(indir, outdir)
            msg = str(cm.exception)
            for needle in ("BTS/101/26-27", "P1", "P2", "duplicate bill vs credit/debit note"):
                self.assertIn(needle, msg)

    def test_reimport_same_db_prunes_vanished_party_and_reclassified_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            indir, outdir = Path(td) / "in", Path(td) / "out"
            sap1 = [
                ["01.07.2026", "S1", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1001", "1000.00", "180.00", "1180.00", "31.07.2026"],
                ["02.07.2026", "P9", "Purchase", "V9", "Zeta Traders", "ZT/9/26-27", "100.00", "18.00", "118.00", "31.07.2026"],
            ]
            tally1 = [
                ["2026-07-05", "Receipt", "R1", "Alpha Infra", "Recd against Inv 1001", "1,160.00", ""],
                ["2026-07-06", "Payment", "PAY9", "Zeta Traders", "Against ZT/9/26-27", "", "118.00"],
            ]
            bank1 = [
                ["05/07/2026", "05/07/2026", "NEFT CR-ICIC0000456-ALPHA INFRA", "U1", "", "1160.00", "11160.00", "B1"],
                ["06/07/2026", "06/07/2026", "NEFT DR-KARB0000123-ZETA TRADERS", "U2", "118.00", "", "11042.00", "B2"],
            ]
            write_pack(indir, sap1, tally1, bank1, opening=1_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                run_pipeline(indir, outdir, strict=True)
            conn = connect(outdir / "mis.db")
            try:
                self.assertEqual(conn.execute("SELECT party_id FROM vouchers WHERE voucher_no='PAY9'").fetchone()[0], "V9")
                self.assertEqual(conn.execute("SELECT party_id FROM vouchers WHERE voucher_no='R1'").fetchone()[0], "C1")
            finally:
                conn.close()

            # Re-import into the SAME output DB: V9 vanishes from SAP while PAY9 remains, and R1's ledger
            # becomes an internal category; neither stale party_id nor an FK failure may survive.
            sap2 = [sap1[0]]
            tally2 = [
                ["2026-07-05", "Receipt", "R1", "Bank Charges", "Recd against Inv 1001", "1,160.00", ""],
                tally1[1],
            ]
            write_pack(indir, sap2, tally2, bank1, opening=1_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                rep = run_pipeline(indir, outdir)
            self.assertEqual(rep["checks_failed"], {})
            conn = connect(outdir / "mis.db")
            try:
                self.assertIsNone(conn.execute("SELECT party_id FROM parties WHERE party_id='V9'").fetchone())
                self.assertEqual(conn.execute("SELECT party_id, category FROM vouchers WHERE voucher_no='R1'").fetchone()[:], (None, "bank_charges"))
                self.assertIsNone(conn.execute("SELECT party_id FROM vouchers WHERE voucher_no='PAY9'").fetchone()[0])
            finally:
                conn.close()

    def test_dashboard_clarity_hooks_and_minimised_record_payload(self):
        import re
        with tempfile.TemporaryDirectory() as td:
            indir, outdir = Path(td) / "in", Path(td) / "out"
            sap = [["01.07.2026", "P1", "Purchase", "V1", "Beta Steels Pvt Ltd", "BTS/101/26-27", "500.00", "90.00", "590.00", "31.07.2026"]]
            # Late-Oct voucher stays in clearing at cut-off; 4 months exercise dynamic WC chart height.
            tally = [["2026-10-30", "Payment", "PAY1", "Beta Steels", "Against BTS/101/26-27", "", "590.00"]]
            bank = [["07/07/2026", "07/07/2026", "SENTINEL RAW BANK NARRATION SECRET", "U3", "5.00", "", "9995.00", "B3"]]
            write_pack(indir, sap, tally, bank, opening=1_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                run_pipeline(indir, outdir)
            page = (outdir / "dashboard.html").read_text(encoding="utf-8")
            for hook in ("Receivables (gross, incl. GST)", "Payables (gross, incl. GST)",
                         "book voucher(s) in clearing", "niceStep", "wcH"):
                self.assertIn(hook, page)
            payload = json.loads(re.search(r'<script id="mis-data"[^>]*>(.*?)</script>', page, re.S).group(1))
            self.assertEqual(payload["summary"], json.loads((outdir / "mis_summary.json").read_text()))
            self.assertEqual(payload["months"], ["2026-07", "2026-08", "2026-09", "2026-10"])
            for key, rec in payload["records"].items():
                self.assertNotIn("balance", rec, key)
                if key.startswith("bank:"):
                    self.assertNotIn("SENTINEL", json.dumps(rec))
            oct_exc = [e for e in payload["exceptions"] if e["record_id"] == "PAY1"]
            self.assertEqual(len(oct_exc), 1)
            self.assertEqual(oct_exc[0]["exception_type"], "unmatched")
            self.assertAlmostEqual(oct_exc[0]["amount"], 590.0)


class TestSyntheticPacks(unittest.TestCase):
    def test_single_month_empty_narration_duplicate_and_negative_ncf(self):
        with tempfile.TemporaryDirectory() as td:
            indir, outdir = Path(td) / "in", Path(td) / "out"
            # Customer 1,000 net + 180 GST = 1,180 gross; TDS 2% = 20 -> 1,160 paid.
            # Vendor 5,000 net + 900 GST = 5,900 gross; TDS 2% = 100 -> 5,800 paid (entered twice!).
            # Unbooked bank charge 5.00 => NCF = 1160 - 5800 - 5 = -4,645.00 (negative).
            sap = [
                ["01.07.2026", "S1", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1001", "1000.00", "180.00", "1180.00", "31.07.2026"],
                ["02.07.2026", "P1", "Purchase", "V1", "Beta Steels Pvt Ltd", "BTS/101/26-27", "5000.00", "900.00", "5900.00", "31.07.2026"],
                ["03.07.2026", "P2", "Purchase", "V2", "Gamma Hardware", "GH/7/26-27", "50.00", "9.00", "59.00", "31.07.2026"],
            ]
            # Explicit ref on R1 teaches C1's 2% rate unambiguously.
            tally = [
                ["2026-07-05", "Receipt", "R1", "Alpha Infra", "Recd against Inv 1001, TDS deducted", "1,160.00", ""],
                ["2026-07-06", "Payment", "PAY1", "Beta Steels", "Being payment against BTS/101/26-27", "", "5,800.00"],
                ["2026-07-06", "Payment", "PAY2", "Beta Steels", "Being payment against BTS/101/26-27", "", "5,800.00"],  # duplicate
            ]
            bank = [
                ["05/07/2026", "05/07/2026", "NEFT CR-ICIC0000456-ALPHA INFRA", "U1", "", "1160.00", "21160.00", "B1"],
                ["06/07/2026", "06/07/2026", "NEFT DR-KARB0000123-BETA STEELS", "U2", "5800.00", "", "15360.00", "B2"],
                ["07/07/2026", "07/07/2026", "NEFT CHGS", "U3", "5.00", "", "15355.00", "B3"],
            ]
            write_pack(indir, sap, tally, bank, opening=2_000_000)
            run_pipeline(indir, outdir)
            summary = json.loads((outdir / "mis_summary.json").read_text())
            self.assertEqual(list(summary), ["2026-07"])
            s = summary["2026-07"]
            self.assertEqual(s["revenue"], 1000.0)
            self.assertEqual(s["expenses"], 5050.0)
            self.assertEqual(s["net_cash_flow"], -4645.0)
            self.assertEqual(s["closing_bank_balance"], 15355.0)
            self.assertEqual(s["receivables_outstanding"], 0.0)  # S1 fully covered net of TDS
            self.assertEqual(s["payables_outstanding"], 59.0)    # P2 unpaid -> full gross open
            self.assertEqual(s["unreconciled_count"], 1)
            self.assertEqual(s["unreconciled_amount"], 5.0)

            with (outdir / "exceptions.csv").open(newline="", encoding="utf-8") as f:
                exc = {(r["source"], r["record_id"]): r["exception_type"] for r in csv.DictReader(f)}
            self.assertEqual(exc, {("tally", "PAY2"): "duplicate", ("bank", "B3"): "unmatched"})
            with (outdir / "matches.csv").open(newline="", encoding="utf-8") as f:
                matches = {(m["left_id"], m["right_id"]) for m in csv.DictReader(f)}
            self.assertEqual(matches, {("S1", "R1"), ("P1", "PAY1"), ("R1", "B1"), ("PAY1", "B2")})

            conn = sqlite3.connect(outdir / "mis.db")
            brs = json.loads(conn.execute("SELECT brs_json FROM mis_monthly WHERE month='2026-07'").fetchone()[0])
            self.assertEqual(brs["difference_paise"], 0)
            # Book = 20000 + 1160 - 5800 - 5800 = 9560; +5800 dup - 5 unbooked = 15355.
            self.assertEqual(brs["book_closing_paise"], 956_000)
            conn.close()

            # Idempotency: second run into same output dir is byte-identical.
            h1 = {p.name: p.read_bytes() for p in outdir.glob("*") if p.suffix in (".csv", ".json") and p.name != "run_report.json"}
            run_pipeline(indir, outdir)
            h2 = {p.name: p.read_bytes() for p in outdir.glob("*") if p.suffix in (".csv", ".json") and p.name != "run_report.json"}
            self.assertEqual(h1, h2)

    def test_gap_month_carries_balances_forward(self):
        with tempfile.TemporaryDirectory() as td:
            indir, outdir = Path(td) / "in", Path(td) / "out"
            # Activity in Jul and Sep, nothing at all in Aug: Aug must still appear with 0 NCF.
            bank = [
                ["15/07/2026", "15/07/2026", "NEFT CHGS", "U1", "100.00", "", "9900.00", "BJ"],
                ["15/09/2026", "15/09/2026", "NEFT CHGS", "U2", "50.00", "", "9850.00", "BS"],
            ]
            write_pack(indir, [], [], bank, opening=1_000_000)
            run_pipeline(indir, outdir)
            s = json.loads((outdir / "mis_summary.json").read_text())
            self.assertEqual(list(s), ["2026-07", "2026-08", "2026-09"])
            self.assertEqual(s["2026-08"]["net_cash_flow"], 0.0)
            self.assertEqual(s["2026-08"]["closing_bank_balance"], 9900.0)
            self.assertEqual(s["2026-09"]["closing_bank_balance"], 9850.0)
            conn = sqlite3.connect(outdir / "mis.db")
            for m, bj in conn.execute("SELECT month, brs_json FROM mis_monthly ORDER BY month"):
                brs = json.loads(bj)
                self.assertEqual(brs["difference_paise"], 0, m)
                for row in brs["bridge"] + brs["lines"]:
                    self.assertFalse(row["formatted"].startswith("--"), row)
            conn.close()

    def test_negative_invoice_amount_rejected_loudly(self):
        with tempfile.TemporaryDirectory() as td:
            indir = Path(td) / "in"
            sap = [["01.07.2026", "CN1", "Sales", "C1", "Alpha", "CN-1", "-100.00", "-18.00", "-118.00", "31.07.2026"]]
            write_pack(indir, sap, [], [], opening=0)
            conn = connect(Path(td) / "t.db")
            with self.assertRaises(DataError):
                ingest_all(conn, indir)
            conn.close()

    def test_broken_bank_running_balance_warns_by_default_and_strict_fails(self):
        with tempfile.TemporaryDirectory() as td:
            indir, outdir, strict_dir = Path(td) / "in", Path(td) / "out", Path(td) / "strict"
            bank = [["01/07/2026", "01/07/2026", "NEFT CHGS", "U1", "5.00", "", "9999.00", "B1"]]  # should be 9995.00
            write_pack(indir, [], [], bank, opening=1_000_000)

            # Default: all scored files + dashboard + run_report are still produced; CLI exits 0 with a warning.
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli_main(["--input", str(indir), "--output", str(outdir)])
            self.assertEqual(rc, 0)
            self.assertIn("WARNING", err.getvalue())
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json", "dashboard.html", "run_report.json"):
                self.assertTrue((outdir / name).is_file(), name)
            rep = json.loads((outdir / "run_report.json").read_text())
            self.assertEqual(rep["status"], "checks_failed")
            self.assertIn("bank_running_balance", rep["checks_failed"])
            import re
            mdata = re.search(r'<script id="mis-data"[^>]*>(.*?)</script>', (outdir / "dashboard.html").read_text(), re.S)
            self.assertIsNotNone(mdata)
            dchecks = json.loads(mdata.group(1))["checks"]
            self.assertIn("bank_running_balance", dchecks["failed"])
            self.assertTrue(dchecks["export_ok"])

            # Library strict=True raises CheckError (after leaving diagnostic outputs + run_report.json).
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(CheckError):
                    run_pipeline(indir, strict_dir, strict=True)
            self.assertTrue((strict_dir / "mis_summary.json").is_file())
            self.assertIn("bank_running_balance", json.loads((strict_dir / "run_report.json").read_text())["checks_failed"])

            # CLI --strict exits 1.
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_strict = cli_main(["--input", str(indir), "--output", str(Path(td) / "cli_strict"), "--strict"])
            self.assertEqual(rc_strict, 1)

    @staticmethod
    def _mini_rows():
        sap = [
            ["01.07.2026", "S1", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1001", "1000.00", "180.00", "1180.00", "31.07.2026"],
            ["02.07.2026", "P1", "Purchase", "V1", "Beta Steels Pvt Ltd", "BTS/101/26-27", "5000.00", "900.00", "5900.00", "31.07.2026"],
        ]
        tally = [
            ["2026-07-05", "Receipt", "R1", "Alpha Infra", "Recd against Inv 1001, TDS deducted", "1,160.00", ""],
            ["2026-07-06", "Payment", "PAY1", "Beta Steels", "Being payment against BTS/101/26-27", "", "5,800.00"],
            ["2026-07-06", "Payment", "PAY2", "Beta Steels", "Being payment against BTS/101/26-27", "", "5,800.00"],
        ]
        bank = [
            ["05/07/2026", "05/07/2026", "NEFT CR-ICIC0000456-ALPHA INFRA", "U1", "", "1160.00", "21160.00", "B1"],
            ["06/07/2026", "06/07/2026", "NEFT DR-KARB0000123-BETA STEELS", "U2", "5800.00", "", "15360.00", "B2"],
        ]
        return sap, tally, bank

    def test_shuffled_sap_tally_rows_are_byte_identical(self):
        sap, tally, bank = self._mini_rows()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_in, base_out = td / "base_in", td / "base_out"
            write_pack(base_in, sap, tally, bank, opening=2_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                run_pipeline(base_in, base_out)
            for seed in range(5):
                ind, outd = td / f"in{seed}", td / f"out{seed}"
                sr, tr = list(sap), list(tally)
                random.Random(seed).shuffle(sr)
                random.Random(seed + 50).shuffle(tr)
                write_pack(ind, sr, tr, bank, opening=2_000_000)
                with contextlib.redirect_stdout(io.StringIO()):
                    run_pipeline(ind, outd)
                for name in ("matches.csv", "exceptions.csv", "mis_summary.json"):
                    self.assertEqual((outd / name).read_bytes(), (base_out / name).read_bytes(), f"seed {seed} {name}")
            with (base_out / "exceptions.csv").open(newline="", encoding="utf-8") as f:
                exc = {r["record_id"]: r["exception_type"] for r in csv.DictReader(f)}
            self.assertEqual(exc, {"PAY2": "duplicate"})

    def test_header_discovery_ignores_keys_bonus_and_outputs(self):
        sap, tally, bank = self._mini_rows()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_in, base_out = td / "base_in", td / "base_out"
            write_pack(base_in, sap, tally, bank, opening=2_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                run_pipeline(base_in, base_out)

            ren = td / "renamed"
            ren.mkdir()
            shutil.copy(base_in / "sap_invoices.csv", ren / "SAP export Oct.csv")
            shutil.copy(base_in / "tally_vouchers.csv", ren / "bankbook.csv")
            shutil.copy(base_in / "bank_statement.csv", ren / "hdfc.csv")
            opening = json.loads((base_in / "opening_balances.json").read_text())
            (ren / "balances.json").write_text(json.dumps(opening), encoding="utf-8")
            # Decoys that must never be picked up:
            shutil.copy(base_in / "sap_invoices.csv", ren / "answer_key_sap.csv")
            (ren / "answer_key_july").mkdir()
            shutil.copy(base_in / "sap_invoices.csv", ren / "answer_key_july" / "sap_invoices.csv")
            (ren / "bonus").mkdir()
            (ren / "bonus" / "rules_sample.md").write_text("Materials: plumbing\n", encoding="utf-8")
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json", "standard_records.csv"):
                (ren / name).write_text("junk\n", encoding="utf-8")

            ren_out = td / "ren_out"
            with contextlib.redirect_stdout(io.StringIO()):
                rep = run_pipeline(ren, ren_out)
            self.assertEqual(rep["resolved_files"]["sap"], "SAP export Oct.csv")
            self.assertEqual(rep["resolved_files"]["tally"], "bankbook.csv")
            self.assertEqual(rep["resolved_files"]["bank"], "hdfc.csv")
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json"):
                self.assertEqual((ren_out / name).read_bytes(), (base_out / name).read_bytes(), name)

            # Ambiguous non-canonical CSVs fail loudly instead of guessing.
            shutil.copy(base_in / "sap_invoices.csv", ren / "SAP export copy.csv")
            with self.assertRaises(DataError):
                run_pipeline(ren, td / "amb_out")

    def test_missing_column_is_clean_data_error(self):
        sap, tally, bank = self._mini_rows()
        with tempfile.TemporaryDirectory() as td:
            ind = Path(td) / "in"
            write_pack(ind, sap, tally, bank, opening=2_000_000)
            text = (ind / "sap_invoices.csv").read_text().replace("Gross Amount", "Total")
            (ind / "sap_invoices.csv").write_text(text, encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli_main(["--input", str(ind), "--output", str(Path(td) / "out")])
            self.assertEqual(rc, 1)
            self.assertIn("RUN FAILED:", err.getvalue())
            self.assertIn("Gross Amount", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())

    def test_rules_flag_runs_offline_engine_and_keeps_core_identical(self):
        sap, tally, bank = self._mini_rows()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, plain_out, rules_out = td / "in", td / "plain", td / "rules"
            write_pack(ind, sap, tally, bank, opening=2_000_000)
            rules_file = td / "rules.md"
            rules_file.write_text(
                "1. **One record each.** Every row in every file becomes one standard record. For SAP invoices use the posting date, for Tally the voucher date, and for the bank the transaction date.\n"
                "2. **Direction.** Money coming in is \"in\" and money going out is \"out\".\n"
                "   - Tally: Debit is in, Credit is out.\n"
                "   - Bank: Credit is in, Debit is out.\n"
                "   - SAP: sales invoices are in, purchase invoices are out.\n"
                "3. **Amount.** For SAP invoices, use the gross amount. For everything else, use the amount of the voucher or bank line. Always store it as a positive number.\n"
                "4. **Party.** Store the SAP ID for customers and vendors; blank otherwise.\n"
                "5. **Category.**\n"
                "   - Sales invoices are \"Revenue\". Money received from customers is \"Collections\".\n"
                "   - Purchase invoices and payments to vendors take the vendor's category:\n"
                "     - \"Metals\": suppliers of steel and hardware.\n"
                "   - Bank charges are \"Fees\".\n"
                "6. **Reference.**\n"
                "   - Customer invoices: INV- followed by the number, for example INV-1001.\n"
                "   - Vendor bills: prefix/number/26-27, for example BTS/101/26-27.\n"
                "   Keep a reference only if it matches an invoice of the same party in SAP. Sort them and separate with \";\".\n"
                "7. **Flags.** Sorted and separated by \";\":\n"
                "   - \"big\" when the amount is ₹1,000 or more.\n"
                "   - \"no_ref\" for a Tally receipt or payment, or a bank line, with a customer or vendor but no reference.\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                run_pipeline(ind, plain_out)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rep1 = run_pipeline(ind, rules_out, rules_path=rules_file, strict=True, rules_env={})
            self.assertEqual(rep1["bonus_rules"]["status"], "ok")
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json"):
                self.assertEqual((rules_out / name).read_bytes(), (plain_out / name).read_bytes(), name)
            with (rules_out / "standard_records.csv").open(newline="", encoding="utf-8") as f:
                rdr = csv.DictReader(f)
                self.assertEqual(rdr.fieldnames, ["source", "source_id", "txn_date", "party_id", "direction", "amount", "category", "reference", "flags"])
                std = {(r["source"], r["source_id"]): r for r in rdr}
            self.assertEqual(len(std), len(sap) + len(tally) + len(bank))
            self.assertEqual(std[("sap", "S1")]["category"], "Revenue")
            self.assertEqual(std[("sap", "P1")]["category"], "Metals")
            self.assertEqual(std[("tally", "R1")]["reference"], "INV-1001")
            self.assertEqual(std[("tally", "R1")]["flags"], "big")
            self.assertEqual(std[("bank", "B2")]["category"], "Metals")
            self.assertEqual(std[("bank", "B2")]["flags"], "big;no_ref")
            self.assertEqual(std[("tally", "PAY1")]["reference"], "BTS/101/26-27")
            self.assertTrue((rules_out / "compiled_rules.json").is_file())
            self.assertTrue((rules_out / "rule_review.md").is_file())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rep2 = run_pipeline(ind, rules_out, rules_path=rules_file, strict=True, rules_env={})
            self.assertEqual(rep2["bonus_rules"]["run"]["reused"], len(std))
            self.assertEqual(rep2["bonus_rules"]["run"]["evaluated"], 0)
            self.assertTrue(rep2["bonus_rules"]["telemetry"]["cache_hit"])

    def test_missing_rules_file_still_writes_core_and_fails_cleanly(self):
        sap, tally, bank = self._mini_rows()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, plain_out, rules_out = td / "in", td / "plain", td / "rules"
            write_pack(ind, sap, tally, bank, opening=2_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                run_pipeline(ind, plain_out)
            # Default (no --strict): exit 0, core files byte-identical, error recorded in run_report.json.
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli_main(["--input", str(ind), "--output", str(rules_out), "--rules", str(td / "absent.md")])
            self.assertEqual(rc, 0)
            self.assertIn("WARNING: bonus rule engine failed", err.getvalue())
            self.assertNotIn("RUN FAILED", err.getvalue())
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json"):
                self.assertEqual((rules_out / name).read_bytes(), (plain_out / name).read_bytes(), name)
            rep = json.loads((rules_out / "run_report.json").read_text())
            self.assertEqual(rep["bonus_rules"]["status"], "error")
            self.assertFalse(rep["bonus_rules"]["rules_file_exists"])
            # --strict enforces non-zero only AFTER writing core outputs + run_report.json + dashboard.
            strict_out, err_s = td / "rules_strict", io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_s):
                rc_s = cli_main(["--input", str(ind), "--output", str(strict_out),
                                 "--rules", str(td / "absent.md"), "--strict"])
            self.assertEqual(rc_s, 1)
            self.assertIn("RUN FAILED", err_s.getvalue())
            self.assertTrue((strict_out / "dashboard.html").is_file())
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json"):
                self.assertEqual((strict_out / name).read_bytes(), (plain_out / name).read_bytes(), name)

    def test_cross_month_sep_to_oct_core_pack(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, outd = td / "in", td / "out"
            # Opening Rs 1,00,000.00 on 1 Sep.
            # S1: net 2,000 + GST 360 = 2,360; 2% TDS = 40 -> R1 Rs 2,320 on 30-Sep, clears bank 02-Oct.
            # P1: net 10,000 + GST 1,800 = 11,800; 1% TDS = 100 -> PAY1 Rs 11,700 on 28-Sep, clears 30-Sep.
            # S2 (Oct): net 3,000 + GST 540 = 3,540; 2% TDS = 60 -> R2 Rs 3,480 on 15-Oct, clears 16-Oct.
            sap = [
                ["10.09.2026", "S1", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1001", "2000.00", "360.00", "2360.00", "10.10.2026"],
                ["20.09.2026", "P1", "Purchase", "V1", "Beta Steels Pvt Ltd", "BTS/101/26-27", "10000.00", "1800.00", "11800.00", "20.10.2026"],
                ["05.10.2026", "S2", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1002", "3000.00", "540.00", "3540.00", "05.11.2026"],
            ]
            tally = [
                ["28-Sept-26", "Payment", "PAY1", "Beta Steels", "Against BTS/101/26-27", "", "11,700.00"],
                ["30-Sep-26", "Receipt", "R1", "Alpha Infra", "Against Inv 1001, TDS deducted", "2,320.00", ""],
                ["2026-10-15", "Receipt", "R2", "Alpha Infra", "Against Inv 1002, TDS deducted", "3,480.00", ""],
            ]
            # Bank: open 100000 - 11700 = 88300 (Sep close); +2320 (02-Oct) +3480 (16-Oct) = 94100 (Oct close).
            bank = [
                ["30/09/2026", "30/09/2026", "NEFT DR-KARB0000123-BETA STEELS BTS-101", "U1", "11700.00", "", "88300.00", "B1"],
                ["02/10/2026", "02/10/2026", "NEFT CR-ICIC0000456-ALPHA INFRA INV-1001", "U2", "", "2320.00", "90620.00", "B2"],
                ["16/10/2026", "16/10/2026", "NEFT CR-ICIC0000456-ALPHA INFRA INV1002", "U3", "", "3480.00", "94100.00", "B3"],
            ]
            write_pack(ind, sap, tally, bank, opening=10_000_000)
            (ind / "opening_balances.json").write_text(json.dumps({
                "as_of": "2026-09-01",
                "tally_bank_ledger_opening_balance": 100000.00,
                "bank_statement_opening_balance": 100000.00,
            }), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                rep = run_pipeline(ind, outd, strict=True)
            self.assertEqual(rep["checks_failed"], {})
            summary = json.loads((outd / "mis_summary.json").read_text())
            self.assertEqual(list(summary), ["2026-09", "2026-10"])
            sep, octo = summary["2026-09"], summary["2026-10"]
            self.assertEqual((sep["revenue"], sep["expenses"], sep["net_cash_flow"]), (2000.0, 10000.0, -11700.0))
            self.assertEqual(sep["closing_bank_balance"], 88300.0)
            self.assertEqual((sep["receivables_outstanding"], sep["payables_outstanding"]), (0.0, 0.0))
            self.assertEqual((octo["revenue"], octo["expenses"], octo["net_cash_flow"]), (3000.0, 0.0, 5800.0))
            self.assertEqual(octo["closing_bank_balance"], 94100.0)
            self.assertEqual((octo["receivables_outstanding"], octo["payables_outstanding"]), (0.0, 0.0))
            with (outd / "matches.csv").open(newline="", encoding="utf-8") as f:
                pairs = {(m["left_id"], m["right_id"]) for m in csv.DictReader(f)}
            self.assertEqual(pairs, {("P1", "PAY1"), ("PAY1", "B1"), ("S1", "R1"), ("R1", "B2"), ("S2", "R2"), ("R2", "B3")})
            conn = sqlite3.connect(outd / "mis.db")
            try:
                # Sep book = 100000 - 11700 + 2320 = 90620; less Rs 2,320 receipt in clearing = 88300 bank.
                sep_brs = json.loads(conn.execute("SELECT brs_json FROM mis_monthly WHERE month='2026-09'").fetchone()[0])
                self.assertEqual(sep_brs["book_closing_paise"], 9_062_000)
                self.assertEqual(sep_brs["difference_paise"], 0)
                for m, diff in conn.execute("SELECT month, json_extract(brs_json,'$.difference_paise') FROM mis_monthly"):
                    self.assertEqual(diff, 0, m)
            finally:
                conn.close()

    def test_zero_link_export_still_checks_exact_headers(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, outd = td / "in", td / "out"
            bank = [["01/07/2026", "01/07/2026", "NEFT CHGS", "U1", "5.00", "", "9995.00", "B1"]]
            write_pack(ind, [], [], bank, opening=1_000_000)
            with contextlib.redirect_stdout(io.StringIO()):
                rep = run_pipeline(ind, outd)
            self.assertEqual(rep["reconciliation"]["total_links"], 0)
            self.assertIn("subset_pool_capped", rep["reconciliation"])
            with (outd / "matches.csv").open(newline="", encoding="utf-8") as f:
                self.assertEqual(list(csv.reader(f)), [[
                    "match_id", "left_source", "left_id", "right_source", "right_id",
                    "match_type", "confidence", "reason",
                ]])
            (outd / "matches.csv").write_text("left_id,right_id\n", encoding="utf-8")
            conn = sqlite3.connect(outd / "mis.db")
            try:
                with self.assertRaises(CheckError):
                    check_exports(conn, outd)
            finally:
                conn.close()


@unittest.skipUnless((ROOT / "data" / "sap_invoices.csv").exists(), "confidential data pack not present")
class TestFullPackIndependentRecompute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "out"
        cls.report = run_pipeline(ROOT / "data", cls.out)
        cls.summary = json.loads((cls.out / "mis_summary.json").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _dec(self, s: str) -> Decimal:
        return Decimal(s.replace(",", "")) if s else Decimal("0")

    def test_counts_and_brs(self):
        self.assertEqual(self.report["sources"]["sap"]["rows"], 1179)
        self.assertEqual(self.report["sources"]["tally"]["rows"], 785)
        self.assertEqual(self.report["sources"]["bank"]["rows"], 981)
        self.assertEqual(self.report["exceptions"]["total"], 17)
        bnotes = self.report["sources"]["bank"]
        self.assertEqual(
            {k: bnotes[k] for k in (
                "blank_ref_lines", "distinct_nonblank_refs", "repeated_ref_values",
                "rows_with_repeated_ref", "repeat_ref_occurrences", "fee_rows_repeating_parent_ref",
            )},
            {
                "blank_ref_lines": 8, "distinct_nonblank_refs": 747, "repeated_ref_values": 226,
                "rows_with_repeated_ref": 452, "repeat_ref_occurrences": 226,
                "fee_rows_repeating_parent_ref": 226,
            },
        )
        conn = sqlite3.connect(self.out / "mis.db")
        for m, diff in conn.execute("SELECT month, json_extract(brs_json,'$.difference_paise') FROM mis_monthly"):
            self.assertEqual(diff, 0, m)
        conn.close()

    def test_direct_csv_recomputations(self):
        # Independent of mis/*: raw csv.DictReader + datetime.strptime + Decimal only.
        from datetime import datetime

        with (ROOT / "data" / "sap_invoices.csv").open(newline="", encoding="utf-8") as f:
            sap = list(csv.DictReader(f))
        with (ROOT / "data" / "bank_statement.csv").open(newline="", encoding="utf-8") as f:
            bank = list(csv.DictReader(f))

        rev, exp, vendors = {}, {}, {}
        for r in sap:
            m = datetime.strptime(r["Posting Date"], "%d.%m.%Y").strftime("%Y-%m")
            net = Decimal(r["Net Amount"])
            if r["Document Type"] == "Sales":
                rev[m] = rev.get(m, Decimal(0)) + net
            else:
                exp[m] = exp.get(m, Decimal(0)) + net
                key = (m, r["Customer/Vendor Name"])
                vendors[key] = vendors.get(key, Decimal(0)) + net

        ncf, close = {}, {}
        running = Decimal("36450000.00")
        for b in bank:
            m = datetime.strptime(b["Txn Date"], "%d/%m/%Y").strftime("%Y-%m")
            delta = self._dec(b["Credit"]) - self._dec(b["Debit"])
            running += delta
            self.assertEqual(running, Decimal(b["Balance"]), b["Txn ID"])
            ncf[m] = ncf.get(m, Decimal(0)) + delta
            close[m] = Decimal(b["Balance"])

        for m in ("2026-07", "2026-08", "2026-09"):
            s = self.summary[m]
            self.assertAlmostEqual(s["revenue"], float(rev[m]), places=2)
            self.assertAlmostEqual(s["expenses"], float(exp[m]), places=2)
            self.assertAlmostEqual(s["net_cash_flow"], float(ncf[m]), places=2)
            self.assertAlmostEqual(s["closing_bank_balance"], float(close[m]), places=2)
            best = max(((name, amt) for (mm, name), amt in vendors.items() if mm == m), key=lambda x: (x[1],))
            self.assertEqual(s["top_5_vendors"][0]["vendor"], best[0])
            self.assertAlmostEqual(s["top_5_vendors"][0]["net_amount"], float(best[1]), places=2)

        # 7th independent check: exact BRS bridge arithmetic from exported brs.csv.
        with (self.out / "brs.csv").open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                self.assertEqual(Decimal(r["difference"]), Decimal("0.00"))

    def test_full_pack_shuffle_invariance_and_pool_cap(self):
        rec = self.report["reconciliation"]
        for k in ("subset_calls", "subset_max_eligible", "subset_pool_capped"):
            self.assertIn(k, rec)
        self.assertEqual(rec["subset_pool_capped"], 0)
        self.assertEqual(self.report["checks_failed"], {})
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, outd = td / "in", td / "out"
            ind.mkdir()
            for name in ("bank_statement.csv", "opening_balances.json"):
                shutil.copy(ROOT / "data" / name, ind / name)
            for i, name in enumerate(("sap_invoices.csv", "tally_vouchers.csv")):
                with (ROOT / "data" / name).open(newline="", encoding="utf-8") as f:
                    r = csv.reader(f)
                    header, rows = next(r), list(r)
                random.Random(41 + i).shuffle(rows)
                with (ind / name).open("w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(header)
                    w.writerows(rows)
            with contextlib.redirect_stdout(io.StringIO()):
                run_pipeline(ind, outd)
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json"):
                self.assertEqual((outd / name).read_bytes(), (self.out / name).read_bytes(), name)

    def test_july_answer_key(self):
        key_dir = ROOT / "data" / "answer_key_july"
        if not key_dir.exists():
            self.skipTest("July reference not present")
        key = json.loads((key_dir / "mis_summary.json").read_text())["2026-07"]
        got = self.summary["2026-07"]
        for field, expected in key.items():
            if field == "top_5_vendors":
                self.assertEqual(got[field], expected)
            else:
                self.assertLessEqual(abs(got[field] - expected), 1.0, field)

        sys.path.insert(0, str(ROOT / "tests"))
        import score_july  # local evaluation helper (not used by run)

        sets = score_july.compare_sets(self.out, key_dir, ROOT / "data", "2026-07")
        pred, truth = sets["pred_pairs"], sets["key_pairs"]
        self.assertEqual(len(pred), 591)
        self.assertEqual(pred - truth, set(), "July link false positives")
        self.assertEqual(truth - pred, set(), "July link false negatives")
        self.assertEqual(set(sets["pred_exc"]), set(sets["key_exc"]))
        self.assertEqual(len(sets["pred_exc"]), 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
