"""Experiment E2, part B: how does the cost of one save grow with the agent's state?

A snapshot rewrites the whole state on every save, so its cost should grow
with the number of steps already taken. A journal append writes one step, so
its cost should stay flat. Loading goes the other way: a snapshot is one row,
while a journal has to be replayed row by row.

For each state size (steps already finished), this script measures, in one
process with no crashes:

  snapshot save    upsert the whole state as JSON and commit
  journal append   insert one step row and commit
  snapshot load    read and parse the state row
  journal replay   read every row for the task and rebuild the state

Each measurement is repeated and the median is reported, along with the
10th and 90th percentiles. Commits use SQLite's default durability (a sync to
disk on every commit), the same as the agent in run_e2.py.

Usage:
    python bench_save_cost.py
"""

import json
import os
import platform
import shutil
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOTE = ("The announcement adds usage-based pricing for teams above fifty seats "
        "and moves single sign-on into the base plan. ") * 20
NOTE = NOTE[:2000]
SIZES = [10, 50, 100, 250, 500, 1000]
REPS = 40


def pct(values: list[float], q: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def stats_ms(samples: list[float]) -> dict:
    ms = [1000 * s for s in samples]
    return {"median_ms": round(statistics.median(ms), 3),
            "p10_ms": round(pct(ms, 0.10), 3), "p90_ms": round(pct(ms, 0.90), 3)}


def bench_snapshot(db_path: Path, steps: int) -> tuple[dict, dict, int]:
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE checkpoints (task_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
    plan = [f"weekly competitor briefing: source {i + 1}" for i in range(steps + REPS)]
    state = {"task_id": "t", "goal": "weekly competitor briefing", "plan": plan,
             "step": steps, "notes": [NOTE] * (steps - 1) + [NOTE]}
    saves, loads = [], []
    for rep in range(REPS):
        # A real agent's state changes on every save. SQLite skips rewriting
        # pages whose bytes are unchanged, so saving the same state twice
        # would measure almost nothing. Vary the last note's length so the
        # record changes size and is written in full, as it is in run_e2.py.
        state["step"] = steps + rep
        state["notes"][-1] = NOTE[: len(NOTE) - 1 - rep]
        blob = json.dumps(state)
        started = time.perf_counter()
        db.execute("INSERT INTO checkpoints (task_id, state) VALUES (?, ?) "
                   "ON CONFLICT(task_id) DO UPDATE SET state = excluded.state", ("t", blob))
        db.commit()
        saves.append(time.perf_counter() - started)
    size = len(blob.encode())
    for _ in range(REPS):
        started = time.perf_counter()
        row = db.execute("SELECT state FROM checkpoints WHERE task_id = 't'").fetchone()
        json.loads(row[0])
        loads.append(time.perf_counter() - started)
    db.close()
    return stats_ms(saves), stats_ms(loads), size


def bench_journal(db_path: Path, steps: int) -> tuple[dict, dict]:
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE step_journal (task_id TEXT NOT NULL, seq INTEGER NOT NULL, "
               "kind TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (task_id, seq))")
    plan = [f"weekly competitor briefing: source {i + 1}" for i in range(steps + REPS)]
    db.execute("INSERT INTO step_journal VALUES ('t', 0, 'plan', ?)", (json.dumps(plan),))
    db.executemany("INSERT INTO step_journal VALUES ('t', ?, 'step', ?)",
                   [(i + 1, NOTE) for i in range(steps)])
    db.commit()
    appends, replays = [], []
    for i in range(REPS):
        started = time.perf_counter()
        db.execute("INSERT INTO step_journal VALUES ('t', ?, 'step', ?)", (steps + 1 + i, NOTE))
        db.commit()
        appends.append(time.perf_counter() - started)
    for _ in range(REPS):
        started = time.perf_counter()
        rows = db.execute("SELECT kind, payload FROM step_journal WHERE task_id = 't' "
                          "ORDER BY seq").fetchall()
        json.loads(rows[0][1])
        notes = [p for k, p in rows[1:] if k == "step"]
        assert notes
        replays.append(time.perf_counter() - started)
    db.close()
    return stats_ms(appends), stats_ms(replays)


def main() -> None:
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="e2b-", dir=HERE))
    rows = []
    try:
        for steps in SIZES:
            snap_save, snap_load, size = bench_snapshot(work / f"snap-{steps}.db", steps)
            jour_append, jour_replay = bench_journal(work / f"jour-{steps}.db", steps)
            row = {"steps_done": steps, "state_kb": round(size / 1024, 1),
                   "snapshot_save": snap_save, "journal_append": jour_append,
                   "snapshot_load": snap_load, "journal_replay": jour_replay}
            rows.append(row)
            print(json.dumps(row), flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           "note_bytes": len(NOTE), "reps": REPS,
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    (out_dir / "e2b_save_cost.json").write_text(
        json.dumps({"environment": env, "rows": rows}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
