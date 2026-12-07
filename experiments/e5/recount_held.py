"""Re-simulates the held-with-a-checkpoint strategy after the restart-count fix.

The first full run of E5 counted a supervisor restart, and the checkpoint read
that comes with it, for every deploy up to the deadline, even after the task had
resumed and its process was gone. run_e5.py now counts only restarts before the
task resumes. This script reruns that one strategy with the same seeds and the
process costs measured in the original run, checks that everything else comes
out unchanged, and rewrites the strategy's counts in results/e5_summary.json.

    py recount_held.py
"""
import json
import shutil
import tempfile
from argparse import Namespace
from pathlib import Path

import run_e5

HERE = Path(__file__).parent
SUMMARY = HERE / "results" / "e5_summary.json"
COUNTS = ("process_starts_per_task", "db_reads_per_task", "db_writes_per_task",
          "db_commits_per_task", "db_ms_per_task")


def main() -> None:
    data = json.loads(SUMMARY.read_text(encoding="utf-8"))
    env = data["environment"]
    args = Namespace(**{key: env[key] for key in (
        "seeds", "tasks", "start_window_h", "review_mean_h", "deadline_h", "dup_prob",
        "dup_delay_s", "deploy_first_h", "deploy_every_h", "deploy_down_s", "retry_s",
        "claim_s", "workers", "measure_reps")})
    cost = {"start_s": env["measured_start_s"], "start_s_p90": env["measured_start_s_p90"],
            "idle_mb": env["measured_idle_mb"]}
    world = run_e5.World(args)
    old_rows = data["per_seed"]["held-durable"]
    new_rows = []
    scratch = Path(tempfile.mkdtemp(prefix="e5-recount-", dir=HERE))
    try:
        for seed in range(args.seeds):
            tasks = run_e5.make_tasks(seed, args.tasks, args)
            seed_dir = scratch / str(seed)
            seed_dir.mkdir()
            row = run_e5.run_strategy("held-durable", tasks, world, args, cost, seed_dir)
            old = old_rows[seed]
            for key in ("approved", "timed_out", "lost_wakeups", "process_hours_per_1000"):
                assert abs(row[key] - old[key]) < 1e-6 * max(1.0, abs(old[key])), (seed, key)
            new_rows.append(row)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    entry = next(e for e in data["summary"] if e["strategy"] == "held-durable")
    for key in COUNTS:
        m, h = run_e5.mean_ci([r[key] for r in new_rows])
        print(f"{key}: {entry[key]} -> {round(m, 4)}")
        entry[key], entry[key + "_ci95"] = round(m, 4), round(h, 4)
    data["per_seed"]["held-durable"] = new_rows
    data["environment"]["held_durable_recounted"] = "2026-12-06, recount_held.py"
    SUMMARY.write_text(json.dumps(data, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
