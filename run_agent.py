"""Contract command 1:  python run_agent.py --question "..." --as-of 2026-11-30   (prints one JSON object)

The agent is one loop: Claude calls tools (get_schema, run_sql, final_answer) until it calls
final_answer. Business rules live in views.sql (mechanical rules, applied in SQL) and rules.md
(how to read a question, sent as the system prompt).
"""
import argparse, datetime as dt, os, threading, time, traceback
from pathlib import Path

import anthropic

from contract import log, to_json, trace
from sql_tool import VIEWS_SQL, connect, execute_sql

HERE = Path(__file__).parent
for line in (HERE / ".env").read_text().splitlines() if (HERE / ".env").exists() else []:
    key, _, value = line.partition("=")  # local convenience only: real environment variables win
    if key.strip() and not key.startswith("#"):
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))

MODEL = os.environ.get("AGENT_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("AGENT_EFFORT", "medium")
MAX_STEPS = 15     # model calls per question
DEADLINE_S = 100   # the contract allows 2 minutes per question: no new model call after this
HARD_LIMIT_S = 115 # and the answer is printed by this time even if an API call hangs
ROWS_SHOWN = 100   # rows of a result the model sees; the final tables keep every row
STATUSES = ["answered", "clarify", "declined", "unanswerable"]

TOOLS = [
    {"name": "get_schema",
     "description": "List every table and view with its columns and types, plus the SQL definitions of the "
                    "clean views, which encode the business rules. Call this first.",
     "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}},
    {"name": "run_sql",
     "description": "Run one read-only DuckDB SELECT. Returns a result_id, the columns, the first 100 rows and "
                    "the row count. Writes, multiple statements, file access and diagnosis_note are refused.",
     "input_schema": {"type": "object", "properties": {"sql": {"type": "string"}},
                      "required": ["sql"], "additionalProperties": False}},
    {"name": "final_answer",
     "description": "Finish. The user sees the full results of the run_sql calls listed in result_ids as tables, "
                    "so every figure in the answer must come from one of them.",
     "input_schema": {
         "type": "object",
         "properties": {
             "status": {"type": "string", "enum": STATUSES},
             "answer": {"type": "string", "description": "Reply for a business user; for clarify, your question."},
             "result_ids": {"type": "array", "items": {"type": "integer"},
                            "description": "run_sql results holding the figures; empty if there are none."},
             "assumptions": {"type": "array", "items": {"type": "string"}},
         },
         "required": ["status", "answer", "result_ids", "assumptions"], "additionalProperties": False}},
]
for tool in TOOLS:
    tool["strict"] = True  # arguments always match the schema


def month_start(day, back=0):
    """First day of the month `back` months before the month of `day`."""
    y, m = divmod(day.year * 12 + day.month - 1 - back, 12)
    return dt.date(y, m + 1, 1)


def date_windows(as_of):
    """The reporting conventions' windows for this as-of date, computed here so the model does no date math."""
    today = dt.date.fromisoformat(as_of)
    this_month, quarter = month_start(today), month_start(today, (today.month - 1) % 3)
    lastn = "; ".join(f"last {n}: from {month_start(today, n)}" for n in (3, 6, 12))
    return f"""## Today and date windows
Today is {today}. Windows are on visit_date: "from" is inclusive, "to" is exclusive.
- last month: from {month_start(today, 1)} to {this_month}
- last N months (the N complete months before the current month): to {this_month}; {lastn}
- last quarter: from {month_start(quarter, 3)} to {quarter}
- this month so far: from {this_month} to {today + dt.timedelta(days=1)}
- last year: from {today.year - 1}-01-01 to {today.year}-01-01; this year so far: from {today.year}-01-01 to {today + dt.timedelta(days=1)}"""


def get_schema(con):
    rows = con.execute("""
        SELECT t.table_type, c.table_name,
               string_agg(c.column_name || ' ' || c.data_type, ', ' ORDER BY c.ordinal_position)
        FROM information_schema.columns c
        JOIN information_schema.tables t USING (table_catalog, table_schema, table_name)
        WHERE c.table_schema = 'main' GROUP BY ALL ORDER BY 1 DESC, 2""").fetchall()
    listing = "\n".join(f"{'view ' if kind == 'VIEW' else 'table'} {name}({cols})" for kind, name, cols in rows)
    return f"{listing}\n\n-- Definitions of the clean views:\n{VIEWS_SQL}"


def run_tool(call, con, results):
    """Run one tool call. Returns (content for the model, is_error, final contract dict or None)."""
    args = call.input
    if call.name == "get_schema":
        return get_schema(con), False, None
    if call.name == "run_sql":
        try:
            res = execute_sql(args["sql"], con)
        except Exception as e:
            return f"Error: {e}", True, None
        results.append({"sql": args["sql"], **res})
        return {"result_id": len(results) - 1, "columns": res["columns"], "rows": res["rows"][:ROWS_SHOWN],
                "row_count": len(res["rows"])}, False, None
    if call.name == "final_answer":
        ids = list(dict.fromkeys(args["result_ids"]))
        bad = [i for i in ids if not 0 <= i < len(results)]
        if bad:
            return f"Error: result_ids {bad} do not exist. Valid ids: 0..{len(results) - 1}.", True, None
        if args["status"] == "answered" and not ids:
            return "Error: an answered question needs the result_ids that hold its figures.", True, None
        final = {"status": args["status"], "answer": args["answer"],
                 "tables": [{"columns": results[i]["columns"], "rows": results[i]["rows"]} for i in ids],
                 "sql": [results[i]["sql"] for i in ids], "assumptions": args["assumptions"]}
        return "Done.", False, final
    return f"Error: unknown tool {call.name}", True, None


def give_up(answer):
    return {"status": "unanswerable", "answer": answer, "tables": [], "sql": [], "assumptions": []}


def answer_question(question: str, as_of: str) -> dict:
    started = time.monotonic()
    con = connect(as_of)
    client = anthropic.Anthropic(timeout=60, max_retries=2)
    system = (HERE / "rules.md").read_text() + "\n\n" + date_windows(as_of)
    messages = [{"role": "user", "content": question}]
    results = []  # every successful run_sql result, indexed by result_id
    for step in range(MAX_STEPS):
        if time.monotonic() - started > DEADLINE_S:
            return give_up("I could not finish within the time limit.")
        response = client.beta.messages.create(
            model=MODEL, max_tokens=16000, system=system, tools=TOOLS, messages=messages,
            output_config={"effort": EFFORT}, cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        u = response.usage
        log(f"[step {step}] model={response.model} stop={response.stop_reason} in={u.input_tokens} cached={u.cache_read_input_tokens} "
            f"created={u.cache_creation_input_tokens} out={u.output_tokens}")
        if response.stop_reason == "refusal":
            return {**give_up("I can't help with that request."), "status": "declined"}
        messages.append({"role": "assistant", "content": response.content})
        calls = [b for b in response.content if b.type == "tool_use"]
        if not calls:  # the model answered in plain text; it must use final_answer
            messages.append({"role": "user", "content": "Finish by calling the final_answer tool."})
            continue
        tool_results = []
        for call in calls:
            log(f"  -> {call.name} {call.input}")
            trace("tool_call", name=call.name, args=call.input)
            content, is_error, final = run_tool(call, con, results)
            trace("tool_result", name=call.name, content=content)
            if final:
                return final
            tool_results.append({"type": "tool_result", "tool_use_id": call.id, "is_error": is_error,
                                 "content": content if isinstance(content, str) else to_json(content)})
        messages.append({"role": "user", "content": tool_results})
    return give_up("I could not finish within the step limit.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--question", required=True)
    ap.add_argument("--as-of", required=True)
    a = ap.parse_args()
    outcome = {}

    def work():
        try:
            outcome["result"] = answer_question(a.question, a.as_of)
        except Exception as e:                  # always emit valid JSON, but keep the traceback for you
            log(traceback.format_exc())
            outcome["result"] = give_up(f"Internal error: {e}")

    worker = threading.Thread(target=work, daemon=True)  # daemon: a hung API call dies with the process
    worker.start()
    worker.join(HARD_LIMIT_S)
    print(to_json(outcome.get("result") or give_up("I could not finish within the time limit.")))


if __name__ == "__main__":
    main()
