"""Which effects the baseline runtime delivered more than once, and why (chapter 9).

Reruns the baseline with faults for every study and seed, and counts deliveries
beyond the first by receiver, effect, and the reason the step was running again
(a crash, or a step that failed on a lost or refused response and was retried). Receivers that upsert on
a natural key are left out: a repeat there changes nothing.

    py duplicates.py            # 20 seeds, about 30 seconds
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

from agents import STUDIES
from sim import DAY, Faults, Sim

HERE = Path(__file__).parent


def effect_name(logical: str) -> str:
    """alert:3 -> alert, approval:1:request -> approval, account:erp -> account:erp."""
    head = logical.split(":")[0]
    return logical if head in ("account", "deprov", "ticket", "mgr", "laptop") else head


def one(job: tuple) -> tuple:
    study, seed = job
    sim = Sim(STUDIES[study], "baseline", seed, Faults(), 1.0, ("cancel", "shipped"))
    sim.run(60 * DAY)
    n = len(sim.rt.final())
    extra, seen = Counter(), set()
    for svc in sim.services.values():
        if svc.mode == "natural":
            continue
        for d in sorted(svc.deliveries, key=lambda d: d["t"]):
            k = (d["task"], d["logical"])
            if k in seen:
                extra[f"{svc.name}|{effect_name(d['logical'])}|{d['cause']}"] += 1
            seen.add(k)
    return study, n, extra


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=20)
    a = ap.parse_args()
    jobs = [(s, seed) for s in STUDIES for seed in range(a.seeds)]
    totals: dict = {}
    with Pool(10) as pool:
        for study, n, extra in pool.imap_unordered(one, jobs):
            t = totals.setdefault(study, {"tasks": 0, "extra": Counter()})
            t["tasks"] += n
            t["extra"].update(extra)
    out = {}
    for study, t in totals.items():
        rows = Counter()
        for k, v in t["extra"].items():
            svc, name, cause = k.split("|")
            rows[(svc, name, "all")] += v
            rows[(svc, name, cause)] += v
        table = []
        for (svc, name, cause), v in sorted(rows.items(), key=lambda kv: -kv[1]):
            if cause == "all":
                table.append({"receiver": svc, "effect": name,
                              "per_1000": round(1000 * v / t["tasks"], 1),
                              "after_crash_per_1000": round(1000 * rows[(svc, name, "crash")] / t["tasks"], 1),
                              "after_failed_step_per_1000": round(1000 * rows[(svc, name, "error")] / t["tasks"], 1)})
        out[study] = {"tasks": t["tasks"], "seeds": a.seeds, "repeats": table}
        print(f"== {study} ({t['tasks']} tasks over {a.seeds} seeds)")
        for r in table:
            print(f"  {r['receiver']:12s} {r['effect']:20s} {r['per_1000']:6.1f} per 1,000 "
                  f"(crash {r['after_crash_per_1000']}, failed step {r['after_failed_step_per_1000']})")
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "e9_duplicates.json").write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
