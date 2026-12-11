"""Step 1: load raw CSV/JSON files untouched, then parse/upsert into typed tables.

Re-running on the same (or extended) folder never duplicates keys: parties,
invoices, vouchers and bank_lines are upserted by their natural source IDs.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

from .common import (
    BANK_DATE_FORMATS,
    SAP_DATE_FORMATS,
    TALLY_DATE_FORMATS,
    DataError,
    json_rupees_to_paise,
    parse_date,
    rupees_to_paise,
)
from .db import clear_derived

SAP_FILE = "sap_invoices.csv"
TALLY_FILE = "tally_vouchers.csv"
BANK_FILE = "bank_statement.csv"
OPENING_FILE = "opening_balances.json"

SAP_COLUMNS = (
    "Posting Date", "Document No", "Document Type", "Customer/Vendor ID",
    "Customer/Vendor Name", "Reference", "Net Amount", "GST Amount", "Gross Amount", "Due Date",
)
TALLY_COLUMNS = ("Date", "Voucher Type", "Voucher No", "Party Ledger", "Narration", "Debit", "Credit")
BANK_COLUMNS = ("Txn Date", "Value Date", "Description", "Ref / Cheque No", "Debit", "Credit", "Balance", "Txn ID")
REQUIRED_COLUMNS = {"sap": SAP_COLUMNS, "tally": TALLY_COLUMNS, "bank": BANK_COLUMNS}
CANONICAL_FILES = {"sap": SAP_FILE, "tally": TALLY_FILE, "bank": BANK_FILE, "opening": OPENING_FILE}

# Never mistake outputs, answer keys or bonus artefacts for source exports.
NON_SOURCE_NAMES = {
    "matches.csv", "exceptions.csv", "open_items.csv", "brs.csv", "standard_records.csv",
    "mis_summary.json", "run_report.json",
}
NON_SOURCE_PREFIXES = ("answer_key", "bonus", "rules", "sample_output", "expected_")
OPENING_KEYS = ("tally_bank_ledger_opening_balance", "bank_statement_opening_balance")


def _decode_csv_bytes(raw_bytes: bytes, name: str) -> tuple[str, str]:
    try:
        return raw_bytes.decode("utf-8-sig"), "utf-8-sig"
    except UnicodeDecodeError:
        try:
            return raw_bytes.decode("cp1252"), "cp1252"
        except UnicodeDecodeError as exc:
            raise DataError(f"{name} is neither UTF-8 nor Windows-1252 text") from exc


def _csv_header(path: Path) -> list[str]:
    text, _ = _decode_csv_bytes(path.read_bytes(), path.name)
    for row in csv.reader(io.StringIO(text, newline="")):
        if row:
            return [(c or "").strip() for c in row]
    return []


def _is_non_source(path: Path) -> bool:
    low = path.name.lower()
    return low in NON_SOURCE_NAMES or low.startswith(NON_SOURCE_PREFIXES)


def discover_inputs(input_dir: str | Path) -> dict[str, Path]:
    """Resolve the 3 CSVs (+ optional opening JSON) in ``input_dir``.

    Canonical pack names win; otherwise top-level files are identified by their
    required column headers (never recursively, never answer keys / bonus files).
    Ambiguous matches fail loudly instead of guessing.
    """
    indir = Path(input_dir)
    if not indir.is_dir():
        raise FileNotFoundError(f"Input folder does not exist: {indir}")
    files = sorted(
        (p for p in indir.iterdir() if p.is_file() and not _is_non_source(p)),
        key=lambda p: p.name.lower(),
    )
    by_lower: dict[str, list[Path]] = {}
    for p in files:
        by_lower.setdefault(p.name.lower(), []).append(p)

    resolved: dict[str, Path] = {}
    claimed: set[Path] = set()
    for src in ("sap", "tally", "bank"):
        canon = CANONICAL_FILES[src]
        exact = by_lower.get(canon.lower(), [])
        if len(exact) > 1:
            raise DataError(f"Multiple files named like {canon}: {[p.name for p in exact]}")
        if exact:
            cand = exact[0]
            header = set(_csv_header(cand))
            missing = [c for c in REQUIRED_COLUMNS[src] if c not in header]
            if missing:
                raise DataError(f"{cand.name} is missing required {src} columns: {missing}")
            resolved[src] = cand
            claimed.add(cand)
            continue
        need = set(REQUIRED_COLUMNS[src])
        hits = [
            p for p in files
            if p.suffix.lower() == ".csv" and p not in claimed and need.issubset(set(_csv_header(p)))
        ]
        if not hits:
            raise FileNotFoundError(
                f"Missing {src} input in {indir}: expected {canon} or a CSV with columns {list(REQUIRED_COLUMNS[src])}"
            )
        if len(hits) > 1:
            raise DataError(
                f"Ambiguous {src} input in {indir}: {[p.name for p in hits]} all match {canon} columns; "
                f"rename the intended file to {canon}"
            )
        resolved[src] = hits[0]
        claimed.add(hits[0])

    opening_exact = by_lower.get(OPENING_FILE.lower(), [])
    if len(opening_exact) > 1:
        raise DataError(f"Multiple files named like {OPENING_FILE}: {[p.name for p in opening_exact]}")
    if opening_exact:
        resolved["opening"] = opening_exact[0]
    else:
        opening_hits = []
        for p in files:
            if p.suffix.lower() != ".json" or p in claimed:
                continue
            try:
                obj = json.loads(p.read_text(encoding="utf-8-sig"))
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(obj, dict) and all(k in obj for k in OPENING_KEYS):
                opening_hits.append(p)
        if len(opening_hits) > 1:
            raise DataError(f"Ambiguous opening-balance JSON files: {[p.name for p in opening_hits]}")
        if opening_hits:
            resolved["opening"] = opening_hits[0]
    return resolved


def _read_csv(path: Path, required: tuple[str, ...] | None = None) -> tuple[str, list[dict[str, str]], str]:
    raw_bytes = path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    text, encoding = _decode_csv_bytes(raw_bytes, path.name)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fields = [(c or "").strip() for c in (reader.fieldnames or [])]
    if not fields:
        raise DataError(f"Empty CSV (no header) in {path.name}")
    if len(set(fields)) != len(fields):
        raise DataError(f"Duplicate CSV column names in {path.name}: {fields}")
    if required is not None:
        missing = [c for c in required if c not in fields]
        if missing:
            raise DataError(f"{path.name} is missing required columns {missing}; got {fields}")
    rows = []
    for row in reader:
        if None in row:
            raise DataError(f"Extra CSV fields in {path.name} near line {reader.line_num}: {row[None]}")
        clean = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if any(clean.values()):
            rows.append(clean)
    return sha, rows, encoding


def _split_reference(ref: str) -> tuple[str, str]:
    """('SBC/897/26-27' -> ('SBC','897')); ('INV-2113' -> ('INV','2113')).

    Tolerates malformed references such as 'HEH-752' so one bad reference never
    drops an invoice; prefix/number are only hints, party_id + doc_no are keys.
    """
    m = re.fullmatch(r"([A-Za-z]{2,6})[/-](\d+)(?:/\d{2}-\d{2})?", ref.strip())
    if m:
        return m.group(1).upper(), m.group(2)
    parts = re.findall(r"[A-Za-z]+|\d+", ref)
    if parts:
        return parts[0].upper(), parts[1] if len(parts) > 1 else ""
    return ref.upper(), ""


def _store_raw(conn: sqlite3.Connection, source: str, start_row: int, rows: list[dict]) -> None:
    # Raw staging mirrors the current file; clean tables upsert by natural ID below.
    conn.execute("DELETE FROM raw_rows WHERE source = ?", (source,))
    conn.executemany(
        "INSERT OR REPLACE INTO raw_rows(source, source_row, record_id, raw_json) VALUES (?,?,?,?)",
        [
            (
                source,
                start_row + i,
                r.get("Document No") or r.get("Voucher No") or r.get("Txn ID") or "",
                json.dumps(r, ensure_ascii=False, sort_keys=True),
            )
            for i, r in enumerate(rows)
        ],
    )


def load_opening(input_dir: Path, path: Path | None = None) -> dict:
    if path is None:
        candidate = Path(input_dir) / OPENING_FILE
        if not candidate.exists():
            return {}
        path = candidate
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise DataError(f"Invalid JSON in {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise DataError(f"Expected a JSON object in {path.name}")
    missing = [k for k in OPENING_KEYS if k not in data]
    if missing:
        raise DataError(f"{path.name} is missing keys {missing}")
    return {
        "as_of": data.get("as_of", ""),
        "tally_paise": json_rupees_to_paise(data["tally_bank_ledger_opening_balance"], where=path.name),
        "bank_paise": json_rupees_to_paise(data["bank_statement_opening_balance"], where=path.name),
        "note": data.get("note", ""),
    }


def ingest_all(conn: sqlite3.Connection, input_dir: str | Path) -> dict:
    """Load all three CSVs in one transaction; return data-quality / ingest stats."""
    indir = Path(input_dir)
    paths = discover_inputs(indir)

    opening = load_opening(indir, paths.get("opening"))
    report = {
        "opening": opening,
        "resolved_files": {
            k: v.name for k, v in paths.items()
            if v.name.lower() != CANONICAL_FILES[k].lower() or k == "opening"
        },
        "sources": {},
    }

    with conn:  # single atomic transaction: all-or-nothing
        clear_derived(conn)
        _ingest_sap(conn, indir, report, opening, paths["sap"])
        _ingest_tally(conn, indir, report, paths["tally"])
        _ingest_bank(conn, indir, opening, report, paths["bank"])
        # Mirror semantics: if an existing DB previously held a longer pack, remove
        # rows absent from the current files; re-importing the same IDs is a no-op upsert.
        conn.execute("DELETE FROM bank_lines WHERE txn_id NOT IN (SELECT record_id FROM raw_rows WHERE source='bank')")
        conn.execute("DELETE FROM vouchers WHERE voucher_no NOT IN (SELECT record_id FROM raw_rows WHERE source='tally')")
        conn.execute("DELETE FROM invoices WHERE doc_no NOT IN (SELECT record_id FROM raw_rows WHERE source='sap')")
        # Clear stale party references BEFORE pruning vanished SAP parties (re-import into an existing DB).
        conn.execute("DELETE FROM party_aliases WHERE party_id IS NOT NULL AND party_id NOT IN (SELECT party_id FROM invoices)")
        conn.execute("UPDATE vouchers SET party_id = NULL WHERE party_id IS NOT NULL AND party_id NOT IN (SELECT party_id FROM invoices)")
        conn.execute("UPDATE bank_lines SET party_id = NULL WHERE party_id IS NOT NULL AND party_id NOT IN (SELECT party_id FROM invoices)")
        conn.execute("DELETE FROM parties WHERE party_id NOT IN (SELECT party_id FROM invoices)")
    return report


def _ingest_sap(conn: sqlite3.Connection, indir: Path, report: dict, opening: dict | None = None, path: Path | None = None) -> None:
    period_start = (opening or {}).get("as_of") or "2026-07-01"
    path = path or (indir / SAP_FILE)
    sha, rows, encoding = _read_csv(path, SAP_COLUMNS)
    fname = path.name
    _store_raw(conn, "sap", 1, rows)
    # Prune vanished bills first so a mirror re-import can reuse a reference under a replacement doc_no.
    conn.execute("DELETE FROM invoices WHERE doc_no NOT IN (SELECT record_id FROM raw_rows WHERE source='sap')")
    fmts = Counter()
    gross_diffs = []
    odd_refs = []
    seen_ids = set()
    seen_refs: dict[tuple[str, str], str] = {}

    for i, r in enumerate(rows, start=1):
        where = f"{fname} row {i} ({r.get('Document No')})"
        doc_no = r["Document No"]
        if not doc_no or doc_no in seen_ids:
            raise DataError(f"Duplicate or blank Document No at {where}")
        seen_ids.add(doc_no)
        ref_key = (r["Document Type"], r["Reference"])
        if r["Reference"] and ref_key in seen_refs and seen_refs[ref_key] != doc_no:
            raise DataError(
                f"Duplicate SAP {ref_key[0]} reference {ref_key[1]!r} across {seen_refs[ref_key]} and {doc_no} "
                f"at {where}; confirm duplicate bill vs credit/debit note"
            )
        seen_refs[ref_key] = doc_no
        pdate, pfmt = parse_date(r["Posting Date"], SAP_DATE_FORMATS, where)
        ddate, _ = parse_date(r["Due Date"], SAP_DATE_FORMATS, where)
        fmts[pfmt] += 1
        if r["Document Type"] not in ("Sales", "Purchase"):
            raise DataError(f"Unknown Document Type {r['Document Type']!r} at {where}")
        kind = "customer" if r["Document Type"] == "Sales" else "vendor"
        net = rupees_to_paise(r["Net Amount"], where=where)
        gst = rupees_to_paise(r["GST Amount"], where=where)
        gross = rupees_to_paise(r["Gross Amount"], where=where)
        if net <= 0 or gst < 0 or gross <= 0:
            raise DataError(f"Non-positive invoice amount at {where}")
        if net + gst != gross:
            gross_diffs.append({"doc_no": doc_no, "diff_paise": gross - (net + gst)})
        prefix, number = _split_reference(r["Reference"])
        if r["Document Type"] == "Purchase" and not re.fullmatch(r"[A-Z]{2,6}/\d{3,}/\d{2}-\d{2}", r["Reference"]):
            odd_refs.append({"doc_no": doc_no, "reference": r["Reference"]})

        conn.execute(
            """INSERT INTO parties(party_id, name, kind) VALUES (?,?,?)
               ON CONFLICT(party_id) DO UPDATE SET name=excluded.name, kind=excluded.kind""",
            (r["Customer/Vendor ID"], r["Customer/Vendor Name"], kind),
        )
        conn.execute(
            """INSERT INTO invoices(doc_no, posting_date, due_date, doc_type, party_id, reference,
                                    ref_prefix, ref_number, net_paise, gst_paise, gross_paise, source_row)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(doc_no) DO UPDATE SET
                 posting_date=excluded.posting_date, due_date=excluded.due_date,
                 doc_type=excluded.doc_type, party_id=excluded.party_id, reference=excluded.reference,
                 ref_prefix=excluded.ref_prefix, ref_number=excluded.ref_number,
                 net_paise=excluded.net_paise, gst_paise=excluded.gst_paise,
                 gross_paise=excluded.gross_paise, source_row=excluded.source_row""",
            (
                doc_no, pdate.isoformat(), ddate.isoformat(), r["Document Type"],
                r["Customer/Vendor ID"], r["Reference"], prefix, number,
                net, gst, gross, i,
            ),
        )

    notes = {
        "rows": len(rows),
        "by_type": dict(Counter(r["Document Type"] for r in rows)),
        "net_plus_gst_mismatches": gross_diffs,
        "nonstandard_references": odd_refs,
        "pre_period_invoices": sum(
            1 for r in rows if parse_date(r["Posting Date"], SAP_DATE_FORMATS)[0].isoformat() < period_start
        ),
    }
    _audit(conn, "sap", len(rows), sha, fmts, notes)
    notes["encoding"] = encoding
    report["sources"]["sap"] = {"file": fname, "rows": len(rows), "encoding": encoding, "date_formats": dict(fmts), **notes}


def _ingest_tally(conn: sqlite3.Connection, indir: Path, report: dict, path: Path | None = None) -> None:
    path = path or (indir / TALLY_FILE)
    sha, rows, encoding = _read_csv(path, TALLY_COLUMNS)
    fname = path.name
    _store_raw(conn, "tally", 1, rows)
    fmts = Counter()
    seen_ids = set()
    type_side_warnings = []

    for i, r in enumerate(rows, start=1):
        where = f"{fname} row {i} ({r.get('Voucher No')})"
        vno = r["Voucher No"]
        if not vno or vno in seen_ids:
            raise DataError(f"Duplicate or blank Voucher No at {where}")
        seen_ids.add(vno)
        tdate, tfmt = parse_date(r["Date"], TALLY_DATE_FORMATS, where)
        fmts[tfmt] += 1
        vtype = r["Voucher Type"]
        if vtype not in ("Receipt", "Payment", "Journal"):
            raise DataError(f"Unknown Voucher Type {vtype!r} at {where}")
        has_dr, has_cr = bool(r["Debit"]), bool(r["Credit"])
        if has_dr == has_cr:
            raise DataError(f"Voucher must have exactly one of Debit/Credit at {where}")
        direction = "in" if has_dr else "out"
        amt = rupees_to_paise(r["Debit"] if has_dr else r["Credit"], indian=True, where=where)
        if amt <= 0:
            raise DataError(f"Non-positive voucher amount at {where}")
        if (vtype == "Receipt" and direction != "in") or (vtype == "Payment" and direction != "out"):
            type_side_warnings.append(vno)
        narr = r["Narration"].lower()
        wrong_words = (
            (vtype == "Receipt" and ("payment to" in narr or "paid to" in narr))
            or (vtype == "Payment" and ("recd from" in narr or "received from" in narr))
        )
        # eff_direction: normally booked direction; flipped only when narration says the opposite.
        eff = direction
        if wrong_words:
            eff = "out" if direction == "in" else "in"
            type_side_warnings.append(vno)

        conn.execute(
            """INSERT INTO vouchers(voucher_no, txn_date, voucher_type, ledger, narration,
                                    direction, amount_paise, eff_direction, source_row)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(voucher_no) DO UPDATE SET
                 txn_date=excluded.txn_date, voucher_type=excluded.voucher_type,
                 ledger=excluded.ledger, narration=excluded.narration,
                 direction=excluded.direction, amount_paise=excluded.amount_paise,
                 eff_direction=excluded.eff_direction, source_row=excluded.source_row""",
            (vno, tdate.isoformat(), vtype, r["Party Ledger"], r["Narration"], direction, amt, eff, i),
        )

    notes = {
        "rows": len(rows),
        "by_type": dict(Counter(r["Voucher Type"] for r in rows)),
        "direction_or_type_warnings": sorted(set(type_side_warnings)),
    }
    _audit(conn, "tally", len(rows), sha, fmts, notes)
    notes["encoding"] = encoding
    report["sources"]["tally"] = {"file": fname, "rows": len(rows), "encoding": encoding, "date_formats": dict(fmts), **notes}


def _ingest_bank(conn: sqlite3.Connection, indir: Path, opening: dict, report: dict, path: Path | None = None) -> None:
    path = path or (indir / BANK_FILE)
    sha, rows, encoding = _read_csv(path, BANK_COLUMNS)
    fname = path.name
    _store_raw(conn, "bank", 1, rows)
    fmts = Counter()
    seen_ids = set()
    balance_breaks = []
    value_date_diffs = 0
    running = opening.get("bank_paise")
    if running is None and rows:
        first = rows[0]
        d0 = rupees_to_paise(first["Debit"], where=fname) if first["Debit"] else 0
        c0 = rupees_to_paise(first["Credit"], where=fname) if first["Credit"] else 0
        running = rupees_to_paise(first["Balance"], where=fname) - (c0 - d0)

    for i, r in enumerate(rows, start=1):
        where = f"{fname} row {i} ({r.get('Txn ID')})"
        tid = r["Txn ID"]
        if not tid or tid in seen_ids:
            raise DataError(f"Duplicate or blank Txn ID at {where}")
        seen_ids.add(tid)
        tdate, bfmt = parse_date(r["Txn Date"], BANK_DATE_FORMATS, where)
        vdate, _ = parse_date(r["Value Date"], BANK_DATE_FORMATS, where)
        fmts[bfmt] += 1
        if vdate != tdate:
            value_date_diffs += 1
        has_dr, has_cr = bool(r["Debit"]), bool(r["Credit"])
        if has_dr == has_cr:
            raise DataError(f"Bank line must have exactly one of Debit/Credit at {where}")
        direction = "out" if has_dr else "in"
        amt = rupees_to_paise(r["Debit"] if has_dr else r["Credit"], where=where)
        bal = rupees_to_paise(r["Balance"], where=where)
        if amt <= 0:
            raise DataError(f"Non-positive bank amount at {where}")
        signed = amt if direction == "in" else -amt
        if running is not None:
            if running + signed != bal:
                balance_breaks.append({"txn_id": tid, "expected_paise": running + signed, "actual_paise": bal})
            running = bal

        conn.execute(
            """INSERT INTO bank_lines(txn_id, seq_no, txn_date, value_date, description, ref_no,
                                      direction, amount_paise, balance_paise, source_row)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(txn_id) DO UPDATE SET
                 seq_no=excluded.seq_no, txn_date=excluded.txn_date, value_date=excluded.value_date,
                 description=excluded.description, ref_no=excluded.ref_no,
                 direction=excluded.direction, amount_paise=excluded.amount_paise,
                 balance_paise=excluded.balance_paise, source_row=excluded.source_row""",
            (tid, i, tdate.isoformat(), vdate.isoformat(), r["Description"], r["Ref / Cheque No"], direction, amt, bal, i),
        )

    ref_counts = Counter(r["Ref / Cheque No"] for r in rows if r["Ref / Cheque No"])
    repeated_refs = {k: c for k, c in ref_counts.items() if c > 1}
    fee_desc_re = re.compile(r"\b(?:RTGS|NEFT|IMPS)\s+CHGS\b|SMS ALERT CHGS", re.I)
    notes = {
        "rows": len(rows),
        "running_balance_breaks": balance_breaks,
        "value_date_differs_count": value_date_diffs,
        "blank_ref_lines": sum(1 for r in rows if not r["Ref / Cheque No"]),
        "distinct_nonblank_refs": len(ref_counts),
        "repeated_ref_values": len(repeated_refs),
        "rows_with_repeated_ref": sum(repeated_refs.values()),
        "repeat_ref_occurrences": sum(c - 1 for c in repeated_refs.values()),
        "fee_rows_repeating_parent_ref": sum(
            1 for r in rows if r["Ref / Cheque No"] in repeated_refs and fee_desc_re.search(r["Description"])
        ),
    }
    _audit(conn, "bank", len(rows), sha, fmts, notes)
    notes["encoding"] = encoding
    report["sources"]["bank"] = {"file": fname, "rows": len(rows), "encoding": encoding, "date_formats": dict(fmts), **notes}


def _audit(conn, source: str, count: int, sha: str, fmts: Counter, notes: dict) -> None:
    conn.execute(
        """INSERT INTO ingest_audit(source, row_count, sha256, date_formats, notes_json) VALUES (?,?,?,?,?)
           ON CONFLICT(source) DO UPDATE SET row_count=excluded.row_count, sha256=excluded.sha256,
             date_formats=excluded.date_formats, notes_json=excluded.notes_json""",
        (source, count, sha, json.dumps(dict(fmts), sort_keys=True), json.dumps(notes, sort_keys=True)),
    )
