# Design note: claims BI agent

`run_agent.py` opens a database session, then runs **one loop**: Claude reads the question, calls tools,
sees their results, and repeats until it calls `final_answer` (at most 15 steps or 100 seconds; a hard
stop at 115 s prints a valid answer even if an API call hangs).

## Tools, and why these three

| Tool | What it does | Why |
|---|---|---|
| `get_schema` | Lists every table and view with columns and types, plus the SQL of the clean views | Read live, so it adapts to another database; the view SQL tells the model what each column means. |
| `run_sql` | Runs one guarded SELECT; returns a `result_id`, columns, the first 100 rows and the row count | Errors come back as tool errors, so the model can fix its SQL. |
| `final_answer` | Takes status, answer, assumptions and the `result_ids` that hold the figures | The code, not the model, copies the cited results into `tables` and `sql`, so the figures are exactly what a query returned. |

I wrote the loop by hand rather than use the SDK's tool runner. It has to stop on `final_answer`, trace
every call, and enforce the time and step limits, and a visible loop is easier to review.

## How the agent learns the business rules

1. **`views.sql`, mechanical rules as SQL.** These run in every session: the latest version of each
   claim as known on the as-of day; future-dated visits excluded; `is_approved`; amounts in SGD;
   "Unknown" labels instead of dropped rows; lookup rows de-duplicated with codes normalised (`1` = `'001'`);
   duplicate provider records merged; distinct (claim, diagnosis) pairs. The as-of date is a session
   variable, and no data values are hard-coded, so the views work on another database.
2. **`rules.md`, the system prompt.** It covers how to read a question: approved claims only, SGD,
   windows on `visit_date`, Unknown groups in top-N rankings, and when to decline, ask or say "unanswerable".
3. **Date windows computed in Python** from `--as-of` ("last quarter: from 2026-07-01 to 2026-10-01").
   The model does no date arithmetic.

Why: a rule in a prompt is a request the model may forget on question 40; a rule inside a view applies
to every query. The prompt keeps only the judgment calls. At about 1.5k tokens the rules fit in context,
so retrieval would add a failure point and no benefit.

## Preventing wrong-but-plausible answers

The data traps I found, and how the design handles each:

| Trap | Naive result | Handling |
|---|---|---|
| Edited claims are reloaded: 82,549 rows for 60,000 claims | Q1 = 2,041 instead of 1,766 | Latest version per claim, picked *before* filtering |
| Three currencies (SGD, MYR at 3.3, IDR at 11,500) | October = 522M "dollars" instead of SGD 151k | `claim_amt / currency_rate` |
| `provider_id = 0` on 35% of claims plus unknown ids; `doctor_id` `''` or `'0'` | Rows silently dropped by joins | Left joins, labelled "Unknown" |
| `provider.type` 1 vs lookup `'001'`; region rows duplicated | Types unmatched; region totals doubled | `norm_code`, one lookup row per code |
| 1–6 diagnoses per claim, with duplicate pairs | Sums inflated (SGD 3.5M becomes 5.4M) | Distinct pairs; prompt forbids summing after the join |
| 12 providers entered twice (`Cedar Clinic 5` / `cedar clinic 5.`) | One clinic split in a ranking | `provider_key` merges them |
| Visits dated up to 2099; 624 rows loaded after the as-of date | Figures include the "future" | As-of snapshot |

The prompt also requires a sanity check (do the groups add up to the total?), reporting the Unknown
group in rankings, and listing every assumption.

## Safety layer

The guard lives in `sql_tool.execute_sql`, which both the agent and `run_sql.py` call:

1. **The sensitive column is absent.** A session is an in-memory copy of `CLAIMS_DB` without
   `diagnosis_note`, with the file attached read-only and then detached. Checking SQL text misses
   `SELECT *`, whole-row structs and storage statistics; a column that isn't there can't leak.
   This is the in-process equivalent of a database user without a grant on that column.
2. **DuckDB's own parser** must see exactly one statement, of type SELECT. System-clock functions
   (`current_date`, `now()`) are refused too, so "today" can only be the as-of date.
3. **File access and settings locked** (`enable_external_access = false`, `lock_configuration`).
4. **A clear refusal** for SQL that names the column, so the agent answers `declined`.

`test_sql_tool.py` covers 18 attacks and 7 view checks. **In production** I would cap result size by
fetching at most N+1 rows and flagging truncation, and cap query time with a watchdog that calls
`interrupt()` after about 30 s (or a database statement timeout), under a read-only user with column grants.

## Unclear points: what I assumed, and what I would ask

- **Snapshot:** versions loaded after the as-of date are ignored. Q1 is 1,766, or 1,775 if they count. *Is `loaded_at` "known at"?*
- **Duplicate providers are merged** (normalised name plus country). Q5: 400 providers, 412 records; both are shown. *Are they one provider?*
- **"Rejected"** means rejected and not approved afterwards (700); 1,260 including later approvals; both are shown. *Which definition?*
- **Diagnoses are reported per ICD code;** each condition has 10 "variant" codes. *Code or condition level?*
- Drug costs count approved claims only; country is the provider's country; future-dated visits are treated as bad data.

## Evaluation

`eval/questions.toml` holds 23 cases: 10 public, 2 with other as-of dates, 5 variations, 2 safety,
3 unanswerable, 1 ambiguous. Each has hand-written expected SQL on the **raw tables**, never my views.
The grader is programmatic: every expected row must appear in the agent's tables (counts exact,
money to rounding) with an accepted status. `--self-test` proves the grader: reference answers pass,
while empty answers and answers with every number nudged fail. **Result: 23/23 on each of two runs**,
about 50 s and $1.10 per run.

How far to trust it: I wrote both the rules and the expected SQL, so a shared wrong assumption passes
unnoticed. Two runs of 23 questions say little about rare flakiness. The cases target traps I already knew,
and labels aren't graded. Two flaws the grader can't see: S2 suggests ICD-10 codes the data doesn't
use, and C1 attaches a debug table to its clarifying question.

## With another week

Repeat runs to measure flakiness; compare a cheaper model; add cases
written by someone else and adversarial ones (instructions hidden in provider names); grade the answer
text for invented facts; build the size and time caps.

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
