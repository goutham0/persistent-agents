"""Experiment E9: three persistent agents for four simulated weeks under fault injection.

Each case study (Scout, IT onboarding, customer follow-up) runs on two runtimes,
baseline and durable (see sim.py), with twenty seeds. Within a seed, both runtimes
face the same world: the same tasks, people, customers, vendors, deploys, outage,
and upgrade. The fault draws (crash points, lost responses) come from the same
rates but land on different operations, because the runtimes make different
calls. A fault-free run of each study and seed checks the scoring itself. Three
stronger baselines run with faults too: one that sends idempotency keys derived from
the task and effect, one that retries a failed step for about three and a half hours,
and one with both.

    py run_e9.py               # as reported
    py run_e9.py --quick       # one seed, a tenth of the tasks
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import sqlite3
import statistics
import sys
import time
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

from agents import STUDIES
from sim import DAY, NO_FAULTS, Faults, Sim

HERE = Path(__file__).parent
VIOLATIONS = ("duplicate_actions", "unrecorded_actions", "missing_actions", "access_left_open",
              "laptop_not_cancelled", "false_escalation", "early_welcome",
              "email_after_unsubscribe", "reminder_after_reply", "record_disagrees",
              "wrong_outcome")
UNTIL = 60 * DAY


def one_run(job: tuple) -> dict:
    study, build, seed, faulty, scale, flags, options = job
    t0 = time.perf_counter()
    sim = Sim(STUDIES[study], build, seed, Faults() if faulty else NO_FAULTS, scale, flags,
              options)
    sim.run(UNTIL)
    final = sim.rt.final()
    per_task = sim.study.check(final, sim.rt.memories())
    n = len(per_task)
    totals = Counter()
    correct = 0
    wrong_by = Counter()                     # tasks with at least one of each kind of failure
    for f in per_task.values():
        totals.update(f)
        bad = any(f[v] for v in VIOLATIONS) or f["late"] or not f["completed"]
        correct += not bad
        for v in VIOLATIONS:
            wrong_by[v] += bool(f[v])
        wrong_by["failed"] += bool(f["failed"])
        wrong_by["late"] += bool(f["late"])
        wrong_by["bad_memory"] += bool(f["bad_memories"])
    lost = sim.lost_events(final)
    extra = Counter()                        # deliveries beyond the first, by why they were sent
    seen = set()
    for svc in sim.services.values():
        for d in sorted(svc.deliveries, key=lambda d: d["t"]):
            k = (d["task"], d["logical"])
            if k in seen and svc.mode != "natural":
                extra[d["cause"]] += 1
            seen.add(k)
    c = sim.c
    row = {
        "study": study, "build": build, "seed": seed, "faults": faulty, "tasks": n,
        "variant": "no-shipped-flag" if "shipped" not in flags else "+".join(options),
        "correct_pct": 100 * correct / n,
        "completed_pct": 100 * totals["completed"] / n,
        "failed_pct": 100 * totals["failed"] / n,
        "late_pct": 100 * totals["late"] / n,
        "unfinished_pct": 100 * (n - totals["completed"] - totals["failed"]) / n,
        "per_1000": {k: 1000 * totals[k] / n for k in VIOLATIONS},
        "tasks_with_pct": {k: 100 * v / n for k, v in wrong_by.items()},
        "lost_events_per_1000": {k: 1000 * v / n for k, v in lost.items()},
        "repeat_deliveries_per_1000_by_cause": {k: 1000 * v / n for k, v in extra.items()},
        "outcomes": {k[8:]: v for k, v in totals.items() if k.startswith("outcome_")},
        "bad_memories_per_100": (100 * totals["bad_memories"] / totals["memories"]
                                 if totals["memories"] else 0.0),
        "memories": totals["memories"],
        "model_calls_per_task": c["model_calls"] / n,
        "tokens_per_task": (c["tokens_in"] + c["tokens_out"]) / n,
        "wasted_calls_per_task": c["wasted_calls"] / n,
        "steps_per_task": c["steps"] / n,
        "attempts_per_task": c["attempts"] / n,
        "crashes_per_task": c["crashes"] / n,
        "deploy_kills": c["deploy_kills"],
        "held_per_1000": 1000 * c["held"] / n,
        "held_already_delivered": c["held_already_delivered"],
        "person_checks": c["person_checks"],
        "reconciled_per_1000": 1000 * c["doubt_reconcile"] / n,
        "resent_per_1000": 1000 * c["doubt_resend"] / n,
        "backoffs_per_1000": 1000 * c["backoffs"] / n,
        "failed_reasons": {k[7:]: v for k, v in c.items() if k.startswith("failed_")
                           and k != "failed_tasks"},
        "steps_mixed_versions": c["steps_mixed_versions"],
        "tasks_on_both_versions": sum(1 for v in sim.task_versions.values() if len(v) > 1),
        "calls_per_completed_task": c["model_calls"] / max(1, totals["completed"]),
        "crashes_per_100_attempts": 100 * c["crashes"] / max(1, c["attempts"]),
        "steps_finished_on_old_version": len(getattr(sim.rt, "old_version_steps", ())),
        "divergences": c["divergences"],
        "event_refusals_per_1000": 1000 * c["event_refusals"] / n,
        "store_rows_per_task": {k: v / n for k, v in sim.rt.store_rows().items()},
        "wall_s": round(time.perf_counter() - t0, 1),
    }
    return row


T95 = {2: 12.706, 3: 4.303, 4: 3.182, 5: 2.776, 6: 2.571, 7: 2.447, 8: 2.365, 9: 2.306,
       10: 2.262, 11: 2.228, 12: 2.201, 13: 2.179, 14: 2.160, 15: 2.145, 16: 2.131,
       17: 2.120, 18: 2.110, 19: 2.101, 20: 2.093, 21: 2.086, 25: 2.064, 30: 2.045}


def ci95(xs: list[float]) -> tuple[float, float]:
    m = statistics.mean(xs)
    if len(xs) < 2:
        return m, 0.0
    t = T95.get(len(xs), 1.96)
    return m, t * statistics.stdev(xs) / math.sqrt(len(xs))


def flatten(row: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, dict):
            out.update(flatten(v, f"{prefix}{k}."))
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[f"{prefix}{k}"] = v
    return out


def summarize(rows: list[dict]) -> list[dict]:
    groups: dict = {}
    for r in rows:
        groups.setdefault((r["study"], r["build"], r["faults"], r["variant"]), []).append(r)
    out = []
    for (study, build, faulty, variant), rs in sorted(groups.items()):
        flat = [flatten(r) for r in rs]
        keys = sorted(set().union(*flat))
        stats = {}
        for k in keys:
            if k in ("seed",):
                continue
            m, h = ci95([f.get(k, 0.0) for f in flat])
            stats[k] = {"mean": round(m, 4), "ci95": round(h, 4)}
        out.append({"study": study, "build": build, "faults": faulty, "variant": variant,
                    "seeds": len(rs),
                    "stats": stats})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--studies", nargs="+", default=list(STUDIES))
    ap.add_argument("--procs", type=int, default=10)
    a = ap.parse_args()
    if a.quick:
        a.seeds, a.scale = 1, 0.1
    both = ("cancel", "shipped")
    jobs = [(s, b, seed, True, a.scale, both, ()) for s in a.studies
            for b in ("baseline", "durable") for seed in range(a.seeds)]
    jobs += [(s, b, seed, False, a.scale, both, ()) for s in a.studies
             for b in ("baseline", "durable") for seed in range(a.seeds)]
    if "onboarding" in a.studies:            # sensitivity: an endpoint that keeps only cancels
        jobs += [("onboarding", "baseline", seed, f, a.scale, ("cancel",), ())
                 for seed in range(a.seeds) for f in (True, False)]
    for opts in (("keys",), ("patient",), ("keys", "patient")):   # stronger baselines
        jobs += [(s, "baseline", seed, True, a.scale, both, opts) for s in a.studies
                 for seed in range(a.seeds)]
    t0 = time.perf_counter()
    with Pool(min(a.procs, len(jobs))) as pool:
        rows = []
        for r in pool.imap_unordered(one_run, jobs):
            rows.append(r)
            print(f"{r['study']:10s} {r['build']:8s} {r['variant'][:8]:8s} seed {r['seed']} "
                  f"{'faults' if r['faults'] else 'clean '} correct {r['correct_pct']:6.2f}% "
                  f"calls/task {r['model_calls_per_task']:6.2f} ({r['wall_s']} s)", flush=True)
    rows.sort(key=lambda r: (r["study"], r["build"], r["variant"], not r["faults"], r["seed"]))
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "seeds": a.seeds, "scale": a.scale,
           "run_minutes": round((time.perf_counter() - t0) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S"), "faults": Faults().__dict__}
    suffix = "_quick" if a.quick else ""
    (out / f"e9_runs{suffix}.json").write_text(json.dumps({"environment": env, "runs": rows},
                                                          indent=1, default=str))
    (out / f"e9_summary{suffix}.json").write_text(json.dumps(
        {"environment": env, "groups": summarize(rows)}, indent=1, default=str))
    print(f"done in {env['run_minutes']} min")
    return 0


if __name__ == "__main__":
    sys.exit(main())
