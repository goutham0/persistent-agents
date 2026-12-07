"""Chapter 3 companion: the pull-the-plug test for Scout with a step journal.

Runs many Scout tasks, kills each one at random moments (a hard kill, no
cleanup), restarts it with the same task id until it finishes, and then checks
the finished task against everything that escaped while it was running.

The check that matters is consistency: every alert the team received must be
backed by the final verdict for that step. An alert for a step that the
finished task says did not matter is a contradiction, the failure from the
opening story of chapter 3.

Both modes see the same kill schedule:

  journal   Algorithms 3.1 and 3.2: model and tool responses replayed from the journal
  reask     no journal: the unfinished step asks the moody model again

Also reported: duplicate alerts (chapter 4's problem, not solved here) and live
model and tool calls compared with a crash-free run of the same task.

Usage:
    python pull_the_plug.py            # 5 seeds x 40 tasks per mode
    python pull_the_plug.py --quick    # 1 seed x 5 tasks per mode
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
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCOUT = HERE / "scout.py"
MODES = ("journal", "reask")


def run_task(mode: str, seed: int, task: int, steps: int, call_ms: int,
             mean_kill_s: float, max_attempts: int, scratch: Path) -> dict:
    rng = random.Random(f"{seed}-{task}")            # same kills for both modes
    work = scratch / f"{mode}-{seed}-{task}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    task_id = f"task-{seed}-{task}"

    attempts = crashes = 0
    completed = False
    while attempts < max_attempts:
        attempts += 1
        proc = subprocess.Popen([sys.executable, str(SCOUT), mode, task_id, str(work),
                                 str(steps), str(call_ms)],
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
        if "Traceback" in err and "ReplayDivergence" in err:
            raise RuntimeError(f"unexpected divergence: {err}")
        crashes += 1

    db = sqlite3.connect(work / "scout.db")
    row = db.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    db.close()
    state = json.loads(row[0]) if row else {"verdicts": [], "step": 0}
    alerts_file = work / "alerts.log"
    alerts = [json.loads(line) for line in alerts_file.read_text(encoding="utf-8").splitlines()] \
        if alerts_file.exists() else []
    calls_file = work / "calls.log"
    live_calls = len(calls_file.read_text(encoding="utf-8").splitlines()) \
        if calls_file.exists() else 0
    shutil.rmtree(work, ignore_errors=True)

    verdicts = state["verdicts"]
    per_step = Counter(a["step"] for a in alerts)
    contradictions = sum(1 for s in per_step if s < len(verdicts) and not verdicts[s])
    duplicates = sum(n - 1 for n in per_step.values() if n > 1)
    ideal_calls = 1 + 2 * steps + sum(verdicts)     # plan, fetch + assess each, summaries
    return {"mode": mode, "seed": seed, "task": task, "completed": completed,
            "attempts": attempts, "crashes": crashes, "alerts": len(alerts),
            "contradictions": contradictions, "duplicates": duplicates,
            "live_calls": live_calls, "ideal_calls": ideal_calls}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=40)
    parser.add_argument("--steps", type=int, default=12)
    parser.add_argument("--call-ms", type=int, default=20)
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
                 mean_kill_s=args.mean_kill_s, max_attempts=args.max_attempts,
                 scratch=scratch)
            for m in MODES for s in range(args.seeds) for t in range(args.tasks)]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda j: run_task(**j), jobs))
    shutil.rmtree(scratch, ignore_errors=True)

    summary = {}
    for mode in MODES:
        rs = [r for r in results if r["mode"] == mode]
        summary[mode] = {
            "tasks": len(rs),
            "completed": sum(r["completed"] for r in rs),
            "crashes": sum(r["crashes"] for r in rs),
            "mean_crashes_per_task": round(statistics.mean(r["crashes"] for r in rs), 2),
            "alerts": sum(r["alerts"] for r in rs),
            "contradicted_alerts": sum(r["contradictions"] for r in rs),
            "tasks_with_contradiction": sum(r["contradictions"] > 0 for r in rs),
            "duplicate_alerts": sum(r["duplicates"] for r in rs),
            "live_calls_vs_ideal": round(sum(r["live_calls"] for r in rs)
                                         / sum(r["ideal_calls"] for r in rs), 4),
        }
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           "seeds": args.seeds, "tasks_per_seed": args.tasks, "steps": args.steps,
           "call_ms": args.call_ms, "mean_kill_s": args.mean_kill_s,
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    out = HERE / ("results-quick" if args.quick else "results")
    out.mkdir(exist_ok=True)
    (out / "pull_the_plug.json").write_text(
        json.dumps({"environment": env, "summary": summary, "tasks": results}, indent=2),
        encoding="utf-8")
    print(json.dumps({"environment": env, "summary": summary}, indent=2))

    journal = summary["journal"]
    assert journal["completed"] == journal["tasks"], "a journaled task did not finish"
    assert journal["contradicted_alerts"] == 0, "the journal let a decision change"
    print("PASS: every journaled task finished, and no alert was contradicted.")


if __name__ == "__main__":
    main()
