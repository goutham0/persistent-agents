"""Chapter 6 companion: restoring and erasing when memory lives in its own store.

Section 6.8 makes two claims about memory kept in a separate store:

  1. After the task database is restored to an earlier point, the memory store
     holds memories from a timeline that no longer exists. Algorithm 6.3 finds
     them by joining memories to the journal and the checkpoint. Retracting them
     is not enough: their keys must be freed, or the re-run steps' memories are
     silently dropped by the keyed insert.
  2. Deleting a memory does not survive a restore. A tombstone that keeps the
     key does.

Each task runs Scout with staged memory writes (experiments/e6/scout_memory.py).
Its own `memories` table is the outbox; a relay copies it to a separate memory
store (mem.db) with INSERT OR IGNORE on the memory key, as section 6.4 describes.

Per task:

  run      the task starts and is hard-killed at a random moment; the task
           database at that moment is kept as the backup. The task then runs to
           completion and the relay copies its memories to the memory store.
  restore  the task database is replaced by the backup, so the memory store is
           newer than execution. Three procedures are compared, each starting
           from the same backup and a copy of the same memory store:
             none            resume the task and relay
             retract         run Algorithm 6.3's check, retract what it finds, resume, relay
             retract+rename  the same, and rename each retracted key
  erase    after the retract+rename run, one memory is erased in two copies of
           the memory store, by DELETE and by tombstone. The task database is
           restored from the backup again and the full procedure runs. Did the
           erased memory come back?

Usage:
    python restore_and_erase.py            # 5 seeds x 100 tasks
    python restore_and_erase.py --quick    # 1 seed x 6 tasks
"""

import argparse
import contextlib
import json
import os
import platform
import random
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCOUT = HERE.parent.parent / "experiments" / "e6" / "scout_memory.py"
PROCEDURES = ("none", "retract", "retract+rename")

MEMORY_STORE = """
CREATE TABLE memories (
    memory_key    TEXT NOT NULL UNIQUE,
    subject       TEXT NOT NULL,
    claim         TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    step          INTEGER NOT NULL,
    journal_seq   INTEGER NOT NULL,
    retracted_at  REAL,
    retracted_why TEXT
);
"""


def query(path: Path, sql: str, params=()) -> list:
    """Run one read query and close the connection (Windows keeps open files locked)."""
    with contextlib.closing(sqlite3.connect(path)) as db:
        return db.execute(sql, params).fetchall()


def run_scout(work: Path, task_id: str, args, kill_after: float | None = None) -> bool:
    """Run one attempt; return True if the task finished."""
    proc = subprocess.Popen([sys.executable, str(SCOUT), "staged", task_id, str(work),
                             str(args.steps), str(args.call_ms), str(args.fail_p)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.stdout.readline().strip() != "READY":
        proc.kill()
        raise RuntimeError(proc.stderr.read())
    try:
        proc.wait(timeout=kill_after)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    err = proc.stderr.read()
    proc.stdout.close()
    proc.stderr.close()
    if proc.returncode not in (0, None) and "Traceback" in err:
        raise RuntimeError(err)
    return proc.returncode == 0


def run_to_completion(work: Path, task_id: str, args) -> None:
    for _ in range(50):
        if run_scout(work, task_id, args):
            return
    raise RuntimeError(f"{task_id} did not finish")


def relay(work: Path, mem_path: Path) -> None:
    """Copy the task's outbox to the memory store, keyed (section 6.4)."""
    mem = sqlite3.connect(mem_path, isolation_level=None)
    mem.execute("ATTACH DATABASE ? AS t", (str(work / "scout.db"),))
    mem.execute("INSERT OR IGNORE INTO memories (memory_key, subject, claim, task_id, step,"
                " journal_seq) SELECT memory_key, subject, claim, task_id, step, journal_seq"
                " FROM t.memories")
    mem.execute("DETACH DATABASE t")
    mem.close()


def check_and_retract(work: Path, mem_path: Path, task_id: str, rename: bool,
                      label: str) -> int:
    """Algorithm 6.3 across two stores: retract memories execution no longer stands behind."""
    mem = sqlite3.connect(mem_path, isolation_level=None)
    mem.execute("ATTACH DATABASE ? AS t", (str(work / "scout.db"),))
    row = mem.execute("SELECT state FROM t.tasks WHERE task_id = ?", (task_id,)).fetchone()
    next_step = json.loads(row[0])["step"] if row else 0
    found = mem.execute(
        "SELECT m.rowid, m.memory_key FROM memories m"
        " WHERE m.task_id = ? AND m.retracted_at IS NULL"
        "   AND (NOT EXISTS (SELECT 1 FROM t.step_journal j"
        "                    WHERE j.task_id = m.task_id AND j.seq = m.journal_seq)"
        "        OR m.step >= ?)", (task_id, next_step)).fetchall()
    for rowid, key in found:
        mem.execute("UPDATE memories SET retracted_at = ?, retracted_why = ?,"
                    " memory_key = CASE WHEN ? THEN memory_key || ':orphaned:' || ?"
                    " ELSE memory_key END WHERE rowid = ?",
                    (time.time(), f"{label}: no journal entry or unfinished step",
                     rename, label, rowid))
    mem.execute("DETACH DATABASE t")
    mem.close()
    return len(found)


def expected_claims(work: Path, task_id: str) -> dict[int, str | None]:
    db = sqlite3.connect(work / "scout.db")
    state = json.loads(db.execute("SELECT state FROM tasks WHERE task_id = ?",
                                  (task_id,)).fetchone()[0])
    db.close()
    return {s: (f"Company {s + 1} changed pricing for large teams (severity {v['severity']})"
                if v["matters"] else None) for s, v in enumerate(state["verdicts"])}


def compare(work: Path, mem_path: Path, task_id: str) -> dict:
    expected = expected_claims(work, task_id)
    mem = sqlite3.connect(mem_path)
    rows = mem.execute("SELECT step, claim FROM memories WHERE task_id = ? AND"
                       " retracted_at IS NULL", (task_id,)).fetchall()
    mem.close()
    by_step = defaultdict(list)
    for step, claim in rows:
        by_step[step].append(claim)
    orphans = sum(1 for s, cs in by_step.items() for c in cs if c != expected.get(s))
    missing = sum(1 for s, e in expected.items() if e and e not in by_step[s])
    return {"orphans": orphans, "missing": missing,
            "should_remember": sum(1 for e in expected.values() if e)}


def run_task(seed: int, task: int, args, scratch: Path) -> dict:
    rng = random.Random(f"{seed}-{task}")
    task_id = f"task-{seed}-{task}"
    base = scratch / task_id
    shutil.rmtree(base, ignore_errors=True)
    live = base / "live"
    live.mkdir(parents=True)

    # Run, crash once at a random moment, keep that database as the backup.
    finished_first = run_scout(live, task_id, args, kill_after=rng.uniform(*args.kill_window))
    backup = base / "backup.db"
    shutil.copy(live / "scout.db", backup)
    run_to_completion(live, task_id, args)
    mem_final = base / "mem.db"
    db = sqlite3.connect(mem_final)
    db.executescript(MEMORY_STORE)
    db.close()
    relay(live, mem_final)
    lost_timeline = compare(live, mem_final, task_id)        # sanity: consistent before restore
    assert lost_timeline["orphans"] == lost_timeline["missing"] == 0, lost_timeline

    out = {"seed": seed, "task": task, "finished_before_crash": finished_first,
           "memories_before_restore": len(query(mem_final, "SELECT 1 FROM memories"))}

    # Restore the task database; the memory store is now newer than execution.
    for procedure in PROCEDURES:
        work = base / procedure
        work.mkdir()
        shutil.copy(backup, work / "scout.db")
        mem = base / f"mem-{procedure}.db"
        shutil.copy(mem_final, mem)
        flagged = 0
        if procedure != "none":
            flagged = check_and_retract(work, mem, task_id, procedure == "retract+rename",
                                        "restore-1")
        run_to_completion(work, task_id, args)
        relay(work, mem)
        out[procedure] = {"flagged": flagged, **compare(work, mem, task_id)}

    # Erase one memory two ways, restore again, run the full procedure.
    mem_c = base / "mem-retract+rename.db"
    live_rows = query(mem_c, "SELECT memory_key, step FROM memories"
                      " WHERE task_id = ? AND retracted_at IS NULL", (task_id,))
    out["erase"] = None
    if live_rows:
        key, step = rng.choice(sorted(live_rows))
        work = base / "erase"
        work.mkdir()
        shutil.copy(backup, work / "scout.db")
        results = {}
        variants = {}
        for how in ("delete", "tombstone"):
            path = base / f"mem-erase-{how}.db"
            shutil.copy(mem_c, path)
            db = sqlite3.connect(path, isolation_level=None)
            if how == "delete":
                db.execute("DELETE FROM memories WHERE memory_key = ?", (key,))
            else:
                db.execute("UPDATE memories SET subject = 'erased', claim = '[erased]',"
                           " retracted_at = ?, retracted_why = 'erased' WHERE memory_key = ?",
                           (time.time(), key))
            db.close()
            check_and_retract(work, path, task_id, True, "restore-2")
            variants[how] = path
        run_to_completion(work, task_id, args)
        for how, path in variants.items():
            relay(work, path)
            back = query(path, "SELECT COUNT(*) FROM memories WHERE task_id = ? AND step = ?"
                         " AND retracted_at IS NULL", (task_id, step))[0][0]
            results[how] = back > 0
        backup_had_it = query(backup, "SELECT COUNT(*) FROM memories WHERE memory_key = ?",
                              (key,))[0][0] > 0
        out["erase"] = {"came_back_after_delete": results["delete"],
                        "came_back_after_tombstone": results["tombstone"],
                        "erased_step_was_in_backup": backup_had_it}
    shutil.rmtree(base, ignore_errors=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--steps", type=int, default=12)
    parser.add_argument("--call-ms", type=int, default=20)
    parser.add_argument("--fail-p", type=float, default=0.2)
    parser.add_argument("--kill-window", type=float, nargs=2, default=(0.2, 0.7))
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    if args.quick:
        args.seeds, args.tasks = 1, 6

    scratch = HERE / ".scratch"
    shutil.rmtree(scratch, ignore_errors=True)
    clock = time.perf_counter()
    jobs = [(s, t) for s in range(args.seeds) for t in range(args.tasks)]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda j: run_task(j[0], j[1], args, scratch), jobs))
    shutil.rmtree(scratch, ignore_errors=True)

    summary = {"tasks": len(results),
               "crash_landed_after_finish": sum(r["finished_before_crash"] for r in results)}
    for p in PROCEDURES:
        summary[p] = {k: sum(r[p][k] for r in results)
                      for k in ("flagged", "orphans", "missing", "should_remember")}
        summary[p]["tasks_with_bad_memory"] = sum(
            (r[p]["orphans"] + r[p]["missing"]) > 0 for r in results)
    erased = [r["erase"] for r in results if r["erase"]]
    summary["erase"] = {
        "memories_erased": len(erased),
        "erased_step_was_in_backup": sum(e["erased_step_was_in_backup"] for e in erased),
        "came_back_after_delete": sum(e["came_back_after_delete"] for e in erased),
        "came_back_after_tombstone": sum(e["came_back_after_tombstone"] for e in erased),
    }
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           **{k: v for k, v in vars(args).items() if k != "quick"},
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    out = HERE / ("results-quick" if args.quick else "results")
    out.mkdir(exist_ok=True)
    (out / "restore_and_erase.json").write_text(
        json.dumps({"environment": env, "summary": summary, "tasks": results}, indent=2),
        encoding="utf-8")
    print(json.dumps({"environment": env, "summary": summary}, indent=2))

    c = summary["retract+rename"]
    assert c["orphans"] == c["missing"] == 0, "retract+rename left memory inconsistent"
    assert summary["erase"]["came_back_after_tombstone"] == 0, "a tombstoned memory came back"
    print("PASS: after each restore, every memory matches its task; no tombstoned memory came back.")


if __name__ == "__main__":
    main()
