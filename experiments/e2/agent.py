"""Experiment E2, child process: one Scout research task with a chosen checkpoint strategy.

Strategies

  none          no saved state at all (crash-free baseline only)
  snapshot-N    save the whole state (plan and every note so far) after every N steps
  journal       append each step's output to a step journal, one row per step,
                and rebuild the state on restart by replaying the journal

The harness (run_e2.py) starts this script, waits for READY, and may kill the
process at any moment. It then starts it again with the same task id.

Side files in the work directory, each flushed to the OS on every write so they
survive a hard kill:

  exec.log    one line per model call, written before the call
  io.log      one line per durable write: "<bytes> <seconds>"
  resume.log  one line per start: "<seconds to load or replay> <steps recovered>"

Usage:
    python agent.py <strategy> <task_id> <workdir> <steps> <step_ms> <note_bytes>
"""

import json
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

GOAL = "weekly competitor briefing"


@dataclass
class AgentState:
    task_id: str
    goal: str
    plan: list[str]
    step: int = 0
    notes: list[str] = field(default_factory=list)


class FakeModel:
    """Fixed latency, scripted answers. Each note is note_bytes characters long."""

    FILLER = ("The announcement adds usage-based pricing for teams above fifty seats "
              "and moves single sign-on into the base plan. ")

    def __init__(self, steps: int, step_ms: int, note_bytes: int):
        self.steps = steps
        self.latency_s = step_ms / 1000
        self.note_bytes = note_bytes

    def make_plan(self, goal: str) -> list[str]:
        time.sleep(self.latency_s)
        return [f"{goal}: source {i + 1}" for i in range(self.steps)]

    def do_step(self, step: str) -> str:
        time.sleep(self.latency_s)
        head = f"Note on {step}. "
        body = self.FILLER * (self.note_bytes // len(self.FILLER) + 1)
        return (head + body)[: self.note_bytes]


class LineLog:
    """Append-only text log, flushed to the OS after every line."""

    def __init__(self, path: Path):
        self.file = open(path, "a", encoding="utf-8")

    def write(self, line: str) -> None:
        self.file.write(line + "\n")
        self.file.flush()


class SnapshotStore:
    """Algorithm 1.1's store: one row per task, overwritten with the whole state."""

    def __init__(self, path: Path, io: LineLog):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS checkpoints "
                        "(task_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        self.db.commit()
        self.io = io

    def save(self, state: AgentState) -> None:
        blob = json.dumps(asdict(state))
        started = time.perf_counter()
        self.db.execute(
            "INSERT INTO checkpoints (task_id, state) VALUES (?, ?) "
            "ON CONFLICT(task_id) DO UPDATE SET state = excluded.state",
            (state.task_id, blob))
        self.db.commit()
        self.io.write(f"{len(blob.encode())} {time.perf_counter() - started:.6f}")

    def load(self, task_id: str) -> AgentState | None:
        row = self.db.execute("SELECT state FROM checkpoints WHERE task_id = ?",
                              (task_id,)).fetchone()
        return AgentState(**json.loads(row[0])) if row else None


class StepJournal:
    """Chapter 3's step journal: one row per finished step, never updated."""

    def __init__(self, path: Path, io: LineLog):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS step_journal ("
                        " task_id TEXT NOT NULL, seq INTEGER NOT NULL,"
                        " kind TEXT NOT NULL, payload TEXT NOT NULL,"
                        " PRIMARY KEY (task_id, seq))")
        self.db.commit()
        self.io = io

    def append(self, task_id: str, seq: int, kind: str, payload: str) -> None:
        started = time.perf_counter()
        self.db.execute("INSERT INTO step_journal (task_id, seq, kind, payload) "
                        "VALUES (?, ?, ?, ?)", (task_id, seq, kind, payload))
        self.db.commit()
        self.io.write(f"{len(payload.encode())} {time.perf_counter() - started:.6f}")

    def replay(self, task_id: str) -> AgentState | None:
        rows = self.db.execute("SELECT kind, payload FROM step_journal "
                               "WHERE task_id = ? ORDER BY seq", (task_id,)).fetchall()
        if not rows:
            return None
        kind, payload = rows[0]
        assert kind == "plan", "journal must start with the plan"
        notes = [p for k, p in rows[1:] if k == "step"]
        return AgentState(task_id, GOAL, json.loads(payload), step=len(notes), notes=notes)


def run_none(task_id: str, model: FakeModel, calls: LineLog, resumes: LineLog) -> list[str]:
    resumes.write("0.000000 0")
    calls.write("plan")
    plan = model.make_plan(GOAL)
    notes = []
    for i, step in enumerate(plan):
        calls.write(f"step {i}")
        notes.append(model.do_step(step))
    return notes


def run_snapshot(task_id: str, every: int, model: FakeModel, calls: LineLog,
                 resumes: LineLog, store: SnapshotStore) -> list[str]:
    started = time.perf_counter()
    state = store.load(task_id)
    resumes.write(f"{time.perf_counter() - started:.6f} {state.step if state else 0}")
    if state is None:
        calls.write("plan")
        state = AgentState(task_id, GOAL, plan=model.make_plan(GOAL))
        store.save(state)

    while state.step < len(state.plan):
        calls.write(f"step {state.step}")
        state.notes.append(model.do_step(state.plan[state.step]))
        state.step += 1
        if state.step % every == 0 or state.step == len(state.plan):
            store.save(state)
    return state.notes


def run_journal(task_id: str, model: FakeModel, calls: LineLog, resumes: LineLog,
                journal: StepJournal) -> list[str]:
    started = time.perf_counter()
    state = journal.replay(task_id)
    resumes.write(f"{time.perf_counter() - started:.6f} {state.step if state else 0}")
    if state is None:
        calls.write("plan")
        plan = model.make_plan(GOAL)
        journal.append(task_id, 0, "plan", json.dumps(plan))
        state = AgentState(task_id, GOAL, plan)

    while state.step < len(state.plan):
        calls.write(f"step {state.step}")
        note = model.do_step(state.plan[state.step])
        journal.append(task_id, state.step + 1, "step", note)
        state.notes.append(note)
        state.step += 1
    return state.notes


def main() -> int:
    strategy, task_id, workdir, steps, step_ms, note_bytes = sys.argv[1:7]
    work = Path(workdir)
    model = FakeModel(int(steps), int(step_ms), int(note_bytes))
    calls = LineLog(work / "exec.log")
    io = LineLog(work / "io.log")
    resumes = LineLog(work / "resume.log")
    db_path = work / "scout.db"

    if strategy == "none":
        run = lambda: run_none(task_id, model, calls, resumes)
    elif strategy.startswith("snapshot-"):
        every = int(strategy.split("-", 1)[1])
        store = SnapshotStore(db_path, io)
        run = lambda: run_snapshot(task_id, every, model, calls, resumes, store)
    elif strategy == "journal":
        journal = StepJournal(db_path, io)
        run = lambda: run_journal(task_id, model, calls, resumes, journal)
    else:
        print(f"unknown strategy: {strategy}", file=sys.stderr)
        return 2

    print("READY", flush=True)
    started = time.perf_counter()
    notes = run()
    work_s = time.perf_counter() - started
    assert len(notes) == int(steps), "task finished with missing notes"
    print(f"DONE {work_s:.6f}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
