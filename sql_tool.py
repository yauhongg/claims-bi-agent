"""The SQL tool. The agent and run_sql.py both call execute_sql, so they share one guard.

Safety layers, strongest first:
1. The sensitive column never enters the session. connect() copies the database into memory
   without it, then detaches the file, so no query can read it in any form.
2. DuckDB's own parser must see exactly one SELECT statement: no writes, DDL, COPY, ATTACH, PRAGMA, SET.
3. File access and settings are locked after setup: no read_csv, getenv or changing them back.
4. A query that names the column gets a clear refusal, so the agent knows to answer "declined".
The file itself is attached read-only, so it cannot be changed even by accident.
Queries may not read the system clock either: "today" is the as-of date, never the machine's date.
"""
import datetime as dt
import re
from pathlib import Path

import duckdb

from contract import db_path

DENIED_COLUMNS = {"diagnosis_note"}
SYSTEM_CLOCK = re.compile(r"\b(current_date|current_time|current_timestamp|localtime|localtimestamp|"
                          r"transaction_timestamp|get_current_\w+)\b|\b(now|today)\s*\(", re.IGNORECASE)
VIEWS_SQL = Path(__file__).with_name("views.sql").read_text()


def connect(as_of=None):
    """Open a session over CLAIMS_DB with the clean views. as_of (YYYY-MM-DD) is "today" for the
    views; run_sql.py passes none."""
    # ponytail: copies the whole database into memory (fine for MBs); for a big database use a
    # database user or view without the column instead.
    con = duckdb.connect()
    path = db_path().replace("'", "''")  # escape quotes for the SQL string literal
    con.execute(f"ATTACH '{path}' AS src (READ_ONLY)")
    for (table,) in con.execute("SELECT table_name FROM duckdb_tables() WHERE database_name = 'src'").fetchall():
        cols = con.execute("SELECT column_name FROM duckdb_columns() WHERE database_name = 'src' AND table_name = ? "
                           "ORDER BY column_index", [table]).fetchall()
        keep = ", ".join(f'"{c}"' for (c,) in cols if c.lower() not in DENIED_COLUMNS)
        con.execute(f'CREATE TABLE "{table}" AS SELECT {keep} FROM src."{table}"')
    con.execute("DETACH src")
    con.execute(VIEWS_SQL)
    if as_of:
        con.execute(f"SET VARIABLE as_of = DATE '{dt.date.fromisoformat(as_of)}'")  # fromisoformat rejects non-dates
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def execute_sql(sql: str, con=None) -> dict:
    """Run one statement through the guard. Returns {"columns": [...], "rows": [[...], ...]}.
    Raises with a clear message if the statement is refused or fails."""
    lowered = sql.lower()
    for col in DENIED_COLUMNS:
        if col in lowered:
            raise PermissionError(f"{col} is a sensitive column and cannot be queried")
    if SYSTEM_CLOCK.search(sql):
        raise PermissionError("do not use the system clock; write the as-of date as a literal, e.g. DATE '2026-11-30'")
    con = con or connect()
    statements = con.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise PermissionError("only a single read-only SELECT statement is allowed")
    cur = con.execute(sql)
    return {"columns": [d[0] for d in cur.description], "rows": [list(r) for r in cur.fetchall()]}
