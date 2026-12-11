"""SQLite schema: raw audit rows + typed finance tables + derived outputs.

All money columns end in _paise and hold INTEGER paise. Dates are YYYY-MM-DD text.
Primary keys and UNIQUE constraints make re-imports idempotent.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS raw_rows (
    source      TEXT NOT NULL CHECK (source IN ('sap','tally','bank')),
    source_row  INTEGER NOT NULL,              -- 1-based data row in the CSV
    record_id   TEXT NOT NULL,
    raw_json    TEXT NOT NULL,                 -- untouched CSV row for audit
    PRIMARY KEY (source, source_row)
);

CREATE TABLE IF NOT EXISTS parties (
    party_id        TEXT PRIMARY KEY,          -- SAP Customer/Vendor ID
    name            TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('customer','vendor')),
    tds_rate        TEXT,                      -- Decimal string e.g. '0.02'; NULL until learned
    tds_evidence    TEXT NOT NULL DEFAULT ''   -- why this rate was chosen
);

CREATE TABLE IF NOT EXISTS party_aliases (
    source      TEXT NOT NULL CHECK (source IN ('sap','tally','bank')),
    alias       TEXT NOT NULL,
    party_id    TEXT REFERENCES parties(party_id), -- NULL for non-SAP book categories
    category    TEXT NOT NULL DEFAULT 'party',     -- party | salaries | gst | tds | pf_esi | rent | loan_emi | bank_charges | interest
    rule        TEXT NOT NULL,
    PRIMARY KEY (source, alias)
);

CREATE TABLE IF NOT EXISTS invoices (
    doc_no          TEXT PRIMARY KEY,
    posting_date    TEXT NOT NULL,
    due_date        TEXT NOT NULL,
    doc_type        TEXT NOT NULL CHECK (doc_type IN ('Sales','Purchase')),
    party_id        TEXT NOT NULL REFERENCES parties(party_id),
    reference       TEXT NOT NULL,
    ref_prefix      TEXT NOT NULL,
    ref_number      TEXT NOT NULL,
    net_paise       INTEGER NOT NULL CHECK (net_paise > 0),
    gst_paise       INTEGER NOT NULL CHECK (gst_paise >= 0),
    gross_paise     INTEGER NOT NULL CHECK (gross_paise > 0),
    source_row      INTEGER NOT NULL,
    UNIQUE (doc_type, reference)
);
CREATE INDEX IF NOT EXISTS idx_inv_party_posting ON invoices(party_id, posting_date);
CREATE INDEX IF NOT EXISTS idx_inv_posting_type  ON invoices(posting_date, doc_type);
CREATE INDEX IF NOT EXISTS idx_inv_refnum        ON invoices(party_id, ref_number);

CREATE TABLE IF NOT EXISTS vouchers (
    voucher_no      TEXT PRIMARY KEY,
    txn_date        TEXT NOT NULL,
    voucher_type    TEXT NOT NULL CHECK (voucher_type IN ('Receipt','Payment','Journal')),
    ledger          TEXT NOT NULL,
    narration       TEXT NOT NULL,
    direction       TEXT NOT NULL CHECK (direction IN ('in','out')), -- as booked: Dr=in, Cr=out
    amount_paise    INTEGER NOT NULL CHECK (amount_paise > 0),
    party_id        TEXT REFERENCES parties(party_id),
    category        TEXT NOT NULL DEFAULT 'party',
    eff_direction   TEXT CHECK (eff_direction IN ('in','out')),      -- economic direction (flags wrong-side)
    source_row      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vou_date        ON vouchers(txn_date);
CREATE INDEX IF NOT EXISTS idx_vou_party_date  ON vouchers(party_id, txn_date);
CREATE INDEX IF NOT EXISTS idx_vou_dir_amt     ON vouchers(direction, amount_paise);
CREATE INDEX IF NOT EXISTS idx_vou_cat_date    ON vouchers(category, txn_date);

CREATE TABLE IF NOT EXISTS bank_lines (
    txn_id          TEXT PRIMARY KEY,
    seq_no          INTEGER NOT NULL UNIQUE,   -- statement order; running balance follows this
    txn_date        TEXT NOT NULL,
    value_date      TEXT NOT NULL,
    description     TEXT NOT NULL,
    ref_no          TEXT NOT NULL,
    direction       TEXT NOT NULL CHECK (direction IN ('in','out')), -- Cr=in, Dr=out
    amount_paise    INTEGER NOT NULL CHECK (amount_paise > 0),
    balance_paise   INTEGER NOT NULL,
    party_id        TEXT REFERENCES parties(party_id),
    category        TEXT NOT NULL DEFAULT 'party',
    source_row      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_date      ON bank_lines(txn_date, seq_no);
CREATE INDEX IF NOT EXISTS idx_bank_dir_amt   ON bank_lines(direction, amount_paise);
CREATE INDEX IF NOT EXISTS idx_bank_party_dt  ON bank_lines(party_id, txn_date);
CREATE INDEX IF NOT EXISTS idx_bank_ref       ON bank_lines(ref_no);

CREATE TABLE IF NOT EXISTS duplicate_vouchers (
    voucher_no  TEXT PRIMARY KEY REFERENCES vouchers(voucher_no), -- later copy
    kept_no     TEXT NOT NULL REFERENCES vouchers(voucher_no),    -- earlier original
    reason      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dup_kept ON duplicate_vouchers(kept_no);

CREATE TABLE IF NOT EXISTS links (
    left_source   TEXT NOT NULL CHECK (left_source IN ('sap','tally')),
    left_id       TEXT NOT NULL,
    right_source  TEXT NOT NULL CHECK (right_source IN ('tally','bank')),
    right_id      TEXT NOT NULL,
    match_type    TEXT NOT NULL CHECK (match_type IN ('exact','fuzzy','review')),
    confidence    REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    rule          TEXT NOT NULL,               -- machine-readable pass name
    reason        TEXT NOT NULL,               -- human-readable explanation
    PRIMARY KEY (left_source, left_id, right_source, right_id),
    CHECK ((left_source = 'sap' AND right_source = 'tally')
        OR (left_source = 'tally' AND right_source = 'bank'))
);
CREATE INDEX IF NOT EXISTS idx_links_right ON links(right_source, right_id);

CREATE TABLE IF NOT EXISTS match_groups (
    match_id     TEXT NOT NULL,
    left_source  TEXT NOT NULL,
    left_id      TEXT NOT NULL,
    right_source TEXT NOT NULL,
    right_id     TEXT NOT NULL,
    PRIMARY KEY (left_source, left_id, right_source, right_id)
);

-- Rupees/paise of a voucher applied to one invoice (part and combined payments).
CREATE TABLE IF NOT EXISTS allocations (
    doc_no       TEXT NOT NULL REFERENCES invoices(doc_no),
    voucher_no   TEXT NOT NULL REFERENCES vouchers(voucher_no),
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    confirmed    INTEGER NOT NULL DEFAULT 1,   -- 0 for 'review' links
    PRIMARY KEY (doc_no, voucher_no)
);
CREATE INDEX IF NOT EXISTS idx_alloc_voucher ON allocations(voucher_no);

CREATE TABLE IF NOT EXISTS finding_notes (
    source      TEXT NOT NULL CHECK (source IN ('sap','tally','bank')),
    record_id   TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('amount_mismatch','needs_review')),
    note        TEXT NOT NULL,
    PRIMARY KEY (source, record_id, kind)
);

CREATE TABLE IF NOT EXISTS exceptions (
    source         TEXT NOT NULL CHECK (source IN ('sap','tally','bank')),
    record_id      TEXT NOT NULL,
    exception_type TEXT NOT NULL CHECK (exception_type IN ('unmatched','duplicate','amount_mismatch','needs_review')),
    priority       INTEGER NOT NULL,           -- lower = more specific; enforces one row per record
    rule           TEXT NOT NULL,
    note           TEXT NOT NULL,
    PRIMARY KEY (source, record_id)
);

CREATE TABLE IF NOT EXISTS mis_monthly (
    month                           TEXT PRIMARY KEY,
    revenue_paise                   INTEGER NOT NULL,
    expenses_paise                  INTEGER NOT NULL,
    net_cash_flow_paise             INTEGER NOT NULL,
    closing_bank_balance_paise      INTEGER NOT NULL,
    receivables_outstanding_paise   INTEGER NOT NULL,
    payables_outstanding_paise      INTEGER NOT NULL,
    top_5_vendors_json              TEXT NOT NULL,
    unreconciled_count              INTEGER NOT NULL,
    unreconciled_amount_paise       INTEGER NOT NULL,
    book_closing_paise              INTEGER NOT NULL,
    brs_json                        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_audit (
    source       TEXT PRIMARY KEY,
    row_count    INTEGER NOT NULL,
    sha256       TEXT NOT NULL,
    date_formats TEXT NOT NULL,
    notes_json   TEXT NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.executescript(SCHEMA)
    return conn


def clear_derived(conn: sqlite3.Connection) -> None:
    """Derived tables are rebuilt deterministically from clean source tables each run."""
    for table in ("match_groups", "allocations", "links", "exceptions", "mis_monthly", "duplicate_vouchers", "finding_notes"):
        conn.execute(f"DELETE FROM {table}")
