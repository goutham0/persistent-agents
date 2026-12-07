"""Experiment E1, child process: one Scout research task.

Runs a single task in one of two variants:

  stateless     plan and notes live only in local variables (Algorithm 1.1
                without lines 1, 2, 4, and 9)
  checkpointed  state is saved to SQLite after every step (Algorithm 1.1)

The harness (run_e1.py) starts this script, waits for the READY line, and may
kill the process at any moment. It then starts it again with the same task id.

Every model call is appended to exec.log before it runs, so the harness can
count how many calls the task really cost, including work lost to crashes.

Usage:
    python agent.py <variant> <task_id> <workdir> <steps> <step_ms>
"""

import json
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class AgentState:
    task_id: str
    goal: str
    plan: list[str]
    step: int = 0
    notes: list[str] = field(default_factory=list)


class FakeModel:
    """Stand-in for model and tool calls: fixed latency, scripted answers.

    Durability does not depend on what the model says, only on when calls
    happen and whether their results survive. A fake model keeps the
    experiment free, fast, and identical on every run.
    """

    def __init__(self, steps: int, step_ms: int):
        self.steps = steps
        self.latency_s = step_ms / 1000

    def make_plan(self, goal: str) -> list[str]:
        time.sleep(self.latency_s)
        return [f"{goal}: source {i + 1}" for i in range(self.steps)]

    def do_step(self, step: str, notes: list[str]) -> str:
        time.sleep(self.latency_s)
        return f"note on {step}"


class CallLog:
    """Append-only record of model calls, flushed to the OS before each call.

    A hard kill does not lose data already handed to the OS, so every line
    written here survives the crash and can be counted afterwards.
    """

    def __init__(self, path: Path):
        self.file = open(path, "a", encoding="utf-8")

    def record(self, event: str) -> None:
        self.file.write(event + "\n")
        self.file.flush()


class CheckpointStore:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints "
            "(task_id TEXT PRIMARY KEY, state TEXT NOT NULL)"
        )
        self.db.commit()

    def save(self, state: AgentState) -> None:
        self.db.execute(
            "INSERT INTO checkpoints (task_id, state) VALUES (?, ?) "
            "ON CONFLICT(task_id) DO UPDATE SET state = excluded.state",
            (state.task_id, json.dumps(asdict(state))),
        )
        self.db.commit()

    def load(self, task_id: str) -> AgentState | None:
        row = self.db.execute(
            "SELECT state FROM checkpoints WHERE task_id = ?", (task_id,)
        ).fetchone()
        return AgentState(**json.loads(row[0])) if row else None


def run_stateless(task_id: str, goal: str, model: FakeModel, log: CallLog) -> list[str]:
    log.record("plan")
    plan = model.make_plan(goal)
    notes: list[str] = []
    for i, step in enumerate(plan):
        log.record(f"step {i}")
        notes.append(model.do_step(step, notes))
    return notes


def run_checkpointed(
    task_id: str, goal: str, model: FakeModel, log: CallLog, store: CheckpointStore
) -> list[str]:
    state = store.load(task_id)
    if state is None:
        log.record("plan")
        state = AgentState(task_id, goal, plan=model.make_plan(goal))
        store.save(state)

    while state.step < len(state.plan):
        log.record(f"step {state.step}")
        result = model.do_step(state.plan[state.step], state.notes)
        state.notes.append(result)
        state.step += 1
        store.save(state)

    return state.notes


def main() -> int:
    variant, task_id, workdir, steps, step_ms = sys.argv[1:6]
    workdir_path = Path(workdir)
    model = FakeModel(int(steps), int(step_ms))
    log = CallLog(workdir_path / "exec.log")
    goal = "weekly competitor briefing"

    if variant == "stateless":
        run = lambda: run_stateless(task_id, goal, model, log)
    elif variant == "checkpointed":
        store = CheckpointStore(workdir_path / "scout.db")
        run = lambda: run_checkpointed(task_id, goal, model, log, store)
    else:
        print(f"unknown variant: {variant}", file=sys.stderr)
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
