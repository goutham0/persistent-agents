"""Experiment E6, part A: Scout writes to long-term memory while it crashes and retries.

This is chapter 4's Scout (step journal, SQLite) with one change: when a
source matters, Scout remembers what it concluded about it, so that later
tasks can use the conclusion. The memory row records the company, the verdict,
and a severity score from the model, which differs from call to call.

Some steps fail after the memory has been written: the summarize call fails
with a transient error one time in five. Scout then rewinds the step the way
section 3.7.2 describes (moves the journal past the abandoned calls and tries
the step again from the fetch), so the retried step can reach a different
verdict and a different severity.

Three ways to write the memory:

  direct   insert a row as soon as the conclusion is reached
  keyed    upsert a row keyed by task and step, as soon as the conclusion is reached
  staged   keep the conclusion in the task's state and write it in the same
           transaction as the step's checkpoint (Algorithm 6.1)

Usage:
    python scout_memory.py <mode> <task_id> <workdir> <steps> <call_ms> <fail_p>

Exit codes: 0 finished. A hard kill ends it at any moment.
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
CREATE TABLE IF NOT EXISTS memories (
    memory_id   INTEGER PRIMARY KEY,
    memory_key  TEXT UNIQUE,              -- NULL in direct mode
    subject     TEXT NOT NULL,
    claim       TEXT NOT NULL,
    task_id     TEXT NOT NULL,            -- provenance: which task
    step        INTEGER NOT NULL,         --             which step
    journal_seq INTEGER NOT NULL          --             which recorded model answer
);
"""


class ReplayDivergence(Exception):
    """The code asked a different question from the one on record."""


class TransientError(Exception):
    """A tool call failed in a way that is worth retrying."""


def request_hash(request: dict) -> str:
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class StepJournal:
    """Algorithm 3.1, the journaled call, on SQLite."""

    def __init__(self, db: sqlite3.Connection, task_id: str, start_seq: int = 0):
        self.db, self.task_id, self.seq = db, task_id, start_seq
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
        response = fn(request)
        self.db.execute("INSERT INTO step_journal (task_id, seq, kind, request_hash, response) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (self.task_id, self.seq, kind, h, json.dumps(response)))
        return response


class MoodyModel:
    """Chapter 3's fake model: its judgement changes every time you ask."""

    name = "moody-fake-1"

    def __init__(self, call_ms: int, fail_p: float):
        self.latency = call_ms / 1000
        self.fail_p = fail_p
        self.rng = random.SystemRandom()        # different in every process

    def plan(self, request: dict) -> list[str]:
        time.sleep(self.latency)
        return [f"Company {i + 1}" for i in range(request["steps"])]

    def assess(self, request: dict) -> dict:
        time.sleep(self.latency)
        return {"matters": self.rng.random() < 0.5,
                "severity": round(self.rng.random(), 3)}

    def summarize(self, request: dict) -> dict:
        time.sleep(self.latency)
        if self.rng.random() < self.fail_p:
            raise TransientError("summarizer timed out")
        return {"note": f"{request['subject']}: pricing changed for large teams."}


def fetch(request: dict, latency: float) -> dict:
    time.sleep(latency)
    return {"digest": hashlib.sha256(request["subject"].encode()).hexdigest()[:16]}


@dataclass
class ScoutState:
    task_id: str
    steps: int
    plan: list[str] = field(default_factory=list)
    step: int = 0
    seq: int = 0
    verdicts: list[dict] = field(default_factory=list)     # final conclusion per step
    staged: list[dict] = field(default_factory=list)       # staged mode: memories to write


def load(db, task_id: str) -> ScoutState | None:
    row = db.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return ScoutState(**json.loads(row[0])) if row else None


def save(db, state: ScoutState) -> None:
    db.execute("INSERT INTO tasks (task_id, state) VALUES (?, ?) "
               "ON CONFLICT(task_id) DO UPDATE SET state = excluded.state",
               (state.task_id, json.dumps(asdict(state))))


def checkpoint(db, state: ScoutState, mode: str) -> None:
    """Save the step. In staged mode, write its memories in the same transaction."""
    if mode != "staged":
        save(db, state)
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        for m in state.staged:
            db.execute("INSERT INTO memories (memory_key, subject, claim, task_id, step, "
                       "journal_seq) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                       (m["key"], m["subject"], m["claim"], state.task_id, m["step"],
                        m["seq"]))
        state.staged = []
        save(db, state)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def remember(db, state: ScoutState, mode: str, subject: str, claim: str, seq: int) -> None:
    key = f"{state.task_id}:mem:{state.step}"
    if mode == "direct":
        db.execute("INSERT INTO memories (memory_key, subject, claim, task_id, step, journal_seq) "
                   "VALUES (NULL, ?, ?, ?, ?, ?)", (subject, claim, state.task_id, state.step, seq))
    elif mode == "keyed":
        db.execute("INSERT INTO memories (memory_key, subject, claim, task_id, step, journal_seq) "
                   "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(memory_key) DO UPDATE SET "
                   "claim = excluded.claim, journal_seq = excluded.journal_seq",
                   (key, subject, claim, state.task_id, state.step, seq))
    else:
        state.staged.append({"key": key, "subject": subject, "claim": claim,
                             "step": state.step, "seq": seq})


def research(db, state: ScoutState, mode: str, model: MoodyModel, call_ms: int) -> None:
    journal = StepJournal(db, state.task_id, start_seq=state.seq)
    if not state.plan:
        state.plan = journal.call("model", {"op": "plan", "steps": state.steps}, model.plan)
        state.seq = journal.seq
        save(db, state)

    while state.step < len(state.plan):
        subject = state.plan[state.step]
        try:
            page = journal.call("tool", {"op": "fetch", "subject": subject},
                                lambda r: fetch(r, call_ms / 1000))
            verdict = journal.call("model", {"op": "assess", "subject": subject,
                                             "digest": page["digest"], "model": model.name},
                                   model.assess)
            if verdict["matters"]:
                claim = f"{subject} changed pricing for large teams (severity {verdict['severity']})"
                remember(db, state, mode, subject, claim, journal.seq)
                journal.call("model", {"op": "summarize", "subject": subject,
                                       "model": model.name}, model.summarize)
        except TransientError:
            # Rewind (section 3.7.2): reload the last checkpoint, skip the abandoned
            # journal rows, and try the step again from the fetch.
            seq = journal.seq
            state = load(db, state.task_id)
            state.seq = seq
            save(db, state)
            journal = StepJournal(db, state.task_id, start_seq=state.seq)
            continue
        state.verdicts.append(verdict)
        state.step += 1
        state.seq = journal.seq
        checkpoint(db, state, mode)


def main() -> int:
    mode, task_id, workdir, steps, call_ms, fail_p = sys.argv[1:7]
    db = sqlite3.connect(f"{workdir}/scout.db", isolation_level=None, timeout=30)
    db.executescript(SCHEMA)
    model = MoodyModel(int(call_ms), float(fail_p))
    print("READY", flush=True)
    state = load(db, task_id) or ScoutState(task_id, int(steps))
    research(db, state, mode, model, int(call_ms))
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
