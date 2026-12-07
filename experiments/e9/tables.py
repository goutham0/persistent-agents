"""Print the result tables of the E9 README (and chapter 9) from results/e9_summary.json.

    py tables.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
STUDIES = [("scout", "Scout"), ("onboarding", "IT onboarding"), ("followup", "Customer follow-up")]

ROWS = [  # (label, stat key, decimals, scale)
    ("Tasks handled correctly (%)", "correct_pct", 1, 1),
    ("Tasks failed (%)", "failed_pct", 2, 1),
    ("Duplicate actions per 1,000 tasks", "per_1000.duplicate_actions", 1, 1),
    ("  of which after a crash", "repeat_deliveries_per_1000_by_cause.crash", 1, 1),
    ("  of which after a failed step", "repeat_deliveries_per_1000_by_cause.error", 1, 1),
    ("Unrecorded actions per 1,000 tasks", "per_1000.unrecorded_actions", 1, 1),
    ("Missing actions per 1,000 tasks", "per_1000.missing_actions", 1, 1),
    ("False escalations per 1,000 tasks", "per_1000.false_escalation", 1, 1),
    ("Laptops not cancelled per 1,000 tasks", "per_1000.laptop_not_cancelled", 1, 1),
    ("Wrong outcomes per 1,000 tasks", "per_1000.wrong_outcome", 1, 1),
    ("Bad memories per 100 memories", "bad_memories_per_100", 2, 1),
    ("Lost events per 1,000 tasks", "lost_events_per_1000.*", 1, 1),
    ("Model calls per completed task", "calls_per_completed_task", 2, 1),
    ("Wasted model calls per task", "wasted_calls_per_task", 3, 1),
    ("Crashes per 100 step attempts", "crashes_per_100_attempts", 2, 1),
    ("Steps killed by deploys, per run", "deploy_kills", 1, 1),
    ("Effects held for a person per 1,000 tasks", "held_per_1000", 1, 1),
    ("Effects reconciled per 1,000 tasks", "reconciled_per_1000", 1, 1),
    ("Effects resent with their key per 1,000 tasks", "resent_per_1000", 1, 1),
    ("Backoffs per 1,000 tasks", "backoffs_per_1000", 1, 1),
    ("Tasks that ran under both versions, per run", "tasks_on_both_versions", 1, 1),
    ("Replay divergences", "divergences", 0, 1),
    ("Journal rows per task", "store_rows_per_task.step_journal", 1, 1),
    ("Ledger rows per task", "store_rows_per_task.effects", 1, 1),
    ("Mailbox rows per task", "store_rows_per_task.events", 2, 1),
]


def get(stats: dict, key: str):
    if key.endswith(".*"):
        pre = key[:-1]
        hits = [v for k, v in stats.items() if k.startswith(pre)]
        if not hits:
            return None
        return {"mean": sum(h["mean"] for h in hits), "ci95": max(h["ci95"] for h in hits)}
    return stats.get(key)


def fmt(v, dec: int) -> str:
    if v is None:
        return "–"
    m, h = v["mean"], v["ci95"]
    if h == 0 or round(h, dec) == 0:
        return f"{m:,.{dec}f}"
    return f"{m:,.{dec}f} ± {h:,.{dec}f}"


def main() -> int:
    s = json.loads((HERE / "results" / "e9_summary.json").read_text())
    groups = {(g["study"], g["build"], g["faults"], g["variant"]): g for g in s["groups"]}
    seeds = s["environment"]["seeds"]
    print(f"Mean ± 95% confidence half-width over {seeds} seeds.\n")
    for study, title in STUDIES:
        cols = [("baseline", False, ""), ("durable", False, ""),
                ("baseline", True, ""), ("durable", True, "")]
        heads = ["Baseline, no faults", "Durable, no faults", "Baseline, faults", "Durable, faults"]
        if study == "onboarding":
            cols += [("baseline", False, "no-shipped-flag"), ("baseline", True, "no-shipped-flag")]
            heads += ["Baseline without shipped flag, no faults",
                      "Baseline without shipped flag, faults"]
        print(f"### {title}\n")
        print("| Measure | " + " | ".join(heads) + " |")
        print("| --- | " + " | ".join("---:" for _ in heads) + " |")
        for label, key, dec, _ in ROWS:
            vals = [get(groups[(study, b, f, v)]["stats"], key) for b, f, v in cols]
            if all(x is None or x["mean"] == 0 for x in vals) and not key.startswith(
                    ("per_1000.duplicate", "correct", "failed", "divergences")):
                continue
            print(f"| {label} | " + " | ".join(fmt(x, dec) for x in vals) + " |")
        print()
    kinds = [("duplicate_actions", "A duplicate action"), ("failed", "Failed"),
             ("unrecorded_actions", "An action the record doesn't show"),
             ("missing_actions", "A missing action"), ("false_escalation", "A false escalation"),
             ("laptop_not_cancelled", "A laptop not cancelled"),
             ("wrong_outcome", "The wrong outcome"), ("bad_memory", "A bad memory (not in the score)")]
    cols = [("scout", ""), ("onboarding", ""), ("followup", ""), ("onboarding", "no-shipped-flag")]
    print("### Share of tasks with each kind of failure, baseline runtime with faults (%)\n")
    print("| Failure | Scout | IT onboarding | Customer follow-up "
          "| IT onboarding, no shipped flag |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for key, label in kinds:
        vals = [groups[(st, "baseline", True, v)]["stats"].get(f"tasks_with_pct.{key}")
                for st, v in cols]
        print(f"| {label} | " + " | ".join(fmt(x, 2) for x in vals) + " |")
    vals = [groups[(st, "baseline", True, v)]["stats"]["correct_pct"] for st, v in cols]
    print("| Handled correctly | " + " | ".join(fmt(x, 1) for x in vals) + " |")
    print("\nA task can have more than one kind of failure. The durable runtime had none in any run.")
    print("\n### Stronger baselines, with faults\n")
    print("| Study | Runtime | Handled correctly (%) | Failed (%) | Duplicate actions per 1,000 "
          "| Unrecorded actions per 1,000 | Bad memories per 100 |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
    variants = [("baseline", ""), ("baseline", "keys"), ("baseline", "patient"),
                ("baseline", "keys+patient"), ("durable", "")]
    names = {("baseline", ""): "Baseline", ("baseline", "keys"): "Baseline with derived keys",
             ("baseline", "patient"): "Baseline with long retries",
             ("baseline", "keys+patient"): "Baseline with both", ("durable", ""): "Durable"}
    for study, title in STUDIES:
        for b, v in variants:
            g = groups.get((study, b, True, v))
            if g is None:
                continue
            st = g["stats"]
            print(f"| {title} | {names[(b, v)]} | {fmt(st['correct_pct'], 1)} "
                  f"| {fmt(st['failed_pct'], 2)} | {fmt(st['per_1000.duplicate_actions'], 1)} "
                  f"| {fmt(st['per_1000.unrecorded_actions'], 1)} "
                  f"| {fmt(st['bad_memories_per_100'], 2)} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
