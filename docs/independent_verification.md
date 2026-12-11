# Independent verification & edge-case evidence

This note separates **external ground truth** (visible July core key and supplied July bonus sample) from **internal self-consistency** (11 runtime gates, constructed BRS = ₹0.00, SQL-vs-Python parity) and **independent raw-file recomputation** (`tests/verify_independent.py` and `tests/score_bonus.py` import **nothing** from `mis/`).

| Evidence | Result | Category |
|---|---|---|
| `tests/score_july.py` vs July reference | Links **591/591** (ST 260 + TB 331; 0 FP / 0 FN, F1 **1.0000**), exceptions **5/5** (F1 **1.0000**), MIS **9/9** exact (max abs diff **₹0.00**) | External **calibration** on visible July |
| `tests/score_bonus.py --require-perfect` vs supplied July bonus reference | **874/874 rows · 7,866/7,866 cells**; July slice **byte-identical (63,728 B)** across 2,945 exported rows | External **sample parity** |
| `tests/verify_independent.py` (`csv` + `Decimal` only) | **30/30 PASS** | Independent raw-file recomputation |
| 11 runtime gates + BRS bridge | **11/11 pass** (default & `--strict`); unexplained diff **0 paise** in Jul, Aug, Sep | **Self-consistency** — proves complete, exactly-once bridging, not external correctness alone |
| `unittest` suite | **51 tests**: **51/51 OK** with `data/`; **46 run + 5 auto-skip** without `data/` | Logic, regressions, export-first error handling & platform coverage |
| Cross-month / extended set | October rows, unseen rules and external reference/hardware | **Not run here** |

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v            # 51 tests (46 run + 5 skip without data/)
./run --input data --output /tmp/mis_verify --rules data/bonus/rules_sample.md --strict
python3 tests/verify_independent.py --input data --output /tmp/mis_verify   # 30/30 PASS
python3 tests/score_july.py --output /tmp/mis_verify --key data/answer_key_july --input data  # F1=1.0000 links & exceptions; MIS 9/9 exact
python3 tests/score_bonus.py --output /tmp/mis_verify --expected data/bonus/expected_july_standard_records.csv --require-perfect
# Windows PowerShell: use py -3 / .\run.cmd and "$env:TEMP\mis_verify".
```

## 1. Independent recomputations from raw files

| # | Number | Independent recomputation (raw files only) | Output | Diff |
|---|---|---|---|---|
| 1 | July revenue | Σ SAP `Net Amount` where `Document Type=Sales` and `Posting Date` in Jul 2026 = **₹4,96,32,299.00** | `49632299.0` (key `49632299.0`) | **0.00** |
| 2 | July expenses | Σ SAP `Net Amount` where `Purchase` in Jul 2026 = **₹4,03,26,028.86** | `40326028.86` | **0.00** |
| 3 | July net cash flow | Σ (`Credit − Debit`) over 981-line statement filtered to Jul = **−₹1,96,04,077.61**; re-walked running balance has **0** breaks from ₹3,64,50,000.00 | `-19604077.61` | **0.00** |
| 4 | July closing bank | `Balance` on last Jul statement row (`T26073100329`, 31 Jul 2026) = **₹1,68,45,922.39**; also `3,64,50,000.00 + (−1,96,04,077.61)` | `16845922.39` | **0.00** |
| 5 | July AR & AP | Separate SQL subquery per invoice vs confirmed non-duplicate same-side allocations ≤ `2026-07-31`, covered if `paid ≥ Gross − half_even(Net×rate) − ₹1`: AR **₹10,00,53,528.96** (118 open), AP **₹4,56,43,027.69** (222 open) | `100053528.96` / `45643027.69` | **0.00 / 0.00** |
| 6 | Top-5 vendors (all 3 months) | Group raw SAP `Purchase` Net by exact `Customer/Vendor Name`, sort `(-net, name)`; Jul #1 Ravi Kumar Labour Contractor **₹38,33,817.74**, Aug #1 Sri Balaji Cements **₹49,31,432.29**, Sep #1 Vijayanagar Steel Traders **₹35,98,584.97** (all 5 names & order equal each month) | identical 5/5 each month | **0.00** |
| 7 | Aug & Sep P&L / cash / bank | Aug rev **₹5,75,58,782.00**, exp **₹3,89,58,815.11**, NCF **+₹1,32,69,649.77**, close **₹3,01,15,572.16**; Sep rev **₹5,08,34,332.00**, exp **₹3,75,54,633.21**, NCF **−₹1,93,064.76**, close **₹2,99,22,507.40** | exact match | **0.00** |
| 8 | Worked examples 1, 2 & 3 + `DPC/426` | `INV-2113`: `16,39,736.26 − round(2%×13,89,607)` = **₹16,11,944.26**; `SBC/897`: `2,44,242.36 − round(0.1%×1,90,814.34)` = **₹2,44,051.36**; `DPC/426`: `1,05,758.66 − 90` = **₹1,05,668.66** (voucher `PMT-1888` booked +₹18); `RCT-0419 + RCT-0420` = `12,37,185.02 + 10,23,961.68` = **₹22,61,146.70** = `T26070600055` | exact match | **0.00** |
| 9 | BRS bridge (Jul / Aug / Sep) — completeness & no-double-count check, constructed bridge | From raw Tally Dr−Cr: book close **₹1,74,68,697.68 / ₹2,96,96,226.43 / ₹3,00,99,263.64** + exported BRS lines (7 / 11 / 17) = statement close | unexplained diff | **0.00 paise** each month |
| 10 | July links & exceptions | `tests/score_july.py` pack month-membership: ST 260 TP / 0 FP / 0 FN; TB 331 TP / 0 FP / 0 FN; exceptions 5 TP / 0 FP / 0 FN | F1 = 1.0000 / 1.0000 | **Links F1 1.0000 · Exceptions F1 1.0000 · MIS 9/9 exact** |

Full 30-row machine output: `python3 tests/verify_independent.py --input data --output output`.

## 2. Edge-case, error-handling & platform matrix

| Area | Test / probe | Result |
|---|---|---|
| **Empty & blank values** | Empty narration (`extract_references("") == []`), blank ref lines (8 in pack), party without TDS evidence stays full-gross open, empty Tally/bank files in synthetic packs | **Pass** — blanks handled explicitly; both or neither of Debit/Credit raises `DataError` |
| **Duplicates** | Pack: 4 later copies (`PMT-1841←1831`, `PMT-2043←2030`, `PMT-2325←2322`, `PMT-2361←2354`), 0 links touch duplicates; synthetic same-day `PAY1`/`PAY2`; duplicate natural IDs inside one CSV rejected; two SAP docs sharing `(doc_type, reference)` raise `DataError` naming both docs | **Pass** |
| **Single month & negative cash flow** | Synthetic Jul-only pack: 3 invoices, explicit-ref TDS learning, duplicate payment, ₹5 unbooked charge → NCF **−₹4,645.00**, AR `0.0`, AP `59.0`, BRS diff `0`, exact 4 links, byte-identical rerun | **Pass** |
| **Gap / quiet month** | Jul & Sep activity with empty Aug → months `[2026-07, 2026-08, 2026-09]`, Aug NCF `0.0`, closing balance carried forward (`9,900.00`), BRS diff `0`, no `"--"` sign artifact | **Pass** |
| **Negatives & credit notes** | Negative NCF (Jul, Sep), negative BRS lines (`−8,89,297.48`, `−1,76,042.22`, `−590.00`), signed Indian formatting; negative invoice amount rejected with `DataError` | **Pass** — credit notes are not silently sign-flipped |
| **Half-even whole-rupee TDS** | `90,485.00 × 1% = 9,048.50 → 9,048`; `9,049.50 → 9,050`; `SBC/897` `190.81 → 191`; `INV-2224` `9,048.50 → 9,048`; guard against whole-paise regression | **Pass** |
| **Dates & money validation** | `08.06.2026`, `8-Jun-26`, `01-Oct-2026`, `1/10/2026`, `2026-10-01`, `4-Sept-26` accepted; `31/02/2026`, `2026-13-01`, `06/08/26`, malformed Indian grouping `10,56,86.66` rejected | **Pass** |
| **CSV quoting & encodings** | Quoted embedded `\n`, `U+0085`, `U+2028` inside narration (`io.StringIO`, RFC-4180); UTF-8 / UTF-8-BOM + audited `cp1252` file decode with en-dash + `4-Sept-26`; unquoted extra comma → `DataError` | **Pass** — 1 logical row preserved verbatim; 11/11 gates |
| **Re-import into same output DB** | Double `run_pipeline` byte-identity; mirror re-import after a SAP party vanishes (stale `vouchers`/`bank_lines`/alias FKs cleared before party prune) and after a party ledger is reclassified to `Bank Charges` (`party_id` cleared, not `COALESCE`-kept) | **Pass** — no FK failure, no stale party, 11/11 gates |
| **Broken bank running balance** | Injected ₹4 balance break: default writes all outputs + `run_report.json` (`checks_failed`) + amber dashboard pill showing real `−₹4.00` diff and exits **0**; `--strict` / `strict=True` exits **1** / raises `CheckError` after saving | **Pass** |
| **Ambiguous candidates & fan-out** | `_find_subsets` ascending prune + 2-solution cap + pool-cap telemetry; B2 equal-distance ties skipped; `JNL-0089` (1:81), `T26070600055` (2:1), multi-bill `PMT-1814` / `RCT-0448`; scalar-SUM conservation gate | **Pass** — ambiguous sets are declined, never guessed |
| **Renamed files, decoys & missing columns** | Renamed CSV/JSON resolved by headers/keys; `answer_key*`, `answer_key_july/`, `bonus/`, `standard_records.csv` and output decoys ignored; >1 candidate → `DataError`; renamed `Gross Amount` → clean exit 1 `RUN FAILED: … Gross Amount`, no traceback | **Pass** |
| **Zero-link & tampered exports** | 0-row `matches.csv` still checks exact header; tampered header → `CheckError`; 1-cell bonus tamper caught by bonus export checker | **Pass** |
| **Sep→Oct cut-off & zero-link headers** | Synthetic Sep→Oct core pack clears late-Sep vouchers when Oct bank rows arrive; 4-month pack exercises dynamic working-capital chart height | **Pass** |
| **Bonus mutations, contradictions & lineage** | Label/threshold/format/gross→net/direction edits; direct category+flag clash and duplicate taxonomy definition (`contradictory_taxonomy_labels` → contested parties blank, not guessed); synthetic Sep→Oct incremental == fresh + prune + history; `--compile-rules-only` + `--rules-ir` zero-call replay | **Pass** — real pack: 2,945 rows, default **0** / `--strict` **1**; rule edit logged 2,332 before→after changes |
| **Bonus compound thresholds & reference guards** | flagging cheque payments of ₹2,00,000 or more keeps paise threshold without the word *amount* (22 raw outgoing-cheque rows); unparseable amount → `unparsed_threshold`; wrong-FY `PMT-1839` stays blank + `no_reference`; bank-fee text mentioning `GST` stays `bank_charges` | **Pass** |
| **LLM transports & redaction** | Mocked OpenAI / Anthropic / Gemini shapes, 2-call repair, OpenAI-401→Anthropic failover, generic key+custom base URL single endpoint, reasoning-model temperature omission, ≤220-char redacted HTTP reasons; smoke `--help`, no-key exit 2 and literal-placeholder exit 2; 5-step leak scan | **Pass (mocks + dry-run)**; live status below |
| **Live LLM runs (real env keys)** | `gemini-2.5-flash` via `tests/live_llm_smoke.py`: sample **874/874** (`llm_calls=1, repairs=0`), warm **2,945/2,945 reused** (SHA unchanged), author-written mutations **570 / 22 / 1,076** vs raw counts. Live contradiction retries hit transient Gemini **`503`** capacity errors; redacted HTTP-error offline fallback in `auto` is covered by mocked HTTP-error tests | **Live sample, reuse & rule-edit steps pass**; live OpenAI / failover / batch binding & unseen October rules unproven |
| **Legacy Windows pipe encoding (cp1252)** | Child env `PYTHONUTF8=0`, `PYTHONIOENCODING=cp1252` with captured bytes on core `--strict` and bonus runs; also verified natively on Windows PS 5.1 / Python 3.13.17 | **Pass** — stdio `reconfigure(errors="replace")` + `run.cmd` UTF-8 default; no `₹` crash |
| **Python version guard** | `run` parses under 3.8 grammar; `runpy` with patched `sys.version_info=(3,9,18)` exits 1 with install guidance before `pathlib`/`mis` imports; stdlib-only AST scan + 3.10 grammar check | **Pass** |
| **Dashboard integrity & minimised payload** | Reads back `mis_summary.json` / `matches.csv` / `exceptions.csv`; `summary` equals JSON; AR/AP labelled `incl. GST`; unreconciled KPI adds book vouchers in clearing; no per-row bank running balance or raw bank/Tally narration sentinel in embedded `records`; headless Chromium `file://` QA | **Pass** — 0 console/page errors, 7 KPIs aligned & no overflow, round trend ticks, trace on `PMT-1888` / `INV-2113` / `SBC/897` / cheque `000341` / `T26070400053` |

## 3. Generalisation & calibration probes (read-only on the pack)

| Probe | Observation | Decision |
|---|---|---|
| **6-seed SAP+Tally row shuffle** (`seeds 0–5`) | `matches.csv`, `exceptions.csv`, `mis_summary.json` **byte-identical on all 6** (dashboard footer only reflects shuffled file SHA-256) | Natural-ID tie-breaks locked by synthetic + full-pack tests |
| **Subset pool cap** | `subset_calls=298`, `subset_max_eligible=18`, `subset_pool_capped=0` | Keep group ≤4 / pool ≤18; any future truncation is counted, not silent |
| **AR/AP cut-off counterfactual** | Switching settlement cut-off from Tally date to bank date moves `INV-2147` (₹9,04,630.48) and `RKLC/854/26-27` (₹1,93,865.54): Jul AR `10,00,53,528.96 → 10,09,58,159.44`, AP `4,56,43,027.69 → 4,58,36,893.23` | Keep **Tally date ≤ month end**, matching pack convention & key |
| **July-only truncation** (all files cut at 31 Jul) | TP **586**, FP **0**, FN **5** (F1 **0.9958**): full-pack TDS voting uses later-month clean vouchers | Expected on truncated input; extended evaluation pack supplies Jul–Oct together |
| **Wider-window leftover scan** | **0** unlinked non-dup non-Journal voucher candidates with bank support; only the 2 known unbooked bank charges remain | **No new rescue pass** — widening only adds recurring-amount tie risk |
| **TDS vote stability** | `parties.tds_evidence LIKE '%votes:%'` → **0 rows**: all 51 learned rates are unanimous on clean referenced vouchers | All 51 pack parties have a single unanimous rate; production needs effective-dated rates |
| **Tally alias headroom** | Lowest accepted name score **0.84** (`Greenleaf Labs → GreenLeaf Testing Laboratories`, plus bill-prefix hit), then 0.86 / 0.87 / 0.88 / 0.89 / 0.90; cutoff **0.72** (margin ≥0.06) | Accepted pack aliases clear 0.72 by ≥0.12; unseen spellings below cutoff or margin stay `unresolved` |
| **SAP party-name stability** | Party IDs with >1 distinct SAP name: **0**; duplicate `(doc_type, reference)` in 1,179 rows: **0** | Schema constraint kept; clearer two-doc `DataError` added instead of dropping the constraint |

## 4. Defects caught by these checks (and why they stay fixed)

| Defect / experiment | How caught | Fix / outcome |
|---|---|---|
| TDS rounded to whole **paise** (`Decimal("100")`) instead of whole **rupees** | Allocation-conservation gate showed 19–49 paise gaps | `Decimal("1E+2")` + `.50` tests → clean vouchers **0-paise** residual; ST links **823 → 827** |
| Conservation `JOIN links × allocations` inflated multi-bill sums 2×/3× | Gate failure with exact multiples | Scalar `SUM` subquery across 755 allocated vouchers |
| Descending subset sort with `break` pruned smaller bills | July FN on `RCT-0448 → INV-2133 + INV-2168` | Ascending `(amount, id)` sort + continuation refs → July **591/591** |
| Same-day duplicate lag-0 ties & CSV-order-dependent survivors/carriers | 6-seed shuffle probe | Pre-dedup pass + natural-ID tie-breaks everywhere; bank `seq_no` only for statement balance |
| Per-line BRS would count `JNL-0089` 81×; `"--590.00"` double minus | Design review + browser check | Connected-component union-find netting; `format_signed_indian` |
| Gate failure aborted before export; `--rules` exited non-zero with missing file; missing column raised `KeyError`; dashboard hardcoded green | Failure-injection review | Export-first gates + `--strict`, bonus `error` / `needs_review` after writing outputs, explicit column validation, gate-aware dashboard pill |
| `BANK_LINE_RE` digit-lookahead experiment | Real-pack exceptions jumped **17 → 65** | **Reverted immediately**; baseline SHA-256 restored — do not re-apply |
| Bonus: bool==int coercion, list key `values` vs `value`, plural `steels`/`salaries`, `GST`-in-fee hijack, disabled-scope `has_reference`, dropped `of ₹2,00,000 or more` threshold, duplicate-taxonomy `info`-only | Unit, mini-pack & real-pack dry-run probes | Strict bool guard + `normalize_ir`, singularisation before concept match, `empty(internal_kind)` guard, scope reset, `_amount_threshold_pred` + `unparsed_threshold`, root-cause `contradictory_taxonomy_labels` |
| Windows captured pipe `cp1252` crashed printing `₹`; bare `HTTP 400` hid provider reason; smoke Step-1 error printed `diagnostics: None` | Native Windows subprocess run + real-key smoke | stdio `reconfigure(errors="replace")` in `run` + `cli.main()`, `run.cmd` UTF-8 default, redacted ≤220-char HTTP body, `bonus_rules.error` surfaced in smoke failures |
| Re-import stale party on ledger reclassification / vanished-party FK order; multiline CSV split | External code review + new regression tests | Direct alias `party_id` assignment, FK-safe prune order, `io.StringIO`, two-doc duplicate-ref `DataError` — all 5 core CSV/JSON & bonus CSV hashes unchanged |

## 5. Clean-machine & fresh-clone reproduction

- **Isolated stdlib check:** copying only publish files (no `data/`, no `.db*`, no caches) and running from an unrelated working directory with `python3 -I <copy>/run --input <pack> --output <fresh-out> --rules <pack>/bonus/rules_sample.md --strict` reproduces all six core files and `standard_records.csv` byte-for-byte; AST scan confirms stdlib + local `mis` imports only.
- **Windows fresh clone:** `git clone https://github.com/Saparajeeta/zenalyst-mini-mis.git` (40 tracked files, `data/` absent) → `py -3 -m unittest discover -s tests -p "test_*.py"` (`OK (skipped=5)`) → core & bonus `--strict` runs into `%TEMP%` against the local pack → **11/11 gates**, July **F1 1.0000 links & exceptions · MIS 9/9 exact**, **874/874 rows · 7,866/7,866 cells PERFECT** bonus, **30/30** independent checks, committed `output/` unmodified.
- **Committed `output/` provenance:** generated from a deleted DB via plain `./run --input data --output output` (`strict:false`, `status:"ok"`, 11/11 core gates, no `bonus_rules` block, relative `data` / `output` paths).
