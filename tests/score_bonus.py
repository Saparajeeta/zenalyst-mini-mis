"""Independent field-by-field scorer for bonus standard_records.csv (stdlib, zero `mis` imports).

Compares rows for the expected file's month (default: inferred YYYY-MM from the
expected CSV, e.g. 2026-07) keyed by (source, source_id) across all 9 columns.
Category, reference and flags are highlighted alongside unweighted
cell accuracy and an illustrative 20%/20%/20%/40%-heavy-column summary are printed
without claiming to be Zenalyst's private weighting formula.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

COLUMNS = ["source", "source_id", "txn_date", "party_id", "direction", "amount", "category", "reference", "flags"]
HEAVY_COLUMNS = {"category", "reference", "flags"}


def _read(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        r = csv.DictReader(f)
        return list(r.fieldnames or []), list(r)


def score(standard_path: Path, expected_path: Path, month: str | None = None) -> dict:
    exp_header, exp_rows = _read(expected_path)
    std_header, std_rows = _read(standard_path)
    header_ok = std_header == COLUMNS
    if month is None:
        months = sorted({r["txn_date"][:7] for r in exp_rows})
        month = months[0] if len(months) == 1 else "2026-07"

    pred = {}
    pred_dups = []
    for r in std_rows:
        k = (r.get("source", ""), r.get("source_id", ""))
        if k in pred:
            pred_dups.append(k)
        pred[k] = r

    expected = {(r["source"], r["source_id"]): r for r in exp_rows}
    missing = sorted(set(expected) - set(pred))
    # Extra rows in the target month (other months are expected in a full-pack export).
    extra_in_month = sorted(
        k for k, r in pred.items() if k not in expected and r.get("txn_date", "").startswith(month)
    )

    per_col_total = Counter()
    per_col_ok = Counter()
    diffs = []
    exact_rows = 0
    for k, e in sorted(expected.items()):
        p = pred.get(k)
        if p is None:
            continue
        row_ok = True
        for c in COLUMNS:
            per_col_total[c] += 1
            if p.get(c, "") == e.get(c, ""):
                per_col_ok[c] += 1
            else:
                row_ok = False
                if len(diffs) < 25:
                    diffs.append({"key": f"{k[0]}:{k[1]}", "field": c, "expected": e[c], "got": p.get(c, "")})
        if row_ok:
            exact_rows += 1

    n = len(expected)
    cells_total = sum(per_col_total.values())
    cells_ok = sum(per_col_ok.values())
    heavy_total = sum(per_col_total[c] for c in sorted(HEAVY_COLUMNS))
    heavy_ok = sum(per_col_ok[c] for c in sorted(HEAVY_COLUMNS))
    return {
        "month": month,
        "header_exact": header_ok,
        "standard_header": std_header,
        "expected_header": exp_header,
        "standard_rows_all_months": len(std_rows),
        "expected_rows": n,
        "matched_keys": n - len(missing),
        "missing_count": len(missing),
        "missing_sample": [f"{a}:{b}" for a, b in missing[:10]],
        "extra_in_month_count": len(extra_in_month),
        "extra_in_month_sample": [f"{a}:{b}" for a, b in extra_in_month[:10]],
        "duplicate_keys_in_standard": len(pred_dups),
        "exact_full_rows": exact_rows,
        "exact_row_accuracy": round(exact_rows / n, 6) if n else 0.0,
        "cells_ok": cells_ok,
        "cells_total": cells_total,
        "cell_accuracy": round(cells_ok / cells_total, 6) if cells_total else 0.0,
        "heavy_cells_ok": heavy_ok,
        "heavy_cells_total": heavy_total,
        "heavy_cell_accuracy": round(heavy_ok / heavy_total, 6) if heavy_total else 0.0,
        "per_column": {
            c: {"ok": per_col_ok[c], "total": per_col_total[c],
                "accuracy": round(per_col_ok[c] / per_col_total[c], 6) if per_col_total[c] else 0.0}
            for c in COLUMNS
        },
        "perfect": (
            header_ok and not missing and not extra_in_month and not pred_dups
            and exact_rows == n and cells_ok == cells_total
        ),
        "sample_diffs": diffs,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Field-by-field July/October scorer for standard_records.csv")
    p.add_argument("--output", type=Path, default=None, help="Output folder containing standard_records.csv")
    p.add_argument("--standard", type=Path, default=None, help="Explicit standard_records.csv path")
    p.add_argument("--expected", type=Path, default=Path("data/bonus/expected_july_standard_records.csv"))
    p.add_argument("--month", default=None, help="YYYY-MM to score (default: inferred from expected file)")
    p.add_argument("--json", action="store_true", help="Print full JSON report")
    p.add_argument("--require-perfect", action="store_true", help="Exit 1 unless every row and cell matches")
    args = p.parse_args(argv)
    for _s in (sys.stdout, sys.stderr):
        _rc = getattr(_s, "reconfigure", None)
        if callable(_rc):
            try:
                _rc(errors="replace")
            except (OSError, ValueError):
                pass

    std = args.standard or ((args.output or Path("output")) / "standard_records.csv")
    if not std.is_file():
        print(f"MISSING: {std} (run with --rules <file> first)", file=sys.stderr)
        return 2
    if not args.expected.is_file():
        print(f"MISSING expected file: {args.expected}", file=sys.stderr)
        return 2

    rep = score(std, args.expected, args.month)
    if args.json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    else:
        print(f"Bonus standard records · month {rep['month']} ({rep['standard_rows_all_months']} total exported rows)")
        print(f"  Header exact : {rep['header_exact']} | expected {rep['expected_rows']} | matched {rep['matched_keys']}"
              f" | missing {rep['missing_count']} | extra-in-month {rep['extra_in_month_count']} | dup keys {rep['duplicate_keys_in_standard']}")
        print(f"  Exact rows   : {rep['exact_full_rows']}/{rep['expected_rows']} ({rep['exact_row_accuracy']:.4%})")
        print(f"  All cells    : {rep['cells_ok']}/{rep['cells_total']} ({rep['cell_accuracy']:.4%})"
              f" | category+reference+flags: {rep['heavy_cells_ok']}/{rep['heavy_cells_total']} ({rep['heavy_cell_accuracy']:.4%})")
        for c, st in rep["per_column"].items():
            mark = "*" if c in HEAVY_COLUMNS else " "
            print(f"   {mark} {c:12s}: {st['ok']}/{st['total']} ({st['accuracy']:.2%})")
        if rep["missing_sample"] or rep["extra_in_month_sample"]:
            print("  Missing:", rep["missing_sample"], "Extra:", rep["extra_in_month_sample"])
        for d in rep["sample_diffs"]:
            print(f"  DIFF {d['key']} [{d['field']}]: expected {d['expected']!r} != got {d['got']!r}")
        print(f"  VERDICT      : {'PERFECT — every July row & field matches' if rep['perfect'] else 'DIFFERENCES FOUND'}")
    if args.require_perfect and not rep["perfect"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
