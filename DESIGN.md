# Design note: claims BI agent

`run_agent.py` runs **one loop**: Claude reads the question, calls tools, sees the results, and repeats
until it calls `final_answer`: at most 15 steps and 100 s, with a hard stop at 115 s.

## Tools, and why these three

| Tool | What it does | Why |
|---|---|---|
| `get_schema` | Tables, views, column types, and the views' SQL | Read live, so it fits any database; the view SQL explains each column |
| `run_sql` | One guarded SELECT → `result_id`, columns, ≤100 rows | Errors go back to the model, which fixes its SQL |
| `final_answer` | Status, answer, assumptions, cited `result_ids` | Code copies the cited results into `tables`/`sql`, exactly as queried |

The loop is hand-written so it can stop on `final_answer`, trace every call and enforce the limits.

## How the agent learns the business rules

1. **`views.sql`, mechanical rules as SQL:** latest claim version as of the as-of day;
   future visits excluded; `is_approved`; SGD; "Unknown" instead of dropped rows; normalised codes
   (`1` = `'001'`); merged duplicate providers; distinct (claim, diagnosis) pairs; no hard-coded values.
2. **`rules.md`, the system prompt,** for reading a question: approved claims only, SGD, windows on
   `visit_date`, Unknown groups in rankings, and when to decline, ask or refuse.
3. **Date windows computed in Python** from `--as-of`, so the model does no date arithmetic.

Why: the model may forget a prompt rule, but a view applies to every query; the ~1.5k-token prompt
keeps only judgment calls, so no retrieval step is needed.

## Preventing wrong-but-plausible answers

| Data trap | Naive result | Handling |
|---|---|---|
| Edited claims reloaded (82,549 rows, 60,000 claims) | Q1 = 2,041, not 1,766 | Latest version, *before* filtering |
| Three currencies (SGD, MYR, IDR) | October = 522M "dollars", not SGD 151k | `claim_amt / currency_rate` |
| `provider_id = 0` (35%) or unknown; `doctor_id` `''`/`'0'` | Rows dropped by joins | Left joins, "Unknown" |
| Type `1` vs `'001'`; region rows doubled | Types unmatched | `norm_code`, dedupe |
| 1–6 diagnoses per claim, with repeats | SGD 3.5M becomes 5.4M | Distinct pairs |
| 12 providers entered twice (e.g. `cedar clinic 5.`) | One clinic split in two | `provider_key` |
| Visits up to 2099; 624 rows loaded later | "Future" data counted | As-of snapshot |

The prompt also requires a sanity check (groups sum to the total) and all assumptions listed.

## Safety layer

The guard is `sql_tool.execute_sql`, shared by the agent and `run_sql.py`:

1. **The sensitive column is absent.** Sessions use an in-memory copy of `CLAIMS_DB` without
   `diagnosis_note`; text checks miss `SELECT *` and row structs, but a missing column can't leak.
2. **DuckDB's parser** must see exactly one SELECT; system-clock functions are refused.
3. **File access and settings locked**; SQL naming the column gets a clear refusal.

`test_sql_tool.py` runs 18 attacks and 7 view checks. **In production** I would cap result size
(fetch N+1 rows, flag truncation) and query time (statement timeout), under a read-only user.

## Unclear points: what I assumed, and what I would ask

- **Snapshot:** later-loaded versions ignored (Q1 1,766, or 1,775). *Is `loaded_at` "known at"?*
- **Duplicate providers merged** (Q5: 400, or 412 records; both shown). *Same provider?*
- **"Rejected"** = never approved later (700; 1,260 with later approvals; both shown). *Which?*
- **Diagnoses per ICD code**, not per condition (10 variant codes each). *Which level?*
- Drug costs: approved claims only. Country: the provider's. Future-dated visits: bad data.

## Evaluation

`eval/questions.toml`: 23 cases (10 public, 2 other as-of dates, 5 variations, 2 safety, 3 unanswerable,
1 ambiguous), each with hand-written expected SQL on the **raw tables**, not my views. Every expected
row must be in the agent's tables (counts exact, money to rounding) with an accepted status;
`--self-test` shows empty or nudged answers fail. **Result: 23/23, twice.**

Limits: I wrote the rules and the expected SQL, so a shared wrong assumption passes; two runs say
little about flakiness; labels aren't graded; S2 suggests ICD-10 codes the data lacks.

## With another week

Repeat runs; try a cheaper model; add adversarial cases; check numbers in the answer text; build the caps above.

---

## Models and AI usage

- **Agent model:** Claude Opus 5.5 (`claude-opus-5-5`) through the Anthropic Messages API, configurable
  with `AGENT_MODEL`. I chose it for reliable multi-step tool use and SQL. Measured cost is about $0.05
  per question.
- **How it's used:** system prompt `rules.md` plus the computed date windows; three tools with strict
  JSON schemas; adaptive thinking (always on for this model) at effort `medium`; prompt caching on the
  stable prefix; the API's server-side fallback if a request is refused. No temperature: this model and
  SDK don't accept one, so consistency comes from the views, the strict schemas and copying figures
  from results.
- **Evaluation:** no LLM judge; grading is programmatic.
- **AI coding assistant:** I used Claude Code (Claude Opus 5.5) as a pair programmer. I directed the
  work: I set the steps, approved the 23 evaluation cases and the pass bar, asked for an audit against
  this brief (which added the system-clock refusal and the hard time limit), and raised edge cases such
  as as-of dates after a year end, which we then tested. Claude Code did much of the data exploration
  and wrote most of the code and the first drafts of these documents. I went through the design and the
  code with it step by step to understand each choice.
