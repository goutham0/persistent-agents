"""Chapter 3 companion: Scout's research loop with a step journal (SQLite version).

This is Algorithms 3.1 and 3.2 on SQLite, so it runs anywhere without a
database server. The PostgreSQL versions in companion/postgres differ only in
SQL syntax.

Two modes, so the pull-the-plug test can compare them:

  journal   every model and tool response goes through the step journal
  reask     no journal: after a crash, the unfinished step asks the model again

The fake model is deliberately moody: its "does this matter?" answer is a fresh
coin flip on every call, drawn from the operating system's random source, so
asking twice can give two different answers. That is the property of real
models that makes replay necessary, turned up to the maximum.

Side effects (alerts to the team) are appended to alerts.log, flushed on every
line, so the test can see every alert that escaped before a crash.

Usage:
    python scout.py <mode> <task_id> <workdir> <steps> <call_ms>

The work directory holds scout.db, alerts.log, and calls.log (one line per live
model or tool call, written before the call).
"""

import hashlib
import json
import random
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, field

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id   TEXT PRIMARY KEY,
    state     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS step_journal (
    task_id       TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    kind          TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    response      TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);
"""


class ReplayDivergence(Exception):
    """The code asked a different question from the one on record."""


def request_hash(request: dict) -> str:
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class CallLog:
    """One line per live model or tool call, flushed before the call is made."""

    def __init__(self, path: str):
        self.file = open(path, "a", encoding="utf-8")
        self.count = 0

    def record(self, kind: str, request: dict) -> None:
        self.file.write(f"{kind} {request.get('op')}\n")
        self.file.flush()
        self.count += 1


class StepJournal:
    """Algorithm 3.1, the journaled call, on SQLite."""

    def __init__(self, db: sqlite3.Connection, task_id: str, calls: CallLog,
                 start_seq: int = 0):
        self.db, self.task_id, self.calls, self.seq = db, task_id, calls, start_seq
        rows = db.execute("SELECT seq, request_hash, response FROM step_journal "
                          "WHERE task_id = ? AND seq > ? ORDER BY seq",
                          (task_id, start_seq)).fetchall()
        self.recorded = {seq: (h, json.loads(resp)) for seq, h, resp in rows}

    def call(self, kind: str, request: dict, fn):
        self.seq += 1
        h = request_hash(request)
        if self.seq in self.recorded:
            recorded_hash, response = self.recorded.pop(self.seq)
            if recorded_hash != h:
                raise ReplayDivergence(self.task_id, self.seq)
            return response
        self.calls.record(kind, request)
        response = fn(request)
        self.db.execute("INSERT INTO step_journal (task_id, seq, kind, request_hash, response) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (self.task_id, self.seq, kind, h, json.dumps(response)))
        return response


class NoJournal:
    """Same interface, no memory: every call goes to the model again."""

    def __init__(self, calls: CallLog):
        self.calls = calls
        self.seq = 0

    def call(self, kind: str, request: dict, fn):
        self.seq += 1
        self.calls.record(kind, request)
        return fn(request)


class MoodyModel:
    """A fake model whose judgement changes every time you ask."""

    name = "moody-fake-1"

    def __init__(self, call_ms: int, steps: int):
        self.latency = call_ms / 1000
        self.steps = steps
        self.rng = random.SystemRandom()        # different in every process

    def plan(self, request: dict) -> list[str]:
        time.sleep(self.latency)
        return [f"{c} pricing page" for c in request["companies"]][: self.steps]

    def assess(self, request: dict) -> dict:
        time.sleep(self.latency)
        return {"matters": self.rng.random() < 0.5}

    def summarize(self, request: dict) -> dict:
        time.sleep(self.latency)
        return {"note": f"{request['source']}: pricing changed for large teams."}


class FakeTools:
    def __init__(self, call_ms: int):
        self.latency = call_ms / 1000

    def fetch(self, request: dict) -> dict:
        time.sleep(self.latency)
        digest = hashlib.sha256(request["source"].encode()).hexdigest()[:16]
        return {"digest": digest, "length": 18_000}


@dataclass
class ScoutState:
    task_id: str
    companies: list[str]
    plan: list[str] = field(default_factory=list)
    step: int = 0
    seq: int = 0
    note_refs: list[int] = field(default_factory=list)
    verdicts: list[bool] = field(default_factory=list)   # kept for the test's checks


class Task:
    def __init__(self, db: sqlite3.Connection, task_id: str):
        self.db, self.task_id = db, task_id

    def load(self) -> ScoutState | None:
        row = self.db.execute("SELECT state FROM tasks WHERE task_id = ?",
                              (self.task_id,)).fetchone()
        return ScoutState(**json.loads(row[0])) if row else None

    def save(self, state: ScoutState) -> None:
        self.db.execute("INSERT INTO tasks (task_id, state) VALUES (?, ?) "
                        "ON CONFLICT(task_id) DO UPDATE SET state = excluded.state",
                        (self.task_id, json.dumps(asdict(state))))


def post_alert(alerts_path: str, task_id: str, step: int, source: str) -> None:
    with open(alerts_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"task": task_id, "step": step, "source": source}) + "\n")
        f.flush()


def research(task: Task, state: ScoutState, journal, model: MoodyModel,
             tools: FakeTools, alerts_path: str) -> None:
    """Algorithm 3.2, plus the alert from the chapter's opening story."""
    if not state.plan:
        state.plan = journal.call("model", {"op": "plan", "model": model.name,
                                            "companies": state.companies}, model.plan)
        state.seq = journal.seq
        task.save(state)

    while state.step < len(state.plan):
        source = state.plan[state.step]
        page = journal.call("tool", {"op": "fetch", "source": source}, tools.fetch)
        about = {"model": model.name, "source": source, "digest": page["digest"]}
        verdict = journal.call("model", {"op": "assess", **about}, model.assess)
        if verdict["matters"]:
            post_alert(alerts_path, state.task_id, state.step, source)
            journal.call("model", {"op": "summarize", **about}, model.summarize)
            state.note_refs.append(journal.seq)
        state.verdicts.append(verdict["matters"])
        state.step += 1
        state.seq = journal.seq
        task.save(state)


def main() -> int:
    mode, task_id, workdir, steps, call_ms = sys.argv[1:6]
    db = sqlite3.connect(f"{workdir}/scout.db", isolation_level=None)   # autocommit
    db.executescript(SCHEMA)
    calls = CallLog(f"{workdir}/calls.log")
    model = MoodyModel(int(call_ms), int(steps))
    tools = FakeTools(int(call_ms))
    task = Task(db, task_id)
    companies = [f"Company {i + 1}" for i in range(int(steps))]

    print("READY", flush=True)
    state = task.load() or ScoutState(task_id, companies)
    journal = (StepJournal(db, task_id, calls, start_seq=state.seq) if mode == "journal"
               else NoJournal(calls))
    research(task, state, journal, model, tools, f"{workdir}/alerts.log")
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
