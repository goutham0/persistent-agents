"""Experiment E2: how often should an agent save its state, and in what form?

Compares four ways of saving progress under random hard kills:

  snapshot-N   the whole state after every N steps (N = 1, 2, 5, 10)
  journal      one appended row per step, replayed on restart

plus `none` (no saved state), which runs only in the crash-free baseline to
measure what the saving costs.

Method
  1. Baseline: run every strategy with no crashes. This gives the ideal task
     time T, the cost of each save, and the bytes each strategy writes.
  2. Crash runs: for each crash level, kill the agent after an exponential
     delay with mean MTBF = ratio x T, restart it with the same task id, and
     repeat until the task completes or the restart budget runs out.
  3. Every configuration is repeated over several seeds. Per-seed means are
     combined into a mean and a 95% confidence interval (Student's t).
  4. Young's first-order rule, interval = sqrt(2 x save cost x MTBF), is
     evaluated with the measured save cost so the best measured N can be
     compared with the classic prediction.

Usage:
    python run_e2.py            # full run
    python run_e2.py --quick    # small smoke test
"""

import argparse
import csv
import json
import math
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
CRASH_STRATEGIES = ("snapshot-10", "snapshot-5", "snapshot-2", "snapshot-1", "journal")
BASELINE_STRATEGIES = ("none",) + CRASH_STRATEGIES

T_CRIT = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447,
          7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228, 14: 2.145, 19: 2.093}


@dataclass
class TaskResult:
    strategy: str
    ratio: float | None          # MTBF as a multiple of T; None = no crashes
    seed: int
    task: int
    completed: bool
    attempts: int
    crashes: int
    model_calls: int             # plan + step calls actually started
    ideal_calls: int             # 1 plan + one call per step
    uptime_s: float              # READY to exit, summed over attempts
    startup_s: float             # process start to READY, summed over attempts
    work_s: float | None         # loop time of the final attempt
    writes: int                  # durable writes (commits), all attempts
    bytes_written: int           # payload bytes handed to the database, all attempts
    write_s: float               # time spent in durable writes, all attempts
    db_bytes: int                # size of the database file at the end
    resumes: int                 # starts that recovered at least one step
    resume_load_s: float | None  # mean time to load or replay, over those starts


def read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def run_task(strategy: str, ratio: float | None, mtbf_s: float | None, seed: int,
             task: int, steps: int, step_ms: int, note_bytes: int,
             max_attempts: int, scratch: Path) -> TaskResult:
    rng = random.Random(f"{seed}-{task}-{ratio}")   # same kill schedule for every strategy
    task_dir = scratch / f"{strategy}-{ratio}-{seed}-{task}"
    if task_dir.exists():
        shutil.rmtree(task_dir)
    task_dir.mkdir(parents=True)

    attempts = crashes = 0
    completed = False
    work_s = None
    uptime = startup = 0.0

    while attempts < max_attempts:
        attempts += 1
        launched = time.perf_counter()
        proc = subprocess.Popen(
            [sys.executable, str(AGENT), strategy, f"task-{task}", str(task_dir),
             str(steps), str(step_ms), str(note_bytes)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        if proc.stdout.readline().strip() != "READY":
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
        err = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()

        if proc.returncode == 0:
            completed = True
            for line in out.splitlines():
                if line.startswith("DONE "):
                    work_s = float(line.split()[1])
            break
        if mtbf_s is None:
            raise RuntimeError(f"agent failed without a crash: {err}")
        crashes += 1

    calls = len(read_lines(task_dir / "exec.log"))
    io = [line.split() for line in read_lines(task_dir / "io.log")]
    loads = [line.split() for line in read_lines(task_dir / "resume.log")]
    recovered = [float(s) for s, n in loads if int(n) > 0]
    db = task_dir / "scout.db"
    result = TaskResult(
        strategy, ratio, seed, task, completed, attempts, crashes, calls, steps + 1,
        uptime, startup, work_s,
        writes=len(io),
        bytes_written=sum(int(b) for b, _ in io),
        write_s=sum(float(s) for _, s in io),
        db_bytes=db.stat().st_size if db.exists() else 0,
        resumes=len(recovered),
        resume_load_s=statistics.mean(recovered) if recovered else None,
    )
    shutil.rmtree(task_dir, ignore_errors=True)
    return result


def mean_ci(values: list[float]) -> tuple[float, float]:
    """Mean and half-width of the 95% confidence interval."""
    if not values:
        return float("nan"), float("nan")
    if len(values) < 2:
        return values[0], float("nan")
    t = T_CRIT.get(len(values) - 1, 1.96)
    return statistics.mean(values), t * statistics.stdev(values) / len(values) ** 0.5


def summarize(results: list[TaskResult], seeds: int) -> list[dict]:
    rows = []
    order = {s: i for i, s in enumerate(BASELINE_STRATEGIES)}
    keys = sorted({(r.strategy, r.ratio) for r in results},
                  key=lambda k: (k[1] is not None, -(k[1] or 0), order[k[0]]))
    for strategy, ratio in keys:
        group = [r for r in results if r.strategy == strategy and r.ratio == ratio]
        per_seed = [[r for r in group if r.seed == s] for s in range(seeds)]
        per_seed = [g for g in per_seed if g]

        def seed_means(fn, only_completed=False):
            out = []
            for g in per_seed:
                vals = [fn(r) for r in g if (r.completed or not only_completed)]
                vals = [v for v in vals if v is not None]
                if vals:
                    out.append(statistics.mean(vals))
            return out

        metrics = {
            "completion_pct": [100 * sum(r.completed for r in g) / len(g) for g in per_seed],
            "calls_vs_ideal": seed_means(lambda r: r.model_calls / r.ideal_calls),
            "crashes_per_task": seed_means(lambda r: r.crashes),
            "run_time_to_finish_s": seed_means(lambda r: r.uptime_s, only_completed=True),
            "writes_per_task": seed_means(lambda r: r.writes),
            "kb_written_per_task": seed_means(lambda r: r.bytes_written / 1024),
            "kb_stored_at_end": seed_means(lambda r: r.db_bytes / 1024, only_completed=True),
            "ms_per_write": seed_means(lambda r: 1000 * r.write_s / r.writes if r.writes else None),
            "resume_load_ms": seed_means(lambda r: None if r.resume_load_s is None
                                         else 1000 * r.resume_load_s),
        }
        if ratio is None:
            metrics["work_s"] = seed_means(lambda r: r.work_s)
        row = {"strategy": strategy, "mtbf_ratio": ratio, "tasks": len(group)}
        for name, vals in metrics.items():
            m, h = mean_ci(vals)
            row[name] = round(m, 5)
            row[name + "_ci95"] = round(h, 5)
        rows.append(row)
    return rows


def young_estimates(summary: list[dict], ideal_t: float, steps: int, ratios) -> list[dict]:
    """Young (1974): best interval between checkpoints ~ sqrt(2 x save cost x MTBF)."""
    base = {r["strategy"]: r for r in summary if r["mtbf_ratio"] is None}
    step_s = ideal_t / (steps + 1)
    save_s = base["snapshot-1"]["ms_per_write"] / 1000
    out = []
    for ratio in ratios:
        mtbf = ratio * ideal_t
        interval = math.sqrt(2 * save_s * mtbf)
        crash_rows = [r for r in summary if r["mtbf_ratio"] == ratio
                      and r["strategy"].startswith("snapshot-")]
        best = min(crash_rows, key=lambda r: r["run_time_to_finish_s"])
        out.append({"mtbf_ratio": ratio, "mtbf_s": round(mtbf, 4),
                    "save_ms": round(1000 * save_s, 3), "step_ms": round(1000 * step_s, 3),
                    "young_interval_s": round(interval, 4),
                    "young_interval_steps": round(interval / step_s, 2),
                    "fastest_measured": best["strategy"]})
    return out


def run_batch(jobs, workers):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda j: run_task(**j), jobs))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="tiny smoke test")
    parser.add_argument("--steps", type=int, default=40)
    parser.add_argument("--step-ms", type=int, default=25)
    parser.add_argument("--note-bytes", type=int, default=2000)
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=20, help="tasks per seed per configuration")
    parser.add_argument("--max-attempts", type=int, default=50)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--ratios", type=float, nargs="+", default=[2.0, 1.0, 0.5])
    parser.add_argument("--out", type=Path, default=HERE / "results")
    args = parser.parse_args()
    if args.quick:
        args.seeds, args.tasks, args.ratios, args.out = 2, 3, [1.0], HERE / "results-quick"

    scratch = HERE / ".scratch"
    shutil.rmtree(scratch, ignore_errors=True)
    args.out.mkdir(parents=True, exist_ok=True)
    common = dict(steps=args.steps, step_ms=args.step_ms, note_bytes=args.note_bytes,
                  max_attempts=args.max_attempts, scratch=scratch)

    clock = time.perf_counter()
    print("baseline: no crashes", flush=True)
    baseline = run_batch([dict(strategy=v, ratio=None, mtbf_s=None, seed=s, task=t, **common)
                          for v in BASELINE_STRATEGIES for s in range(args.seeds)
                          for t in range(args.tasks)], args.workers)
    ideal_t = statistics.median(r.work_s for r in baseline if r.strategy == "none")
    print(f"ideal task time T = {ideal_t:.3f} s", flush=True)

    results = list(baseline)
    for ratio in args.ratios:
        mtbf = ratio * ideal_t
        print(f"crash level: MTBF = {ratio} x T = {mtbf:.3f} s", flush=True)
        results += run_batch([dict(strategy=v, ratio=ratio, mtbf_s=mtbf, seed=s, task=t, **common)
                              for v in CRASH_STRATEGIES for s in range(args.seeds)
                              for t in range(args.tasks)], args.workers)

    summary = summarize(results, args.seeds)
    young = young_estimates(summary, ideal_t, args.steps, args.ratios)
    env = {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "steps": args.steps, "step_ms": args.step_ms, "note_bytes": args.note_bytes,
        "seeds": args.seeds, "tasks_per_seed": args.tasks,
        "max_attempts": args.max_attempts, "workers": args.workers,
        "ideal_task_s": round(ideal_t, 5),
        "run_minutes": round((time.perf_counter() - clock) / 60, 2),
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    with open(args.out / "e2_tasks.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(results[0])))
        writer.writeheader()
        writer.writerows(asdict(r) for r in results)
    (args.out / "e2_summary.json").write_text(
        json.dumps({"environment": env, "summary": summary, "young": young}, indent=2),
        encoding="utf-8")

    print(json.dumps(env, indent=2))
    for row in summary:
        print({k: v for k, v in row.items() if not k.endswith("_ci95")})
    for row in young:
        print(row)
    shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    main()
