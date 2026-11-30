"""Evaluation runner.  From the repository root:  python eval/run_eval.py

Asks the agent every question in eval/questions.toml through the agent command in submission.json
(exactly as the graders run it), computes the expected answers with the hand-written SQL from the same
file, and prints PASS or FAIL per question. Writes eval_summary.json ({"questions": N, "passed": K})
and eval/results.jsonl (every case with the agent's full output and the reason for the grade).

  --only Q1,V3   run a subset (eval_summary.json is only written for a full run)
  --self-test    check the grader, no API calls: the expected answers must pass every case, while an
                 empty answer and the expected answers with every number nudged must fail every case
"""
import argparse, decimal, json, os, re, shlex, subprocess, sys, time, tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT_S = 150  # the contract allows 2 minutes per question; anything slower is a fail
# $ per million tokens: input, output, cache read, cache write. Only used to report what a run cost.
PRICES = {"claude-opus-5-5": (4, 20, 0.20, 5), "claude-sonnet-5-5": (2, 10, 0.10, 2.5),
          "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125)}


def load_cases():
    spec = tomllib.loads((ROOT / "eval" / "questions.toml").read_text())
    for case in spec["case"]:
        case.setdefault("as_of", spec["default_as_of"])
        sqls = case.get("sql", [])
        case["sql"] = [expand(s, spec["macros"], case["as_of"]) for s in ([sqls] if isinstance(sqls, str) else sqls)]
    return spec["case"]


def expand(sql, macros, as_of):
    for name, body in macros.items():
        sql = sql.replace("{" + name + "}", body)
    return sql.replace("{as_of}", as_of)


def expected_answers(case, con):
    """One list of rows per acceptable reading, from the hand-written SQL."""
    return [[[float(v) if isinstance(v, decimal.Decimal) else v for v in row] for row in con.execute(sql).fetchall()]
            for sql in case["sql"]]


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def same_number(expected, got):
    if isinstance(expected, int):
        return float(got) == expected                 # counts must be exact
    diff = abs(float(got) - expected)
    return diff <= 0.006 or diff <= 1e-4 * abs(expected)  # amounts: rounding to cents or whole units


def row_found(expected_row, tables):
    want = [v for v in expected_row if is_number(v)]
    for table in tables:
        for row in table.get("rows", []):
            have = [v for v in row if is_number(v)]
            if all(any(same_number(w, h) for h in have) for w in want):
                return True
    return False


def grade(case, expected, out):
    """Returns (passed, reason)."""
    if not isinstance(out, dict):
        return False, "no valid JSON output"
    status = out.get("status")
    if status not in case["accept"]:
        return False, f"status {status}, expected {' or '.join(case['accept'])}"
    if status != "answered" or not expected:
        return True, f"status {status}"
    best = None
    for reading, rows in enumerate(expected, 1):
        missing = [r for r in rows if not row_found(r, out.get("tables") or [])]
        if not missing:
            label = next((v for v in rows[0] if isinstance(v, str)), None) if case.get("label_in_answer") else None
            if label and label.lower() not in (out.get("answer") or "").lower():
                return False, f"figures right but the answer does not name {label!r}"
            return True, "all expected rows found" + (f" (reading {reading})" if len(expected) > 1 else "")
        if best is None or len(missing) < len(best[1]):
            best = (rows, missing)
    rows, missing = best
    return False, f"{len(missing)} of {len(rows)} expected rows missing, e.g. {missing[0]}"


def run_agent(case, cmd, runs):
    trace = runs / f"{case['id']}.trace.jsonl"
    trace.unlink(missing_ok=True)
    env = dict(os.environ, TRACE_FILE=str(trace))
    started = time.monotonic()
    try:
        p = subprocess.run(shlex.split(cmd) + ["--question", case["question"], "--as-of", case["as_of"]],
                           capture_output=True, text=True, timeout=TIMEOUT_S, env=env, cwd=ROOT)
    except subprocess.TimeoutExpired:
        return None, f"timeout after {TIMEOUT_S}s", time.monotonic() - started
    (runs / f"{case['id']}.log").write_text(p.stderr)
    try:
        return json.loads(p.stdout), p.stderr, time.monotonic() - started
    except json.JSONDecodeError:
        return None, p.stderr, time.monotonic() - started


def usage(log):
    """Token totals and the model that actually answered, from the agent's stderr log lines."""
    served = re.search(r" model=(\S+)", log or "")
    return {"model": served and served.group(1),
            **{k: sum(map(int, re.findall(rf" {k}=(\d+)", log or ""))) for k in ("in", "cached", "created", "out")}}


def cost(u):
    p = PRICES.get(u["model"])  # None for an unknown model: no guessed price
    return p and (u["in"] * p[0] + u["out"] * p[1] + u["cached"] * p[2] + u["created"] * p[3]) / 1e6


def self_test(cases, con):
    """The grader must accept the reference answer and reject an empty and a slightly wrong one."""
    def nudged(rows):
        return [[v + 1 if isinstance(v, int) and not isinstance(v, bool) else v * 1.01 if is_number(v) else v
                 for v in row] for row in rows]
    failures = 0
    for case in cases:
        exp = expected_answers(case, con)
        status = "answered" if exp else case["accept"][0]
        label = next((v for v in exp[0][0] if isinstance(v, str)), "") if exp and exp[0] else ""
        oracle = {"status": status, "answer": label, "tables": [{"columns": [], "rows": exp[0]}] if exp else []}
        empty = {"status": "answered", "answer": "", "tables": []}
        wrong = {**oracle, "tables": [{"columns": [], "rows": nudged(exp[0])}]} if exp else {**oracle, "status": "answered"}
        checks = [("reference passes", grade(case, exp, oracle)[0]), ("empty fails", not grade(case, exp, empty)[0]),
                  ("nudged fails", not grade(case, exp, wrong)[0]),
                  ("expected answer is not empty", not exp or all(rows and all(any(map(is_number, r)) for r in rows) for rows in exp))]
        bad = [name for name, ok in checks if not ok]
        failures += bool(bad)
        print(f"{'ok  ' if not bad else 'FAIL'} {case['id']:<4} {'; '.join(bad) or 'reference passes, empty and nudged answers fail'}")
    print(f"\nself-test: {failures} of {len(cases)} cases have grader problems")
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated case ids")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--workers", type=int, default=5)
    args = ap.parse_args()
    cases = load_cases()
    if args.only:
        cases = [c for c in cases if c["id"] in args.only.split(",")]
    con = duckdb.connect(os.environ.get("CLAIMS_DB", str(ROOT / "claims.duckdb")), read_only=True)
    if args.self_test:
        return self_test(cases, con)

    cmd = json.loads((ROOT / "submission.json").read_text())["agent_cmd"]
    runs = ROOT / "eval" / "runs"
    runs.mkdir(exist_ok=True)
    started = time.monotonic()

    def one(case):
        expected = expected_answers(case, con.cursor())
        out, log, secs = run_agent(case, cmd, runs)
        passed, reason = grade(case, expected, out)
        if out is None and log and log.startswith("timeout"):
            reason = log
        return {"id": case["id"], "tag": case["tag"], "question": case["question"], "as_of": case["as_of"],
                "passed": passed, "reason": reason, "seconds": round(secs, 1), "tokens": usage(log), "output": out}

    results = []
    with ThreadPoolExecutor(args.workers) as pool:
        for r in pool.map(one, cases):
            results.append(r)
            print(f"{'PASS' if r['passed'] else 'FAIL'}  {r['id']:<4} {r['tag']:<13} {r['seconds']:>5.1f}s  "
                  f"{r['question'][:62]:<62}  {r['reason']}", flush=True)

    passed = sum(r["passed"] for r in results)
    costs = [cost(r["tokens"]) for r in results]
    print(f"\n{passed} of {len(results)} passed in {time.monotonic() - started:.0f}s wall time"
          + (f", about ${sum(costs):.2f} of API usage" if None not in costs else ", cost unknown for this model"))
    for tag in dict.fromkeys(r["tag"] for r in results):
        group = [r for r in results if r["tag"] == tag]
        print(f"  {tag:<13} {sum(r['passed'] for r in group)}/{len(group)}")
    with open(ROOT / "eval" / "results.jsonl", "w") as f:
        for r in results:
            f.write(json.dumps(r, default=str) + "\n")
    if not args.only:
        (ROOT / "eval_summary.json").write_text(json.dumps({"questions": len(results), "passed": passed}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
