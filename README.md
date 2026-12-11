# Mini MIS Dashboard — SAP ↔ Tally ↔ Bank

One-command month-end reconciliation and CFO MIS for an Indian construction company, built from three exports: **SAP invoices**, **Tally bank-book vouchers**, and the **bank statement**. Includes core reconciliation/MIS **and** the optional **natural-language rule engine** (`--rules`).

- **Runtime:** Python **3.10+ standard library only** + SQLite (`WAL`). No `pip install`, no server, no network or API key for core runs.
- **What one run produces:** `matches.csv`, `exceptions.csv`, `mis_summary.json`, a line-by-line book→bank bridge (`brs.csv`), `run_report.json`, `open_items.csv`, and a self-contained offline **`dashboard.html`** that reads the exported files back from disk.

## Start here (2 minutes)

1. **Open the dashboard:** [`output/dashboard.html`](output/dashboard.html) — month selector, accrual-vs-cash trend, working capital, top vendors, BRS, AR/AP ageing, actionable exceptions, and SAP→Tally→Bank trace.
2. **Run it:** `./run --input <data-folder> --output <out>` (Windows: `run.cmd --input <data-folder> --output <out>`).
3. **Read the one-page scaling note:** [`docs/db_and_scaling.md`](docs/db_and_scaling.md).

### Results on the visible pack (Jul–Sep 2026) — and what each proves

| Check | Result | What it proves |
|---|---|---|
| July reference comparison (`tests/score_july.py`) | Links F1 **1.0000** (591/591 pairs: 260 SAP–Tally + 331 Tally–Bank), exceptions F1 **1.0000** (5/5), all **9/9** MIS figures exact (max abs diff **₹0.00**) | **Calibration** against the visible July reference |
| Bonus July sample (`tests/score_bonus.py`) | **874 / 874 rows · 7,866 / 7,866 cells** exact; July slice **byte-identical** (63,728 B); 33/33 vendor bindings | **Sample parity** on the supplied rules sample (2,945 total rows exported) |
| Standalone raw-CSV verifier (`tests/verify_independent.py`) | **30 / 30 PASS** (imports nothing from `mis/`) | Independent recomputation from raw CSVs + `Decimal` |
| 11 runtime gates + BRS | **11 / 11 pass**; unexplained BRS difference **₹0.00** in Jul, Aug, Sep | **Self-consistency** (complete, exactly-once bridge, SQL-vs-Python parity, export read-back) — not external ground truth |
| Unit & edge-case suite | **51 tests** (`46 run + 5 auto-skip` without `data/`) | Core and rule-engine logic, export-first error handling, re-import, row shuffle and Windows pipe encoding |
| Row-order invariance | **6 / 6 SAP+Tally shuffle seeds** byte-identical on all 3 required output files | Tie-breaks depend on natural IDs, not CSV order |

October data and unseen rules have not been run here.

### What the numbers show (Jul–Sep)

Profitable months on paper still consumed cash: July accrual margin was **₹93.06 L (18.8%)** while net bank cash flow was **−₹1.96 Cr**; September accrual profit was **₹1.33 Cr (26.1%)** while net cash flow was **−₹1.93 L**. From August to September, **AR rose ₹75.72 L while revenue fell ₹67.24 L**, and **61–90d AR grew ₹32.81 L** (**₹3.57 L** now 90+ days). Collections and ageing follow-up are the main priorities, alongside reversing four duplicate payments and correcting the reversed `RCT-0497` entry.

| Month | Revenue (net, ex-GST) | Expenses (net, ex-GST) | Net cash flow (bank) | Bank close | Tally book close | AR open (incl. GST) | AP open (incl. GST) | Unrec. bank: in-month / cumulative | Book→bank timing at cut-off |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| 2026-07 | 4,96,32,299.00 | 4,03,26,028.86 | −1,96,04,077.61 | 1,68,45,922.39 | 1,74,68,697.68 | 10,00,53,528.96 | 4,56,43,027.69 | 1 / ₹590.00 · 1 / ₹590.00 | 0 `unmatched`; `PMT-1988` & `RCT-0458` clear in Aug |
| 2026-08 | 5,75,58,782.00 | 3,89,58,815.11 | +1,32,69,649.77 | 3,01,15,572.16 | 2,96,96,226.43 | 10,62,82,003.18 | 4,68,67,001.79 | 1 / ₹118.00 · 2 / ₹708.00 | 0 `unmatched`; `PMT-2174` & `PMT-2180` clear in Sep |
| 2026-09 | 5,08,34,332.00 | 3,75,54,633.21 | −1,93,064.76 | 2,99,22,507.40 | 3,00,99,263.64 | 11,38,54,278.02 | 4,49,12,247.30 | 0 / ₹0.00 · 2 / ₹708.00 | 4 `unmatched` in clearing (`PMT-2383/2399/2401`, `RCT-0578`: ₹9,46,811.00) |

Across Jul–Sep: **1,179 SAP + 785 Tally + 981 bank rows** loaded with no silent drops → **1,830 links** (827 SAP–Tally, 1,003 Tally–Bank) → **17 exceptions** (6 `unmatched`, 4 `duplicate`, 6 `amount_mismatch`, 1 `needs_review`).

---

## How to run

```bash
# macOS / Linux — core deliverables
./run --input <data-folder> --output <out>

# Core + natural-language rules
./run --input <data-folder> --output <out> --rules <rules.md>

# Windows PowerShell / cmd equivalents
# run.cmd --input <data-folder> --output <out>
# py -3 run --input <data-folder> --output <out> --rules <rules.md>
```

`run` checks for Python ≥ 3.10 before importing project modules and keeps legacy Windows console/pipe output from crashing on `₹`; `run.cmd` uses `py -3` (falling back to `python`) with UTF-8 defaults. Core runs take ~1 s on the pack; cold bonus runs take ~1.5–6 s offline (plus one compile call if an LLM key is configured).

**Input folder:** `sap_invoices.csv`, `tally_vouchers.csv`, `bank_statement.csv`, and `opening_balances.json`. No paths are hard-coded: if a CSV is renamed, top-level files are matched by required headers (reference-key, bonus and generated output files and subfolders are ignored; >1 candidate raises `DataError`). If `opening_balances.json` is absent, opening bank balance is inferred from the first statement row (`Balance − Credit + Debit`). `.gitattributes` keeps `run`/`*.py` LF and `*.cmd` CRLF across checkouts.

| Optional flag | Effect |
|---|---|
| `--strict` | Exit **1** on any failed core gate or rule error/contradiction, after outputs and `run_report.json` are saved. Default exits **0** when outputs are produced and prints warnings to stderr |
| `--db <path>` | Override `<out>/mis.db` |
| `--rules <rules.md>` | Compile & apply standardisation rules; all core outputs stay byte-identical |
| `--rules-compiler {auto,offline,llm}` | `auto` (default): cached IR → configured LLM provider(s) → redacted offline fallback; `offline`: stdlib structured-Markdown compiler (0 network calls); `llm`: require a live key |
| `--compile-rules-only` | Write `compiled_rules.json` + `rule_review.md` for human sign-off without applying |
| `--rules-ir <compiled_rules.json>` | Apply a reviewed IR with **0 LLM calls** |
| `--explain-standard <source>:<id>` | Print a standard record and the exact rule behind each field (e.g. `bank:T26070300014`) |

### Files written to `<out>/`

| File | Committed? | Purpose |
|---|:---:|---|
| `matches.csv` | Yes | **Required output:** `match_id,left_source,left_id,right_source,right_id,match_type,confidence,reason` (`exact` / `fuzzy` / `review`) |
| `exceptions.csv` | Yes | **Required output:** `source,record_id,exception_type,note` — at most one most-specific exception per record |
| `mis_summary.json` | Yes | **Required output:** the 9 required fields per `YYYY-MM` |
| `dashboard.html` | Yes | Offline CFO dashboard (inline CSS/SVG/JS; works over `file://`; amber banner + real BRS diff if any gate fails) |
| `brs.csv` | Yes | Monthly raw-Tally book → bank bridge, grouped and line by line |
| `run_report.json` | Yes | File hashes/encodings, counts, pass/rule telemetry, subset-pool cap counters, gate results, `bonus_rules` summary |
| `open_items.csv` | No (regenerated) | Every open AR/AP bill at each month end, age bucket, overdue flag, cash allocated so far |
| `standard_records.csv`, `compiled_rules.json`, `rule_review.md` | No (regenerated by `--rules`) | Bonus output (exact 9 headers, one row per record), inspectable IR v1.0, human review sheet with bindings & diagnostics |
| `mis.db` | No (regenerated) | SQLite database (raw audit + typed + derived tables; bonus tables only when `--rules` is used) |

**Confidentiality & committed `output/`:** raw CSVs, `opening_balances.json`, the assignment document, July reference files, bonus sample/expected files, and secrets are **never** committed (`data/` is git-ignored). Committed `output/` is the plain core run (`./run --input data --output output`). `dashboard.html` embeds the exported MIS/links/exceptions, BRS/ageing summaries, top open items, and compact trace display records (IDs, dates, resolved party/ledger/category, amounts, SAP/bill or bank refs) — not raw per-row bank running balances or full bank/Tally narrations. Bonus artifacts and `open_items.csv` regenerate on demand without redistributing sample-rule text or July bonus-key rows.

---

## How it works

| Stage | Module | Rule & why |
|---|---|---|
| 1. Raw-first typed ingest | `ingest.py`, `common.py`, `db.py` | Verbatim `raw_rows` + file SHA-256 (`ingest_audit`); RFC-4180 CSV parsing (`UTF-8`/`BOM`, audited `cp1252` fallback); shape-guarded per-source dates → ISO (never DD/MM guessing); amounts → **integer paise**; natural-key transactional upsert + prune (safe re-import into the same DB); 981-line running-balance check |
| 2. Parties & TDS | `parties.py` | 8 non-SAP flow patterns (`bank_charges`, `interest`, `salaries`, `gst`, `tds`, `pf_esi`, `rent`, `loan_emi`) classify **before** party names; Tally/bank names resolve to SAP `party_id` via distinctive tokens, initialisms, compact prefixes and **runtime-learned** SAP bill prefixes (34 unique prefixes on this pack; none hard-coded). TDS votes only on unambiguous referenced vouchers where **exactly one** candidate rate (0 / 0.1 / 1 / 2 / 5 / 10%) fits within ₹1; per-bill TDS = `round_half_even(Net × rate)` to **whole rupees** (`Decimal("1E+2")`) |
| 3. Ordered matching | `reconcile.py` | Surest-first passes over still-free records (table below); every link stores its rule, confidence and reason; connected SAP–Tally–Bank trails share one `match_id` (comparison is pair-based) |
| 4. Exceptions | `exceptions.py` | Precedence `duplicate > amount_mismatch > needs_review > unmatched`; ≤1 per record; **unpaid SAP bills are not exceptions**; notes state rupee impact and action |
| 5. MIS & BRS | `mis.py` | All 9 fields computed in paise; raw Tally books are never edited; BRS nets each Tally↔Bank connected component once (`Σ signed bank ≤ end − Σ signed book ≤ end`) with duplicates reversed separately, so 1:N Journals are never double-counted |
| 6. Gates & export | `checks.py`, `export.py`, `dashboard.py` | Export first, then 10 DB gates + export read-back gate, recorded per gate in `run_report.json` and the dashboard banner. Separate SQL recomputation checks revenue, expenses, NCF, AR and AP to the paise |

### Matching passes in execution order

| Order | Pass | Accepts | Declines / flags |
|---:|---|---|---|
| 0 | Pre-dedup | Identical later same-party/amount/ref copies within 7d when copies outnumber bank support → keep earliest `(txn_date, voucher_no)` | Later copy → `duplicate`; excluded from links & settlement |
| 1 | **B1** cheque | Same cheque no + amount + party + direction in window | Non-unique → later passes |
| 2 | **B2** exact Tally↔Bank | Same party/internal category, direction & exact paise; **mutual unique closest** in window: electronic **`bank − book ∈ [−4, +3]`d**, cheque **`[−1, +7]`d** (`exact`, 1.0) | Equal-distance ties skipped (protects recurring rent/EMI amounts) |
| 3 | **D1–D5** SAP↔Tally | **D1** full bill refs (incl. part & small amount-typo); **D2** unique single open bill at net-of-TDS; **D3** unique 2–4 bill subset sum (ascending prune, pool ≤18, ≤2 solutions); **D4** first part-payment leg; **D5** unique tiny typo. Wrong FY (`/25-26`) or transposed digits fall back to party+amount | Multiple equal fits → `review`; unknown TDS rate → unique candidate fit for ST link, bill stays conservatively open at gross until learned |
| 4 | **B3** groups | Unique 2–4 vouchers ↔ one bank line (or split), same bounded subset-sum | ≥2 solutions → declined |
| 5 | Dup backstop → **B4** mismatch | Unique same-party in-window gap `0 < abs(diff) ≤ ₹100` (single or group) → `fuzzy` (0.8) | `amount_mismatch` on Tally voucher (last voucher of a group); residual carried in BRS |
| 6 | **B5** wrong side | Narration contradicts Dr/Cr (`eff_direction`) + unique opposite-bank-side same amount → **`review`** (0.5) | `needs_review` with `2 × amount` book-impact note (`RCT-0497`) |
| 7 | **C1 / C2** Journals → final SAP pass | Monthly bank-charge bundle and FD-interest Journals link to each covered bank line (`fuzzy`, 0.8) | Charges beyond the booked bundle conservatively stay `unmatched` |

All SAP/Tally tie-breaks (duplicate survivor, mismatch carrier, candidate order, export order, `match_id` numbering) use natural IDs; bank `seq_no` is used only for statement running balance. Subset-pool telemetry on Jul–Sep: `subset_calls=298`, `subset_max_eligible=18`, `subset_pool_capped=0`.

Issue-by-issue data evidence: [`docs/cleaning_decisions.md`](docs/cleaning_decisions.md) · Schema & indexes: [`docs/db_and_scaling.md`](docs/db_and_scaling.md).

---

## Optional rule engine (`--rules`)

`--rules <rules.md>` adds standardisation without touching core outputs. Rule modules contain **no** sample-specific category labels, amount thresholds, flag names, vendor prefixes or fiscal years.

1. **Compile once → typed JSON IR v1.0 (`rules_llm.py` / `rules_offline.py` → `rules_ir.py`).** Closed AST over whitelisted paise/ISO/enum fields; `exec` is not used. `compiled_rules.json` + `rule_review.md` expose every clause and quote; `--compile-rules-only` supports review and `--rules-ir` replays with zero model calls.
2. **Models at rule and master level, not per row.** `auto` reads keys from env only (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` / `GOOGLE_API_KEY` / `GOOGLE_GENAI_API_KEY`, `OPENROUTER_API_KEY`, `AZURE_OPENAI_API_KEY`, or generic `LLM_API_KEY` / `ZENALYST_LLM_API_KEY`). Default models: `gpt-4.1-mini` (OpenAI / Azure), `claude-sonnet-4-5` (Anthropic), `gemini-2.5-flash` (Gemini), `openai/gpt-4.1-mini` (OpenRouter); override provider, model or endpoint with `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL` (or `ZENALYST_LLM_*` / `<PROVIDER>_MODEL`) if a default model is retired. Compiler checks `(rules_sha256, prompt_version, compiler_key, master_sha256)` cache first, retries with `Retry-After`, runs ≤2 schema-repair turns, fails over across configured providers, redacts secrets, and falls back to `offline-structured` if all providers fail.
3. **Master-level party binding (`rules_bind.py`).** Concept + light singularisation (`steels→steel`) + goods/contracting/hire head-noun disambiguation; unique-margin acceptance; non-lexical or unresolved parties go to **one batched master call** or stay unbound `needs_review` when the margin is too small. Sample: **33/33 vendors exact**.
4. **Contradiction lint & export policy (`analyze_ir`).** Catches same-condition category clashes, opposite directions, conflicting flag thresholds, duplicate-definition taxonomy labels (`contradictory_taxonomy_labels`) and uncompiled clauses. When IR is structurally valid, **every row is still exported**: contested parties stay blank + `needs_review`, `bonus_rules.status="needs_review"`, default exits **0**, `--strict` exits **1** after saving. Missing rules file or explicit `llm` transport failure preserves all core outputs (`status="error"`, default **0** / `--strict` **1**).
5. **SAP-grounded references (`rules_context.py`).** Standardises only refs **mentioned in record text**: full `PREFIX/NUM/FY` spans are validated whole and masked first (an explicit wrong-FY bill span stays blank + `no_reference`), then prefixed short forms/continuation lists and unambiguous same-party bare numbers (truncated supplier text ending in a bill number grounds to that party's canonical SAP ref). Classified `internal_kind` beats incidental words (bank-fee text containing `GST` stays `bank_charges`).
6. **Incremental reuse & lineage (`rules_engine.py`).** Upsert/prune by `(source, source_id)`; reuse requires matching `(semantics_sha256, bindings_sha256, facts_sha256)` over the IR's read set + party bill-index hash. Month append == fresh run byte-for-byte; warm re-run reuses 2,945/2,945 rows. `standard_record_history` + `provenance_json` + `--explain-standard` show before→after values and per-field rule IDs.

**Tested scope:** sample parity (874/874 July rows), warm-cache reuse (2,945/2,945 rows, unchanged CSV SHA-256) and author-written rule edits checked against raw CSV counts (category relabel on 1,076/1,076 rows; ≥₹5L amount flag on 570 raw rows; ≥₹2L outgoing-cheque flag on 22 raw rows) passed with both the offline compiler and live `gemini-2.5-flash` (`tests/live_llm_smoke.py`, 1 compile call, 0 repairs). Contradiction runs were checked by offline dry-run, direct CLI tests and mocked provider tests: all 2,945 rows are written, default exits **0** and `--strict` exits **1**; live Gemini contradiction retries returned transient `503` errors. Other providers, multi-provider failover and non-lexical batch binding are covered by mock tests. In `auto`, transport errors are redacted and fall back to the offline compiler with core outputs intact.

Design, alternatives and discussion notes: [`docs/bonus_rule_engine.md`](docs/bonus_rule_engine.md).

---

## Decisions & assumptions

1. **`unreconciled_count` / `unreconciled_amount`:** unlinked bank lines can be read either as lines dated within the month or as all unlinked lines as at month end (like AR/AP stocks); the data-pack README fixes only `unreconciled_amount = Σ abs(amount)`. Chosen and documented: `mis_summary.json` reports **in-month** unlinked bank lines; the KPI card and BRS show **cumulative as at month end** beside it, and the KPI also lists **book vouchers in clearing** so Sep `₹0.00` bank-side is not confused with the four late-Sep Tally cut-off items. Switching is a one-predicate change (`mis/mis.py:125`), with gate-10 SQL and tests updated to match.
2. **AR / AP are gross (incl. GST); P&L is net (ex-GST).** Open bills count at **full gross** until confirmed, non-duplicate, same-side Tally allocations dated `≤ month end` cover `Gross − half_even(Net × rate)` within **₹1** (part-paid detail is in `open_items.csv`). Cut-off follows **Tally voucher date** per pack convention (counterfactual in `docs/independent_verification.md`).
3. **Month membership:** SAP↔Tally counts in the Tally voucher month; Tally↔Bank counts if voucher **or** bank line is in month; Journals link to each covered bank line.
4. **Raw books stay untouched:** `RCT-0497` stays as booked with a `review` link + `needs_review` and an explicit **−₹1,76,042.22** BRS item; late-Sep un-cleared vouchers are `unmatched` (in clearing) and resolve automatically when October bank rows arrive; top-vendor ties break by SAP name; ageing runs from posting date to month end (`overdue = due_date < month_end`).
5. **Pack document numbers:** `sap_invoices.csv`, the data-pack README and the July reference use **`9000045129`** (`INV-2113`) and **`5100078276`** (`SBC/897/26-27`); outputs follow the data pack and July reference.
6. **Invalid input vs derived-check failures:** structurally invalid source files (missing or renamed required column, blank or duplicate natural ID, ambiguous input CSV, unparseable date/amount, both or neither Dr–Cr, non-positive amounts / credit notes, or two SAP docs sharing `(doc_type, reference)`, reported with both doc numbers) stop before export with `RUN FAILED: …` / `DataError` rather than dropping or overwriting rows. Once rows are valid, gate failures and rule errors/contradictions keep all exported outputs: default exits **0** with warnings, `--strict` exits **1** after saving.

---

## Limitations & production next steps

- **Hidden month & rule scope:** windows (`[−4,+3]`d elec, `[−1,+7]`d cheque), ₹100 cap and group ≤4 / pool ≤18 are calibrated on observed cross-month construction flows; out-of-profile items stay unmatched rather than forced. October rows and unseen rules/reference outputs are unverified here.
- **TDS over time:** one unanimous majority rate per party fits this pack (0 split votes across 51 parties). A mid-year section/threshold change (e.g. ₹50 L FY purchase threshold) is not modelled by a static rate; the production change is an effective-dated `(party, section, valid_from, valid_to)` table with FY-cumulative threshold tracking.
- **Party & ledger coverage:** brand-new alias spellings or internal-ledger wordings outside the 8 families stay `unresolved`/`unmatched` rather than guessed; credit notes are rejected with `DataError` pending an explicit sign/reversal model.
- **Bonus expressiveness:** free-form prose beyond numbered/bulleted Markdown needs a working LLM key; static lint catches identical-condition and numeric-threshold contradictions rather than arbitrary regex satisfiability; rules requiring fields outside `ALLOWED_FIELDS` or wholly semantic refs with no shared digits/prefix need IR extension / explicit regex.
- **Scale:** current matcher loads one client's tables into Python dataclasses (fine at 2,945 rows; ~1 GB+ at 10L rows/client-month) and SQLite is single-writer. The 50-client × 10L/month design moves to client-scoped, monthly partitioned PostgreSQL with SQL blocking, cross-month open-item carry-forward, dirty-month cascades and published run snapshots ([`docs/db_and_scaling.md`](docs/db_and_scaling.md)).

---

## Repository map & verification

```text
run, run.cmd                 # entrypoints (POSIX 100755 / Windows; >=3.10 guard, cp1252-safe stdio)
mis/                         # core: ingest, common, db, parties, reconcile, exceptions, mis, checks, export, dashboard, cli
                             # bonus (--rules): rules_ir, rules_bind, rules_context, rules_offline, rules_llm, rules_engine
output/                      # committed plain-core Jul–Sep deliverables + brs.csv + run_report.json + dashboard.html
docs/db_and_scaling.md       # <=1-page schema, index & 50-client x 10L/month scaling note
docs/cleaning_decisions.md   # data profile + 20-issue handling table + pack/reference cross-checks
docs/bonus_rule_engine.md    # IR design, alternatives considered, design Q&A, live/mock test scope
docs/independent_verification.md # ground-truth vs self-consistency, raw recomputations, edge cases & probes
tests/                       # 51 unittests + verify_independent.py + score_july.py + score_bonus.py + live_llm_smoke.py
requirements.txt             # no third-party runtime dependencies (stdlib only)
```

```bash
# Unit & synthetic edge cases: 51 tests with data/; 46 run + 5 skip without data/
python3 -m unittest discover -s tests -p "test_*.py" -v        # Windows: py -3 -m unittest discover -s tests -p "test_*.py"

# Strict end-to-end run (core gates + bonus)
./run --input data --output /tmp/mis_check --rules data/bonus/rules_sample.md --strict

# Independent raw-CSV verifier (zero mis/ imports) -> 30/30 PASS
python3 tests/verify_independent.py --input data --output /tmp/mis_check

# Local July reference comparisons (require data/, not committed)
python3 tests/score_july.py --output /tmp/mis_check --key data/answer_key_july --input data   # F1=1.0000 links & exceptions; MIS 9/9 exact
python3 tests/score_bonus.py --output /tmp/mis_check --expected data/bonus/expected_july_standard_records.csv --require-perfect

# Bonus lineage & zero-call reviewed-IR replay
./run --input data --output /tmp/mis_check --explain-standard bank:T26070300014
./run --input data --output /tmp/mis_ir --rules data/bonus/rules_sample.md --compile-rules-only

# Optional real-key smoke (env key only; never CLI args): sample + cache + mutations + contradiction + leak scan
# --compiler offline runs the same 5-step dry-run with no key and does not certify live LLM.
python3 tests/live_llm_smoke.py --input data --work /tmp/mis_live_smoke
```
