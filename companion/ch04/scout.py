"""Chapter 4 companion: Scout with a step journal and an effect ledger (SQLite version).

This is chapter 3's Scout with the effect ledger (Algorithm 4.1) added. The
PostgreSQL version in companion/postgres differs only in SQL syntax.

Three modes, so the pull-the-plug test can compare them:

  reask    no journal, no ledger: after a crash, the unfinished step asks the model again
  journal  chapter 3: model and tool responses replayed from the step journal
  ledger   journal plus effect ledger: every alert goes through Algorithm 4.1

The fake model is chapter 3's moody model: its "does this matter?" answer is a
fresh coin flip on every call, so asking twice can give two different answers.

Alerts go to the team's channel, a separate system with its own database file
(channel.db). Like most modern APIs it honors idempotency keys: a request that
repeats a key it has already processed gets the original message back. The
reask and journal modes send no key, as in chapter 3; the ledger mode sends the
effect key.

Usage:
    python scout.py <mode> <task_id> <workdir> <steps> <call_ms>

The work directory holds scout.db (the agent's store), channel.db (the channel),
and calls.log (one line per live model or tool call, written before the call).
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
CREATE TABLE IF NOT EXISTS effects (
    effect_key    TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL,
    action        TEXT NOT NULL,
    payload       TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN
                  ('intended', 'done', 'failed', 'unknown', 'compensated')),
    outcome       TEXT,
    updated_at    REAL NOT NULL
);
"""

CHANNEL_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    message_id  INTEGER PRIMARY KEY,
    idem_key    TEXT UNIQUE,
    task        TEXT NOT NULL,
    step        INTEGER NOT NULL,
    source      TEXT NOT NULL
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

    def record(self, kind: str, request: dict) -> None:
        self.file.write(f"{kind} {request.get('op')}\n")
        self.file.flush()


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


class PermanentError(Exception):
    """Raised by a sender when the receiver refuses a request for good."""


class EffectBlocked(Exception):
    """The action failed for good, or is waiting for a person to decide."""


class EffectLedger:
    """Algorithm 4.1 on SQLite, with the resend and hold policies of Algorithm 4.2."""

    def __init__(self, db: sqlite3.Connection, task_id: str):
        self.db, self.task_id = db, task_id             # autocommit connection

    def perform(self, key: str, action: str, payload: dict, send, *,
                keyed: bool, on_doubt: str = "resend"):
        row = self.db.execute("SELECT status, outcome FROM effects WHERE effect_key = ?",
                              (key,)).fetchone()
        if row and row[0] == "done":
            return json.loads(row[1])                                   # (1)
        if row and row[0] in ("failed", "unknown", "compensated"):
            raise EffectBlocked(f"{key} is {row[0]}")                   # (2)
        if row is None:
            self.db.execute(                                            # (3)
                "INSERT INTO effects (effect_key, task_id, action, payload, status, updated_at)"
                " VALUES (?, ?, ?, ?, 'intended', ?)",
                (key, self.task_id, action, json.dumps(payload), time.time()))
        elif not keyed and on_doubt == "hold":                          # (4)
            self._settle(key, "unknown", None)
            raise EffectBlocked(f"{key} is in doubt; held for review")
        try:
            outcome = send(payload, idempotency_key=key)                # (5)
        except PermanentError as err:
            self._settle(key, "failed", {"error": str(err)})
            raise
        self._settle(key, "done", outcome)                              # (6)
        return outcome

    def _settle(self, key: str, status: str, outcome) -> None:
        self.db.execute("UPDATE effects SET status = ?, outcome = ?, updated_at = ? "
                        "WHERE effect_key = ?",
                        (status, None if outcome is None else json.dumps(outcome),
                         time.time(), key))


class Channel:
    """The team's chat channel: another system, with its own database file.

    It honors idempotency keys. A request takes call_ms in total, half before
    the message is stored and half after, so a crash can land while the
    request is on its way or while the reply is on its way back.
    """

    def __init__(self, path: str, call_ms: int):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.executescript(CHANNEL_SCHEMA)
        self.half = call_ms / 2000

    def post(self, payload: dict, idempotency_key: str | None = None) -> dict:
        time.sleep(self.half)
        if idempotency_key is not None:
            row = self.db.execute("SELECT message_id FROM messages WHERE idem_key = ?",
                                  (idempotency_key,)).fetchone()
            if row:
                time.sleep(self.half)
                return {"message_id": row[0]}
        cur = self.db.execute("INSERT INTO messages (idem_key, task, step, source) "
                              "VALUES (?, ?, ?, ?)",
                              (idempotency_key, payload["task"], payload["step"],
                               payload["source"]))
        time.sleep(self.half)
        return {"message_id": cur.lastrowid}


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


def research(task: Task, state: ScoutState, journal, model: MoodyModel,
             tools: FakeTools, alert) -> None:
    """Algorithm 3.2 with the alert from chapter 3's opening story."""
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
            alert(state.step, source)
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
    channel = Channel(f"{workdir}/channel.db", int(call_ms))
    task = Task(db, task_id)
    companies = [f"Company {i + 1}" for i in range(int(steps))]

    print("READY", flush=True)
    state = task.load() or ScoutState(task_id, companies)
    journal = (NoJournal(calls) if mode == "reask"
               else StepJournal(db, task_id, calls, start_seq=state.seq))

    if mode == "ledger":
        ledger = EffectLedger(db, task_id)

        def alert(step: int, source: str) -> None:
            ledger.perform(f"{task_id}:alert:{step}", "alert",
                           {"task": task_id, "step": step, "source": source},
                           channel.post, keyed=True)
    else:
        def alert(step: int, source: str) -> None:
            channel.post({"task": task_id, "step": step, "source": source})

    research(task, state, journal, model, tools, alert)
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
