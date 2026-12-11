#!/usr/bin/env python3
r"""Opt-in LIVE-KEY smoke test for the §05 LLM rule compiler (never run by default).

Verifies against a real provider key in the environment:
  1. `--rules-compiler llm` on bonus/rules_sample.md -> exit 0 + July key parity (score_bonus).
  2. Second run into same folder -> compilation cache hit, 0 new LLM calls, byte-identical CSV.
  3. Mutated rules (renamed category, lower threshold, INV/{number} + {prefix}-{number} formats,
     extra flag) -> exit 0, full row coverage, independent raw-CSV threshold & anchor checks.
  4. Deliberate contradiction -> standard_records.csv STILL written for every record and
     default run exits 0; `--strict` exits 1 after writing when error diagnostics exist.
  5. Secret hygiene: API key value never appears in outputs, reports, stdout or stderr.

Usage (PowerShell example; key stays in your shell session only):
  $env:OPENAI_API_KEY = "..."
  py -3 tests\live_llm_smoke.py --input data --work $env:TEMP\mis_live_smoke
Bash:
  OPENAI_API_KEY=... python3 tests/live_llm_smoke.py --input data --work /tmp/mis_live_smoke
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mis.common import json_rupees_to_paise  # noqa: E402
from mis.rules_llm import detect_all_llm_configs, detect_llm_config, redact  # noqa: E402
from score_bonus import score  # noqa: E402


def _fail(msg: str) -> None:
    raise AssertionError(msg)


def _sub_assert(text: str, old: str, new: str, *, count: int = 1) -> str:
    if old not in text:
        _fail(f"Expected rules text fragment not found: {old!r}")
    return text.replace(old, new, count) if count > 0 else text.replace(old, new)


def _run_cli(ind: Path, out: Path, rules: Path, *, compiler: str = "llm", strict: bool = False,
             extra: list[str] | None = None) -> subprocess.CompletedProcess:
    cmd = [
        sys.executable, str(ROOT / "run"), "--input", str(ind), "--output", str(out),
        "--rules", str(rules), "--rules-compiler", compiler,
    ]
    if strict:
        cmd.append("--strict")
    cmd += extra or []
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)


def _read_std(path: Path) -> dict[tuple[str, str], dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return {(r["source"], r["source_id"]): r for r in csv.DictReader(f)}


def _raw_rule_amounts(ind: Path) -> dict[tuple[str, str], int]:
    """Rule-3 amounts in paise straight from raw CSVs (SAP gross; else abs voucher/bank amount)."""
    out: dict[tuple[str, str], int] = {}
    with (ind / "sap_invoices.csv").open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out[("sap", r["Document No"])] = json_rupees_to_paise(r["Gross Amount"])
    with (ind / "tally_vouchers.csv").open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out[("tally", r["Voucher No"])] = abs(json_rupees_to_paise(r["Debit"] or r["Credit"]))
    with (ind / "bank_statement.csv").open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out[("bank", r["Txn ID"])] = abs(json_rupees_to_paise(r["Debit"] or r["Credit"]))
    return out


def _walk_exprs(expr: dict):
    if not isinstance(expr, dict):
        return
    yield expr
    for key in ("args", "arg", "left", "right"):
        sub = expr.get(key)
        if isinstance(sub, list):
            for item in sub:
                yield from _walk_exprs(item)
        elif isinstance(sub, dict):
            yield from _walk_exprs(sub)


def _gte_thresholds(ir: dict, flag: str) -> list[int]:
    vals = set()
    for r in ir.get("flag_rules") or []:
        if r.get("flag") == flag:
            for node in _walk_exprs(r.get("when") or {}):
                if node.get("op") == "gte" and node.get("field") == "amount_paise" and isinstance(node.get("value"), int):
                    vals.add(int(node["value"]))
    return sorted(vals)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", type=Path, default=ROOT / "data")
    ap.add_argument("--work", type=Path, default=None, help="Scratch folder for runs (default: temp dir)")
    ap.add_argument("--model", default=None, help="Optional LLM_MODEL override for this smoke run")
    ap.add_argument("--compiler", choices=("llm", "offline"), default="llm",
                    help="'llm' (default) requires a real key; 'offline' dry-runs all 5 steps with 0 API calls")
    args = ap.parse_args()
    for _s in (sys.stdout, sys.stderr):
        _rc = getattr(_s, "reconfigure", None)
        if callable(_rc):
            try:
                _rc(errors="replace")
            except (OSError, ValueError):
                pass
    live = args.compiler == "llm"

    if args.model:
        os.environ["LLM_MODEL"] = args.model
    if not live:
        for k in list(os.environ):
            if k.endswith("_API_KEY") or k.startswith(("LLM_", "ZENALYST_LLM_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "AZURE_OPENAI_")):
                os.environ.pop(k, None)
        cfgs = []
    else:
        cfgs = detect_all_llm_configs() if not any(os.environ.get(k) for k in ("LLM_PROVIDER", "ZENALYST_LLM_PROVIDER")) else [
            c for c in [detect_llm_config()] if c
        ]
    if live and not cfgs:
        print(
            "No LLM API key found in environment. Set OPENAI_API_KEY, ANTHROPIC_API_KEY, "
            "GEMINI_API_KEY / GOOGLE_API_KEY, OPENROUTER_API_KEY or LLM_API_KEY (+ LLM_PROVIDER / LLM_MODEL / LLM_BASE_URL), "
            "then re-run. Core and offline bonus runs need no key.",
            file=sys.stderr,
        )
        return 2

    placeholders = [c for c in cfgs if c.api_key.strip().lower() in ("<your-key>", "your-key", "your_api_key", "...", "sk-...")
                    or (c.api_key.strip().startswith("<") and c.api_key.strip().endswith(">"))]
    if placeholders:
        names = ", ".join(f"{c.provider}/{c.model}" for c in placeholders)
        print(f"Placeholder API key detected ({names}). Paste your REAL key value without < > brackets, e.g.\n"
              '  $env:OPENAI_API_KEY = "sk-..."   (or ANTHROPIC_API_KEY / GEMINI_API_KEY), then re-run.',
              file=sys.stderr)
        return 2
    ind = args.input.resolve()
    sample_rules = ind / "bonus" / "rules_sample.md"
    expected = ind / "bonus" / "expected_july_standard_records.csv"
    for req in (ind / "sap_invoices.csv", ind / "tally_vouchers.csv", ind / "bank_statement.csv", sample_rules, expected):
        if not req.is_file():
            print(f"Missing required pack file: {req}", file=sys.stderr)
            return 2

    secrets = [c.api_key for c in cfgs if c.api_key]
    captured: list[str] = []

    def record(proc: subprocess.CompletedProcess) -> None:
        captured.extend([proc.stdout or "", proc.stderr or ""])

    auto_tmp = args.work is None
    work = Path(tempfile.mkdtemp(prefix="mis_live_smoke_")) if auto_tmp else args.work
    work.mkdir(parents=True, exist_ok=True)
    if live:
        print(f"Provider candidate #1: {cfgs[0].provider} / {cfgs[0].model} | work={work}")
    else:
        print(f"DRY-RUN using --rules-compiler offline (no API calls; does NOT certify live LLM) | work={work}")
    ok_all = False

    try:
        # 1. Sample rules with real LLM key
        out1 = work / "1_sample"
        p1 = _run_cli(ind, out1, sample_rules, compiler=args.compiler)
        record(p1)
        if p1.returncode != 0:
            _fail(f"Sample --rules-compiler {args.compiler} exited {p1.returncode}: {redact(p1.stderr[-600:])}")
        rep1 = json.loads((out1 / "run_report.json").read_text(encoding="utf-8"))["bonus_rules"]
        if rep1["status"] not in ("ok", "ok_with_review_flags"):
            _fail(f"Sample bonus status {rep1['status']}: {rep1.get('error') or rep1.get('diagnostics')}")
        mode1 = rep1["telemetry"].get("resolved_mode") or rep1["compiler"].get("mode")
        if live and (not str(mode1).startswith("llm:") or (rep1["telemetry"].get("llm_calls") or 0) < 1):
            _fail(f"Expected a real LLM compilation on cold run, got mode={mode1!r} tel={rep1['telemetry']}")
        if not live and mode1 != "offline-structured":
            _fail(f"Dry-run unexpectedly used {mode1!r}")
        res = score(out1 / "standard_records.csv", expected)
        if not res["perfect"]:
            _fail(f"Live-LLM sample not exact on July: {res.get('sample_diffs')[:5]}")
        print(f"[PASS] 1 sample {args.compiler}: exit 0, {res['exact_full_rows']}/{res['expected_rows']} July rows exact, "
              f"llm_calls={rep1['telemetry'].get('llm_calls')}, repairs={rep1['telemetry'].get('repairs')}")

        # 2. Cache + idempotent re-run
        sha1 = hashlib.sha256((out1 / "standard_records.csv").read_bytes()).hexdigest()
        p2 = _run_cli(ind, out1, sample_rules, compiler=args.compiler)
        record(p2)
        rep2 = json.loads((out1 / "run_report.json").read_text(encoding="utf-8"))["bonus_rules"]
        sha2 = hashlib.sha256((out1 / "standard_records.csv").read_bytes()).hexdigest()
        if (p2.returncode != 0 or sha1 != sha2 or not rep2["telemetry"].get("cache_hit")
                or (rep2["telemetry"].get("llm_calls") or 0) != 0
                or rep2["run"]["reused"] != rep2["run"]["rows_exported"]):
            _fail(f"Re-run did not reuse cleanly: rc={p2.returncode} tel={rep2['telemetry']} run={rep2['run']}")
        print(f"[PASS] 2 rerun: cache_hit=True, reused={rep2['run']['reused']}/{rep2['run']['rows_exported']}, CSV SHA unchanged")

        # 3. Unseen-rule mutation (renamed category, lowered threshold, new ref formats, new flag)
        base = sample_rules.read_text(encoding="utf-8")
        if '"Materials"' not in base:
            _fail('Expected "\"Materials\"" in rules_sample.md')
        mut = base.replace('"Materials"', '"Site materials"')
        mut = _sub_assert(mut, "INV- followed by the number, for example INV-2113.",
                          "INV/ followed by the number, for example INV/2113.")
        mut = _sub_assert(mut, "prefix/number/26-27, for example SBC/897/26-27.",
                          "prefix-number, for example SBC-897.")
        mut = _sub_assert(
            mut,
            '   - "high_value" when the amount is ₹10,00,000 or more.',
            '   - "high_value" when the amount is ₹5,00,000 or more.\n'
            '   - "urgent_chq" for cheque payments of ₹2,00,000 or more.',
        )
        mf = work / "mutated_rules.md"
        mf.write_text(mut, encoding="utf-8")
        out3 = work / "3_mutated"
        p3 = _run_cli(ind, out3, mf, compiler=args.compiler)
        record(p3)
        if p3.returncode != 0:
            _fail(f"Mutated run exited {p3.returncode}: {redact(p3.stderr[-600:])}")
        rep3 = json.loads((out3 / "run_report.json").read_text(encoding="utf-8"))["bonus_rules"]
        ir3 = json.loads((out3 / "compiled_rules.json").read_text(encoding="utf-8"))
        if any(d.get("severity") == "error" for d in rep3.get("diagnostics") or []):
            _fail(f"Clean mutation produced error diagnostics: {rep3['diagnostics']}")
        std_base = _read_std(out1 / "standard_records.csv")
        std_mut = _read_std(out3 / "standard_records.csv")
        if set(std_mut) != set(std_base):
            _fail("Mutated run lost or duplicated record keys")
        thr = _gte_thresholds(ir3, "high_value")
        raw_amt = _raw_rule_amounts(ind)
        if len(thr) == 1:
            expect_hv = {k for k, v in raw_amt.items() if v >= thr[0]}
            got_hv = {k for k, r in std_mut.items() if r["flags"] and "high_value" in r["flags"].split(";")}
            if expect_hv != got_hv:
                _fail(f"high_value mismatch vs raw CSVs at {thr[0]} paise: missing={sorted(expect_hv-got_hv)[:5]} extra={sorted(got_hv-expect_hv)[:5]}")
        else:
            print(f"[WARN] LLM expressed high_value as nested AST {thr}; checking count/anchors only")
        uc_rows = [r for r in std_mut.values() if r["flags"] and "urgent_chq" in r["flags"].split(";")]
        uc_thr = _gte_thresholds(ir3, "urgent_chq")
        if not uc_rows or any("cheque" not in r["flags"].split(";") or r["direction"] != "out" for r in uc_rows):
            _fail(f"urgent_chq missing or applied to non-cheque / non-outgoing rows: n={len(uc_rows)}")
        if uc_thr:
            bad_uc = [r["source_id"] for r in uc_rows
                      if json_rupees_to_paise(r["amount"]) < max(uc_thr)]
            if bad_uc:
                _fail(f"urgent_chq ignored its {max(uc_thr)} paise threshold on: {bad_uc[:8]}")
        fmt_dump = json.dumps(ir3.get("reference") or {}, ensure_ascii=False)
        if "INV/2113" not in fmt_dump and "{prefix}/{number}" not in fmt_dump:
            _fail(f"Customer reference format mutation not reflected in IR: {ir3.get('reference')}")
        base_mat = sum(1 for r0 in std_base.values() if r0["category"] == "Materials")
        changed_mat = sum(1 for k, r0 in std_base.items() if r0["category"] == "Materials" and std_mut[k]["category"] == "Site materials")
        kept_other = all(
            std_mut[k]["category"] == r0["category"]
            for k, r0 in std_base.items()
            if r0["category"] in ("Subcontract", "Equipment hire", "Professional fees", "Logistics", "Revenue", "Collections")
        )
        if changed_mat < 250 or not kept_other:
            _fail(f"Category rename/binding unexpected: renamed={changed_mat}, kept_other={kept_other}")
        if ("sap", "9000045129") in std_mut:
            ref = std_mut[("sap", "9000045129")]["reference"]
            if ref and ref != "INV/2113":
                _fail(f"Customer ref format mutation ignored on 9000045129: {ref!r}")
        print(f"[PASS] 3 mutated: {len(std_mut)} rows, high_value={sum('high_value' in r['flags'].split(';') for r in std_mut.values())} "
              f"(raw >= {thr} paise), urgent_chq={len(uc_rows)} (thr={uc_thr}), "
              f"Materials->Site materials={changed_mat}/{base_mat}, other categories preserved={kept_other}")

        # 4. Deliberate contradiction: default must still export every record & exit 0
        contra = _sub_assert(
            base,
            '   - Bank charges are "Bank charges".',
            '   - Bank charges are "Bank charges".\n   - Bank charges are "Account fees".',
        )
        contra = _sub_assert(
            contra,
            '   - "high_value" when the amount is ₹10,00,000 or more.',
            '   - "high_value" when the amount is ₹10,00,000 or more.\n   - "high_value" when the amount is ₹5,00,000 or more.',
        )
        # Also duplicate a full taxonomy definition under a second label: even if an LLM merges
        # duplicate bullets, identical term sets under two labels must raise contradictory_taxonomy_labels.
        mat_line = next((ln for ln in base.splitlines() if '"Materials":' in ln), None)
        if not mat_line:
            _fail("Could not find '\"Materials\":' taxonomy line in rules_sample.md")
        contra = _sub_assert(contra, mat_line, mat_line + "\n" + mat_line.replace('"Materials":', '"Site materials":', 1))
        cf = work / "contradictory_rules.md"
        cf.write_text(contra, encoding="utf-8")
        out4 = work / "4_contradiction"
        p4 = _run_cli(ind, out4, cf, compiler=args.compiler, strict=False)
        record(p4)
        rep4 = json.loads((out4 / "run_report.json").read_text(encoding="utf-8"))["bonus_rules"]
        std4 = _read_std(out4 / "standard_records.csv") if (out4 / "standard_records.csv").is_file() else {}
        if p4.returncode != 0 or len(std4) != len(std_base):
            _fail(f"Contradiction default run broke export/exit contract: rc={p4.returncode}, rows={len(std4)}/{len(std_base)}, "
              f"status={rep4.get('status')}, error={rep4.get('error')}")
        if rep4["status"] != "needs_review" or (rep4.get("diagnostic_counts") or {}).get("error", 0) < 1:
            _fail(f"Contradiction was not flagged as error/needs_review: status={rep4['status']} diags={rep4.get('diagnostic_counts')}")
        out5 = work / "5_contradiction_strict"
        p5 = _run_cli(ind, out5, cf, compiler=args.compiler, strict=True)
        record(p5)
        std5 = _read_std(out5 / "standard_records.csv") if (out5 / "standard_records.csv").is_file() else {}
        if p5.returncode != 1 or len(std5) != len(std_base):
            rep5 = json.loads((out5 / "run_report.json").read_text(encoding="utf-8"))["bonus_rules"]
            _fail(f"--strict contradiction must exit 1 AFTER writing all rows: rc={p5.returncode}, rows={len(std5)}/{len(std_base)}, "
                  f"status={rep5.get('status')}, error={rep5.get('error')}")
        print(f"[PASS] 4 contradiction: default rc={p4.returncode}, status={rep4['status']}, diags={rep4['diagnostic_counts']}, "
              f"rows={len(std4)}; --strict rc={p5.returncode}, rows={len(std5)} (written before exit)")

        # 5. Secret hygiene across every generated text artifact + captured stdout/stderr
        blobs = list(captured)
        for d in (out1, out3, out4, out5):
            for f in d.iterdir():
                if f.suffix in (".json", ".md", ".csv", ".html"):
                    blobs.append(f.read_text(encoding="utf-8", errors="ignore"))
        joined = "\n".join(blobs)
        for sec in secrets:
            if len(sec) >= 6 and sec in joined:
                _fail("API key value leaked into an output/log artifact")
        print("[PASS] 5 redaction: no API key value in reports, IR, review, CSVs or captured logs")
        ok_all = True
        if live:
            print("\nLIVE LLM SMOKE: ALL CHECKS PASSED")
        else:
            print("\nOFFLINE DRY-RUN SMOKE: ALL CHECKS PASSED (live LLM still requires default --compiler llm with a key)")
        return 0
    except AssertionError as exc:
        print(f"\nSMOKE FAILED: {redact(str(exc))}", file=sys.stderr)
        print(f"Artifacts kept for inspection: {work}", file=sys.stderr)
        return 1
    finally:
        if auto_tmp and ok_all:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
