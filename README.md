# Claims BI agent

An LLM agent that answers business questions about health-insurance claims in a DuckDB database.
It returns the answer, the figures as tables, the SQL it ran and its assumptions, and it declines,
asks, or says "unanswerable" instead of guessing. Design and trade-offs: [DESIGN.md](DESIGN.md).

**Provider:** Anthropic API, model `claude-opus-5-5` by default (set `AGENT_MODEL` to change it).

## Setup (about 2 minutes)

Needs Python 3.11 or newer.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then put your key after ANTHROPIC_API_KEY=
```

The database is not in this repository. Set `CLAIMS_DB` to its path, or copy `claims.duckdb` into
this folder (used when `CLAIMS_DB` is unset).
Real environment variables always win over `.env`.

## Run

```bash
python run_agent.py --question "How many approved claims were there last month?" --as-of 2026-11-30
python run_sql.py --sql "SELECT count(*) AS n FROM claim"
python check_contract.py --db path/to/claims.duckdb
```

`run_agent.py` prints one JSON object on stdout (status, answer, tables, sql, assumptions) and logs
each step to stderr. Set `TRACE_FILE` to get one JSON line per tool call and tool result.

## Tests and evaluation

```bash
python test_sql_tool.py              # safety layer and views, no API calls
python eval/run_eval.py --self-test  # checks the grader itself, no API calls
python eval/run_eval.py              # full evaluation: 23 questions, about 1 minute, about $1 of API usage
```

The evaluation prints PASS/FAIL per question and writes `eval_summary.json` and `eval/results.jsonl`.
Questions and their hand-written expected SQL are in [eval/questions.toml](eval/questions.toml).
Use `--only Q1,V3` to run a few.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | (required) | Anthropic API key |
| `AGENT_MODEL` | `claude-opus-5-5` | Claude model that drives the agent |
| `AGENT_EFFORT` | `medium` | Reasoning effort: `low`, `medium`, `high`, `xhigh`, `max` |
| `ANTHROPIC_BASE_URL` | Anthropic API | Optional other endpoint |
| `CLAIMS_DB` | `claims.duckdb` | Path to the DuckDB database |
| `TRACE_FILE` | (none) | JSONL file for tool calls and results |

## Files

| File | What it is |
|---|---|
| `run_agent.py` | The agent: the tool-calling loop and its three tools |
| `rules.md` | System prompt: how to read a business question |
| `views.sql` | Business rules as SQL views (latest claim version, approval, SGD, Unknown labels) |
| `sql_tool.py` | The guarded SQL tool shared by the agent and `run_sql.py` |
| `run_sql.py`, `contract.py`, `check_contract.py`, `submission.json` | Submission contract (from the starter kit) |
| `test_sql_tool.py` | Safety and view checks |
| `eval/` | Evaluation questions, runner and last results |
