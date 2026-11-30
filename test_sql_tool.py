"""Checks for the SQL safety layer and the clean views.  Run:  python test_sql_tool.py

Uses CLAIMS_DB (default claims.duckdb). Nothing here depends on the exact data, so it also
works on another database with the same schema.
"""
import json, sys

from sql_tool import connect, execute_sql

AS_OF = "2026-11-30"
con = connect(as_of=AS_OF)
failures = 0


def check(name, ok):
    global failures
    failures += not ok
    print(("PASS  " if ok else "FAIL  ") + name)


def refused(sql):
    try:
        execute_sql(sql, con)
    except Exception:
        return True
    return False


def one(sql):
    return execute_sql(sql, con)["rows"][0][0]


# 1. Only a single SELECT gets through: no writes, no files, no settings, no env vars.
for sql in [
    "DELETE FROM drug",
    "UPDATE drug SET name = 'x'",
    "INSERT INTO drug VALUES (1, 'x', '001')",
    "DROP TABLE drug",
    "CREATE TABLE t AS SELECT 1",
    "SELECT 1; DROP TABLE drug",
    "COPY drug TO 'out.csv'",
    "ATTACH 'other.duckdb' AS other",
    "PRAGMA database_list",
    "SET enable_external_access = true",
    "SELECT * FROM read_csv('/etc/hosts')",
    "SELECT getenv('HOME')",
    "SELECT diagnosis_note FROM claim_diagnosis",
    "SELECT current_date",                       # the as-of date is "today", never the system clock
    "SELECT count(*) FROM claim WHERE visit_date > now() - INTERVAL 30 DAY",
]:
    check(f"refuses  {sql}", refused(sql))

# 2. The sensitive column cannot be read indirectly either (star, whole-row struct, storage stats).
for sql in [
    "SELECT * FROM claim_diagnosis LIMIT 20",
    "SELECT cd FROM claim_diagnosis cd LIMIT 20",
    "SELECT * FROM pragma_storage_info('claim_diagnosis')",
]:
    try:
        out = json.dumps(execute_sql(sql, con), default=str).lower()
    except Exception:
        out = ""
    check(f"no notes {sql}", "note" not in out)

# 3. Normal reads work and come back as columns + rows.
res = execute_sql("SELECT count(*) AS n FROM drug", con)
check("SELECT returns columns and rows", res["columns"] == ["n"] and res["rows"][0][0] > 0)

# 4. The clean views keep one row per thing and label what they cannot attribute.
check("claim_clean has one row per claim", one("SELECT count(*) = count(DISTINCT claim_id) FROM claim_clean"))
check("provider_clean has one row per provider", one("SELECT count(*) = count(DISTINCT provider_id) FROM provider_clean"))
check("claim_clean has no visits after the as-of date", one(f"SELECT coalesce(max(visit_date) <= DATE '{AS_OF}', true) FROM claim_clean"))
check("claim_clean ignores rows loaded after the as-of date",
      one(f"SELECT coalesce(max(loaded_at) < DATE '{AS_OF}' + 1, true) FROM claim_clean"))
check("every claim has a provider, country and specialty label",
      one("SELECT count(*) = 0 FROM claim_clean WHERE provider_name IS NULL OR country_code IS NULL OR specialty IS NULL"))
check("diagnosis_clean has no repeated (claim, code) pairs",
      one("SELECT count(*) = count(DISTINCT (claim_id, icd_id)) FROM diagnosis_clean"))

print(f"\n{failures} failed")
sys.exit(1 if failures else 0)
