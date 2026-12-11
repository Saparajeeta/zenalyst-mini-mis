"""Compare generated outputs against the July reference (pair F1, exception F1, MIS tolerance).

Usage (from repo root):
    python tests/score_july.py --output output --key data/answer_key_july --input data
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ORDER = {"sap": 0, "tally": 1, "bank": 2}


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def canon(a: str, aid: str, b: str, bid: str) -> tuple[str, str, str, str]:
    return (a, aid, b, bid) if ORDER[a] < ORDER[b] else (b, bid, a, aid)


def months_map(input_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    vmonths = {r["Voucher No"]: r["Date"] for r in read_csv(input_dir / "tally_vouchers.csv")}
    bmonths = {r["Txn ID"]: r["Txn Date"] for r in read_csv(input_dir / "bank_statement.csv")}
    # Normalise via output DB-free helper.
    from mis.common import TALLY_DATE_FORMATS, BANK_DATE_FORMATS, month_key, parse_date
    vm = {k: month_key(parse_date(v, TALLY_DATE_FORMATS)[0]) for k, v in vmonths.items()}
    bm = {k: month_key(parse_date(v, BANK_DATE_FORMATS)[0]) for k, v in bmonths.items()}
    return vm, bm


def f1(tp: int, fp: int, fn: int) -> float:
    denom = 2 * tp + fp + fn
    return (2 * tp / denom) if denom else 1.0


def compare_sets(output: Path, key: Path, input_dir: Path, month: str = "2026-07") -> dict:
    """Return July-scoped link and exception sets shared by CLI scoring and unit tests."""
    vm, bm = months_map(input_dir)

    def in_month(pair: tuple[str, str, str, str]) -> bool:
        a, aid, b, bid = pair
        if (a, b) == ("sap", "tally"):
            return vm.get(bid) == month
        if (a, b) == ("tally", "bank"):
            return vm.get(aid) == month or bm.get(bid) == month
        return False

    key_pairs = {
        canon(r["left_source"], r["left_id"], r["right_source"], r["right_id"])
        for r in read_csv(key / "matches.csv") if r["match_type"] != "review"
    }
    key_pairs = {p for p in key_pairs if in_month(p)}
    pred_pairs = {
        canon(r["left_source"], r["left_id"], r["right_source"], r["right_id"])
        for r in read_csv(output / "matches.csv") if r["match_type"] != "review"
    }
    pred_pairs = {p for p in pred_pairs if in_month(p)}

    key_exc = {(r["source"], r["record_id"], r["exception_type"]): r["note"] for r in read_csv(key / "exceptions.csv")}
    pred_exc_all = {(r["source"], r["record_id"], r["exception_type"]): r["note"] for r in read_csv(output / "exceptions.csv")}
    july_banks = {p[3] for p in key_pairs | pred_pairs if (p[0], p[2]) == ("tally", "bank") and bm.get(p[3]) == month}
    july_vous = {k for k, m in vm.items() if m == month} | {
        p[1] for p in key_pairs | pred_pairs if (p[0], p[2]) == ("tally", "bank") and bm.get(p[3]) == month
    }
    pred_exc = {
        k: v for k, v in pred_exc_all.items()
        if (k[0] == "bank" and (bm.get(k[1]) == month or k[1] in july_banks))
        or (k[0] == "tally" and k[1] in july_vous)
    }
    return {"pred_pairs": pred_pairs, "key_pairs": key_pairs, "pred_exc": pred_exc, "key_exc": key_exc}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path, default=Path("output"))
    ap.add_argument("--key", type=Path, default=Path("data/answer_key_july"))
    ap.add_argument("--input", type=Path, default=Path("data"))
    ap.add_argument("--month", default="2026-07")
    args = ap.parse_args()
    for _s in (sys.stdout, sys.stderr):
        _rc = getattr(_s, "reconfigure", None)
        if callable(_rc):
            try:
                _rc(errors="replace")
            except (OSError, ValueError):
                pass
    sets = compare_sets(args.output, args.key, args.input, args.month)
    pred_pairs, key_pairs = sets["pred_pairs"], sets["key_pairs"]
    pred_exc, key_exc = sets["pred_exc"], sets["key_exc"]

    print(f"=== LINKS ({args.month}, review links neutral in pair F1) ===")
    total_tp = total_fp = total_fn = 0
    for label, kind in (("sap->tally", ("sap", "tally")), ("tally->bank", ("tally", "bank")), ("ALL", None)):
        P = {p for p in pred_pairs if kind is None or (p[0], p[2]) == kind}
        K = {p for p in key_pairs if kind is None or (p[0], p[2]) == kind}
        tp, fp, fn = len(P & K), len(P - K), len(K - P)
        total_tp += tp; total_fp += fp; total_fn += fn if kind is not None else 0
        print(f"  {label:12s} TP={tp:3d} FP={fp:2d} FN={fn:2d}  F1={f1(tp, fp, fn):.4f}")
        if kind is not None:
            for p in sorted(P - K)[:15]:
                print("     FP:", p)
            for p in sorted(K - P)[:15]:
                print("     FN:", p)

    P, K = set(pred_exc), set(key_exc)
    tp, fp, fn = len(P & K), len(P - K), len(K - P)
    print(f"\n=== EXCEPTIONS ({args.month}) ===")
    print(f"  TP={tp} FP={fp} FN={fn}  F1={f1(tp, fp, fn):.4f}")
    for k in sorted(P - K):
        print("   FP:", k, "->", pred_exc[k])
    for k in sorted(K - P):
        print("   FN:", k, "-> expected:", key_exc[k])
    # Same record, different type?
    pred_by_rec = {(s, r): t for (s, r, t) in P}
    key_by_rec = {(s, r): t for (s, r, t) in K}
    for rec in sorted(set(pred_by_rec) & set(key_by_rec)):
        if pred_by_rec[rec] != key_by_rec[rec]:
            print("   TYPE DIFF:", rec, "pred:", pred_by_rec[rec], "key:", key_by_rec[rec])

    key_mis = json.loads((args.key / "mis_summary.json").read_text())[args.month]
    pred_mis = json.loads((args.output / "mis_summary.json").read_text())[args.month]
    print(f"\n=== MIS ({args.month}, tolerance Rs 1) ===")
    ok = 0; total = 0
    for field, kval in key_mis.items():
        pval = pred_mis.get(field)
        total += 1
        if field == "top_5_vendors":
            good = (
                isinstance(pval, list) and len(pval) == len(kval)
                and all(a["vendor"] == b["vendor"] and abs(a["net_amount"] - b["net_amount"]) <= 1.0 for a, b in zip(pval, kval))
            )
            diff = "order/values" if not good else "0.00"
        else:
            good = pval is not None and abs(float(pval) - float(kval)) <= 1.0
            diff = f"{(float(pval) - float(kval)):.2f}" if pval is not None else "missing"
        ok += int(good)
        print(f"  {'PASS' if good else 'FAIL':4s} {field:26s} pred={pval}  key={kval}  diff={diff}")
    print(f"\nMIS within Rs 1: {ok}/{total}")

    link_f1 = f1(total_tp, total_fp, total_fn)
    exc_f1 = f1(tp, fp, fn)
    print("\n=== INDICATIVE CORE SCORE (links 40, exceptions 20, MIS 30; runs-first-time 10 separate) ===")
    est = 40 * link_f1 + 20 * exc_f1 + 30 * (ok / total)
    print(f"  Links F1={link_f1:.4f} -> {40*link_f1:.2f}/40 | Exc F1={exc_f1:.4f} -> {20*exc_f1:.2f}/20 | MIS {ok}/{total} -> {30*ok/total:.2f}/30 | subtotal {est:.2f}/90")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
