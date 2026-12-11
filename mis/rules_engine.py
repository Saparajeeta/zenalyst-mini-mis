"""Bonus §05 orchestration: compile once -> review -> apply deterministically & incrementally.

Writes (only when ``--rules`` is supplied):
  * ``compiled_rules.json``    versioned IR + compiler metadata + diagnostics
  * ``rule_review.md``         human-checkable decision tables, party bindings & run diff
  * ``standard_records.csv``   exact 9-column bonus output (one row per input record)

SQLite keeps compilations, current standard records (PK ``source, source_id``) with
per-field provenance, run history and field-level before/after change history, so:
  * appending new data never duplicates stored rows and reuses unchanged ones;
  * editing rules re-processes affected rows and shows which rule produced each value.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .common import DataError
from .rules_bind import bind_parties, bindings_hash, semantics_hash
from .rules_context import MasterIndex, RecordContext, evaluate_record, sort_key_for_row
from .rules_ir import (
    PROMPT_VERSION,
    STANDARD_COLUMNS,
    RuleIRError,
    analyze_ir,
    ir_used_fields,
    render_review_markdown,
    sha256_text,
    validate_ir,
)
from .rules_llm import (LLMCompilerError, compile_with_llm, default_transport,
                        detect_all_llm_configs, detect_llm_config, redact)
from .rules_offline import compile_offline

BONUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS rule_compilations (
    rules_sha256     TEXT NOT NULL,
    prompt_version   TEXT NOT NULL,
    compiler_key     TEXT NOT NULL,
    master_sha256    TEXT NOT NULL,
    ir_json          TEXT NOT NULL,
    bindings_json    TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    PRIMARY KEY (rules_sha256, prompt_version, compiler_key, master_sha256)
);
CREATE TABLE IF NOT EXISTS standard_records (
    source           TEXT NOT NULL CHECK (source IN ('sap','tally','bank')),
    source_id        TEXT NOT NULL,
    rules_sha256     TEXT NOT NULL,
    semantics_sha256 TEXT NOT NULL,
    bindings_sha256  TEXT NOT NULL,
    facts_sha256     TEXT NOT NULL,
    txn_date         TEXT NOT NULL,
    party_id         TEXT NOT NULL,
    direction        TEXT NOT NULL,
    amount           TEXT NOT NULL,
    category         TEXT NOT NULL,
    reference        TEXT NOT NULL,
    flags            TEXT NOT NULL,
    provenance_json  TEXT NOT NULL,
    run_id           INTEGER NOT NULL,
    PRIMARY KEY (source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_std_txn_date ON standard_records(txn_date);
CREATE INDEX IF NOT EXISTS idx_std_party    ON standard_records(party_id, txn_date);
CREATE INDEX IF NOT EXISTS idx_std_rules    ON standard_records(rules_sha256);
CREATE TABLE IF NOT EXISTS rule_runs (
    run_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT NOT NULL,
    rules_file       TEXT NOT NULL,
    rules_sha256     TEXT NOT NULL,
    semantics_sha256 TEXT NOT NULL,
    bindings_sha256  TEXT NOT NULL,
    compiler_mode    TEXT NOT NULL,
    cache_hit        INTEGER NOT NULL,
    llm_calls        INTEGER NOT NULL,
    rows_exported    INTEGER NOT NULL,
    evaluated        INTEGER NOT NULL,
    reused           INTEGER NOT NULL,
    changed          INTEGER NOT NULL,
    new_records      INTEGER NOT NULL,
    pruned           INTEGER NOT NULL,
    summary_json     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS standard_record_history (
    hist_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           INTEGER NOT NULL,
    source           TEXT NOT NULL,
    source_id        TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    prev_rules_sha256 TEXT NOT NULL,
    new_rules_sha256  TEXT NOT NULL,
    change_kind      TEXT NOT NULL,
    changed_json     TEXT NOT NULL
);
"""


def ensure_bonus_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(BONUS_SCHEMA)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_rules_text(path: Path) -> str:
    raw = Path(path).read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError as exc:
            raise DataError(f"Rules file {path} is neither UTF-8 nor Windows-1252 text") from exc


def check_standard_records_file(path: Path, expected_rows: int) -> list[str]:
    """Independent structural check of standard_records.csv; returns failure list."""
    problems: list[str] = []
    if not path.is_file():
        return [f"{path.name} was not written"]
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header != STANDARD_COLUMNS:
            return [f"{path.name} header {header} != {STANDARD_COLUMNS}"]
        seen: set[tuple[str, str]] = set()
        n = 0
        blank_cat = 0
        for i, row in enumerate(reader, 2):
            n += 1
            if len(row) != 9:
                problems.append(f"line {i}: expected 9 columns, got {len(row)}")
                continue
            rec = dict(zip(STANDARD_COLUMNS, row))
            k = (rec["source"], rec["source_id"])
            if rec["source"] not in ("sap", "tally", "bank"):
                problems.append(f"line {i}: bad source {rec['source']!r}")
            if not rec["source_id"] or k in seen:
                problems.append(f"line {i}: blank or duplicate key {k}")
            seen.add(k)
            try:
                date.fromisoformat(rec["txn_date"])
            except ValueError:
                problems.append(f"line {i}: non-ISO txn_date {rec['txn_date']!r}")
            if rec["direction"] not in ("in", "out"):
                problems.append(f"line {i}: direction {rec['direction']!r} not in/out")
            if not re.fullmatch(r"\d+\.\d{2}", rec["amount"]):
                problems.append(f"line {i}: amount {rec['amount']!r} is not positive 2-decimal")
            if not rec["category"]:
                blank_cat += 1
            fl = rec["flags"].split(";") if rec["flags"] else []
            if fl != sorted(set(fl)) or any(not x for x in fl):
                problems.append(f"line {i}: flags not sorted unique ';'-list: {rec['flags']!r}")
            rf = rec["reference"].split(";") if rec["reference"] else []
            if rf != sorted(set(rf)) or any(not x for x in rf):
                problems.append(f"line {i}: reference not sorted unique ';'-list: {rec['reference']!r}")
            if len(problems) >= 20:
                break
    if n != expected_rows:
        problems.append(f"row count {n} != input record count {expected_rows}")
    if blank_cat:
        problems.append(f"{blank_cat} record(s) have blank category (unmatched or flagged party binding)")
    return problems


def explain_standard_record(conn: sqlite3.Connection, spec: str) -> dict[str, Any]:
    ensure_bonus_schema(conn)
    if ":" not in spec:
        raise DataError("--explain-standard expects <source>:<source_id>, e.g. bank:T26070300014")
    src, sid = spec.split(":", 1)
    r = conn.execute(
        "SELECT * FROM standard_records WHERE source=? AND source_id=?", (src.strip(), sid.strip())
    ).fetchone()
    if r is None:
        raise DataError(f"No stored standard record for {spec!r}; run with --rules first")
    d = dict(r)
    d["provenance"] = json.loads(d.pop("provenance_json"))
    hist = conn.execute(
        "SELECT run_id, created_at, change_kind, changed_json FROM standard_record_history "
        "WHERE source=? AND source_id=? ORDER BY hist_id DESC LIMIT 5", (src.strip(), sid.strip())
    ).fetchall()
    d["recent_history"] = [
        {"run_id": h["run_id"], "created_at": h["created_at"], "change_kind": h["change_kind"],
         "changes": json.loads(h["changed_json"])}
        for h in hist
    ]
    return d


def _load_or_compile(
    conn: sqlite3.Connection,
    rules_text: str,
    rules_path: Path,
    master: MasterIndex,
    *,
    compiler_mode: str = "auto",
    ir_path: Path | None = None,
    env: dict[str, str] | None = None,
    transport=None,
) -> tuple[dict, dict[str, dict], dict[str, Any]]:
    rhash = sha256_text(rules_text.replace("\r\n", "\n"))
    now = _now_iso()
    telemetry: dict[str, Any] = {"llm_calls": 0, "repairs": 0, "cache_hit": False, "fallback": None}

    if ir_path is not None:
        if not Path(ir_path).is_file():
            raise DataError(f"--rules-ir file not found: {ir_path}")
        ir = json.loads(Path(ir_path).read_text(encoding="utf-8"))
        errs = validate_ir(ir)
        if errs:
            raise RuleIRError("Reviewed IR is invalid: " + "; ".join(errs[:8]))
        if ir.get("rules_sha256") and ir["rules_sha256"] != rhash:
            ir.setdefault("diagnostics", []).append(diag_warn(
                "rules_ir_hash_mismatch",
                f"--rules-ir was compiled for rules_sha256={ir['rules_sha256']}, current file hashes to {rhash}; "
                "applying the reviewed IR as explicitly requested.",
            ))
        ir["rules_sha256"] = rhash
        ir["compiler"] = {**(ir.get("compiler") or {}), "mode": "reviewed-ir", "cached": False, "applied_at": now}
        bindings, bdiags = bind_parties(ir.get("party_taxonomy") or [], master)
        ir["diagnostics"] = analyze_ir(ir) + bdiags
        telemetry["requested_mode"] = "reviewed-ir"
        return ir, bindings, telemetry

    if compiler_mode == "llm":
        cfg0 = detect_llm_config(env)
        if cfg0 is None:
            raise LLMCompilerError(
                "--rules-compiler llm requires an API key in OPENAI_API_KEY, ANTHROPIC_API_KEY, "
                "GEMINI_API_KEY/GOOGLE_API_KEY, OPENROUTER_API_KEY or LLM_API_KEY"
            )
        candidates = [cfg0]
    elif compiler_mode == "auto":
        candidates = detect_all_llm_configs(env)
    else:
        candidates = []

    # Check compilation cache across configured providers before any network call.
    for cfg in candidates + [None]:
        ckey = cfg.compiler_key if cfg else "offline-structured:v1"
        if cfg is None and candidates:
            continue  # prefer a cached/live LLM compilation when keys exist; offline cache only if none
        cached = conn.execute(
            "SELECT ir_json, bindings_json, created_at FROM rule_compilations "
            "WHERE rules_sha256=? AND prompt_version=? AND compiler_key=? AND master_sha256=?",
            (rhash, PROMPT_VERSION, ckey, master.master_sha256),
        ).fetchone()
        if cached:
            ir = json.loads(cached["ir_json"])
            ir["compiler"] = {**(ir.get("compiler") or {}), "cached": True, "cache_created_at": cached["created_at"]}
            bindings = json.loads(cached["bindings_json"])
            telemetry.update({"cache_hit": True, "requested_mode": compiler_mode,
                              "resolved_mode": ir.get("compiler", {}).get("mode", ckey)})
            return ir, bindings, telemetry

    ckey = "offline-structured:v1"
    if candidates:
        failures: list[str] = []
        compiled = None
        for cfg in candidates:
            try:
                ir, bindings, llm_tel = compile_with_llm(
                    rules_text, master, cfg, transport=transport or default_transport, compiled_at=now
                )
                if failures:
                    telemetry["provider_failover"] = failures
                telemetry.update(llm_tel)
                telemetry["requested_mode"] = compiler_mode
                ckey = cfg.compiler_key
                compiled = (ir, bindings)
                break
            except (LLMCompilerError, RuleIRError) as exc:
                failures.append(redact(f"{cfg.provider}/{cfg.model}: {type(exc).__name__}: {str(exc)[:180]}", cfg))
                if compiler_mode == "llm":
                    raise
        if compiled is None:
            # Never destroy first-run output because external APIs failed: record honestly & compile offline.
            telemetry["fallback"] = "; ".join(failures)[:400]
            ir = compile_offline(rules_text, compiled_at=now)
            ir["compiler"]["mode"] = "offline-structured-after-llm-error"
            fb_diag = {
                "severity": "review", "code": "llm_compiler_fallback",
                "message": f"LLM compilation failed ({telemetry['fallback']}); used deterministic offline compiler.",
                "rule_refs": [],
            }
            bindings, bdiags = bind_parties(ir.get("party_taxonomy") or [], master)
            ir["diagnostics"] = analyze_ir(ir) + bdiags + [fb_diag]
            ckey = "offline-structured:v1"
    else:
        ir = compile_offline(rules_text, compiled_at=now)
        bindings, bdiags = bind_parties(ir.get("party_taxonomy") or [], master)
        ir["diagnostics"] = analyze_ir(ir) + bdiags
        if compiler_mode == "auto":
            ir["diagnostics"].insert(0, {
                "severity": "info", "code": "no_llm_key_offline_compiler",
                "message": "No LLM API key in environment; used deterministic structured-Markdown compiler. "
                           "Set OPENAI_API_KEY / ANTHROPIC_API_KEY / GEMINI_API_KEY for free-form LLM compilation.",
                "rule_refs": [],
            })

    conn.execute(
        "INSERT OR REPLACE INTO rule_compilations "
        "(rules_sha256, prompt_version, compiler_key, master_sha256, ir_json, bindings_json, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (rhash, PROMPT_VERSION, ckey, master.master_sha256,
         json.dumps(ir, indent=2, ensure_ascii=False, sort_keys=True),
         json.dumps(bindings, indent=2, ensure_ascii=False, sort_keys=True), now),
    )
    telemetry.update({"requested_mode": compiler_mode, "resolved_mode": ir["compiler"]["mode"]})
    return ir, bindings, telemetry


def diag_warn(code: str, message: str) -> dict:
    return {"severity": "warning", "code": code, "message": message, "rule_refs": []}


def run_bonus_rules(
    conn: sqlite3.Connection,
    output_dir: Path,
    rules_path: Path,
    *,
    compiler_mode: str = "auto",
    ir_path: Path | None = None,
    compile_only: bool = False,
    env: dict[str, str] | None = None,
    transport=None,
) -> dict[str, Any]:
    """Run after core export; never prevents core matches/exceptions/MIS from existing."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    ensure_bonus_schema(conn)
    base: dict[str, Any] = {
        "rules_arg": str(rules_path),
        "rules_file_exists": Path(rules_path).is_file(),
        "requested_compiler": compiler_mode,
        "compile_only": compile_only,
    }
    if not Path(rules_path).is_file():
        base.update({"status": "error", "error": f"Rules file not found: {rules_path}"})
        return base

    try:
        rules_text = read_rules_text(Path(rules_path))
        master = MasterIndex.load(conn)
        with conn:
            ir, bindings, telemetry = _load_or_compile(
                conn, rules_text, Path(rules_path), master,
                compiler_mode=compiler_mode, ir_path=ir_path, env=env, transport=transport,
            )
    except (DataError, RuleIRError, LLMCompilerError, json.JSONDecodeError, OSError) as exc:
        base.update({"status": "error", "error": redact(f"{type(exc).__name__}: {str(exc)[:400]}")})
        return base

    diags = ir.get("diagnostics") or []
    sev_counts = Counter(d["severity"] for d in diags)
    sem_hash = semantics_hash(ir)
    bind_hash = bindings_hash(bindings)
    rhash = ir["rules_sha256"]

    (out / "compiled_rules.json").write_text(
        json.dumps(ir, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    bindings_list = [bindings[pid] for pid in sorted(bindings)]

    if compile_only:
        review = render_review_markdown(ir, bindings_list, {
            "rows_exported": 0, "evaluated": 0, "reused": 0, "pruned": 0,
            "changed_vs_previous": 0, "new_records": 0, "rules_changed": False,
        })
        (out / "rule_review.md").write_text(review, encoding="utf-8")
        base.update({
            "status": "compiled_for_review",
            "rules_sha256": rhash, "semantics_sha256": sem_hash, "bindings_sha256": bind_hash,
            "compiler": ir.get("compiler"), "telemetry": telemetry,
            "diagnostics": diags, "diagnostic_counts": dict(sev_counts),
            "artifacts": ["compiled_rules.json", "rule_review.md"],
            "note": "Compiled only; inspect rule_review.md then apply with --rules-ir compiled_rules.json (0 LLM calls).",
        })
        return base

    now = _now_iso()
    prev_run = conn.execute(
        "SELECT run_id, rules_sha256, semantics_sha256 FROM rule_runs ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    rules_changed = bool(prev_run and prev_run["rules_sha256"] != rhash)

    existing = {
        (r["source"], r["source_id"]): dict(r)
        for r in conn.execute("SELECT * FROM standard_records")
    }
    used_fields = ir_used_fields(ir)
    ctx = RecordContext(conn, master, bindings, used_fields=used_fields)

    evaluated = reused = changed = new_records = pruned = lineage_only = 0
    sample_changes: list[dict] = []
    lineage_counts: dict[str, Counter] = {
        "direction": Counter(), "category": Counter(), "reference": Counter(), "flags": Counter()
    }
    month_counts: Counter = Counter()
    category_counts: Counter = Counter()
    flag_counts: Counter = Counter()
    review_records: list[str] = []
    seen_keys: set[tuple[str, str]] = set()
    pending_history: list[tuple] = []
    pending_rows: list[tuple] = []
    exported_rows: list[dict[str, str]] = []

    # Allocate run_id inside the transaction.
    with conn:
        cur = conn.execute(
            "INSERT INTO rule_runs (created_at, rules_file, rules_sha256, semantics_sha256, bindings_sha256, "
            "compiler_mode, cache_hit, llm_calls, rows_exported, evaluated, reused, changed, new_records, pruned, summary_json) "
            "VALUES (?,?,?,?,?,?,?,?,0,0,0,0,0,0,'{}')",
            (now, str(rules_path), rhash, sem_hash, bind_hash, ir["compiler"]["mode"],
             int(bool(telemetry.get("cache_hit"))), int(telemetry.get("llm_calls") or 0)),
        )
        run_id = int(cur.lastrowid)

        for key, facts, fhash in ctx.iter_base_facts():
            seen_keys.add(key)
            prev = existing.get(key)
            if (
                prev is not None
                and prev["semantics_sha256"] == sem_hash
                and prev["bindings_sha256"] == bind_hash
                and prev["facts_sha256"] == fhash
            ):
                reused += 1
                row = {c: prev[c] for c in STANDARD_COLUMNS}
                prov = json.loads(prev["provenance_json"])
                prov["rules_sha256"] = rhash
                prov["reused_from_run"] = prev["run_id"]
                if prev["rules_sha256"] != rhash or prev["run_id"] != run_id:
                    pending_rows.append((key, row, rhash, fhash, prov, run_id))
            else:
                evaluated += 1
                row, prov = evaluate_record(ir, key, facts, master, bindings)
                prov["facts_sha256"] = fhash
                prov["semantics_sha256"] = sem_hash
                prov["bindings_sha256"] = bind_hash
                prov["evaluated_run"] = run_id
                diffs: dict[str, Any] = {}
                if prev is None:
                    new_records += 1
                    kind = "added"
                    diffs = {c: {"before": None, "after": row[c]} for c in STANDARD_COLUMNS[2:] if row[c] != ""}
                else:
                    old_prov = json.loads(prev["provenance_json"])
                    for c in STANDARD_COLUMNS[2:]:
                        if prev[c] != row[c]:
                            diffs[c] = {
                                "before": prev[c], "after": row[c],
                                "before_rule": (old_prov.get("fields", {}).get(c) or {}).get("rule_id"),
                                "after_rule": (prov.get("fields", {}).get(c) or {}).get("rule_id"),
                            }
                    kind = "changed" if diffs else "lineage_updated"
                if prev is None or diffs or kind == "lineage_updated":
                    if kind == "changed":
                        changed += 1
                    elif kind == "lineage_updated":
                        lineage_only += 1
                    if kind in ("added", "changed", "lineage_updated"):
                        pending_history.append((
                            run_id, key[0], key[1], now,
                            (prev or {}).get("rules_sha256", ""), rhash, kind,
                            json.dumps(diffs or {"provenance_only": True}, ensure_ascii=False),
                        ))
                    if kind == "changed" and len(sample_changes) < 20:
                        detail = "; ".join(
                            f"{c}: {d['before']!r} → {d['after']!r} [{d['before_rule']} → {d['after_rule']}]"
                            for c, d in list(diffs.items())[:3]
                        )
                        sample_changes.append({"key": f"{key[0]}:{key[1]}", "detail": detail})
                pending_rows.append((key, row, rhash, fhash, prov, run_id))

            exported_rows.append(row)
            month_counts[row["txn_date"][:7]] += 1
            category_counts[row["category"]] += 1
            if row["flags"]:
                flag_counts.update(row["flags"].split(";"))
            pf = prov.get("fields", {})
            lineage_counts["direction"][pf.get("direction", {}).get("rule_id", "?")] += 1
            lineage_counts["category"][pf.get("category", {}).get("rule_id", "?")] += 1
            lineage_counts["reference"][pf.get("reference", {}).get("rule_id", "?")] += 1
            for fl, fprov in (pf.get("flags") or {}).items():
                lineage_counts["flags"][f"{fl} <- {fprov.get('rule_id', '?')}"] += 1
            if prov.get("notes"):
                review_records.append(f"{key[0]}:{key[1]}")

        # Prune records whose source row no longer exists in the current input pack.
        for key in sorted(set(existing) - seen_keys):
            pruned += 1
            old = existing[key]
            pending_history.append((
                run_id, key[0], key[1], now, old["rules_sha256"], rhash, "pruned",
                json.dumps({"before": {c: old[c] for c in STANDARD_COLUMNS}, "after": None}, ensure_ascii=False),
            ))
            conn.execute("DELETE FROM standard_records WHERE source=? AND source_id=?", key)

        conn.executemany(
            "INSERT INTO standard_records (source, source_id, rules_sha256, semantics_sha256, bindings_sha256, "
            "facts_sha256, txn_date, party_id, direction, amount, category, reference, flags, provenance_json, run_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source, source_id) DO UPDATE SET "
            "rules_sha256=excluded.rules_sha256, semantics_sha256=excluded.semantics_sha256, "
            "bindings_sha256=excluded.bindings_sha256, facts_sha256=excluded.facts_sha256, "
            "txn_date=excluded.txn_date, party_id=excluded.party_id, direction=excluded.direction, "
            "amount=excluded.amount, category=excluded.category, reference=excluded.reference, "
            "flags=excluded.flags, provenance_json=excluded.provenance_json, run_id=excluded.run_id",
            [
                (k[0], k[1], rh, sem_hash, bind_hash, fh, r["txn_date"], r["party_id"], r["direction"],
                 r["amount"], r["category"], r["reference"], r["flags"],
                 json.dumps(p, ensure_ascii=False, sort_keys=True), rid)
                for (k, r, rh, fh, p, rid) in pending_rows
            ],
        )
        conn.executemany(
            "INSERT INTO standard_record_history "
            "(run_id, source, source_id, created_at, prev_rules_sha256, new_rules_sha256, change_kind, changed_json) "
            "VALUES (?,?,?,?,?,?,?,?)",
            pending_history,
        )

        run_stats = {
            "run_id": run_id,
            "rows_exported": len(exported_rows),
            "evaluated": evaluated, "reused": reused, "pruned": pruned,
            "changed_vs_previous": changed, "lineage_only_changes": lineage_only,
            "new_records": new_records, "rules_changed": rules_changed,
            "sample_changes": sample_changes,
            "months": dict(sorted(month_counts.items())),
        }
        conn.execute(
            "UPDATE rule_runs SET rows_exported=?, evaluated=?, reused=?, changed=?, new_records=?, pruned=?, summary_json=? "
            "WHERE run_id=?",
            (len(exported_rows), evaluated, reused, changed, new_records, pruned,
             json.dumps(run_stats, ensure_ascii=False, sort_keys=True), run_id),
        )

    exported_rows.sort(key=sort_key_for_row)
    std_path = out / "standard_records.csv"
    with std_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=STANDARD_COLUMNS, lineterminator="\r\n")
        w.writeheader()
        w.writerows(exported_rows)

    export_problems = check_standard_records_file(std_path, len(exported_rows))
    # Blank categories caused by explicitly flagged party bindings are surfaced as review, not hidden.
    has_error_diag = sev_counts.get("error", 0) > 0
    hard_problems = [p for p in export_problems if "blank category" not in p]
    if has_error_diag or hard_problems:
        status = "needs_review" if not hard_problems else "error"
    elif sev_counts.get("review", 0) > 0 or review_records or export_problems:
        status = "ok_with_review_flags"
    else:
        status = "ok"

    run_stats["sample_changes"] = sample_changes[:10]
    (out / "rule_review.md").write_text(
        render_review_markdown(ir, bindings_list, run_stats), encoding="utf-8"
    )

    base.update({
        "status": status,
        "rules_sha256": rhash, "semantics_sha256": sem_hash, "bindings_sha256": bind_hash,
        "master_sha256": master.master_sha256,
        "rule_read_fields": sorted(f for f in used_fields if not f.startswith("_")),
        "compiler": ir.get("compiler"),
        "telemetry": telemetry,
        "diagnostics": diags,
        "diagnostic_counts": dict(sev_counts),
        "run": {k: v for k, v in run_stats.items()},
        "months": dict(sorted(month_counts.items())),
        "category_counts": dict(sorted(category_counts.items())),
        "flag_counts": dict(sorted(flag_counts.items())),
        "party_bindings": {
            "total": len(bindings_list),
            "bound": sum(1 for b in bindings_list if b.get("label")),
            "needs_review": [b["party_id"] for b in bindings_list if b.get("needs_review")],
            "by_method": dict(Counter(b.get("method", "") for b in bindings_list if b.get("label"))),
        },
        "rule_lineage": {k: dict(sorted(v.items())) for k, v in lineage_counts.items()},
        "records_with_notes": review_records[:25],
        "records_with_notes_count": len(review_records),
        "export_check": {"passed": not export_problems, "problems": export_problems[:20]},
        "artifacts": ["standard_records.csv", "compiled_rules.json", "rule_review.md"],
    })
    return base
