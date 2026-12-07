"""Experiment E4, child process: one Scout task that sends alerts and a briefing.

Every variant uses chapter 3's step journal for model and tool calls, so the
agent's decisions are identical on every run. The variants differ only in how
they perform side effects (HTTP requests to the harness's fake message service):

  naive        just send
  key-random   send with an idempotency key made fresh on every attempt (a common bug)
  key          send with an idempotency key derived from the task and the step
  ledger       effect ledger: record intent, send with the derived key, record outcome
  ledger-resend   ledger on a service without key support; resend when in doubt
  ledger-hold     ledger on a service without key support; hold for review when in doubt
  ledger-reconcile  ledger on a service without key support; when in doubt, ask the
                    service whether the message exists, and send only if it does not
  ledger-hold-old   ledger on a service that forgets keys after E4_RETAIN_S seconds;
                    when in doubt, resend with the key while the intent is younger
                    than that, and hold for review once it is older (table 4.2)

The service is "keyed" (honours the Idempotency-Key header), "keyed-ttl"
(honours it, but forgets a key after a retention window), "plain" (ignores
it), or "plain-lag" (ignores it, and its search shows a new message only after
a delay, like a search index that refreshes periodically), chosen by the harness.

Side files, flushed on every line: effects.log has one line per completed
effect with the time it took in milliseconds.

Usage:
    python agent.py <variant> <service> <task_id> <workdir> <steps> <call_ms> <port>
"""

import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (task_id TEXT PRIMARY KEY, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS step_journal (
    task_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
    request_hash TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY (task_id, seq));
CREATE TABLE IF NOT EXISTS effects (
    effect_key TEXT PRIMARY KEY, task_id TEXT NOT NULL, action TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('intended', 'done', 'unknown')),
    outcome TEXT, intended_at REAL);
"""


def request_hash(request: dict) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


class StepJournal:
    """Chapter 3, Algorithm 3.1 (the journaled call), on SQLite."""

    def __init__(self, db, task_id: str, start_seq: int):
        self.db, self.task_id, self.seq = db, task_id, start_seq
        rows = db.execute("SELECT seq, request_hash, response FROM step_journal "
                          "WHERE task_id = ? AND seq > ? ORDER BY seq",
                          (task_id, start_seq)).fetchall()
        self.recorded = {s: (h, json.loads(r)) for s, h, r in rows}

    def call(self, kind: str, request: dict, fn):
        self.seq += 1
        h = request_hash(request)
        if self.seq in self.recorded:
            recorded_hash, response = self.recorded.pop(self.seq)
            assert recorded_hash == h, "replay divergence"
            return response
        response = fn(request)
        self.db.execute("INSERT INTO step_journal VALUES (?, ?, ?, ?, ?)",
                        (self.task_id, self.seq, kind, h, json.dumps(response)))
        return response


class FakeModel:
    """Deterministic: every third source matters, so each task has a known set of effects."""

    def __init__(self, call_ms: int, steps: int):
        self.latency, self.steps = call_ms / 1000, steps

    def plan(self, request):
        time.sleep(self.latency)
        return [f"source {i}" for i in range(self.steps)]

    def fetch(self, request):
        time.sleep(self.latency)
        return {"digest": hashlib.sha256(request["source"].encode()).hexdigest()[:16]}

    def assess(self, request):
        time.sleep(self.latency)
        return {"matters": int(request["source"].split()[-1]) % 3 == 0}

    def summarize(self, request):
        time.sleep(self.latency)
        return {"note": f"{request['source']}: pricing changed."}


class MessageService:
    """HTTP client for the harness's fake message service."""

    def __init__(self, port: int, service: str):
        self.url = f"http://127.0.0.1:{port}/{service}/send"
        self.lookup_url = f"http://127.0.0.1:{port}/{service}/lookup"

    def post(self, payload: dict, key: str | None) -> dict:
        headers = {"Content-Type": "application/json"}
        if key is not None:
            headers["Idempotency-Key"] = key
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode(),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())

    def lookup(self, task: str, ref: str) -> dict | None:
        """Search the service for a message we may have sent; None if not found."""
        query = urllib.parse.urlencode({"task": task, "ref": ref})
        with urllib.request.urlopen(f"{self.lookup_url}?{query}", timeout=10) as resp:
            found = json.loads(resp.read())
        return found or None


class EffectGateway:
    def __init__(self, variant: str, service: str, messages: MessageService, db,
                 task_id: str, log_path: str):
        self.variant, self.service, self.messages = variant, service, messages
        self.db, self.task_id = db, task_id
        self.log = open(log_path, "a", encoding="utf-8")

    def send(self, effect_key: str, action: str, payload: dict):
        started = time.perf_counter()
        if self.variant == "naive":
            outcome = self.messages.post(payload, None)
        elif self.variant == "key-random":
            outcome = self.messages.post(payload, uuid.uuid4().hex)
        elif self.variant == "key":
            outcome = self.messages.post(payload, effect_key)
        else:
            outcome = self.ledger_send(effect_key, action, payload)
        self.log.write(f"{1000 * (time.perf_counter() - started):.3f}\n")
        self.log.flush()
        return outcome

    def ledger_send(self, effect_key: str, action: str, payload: dict):
        """The effect ledger: intent before the action, outcome after it."""
        row = self.db.execute("SELECT status, outcome, intended_at FROM effects "
                              "WHERE effect_key = ?", (effect_key,)).fetchone()
        if row and row[0] == "done":
            return json.loads(row[1])                 # already happened: skip
        if row and row[0] == "unknown":
            return None                               # waiting for a person
        if row and row[0] == "intended":
            # A crash hit between intent and outcome. The action may or may not
            # have happened. A keyed service makes resending safe, but only
            # while it still remembers the key.
            keyed = self.service in ("keyed", "keyed-ttl")
            if (self.variant == "ledger-hold-old"
                    and time.time() - row[2] > float(os.environ["E4_RETAIN_S"])):
                self.db.execute("UPDATE effects SET status = 'unknown' WHERE effect_key = ?",
                                (effect_key,))
                return None
            if not keyed and self.variant == "ledger-hold":
                self.db.execute("UPDATE effects SET status = 'unknown' WHERE effect_key = ?",
                                (effect_key,))
                return None
            if not keyed and self.variant == "ledger-reconcile":
                found = self.messages.lookup(payload["task"], payload["ref"])
                if found is not None:
                    self.db.execute("UPDATE effects SET status = 'done', outcome = ? "
                                    "WHERE effect_key = ?", (json.dumps(found), effect_key))
                    return found
        else:
            self.db.execute("INSERT INTO effects (effect_key, task_id, action, payload, status, "
                            "intended_at) VALUES (?, ?, ?, ?, 'intended', ?)",
                            (effect_key, self.task_id, action, json.dumps(payload), time.time()))
        outcome = self.messages.post(payload, effect_key)
        self.db.execute("UPDATE effects SET status = 'done', outcome = ? WHERE effect_key = ?",
                        (json.dumps(outcome), effect_key))
        return outcome


@dataclass
class State:
    task_id: str
    plan: list[str] = field(default_factory=list)
    step: int = 0
    seq: int = 0
    briefing_sent: bool = False


def run(task_id, db, journal_start, model, effects) -> None:
    def save(state):
        db.execute("INSERT INTO tasks VALUES (?, ?) ON CONFLICT(task_id) "
                   "DO UPDATE SET state = excluded.state",
                   (task_id, json.dumps(asdict(state))))

    row = db.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    state = State(**json.loads(row[0])) if row else State(task_id)
    journal = StepJournal(db, task_id, state.seq)

    if not state.plan:
        state.plan = journal.call("model", {"op": "plan"}, model.plan)
        state.seq = journal.seq
        save(state)

    while state.step < len(state.plan):
        source = state.plan[state.step]
        page = journal.call("tool", {"op": "fetch", "source": source}, model.fetch)
        about = {"source": source, "digest": page["digest"]}
        verdict = journal.call("model", {"op": "assess", **about}, model.assess)
        if verdict["matters"]:
            effects.send(f"{task_id}:alert:{state.step}", "alert",
                         {"task": task_id, "ref": f"alert:{state.step}",
                          "text": f"Pricing change at {source}"})
            journal.call("model", {"op": "summarize", **about}, model.summarize)
        state.step += 1
        state.seq = journal.seq
        save(state)

    if not state.briefing_sent:
        effects.send(f"{task_id}:briefing", "briefing",
                     {"task": task_id, "ref": "briefing", "text": "Weekly briefing"})
        state.briefing_sent = True
        save(state)


def main() -> int:
    variant, service, task_id, workdir, steps, call_ms, port = sys.argv[1:8]
    db = sqlite3.connect(f"{workdir}/scout.db", isolation_level=None)
    db.executescript(SCHEMA)
    model = FakeModel(int(call_ms), int(steps))
    effects = EffectGateway(variant, service, MessageService(int(port), service), db,
                            task_id, f"{workdir}/effects.log")
    print("READY", flush=True)
    started = time.perf_counter()
    run(task_id, db, 0, model, effects)
    print(f"DONE {time.perf_counter() - started:.6f}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
