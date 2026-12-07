"""Experiment E1: how much work does a stateless agent lose to crashes?

Compares the stateless loop (Algorithm 1.1 without lines 1, 2, 4, and 9) with
the per-step checkpoint loop (Algorithm 1.1) under random hard kills.

Method
  1. Baseline: run every variant with no crashes to measure the ideal task
     time T and the cost of checkpointing.
  2. Crash runs: for each crash level, kill the agent process after a delay
     drawn from an exponential distribution with mean MTBF = ratio x T,
     then restart it with the same task id. Repeat until the task completes
     or the restart budget runs out.
  3. Every configuration is repeated over several seeds. Per-seed means are
     combined into a mean and a 95% confidence interval (Student's t).

Kills use Popen.kill(), which is TerminateProcess on Windows and SIGKILL on
Linux and macOS: the process gets no chance to clean up.

Usage:
    python run_e1.py                 # full run
    python run_e1.py --quick         # small smoke test
"""

import argparse
import csv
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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE / "agent.py"
VARIANTS = ("stateless", "checkpointed")

# Two-sided 95% Student's t critical values by degrees of freedom.
T_CRIT = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447,
          7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228, 14: 2.145, 19: 2.093}


@dataclass
class TaskResult:
    variant: str
    ratio: float | None          # MTBF as a multiple of T; None = no crashes
    seed: int
    task: int
    completed: bool
    attempts: int
    crashes: int
    model_calls: int             # plan + step calls actually started
    ideal_calls: int             # 1 plan + one call per step
    elapsed_s: float             # wall time from first start to finish or give-up
    uptime_s: float              # time agents spent running (READY to exit), all attempts
    startup_s: float             # time spent starting processes, all attempts
    work_s: float | None         # work time of the final attempt (baseline use)


def run_task(variant: str, ratio: float | None, mtbf_s: float | None, seed: int,
             task: int, steps: int, step_ms: int, max_attempts: int,
             scratch: Path) -> TaskResult:
    rng = random.Random(f"{seed}-{task}-{ratio}")   # same kill schedule for both variants
    task_dir = scratch / f"{variant}-{ratio}-{seed}-{task}"
    if task_dir.exists():
        shutil.rmtree(task_dir)
    task_dir.mkdir(parents=True)

    attempts = crashes = 0
    completed = False
    work_s = None
    uptime = startup = 0.0
    started = time.perf_counter()

    while attempts < max_attempts:
        attempts += 1
        launched = time.perf_counter()
        proc = subprocess.Popen(
            [sys.executable, str(AGENT), variant, f"task-{task}", str(task_dir),
             str(steps), str(step_ms)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        ready = proc.stdout.readline().strip()
        if ready != "READY":
            proc.kill()
            raise RuntimeError(f"agent failed to start: {proc.stderr.read()}")
        ready_at = time.perf_counter()
        startup += ready_at - launched

        try:
            proc.wait(timeout=None if mtbf_s is None else rng.expovariate(1 / mtbf_s))
        except subprocess.TimeoutExpired:
            proc.kill()                 # pull the plug
            proc.wait()
        uptime += time.perf_counter() - ready_at

        out = proc.stdout.read()
        proc.stdout.close()
        proc.stderr.close()

        if proc.returncode == 0:
            completed = True
            for line in out.splitlines():
                if line.startswith("DONE "):
                    work_s = float(line.split()[1])
            break
        crashes += 1

    elapsed = time.perf_counter() - started
    log_path = task_dir / "exec.log"
    calls = len(log_path.read_text(encoding="utf-8").splitlines()) if log_path.exists() else 0
    shutil.rmtree(task_dir, ignore_errors=True)

    return TaskResult(variant, ratio, seed, task, completed, attempts, crashes,
                      calls, steps + 1, elapsed, uptime, startup, work_s)


def mean_ci(values: list[float]) -> tuple[float, float]:
    """Mean and half-width of the 95% confidence interval."""
    if len(values) < 2:
        return (values[0] if values else float("nan")), float("nan")
    t = T_CRIT.get(len(values) - 1, 1.96)
    return statistics.mean(values), t * statistics.stdev(values) / len(values) ** 0.5


def summarize(results: list[TaskResult], seeds: int) -> list[dict]:
    rows = []
    keys = sorted({(r.variant, r.ratio) for r in results},
                  key=lambda k: (k[1] is not None, -(k[1] or 0), VARIANTS.index(k[0])))
    for variant, ratio in keys:
        group = [r for r in results if r.variant == variant and r.ratio == ratio]
        per_seed = {s: [r for r in group if r.seed == s] for s in range(seeds)}
        completion = [100 * sum(r.completed for r in g) / len(g) for g in per_seed.values()]
        call_ratio = [statistics.mean(r.model_calls / r.ideal_calls for r in g) for g in per_seed.values()]
        crashes = [statistics.mean(r.crashes for r in g) for g in per_seed.values()]
        done_uptime = [statistics.mean(r.uptime_s for r in g if r.completed)
                       for g in per_seed.values() if any(r.completed for r in g)]
        startup_each = [statistics.mean(r.startup_s / r.attempts for r in g) for g in per_seed.values()]
        row = {"variant": variant, "mtbf_ratio": ratio, "tasks": len(group)}
        for name, vals in (("completion_pct", completion), ("calls_vs_ideal", call_ratio),
                           ("crashes_per_task", crashes), ("run_time_to_finish_s", done_uptime),
                           ("startup_per_attempt_s", startup_each)):
            m, h = mean_ci(vals)
            row[name] = round(m, 4)
            row[name + "_ci95"] = round(h, 4)
        if ratio is None:
            work = [statistics.mean(r.work_s for r in g if r.work_s is not None) for g in per_seed.values()]
            m, h = mean_ci(work)
            row["work_s"] = round(m, 5)
            row["work_s_ci95"] = round(h, 5)
        rows.append(row)
    return rows


def run_batch(jobs, workers):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda j: run_task(**j), jobs))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="tiny smoke test")
    parser.add_argument("--steps", type=int, default=20)
    parser.add_argument("--step-ms", type=int, default=25)
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=20, help="tasks per seed per configuration")
    parser.add_argument("--max-attempts", type=int, default=50)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--ratios", type=float, nargs="+", default=[4.0, 2.0, 1.0, 0.5, 0.25])
    parser.add_argument("--out", type=Path, default=HERE / "results")
    args = parser.parse_args()
    if args.quick:
        args.seeds, args.tasks, args.ratios, args.out = 2, 3, [1.0, 0.25], HERE / "results-quick"

    scratch = HERE / ".scratch"
    shutil.rmtree(scratch, ignore_errors=True)
    args.out.mkdir(parents=True, exist_ok=True)
    common = dict(steps=args.steps, step_ms=args.step_ms,
                  max_attempts=args.max_attempts, scratch=scratch)

    clock = time.perf_counter()
    print("baseline: no crashes", flush=True)
    baseline = run_batch([dict(variant=v, ratio=None, mtbf_s=None, seed=s, task=t, **common)
                          for v in VARIANTS for s in range(args.seeds) for t in range(args.tasks)],
                         args.workers)
    ideal_t = statistics.median(r.work_s for r in baseline if r.variant == "stateless")
    print(f"ideal task time T = {ideal_t:.3f} s", flush=True)

    results = list(baseline)
    for ratio in args.ratios:
        mtbf = ratio * ideal_t
        print(f"crash level: MTBF = {ratio} x T = {mtbf:.3f} s", flush=True)
        results += run_batch([dict(variant=v, ratio=ratio, mtbf_s=mtbf, seed=s, task=t, **common)
                              for v in VARIANTS for s in range(args.seeds) for t in range(args.tasks)],
                             args.workers)

    summary = summarize(results, args.seeds)
    env = {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "steps": args.steps, "step_ms": args.step_ms, "seeds": args.seeds,
        "tasks_per_seed": args.tasks, "max_attempts": args.max_attempts,
        "workers": args.workers, "ideal_task_s": round(ideal_t, 5),
        "run_minutes": round((time.perf_counter() - clock) / 60, 2),
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    with open(args.out / "e1_tasks.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(results[0])))
        writer.writeheader()
        writer.writerows(asdict(r) for r in results)
    (args.out / "e1_summary.json").write_text(
        json.dumps({"environment": env, "summary": summary}, indent=2), encoding="utf-8")

    print(json.dumps(env, indent=2))
    for row in summary:
        print(row)
    shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    main()
