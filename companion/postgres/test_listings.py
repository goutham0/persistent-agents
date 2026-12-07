"""Runs the companion PostgreSQL code against a real PostgreSQL server.

Each file in listings/ is the complete, runnable PostgreSQL code behind one of
the book's algorithms or sections, or one of its two printed listings (2.1,
which the book prints abridged, and 6.1). The files are read unchanged; their
names keep an older numbering, and README.md maps each file to its Listing,
Algorithm, or Sect. in the book. The test supplies only what a file leaves to
its surroundings (fake models and senders, a worker object, the glue between
fragments) and checks that each does what the book says. Each check is
labelled with the Listing, Algorithm, or Sect. it tests.

    py test_listings.py "host=127.0.0.1 port=5432 user=postgres"
    py test_listings.py --quick "host=127.0.0.1 port=5432 user=postgres"

The argument is a libpq connection string without a database name. --quick
races wait_for against on_event 50 times instead of 300. The test creates a
scratch database, booktest_listings, and drops it at the end. It needs
psycopg 3 (pip install "psycopg[binary]").
"""

import hashlib
import re
import sys
import threading
import time
import types
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

HERE = Path(__file__).parent
LISTINGS = HERE / "listings"
DBNAME = "booktest_listings"
if "--help" in sys.argv or "-h" in sys.argv:
    print(__doc__)
    sys.exit(0)
QUICK = "--quick" in sys.argv
ARGS = [a for a in sys.argv[1:] if a != "--quick"]
BASE = ARGS[0] if ARGS else "host=127.0.0.1 port=5432 user=postgres"
DSN = f"{BASE} dbname={DBNAME}"
RACES = 50 if QUICK else 300

failures = 0


def check(ok, what):
    global failures
    print(("PASS  " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        failures += 1


def note(what):
    print("      " + what, flush=True)


def src(name):
    return (LISTINGS / name).read_text(encoding="utf-8")


def load(*names, ns=None):
    """Run listings, in order, in one namespace, as if they were one module."""
    ns = {} if ns is None else ns
    ns.setdefault("__name__", "listings")
    for name in names:
        exec(compile(src(name), name, "exec"), ns)
    return ns


def statements(script):
    """Split a SQL listing into statements, dropping comments, BEGIN and COMMIT."""
    lines = [re.sub(r"--.*$", "", line) for line in script.splitlines()]
    parts = [s.strip() for s in "\n".join(lines).split(";")]
    return [s for s in parts if s and s.upper() not in ("BEGIN", "COMMIT")]


def raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type as e:
        return e
    return None


class Crash(Exception):
    """Stands in for a process dying at this point."""


# ---- database fixtures ---------------------------------------------------------

def fresh_schema(conn, memory_listing="listing_2_1.sql"):
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
    conn.execute(src("listing_2_1.sql"))
    if memory_listing == "listing_6_1.sql":
        conn.execute("DROP TABLE memories")
        conn.execute(src("listing_6_1.sql"))
    conn.execute("INSERT INTO agents (agent_id, manifest, manifest_ver)"
                 " VALUES ('scout', '{}', 1)")


def add_task(conn, task_id, status="pending", state=None, owner=None,
             wake_at=None, updated_at=None):
    conn.execute(
        "INSERT INTO tasks (task_id, agent_id, status, state, lease_owner,"
        " lease_until, wake_at, updated_at)"
        " VALUES (%s, 'scout', %s, %s, %s,"
        "  CASE WHEN %s::text IS NULL THEN NULL ELSE now() + interval '30 seconds' END,"
        "  %s, coalesce(%s, now()))",
        (task_id, status, Jsonb(state or {}), owner, owner, wake_at, updated_at))


def db_now(conn):
    return conn.execute("SELECT now()").fetchone()[0]


def task_row(conn, task_id):
    return conn.execute("SELECT status, state, lease_owner, wake_at FROM tasks"
                        " WHERE task_id = %s", (task_id,)).fetchone()


def worker_ns():
    """The worker loop of Algorithm 2.1 (listing_2_3.py), with CLAIM filled in
    from its Claim procedure (listing_2_2.sql)."""
    ns = load("listing_2_3.py")
    ns["CLAIM"] = src("listing_2_2.sql")
    return ns


def suspending_handle(ns):
    """listing_2_3.py's TaskHandle with the save of Algorithm 5.1, line 8:
    the same fenced write, extended to set the status and the timer."""
    base, lease_lost = ns["TaskHandle"], ns["LeaseLost"]

    class Handle(base):
        def save(self, state, status=None, wake_at=None):
            with self.conn.transaction():
                cur = self.conn.execute(
                    "UPDATE tasks SET state = %(state)s,"
                    " status = coalesce(%(status)s, status), wake_at = %(wake_at)s,"
                    " lease_until = now() + interval '30 seconds', updated_at = now()"
                    " WHERE task_id = %(task)s AND lease_owner = %(worker)s",
                    {"state": Jsonb(state), "status": status, "wake_at": wake_at,
                     "task": self.task_id, "worker": self.worker})
                if cur.rowcount == 0:
                    raise lease_lost(self.task_id)
    return Handle


# ---- chapter 2 -----------------------------------------------------------------

def test_chapter_2(conn):
    fresh_schema(conn)
    check(True, "Listing 2.1 (complete schema): the reference schema creates its seven tables")
    ns = worker_ns()
    CLAIM, TaskHandle, LeaseLost = ns["CLAIM"], ns["TaskHandle"], ns["LeaseLost"]

    add_task(conn, "t1", state={"step": 0})
    row = conn.execute(CLAIM, {"worker": "w1"}).fetchone()
    check(row == ("t1", "scout", {"step": 0}),
          "Algorithm 2.1 (Claim): a pending task is claimed, with its last checkpoint")
    check(task_row(conn, "t1")[0::2] == ("running", "w1"),
          "Algorithm 2.1 (Claim): the claimed task is running under the claimer's lease")
    TaskHandle(conn, "w1", "t1").save({"step": 1})
    check(task_row(conn, "t1")[1] == {"step": 1}, "Algorithm 2.1 (Save): the fenced save writes the checkpoint")
    check(conn.execute(CLAIM, {"worker": "w2"}).fetchone() is None,
          "Algorithm 2.1 (Claim): a task under a live lease is not claimed again")

    conn.execute("UPDATE tasks SET lease_until = now() - interval '1 second'"
                 " WHERE task_id = 't1'")
    row = conn.execute(CLAIM, {"worker": "w2"}).fetchone()
    check(row is not None and row[0] == "t1" and row[2] == {"step": 1},
          "Algorithm 2.1 (Claim): a running task whose lease expired is claimed by another worker")
    err = raises(LeaseLost, TaskHandle(conn, "w1", "t1").save, {"step": 99})
    check(err is not None and task_row(conn, "t1")[1] == {"step": 1},
          "Algorithm 2.1 (Save): the old owner's save raises LeaseLost and changes nothing")
    TaskHandle(conn, "w2", "t1").save({"step": 2})
    check(task_row(conn, "t1")[1] == {"step": 2}, "Algorithm 2.1 (Save): the new owner's save goes through")

    add_task(conn, "t-later", status="suspended",
             wake_at=db_now(conn) + timedelta(hours=1))
    add_task(conn, "t-due", status="suspended",
             wake_at=db_now(conn) - timedelta(seconds=1))
    row = conn.execute(CLAIM, {"worker": "w3"}).fetchone()
    check(row is not None and row[0] == "t-due"
          and conn.execute(CLAIM, {"worker": "w3"}).fetchone() is None,
          "Algorithm 2.1 (Claim): a suspended task is claimed once its timer fires, and not before")

    # Many workers claiming at the same moment.
    for i in range(60):
        add_task(conn, f"many-{i:02d}")
    claimed, lock = [], threading.Lock()

    def claim_all(name):
        with psycopg.connect(DSN, autocommit=True) as c:
            while True:
                r = c.execute(CLAIM, {"worker": name}).fetchone()
                if r is None:
                    return
                with lock:
                    claimed.append(r[0])

    threads = [threading.Thread(target=claim_all, args=(f"wk{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(sorted(claimed) == [f"many-{i:02d}" for i in range(60)],
          "Algorithm 2.1 (Claim): six workers claiming at once get every task exactly once")

    # The worker loop: LeaseLost lets the task go and the loop carries on.
    add_task(conn, "loop-1", updated_at=db_now(conn) - timedelta(minutes=2))
    add_task(conn, "loop-2", updated_at=db_now(conn) - timedelta(minutes=1))

    class Stop(Exception):
        pass

    class Runtime:
        seen = []

        def run(self, agent_id, state, handle):
            self.seen.append(handle.task_id)
            if handle.task_id == "loop-1":
                raise LeaseLost("loop-1")
            raise Stop()

    rt = Runtime()
    raises(Stop, ns["work_forever"], DSN, rt)
    check(rt.seen == ["loop-1", "loop-2"],
          "Algorithm 2.1 (worker loop): work_forever lets a task go on LeaseLost and claims the next one")


# ---- chapter 3 -----------------------------------------------------------------

def test_chapter_3(conn):
    fresh_schema(conn)
    ns = load("listing_3_2.py")
    StepJournal, ReplayDivergence = ns["StepJournal"], ns["ReplayDivergence"]
    add_task(conn, "tj", status="running", owner="w1")
    live = Counter()

    def model(request):
        live["n"] += 1
        return {"answer": f"answer #{live['n']}", "request": request}

    j1 = StepJournal(conn, "tj", 0)
    a1 = j1.call("tool", {"op": "fetch", "url": "https://example.com/pricing"}, model)
    a2 = j1.call("model", {"op": "assess", "page": "pricing"}, model)
    check(live["n"] == 2 and j1.seq == 2, "Algorithm 3.1: two live calls are journaled as seq 1 and 2")

    j2 = StepJournal(conn, "tj", 0)
    r1 = j2.call("tool", {"op": "fetch", "url": "https://example.com/pricing"}, model)
    r2 = j2.call("model", {"op": "assess", "page": "pricing"}, model)
    check(live["n"] == 2 and (r1, r2) == (a1, a2),
          "Algorithm 3.1: a resumed journal returns the recorded answers without calling the model")
    j2.call("model", {"op": "summarize", "page": "pricing"}, model)
    check(live["n"] == 3 and j2.seq == 3, "Algorithm 3.1: the first call past the record goes live as seq 3")

    j3 = StepJournal(conn, "tj", 0)
    check(raises(ReplayDivergence, j3.call, "tool", {"op": "fetch", "url": "other"}, model)
          is not None and live["n"] == 3,
          "Algorithm 3.1: a different request on replay raises ReplayDivergence")
    j4 = StepJournal(conn, "tj", 2)
    check(sorted(j4.recorded) == [3], "Algorithm 3.1: a journal opened at start_seq 2 replays only seq 3")
    check(ns["request_hash"]({"b": 1, "a": [1, 2]}) == ns["request_hash"]({"a": [1, 2], "b": 1}),
          "Algorithm 3.1: the request hash does not depend on key order")

    stale = StepJournal(conn, "tj", 3)      # a worker that paused past its lease
    StepJournal(conn, "tj", 3).call("model", {"op": "next"}, model)
    check(raises(psycopg.errors.UniqueViolation, stale.call, "model", {"op": "next"}, model)
          is not None,
          "Algorithm 3.1: a stale worker recording the same position fails on the primary key")

    # Algorithm 3.2 (listing_3_3.py): Scout's research loop, crashed in the middle of a step.
    ns3 = {}
    exec("from dataclasses import dataclass, field, asdict", ns3)
    load("listing_3_1.py", "listing_3_2.py", "listing_3_3.py", ns=ns3)
    wns = worker_ns()
    add_task(conn, "tr", status="running", owner="w1")

    class Model:
        name = "model-x"

        def __init__(self, crash_on=None):
            self.calls, self.crash_on = Counter(), crash_on

        def plan(self, req):
            self.calls["plan"] += 1
            return ["src-a", "src-b", "src-c"]

        def assess(self, req):
            self.calls["assess"] += 1
            return {"matters": req["source"] != "src-b"}

        def summarize(self, req):
            self.calls["summarize"] += 1
            if req["source"] == self.crash_on:
                raise Crash()
            return {"note": f"what changed at {req['source']}"}

    class Tools:
        def __init__(self):
            self.calls = Counter()

        def fetch(self, req):
            self.calls["fetch"] += 1
            return {"digest": "d-" + req["source"]}

    TaskInputs, ScoutState = ns3["TaskInputs"], ns3["ScoutState"]
    state = ScoutState(task_id="tr", inputs=TaskInputs(
        goal="watch pricing", companies=["Harbor Grid"], sources=["src-a", "src-b", "src-c"]))
    m1, t1 = Model(crash_on="src-c"), Tools()
    raises(Crash, ns3["research"], wns["TaskHandle"](conn, "w1", "tr"), state, m1, t1)
    saved = task_row(conn, "tr")[1]
    check(saved["step"] == 2 and saved["seq"] == 6 and saved["note_refs"] == [4],
          "Algorithm 3.2: the checkpoint after a crash in step 3 covers steps 1 and 2 (seq 6)")

    resumed = ScoutState(**{**saved, "inputs": TaskInputs(**saved["inputs"])})
    m2, t2 = Model(), Tools()
    ns3["research"](wns["TaskHandle"](conn, "w1", "tr"), resumed, m2, t2)
    done = task_row(conn, "tr")[1]
    check(m2.calls == Counter({"summarize": 1}) and t2.calls == Counter(),
          "Algorithm 3.2: on resume, the plan and the crashed step's fetch and assess come from the journal")
    check(done["step"] == 3 and done["seq"] == 9 and done["note_refs"] == [4, 9],
          "Algorithm 3.2: the resumed task finishes with every note's journal position")

    # Section 3.3's claim about PostgreSQL: an update that changes a large value
    # writes a complete new copy of it, and the old copy stays until vacuum.
    conn.execute("CREATE TABLE toast_check (id INT PRIMARY KEY, n INT, state JSONB)")
    notes = [hashlib.sha256(str(i).encode()).hexdigest() * 8 for i in range(2000)]
    conn.execute("INSERT INTO toast_check VALUES (1, 0, %s)", (Jsonb({"notes": notes}),))
    toast = conn.execute("SELECT reltoastrelid::regclass::text FROM pg_class"
                         " WHERE relname = 'toast_check'").fetchone()[0]

    def toast_kb():
        return conn.execute("SELECT pg_relation_size(%s)", (toast,)).fetchone()[0] // 1024

    one = toast_kb()
    for i in range(10):
        notes.append(hashlib.sha256(f"x{i}".encode()).hexdigest() * 8)
        conn.execute("UPDATE toast_check SET state = %s WHERE id = 1", (Jsonb({"notes": notes}),))
    changed = toast_kb()
    for i in range(10):
        conn.execute("UPDATE toast_check SET n = n + 1 WHERE id = 1")
    unchanged = toast_kb()
    note(f"TOAST table: {one} KB after the insert, {changed} KB after 10 updates that change "
         f"the value, {unchanged} KB after 10 more that change only another column")
    check(changed >= 8 * one and unchanged == changed,
          "Sect. 3.3: each update that changes a large value writes a new copy of it; "
          "an update that leaves it alone does not")


# ---- chapter 4 -----------------------------------------------------------------

def test_chapter_4(conn):
    fresh_schema(conn)
    ns = load("listing_2_3.py", "listing_4_2.py")
    EffectLedger, PermanentError, EffectBlocked = (
        ns["EffectLedger"], ns["PermanentError"], ns["EffectBlocked"])
    add_task(conn, "tl", status="running", owner="w1")
    sends = Counter()

    def ok(payload, idempotency_key):
        sends[idempotency_key] += 1
        return {"message_id": "m-" + idempotency_key}

    def rejects(payload, idempotency_key):
        sends[idempotency_key] += 1
        raise PermanentError("channel archived")

    def status(key):
        r = conn.execute("SELECT status FROM effects WHERE effect_key = %s", (key,)).fetchone()
        return r and r[0]

    def intend(key):
        conn.execute("INSERT INTO effects (effect_key, task_id, action, payload, status)"
                     " VALUES (%s, 'tl', 'post_alert', '{}', 'intended')", (key,))

    led = EffectLedger(conn, "tl")
    first = led.perform("k7", "post_alert", {"text": "Acme raised prices"}, ok, keyed=True)
    again = led.perform("k7", "post_alert", {"text": "Acme raised prices"}, ok, keyed=True)
    check(sends["k7"] == 1 and again == first and status("k7") == "done",
          "Algorithm 4.1: a done effect is not sent again; the recorded outcome is returned")
    intend("k8")
    led.perform("k8", "post_alert", {}, ok, keyed=True)
    check(sends["k8"] == 1 and status("k8") == "done",
          "Algorithm 4.2: an effect in doubt at a keyed receiver is resent with the same key")
    intend("k9")
    e1 = raises(EffectBlocked, led.perform, "k9", "post_alert", {}, ok, keyed=False, on_doubt="hold")
    e2 = raises(EffectBlocked, led.perform, "k9", "post_alert", {}, ok, keyed=False, on_doubt="hold")
    check(e1 and e2 and sends["k9"] == 0 and status("k9") == "unknown",
          "Algorithm 4.2: under hold, an effect in doubt at an unkeyed receiver is held, and stays held")
    intend("k10")
    led.perform("k10", "post_alert", {}, ok, keyed=False)
    check(sends["k10"] == 1 and status("k10") == "done",
          "Algorithm 4.2: under resend, an effect in doubt at an unkeyed receiver is sent again")
    check(raises(PermanentError, led.perform, "k11", "post_alert", {}, rejects, keyed=True)
          and status("k11") == "failed"
          and raises(EffectBlocked, led.perform, "k11", "post_alert", {}, ok, keyed=True)
          and sends["k11"] == 1,
          "Algorithm 4.1: a permanent error marks the effect failed, and a failed effect is not retried")
    conn.execute("INSERT INTO effects (effect_key, task_id, action, payload, status)"
                 " VALUES ('k12', 'tl', 'post_alert', '{}', 'compensated')")
    check(raises(EffectBlocked, led.perform, "k12", "post_alert", {}, ok, keyed=True)
          and sends["k12"] == 0 and status("k12") == "compensated",
          "Algorithm 4.1: a compensated effect is not sent again")

    # Sect. 4.6 (listing_4_4.py): the transactional outbox and its relay.
    ddl = "\n".join(line[2:] for line in src("listing_4_4.py").splitlines()[:4])
    conn.execute(ddl)
    load("listing_4_4.py", ns=ns)
    add_task(conn, "to", status="running", owner="w1")
    w = ns["TaskHandle"](conn, "w1", "to")
    alerts = [("to:alert:1:channel", {"text": "a"}), ("to:alert:1:email", {"text": "b"})]
    ns["finish_step"](w, {"step": 1}, alerts)
    ns["finish_step"](w, {"step": 1}, alerts)        # the same step, run again
    rows = conn.execute("SELECT count(*) FROM outbox").fetchone()[0]
    check(rows == 2 and task_row(conn, "to")[1] == {"step": 1},
          "Sect. 4.6 (outbox): the step's alerts and its checkpoint commit together, once per key")
    conn.execute("UPDATE tasks SET lease_owner = 'w9' WHERE task_id = 'to'")
    lost = raises(ns["LeaseLost"], ns["finish_step"], w, {"step": 2}, [("to:alert:2", {"t": 1})])
    check(lost is not None and conn.execute(
              "SELECT count(*) FROM outbox WHERE effect_key = 'to:alert:2'").fetchone()[0] == 0,
          "Sect. 4.6 (outbox): a worker that lost its lease queues nothing")

    published = []

    def publish_then_crash(topic, payload, idempotency_key):
        published.append(idempotency_key)
        if len(published) == 2:
            raise Crash()

    class Idle(Exception):
        pass

    ns["time"] = types.SimpleNamespace(sleep=lambda s: (_ for _ in ()).throw(Idle()))
    raises(Crash, ns["relay"], conn, publish_then_crash)
    unsent = conn.execute("SELECT count(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]
    raises(Idle, ns["relay"], conn, lambda t, p, idempotency_key: published.append(idempotency_key))
    left = conn.execute("SELECT count(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]
    check(unsent == 2 and left == 0 and published == [
              "to:alert:1:channel", "to:alert:1:email", "to:alert:1:channel", "to:alert:1:email"],
          "Sect. 4.6 (outbox): a relay that crashes mid-batch leaves the batch unsent; the next relay "
          "sends it again with the same keys (at least once)")

    # Sect. 4.6 (listing_4_5.py): compensations, with a crash halfway through.
    load("listing_4_5.py", ns=ns)
    add_task(conn, "tc", status="running", owner="w1")
    led = EffectLedger(conn, "tc")
    forward = {"reserve_room": {"booking_id": "b1"}, "create_event": {"event_id": "e1"},
               "post_agenda": {"message_id": "m1"}, "post_alert": {"message_id": "m0"}}
    for action, outcome in forward.items():
        led.perform(f"tc:{action}", action, {}, lambda p, idempotency_key, o=outcome: o,
                    keyed=True)
    calls, crash_once = [], {"armed": True}

    def sender(name):
        def send(payload, idempotency_key):
            calls.append((name, idempotency_key))
            if name == "delete_event" and crash_once["armed"]:
                crash_once["armed"] = False
                raise Crash()
            return {"ok": name}
        return send

    senders = {n: sender(n) for n in ("cancel_room", "delete_event", "post_message")}
    raises(Crash, ns["compensate"], conn, led, "tc", senders)
    mid = dict(conn.execute("SELECT effect_key, status FROM effects WHERE task_id = 'tc'").fetchall())
    ns["compensate"](conn, led, "tc", senders)
    end = dict(conn.execute("SELECT effect_key, status FROM effects WHERE task_id = 'tc'").fetchall())
    check([c[0] for c in calls] == ["post_message", "delete_event", "delete_event", "cancel_room"]
          and calls[1][1] == calls[2][1] == "tc:create_event:undo",
          "Sect. 4.6 (compensation): compensations run newest first; after a crash, the undo in doubt is resent "
          "with the same key and finished undos are not repeated")
    check(mid["tc:post_agenda"] == "compensated" and mid["tc:create_event"] == "done"
          and all(end[f"tc:{a}"] == "compensated" for a in ("reserve_room", "create_event", "post_agenda"))
          and end["tc:post_alert"] == "done"
          and all(end[f"tc:{a}:undo"] == "done" for a in ("reserve_room", "create_event", "post_agenda")),
          "Sect. 4.6 (compensation): every action with an undo ends compensated; an action without one is left alone")


# ---- chapter 5 -----------------------------------------------------------------

def test_chapter_5(conn):
    fresh_schema(conn)
    ns = load("listing_2_3.py", "listing_4_2.py", "listing_5_3.py", "listing_5_4.py")
    ns["CLAIM"] = src("listing_2_2.sql")
    Handle, Suspended = suspending_handle(ns), ns["Suspended"]
    wait_for, on_event = ns["wait_for"], ns["on_event"]
    hour = timedelta(hours=1)

    add_task(conn, "wa", status="running", owner="w1")
    check(on_event(conn, "approval:a", {"approved": True}) == "kept",
          "Algorithm 5.2: an event with nobody waiting is kept")
    got = wait_for(Handle(conn, "w1", "wa"), {}, "approval:a", db_now(conn) + hour)
    check(got == {"approved": True} and task_row(conn, "wa")[0] == "running",
          "Algorithm 5.1: an event that arrived first is returned at once; the task never suspends")

    add_task(conn, "wb", status="running", owner="w1")
    deadline = db_now(conn) + hour
    s = raises(Suspended, wait_for, Handle(conn, "w1", "wb"), {"at": "wait"}, "approval:b", deadline)
    st, state, _, wake = task_row(conn, "wb")
    cond = conn.execute("SELECT task_id, expires_at FROM wake_conditions"
                        " WHERE correlation_key = 'approval:b'").fetchone()
    check(s is not None and st == "suspended" and wake == deadline and cond == ("wb", deadline),
          "Algorithm 5.1: with nothing in the mailbox, the task suspends with a wake condition and a timer")
    check(on_event(conn, "approval:b", {"approved": False}) == "woken"
          and task_row(conn, "wb")[0::3] == ("pending", None),
          "Algorithm 5.2: the event wakes the waiting task: pending, timer cleared")
    check(on_event(conn, "approval:b", {"approved": True}) == "kept"
          and conn.execute("SELECT body FROM events WHERE correlation_key = 'approval:b'"
                           ).fetchone()[0] == {"approved": False},
          "Algorithm 5.2: a second copy of the event changes nothing")
    row = conn.execute(ns["CLAIM"], {"worker": "w2"}).fetchone()
    got = wait_for(Handle(conn, "w2", "wb"), {"at": "wait"}, "approval:b", deadline)
    check(row[0] == "wb" and got == {"approved": False} and conn.execute(
              "SELECT count(*) FROM wake_conditions WHERE correlation_key = 'approval:b'"
              ).fetchone()[0] == 0,
          "Algorithm 5.1: after the wake, replay reaches wait_for again and gets the event")

    add_task(conn, "wd", status="running", owner="w1")
    check(wait_for(Handle(conn, "w1", "wd"), {}, "timer:wd", db_now(conn) - timedelta(seconds=1))
          == {"timeout": True}, "Algorithm 5.1: a deadline that has passed returns a timeout")

    add_task(conn, "we", status="running", owner="w1")
    deadline = db_now(conn) + timedelta(seconds=1.5)
    raises(Suspended, wait_for, Handle(conn, "w1", "we"), {}, "approval:e", deadline)
    time.sleep(2.0)
    kept = on_event(conn, "approval:e", {"approved": True})
    row = conn.execute(ns["CLAIM"], {"worker": "w2"}).fetchone()
    got = wait_for(Handle(conn, "w2", "we"), {}, "approval:e", deadline)
    check(kept == "kept" and row[0] == "we" and got == {"timeout": True},
          "Algorithms 5.1 and 5.2: an event after the deadline wakes nothing and is ignored; "
          "the timer fires and wait_for returns a timeout")

    # The lost wake-up: wait_for and on_event racing for the same key.
    def race(trials, wait_fn, event_fn, tag):
        lost = 0
        ca = psycopg.connect(DSN, autocommit=True)
        cb = psycopg.connect(DSN, autocommit=True)
        try:
            for i in range(trials):
                tid, key = f"race-{tag}-{i}", f"approval:race-{tag}-{i}"
                add_task(conn, tid, status="running", owner="wr")
                deadline = db_now(conn) + hour
                barrier, out = threading.Barrier(2), {}

                def agent():
                    barrier.wait()
                    try:
                        out["a"] = wait_fn(Handle(ca, "wr", tid), {}, key, deadline)
                    except Suspended:
                        out["a"] = "suspended"

                def handler():
                    barrier.wait()
                    out["b"] = event_fn(cb, key, {"approved": True})

                ts = [threading.Thread(target=agent), threading.Thread(target=handler)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
                if out["a"] == "suspended" and out["b"] == "kept":
                    lost += 1
        finally:
            ca.close()
            cb.close()
        return lost

    lost = race(RACES, wait_for, on_event, "lock")
    check(lost == 0, f"Algorithms 5.1 and 5.2: with the advisory lock, {RACES} races lose no wake-up ({lost} lost)")
    unlocked = {}
    lock_call = re.compile(r'conn\.execute\("SELECT pg_advisory_xact_lock\(hashtextextended\(%s, 0\)\)",\s*\(key,\)\)')
    exec(compile(lock_call.sub("pass", src("listing_5_3.py")), "5.3-no-lock", "exec"),
         {**ns, "__name__": "nolock"}, unlocked)
    nolock_ns = {}
    exec(compile(lock_call.sub("pass", src("listing_5_4.py")), "5.4-no-lock", "exec"), nolock_ns)
    lost_without = race(RACES, unlocked["wait_for"], nolock_ns["on_event"], "nolock")
    note(f"without the lock, {lost_without} of {RACES} races lost the wake-up")

    # Sect. 5.5 (listing_5_5.py): reminders and escalation.
    load("listing_5_5.py", ns=ns)
    ns["reminder"] = lambda state, n: {"text": f"reminder {n}"}
    ns["escalation"] = lambda state: {"text": "escalated"}
    mail = Counter()

    def send(payload, idempotency_key):
        mail[idempotency_key] += 1
        return {"message_id": idempotency_key}

    m = types.SimpleNamespace(send=send)
    add_task(conn, "wf", status="running", owner="w1")
    sent_at = db_now(conn) - timedelta(hours=30)
    led = ns["EffectLedger"](conn, "wf")
    s = raises(Suspended, ns["await_approval"], Handle(conn, "w1", "wf"), led, {}, "2027-w14", sent_at, m)
    check(s is not None and mail == Counter({"approval:briefing-2027-w14:reminder:1": 1}),
          "Sect. 5.5: at 30 hours, the first reminder goes out and the task waits for the second deadline")
    on_event(conn, "approval:briefing-2027-w14", {"approved": True})
    conn.execute(ns["CLAIM"], {"worker": "w2"}).fetchone()
    answer = ns["await_approval"](Handle(conn, "w2", "wf"), led, {}, "2027-w14", sent_at, m)
    check(answer == {"approved": True} and mail == Counter({"approval:briefing-2027-w14:reminder:1": 1}),
          "Sect. 5.5: after the answer, replay returns it and sends no reminder twice")

    add_task(conn, "wg", status="running", owner="w1")
    led = ns["EffectLedger"](conn, "wg")
    sent_at = db_now(conn) - timedelta(hours=73)
    first = ns["await_approval"](Handle(conn, "w1", "wg"), led, {}, "2027-w15", sent_at, m)
    again = ns["await_approval"](Handle(conn, "w1", "wg"), led, {}, "2027-w15", sent_at, m)
    keys = [k for k in mail if "w15" in k]
    check(first == again == {"timeout": True} and sorted(keys) == [
              "approval:briefing-2027-w15:escalation", "approval:briefing-2027-w15:reminder:1",
              "approval:briefing-2027-w15:reminder:2"] and all(mail[k] == 1 for k in keys),
          "Sect. 5.5: with no answer, two reminders and the escalation go out once each, even on replay")


# ---- chapter 6 -----------------------------------------------------------------

def memory_row(conn, key, *, subject="company/harbor-grid", attribute="price.large_team",
               value=None, as_of, written_at=None, site="vendor.example", task="tm",
               step=1, seq=1, ver=3, retracted_at=None):
    conn.execute(
        "INSERT INTO memories (agent_id, memory_key, subject, attribute, value, content,"
        " as_of, as_of_stated, written_at, source_url, source_site, task_id, step,"
        " journal_seq, manifest_ver, retracted_at)"
        " VALUES ('scout', %s, %s, %s, %s, %s, %s, true, coalesce(%s, now()), %s, %s,"
        "  %s, %s, %s, %s, %s)",
        (key, subject, attribute, None if value is None else Jsonb(value),
         f"{subject} {attribute} {value}", as_of, written_at, f"https://{site}/p", site,
         task, step, seq, ver, retracted_at))


def test_chapter_6(conn):
    fresh_schema(conn, memory_listing="listing_6_1.sql")
    check(True, "Listing 6.1: the memory record and its indexes are created")
    ns = load("listing_2_3.py", "listing_6_2.py")
    add_task(conn, "tm", status="running", owner="w1")
    w = ns["TaskHandle"](conn, "w1", "tm")
    w.agent_id, w.manifest_ver = "scout", 3
    price = {"subject": "company/harbor-grid", "attribute": "price.large_team",
             "value": {"usd_per_seat": 24}, "content": "Harbor Grid charges $24 a seat.",
             "as_of": "2027-06-02T00:00:00+00:00", "as_of_stated": True,
             "source_url": "https://harborgrid.example/pricing", "source_site": "harborgrid.example"}
    plain = {**price, "attribute": "note", "value": None, "content": "Pricing page redesigned."}

    def stage_step(state):
        ns["remember"](state, 3, 12, price)
        ns["remember"](state, 3, 13, plain)

    state = {"task_id": "tm", "staged": []}
    stage_step(state)
    ns["finish_step"](w, state)
    keys = [r[0] for r in conn.execute("SELECT memory_key FROM memories ORDER BY memory_key")]
    check(keys == ["tm:mem:3:0", "tm:mem:3:1"] and task_row(conn, "tm")[1]["staged"] == [],
          "Algorithm 6.1: the step's memories and its checkpoint commit together, under derived keys")
    state = {"task_id": "tm", "staged": []}
    stage_step(state)
    ns["finish_step"](w, state)
    check(conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 2,
          "Algorithm 6.1: running the same step again writes nothing new (ON CONFLICT DO NOTHING)")
    is_null, json_type = conn.execute("SELECT value IS NULL, jsonb_typeof(value) FROM memories"
                                      " WHERE memory_key = 'tm:mem:3:1'").fetchone()
    check(is_null, f"Algorithm 6.1: a note's value is stored as SQL NULL, as Listing 6.1 says"
                   f" (found {'NULL' if is_null else 'JSON ' + str(json_type)})")
    conn.execute("UPDATE tasks SET lease_owner = 'w9' WHERE task_id = 'tm'")
    state = {"task_id": "tm", "staged": []}
    ns["remember"](state, 4, 20, price)
    check(raises(ns["LeaseLost"], ns["finish_step"], w, state) is not None and conn.execute(
              "SELECT count(*) FROM memories WHERE step = 4").fetchone()[0] == 0,
          "Algorithm 6.1: a worker that lost its lease leaves no memories behind")

    # Algorithm 6.2 (listing_6_3.sql): valid time and transaction time.
    conn.execute("DELETE FROM memories")
    d = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
    memory_row(conn, "r1", value={"usd_per_seat": 20}, as_of=d("2027-02-01"), written_at=d("2027-06-10"))
    memory_row(conn, "r2", value={"usd_per_seat": 22}, as_of=d("2027-04-01"), written_at=d("2027-04-02"))
    memory_row(conn, "r3", value={"usd_per_seat": 24}, as_of=d("2027-05-20"), written_at=d("2027-06-01"))
    memory_row(conn, "r4", value={"usd_per_seat": 99}, as_of=d("2027-06-05"), written_at=d("2027-06-06"),
               retracted_at=d("2027-06-08"))
    q63 = src("listing_6_3.sql")

    def recall(valid_at, known_at):
        r = conn.execute(q63, {"agent": "scout", "subject": "company/harbor-grid",
                               "attribute": "price.large_team",
                               "valid_at": d(valid_at), "known_at": d(known_at)}).fetchone()
        return r and r[0]["usd_per_seat"]

    check(recall("2027-06-15", "2027-06-15") == 24,
          "Algorithm 6.2: the latest claim about the world wins, not the latest written; retracted claims are skipped")
    check(recall("2027-06-07", "2027-06-07") == 99,
          "Algorithm 6.2: an audit as of 7 June sees the claim retracted on 8 June")
    check(recall("2027-05-25", "2027-05-25") == 22 and recall("2027-05-01", "2027-06-15") == 22,
          "Algorithm 6.2: claims not yet recorded, or about later times, are left out")
    # A year of claims: 2,000 subjects with 30 claims each, a tenth of them retracted.
    conn.execute(
        "INSERT INTO memories (agent_id, memory_key, subject, attribute, value, content,"
        " as_of, as_of_stated, written_at, source_url, source_site, task_id, step,"
        " journal_seq, manifest_ver, retracted_at)"
        " SELECT 'scout', 'bulk:' || s || ':' || c, 'company/c' || s, 'price.large_team',"
        "  jsonb_build_object('usd_per_seat', c), 'x', timestamptz '2026-01-01' + c * interval '9 days',"
        "  true, timestamptz '2026-01-02' + c * interval '9 days', 'u', 'site' || (c % 4) || '.example',"
        "  't', 1, 1, 3, CASE WHEN c % 10 = 0 THEN timestamptz '2026-12-01' END"
        " FROM generate_series(1, 2000) s, generate_series(1, 30) c")
    conn.execute("ANALYZE memories")
    params63 = {"agent": "scout", "subject": "company/c77", "attribute": "price.large_team",
                "valid_at": d("2026-12-05"), "known_at": d("2026-12-05")}
    plan = "\n".join(r[0] for r in conn.execute(
        "EXPLAIN (ANALYZE, BUFFERS) " + q63.rstrip().rstrip(";"), params63))
    note("plan for Algorithm 6.2 (listing_6_3.sql): " + " | ".join(l.strip() for l in plan.splitlines()[:4]))
    got = conn.execute(q63, params63).fetchone()
    check("memories_current" in plan and got[0] == {"usd_per_seat": 29},
          "Algorithm 6.2: with 60,000 claims, the query is answered from the index memories_current")
    for name in ("listing_6_4.sql",):
        p64 = "\n".join(r[0] for r in conn.execute(
            "EXPLAIN " + src(name).rstrip().rstrip(";"),
            {"agent": "scout", "subject": "company/c77", "attribute": "price.large_team",
             "min_sites": 2}))
        check("memories_current" in p64, "Sect. 6.6: the corroboration query uses the same index")

    # Sect. 6.6 (listing_6_4.sql): corroboration.
    conn.execute("DELETE FROM memories")
    memory_row(conn, "c1", value={"usd_per_seat": 24}, as_of=d("2026-05-01"), site="a.example")
    memory_row(conn, "c2", value={"usd_per_seat": 24}, as_of=d("2026-05-03"), site="b.example")
    memory_row(conn, "c3", value={"usd_per_seat": 30}, as_of=d("2026-06-01"), site="poison.example")
    memory_row(conn, "c4", value={"usd_per_seat": 30}, as_of=d("2026-06-02"), site="poison.example")
    memory_row(conn, "c5", value={"usd_per_seat": 18}, as_of=d("2026-06-03"), site="c.example",
               retracted_at=d("2026-06-04"))
    memory_row(conn, "c6", value={"usd_per_seat": 18}, as_of=d("2026-06-03"), site="d.example",
               retracted_at=d("2026-06-04"))
    q64 = src("listing_6_4.sql")

    def corroborated(n):
        return conn.execute(q64, {"agent": "scout", "subject": "company/harbor-grid",
                                  "attribute": "price.large_team", "min_sites": n}).fetchone()

    two, one = corroborated(2), corroborated(1)
    check(two[0] == {"usd_per_seat": 24} and two[1] == 2 and one[0] == {"usd_per_seat": 30} and one[1] == 1,
          "Sect. 6.6: support is counted in sites, so one site's duplicates never corroborate; "
          "retracted claims don't count")

    # Algorithm 6.3 (listing_6_5.sql): memories that execution no longer stands behind.
    conn.execute("DELETE FROM memories")
    add_task(conn, "tr1", status="running", state={"step": 3})
    for seq in range(1, 6):
        conn.execute("INSERT INTO step_journal (task_id, seq, kind, request_hash, response)"
                     " VALUES ('tr1', %s, 'model', 'h', '{}')", (seq,))
    memory_row(conn, "tr1:mem:1:0", as_of=d("2027-06-01"), task="tr1", step=1, seq=2)
    memory_row(conn, "tr1:mem:2:0", as_of=d("2027-06-01"), task="tr1", step=2, seq=9)
    memory_row(conn, "tr1:mem:3:0", as_of=d("2027-06-01"), task="tr1", step=3, seq=4)
    memory_row(conn, "tr1:mem:4:0", as_of=d("2027-06-01"), task="tr1", step=4, seq=5,
               retracted_at=d("2027-06-02"))
    memory_row(conn, "tr9:mem:1:0", as_of=d("2027-06-01"), task="tr9", step=1, seq=1)
    found = sorted(r[1] for r in conn.execute(src("listing_6_5.sql")))
    check(found == ["tr1:mem:2:0", "tr1:mem:3:0", "tr9:mem:1:0"],
          "Algorithm 6.3: flags a memory with no journal entry, one ahead of the checkpoint, and one whose "
          "task the restore lost, nothing else")

    # Algorithm 6.4 (listing_6_6.sql): erasure, with the erasures table from the file's comment.
    conn.execute("\n".join(line[3:] for line in src("listing_6_6.sql").splitlines()[:2]))
    memory_row(conn, "tr1:mem:1:1", subject="person/jane-doe", attribute="note",
               as_of=d("2027-06-01"), task="tr1", step=1, seq=3)
    params = {"subject": "person/jane-doe", "reason": "request 2027-117"}
    whole = raises(psycopg.Error, conn.execute, src("listing_6_6.sql"), params)
    if whole is not None:
        conn.execute("ROLLBACK") if conn.info.transaction_status != 0 else None
        note("running listing_6_6.sql as one call with parameters fails: "
             + str(whole).splitlines()[0])
        with conn.transaction():
            for stmt in statements(src("listing_6_6.sql")):
                conn.execute(stmt, params)
    logged = conn.execute("SELECT subject_hash FROM erasures").fetchone()[0]
    journal = conn.execute("SELECT response FROM step_journal WHERE task_id = 'tr1' AND seq = 3"
                           ).fetchone()[0]
    tomb = conn.execute("SELECT subject, value, content, source_url, retracted_why IS NOT NULL"
                        " FROM memories WHERE memory_key = 'tr1:mem:1:1'").fetchone()
    check(logged == hashlib.sha256(b"person/jane-doe").hexdigest()
          and journal == {"erased": True} and tomb == ("erased", None, "[erased]", "[erased]", True),
          "Algorithm 6.4: the log keeps a hash, the journal entry is redacted, and the memory becomes a tombstone")
    add_task(conn, "tr1x", status="running", owner="w1")
    w2 = ns["TaskHandle"](conn, "w1", "tr1x")
    w2.agent_id, w2.manifest_ver = "scout", 3
    replayed = {"task_id": "tr1", "staged": [{
        "key": "tr1:mem:1:1", "step": 1, "journal_seq": 3, "subject": "person/jane-doe",
        "attribute": "note", "value": None, "content": "Jane Doe leads pricing.",
        "as_of": "2027-06-01T00:00:00+00:00", "as_of_stated": True,
        "source_url": "https://x.example/team", "source_site": "x.example"}]}
    ns["finish_step"](w2, replayed)
    check(conn.execute("SELECT content FROM memories WHERE memory_key = 'tr1:mem:1:1'"
                       ).fetchone()[0] == "[erased]",
          "Algorithm 6.4: a replayed step cannot write the erased memory again")


# ---- chapter 7 -----------------------------------------------------------------

def test_chapter_7(conn):
    fresh_schema(conn, memory_listing="listing_6_1.sql")
    add_task(conn, "t-old", status="running", owner="w1")      # a task from before chapter 7
    script = src("listing_7_1.sql")
    err = None
    try:
        with conn.transaction():
            conn.execute(script)
    except psycopg.Error as e:
        err = e
    check(err is None, "Sect. 7.3: the manifests table and the new columns are added to a store "
                       "that already has tasks" + ("" if err is None else
                       f" (fails: {str(err).splitlines()[0]})"))
    if err is not None:
        return
    check(conn.execute("SELECT manifest_ver FROM tasks WHERE task_id = 't-old'").fetchone()[0] == 1,
          "Sect. 7.3: an existing task starts on its agent's current version")

    ns = load("listing_7_3.py")
    pick = ns["version_for_next_step"]
    now = db_now(conn)
    conn.execute("INSERT INTO manifests (agent_id, manifest_ver, parent_ver, body, status, upgrade,"
                 " retire_by) VALUES ('scout', 3, 2, '{}', 'live', 'at_boundary', %s),"
                 " ('scout', 4, 3, '{}', 'live', 'pin', NULL),"
                 " ('scout', 5, 4, '{}', 'candidate', 'at_boundary', NULL)",
                 (now + timedelta(days=30),))
    task = types.SimpleNamespace(agent_id="scout", manifest_ver=3)
    check(pick(conn, task, now, waking=False) == 3,
          "Algorithm 7.1: a pinned task stays on its version while retirement is far off")
    check(pick(conn, task, now + timedelta(days=24), waking=False) == 4,
          "Algorithm 7.1: inside the margin before retirement, a pinned task moves on; "
          "a candidate is never chosen")
    conn.execute("UPDATE manifests SET upgrade = 'at_wake' WHERE manifest_ver = 4")
    check(pick(conn, task, now, waking=False) == 3 and pick(conn, task, now, waking=True) == 4,
          "Algorithm 7.1: at_wake moves the task only when it wakes")
    conn.execute("UPDATE manifests SET upgrade = 'at_boundary', status = 'live'"
                 " WHERE manifest_ver IN (4, 5)")
    check(pick(conn, task, now, waking=False) == 5,
          "Algorithm 7.1: at_boundary walks the chain of live versions, one version at a time")

    d = datetime(2027, 6, 1, tzinfo=timezone.utc)
    memory_row(conn, "v3a", value={"usd_per_seat": 24}, as_of=d, ver=3)
    memory_row(conn, "v3b", value={"usd_per_seat": 26}, as_of=d, ver=3)
    memory_row(conn, "v4a", value={"usd_per_seat": "24"}, as_of=d, ver=4)
    memory_row(conn, "n1", attribute="note", value=None, as_of=d, ver=4)
    q74 = src("listing_7_4.sql")
    rows = conn.execute(q74).fetchall()
    check(rows == [("price.large_team", "usd_per_seat", 3, "number", 2),
                   ("price.large_team", "usd_per_seat", 4, "string", 1)],
          "Sect. 7.5: format drift shows up as a second value type for the same key")
    conn.execute("INSERT INTO memories (agent_id, memory_key, subject, attribute, value, content,"
                 " as_of, as_of_stated, source_url, source_site, task_id, step, journal_seq,"
                 " manifest_ver) VALUES ('scout', 'n2', 's', 'note', 'null'::jsonb, 'c', now(),"
                 " true, 'u', 'x.example', 'tm', 1, 1, 4),"
                 " ('scout', 'n3', 's', 'rating', '4.5'::jsonb, 'c', now(),"
                 " true, 'u', 'x.example', 'tm', 1, 1, 4)")
    e = raises(psycopg.Error, conn.execute, q74)
    check(e is None, "Sect. 7.5: rows whose value is a JSON scalar or JSON null don't break the query"
                     + ("" if e is None else f" (fails: {str(e).splitlines()[0]})"))


# ---- chapter 8 -----------------------------------------------------------------

def test_chapter_8(conn):
    fresh_schema(conn, memory_listing="listing_6_1.sql")
    l81 = src("listing_8_1.sql")
    for stmt in statements(l81)[:3]:
        conn.execute(stmt)
    claim = l81[l81.index("UPDATE"):]
    now = db_now(conn)
    for i in range(8):
        add_task(conn, f"due-{i}", status="suspended", wake_at=now - timedelta(minutes=8 - i))
    for i in range(3):
        add_task(conn, f"later-{i}", status="suspended", wake_at=now + timedelta(hours=1))
    for i in range(500):
        add_task(conn, f"done-{i}", status="completed")
    conn.execute("ANALYZE tasks")
    got = conn.execute(claim, {"worker": "w8", "lease_s": 45, "batch": 5}).fetchall()
    lease = conn.execute("SELECT min(lease_until - now()), max(lease_until - now()) FROM tasks"
                         " WHERE lease_owner = 'w8'").fetchone()
    check(sorted(r[0] for r in got) == [f"due-{i}" for i in range(5)]
          and timedelta(seconds=44) < lease[0] <= lease[1] <= timedelta(seconds=45),
          "Sect. 8.3.1: the timer branch claims a batch of due tasks, oldest first, with the given lease")
    plan = "\n".join(r[0] for r in conn.execute("EXPLAIN " + claim.rstrip().rstrip(";"),
                                                 {"worker": "w", "lease_s": 30, "batch": 5}))
    note("plan for the inner query of listing_8_1.sql uses: "
         + (", ".join(sorted(set(re.findall(r" using (tasks_\w+)", plan)))) or "no index"))
    check("tasks_due" in plan, "Sect. 8.3.1: the claim is served by the partial index tasks_due")

    conn.execute("DELETE FROM tasks")
    add_task(conn, "s1", status="suspended", wake_at=now + timedelta(hours=20))
    add_task(conn, "s2", status="suspended", wake_at=now + timedelta(hours=40))
    add_task(conn, "s3", status="suspended", wake_at=now + timedelta(hours=1))
    add_task(conn, "s4", status="suspended", wake_at=now + timedelta(days=2))
    add_task(conn, "s5", status="suspended", wake_at=now - timedelta(minutes=5))
    conn.execute("INSERT INTO wake_conditions VALUES"
                 " ('approval:briefing-2027-w14', 's1', %s), ('approval:briefing-2027-w15', 's2', %s),"
                 " ('budget:briefing-2027-w14', 's3', %s)",
                 (now + timedelta(hours=20), now + timedelta(hours=40), now + timedelta(hours=1)))
    rows = {r[0]: (r[1], r[3]) for r in conn.execute(src("listing_8_2.sql"))}
    check(rows == {"approval": (2, 0), "budget": (1, 0), "timer": (2, 1)},
          "Sect. 8.4: suspended tasks are grouped by what they wait for, with overdue timers counted")

    conn.execute("DELETE FROM wake_conditions")
    conn.execute("DELETE FROM tasks")
    add_task(conn, "old-done", status="completed", updated_at=now - timedelta(days=200))
    add_task(conn, "old-running", status="running", updated_at=now - timedelta(days=200))
    add_task(conn, "new-done", status="completed")
    for t in ("old-done", "old-running", "new-done"):
        for seq in range(1, 5):
            conn.execute("INSERT INTO step_journal (task_id, seq, kind, request_hash, response)"
                         " VALUES (%s, %s, 'model', 'h', '{}')", (t, seq))
    memory_row(conn, "old-done:mem:2:0", as_of=now, task="old-done", step=2, seq=3)
    conn.execute(src("listing_8_3.sql"))
    left = conn.execute("SELECT task_id, count(*), array_agg(seq) FROM step_journal"
                        " GROUP BY task_id ORDER BY task_id").fetchall()
    check(left == [("new-done", 4, [1, 2, 3, 4]), ("old-done", 1, [3]),
                   ("old-running", 4, [1, 2, 3, 4])],
          "Sect. 8.5: old finished tasks lose their journal, except the entries a memory points to")

    l84 = src("listing_8_4.sql")
    conn.execute("ALTER TABLE tasks ADD COLUMN claims INT NOT NULL DEFAULT 0")
    conn.execute("DELETE FROM memories")
    conn.execute("DELETE FROM step_journal")
    conn.execute("DELETE FROM tasks")
    add_task(conn, "stuck", status="running", owner="w1", updated_at=now - timedelta(minutes=20))
    add_task(conn, "busy", status="running", owner="w1", updated_at=now - timedelta(minutes=2))
    add_task(conn, "poison", status="pending", state={"step": 7})
    conn.execute("UPDATE tasks SET claims = 4 WHERE task_id = 'poison'")
    q1, q2 = statements(l84)
    stuck = [r[0] for r in conn.execute(q1)]
    poison = conn.execute(q2).fetchall()
    check(stuck == ["stuck"] and poison == [("poison", "scout", 4, 7)],
          "Sect. 8.7: finds a running task with no recent save, and a task claimed again and again")

    ns = load("listing_3_2.py", "listing_8_5.py")
    BJ, Over = ns["BudgetedJournal"], ns["BudgetExceeded"]
    add_task(conn, "tb", status="running", owner="w1")
    policy = {"max_model_calls_per_step": 2, "max_model_calls_per_task": 3}
    paid = Counter()

    def model(req):
        paid["calls"] += 1
        return {"ok": req}

    j = BJ(conn, "tb", 0, policy)
    j.call("model", {"n": 1}, model)
    j.call("tool", {"n": 2}, model)
    j.call("model", {"n": 3}, model)
    e = raises(Over, j.call, "model", {"n": 4}, model)
    check(e is not None and e.args == ("step", 2) and paid["calls"] == 3,
          "Algorithm 8.1: a third model call in one step is refused before it is made")
    j2 = BJ(conn, "tb", j.seq, policy)
    j2.call("model", {"n": 5}, model)
    e = raises(Over, j2.call, "model", {"n": 6}, model)
    check(e is not None and e.args == ("task", 3), "Algorithm 8.1: the task's total is enforced across steps")
    j3 = BJ(conn, "tb", 3, policy, granted=2)
    j3.call("model", {"n": 5}, model)
    j3.call("model", {"n": 6}, model)
    check(paid["calls"] == 5, "Algorithm 8.1: calls a person granted are allowed")
    j4 = BJ(conn, "tb", 0, {"max_model_calls_per_step": 0, "max_model_calls_per_task": 0})
    for req, kind in (({"n": 1}, "model"), ({"n": 2}, "tool"), ({"n": 3}, "model"),
                      ({"n": 5}, "model"), ({"n": 6}, "model")):
        j4.call(kind, req, model)
    check(paid["calls"] == 5 and raises(Over, j4.call, "model", {"n": 7}, model) is not None,
          "Algorithm 8.1: replay is never stopped by the budget; the next live call is")


# ---- main ----------------------------------------------------------------------

def main():
    with psycopg.connect(f"{BASE} dbname=postgres", autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {DBNAME}")
        admin.execute(f"CREATE DATABASE {DBNAME}")
        version = admin.execute("SHOW server_version").fetchone()[0]
    print(f"PostgreSQL {version}, psycopg {psycopg.__version__}, Python {sys.version.split()[0]}")
    try:
        with psycopg.connect(DSN, autocommit=True) as conn:
            for test in (test_chapter_2, test_chapter_3, test_chapter_4, test_chapter_5,
                         test_chapter_6, test_chapter_7, test_chapter_8):
                print(f"-- {test.__name__.replace('test_', '').replace('_', ' ')}")
                try:
                    test(conn)
                except Exception as e:                  # report and go on to the next chapter
                    check(False, f"{test.__name__} stopped: {type(e).__name__}: {e}")
                    if conn.info.transaction_status != 0:
                        conn.rollback()
    finally:
        with psycopg.connect(f"{BASE} dbname=postgres", autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {DBNAME} WITH (FORCE)")
    print("ALL PASSED" if failures == 0 else f"{failures} FAILED")
    sys.exit(0 if failures == 0 else 1)


if __name__ == "__main__":
    main()
