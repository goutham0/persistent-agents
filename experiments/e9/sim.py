"""The harness for experiment E9: two runtimes, one world, simulated time.

Each case-study agent is written once, as a step function, and runs on two
runtimes:

  baseline   a careful conventional build. It checkpoints the task's state after
             every step, the pattern most agent frameworks provide, and a crashed or
             failed step runs again from that checkpoint (three retries, 4 to 16 seconds
             apart; with option "patient", fifteen, backing off to 30 minutes). Tools and model are
             called directly, effects are sent without idempotency keys (with option
             "keys", with a key derived from the task and effect name), memories
             are written as soon as they are known, a wait is a status on the task
             row, and the event endpoint resumes a task only if it is waiting for
             that event (otherwise it answers 409 and the sender may retry).
  durable    the book's design: the step journal (chapter 3), the effect ledger
             with derived keys and an in-doubt policy per receiver (chapter 4),
             suspend-and-wake with a mailbox (chapter 5), staged memories committed
             with the checkpoint (chapter 6), tasks that move to a new manifest
             version only at a step boundary (chapter 7), and refused model calls
             that suspend with exponential backoff and jitter (chapter 8).

Both runtimes keep their state in a real SQLite database. Time is simulated: a
discrete-event loop runs four weeks of work in seconds. A step runs as one unit
at its claim time, and its operations advance a local clock, so a crash, a
deploy, or an outage can land between any two operations. The world (reviewers,
customers, vendors, HR, the services that receive effects) is the same for both
runtimes: every external behaviour is drawn from a random stream keyed by seed,
task, and occurrence, never by the order of calls.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import random
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass

MIN, HOUR, DAY = 60.0, 3600.0, 86400.0


# ------------------------------------------------------------------ randomness

def rng_for(*parts) -> random.Random:
    """A random stream fixed by its name, so both runtimes see the same world."""
    h = hashlib.sha256(json.dumps(parts, default=str).encode()).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


def lognormal(rng: random.Random, median: float, sigma: float) -> float:
    return median * math.exp(rng.gauss(0, sigma))


def request_hash(request: dict) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------ faults

@dataclass
class Faults:
    mtbf: float = 600.0           # mean seconds of step execution between worker crashes
    lost: float = 0.02            # effect applied, response lost (the caller times out)
    refused: float = 0.01         # connection refused, nothing applied
    tool_timeout: float = 0.02    # read-only tool timed out (safe to retry)
    model_error: float = 0.003    # transient model error
    dup_events: float = 0.05      # events delivered a second time, 1 to 600 s later
    deploys: bool = True          # every day at 14:00, workers and endpoint down 120 s
    outage: tuple | None = (8 * DAY + 10 * HOUR, 8 * DAY + 12 * HOUR)
    upgrade_at: float | None = 14 * DAY + 14 * HOUR   # manifest version 2 ships


NO_FAULTS = Faults(mtbf=math.inf, lost=0.0, refused=0.0, tool_timeout=0.0, model_error=0.0,
                   dup_events=0.0, deploys=False, outage=None)


class Crash(Exception):
    """The worker died. Nothing after this point happened; the open transaction rolls back."""


class Timeout(Exception):
    """The effect was applied, but its response never came back."""


class Refused(Exception):
    """The request never reached the service."""


class ModelError(Exception):
    """A transient model error, or the provider is down."""


class Backoff(Exception):
    """Durable runtime: suspend the task and try the step again later."""


class Held(Exception):
    """Durable runtime: an effect is in doubt and waits for a person."""


class ReplayDivergence(Exception):
    pass


class StepFailed(Exception):
    """Baseline runtime: the step raised; the framework retries it from the checkpoint."""


# ------------------------------------------------------------------ transitions

class Next:
    """Run the next step at once."""


@dataclass
class Wait:
    """Suspend until one of the keys has an event, or until the deadline."""
    keys: list
    deadline: float


@dataclass
class Done:
    outcome: str


# ------------------------------------------------------------------ services

class Service:
    """A system that receives effects. mode: keys | natural | plain; lookup: can be searched."""

    def __init__(self, sim: "Sim", name: str, mode: str, lookup: bool):
        self.sim, self.name, self.mode, self.lookup = sim, name, mode, lookup
        self.deliveries: list[dict] = []
        self.by_key: dict = {}
        self.by_natural: dict = {}
        self.by_ref: dict = {}

    def send(self, ctx: "Ctx", logical: str, payload: dict, key=None, natural=None,
             by: str = "agent") -> dict:
        f = self.sim.faults
        rng = self.sim.frng
        if by == "agent":
            ctx.advance(rng.uniform(0.2, 0.8))
        r = rng.random() if by == "agent" else 1.0
        if r < f.refused:
            raise Refused(self.name)
        d = None
        if self.mode == "keys" and key is not None:
            d = self.by_key.get(key)
        elif self.mode == "natural" and natural is not None:
            d = self.by_natural.get(natural)
            if d is not None:                # an upsert: the latest write wins
                d["payload"] = payload
                d["writes"] = d.get("writes", 1) + 1
        if d is None:
            d = {"id": len(self.deliveries) + 1, "service": self.name, "task": ctx.task,
                 "logical": logical, "t": ctx.t, "by": by, "ref": key,
                 "cause": self.sim.cause.get(ctx.task, "first"),
                 "version": ctx.version, "payload": payload, "active": True}
            self.deliveries.append(d)
            if key is not None:
                self.by_key[key] = d
                self.by_ref[key] = d
            if natural is not None:
                self.by_natural[natural] = d
            self.sim.study.on_delivery(self, d)
        if r < f.refused + f.lost:
            raise Timeout(self.name)
        return {"id": d["id"], "at": d["t"]}

    def find(self, ref: str):
        return self.by_ref.get(ref)


# ------------------------------------------------------------------ the step context

class Ctx:
    """What a step sees. The runtime behind it decides what each call means."""

    def __init__(self, rt, task: str, t: float, version: int):
        self.rt, self.task, self.t0, self.t, self.version = rt, task, t, t, version
        mtbf = rt.sim.faults.mtbf
        self.crash_at = t + (rt.sim.frng.expovariate(1 / mtbf) if mtbf < math.inf else math.inf)
        self.event = None
        self.live_calls = 0        # model calls made in this attempt
        self.kept_calls = 0        # of those, how many a later attempt can reuse

    def advance(self, dt: float) -> None:
        self.t += dt
        self.rt.sim.check_deploy(self)

    def point(self) -> None:
        self.rt.sim.crash_point(self)

    def model(self, op: str, **request) -> dict:
        return self.rt.model(self, op, request)

    def tool(self, op: str, **request) -> dict:
        return self.rt.tool(self, op, request)

    def effect(self, name: str, service: str, payload: dict | None = None, natural=None) -> dict:
        return self.rt.effect(self, name, service, payload or {}, natural)

    def remember(self, subject: str, attribute: str, value) -> None:
        self.rt.remember(self, subject, attribute, value)

    def peek(self, key: str) -> bool:
        """Has an event with this key arrived? (Used for cancellations.)"""
        return self.rt.peek(self, key)


# ------------------------------------------------------------------ the simulation

class Sim:
    def __init__(self, study_cls, build: str, seed: int, faults: Faults, scale: float = 1.0,
                 flags: tuple = ("cancel", "shipped"), options: tuple = ()):
        self.build, self.seed, self.faults = build, seed, faults
        self.flags = flags          # baseline: event kinds its endpoint keeps when not waiting
        self.options = options      # baseline: "keys" (derived idempotency keys), "patient" (long retries)
        self.heap: list = []
        self.n = 0
        self.now = 0.0
        self.c = Counter()
        self.frng = rng_for(seed, study_cls.name, build, "faults")
        self.erng = rng_for(seed, study_cls.name, build, "events")
        self.token = defaultdict(int)
        self.busy_until = defaultdict(float)
        self.emitted: dict[str, float] = {}       # event key -> first emission time
        self.accepted: set[str] = set()           # event keys accepted at least once
        self.steps_versions = defaultdict(set)    # baseline: versions seen by one step
        self.task_versions = defaultdict(set)     # versions under which a task's steps committed
        self.cause: dict = {}                     # why the current attempt of a step is running
        self.calls_by_task = Counter()
        self.tokens_by_task = Counter()
        self.study = study_cls(self, scale)
        self.services = {name: Service(self, name, mode, lookup)
                         for name, (mode, lookup) in self.study.services.items()}
        self.rt = (Durable if build == "durable" else Baseline)(self)
        self.windows = []
        if faults.deploys:
            self.windows = [(d * DAY + 14 * HOUR, d * DAY + 14 * HOUR + 120) for d in range(60)]

    # -- the event loop
    def at(self, t: float, fn, *args) -> None:
        heapq.heappush(self.heap, (t, self.n, fn, args))
        self.n += 1

    def run(self, until: float) -> None:
        for task_id, start, state in self.study.tasks():
            self.rt.create(task_id, state, start)
        while self.heap:
            t, _, fn, args = heapq.heappop(self.heap)
            if t > until:
                break
            self.now = t
            fn(*args)

    def down(self, t: float):
        for a, b in self.windows:
            if a <= t < b:
                return b
        return None

    def version_at(self, t: float) -> int:
        u = self.faults.upgrade_at
        return 2 if u is not None and t >= u else 1

    def schedule_claim(self, task: str, t: float) -> None:
        t = max(t, self.busy_until[task])
        end = self.down(t)
        if end is not None:
            t = end + self.frng.uniform(0, 1)
        self.token[task] += 1
        self.at(t, self.rt.claim, task, self.token[task])

    # -- faults inside a step
    def crash_point(self, ctx: Ctx) -> None:
        """The worker's crash clock ran out: it dies here, before the next operation."""
        if ctx.t >= ctx.crash_at:
            self.c["crashes"] += 1
            raise Crash("worker")

    def check_deploy(self, ctx: Ctx) -> None:
        for a, _ in self.windows:
            if ctx.t0 < a <= ctx.t:
                ctx.t = a
                self.c["deploy_kills"] += 1
                raise Crash("deploy")
            if a > ctx.t:
                break

    # -- the model provider
    def call_model(self, ctx: Ctx, request: dict) -> dict:
        f = self.faults
        if f.outage and f.outage[0] <= ctx.t < f.outage[1]:
            ctx.advance(10.0)
            self.c["model_refused"] += 1
            raise ModelError("outage")
        if self.frng.random() < f.model_error:
            ctx.advance(2.0)
            self.c["model_errors"] += 1
            raise ModelError("transient")
        tin, tout, lo, hi = self.study.MODEL_OPS[request["op"]]
        ctx.advance(self.frng.uniform(lo, hi))
        response = self.study.answer(request, self.frng)
        ctx.live_calls += 1
        self.c["model_calls"] += 1
        self.c["tokens_in"] += tin
        self.c["tokens_out"] += tout
        self.calls_by_task[ctx.task] += 1
        self.tokens_by_task[ctx.task] += tin + tout
        return response

    def call_tool(self, ctx: Ctx, request: dict) -> dict:
        for attempt in range(4):
            ctx.advance(self.frng.uniform(0.3, 1.5))
            if self.frng.random() >= self.faults.tool_timeout:
                return self.study.tool(request)
            self.c["tool_timeouts"] += 1
        raise ModelError("tool unavailable")

    # -- events from the world
    def emit(self, t: float, key: str, body: dict, policy: str) -> None:
        """An actor sends an event. The sender retries on failure by its own policy."""
        if key not in self.emitted:
            self.emitted[key] = (t, body["task"])
        ev = {"key": key, "body": body, "msg": f"{key}#{body.get('msg', 0)}"}
        self.at(t, self.attempt, ev, policy, 0)
        if self.erng.random() < self.faults.dup_events:
            self.at(t + self.erng.uniform(1, 600), self.attempt, ev, policy, 0)

    def attempt(self, ev: dict, policy: str, n: int) -> None:
        ok = self.down(self.now) is None and self.rt.deliver(ev)
        self.c["event_attempts"] += 1
        if ok:
            self.accepted.add(ev["key"])
            return
        self.c["event_refusals"] += 1
        delay = retry_delay(policy, n, self.erng)
        if delay is not None:
            self.at(self.now + delay, self.attempt, ev, policy, n + 1)

    # -- the end
    def lost_events(self, final: dict) -> Counter:
        """Events the task still needed that never got through: emitted before the
        task finished, and no copy of them accepted."""
        lost = Counter()
        for key, (t, task) in self.emitted.items():
            if key in self.accepted:
                continue
            status, st = final[task]
            if status in ("completed", "failed") and t >= st.get("_done_at", float("inf")):
                continue
            lost[key.split(":")[0]] += 1
        return lost


def retry_delay(policy: str, n: int, rng: random.Random):
    """How each sender retries a delivery that failed (endpoint down, or 409)."""
    if policy == "ui":            # a reviewer's click: the page retries, then the person may
        if n < 2:
            return 60.0
        if n == 2:
            return rng.uniform(5 * MIN, 60 * MIN) if rng.random() < 0.8 else None
        return 60.0 if n < 5 else None
    if policy == "vendor":        # a vendor webhook: three retries, five minutes apart
        return 300.0 if n < 3 else None
    if policy == "mail":          # inbound mail webhook: every ten minutes for an hour
        return 600.0 if n < 6 else None
    if policy == "hr":            # the HR system: every 15 minutes for a day
        return 900.0 if n < 96 else None
    if policy == "internal":      # the harness's own person, always retried
        return 60.0
    raise ValueError(policy)


# ------------------------------------------------------------------ the durable runtime

DURABLE_SCHEMA = """
CREATE TABLE tasks (task_id TEXT PRIMARY KEY, status TEXT, state TEXT, seq INT,
    manifest_ver INT, wake_at REAL, backoff INT DEFAULT 0, hold_key TEXT, updated_at REAL);
CREATE TABLE step_journal (task_id TEXT, seq INT, kind TEXT, request_hash TEXT,
    response TEXT, manifest_ver INT, PRIMARY KEY (task_id, seq));
CREATE TABLE effects (effect_key TEXT PRIMARY KEY, task_id TEXT, action TEXT, service TEXT,
    status TEXT, outcome TEXT, updated_at REAL);
CREATE TABLE events (event_id INTEGER PRIMARY KEY, correlation_key TEXT, msg TEXT UNIQUE,
    body TEXT, received_at REAL);
CREATE INDEX events_key ON events (correlation_key, event_id);
CREATE TABLE wake_conditions (correlation_key TEXT, task_id TEXT, expires_at REAL,
    PRIMARY KEY (correlation_key, task_id));
CREATE TABLE memories (memory_key TEXT PRIMARY KEY, task_id TEXT, journal_seq INT,
    subject TEXT, attribute TEXT, value TEXT, written_at REAL);
"""


class Journal:
    """Algorithm 3.1: record every model and tool call; on replay, return the record."""

    def __init__(self, rt: "Durable", ctx: Ctx, start_seq: int):
        self.rt, self.ctx, self.seq = rt, ctx, start_seq
        rows = rt.db.execute("SELECT seq, request_hash, response FROM step_journal "
                             "WHERE task_id = ? AND seq > ?", (ctx.task, start_seq)).fetchall()
        self.recorded = {s: (h, json.loads(r)) for s, h, r in rows}

    def call(self, kind: str, request: dict, fn):
        seq = self.seq + 1
        h = request_hash(request)
        if seq in self.recorded:
            recorded_hash, response = self.recorded.pop(seq)
            if recorded_hash != h:
                raise ReplayDivergence(self.ctx.task, seq)
            self.seq = seq
            self.rt.sim.c["replayed_calls"] += 1
            return response
        response = fn(request)               # may raise; the position stays free
        self.seq = seq
        self.ctx.point()                     # a crash here loses the answer
        self.rt.db.execute("INSERT INTO step_journal VALUES (?, ?, ?, ?, ?, ?)",
                           (self.ctx.task, self.seq, kind, h, json.dumps(response),
                            self.ctx.version))
        if kind == "model":
            self.ctx.kept_calls += 1
        self.ctx.point()
        return response


class Durable:
    POLICY = {("keys", False): "resend", ("keys", True): "resend",
              ("natural", True): "resend", ("natural", False): "resend",
              ("plain", True): "reconcile", ("plain", False): "hold"}

    def __init__(self, sim: Sim):
        self.sim = sim
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.executescript(DURABLE_SCHEMA)
        self.old_version_steps: set = set()

    # -- tasks
    def create(self, task: str, state: dict, start: float) -> None:
        self.db.execute("INSERT INTO tasks VALUES (?, 'suspended', ?, 0, ?, ?, 0, NULL, ?)",
                        (task, json.dumps(state), self.sim.version_at(start), start, start))
        self.sim.schedule_claim(task, start)

    def claim(self, task: str, token: int) -> None:
        sim = self.sim
        if token != sim.token[task]:
            return
        status, state, seq, ver, backoff, hold = self.db.execute(
            "SELECT status, state, seq, manifest_ver, backoff, hold_key FROM tasks "
            "WHERE task_id = ?", (task,)).fetchone()
        if status in ("completed", "failed"):
            return
        if hold is not None:
            st = self.db.execute("SELECT status FROM effects WHERE effect_key = ?",
                                 (hold,)).fetchone()[0]
            if st == "unknown":
                return                       # still with the person; their event will wake it
            self.db.execute("UPDATE tasks SET hold_key = NULL WHERE task_id = ?", (task,))
        st = json.loads(state)
        current = sim.version_at(sim.now)
        pending = self.db.execute("SELECT manifest_ver FROM step_journal WHERE task_id = ? "
                                  "AND seq > ? ORDER BY seq LIMIT 1", (task, seq)).fetchone()
        version = pending[0] if pending else current      # move only at a step boundary
        if pending and pending[0] != current:
            self.old_version_steps.add((task, seq))
        ctx = Ctx(self, task, sim.now, version)
        ctx.journal = Journal(self, ctx, seq)
        ctx.staged = []
        self.db.execute("DELETE FROM wake_conditions WHERE task_id = ?", (task,))
        self.db.execute("UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?",
                        (sim.now, task))
        sim.c["attempts"] += 1
        try:
            wait = st.get("_wait")
            if wait and not wait["keys"]:
                ctx.event = {"timeout": True}
            elif wait:
                ev = ctx.journal.call("tool", {"op": "mailbox", "keys": wait["keys"],
                                               "after": st.get("_cursor", 0),
                                               "deadline": wait["deadline"]},
                                      lambda req: self.read_mailbox(ctx, req))
                if ev is None:               # woken early for nothing: wait again
                    self.commit(ctx, st, Wait(wait["keys"], wait["deadline"]))
                    return
                if "id" in ev:
                    st["_cursor"] = ev["id"]
                ctx.event = ev
            else:
                ctx.event = {"timeout": True}
            st.pop("_wait", None)
            transition = sim.study.step(ctx, st)
            ctx.point()
            self.commit(ctx, st, transition)
        except Crash:
            self.abandon(ctx)
            sim.cause[task] = "crash"
            sim.schedule_claim(task, ctx.t + sim.frng.uniform(20, 30) + sim.frng.uniform(0, 1))
        except Backoff:
            sim.cause[task] = "backoff"
            self.abandon(ctx)
            delay = min(30 * MIN, MIN * 2 ** backoff) * sim.frng.uniform(0.5, 1.5)
            self.db.execute("UPDATE tasks SET status = 'suspended', wake_at = ?, backoff = ? "
                            "WHERE task_id = ?", (ctx.t + delay, backoff + 1, task))
            sim.c["backoffs"] += 1
            sim.busy_until[task] = ctx.t
            sim.schedule_claim(task, ctx.t + delay)
        except Held as held:
            self.abandon(ctx)
            sim.cause[task] = "held"
            key = held.args[0]
            self.db.execute("UPDATE tasks SET status = 'suspended', hold_key = ? WHERE task_id = ?",
                            (key, task))
            self.db.execute("INSERT OR IGNORE INTO wake_conditions VALUES (?, ?, ?)",
                            (f"review:{key}", task, 1e18))
            sim.busy_until[task] = ctx.t
            sim.at(ctx.t + lognormal(sim.frng, 2 * HOUR, 0.8), self.person, key)
        except ReplayDivergence:
            self.abandon(ctx)
            sim.c["divergences"] += 1
            self.db.execute("UPDATE tasks SET status = 'failed' WHERE task_id = ?", (task,))

    def abandon(self, ctx: Ctx) -> None:
        if self.db.in_transaction:
            self.db.execute("ROLLBACK")
        self.sim.c["wasted_calls"] += ctx.live_calls - ctx.kept_calls
        self.sim.busy_until[ctx.task] = ctx.t

    def read_mailbox(self, ctx: Ctx, req: dict):
        marks = ",".join("?" * len(req["keys"]))
        row = None
        if req["keys"]:
            row = self.db.execute(
                f"SELECT event_id, correlation_key, body FROM events WHERE correlation_key "
                f"IN ({marks}) AND event_id > ? AND received_at < ? AND received_at <= ? "
                f"ORDER BY event_id LIMIT 1",
                (*req["keys"], req["after"], req["deadline"], ctx.t)).fetchone()
        if row:
            return {"id": row[0], "key": row[1], "body": json.loads(row[2])}
        if ctx.t >= req["deadline"]:
            return {"timeout": True}
        return None

    def commit(self, ctx: Ctx, st: dict, transition) -> None:
        """Algorithm 6.1's transaction: checkpoint, staged memories, and the wait, together."""
        sim, db, task = self.sim, self.db, ctx.task
        db.execute("BEGIN")
        for m in ctx.staged:
            db.execute("INSERT OR IGNORE INTO memories VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (m["key"], task, m["seq"], m["subject"], m["attribute"],
                        json.dumps(m["value"]), ctx.t))
        status, wake_at, claim_at = "pending", None, ctx.t + sim.frng.uniform(0, 1)
        if isinstance(transition, Done):
            status, claim_at = "completed", None
            st["_outcome"], st["_done_at"] = transition.outcome, ctx.t
        elif isinstance(transition, Wait):
            st["_wait"] = {"keys": transition.keys, "deadline": transition.deadline}
            found = None
            if transition.keys:
                marks = ",".join("?" * len(transition.keys))
                found = db.execute(
                    f"SELECT 1 FROM events WHERE correlation_key IN ({marks}) AND event_id > ? "
                    f"AND received_at < ? LIMIT 1",
                    (*transition.keys, st.get("_cursor", 0), transition.deadline)).fetchone()
            if not found:
                status, wake_at, claim_at = "suspended", transition.deadline, transition.deadline
                for k in transition.keys:
                    db.execute("INSERT OR REPLACE INTO wake_conditions VALUES (?, ?, ?)",
                               (k, task, transition.deadline))
        db.execute("UPDATE tasks SET status = ?, state = ?, seq = ?, manifest_ver = ?, "
                   "wake_at = ?, backoff = 0, updated_at = ? WHERE task_id = ?",
                   (status, json.dumps(st), ctx.journal.seq, ctx.version, wake_at, ctx.t, task))
        ctx.point()                          # a crash here rolls the whole step back
        db.execute("COMMIT")
        sim.c["steps"] += 1
        sim.task_versions[task].add(ctx.version)
        sim.cause.pop(task, None)
        sim.busy_until[task] = ctx.t
        if claim_at is not None:
            sim.schedule_claim(task, claim_at)

    # -- what a step can do
    def model(self, ctx: Ctx, op: str, req: dict) -> dict:
        request = {"op": op, **self.sim.study.manifest(ctx.version, op), **req}
        for attempt in range(3):
            try:
                return ctx.journal.call("model", request,
                                        lambda r: self.sim.call_model(ctx, r))
            except ModelError as err:
                if str(err) == "outage":
                    raise Backoff()
                ctx.advance(1.0)
        raise Backoff()

    def tool(self, ctx: Ctx, op: str, req: dict) -> dict:
        try:
            return ctx.journal.call("tool", {"op": op, **req},
                                    lambda r: self.sim.call_tool(ctx, r))
        except ModelError:
            raise Backoff()

    def peek(self, ctx: Ctx, key: str) -> bool:
        def read(req):
            row = self.db.execute("SELECT 1 FROM events WHERE correlation_key = ? AND "
                                  "received_at <= ?", (key, ctx.t)).fetchone()
            return {"seen": row is not None}
        return ctx.journal.call("tool", {"op": "peek", "key": key}, read)["seen"]

    def effect(self, ctx: Ctx, name: str, service: str, payload: dict, natural) -> dict:
        """Algorithms 4.1 and 4.2: intent first, a derived key, and a policy for doubt."""
        sim, db = self.sim, self.db
        svc = sim.services[service]
        key = f"{ctx.task}:{name}"
        row = db.execute("SELECT status, outcome FROM effects WHERE effect_key = ?",
                         (key,)).fetchone()
        if row and row[0] == "done":
            return json.loads(row[1])
        if row and row[0] == "unknown":
            raise Held(key)
        if row is None:
            db.execute("INSERT INTO effects VALUES (?, ?, ?, ?, 'intended', NULL, ?)",
                       (key, ctx.task, name, service, ctx.t))
            ctx.point()
        else:
            out = self.in_doubt(ctx, svc, key)
            if out is not None:
                return self.settle(ctx, key, out)
        for attempt in range(4):
            try:
                out = svc.send(ctx, name, payload, key=key, natural=natural)
            except Refused:
                ctx.advance(2.0 * 2 ** attempt)
                continue
            except Timeout:
                sim.c["effects_in_doubt"] += 1
                ctx.point()
                out = self.in_doubt(ctx, svc, key)
                if out is not None:
                    return self.settle(ctx, key, out)
                continue
            ctx.point()                      # a crash here leaves the effect in doubt
            return self.settle(ctx, key, out)
        raise Backoff()

    def in_doubt(self, ctx: Ctx, svc: Service, key: str):
        policy = self.POLICY[(svc.mode, svc.lookup)]
        if policy == "resend":
            self.sim.c["doubt_resend"] += 1
            return None
        if policy == "reconcile":
            self.sim.c["doubt_reconcile"] += 1
            ctx.advance(0.3)
            d = svc.find(key)
            return {"id": d["id"], "at": d["t"]} if d else None
        self.db.execute("UPDATE effects SET status = 'unknown', updated_at = ? "
                        "WHERE effect_key = ?", (ctx.t, key))
        self.sim.c["held"] += 1
        raise Held(key)

    def settle(self, ctx: Ctx, key: str, out: dict) -> dict:
        self.db.execute("UPDATE effects SET status = 'done', outcome = ?, updated_at = ? "
                        "WHERE effect_key = ?", (json.dumps(out), ctx.t, key))
        ctx.point()
        return out

    def remember(self, ctx: Ctx, subject: str, attribute: str, value) -> None:
        seq = ctx.journal.seq
        ctx.staged.append({"key": f"{ctx.task}:{subject}:{attribute}:{seq}", "seq": seq,
                           "subject": subject, "attribute": attribute, "value": value})

    # -- the world talks to the runtime
    def deliver(self, ev: dict) -> bool:
        """Algorithm 5.2: store the event, then wake whoever waits for it."""
        sim, db = self.sim, self.db
        db.execute("INSERT OR IGNORE INTO events (correlation_key, msg, body, received_at) "
                   "VALUES (?, ?, ?, ?)", (ev["key"], ev["msg"], json.dumps(ev["body"]), sim.now))
        woken = db.execute("SELECT task_id FROM wake_conditions WHERE correlation_key = ? "
                           "AND expires_at > ?", (ev["key"], sim.now)).fetchall()
        for (task,) in woken:
            db.execute("DELETE FROM wake_conditions WHERE task_id = ?", (task,))
            db.execute("UPDATE tasks SET status = 'pending' WHERE task_id = ? "
                       "AND status = 'suspended'", (task,))
            sim.schedule_claim(task, sim.now + sim.frng.uniform(0, 1))
        return True

    def person(self, key: str) -> None:
        """A person looks at an effect held in doubt, checks the receiver, and settles it."""
        sim = self.sim
        task, name, service, status = self.db.execute(
            "SELECT task_id, action, service, status FROM effects WHERE effect_key = ?",
            (key,)).fetchone()
        if status != "unknown":
            return
        svc = sim.services[service]
        d = svc.find(key)
        sim.c["person_checks"] += 1
        if d is not None:
            sim.c["held_already_delivered"] += 1
            out = {"id": d["id"], "at": d["t"]}
        else:
            ctx = Ctx(self, task, sim.now, sim.version_at(sim.now))
            out = svc.send(ctx, name, {}, key=key, by="person")
        self.db.execute("UPDATE effects SET status = 'done', outcome = ? WHERE effect_key = ?",
                        (json.dumps(out), key))
        sim.emit(sim.now, f"review:{key}", {"task": task, "msg": "person"}, "internal")

    def final(self):
        rows = self.db.execute("SELECT task_id, status, state FROM tasks").fetchall()
        return {t: (s, json.loads(st)) for t, s, st in rows}

    def memories(self):
        return self.db.execute("SELECT task_id, subject, attribute, value FROM memories").fetchall()

    def store_rows(self) -> dict:
        return {t: self.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("step_journal", "effects", "events", "memories")}


# ------------------------------------------------------------------ the baseline runtime

BASELINE_SCHEMA = """
CREATE TABLE tasks (task_id TEXT PRIMARY KEY, status TEXT, state TEXT, wait_keys TEXT,
    deadline REAL, resume_event TEXT, retries INT DEFAULT 0, updated_at REAL);
CREATE TABLE memories (memory_id INTEGER PRIMARY KEY, task_id TEXT, subject TEXT,
    attribute TEXT, value TEXT, written_at REAL);
CREATE TABLE flags (task_id TEXT, key TEXT, PRIMARY KEY (task_id, key));
"""


class Baseline:
    def __init__(self, sim: Sim):
        self.sim = sim
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.executescript(BASELINE_SCHEMA)

    def create(self, task: str, state: dict, start: float) -> None:
        self.db.execute("INSERT INTO tasks VALUES (?, 'waiting', ?, '[]', ?, NULL, 0, ?)",
                        (task, json.dumps(state), start, start))
        self.sim.schedule_claim(task, start)

    def claim(self, task: str, token: int) -> None:
        sim = self.sim
        if token != sim.token[task]:
            return
        status, state, keys, deadline, resume, retries = self.db.execute(
            "SELECT status, state, wait_keys, deadline, resume_event, retries FROM tasks "
            "WHERE task_id = ?", (task,)).fetchone()
        if status in ("completed", "failed"):
            return
        st = json.loads(state)
        version = sim.version_at(sim.now)
        sim.steps_versions[task].add(version)
        ctx = Ctx(self, task, sim.now, version)
        self.db.execute("UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?",
                        (sim.now, task))
        sim.c["attempts"] += 1
        try:
            if resume:
                ctx.event = json.loads(resume)
            else:
                ctx.event = {"timeout": True}
            transition = sim.study.step(ctx, st)
            ctx.point()
            self.commit(ctx, st, transition)
        except Crash:
            self.abandon(ctx)
            sim.cause[task] = "crash"
            sim.schedule_claim(task, ctx.t + sim.frng.uniform(20, 30) + sim.frng.uniform(0, 1))
        except StepFailed as err:
            self.abandon(ctx)
            sim.cause[task] = "error"
            if retries >= (15 if "patient" in sim.options else 3):
                sim.c["failed_tasks"] += 1
                sim.c[f"failed_{err.args[0]}"] += 1
                self.db.execute("UPDATE tasks SET status = 'failed', state = ? WHERE task_id = ?",
                                (json.dumps({**st, "_failed": err.args[0]}), task))
                return
            self.db.execute("UPDATE tasks SET retries = retries + 1 WHERE task_id = ?", (task,))
            delay = 2.0 * 2 ** (retries + 1)
            if "patient" in sim.options:     # backoff capped at 30 minutes, with jitter
                delay = min(30 * MIN, delay) * sim.frng.uniform(0.5, 1.5)
            sim.schedule_claim(task, ctx.t + delay)

    def abandon(self, ctx: Ctx) -> None:
        if self.db.in_transaction:
            self.db.execute("ROLLBACK")
        self.sim.c["wasted_calls"] += ctx.live_calls
        self.sim.busy_until[ctx.task] = ctx.t

    def commit(self, ctx: Ctx, st: dict, transition) -> None:
        sim, db, task = self.sim, self.db, ctx.task
        db.execute("BEGIN")
        status, keys, deadline, claim_at = "pending", [], None, ctx.t + sim.frng.uniform(0, 1)
        if isinstance(transition, Done):
            status, claim_at = "completed", None
            st["_outcome"], st["_done_at"] = transition.outcome, ctx.t
        elif isinstance(transition, Wait):
            status, keys, deadline = "waiting", transition.keys, transition.deadline
            claim_at = transition.deadline
        db.execute("UPDATE tasks SET status = ?, state = ?, wait_keys = ?, deadline = ?, "
                   "resume_event = NULL, retries = 0, updated_at = ? WHERE task_id = ?",
                   (status, json.dumps(st), json.dumps(keys), deadline, ctx.t, task))
        ctx.point()
        db.execute("COMMIT")
        sim.c["steps"] += 1
        sim.task_versions[task].add(ctx.version)
        sim.cause.pop(task, None)
        sim.busy_until[task] = ctx.t
        if len(sim.steps_versions[task]) > 1:
            sim.c["steps_mixed_versions"] += 1
        sim.steps_versions[task].clear()
        if claim_at is not None:
            sim.schedule_claim(task, claim_at)

    def model(self, ctx: Ctx, op: str, req: dict) -> dict:
        request = {"op": op, **self.sim.study.manifest(ctx.version, op), **req}
        for attempt in range(3):
            try:
                response = self.sim.call_model(ctx, request)
            except ModelError as err:
                if str(err) == "outage":
                    raise StepFailed("model_outage")
                ctx.advance(1.0)
                continue
            ctx.point()                      # a crash during the call surfaces here, as in Journal.call
            return response
        raise StepFailed("model_error")

    def tool(self, ctx: Ctx, op: str, req: dict) -> dict:
        try:
            r = self.sim.call_tool(ctx, {"op": op, **req})
        except ModelError:
            raise StepFailed("tool_error")
        ctx.point()
        return r

    def peek(self, ctx: Ctx, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM flags WHERE task_id = ? AND key = ?",
                               (ctx.task, key)).fetchone() is not None

    def effect(self, ctx: Ctx, name: str, service: str, payload: dict, natural) -> dict:
        svc = self.sim.services[service]
        try:
            key = f"{ctx.task}:{name}" if "keys" in self.sim.options else None
            out = svc.send(ctx, name, payload, key=key, natural=natural)
        except (Timeout, Refused):
            raise StepFailed("effect_error")
        ctx.point()
        return out

    def remember(self, ctx: Ctx, subject: str, attribute: str, value) -> None:
        self.db.execute("INSERT INTO memories (task_id, subject, attribute, value, written_at) "
                        "VALUES (?, ?, ?, ?, ?)", (ctx.task, subject, attribute,
                                                   json.dumps(value), ctx.t))
        ctx.point()

    def deliver(self, ev: dict) -> bool:
        """Resume the task if it is waiting for this event; otherwise answer 409."""
        sim, db = self.sim, self.db
        task = ev["body"]["task"]
        row = db.execute("SELECT status, wait_keys FROM tasks WHERE task_id = ?",
                         (task,)).fetchone()
        if row is None:
            return False
        status, keys = row[0], json.loads(row[1] or "[]")
        kept = ev["key"].split(":")[0] in sim.flags
        if kept:                             # an event the developer expected out of turn
            db.execute("INSERT OR IGNORE INTO flags VALUES (?, ?)", (task, ev["key"]))
        waiting = status == "waiting" and sim.now >= sim.busy_until[task]
        if waiting and ev["key"] in keys:
            db.execute("UPDATE tasks SET status = 'pending', resume_event = ?, wait_keys = '[]' "
                       "WHERE task_id = ?", (json.dumps({"key": ev["key"], "body": ev["body"]}),
                                             task))
            sim.schedule_claim(task, sim.now + sim.frng.uniform(0, 1))
            return True
        return kept

    def final(self):
        rows = self.db.execute("SELECT task_id, status, state FROM tasks").fetchall()
        return {t: (s, json.loads(st)) for t, s, st in rows}

    def memories(self):
        return self.db.execute("SELECT task_id, subject, attribute, value FROM memories").fetchall()

    def store_rows(self) -> dict:
        return {"memories": self.db.execute("SELECT count(*) FROM memories").fetchone()[0]}
