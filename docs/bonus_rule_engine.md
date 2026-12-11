# Natural-language rule engine (`--rules`)

`run --input <folder> --output <folder> --rules <rules.md>` compiles plain-English finance rules **once** into a versioned, inspectable JSON IR (`compiled_rules.json` + `rule_review.md`), then applies them deterministically to every SAP, Tally and bank row and writes `standard_records.csv` with exact header:

`source,source_id,txn_date,party_id,direction,amount,category,reference,flags`

All core outputs (`matches.csv`, `exceptions.csv`, `mis_summary.json`, `brs.csv`, `open_items.csv`, `dashboard.html`) remain **byte-identical** with or without `--rules`. Bonus artifacts are written to the chosen `--output` folder and git-ignored by default so a public repo does not redistribute sample-rule quotes or July bonus-key rows.

## Verification status (what is proven where)

| Layer | Evidence | Result |
|---|---|---|
| Supplied rules sample | `tests/score_bonus.py --require-perfect` (zero `mis/` imports) | **2,945 rows** exported (May 42, Jun 259 pre-July SAP, Jul 874, Aug 881, Sep 889); July **874/874 rows · 7,866/7,866 cells** exact; July slice **byte-identical (63,728 B)**; **33/33** vendor bindings exact |
| Warm re-run | `tests/live_llm_smoke.py` step 2 (offline & live `gemini-2.5-flash`) | `cache_hit=True`, `evaluated=0`, **2,945/2,945 reused**, CSV SHA-256 unchanged |
| Author-written rule edits | Step 3, checked against **raw CSV counts** (offline & live Gemini: 1 compile call, 0 repairs) | Amount flag ≥₹5L fires on **570/570** raw rows; new outgoing-cheque flag ≥₹2L fires on **22** raw rows; category relabel **1,076/1,076** rows with other categories preserved; format / gross→net / direction edits covered in unit tests |
| Contradictions & export/exit policy | Offline dry-run step 4, real-pack CLI matrix, `test_rules_engine.py` | Valid IR + contradictions → **all 2,945 rows written**, `status="needs_review"` (`error:3, info:3, review:15` on dry-run; 15 contested vendors / 1,076 rows unbound, never guessed), default **exit 0**, `--strict` **exit 1 after writing**. Missing rules file / explicit `llm` transport failure → core outputs + report + dashboard intact, `status="error"`, default **0** / `--strict` **1** |
| Live provider behaviour | Real env key on Windows (PowerShell 5.1, Python 3.13) | Live `gemini-2.5-flash` passed sample parity, warm reuse and rule edits; live contradiction retries hit transient **`503`** capacity errors. Redacted HTTP-error fallback (`offline-structured-after-llm-error` in `auto`) is covered by mocked HTTP-error tests |
| Still mock-verified / unproven | `TestLLMCompilerMocks` | Live OpenAI transport, live multi-provider failover, live non-lexical batched master binding; provider latency/model availability on an external key; **unseen October rows and unseen rules** |

## Why this design (and rejected alternatives)

| Approach | Verdict | Reason |
|---|---|---|
| **Compile once → validated JSON IR + frozen master bindings → deterministic evaluator (chosen)** | **Chosen** | Models are used only for rule meaning and non-lexical party concepts; structure and contradictions are checked locally; lakhs of rows run with **0 model calls**, stable cost, byte-identical repeats and per-field rule lineage |
| LLM call per transaction | Rejected | ~3,000 calls/month on this pack (~5 crore/month at 50-client scale), rate-limit/latency risk on a clean run, non-repeatable output, no stable audit artifact |
| Hard-coded `if`/regex for sample rules | Rejected | Hidden rules change labels, thresholds, formats and flags. Rule modules contain **no** sample labels, thresholds, vendor prefixes or fiscal years |
| LLM-generated Python run via `exec` | Rejected | Unsafe and hard to lint/diff; closed AST over whitelisted typed fields rejects unknown ops/fields and triggers bounded repair |
| Embeddings / per-row classifier | Rejected for v1 | Needs labelled history per new rule set and cannot guarantee exact paise thresholds, reference templates or contradiction reporting offline |

## Pipeline

1. **Facts from data, never from rules (`rules_context.py`).** Reuses core ISO dates, integer paise, raw book side (`raw_side`), resolved `party_id`, `internal_kind`, cheque/part/lag facts, and a `MasterIndex` of SAP bills per party keyed by canonical ref, prefix, number, FY and `doc_no`.
2. **Compile & cache once (`rules_llm.py`, `rules_offline.py`).**
   - **Keys & overrides (env only, never CLI args):** `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` / `GOOGLE_API_KEY` / `GOOGLE_GENAI_API_KEY`, `OPENROUTER_API_KEY`, `AZURE_OPENAI_API_KEY`, or generic `LLM_API_KEY` / `ZENALYST_LLM_API_KEY` (+ `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, also accepted as `ZENALYST_LLM_*`; generic key + custom base URL without `LLM_PROVIDER` = one OpenAI-compatible endpoint). Model defaults — `gpt-4.1-mini` (OpenAI / Azure, or `AZURE_OPENAI_DEPLOYMENT`), `claude-sonnet-4-5` (Anthropic), `gemini-2.5-flash` (Gemini), `openai/gpt-4.1-mini` (OpenRouter) — are overridable via `LLM_MODEL` / `ZENALYST_LLM_MODEL` or `<PROVIDER>_MODEL` if a default is retired; `LLM_TIMEOUT`, `LLM_MAX_RETRIES`, `LLM_TEMPERATURE` tune transport behaviour.
   - **`auto` (default):** checks `rule_compilations` on `(rules_sha256, prompt_version, compiler_key, master_sha256)` before any network call; tries configured providers in order (`openai → anthropic → gemini → openrouter → azure_openai`) with `Retry-After` backoff, `temperature=0` (omitted on reasoning models), `normalize_ir` literal coercion, ≤2 validation-repair turns and key redaction (HTTP error bodies surfaced ≤220 chars, masked). If every provider fails, records `llm_compiler_fallback` and compiles offline.
   - **`offline`:** stdlib structured-Markdown parser for numbered/bulleted rules; compound feature+amount clauses (e.g. flagging cheque payments of ₹2,00,000 or more) keep `is_cheque AND direction="out" AND amount_paise >= 20000000` even without the word *amount*, and unparseable amounts raise `unparsed_threshold` instead of dropping the guard. **`llm`:** requires a working key; on failure, core outputs are kept, `status="error"` is recorded, and exit is **0** by default / **1** with `--strict`.
3. **Bind parties at master level (`rules_bind.py`).** Concept matching + light singularisation (`steels→steel`, `salaries→salary`) + goods-vs-contracting-vs-hire head-noun disambiguation binds each SAP party once per `(rules_sha256, master_sha256)`. Only unique-margin matches bind automatically; non-lexical or unresolved parties go to **one batched master call**, and low-confidence/disputed parties stay unbound `needs_review`.
4. **Validate & lint before applying (`rules_ir.py:validate_ir`, `analyze_ir`).** Catches identical conditions mapped to two categories, opposite directions on one condition, conflicting flag thresholds, identical term sets under two taxonomy labels (`contradictory_taxonomy_labels`), out-of-taxonomy labels, unresolved bindings and uncompiled clauses (partial shared terms emit one consolidated `info` per pair). Structurally valid IR always exports every row in deterministic first-match order; contested duplicate-taxonomy parties stay blank + `needs_review`.
5. **Deterministic per-record evaluation (`evaluate_record`).** Fixed order: date → direction → positive 2-dp amount → party → ordered category list → SAP-grounded `reference` → all matching flags (sorted, unique, `;`-joined). String `eq`/`in` are case-insensitive with strict bool-vs-int separation; output labels keep exact rule spelling.
   - **References come only from record text:** full `PREFIX/NUM/FY` spans are validated whole and masked first — an explicit wrong-FY bill span on `PMT-1839` is **not** repaired (blank + `cheque;no_reference`). Prefixed short forms/continuation lists (`Inv 2129, 2144`, `DPC424`) and unambiguous same-party bare numbers (truncated supplier text ending in a bill number) ground against `MasterIndex`; cheque/UTR/IFSC/account/challan tokens are masked first. Templates (`{prefix}`, `{number}`, `{fy}`, `{doc_no}`, `{raw}`), `disabled_scopes`, `max_items` and separator come from IR.
   - **Classified flows beat incidental words:** raw-text fallbacks require `empty(internal_kind)`, so bank-fee text mentioning `GST` stays `bank_charges`, not statutory dues.
6. **Incremental upsert/prune & lineage (`rules_engine.py`).** `standard_records` upserts by `(source, source_id)` and prunes deleted IDs. A row is reused only when `(semantics_sha256, bindings_sha256, facts_sha256)` all match (`facts_sha256` hashes only fields read by the IR plus the party's bill-index hash when reference grounding is active). Appending a month equals a fresh run byte-for-byte (Jul–Aug → +Sep on the pack; Sep → +Oct synthetically); rule edits log before→after values with rule IDs in `standard_record_history`, and `--explain-standard <source>:<id>` prints per-field provenance.

## Design discussion notes

1. **Compile once & human check:** `--compile-rules-only` writes `compiled_rules.json` (typed IR, quotes, hashes, diagnostics) and `rule_review.md` (decision lists, all 51 party bindings, flags); `--rules-ir <file>` applies the checked artifact identically with **0 LLM calls**. Runtime row application never calls a model.
2. **Unclear / contradictory rules:** validator + static linter + binding margins report rule refs and quotes in `rule_review.md` / `run_report.json`; contested parties are left unbound rather than guessed; unsupported offline clauses become `uncompiled_clause` errors; all rows still export with default exit 0 / `--strict` exit 1 after saving.
3. **New data without duplicates:** natural-key upsert + prune; read-set fingerprints skip unchanged rows; month append is byte-identical to full recomputation.
4. **Rule changes & which rule produced each value:** versioned IR + semantic/binding hashes trigger targeted re-evaluation; `standard_record_history`, `rule_runs`, `provenance_json` and `--explain-standard` show old→new values and exact rule IDs.

## Unseen-rule boundaries (kept explicit)

- **Closed field set:** rules needing fields outside `ALLOWED_FIELDS` (e.g. weekday, GST-only splits, arbitrary derived dates) cannot be invented; LLM mode is prompted to emit diagnostics for inexpressible clauses rather than hallucinate fields, and extending coverage means adding a typed fact + AST test.
- **Overlap semantics:** categories are an ordered first-match list while flags are additive; static lint proves identical-condition and numeric-threshold clashes, not arbitrary regex satisfiability — overlapping regexes rely on rule order + `rule_review.md` inspection.
- **Language & concepts:** free-form prose beyond structured Markdown needs a working LLM key (offline mode reports uncompiled clauses); wholly non-lexical party concepts depend on the batched master call (mock-verified only here); semantic references sharing no digits/prefix need an explicit IR regex.
- **Compile reproducibility:** two cold LLM compiles of edited rules can differ phrasing-wise; caching by rules/master/prompt/compiler hash plus `--compile-rules-only` → `--rules-ir` pins the reviewed artifact before scoring.

## Commands

```bash
./run --input data --output /tmp/bonus_out --rules data/bonus/rules_sample.md --strict
python3 tests/score_bonus.py --output /tmp/bonus_out --expected data/bonus/expected_july_standard_records.csv --require-perfect
./run --input data --output /tmp/review --rules data/bonus/rules_sample.md --compile-rules-only
./run --input data --output /tmp/review --rules data/bonus/rules_sample.md --rules-ir /tmp/review/compiled_rules.json
./run --input data --output /tmp/bonus_out --explain-standard bank:T26070300014

# Opt-in real-key 5-step check (env key only); add --compiler offline for a no-key dry-run.
# Windows: py -3 tests\live_llm_smoke.py --input data --work "%TEMP%\mis_live_smoke"
python3 tests/live_llm_smoke.py --input data --work /tmp/mis_live_smoke
```

Production next step: SQL pushdown per monthly × client partition with a versioned rule registry ([`docs/db_and_scaling.md`](db_and_scaling.md)).
