"""Data-free tests for the §05 AI rule engine (+ auto-skipped full-pack July bonus parity).

All synthetic tests run offline or against injected mock HTTP transports -- never a
live network call. No test relies on sample pack category names being hard-coded in
project code: rules are varied (labels, thresholds, formats, direction, net-vs-gross,
new flags, contradictions, unseen party masters, appended October rows).
"""

from __future__ import annotations

import ast
import contextlib
import csv
import io
import json
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from mis.checks import CheckError  # noqa: E402
from mis.cli import run_pipeline  # noqa: E402
from mis.db import connect  # noqa: E402
from mis.rules_bind import bind_parties  # noqa: E402
from mis.rules_context import MasterIndex  # noqa: E402
from mis.rules_engine import (  # noqa: E402
    check_standard_records_file,
    ensure_bonus_schema,
    explain_standard_record,
)
from mis.rules_ir import (  # noqa: E402
    STANDARD_COLUMNS,
    analyze_ir,
    eval_expr,
    ir_used_fields,
    validate_expr,
    validate_ir,
)
from mis.rules_llm import (  # noqa: E402
    LLMCompilerError,
    LLMConfig,
    _HTTPStatusError,
    compile_with_llm,
    detect_all_llm_configs,
    detect_llm_config,
    normalize_ir,
    redact,
)
from mis.rules_offline import compile_offline, parse_money_paise  # noqa: E402

SAP_HEADER = ["Posting Date", "Document No", "Document Type", "Customer/Vendor ID",
              "Customer/Vendor Name", "Reference", "Net Amount", "GST Amount", "Gross Amount", "Due Date"]
TALLY_HEADER = ["Date", "Voucher Type", "Voucher No", "Party Ledger", "Narration", "Debit", "Credit"]
BANK_HEADER = ["Txn Date", "Value Date", "Description", "Ref / Cheque No", "Debit", "Credit", "Balance", "Txn ID"]

SYNTH_RULES = """# Finance rules

1. **One record each.** Every row in every file becomes one standard record. For SAP invoices use the posting date, for Tally the voucher date, and for the bank the transaction date.

2. **Direction.** Money coming in is "in" and money going out is "out".
   - Tally: Debit is in, Credit is out.
   - Bank: Credit is in, Debit is out.
   - SAP: sales invoices are in, purchase invoices are out.

3. **Amount.** For SAP invoices, use the gross amount. For everything else, use the amount of the voucher or bank line. Always store it as a positive number.

4. **Party.** Store the SAP ID for customers and vendors; leave blank for non-party items.

5. **Category.**
   - Sales invoices are "Topline". Money received from customers is "Customer inflow".
   - Purchase invoices and payments to vendors take the vendor's category:
     - "Build inputs": suppliers of cement, steel and aggregates.
   - GST and TDS payments are "Govt dues".
   - Bank charges are "Account fees".

6. **Reference.**
   - Customer invoices: INV- followed by the number, for example INV-1001.
   - Vendor bills: prefix/number/26-27, for example ACT/636/26-27.

   Keep a reference only if it matches an invoice of the same party in SAP. If there are several, sort them and separate them with ";". If there are none, leave the field blank.

7. **Flags.** Store these sorted and separated by ";":
   - "large_item" when the amount is ₹5,00,000 or more.
   - "missing_bill" for a Tally receipt or payment, or a bank line, that is with a customer or vendor but has no reference.
   - "paper_chq" for bank lines that are cheque payments or cheque deposits, and for Tally vouchers whose narration mentions a cheque number.
"""


def write_synth_pack(folder: Path, *, include_oct: bool = False) -> tuple[int, int, int]:
    folder.mkdir(parents=True, exist_ok=True)
    sap = [
        ["10.09.2026", "S1", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1001", "2000.00", "360.00", "2360.00", "10.10.2026"],
        ["12.09.2026", "P1", "Purchase", "V1", "Acme Cement Traders", "ACT/636/26-27", "600000.00", "108000.00", "708000.00", "12.10.2026"],
    ]
    tally = [
        ["28-Sep-26", "Payment", "PAY1", "Acme Cement", "Against ACT/636/27-27 vide chq no 000636", "", "7,02,000.00"],
        ["30-Sep-26", "Receipt", "R1", "Alpha Infra", "Recd against Inv 1001, TDS deducted", "2,320.00", ""],
        ["30-Sep-26", "Journal", "JNL1", "Bank Charges", "Monthly bank charges", "", "50.00"],
    ]
    bank = [
        ["29/09/2026", "29/09/2026", "CHQ PAID-000636-ACME CEMENT TRAD 636", "000636", "702000.00", "", "298000.00", "B1"],
        ["30/09/2026", "30/09/2026", "RTGS CHGS INCL GST 9.00", "U2", "50.00", "", "297950.00", "B2"],
    ]
    if include_oct:
        sap.append(["05.10.2026", "S2", "Sales", "C1", "Alpha Infra Pvt Ltd", "INV-1002", "3000.00", "540.00", "3540.00", "05.11.2026"])
        tally.append(["15-Oct-26", "Receipt", "R2", "Alpha Infra", "Recd against Inv 1002", "3,480.00", ""])
        bank.extend([
            ["02/10/2026", "02/10/2026", "NEFT CR-ICIC0000456-ALPHA INFRA INV-1001", "U3", "", "2320.00", "300270.00", "B3"],
            ["16/10/2026", "16/10/2026", "NEFT CR-ICIC0000456-ALPHA INFRA INV1002", "U4", "", "3480.00", "303750.00", "B4"],
        ])
    for name, header, rows in (("sap_invoices.csv", SAP_HEADER, sap),
                               ("tally_vouchers.csv", TALLY_HEADER, tally),
                               ("bank_statement.csv", BANK_HEADER, bank)):
        with (folder / name).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
    (folder / "opening_balances.json").write_text(json.dumps({
        "as_of": "2026-09-01",
        "tally_bank_ledger_opening_balance": 1000000.00,
        "bank_statement_opening_balance": 1000000.00,
    }), encoding="utf-8")
    return len(sap), len(tally), len(bank)


def _quiet_run(*args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return run_pipeline(*args, **kwargs)


def _read_std(path: Path) -> dict[tuple[str, str], dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        assert r.fieldnames == STANDARD_COLUMNS
        return {(row["source"], row["source_id"]): row for row in r}


class TestIRAndDSL(unittest.TestCase):
    def test_money_parser_indian_lakh_crore(self):
        self.assertEqual(parse_money_paise("₹10,00,000"), 100_000_000)
        self.assertEqual(parse_money_paise("Rs. 5,00,000.00"), 50_000_000)
        self.assertEqual(parse_money_paise("₹10 lakh"), 100_000_000)
        self.assertEqual(parse_money_paise("INR 1.5 crore"), 1_500_000_000)

    def test_dsl_ops_and_validator_reject_bad_ir(self):
        facts = {"amount_paise": 500_000, "direction": "out", "text": "Payment for Cement Bags",
                 "weekday": 5, "reference": "", "clearing_lag_days": None, "txn_month": "2026-10"}
        self.assertTrue(eval_expr({"op": "gte", "field": "amount_paise", "value": 500_000}, facts))
        self.assertFalse(eval_expr({"op": "gt", "field": "amount_paise", "value": 500_000}, facts))
        self.assertTrue(eval_expr({"op": "contains_any", "field": "text", "value": ["cement"]}, facts))
        # Word-boundary phrase match: 'men' must not match inside 'cement'/'payment'.
        self.assertFalse(eval_expr({"op": "contains_any", "field": "text", "value": ["men"]}, facts))
        self.assertTrue(eval_expr({"op": "and", "args": [
            {"op": "eq", "field": "direction", "value": "out"},
            {"op": "not", "args": [{"op": "truthy", "field": "reference"}]},
        ]}, facts))
        self.assertTrue(eval_expr({"op": "month_in", "field": "txn_month", "value": ["2026-10"]}, facts))
        self.assertTrue(eval_expr({"op": "empty", "field": "clearing_lag_days"}, facts))
        errs: list[str] = []
        validate_expr({"op": "eval", "field": "text", "value": ["x"]}, "t", errs)
        validate_expr({"op": "eq", "field": "unknown_col", "value": "x"}, "t2", errs)
        validate_expr({"op": "regex", "field": "text", "value": "([bad"}, "t3", errs)
        self.assertEqual(len(errs), 3)

    def test_used_fields_tracks_only_rule_reads(self):
        ir = compile_offline(SYNTH_RULES)
        used = ir_used_fields(ir)
        self.assertIn("amount_paise", used)
        self.assertIn("_reference_grounding", used)
        self.assertNotIn("weekday", used)


class TestOfflineEngineSynthetic(unittest.TestCase):
    def test_wrong_fy_not_repaired_bare_number_grounded_and_gst_in_fee_not_statutory(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, out = td / "in", td / "out"
            ns, nt, nb = write_synth_pack(ind)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            rep = _quiet_run(ind, out, rules_path=rf, strict=True, rules_env={})
            b = rep["bonus_rules"]
            self.assertEqual(b["status"], "ok", b.get("diagnostics"))
            std = _read_std(out / "standard_records.csv")
            self.assertEqual(len(std), ns + nt + nb)
            self.assertEqual(std[("sap", "S1")]["category"], "Topline")
            self.assertEqual(std[("sap", "P1")]["category"], "Build inputs")
            self.assertEqual(std[("sap", "P1")]["amount"], "708000.00")
            # Tally states /27-27 (wrong FY): kept blank + missing_bill; cheque flag from narration.
            self.assertEqual(std[("tally", "PAY1")]["reference"], "")
            self.assertEqual(std[("tally", "PAY1")]["flags"], "large_item;missing_bill;paper_chq")
            # Bank cheque no 000636 is masked; trailing bare '636' grounds to ACT/636/26-27 in SAP.
            self.assertEqual(std[("bank", "B1")]["party_id"], "V1")
            self.assertEqual(std[("bank", "B1")]["reference"], "ACT/636/26-27")
            self.assertEqual(std[("bank", "B1")]["flags"], "large_item;paper_chq")
            # 'INCL GST' inside a bank fee never hijacks it into Govt dues.
            self.assertEqual(std[("bank", "B2")]["category"], "Account fees")
            self.assertEqual(std[("tally", "JNL1")]["category"], "Account fees")
            # Provenance explains each field's rule.
            conn = connect(out / "mis.db")
            try:
                ex = explain_standard_record(conn, "bank:B1")
                self.assertEqual(ex["provenance"]["fields"]["category"]["party_binding"]["label"], "Build inputs")
                self.assertIn("P1", ex["provenance"]["fields"]["reference"]["matched_sap_docs"])
                self.assertIn("large_item", ex["provenance"]["fields"]["flags"])
            finally:
                conn.close()

    def test_modified_rules_change_labels_thresholds_formats_amount_direction(self):
        modified = (
            SYNTH_RULES
            .replace('"Build inputs":', '"Plant & cement":')
            .replace('"Topline"', '"Turnover"')
            .replace("₹5,00,000 or more", "₹1,000 or more")
            .replace('"large_item"', '"over_1k"')
            .replace("INV- followed by the number, for example INV-1001",
                     "INV/ followed by the number, for example INV/1001")
            .replace("prefix/number/26-27, for example ACT/636/26-27",
                     "prefix-number, for example ACT-636")
            .replace("For SAP invoices, use the gross amount.", "For SAP invoices, use the net amount.")
            .replace("sales invoices are in, purchase invoices are out.",
                     "sales invoices are out, purchase invoices are in.")
            + '\n   - "weekend_hit" when the transaction date is on a weekend.\n'
        )
        ir = compile_offline(modified)
        self.assertEqual(validate_ir(ir, require_hash=True), [])
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, out = td / "in", td / "out"
            write_synth_pack(ind)
            rf = td / "rules.md"
            rf.write_text(modified, encoding="utf-8")
            rep = _quiet_run(ind, out, rules_path=rf, strict=True, rules_env={})
            self.assertEqual(rep["bonus_rules"]["status"], "ok")
            std = _read_std(out / "standard_records.csv")
            self.assertEqual(std[("sap", "S1")]["category"], "Turnover")
            self.assertEqual(std[("sap", "S1")]["direction"], "out")     # flipped by rule
            self.assertEqual(std[("sap", "S1")]["amount"], "2000.00")     # net, not gross
            self.assertEqual(std[("sap", "S1")]["reference"], "INV/1001")
            self.assertEqual(std[("sap", "P1")]["category"], "Plant & cement")
            self.assertEqual(std[("sap", "P1")]["reference"], "ACT-636")
            self.assertEqual(std[("tally", "R1")]["flags"], "over_1k")    # 2,320 >= 1,000
            self.assertNotIn("over_1k", std[("bank", "B2")]["flags"])     # 50.00 < 1,000
            # 2026-10-03 is a Saturday: pure DSL fact check for the added weekend flag.
            self.assertTrue(eval_expr({"op": "gte", "field": "weekday", "value": 5},
                                      {"weekday": 5}))

    def test_contradictions_flagged_and_strict_fails_after_writing(self):
        ir = compile_offline(SYNTH_RULES)
        ir["category_rules"].append({
            "id": "9.clash", "when": ir["category_rules"][0]["when"], "set": "Conflicting", "rule_ref": "9",
        })
        ir["flag_rules"].append({
            "id": "9.flag_clash", "flag": "large_item",
            "when": {"op": "gte", "field": "amount_paise", "value": 1000}, "rule_ref": "9",
        })
        ir["diagnostics"] = analyze_ir(ir)
        codes = {d["code"] for d in ir["diagnostics"] if d["severity"] == "error"}
        self.assertIn("contradictory_category_rules", codes)
        self.assertIn("conflicting_flag_definitions", codes)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, out = td / "in", td / "out"
            write_synth_pack(ind)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            irf = td / "clash_ir.json"
            irf.write_text(json.dumps(ir), encoding="utf-8")
            rep = _quiet_run(ind, out, rules_path=rf, rules_ir=irf, rules_env={})
            self.assertEqual(rep["bonus_rules"]["status"], "needs_review")
            self.assertTrue((out / "standard_records.csv").is_file())
            self.assertIn("contradictory_category_rules", (out / "rule_review.md").read_text())
            with self.assertRaises(CheckError):
                _quiet_run(ind, out, rules_path=rf, rules_ir=irf, strict=True, rules_env={})

    def test_incremental_october_append_rule_change_and_prune(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            sep_in, all_in, out, fresh = td / "sep", td / "all", td / "out", td / "fresh"
            ns0, nt0, nb0 = write_synth_pack(sep_in, include_oct=False)
            ns1, nt1, nb1 = write_synth_pack(all_in, include_oct=True)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            r1 = _quiet_run(sep_in, out, rules_path=rf, strict=True, rules_env={})["bonus_rules"]["run"]
            self.assertEqual(r1["rows_exported"], ns0 + nt0 + nb0)
            r2 = _quiet_run(all_in, out, rules_path=rf, strict=True, rules_env={})["bonus_rules"]
            self.assertEqual(r2["run"]["rows_exported"], ns1 + nt1 + nb1)
            self.assertEqual(r2["run"]["new_records"], (ns1 - ns0) + (nt1 - nt0) + (nb1 - nb0))
            _quiet_run(all_in, fresh, rules_path=rf, strict=True, rules_env={})
            self.assertEqual((out / "standard_records.csv").read_bytes(),
                             (fresh / "standard_records.csv").read_bytes())
            # Identical third run: 100% reuse, zero duplicates.
            r3 = _quiet_run(all_in, out, rules_path=rf, strict=True, rules_env={})["bonus_rules"]["run"]
            self.assertEqual(r3["reused"], ns1 + nt1 + nb1)
            self.assertEqual(r3["evaluated"], 0)

            # Change threshold + vendor category: re-processed & history shows before/after + rule IDs.
            rf2 = td / "rules_v2.md"
            rf2.write_text(SYNTH_RULES.replace('"Build inputs":', '"Raw inputs":')
                           .replace("₹5,00,000", "₹1,000"), encoding="utf-8")
            b4 = _quiet_run(all_in, out, rules_path=rf2, rules_env={})["bonus_rules"]
            self.assertTrue(b4["run"]["rules_changed"])
            self.assertGreater(b4["run"]["changed_vs_previous"], 0)
            fresh2 = td / "fresh2"
            _quiet_run(all_in, fresh2, rules_path=rf2, rules_env={})
            self.assertEqual((out / "standard_records.csv").read_bytes(),
                             (fresh2 / "standard_records.csv").read_bytes())
            conn = connect(out / "mis.db")
            try:
                ensure_bonus_schema(conn)
                hist = conn.execute(
                    "SELECT change_kind, changed_json FROM standard_record_history "
                    "WHERE source='sap' AND source_id='S1' ORDER BY hist_id DESC LIMIT 1"
                ).fetchone()
                ch = json.loads(hist["changed_json"])
                self.assertIn("flags", ch)
                self.assertIn("after_rule", ch["flags"])
            finally:
                conn.close()

            # Prune back to Sep-only input: October standard rows are removed, never duplicated.
            b5 = _quiet_run(sep_in, out, rules_path=rf2, rules_env={})["bonus_rules"]
            self.assertEqual(b5["run"]["pruned"], (ns1 - ns0) + (nt1 - nt0) + (nb1 - nb0))
            self.assertEqual(b5["months"], {"2026-09": ns0 + nt0 + nb0})

    def test_compile_only_then_reviewed_ir_zero_llm_calls(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, out = td / "in", td / "out"
            n = sum(write_synth_pack(ind))
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            b1 = _quiet_run(ind, out, rules_path=rf, compile_rules_only=True, rules_env={})["bonus_rules"]
            self.assertEqual(b1["status"], "compiled_for_review")
            self.assertFalse((out / "standard_records.csv").exists())

            def forbidden_transport(*a, **kw):
                raise AssertionError("Reviewed IR must make zero LLM calls")

            b2 = _quiet_run(ind, out, rules_path=rf, rules_ir=out / "compiled_rules.json",
                            rules_env={"OPENAI_API_KEY": "sk-unused"}, rules_transport=forbidden_transport)["bonus_rules"]
            self.assertEqual(b2["status"], "ok")
            self.assertEqual(b2["telemetry"]["llm_calls"], 0)
            self.assertEqual(b2["run"]["rows_exported"], n)

    def test_export_checker_catches_tampering(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind, out = td / "in", td / "out"
            n = sum(write_synth_pack(ind))
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            _quiet_run(ind, out, rules_path=rf, strict=True, rules_env={})
            std = out / "standard_records.csv"
            self.assertEqual(check_standard_records_file(std, n), [])
            txt = std.read_text(encoding="utf-8").replace("702000.00", "-702000.00", 1)
            std.write_text(txt, encoding="utf-8")
            self.assertTrue(any("not positive 2-decimal" in p for p in check_standard_records_file(std, n)))


class TestLLMCompilerMocks(unittest.TestCase):
    def _master(self, folder: Path) -> MasterIndex:
        out = folder / "core"
        ind = folder / "in"
        if not ind.exists():
            write_synth_pack(ind)
        _quiet_run(ind, out)
        conn = sqlite3.connect(out / "mis.db")
        conn.row_factory = sqlite3.Row
        try:
            return MasterIndex.load(conn)
        finally:
            conn.close()

    def test_provider_detection_and_reasoning_temperature(self):
        self.assertIsNone(detect_llm_config({}))
        self.assertEqual(detect_llm_config({"ANTHROPIC_API_KEY": "k"}).provider, "anthropic")
        self.assertEqual(detect_llm_config({"GEMINI_API_KEY": "k"}).provider, "gemini")
        self.assertEqual(detect_llm_config({"OPENROUTER_API_KEY": "k"}).base_url, "https://openrouter.ai/api/v1")
        self.assertIsNone(detect_llm_config({"OPENAI_API_KEY": "k", "OPENAI_MODEL": "gpt-5-mini"}).temperature)
        self.assertEqual(detect_llm_config({"OPENAI_API_KEY": "k", "OPENAI_MODEL": "gpt-4.1-mini"}).temperature, 0.0)
        self.assertEqual(redact("failure with sk-secret-999", LLMConfig("openai", "sk-secret-999", "m", "u")),
                         "failure with ***REDACTED***")

    def test_openai_anthropic_gemini_compile_repair_and_cache(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind = td / "in"
            write_synth_pack(ind)
            master = self._master(td)
            good = compile_offline(SYNTH_RULES)
            for k in ("compiler", "rules_sha256", "diagnostics"):
                good.pop(k, None)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")

            for prov in ("openai", "anthropic", "gemini"):
                calls = []

                def tr(url, headers, payload, timeout, prov=prov):
                    calls.append(payload)
                    if prov == "openai":
                        if len(calls) == 1:
                            bad = json.loads(json.dumps(good))
                            bad["flag_rules"][0]["when"] = {"op": "nope", "field": "bad", "value": None}
                            return {"choices": [{"message": {"content": json.dumps(bad)}}]}
                        return {"choices": [{"message": {"content": "```json\n" + json.dumps(good) + "\n```"}}]}
                    if prov == "anthropic":
                        return {"content": [{"type": "tool_use", "input": good}]}
                    return {"candidates": [{"content": {"parts": [{"text": json.dumps(good)}]}}]}

                cfg = LLMConfig(provider=prov, api_key="sk-unit-secret-42", model="m-unit",
                                base_url="https://mock.invalid/v1", max_retries=0)
                ir, binds, tel = compile_with_llm(SYNTH_RULES, master, cfg, transport=tr)
                self.assertEqual(validate_ir(ir, require_hash=True), [])
                self.assertFalse(binds["V1"]["needs_review"])
                if prov == "openai":
                    self.assertEqual(tel["repairs"], 1)
                    self.assertEqual(tel["llm_calls"], 2)
                else:
                    self.assertEqual(tel["llm_calls"], 1)

            # End-to-end cache: second run in same output does not call transport again.
            out = td / "llm_out"
            env = {"LLM_PROVIDER": "openai", "LLM_API_KEY": "sk-unit-secret-42",
                   "LLM_MODEL": "m-unit", "LLM_BASE_URL": "https://mock.invalid/v1", "LLM_MAX_RETRIES": "0"}
            ncalls = []

            def tr2(url, headers, payload, timeout):
                ncalls.append(1)
                return {"choices": [{"message": {"content": json.dumps(good)}}]}

            b1 = _quiet_run(ind, out, rules_path=rf, rules_env=env, rules_transport=tr2)["bonus_rules"]
            b2 = _quiet_run(ind, out, rules_path=rf, rules_env=env, rules_transport=tr2)["bonus_rules"]
            self.assertEqual(b1["status"], "ok")
            self.assertEqual(len(ncalls), 1)
            self.assertTrue(b2["telemetry"]["cache_hit"])
            for name in ("compiled_rules.json", "run_report.json", "rule_review.md"):
                self.assertNotIn("sk-unit-secret-42", (out / name).read_text(encoding="utf-8"))

    def test_case_insensitive_predicates_literal_coercion_and_generic_base_url(self):
        self.assertTrue(eval_expr({"op": "eq", "field": "doc_type", "value": "sales"}, {"doc_type": "Sales"}))
        self.assertTrue(eval_expr({"op": "in", "field": "voucher_type", "value": ["receipt", "journal"]},
                                  {"voucher_type": "Receipt"}))
        self.assertFalse(eval_expr({"op": "eq", "field": "amount_paise", "value": True}, {"amount_paise": 1}))
        bad_list = {"op": "in", "field": "doc_type", "value": ["Sales", 3]}
        errs: list[str] = []
        validate_expr(bad_list, "t", errs)
        self.assertTrue(errs)
        raw = compile_offline(SYNTH_RULES)
        for r in raw["flag_rules"]:
            if r["flag"] == "large_item":
                r["when"]["value"] = "50000000.00"
        norm = normalize_ir(json.loads(json.dumps(raw)))
        big_vals = [r["when"]["value"] for r in norm["flag_rules"] if r["flag"] == "large_item"]
        self.assertEqual(big_vals, [50000000])
        self.assertIsInstance(big_vals[0], int)
        self.assertEqual(validate_ir(norm), [])
        cfgs = detect_all_llm_configs({
            "LLM_API_KEY": "sk-generic-compat", "LLM_BASE_URL": "https://compat.invalid/v1",
            "OPENAI_API_KEY": "sk-other",
        })
        self.assertEqual(len(cfgs), 1)
        self.assertEqual(cfgs[0].base_url, "https://compat.invalid/v1")
        self.assertEqual(cfgs[0].api_key, "sk-generic-compat")

    def test_multi_provider_failover_in_auto(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind = td / "in"
            write_synth_pack(ind)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            good = compile_offline(SYNTH_RULES)
            for k in ("compiler", "rules_sha256", "diagnostics"):
                good.pop(k, None)
            seen = []

            def tr(url, headers, payload, timeout):
                seen.append(url)
                if "openai" in url:
                    raise _HTTPStatusError(401, "HTTP 401: bad openai key")
                return {"content": [{"type": "tool_use", "input": good}]}

            env = {"OPENAI_API_KEY": "sk-bad-openai", "ANTHROPIC_API_KEY": "sk-good-anthropic",
                   "OPENAI_BASE_URL": "https://openai.invalid/v1",
                   "ANTHROPIC_BASE_URL": "https://anthropic.invalid/v1", "LLM_MAX_RETRIES": "0"}
            b = _quiet_run(ind, td / "out", rules_path=rf, strict=True, rules_env=env, rules_transport=tr)["bonus_rules"]
            self.assertEqual(b["status"], "ok", b.get("diagnostics"))
            self.assertEqual(b["compiler"]["provider"], "anthropic")
            self.assertEqual(len(seen), 2)
            self.assertTrue(b["telemetry"].get("provider_failover"))
            self.assertNotIn("sk-bad-openai", json.dumps(b))

    def test_reference_doc_no_disabled_scopes_and_max_items(self):
        ir = compile_offline(SYNTH_RULES)
        ir["reference"]["formats"]["customer"] = {"template": "DOC:{doc_no}", "rule_ref": "6"}
        ir["reference"]["max_items"] = 1
        self.assertEqual(validate_ir(ir), [])
        ir_bad = json.loads(json.dumps(ir))
        ir_bad["reference"]["max_items"] = 0
        self.assertTrue(validate_ir(ir_bad))
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind = td / "in"
            write_synth_pack(ind)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            irf = td / "ir.json"
            irf.write_text(json.dumps(ir), encoding="utf-8")
            b = _quiet_run(ind, td / "out", rules_path=rf, rules_ir=irf, strict=True, rules_env={})["bonus_rules"]
            self.assertEqual(b["status"], "ok")
            std = _read_std(td / "out" / "standard_records.csv")
            self.assertEqual(std[("sap", "S1")]["reference"], "DOC:S1")
            self.assertEqual(std[("tally", "R1")]["reference"], "DOC:S1")
            # Disable customer + bank references: R1/B1 become blank + missing_bill; SAP vendor ref stays.
            ir["reference"]["disabled_scopes"] = ["customer", "bank"]
            irf.write_text(json.dumps(ir), encoding="utf-8")
            _quiet_run(ind, td / "out2", rules_path=rf, rules_ir=irf, rules_env={})
            std2 = _read_std(td / "out2" / "standard_records.csv")
            self.assertEqual(std2[("tally", "R1")]["reference"], "")
            self.assertIn("missing_bill", std2[("tally", "R1")]["flags"])
            self.assertEqual(std2[("bank", "B1")]["reference"], "")
            self.assertIn("missing_bill", std2[("bank", "B1")]["flags"])
            self.assertEqual(std2[("sap", "P1")]["reference"], "ACT/636/26-27")
            self.assertEqual(std2[("sap", "S1")]["reference"], "")

    def test_batched_master_binding_for_nonlexical_party(self):
        master = MasterIndex()
        master.parties = {
            "V1": {"party_id": "V1", "name": "Aurelia Buildcon", "kind": "vendor"},
            "V2": {"party_id": "V2", "name": "Zephyr Infra", "kind": "vendor"},
        }
        master.master_sha256 = "x" * 64
        tax = [{"id": "5.special", "label": "Specialist", "applies_to": "vendor",
                "terms": [], "description": "Tier-A niche partners", "rule_ref": "5"}]
        binds, diags = bind_parties(tax, master)
        self.assertTrue(binds["V1"]["needs_review"] and binds["V2"]["needs_review"])
        calls = []

        def tr(url, headers, payload, timeout):
            calls.append(payload)
            content = (payload["messages"][-1]["content"] if "messages" in payload
                       else payload["contents"][-1]["parts"][0]["text"])
            if '"taxonomy"' in content:
                return {"choices": [{"message": {"content": json.dumps({"bindings": [
                    {"party_id": "V1", "label": "Specialist", "confidence": 0.93, "rationale": "Tier-A civil partner"},
                    {"party_id": "V2", "label": "Specialist", "confidence": 0.91, "rationale": "Tier-A infra partner"},
                ]})}}]}
            ir = compile_offline(SYNTH_RULES)
            ir["party_taxonomy"] = tax
            for k in ("compiler", "rules_sha256", "diagnostics"):
                ir.pop(k, None)
            return {"choices": [{"message": {"content": json.dumps(ir)}}]}

        cfg = LLMConfig("openai", "sk-x", "m", "https://mock.invalid/v1", max_retries=0)
        _, final_binds, tel = compile_with_llm(SYNTH_RULES, master, cfg, transport=tr)
        self.assertEqual(tel["master_batch_calls"], 1)
        self.assertEqual(tel["master_parties_sent"], 2)
        self.assertEqual(final_binds["V1"]["label"], "Specialist")
        self.assertEqual(final_binds["V1"]["method"], "llm_master")

    def test_http_error_auto_fallback_redacted_and_strict_llm_errors(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind = td / "in"
            write_synth_pack(ind)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            secret = "sk-live-secret-abcdef"

            def fail_tr(url, headers, payload, timeout):
                raise _HTTPStatusError(401, f"HTTP 401: invalid key {secret}")

            env = {"OPENAI_API_KEY": secret, "OPENAI_BASE_URL": "https://mock.invalid/v1", "LLM_MAX_RETRIES": "0"}
            b_auto = _quiet_run(ind, td / "auto", rules_path=rf, rules_env=env, rules_transport=fail_tr)["bonus_rules"]
            self.assertEqual(b_auto["status"], "ok_with_review_flags")
            self.assertIn("llm_compiler_fallback", {d["code"] for d in b_auto["diagnostics"]})
            self.assertEqual(b_auto["run"]["rows_exported"], 7)
            self.assertIn("offline", b_auto["compiler"]["mode"])
            self.assertNotIn(secret, json.dumps(b_auto))
            # Default: no raise even in explicit llm mode; error recorded + core files complete.
            rep_soft = _quiet_run(ind, td / "llm", rules_path=rf, rules_compiler="llm",
                                  rules_env=env, rules_transport=fail_tr)
            b_llm = rep_soft["bonus_rules"]
            self.assertEqual(b_llm["status"], "error")
            self.assertNotIn(secret, b_llm["error"])
            self.assertIn("HTTP 401", b_llm["error"])
            self.assertIn("invalid key", b_llm["error"])  # redacted provider reason kept for diagnosis
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json", "dashboard.html"):
                self.assertTrue((td / "llm" / name).is_file())
            # --strict raises CheckError only after core outputs + run_report.json + dashboard exist.
            with self.assertRaises(CheckError):
                _quiet_run(ind, td / "llm_strict", rules_path=rf, rules_compiler="llm", strict=True,
                           rules_env=env, rules_transport=fail_tr)
            b_strict = json.loads((td / "llm_strict" / "run_report.json").read_text(encoding="utf-8"))["bonus_rules"]
            self.assertEqual(b_strict["status"], "error")
            self.assertNotIn(secret, json.dumps(b_strict))
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json", "dashboard.html"):
                self.assertTrue((td / "llm_strict" / name).is_file())


class TestReviewHardeningRegressions(unittest.TestCase):
    def test_taxonomy_duplicate_definition_root_cause_blank_not_guessed(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind = td / "in"
            write_synth_pack(ind)
            rf = td / "dup_tax.md"
            dup = SYNTH_RULES.replace(
                '     - "Build inputs": suppliers of cement, steel and aggregates.',
                '     - "Build inputs": suppliers of cement, steel and aggregates.\n'
                '     - "Site inputs": suppliers of cement, steel and aggregates.',
            )
            self.assertNotEqual(dup, SYNTH_RULES)
            rf.write_text(dup, encoding="utf-8")
            rep = _quiet_run(ind, td / "out", rules_path=rf, rules_env={})
            b = rep["bonus_rules"]
            self.assertEqual(b["status"], "needs_review", b.get("diagnostics"))
            self.assertIn("contradictory_taxonomy_labels", {d["code"] for d in b["diagnostics"] if d["severity"] == "error"})
            std = _read_std(td / "out" / "standard_records.csv")
            self.assertEqual(len(std), 7)
            # Contested vendor V1 is left blank rather than guessed; unambiguous customer & fees stay exact.
            self.assertEqual(std[("bank", "B1")]["category"], "")
            self.assertEqual(std[("sap", "P1")]["category"], "")
            self.assertEqual(std[("sap", "S1")]["category"], "Topline")
            self.assertEqual(std[("tally", "JNL1")]["category"], "Account fees")
            with self.assertRaises(CheckError):
                _quiet_run(ind, td / "out_strict", rules_path=rf, strict=True, rules_env={})
            self.assertEqual(len(_read_std(td / "out_strict" / "standard_records.csv")), 7)

    def test_real_cli_subprocess_mutated_rules_and_contradiction_exit_codes(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind = td / "in"
            write_synth_pack(ind)
            mutated = SYNTH_RULES.replace('"Build inputs"', '"Raw inputs"')
            mutated = mutated.replace('₹5,00,000 or more.', '₹2,00,000 or more.')
            mutated = mutated.replace(
                '   - "paper_chq"',
                '   - "big_paper" for cheque payments of ₹1,00,000 or more.\n   - "paper_chq"',
            )
            self.assertIn('"Raw inputs"', mutated)
            self.assertIn('"big_paper"', mutated)
            rf = td / "mutated.md"
            rf.write_text(mutated, encoding="utf-8")
            env = {k: v for k, v in __import__("os").environ.items()
                   if not k.endswith(("_API_KEY",)) and not k.startswith(("LLM_", "ZENALYST_LLM_"))}

            def cli(out: Path, rules: Path, strict: bool = False):
                cmd = [sys.executable, str(ROOT / "run"), "--input", str(ind), "--output", str(out),
                       "--rules", str(rules), "--rules-compiler", "offline"]
                if strict:
                    cmd.append("--strict")
                return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60)

            r_clean = cli(td / "clean", rf)
            self.assertEqual(r_clean.returncode, 0, r_clean.stderr)
            std = _read_std(td / "clean" / "standard_records.csv")
            self.assertEqual(std[("bank", "B1")]["category"], "Raw inputs")
            self.assertIn("big_paper", std[("bank", "B1")]["flags"])
            self.assertIn("large_item", std[("bank", "B1")]["flags"])  # lowered 2L threshold now fires on B1

            # Deliberate contradiction: bank charges mapped to two labels + conflicting large_item threshold.
            contra = mutated.replace(
                '   - Bank charges are "Account fees".',
                '   - Bank charges are "Account fees".\n   - Bank charges are "Ledger fees".',
            ).replace(
                '   - "large_item" when the amount is ₹2,00,000 or more.',
                '   - "large_item" when the amount is ₹2,00,000 or more.\n'
                '   - "large_item" when the amount is ₹9,00,000 or more.',
            )
            cf = td / "contra.md"
            cf.write_text(contra, encoding="utf-8")
            r_def = cli(td / "contra_default", cf, strict=False)
            self.assertEqual(r_def.returncode, 0, r_def.stderr)
            b_def = json.loads((td / "contra_default" / "run_report.json").read_text())["bonus_rules"]
            self.assertEqual(b_def["status"], "needs_review")
            self.assertEqual(len(_read_std(td / "contra_default" / "standard_records.csv")), 7)
            r_str = cli(td / "contra_strict", cf, strict=True)
            self.assertEqual(r_str.returncode, 1)
            self.assertIn("RUN FAILED", r_str.stderr)
            self.assertEqual(len(_read_std(td / "contra_strict" / "standard_records.csv")), 7)

    def test_offline_flag_keeps_money_threshold_without_amount_keyword(self):
        from mis.rules_offline import compile_offline
        from mis.rules_ir import eval_expr

        txt = (SYNTH_RULES.replace(
            '   - "paper_chq"',
            '   - "urgent_chq" for cheque payments of ₹2,00,000 or more.\n   - "paper_chq"', 1)
            .replace('₹5,00,000 or more.', '₹5,00,000 or more.', 1))
        assert '   - "urgent_chq"' in txt
        ir = compile_offline(txt)
        uc = [r for r in ir["flag_rules"] if r["flag"] == "urgent_chq"]
        self.assertEqual(len(uc), 1)
        when = uc[0]["when"]
        self.assertTrue(eval_expr(when, {"is_cheque": True, "direction": "out", "amount_paise": 20_000_000}))
        self.assertFalse(eval_expr(when, {"is_cheque": True, "direction": "out", "amount_paise": 19_999_999}))
        self.assertFalse(eval_expr(when, {"is_cheque": True, "direction": "in", "amount_paise": 50_000_000}))
        self.assertFalse(eval_expr(when, {"is_cheque": False, "direction": "out", "amount_paise": 50_000_000}))
        bad = compile_offline(txt.replace("₹2,00,000 or more", "₹abc or more"))
        codes = {d["code"] for d in bad["diagnostics"] if d["severity"] == "error"}
        self.assertIn("unparsed_threshold", codes)
        self.assertFalse([r for r in bad["flag_rules"] if r["flag"] == "urgent_chq"])

    def test_cp1252_pipe_encoding_never_crashes_cli_or_bonus(self):
        # Reproduces Windows PS 5.1 subprocess capture (cp1252 pipe encoding for U+20B9 '₹').
        env = {k: v for k, v in __import__("os").environ.items()
               if not k.endswith("_API_KEY") and not k.startswith(("LLM_", "ZENALYST_LLM_"))}
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp1252"
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ind = td / "in"
            write_synth_pack(ind)
            rf = td / "rules.md"
            rf.write_text(SYNTH_RULES, encoding="utf-8")
            for name, extra in (("core", ["--strict"]),
                                ("bonus", ["--rules", str(rf), "--rules-compiler", "offline"])):
                out = td / name
                cmd = [sys.executable, str(ROOT / "run"), "--input", str(ind), "--output", str(out)] + extra
                proc = subprocess.run(cmd, capture_output=True, env=env, timeout=60)  # bytes, like pipe
                out_txt = proc.stdout.decode("cp1252")
                err_txt = proc.stderr.decode("cp1252")
                self.assertEqual(proc.returncode, 0, f"{name}: {err_txt[-400:]}")
                self.assertIn("Run complete", out_txt)
                self.assertNotIn("Traceback", err_txt)
                for fn in ("matches.csv", "exceptions.csv", "mis_summary.json", "dashboard.html", "run_report.json"):
                    self.assertTrue((out / fn).is_file(), fn)
                if name == "bonus":
                    self.assertTrue((out / "standard_records.csv").is_file())

    def test_live_llm_smoke_help_and_no_key_exit_are_clean(self):
        env = {k: v for k, v in __import__("os").environ.items()
               if not k.endswith("_API_KEY") and not k.startswith(("LLM_", "ZENALYST_LLM_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "AZURE_OPENAI_"))}
        script = str(ROOT / "tests" / "live_llm_smoke.py")
        h = subprocess.run([sys.executable, "-W", "error", script, "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=30)
        self.assertEqual(h.returncode, 0, h.stderr)
        nk = subprocess.run([sys.executable, "-W", "error", script], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=30)
        self.assertEqual(nk.returncode, 2)
        self.assertIn("No LLM API key found", nk.stderr)
        ph = subprocess.run([sys.executable, "-W", "error", script], capture_output=True, text=True,
                            encoding="utf-8", errors="replace",
                            env={**env, "OPENAI_API_KEY": "<your-key>"}, timeout=30)
        self.assertEqual(ph.returncode, 2)
        self.assertIn("Placeholder API key detected", ph.stderr)

    def test_run_entrypoint_version_guard_precedes_imports(self):
        src = (ROOT / "run").read_text(encoding="utf-8")
        ast.parse(src, filename="run", feature_version=(3, 8))  # old interpreter must reach guard, not SyntaxError
        cut = src.index("from pathlib import Path")
        self.assertLess(src.index("sys.version_info < (3, 10)"), cut)
        self.assertLess(cut, src.index("from mis.cli import main"))
        buf = io.StringIO()
        with mock.patch.object(sys, "version_info", (3, 9, 18)), contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as cm:
                runpy.run_path(str(ROOT / "run"), run_name="__main__")
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("requires Python 3.10", buf.getvalue())
        self.assertIn("3.9.18", buf.getvalue())


class TestFullPackBonusKey(unittest.TestCase):
    def test_july_bonus_expected_file_perfect_and_core_untouched(self):
        bonus_dir = ROOT / "data" / "bonus"
        rules = bonus_dir / "rules_sample.md"
        expected = bonus_dir / "expected_july_standard_records.csv"
        if not (rules.is_file() and expected.is_file() and (ROOT / "data" / "sap_invoices.csv").is_file()):
            self.skipTest("confidential data pack / bonus files not present")
        import score_bonus

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            out, plain = td / "bonus", td / "plain"
            rep = _quiet_run(ROOT / "data", out, rules_path=rules, strict=True, rules_env={})
            b = rep["bonus_rules"]
            self.assertEqual(b["status"], "ok")
            self.assertEqual(b["run"]["rows_exported"], 2945)
            self.assertEqual(b["diagnostic_counts"].get("error", 0), 0)
            self.assertEqual(b["diagnostic_counts"].get("review", 0), 0)
            sc = score_bonus.score(out / "standard_records.csv", expected, "2026-07")
            self.assertTrue(sc["header_exact"])
            self.assertEqual(sc["missing_count"], 0)
            self.assertEqual(sc["extra_in_month_count"], 0)
            self.assertEqual(sc["exact_full_rows"], 874, sc["sample_diffs"])
            self.assertEqual(sc["cells_ok"], 874 * 9, sc["sample_diffs"])
            self.assertTrue(sc["perfect"])
            std = _read_std(out / "standard_records.csv")
            # Data-pack worked example.
            self.assertEqual(std[("bank", "T26070300014")], {
                "source": "bank", "source_id": "T26070300014", "txn_date": "2026-07-03",
                "party_id": "V20129", "direction": "out", "amount": "810245.75",
                "category": "Materials", "reference": "GPS/636/26-27", "flags": "",
            })
            _quiet_run(ROOT / "data", plain)
            for name in ("matches.csv", "exceptions.csv", "mis_summary.json"):
                self.assertEqual((out / name).read_bytes(), (plain / name).read_bytes(), name)
            rep2 = _quiet_run(ROOT / "data", out, rules_path=rules, strict=True, rules_env={})
            self.assertEqual(rep2["bonus_rules"]["run"]["reused"], 2945)
            self.assertEqual(rep2["bonus_rules"]["run"]["evaluated"], 0)


if __name__ == "__main__":
    unittest.main()
