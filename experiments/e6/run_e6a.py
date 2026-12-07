"""Experiment E6, part A: does memory stay consistent with the task when the task crashes and retries?

Runs many Scout tasks (scout_memory.py), hard-kills each at random moments,
restarts it with the same task id until it finishes, and then compares the
memory table with the task's final record of what it concluded.

For every step of every finished task:

  correct     a memory row whose claim matches the step's final verdict and severity
  duplicate   correct rows beyond the first
  orphan      a memory row that does not match the step's final conclusion: written
              by an attempt that was later abandoned (a rewind) and never cleaned up
  missing     the step's final verdict says the source matters, but no correct row exists

All three modes see the same kill schedule (seeded by seed and task).

Usage:
    python run_e6a.py              # 5 seeds x 100 tasks per mode
    python run_e6a.py --quick      # 1 seed x 5 tasks per mode
"""

import argparse
import json
import os
import platform
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCOUT = HERE / "scout_memory.py"
MODES = ("direct", "keyed", "staged")


def run_task(mode: str, seed: int, task: int, steps: int, call_ms: int, fail_p: float,
             mean_kill_s: float, max_attempts: int, scratch: Path) -> dict:
    rng = random.Random(f"{seed}-{task}")            # same kills for every mode
    work = scratch / f"{mode}-{seed}-{task}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    task_id = f"task-{seed}-{task}"

    attempts = crashes = 0
    completed = False
    while attempts < max_attempts:
        attempts += 1
        proc = subprocess.Popen([sys.executable, str(SCOUT), mode, task_id, str(work),
                                 str(steps), str(call_ms), str(fail_p)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.stdout.readline().strip() != "READY":
            proc.kill()
            raise RuntimeError(proc.stderr.read())
        try:
            proc.wait(timeout=rng.expovariate(1 / mean_kill_s))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        err = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        if proc.returncode == 0:
            completed = True
            break
        if "Traceback" in err and "KeyboardInterrupt" not in err:
            raise RuntimeError(f"unexpected error in {mode} {task_id}: {err}")
        crashes += 1

    db = sqlite3.connect(work / "scout.db")
    state = json.loads(db.execute("SELECT state FROM tasks WHERE task_id = ?",
                                  (task_id,)).fetchone()[0])
    rows = db.execute("SELECT step, claim FROM memories").fetchall()
    rewinds = db.execute("SELECT COUNT(*) FROM step_journal WHERE kind = 'tool'").fetchone()[0] \
        - steps
    db.close()
    shutil.rmtree(work, ignore_errors=True)

    by_step = defaultdict(list)
    for step, claim in rows:
        by_step[step].append(claim)
    correct = duplicates = orphans = missing = 0
    for s, verdict in enumerate(state["verdicts"]):
        expected = (f"Company {s + 1} changed pricing for large teams "
                    f"(severity {verdict['severity']})") if verdict["matters"] else None
        good = sum(1 for c in by_step[s] if c == expected)
        orphans += sum(1 for c in by_step[s] if c != expected)
        correct += min(good, 1)
        duplicates += max(0, good - 1)
        missing += 1 if expected and good == 0 else 0
    return {"mode": mode, "seed": seed, "task": task, "completed": completed,
            "attempts": attempts, "crashes": crashes, "retried_steps": rewinds,
            "memories": len(rows), "should_remember": sum(v["matters"] for v in state["verdicts"]),
            "correct": correct, "duplicates": duplicates, "orphans": orphans,
            "missing": missing}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--steps", type=int, default=12)
    parser.add_argument("--call-ms", type=int, default=20)
    parser.add_argument("--fail-p", type=float, default=0.2)
    parser.add_argument("--mean-kill-s", type=float, default=0.25)
    parser.add_argument("--max-attempts", type=int, default=200)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    if args.quick:
        args.seeds, args.tasks = 1, 5

    scratch = HERE / ".scratch"
    shutil.rmtree(scratch, ignore_errors=True)
    clock = time.perf_counter()
    jobs = [dict(mode=m, seed=s, task=t, steps=args.steps, call_ms=args.call_ms,
                 fail_p=args.fail_p, mean_kill_s=args.mean_kill_s,
                 max_attempts=args.max_attempts, scratch=scratch)
            for m in MODES for s in range(args.seeds) for t in range(args.tasks)]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda j: run_task(**j), jobs))
    shutil.rmtree(scratch, ignore_errors=True)

    summary = {}
    for mode in MODES:
        rs = [r for r in results if r["mode"] == mode]
        per_seed = defaultdict(list)
        for r in rs:
            per_seed[r["seed"]].append(r)
        summary[mode] = {
            "tasks": len(rs),
            "completed": sum(r["completed"] for r in rs),
            "crashes": sum(r["crashes"] for r in rs),
            "mean_crashes_per_task": round(statistics.mean(r["crashes"] for r in rs), 2),
            "retried_steps": sum(r["retried_steps"] for r in rs),
            "should_remember": sum(r["should_remember"] for r in rs),
            "memory_rows": sum(r["memories"] for r in rs),
            "correct": sum(r["correct"] for r in rs),
            "duplicates": sum(r["duplicates"] for r in rs),
            "orphans": sum(r["orphans"] for r in rs),
            "missing": sum(r["missing"] for r in rs),
            "tasks_with_bad_memory": sum((r["duplicates"] + r["orphans"] + r["missing"]) > 0
                                         for r in rs),
            "bad_rows_per_100_memories_by_seed": [
                round(100 * sum(r["duplicates"] + r["orphans"] for r in g)
                      / max(1, sum(r["memories"] for r in g)), 2)
                for _, g in sorted(per_seed.items())],
        }
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           **{k: v for k, v in vars(args).items() if k != "quick"},
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    out = HERE / ("results-quick" if args.quick else "results")
    out.mkdir(exist_ok=True)
    (out / "e6a_summary.json").write_text(
        json.dumps({"environment": env, "summary": summary, "tasks": results}, indent=2),
        encoding="utf-8")
    print(json.dumps({"environment": env, "summary": summary}, indent=2))

    staged = summary["staged"]
    assert staged["completed"] == staged["tasks"], "a staged task did not finish"
    assert staged["duplicates"] == staged["orphans"] == staged["missing"] == 0, \
        "staged memory disagrees with the task's final record"
    print("PASS: with staged memory writes, every memory matches the task's final record.")


if __name__ == "__main__":
    main()
