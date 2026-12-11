"""One-command pipeline:

    run --input <folder with the three CSVs> --output <folder> [--db <path/to/mis.db>]

Uses only the Python 3 standard library. Unparseable inputs always fail non-zero.
Built-in correctness gates always run; by default their results are recorded in
run_report.json after outputs are written (use --strict to exit non-zero on any
failed gate).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from .checks import CheckError, EXPORT_GATE, check_exports, evaluate_db_checks
from .common import DataError, format_indian, json_rupees_to_paise
from .dashboard import build_dashboard
from .db import connect
from .exceptions import build_exceptions
from .export import export_all
from .ingest import ingest_all
from .mis import compute_mis
from .parties import resolve_parties
from .reconcile import reconcile_all
from .rules_engine import explain_standard_record, run_bonus_rules
from .rules_llm import LLMCompilerError
from .rules_ir import RuleIRError


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run",
        description="Reconcile SAP invoices, Tally vouchers and bank statement; write monthly MIS + dashboard.",
    )
    p.add_argument("--input", required=True, type=Path, help="Folder with SAP, Tally and bank CSVs (canonical names or matching headers) and opening_balances.json")
    p.add_argument("--output", required=True, type=Path, help="Output folder for matches.csv, exceptions.csv, mis_summary.json and dashboard.html")
    p.add_argument("--db", type=Path, default=None, help="SQLite path (default: <output>/mis.db)")
    p.add_argument("--rules", type=Path, default=None, help="Optional +30 bonus: plain-English rules file -> compiled_rules.json + rule_review.md + standard_records.csv")
    p.add_argument("--rules-compiler", choices=("auto", "llm", "offline"), default="auto",
                   help="auto: LLM if API key in env else deterministic structured compiler; llm: require API key; offline: no LLM calls")
    p.add_argument("--rules-ir", type=Path, default=None,
                   help="Apply a previously compiled/reviewed compiled_rules.json deterministically (0 LLM calls)")
    p.add_argument("--compile-rules-only", action="store_true",
                   help="With --rules: compile + write compiled_rules.json and rule_review.md for human check without applying")
    p.add_argument("--explain-standard", metavar="SOURCE:ID", default=None,
                   help="Print stored standard record + per-field rule provenance (e.g. bank:T26070300014) and exit")
    p.add_argument("--strict", action="store_true", help="Exit non-zero if any built-in correctness gate or bonus rule check fails (outputs and run_report.json are still written)")
    return p


def run_pipeline(
    input_dir: Path, output_dir: Path, db_path: Path | None = None, *,
    strict: bool = False, rules_path: Path | None = None,
    rules_compiler: str = "auto", rules_ir: Path | None = None,
    compile_rules_only: bool = False, rules_env: dict | None = None, rules_transport=None,
) -> dict:
    t0 = time.perf_counter()
    output_dir.mkdir(parents=True, exist_ok=True)
    db_target = db_path or (output_dir / "mis.db")
    conn = connect(db_target)
    try:
        print(f"[1/6] Ingesting CSVs from {input_dir} -> {db_target}")
        ingest_report = ingest_all(conn, input_dir)

        with conn:
            print("[2/6] Resolving parties across systems and learning TDS rates from referenced bills")
            party_info = resolve_parties(conn)

            print("[3/6] Reconciling SAP <-> Tally <-> Bank (exact passes first, then fuzzy, ties -> review)")
            rec_stats = reconcile_all(conn)

            print("[4/6] Building exceptions and monthly MIS + book-to-bank BRS")
            exc_stats = build_exceptions(conn)
            mis_result = compute_mis(conn, ingest_report.get("opening") or {})

        print("[5/6] Running built-in integrity & SQL-vs-Python recomputation checks")
        gate_results = evaluate_db_checks(conn, ingest_report, mis_result)
        passed_checks = [g["name"] for g in gate_results if g["passed"]]
        failed_checks = {g["name"]: g["failures"] for g in gate_results if not g["passed"]}

        report = {
            "input_dir": str(input_dir),
            "output_dir": str(output_dir),
            "database": str(db_target),
            "sources": ingest_report["sources"],
            "resolved_files": ingest_report.get("resolved_files", {}),
            "opening": {
                k: (format_indian(v) if k.endswith("_paise") else v)
                for k, v in (ingest_report.get("opening") or {}).items()
            },
            "party_resolution": {k: v for k, v in party_info.items() if k != "parsed_bank"},
            "reconciliation": rec_stats,
            "exceptions": exc_stats,
            "checks_passed": passed_checks + [EXPORT_GATE],
            "checks_failed": failed_checks,
            "strict": strict,
        }
        export_all(conn, output_dir, mis_result, report)
        try:
            check_exports(conn, output_dir)
        except CheckError as exc:
            report["checks_passed"].remove(EXPORT_GATE)
            failed_checks[EXPORT_GATE] = [str(exc)]

        if rules_path is not None:
            print(f"[bonus] Compiling & applying rules from {rules_path} (mode={rules_compiler})")
            bonus = run_bonus_rules(
                conn, output_dir, Path(rules_path),
                compiler_mode=rules_compiler, ir_path=rules_ir,
                compile_only=compile_rules_only, env=rules_env, transport=rules_transport,
            )
            report["bonus_rules"] = bonus

        # Persist gate results before dashboard render so the parity banner reflects them.
        (output_dir / "run_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
        )
        print("[6/6] Rendering offline dashboard.html from exported files")
        dash = build_dashboard(conn, output_dir)
    finally:
        conn.close()

    elapsed = time.perf_counter() - t0
    report["elapsed_seconds"] = round(elapsed, 3)
    report["status"] = "checks_failed" if failed_checks else "ok"
    (output_dir / "run_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )

    def money(value) -> str:
        """Place a minus sign before the rupee symbol: -Rs formatting -> '-₹1,93,064.76'."""
        paise = json_rupees_to_paise(value)
        return ("-₹" if paise < 0 else "₹") + format_indian(abs(paise))

    s = ingest_report["sources"]
    print("\nRun complete in {:.2f}s".format(elapsed))
    print(f"  Rows loaded : SAP {s['sap']['rows']} | Tally {s['tally']['rows']} | Bank {s['bank']['rows']} (no silent drops)")
    print(f"  Links       : SAP-Tally {rec_stats.get('sap_tally_links', 0)} | Tally-Bank {rec_stats.get('tally_bank_links', 0)} | Total {rec_stats.get('total_links', 0)}")
    print(f"  Exceptions  : {exc_stats}")
    n_pass = len(report["checks_passed"])
    if failed_checks:
        print(f"  Checks      : {n_pass} passed, {len(failed_checks)} FAILED: {', '.join(failed_checks)}")
        print(
            "\nWARNING: built-in correctness gate(s) failed: "
            + "; ".join(f"{k} ({len(v)} issue(s), first: {v[0]})" for k, v in failed_checks.items())
            + f"\nAll outputs were still written; see {output_dir / 'run_report.json'}"
            + (" [--strict requested]" if strict else " [use --strict for a non-zero exit]"),
            file=sys.stderr,
        )
    else:
        print(f"  Checks      : {n_pass} passed (incl. bank running balance, BRS = 0 paise, SQL recompute, export parity)")
    for m, f in mis_result["summary"].items():
        print(
            f"  {m}         : Rev {money(f['revenue'])} | Exp {money(f['expenses'])}"
            f" | NCF {money(f['net_cash_flow'])} | Bank {money(f['closing_bank_balance'])}"
            f" | Unrec {f['unreconciled_count']} ({money(f['unreconciled_amount'])})"
        )
    print(f"\n  Scored outputs : {output_dir / 'matches.csv'}, {output_dir / 'exceptions.csv'}, {output_dir / 'mis_summary.json'}")
    print(f"  Dashboard      : {dash}  (open directly in a browser)")
    print(f"  Audit extras   : {output_dir / 'brs.csv'}, {output_dir / 'open_items.csv'}, {output_dir / 'run_report.json'}")
    bonus = report.get("bonus_rules")
    if bonus:
        bstatus = bonus.get("status")
        if bstatus == "error":
            print(f"\nWARNING: bonus rule engine failed: {bonus.get('error')} (core outputs above are complete)",
                  file=sys.stderr)
        else:
            tel = bonus.get("telemetry") or {}
            comp = (bonus.get("compiler") or {}).get("mode", "?")
            dc = bonus.get("diagnostic_counts") or {}
            run_st = bonus.get("run") or {}
            if bstatus == "compiled_for_review":
                print(f"  Bonus rules    : compiled_for_review via {comp} -> compiled_rules.json + rule_review.md (not applied)")
            else:
                print(
                    f"  Bonus rules    : {bstatus} via {comp} (cache_hit={bool(tel.get('cache_hit'))}, llm_calls={tel.get('llm_calls', 0)})"
                    f" | standard_records.csv {run_st.get('rows_exported', 0)} rows"
                    f" (evaluated {run_st.get('evaluated', 0)}, reused {run_st.get('reused', 0)},"
                    f" changed {run_st.get('changed_vs_previous', 0)}, new {run_st.get('new_records', 0)}, pruned {run_st.get('pruned', 0)})"
                )
                print(f"  Bonus review   : {output_dir / 'compiled_rules.json'} | {output_dir / 'rule_review.md'} | diagnostics {dc or '{}'}")
            for d in bonus.get("diagnostics") or []:
                if d.get("code") == "no_llm_key_offline_compiler" or d.get("severity") in ("error", "review", "warning"):
                    print(f"    [{d['severity']}] {d['code']}: {d['message']}", file=sys.stderr)
    # Matches core gate policy: when outputs are written, exit non-zero only under --strict;
    # non-zero exit unless --strict was requested; run_report.json + stderr carry the exact status.
    if failed_checks and strict:
        details = [msg for msgs in failed_checks.values() for msg in msgs]
        raise CheckError("Built-in checks failed (outputs written for inspection):\n - " + "\n - ".join(details))
    if strict and bonus and bonus.get("status") == "error":
        raise CheckError(f"Bonus rule run failed (core outputs written): {bonus.get('error')}")
    if strict and bonus and bonus.get("status") == "needs_review":
        raise CheckError(
            "Bonus rules flagged for review (standard_records.csv and core outputs were written): "
            "error-severity diagnostics or export issues; see rule_review.md"
        )
    return report


def _configure_stdio() -> None:
    """Keep console/pipe prints crash-proof on legacy codepages (files always use UTF-8)."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    try:
        if args.explain_standard:
            conn = connect(args.db or (args.output / "mis.db"))
            try:
                print(json.dumps(explain_standard_record(conn, args.explain_standard), indent=2, ensure_ascii=False))
            finally:
                conn.close()
            return 0
        run_pipeline(
            args.input, args.output, args.db, strict=args.strict, rules_path=args.rules,
            rules_compiler=args.rules_compiler, rules_ir=args.rules_ir,
            compile_rules_only=args.compile_rules_only,
        )
    except (FileNotFoundError, DataError, CheckError, RuleIRError, LLMCompilerError, OSError, sqlite3.Error) as exc:
        print(f"\nRUN FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
