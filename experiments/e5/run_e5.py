"""Experiment E5: what does it cost an agent to wait for days?

Every task in this experiment reaches the same point: Scout has sent its weekly
briefing for approval and must wait for the reviewer. The reviewer answers
after an exponentially distributed delay (mean 31 hours), so about one review
in ten misses the 72-hour deadline, and then the task must escalate instead.
Approvals arrive by webhook, which may deliver the same event twice. The fleet
is redeployed every day at 14:00, taking every worker and the webhook endpoint
down for two minutes; a webhook that finds the endpoint down is retried five
minutes later.

Five ways to wait are compared:

  held-memory    the agent process stays alive and waits in memory; nothing is saved
  held-durable   the same, but the wait is checkpointed, and a supervisor restarts
                 every waiting process after a deploy
  poll-60m       the agent saves and exits; a scheduler starts it every 60 minutes
                 to check whether the approval has arrived
  poll-5m        the same, every 5 minutes
  suspend        suspend-and-wake: the agent saves a wake condition and exits; the
                 webhook handler wakes the task; workers claim woken and expired
                 tasks with the claim query from chapter 2, once a second

The clock is simulated, so 72-hour waits run in seconds. Everything the store
does is real: each strategy runs its actual SQL against a SQLite database file,
in time order, so reads, writes, and their cost are measured, not assumed.
Two inputs come from measurements of real processes on this machine, taken at
the start of the run: the cost of starting an agent process (spawn Python,
import, open the store, load one task), and the memory held by an idle agent
process that is waiting.

Usage:
    python run_e5.py            # 5 seeds x 1,000 tasks per strategy
    python run_e5.py --quick    # 1 seed x 100 tasks
"""

import argparse
import heapq
import json
import math
import os
import platform
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOUR = 3600.0
STRATEGIES = ["held-memory", "held-durable", "poll-60m", "poll-5m", "suspend"]
T_CRIT = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447,
          7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228}

SCHEMA = """
CREATE TABLE tasks (
    task_id   INTEGER PRIMARY KEY,
    status    TEXT NOT NULL,
    state     TEXT NOT NULL,
    wake_at   REAL,
    inbox     TEXT,
    updated_at REAL NOT NULL
);
CREATE INDEX tasks_claim ON tasks (status, wake_at);
CREATE TABLE events (
    correlation_key TEXT PRIMARY KEY,
    task_id         INTEGER NOT NULL,
    body            TEXT NOT NULL,
    received_at     REAL NOT NULL
);
CREATE TABLE wake_conditions (
    correlation_key TEXT PRIMARY KEY,
    task_id         INTEGER NOT NULL,
    expires_at      REAL NOT NULL
);
"""

STATE = json.dumps({"phase": "awaiting_approval",
                    "draft": "x" * 2000,           # the briefing waiting for review
                    "reviewer": "reviewer@example.com"})

STUB = r'''
import json, sqlite3, sys, time, urllib.request, ssl, asyncio, hashlib
db = sqlite3.connect(sys.argv[1])
row = db.execute("SELECT state FROM tasks WHERE task_id = 1").fetchone()
state = json.loads(row[0])
if sys.argv[2] == "wait":
    rss = None
    try:
        import ctypes, ctypes.wintypes as w
        class PMC(ctypes.Structure):
            _fields_ = [("cb", w.DWORD), ("PageFaultCount", w.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        c = PMC(); c.cb = ctypes.sizeof(PMC)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = w.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.POINTER(PMC), w.DWORD]
        k32.K32GetProcessMemoryInfo.restype = w.BOOL
        if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
            raise OSError("K32GetProcessMemoryInfo failed")
        rss = c.WorkingSetSize
    except Exception:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    print(rss, flush=True)
'''


# ---------------------------------------------------------------- measurements

def measure_process(reps: int) -> dict:
    """Start cost and idle memory of a minimal agent process, measured for real."""
    work = Path(tempfile.mkdtemp(prefix="e5-stub-", dir=HERE))
    try:
        db_path = work / "store.db"
        db = sqlite3.connect(db_path)
        db.executescript(SCHEMA)
        db.execute("INSERT INTO tasks VALUES (1, 'suspended', ?, NULL, NULL, 0)", (STATE,))
        db.commit()
        db.close()
        stub = work / "stub.py"
        stub.write_text(STUB, encoding="utf-8")
        starts, rss = [], []
        for _ in range(reps):
            began = time.perf_counter()
            subprocess.run([sys.executable, str(stub), str(db_path), "start"], check=True)
            starts.append(time.perf_counter() - began)
        for _ in range(max(3, reps // 5)):
            out = subprocess.run([sys.executable, str(stub), str(db_path), "wait"],
                                 check=True, capture_output=True, text=True).stdout
            rss.append(int(out.split()[0]))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return {"start_s": statistics.median(starts), "start_s_p90": sorted(starts)[int(0.9 * len(starts))],
            "idle_mb": statistics.median(rss) / 2**20}


# ---------------------------------------------------------------- the world

@dataclass
class Task:
    tid: int
    start: float              # when the task begins waiting (seconds)
    review_delay: float       # when the reviewer answers, after start
    duplicate_after: float | None


def make_tasks(seed: int, n: int, args) -> list[Task]:
    rng = random.Random(seed)
    tasks = []
    for i in range(n):
        start = rng.uniform(0, args.start_window_h * HOUR)
        delay = rng.expovariate(1 / (args.review_mean_h * HOUR))
        dup = rng.uniform(1, args.dup_delay_s) if rng.random() < args.dup_prob else None
        tasks.append(Task(i, start, delay, dup))
    return tasks


class World:
    """Deploy windows and webhook retries, shared by every strategy."""

    def __init__(self, args):
        self.windows = [(h * HOUR, h * HOUR + args.deploy_down_s)
                        for h in range(int(args.deploy_first_h), 24 * 30, int(args.deploy_every_h))]
        self.retry_s = args.retry_s

    def down_until(self, t: float) -> float | None:
        for begin, end in self.windows:
            if begin <= t < end:
                return end
            if begin > t:
                return None
        return None

    def next_up(self, t: float) -> float:
        end = self.down_until(t)
        return t if end is None else end

    def deliver_at(self, t: float) -> float:
        """A webhook sent at t lands once the endpoint is up; retried every retry_s."""
        for _ in range(20):
            if self.down_until(t) is None:
                return t
            t += self.retry_s
        raise RuntimeError("webhook gave up")

    def deploys_between(self, a: float, b: float) -> list[tuple[float, float]]:
        return [(s, e) for s, e in self.windows if a <= s < b]


class Store:
    """A SQLite file with every statement counted and timed."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript(SCHEMA)
        self.reads = self.writes = self.commits = 0
        self.seconds = 0.0

    def run(self, sql: str, params=(), kind: str = "read"):
        began = time.perf_counter()
        cur = self.db.execute(sql, params)
        rows = cur.fetchall()
        self.seconds += time.perf_counter() - began
        if kind == "read":
            self.reads += 1
        else:
            self.writes += 1
        return rows

    def tx(self, statements):
        """Run (sql, params) pairs in one transaction; return the rows of each."""
        return self.tx_fn(lambda w: [w(sql, params) for sql, params in statements])

    def tx_fn(self, body):
        """Run body(write) in one transaction; write(sql, params) returns rows."""
        began = time.perf_counter()
        self.db.execute("BEGIN IMMEDIATE")

        def write(sql, params=()):
            if sql.lstrip().upper().startswith("SELECT"):
                self.reads += 1
            else:
                self.writes += 1
            return self.db.execute(sql, params).fetchall()

        try:
            result = body(write)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.commits += 1
        self.seconds += time.perf_counter() - began
        return result

    def close(self):
        self.db.close()


@dataclass
class Outcome:
    resumed_at: float | None = None
    reason: str = "stuck"            # approved, timeout, stuck
    approval_sent: float | None = None   # when the reviewer answered (first webhook attempt)
    process_s: float = 0.0           # agent process time spent on this task while waiting
    starts: int = 0                  # agent process starts while waiting and on resume
    resumes: int = 0                 # times the task was resumed (must be 1)
    lost_wakeups: int = 0            # approval arrived but nobody received it


# ---------------------------------------------------------------- strategies

def simulate_held(tasks, world, args, store: Store, durable: bool, cost: dict):
    out = {}
    for t in tasks:
        o = Outcome()
        deadline = t.start + args.deadline_h * HOUR
        approval = t.start + t.review_delay
        if durable:
            store.tx([("INSERT INTO tasks VALUES (?, 'waiting', ?, ?, NULL, ?)",
                       (t.tid, STATE, deadline, t.start))])
        # Intervals during which the waiting process is alive and listening.
        alive, cursor, killed, restarts = [], t.start, False, []
        for begin, end in world.deploys_between(t.start, deadline + 2 * HOUR):
            alive.append((cursor, begin))
            if not durable:
                killed = True
                break
            # restarted by the supervisor after the deploy, from the checkpoint
            restarts.append(end)
            cursor = end + cost["start_s"]
        if not killed:
            alive.append((cursor, math.inf))

        def listening(x):
            return any(a <= x < b for a, b in alive)

        candidates = []
        if approval < deadline:
            o.approval_sent = approval
            first = world.deliver_at(approval)
            attempts = [first]
            if t.duplicate_after is not None:
                attempts.append(world.deliver_at(approval + t.duplicate_after))
            heard = [x for x in attempts if listening(x)]
            if heard:
                candidates.append((min(heard), "approved"))
            else:
                o.lost_wakeups = 1
        # The deadline timer lives in memory; after a restart it is re-armed from the checkpoint.
        fire = next((max(deadline, a) for a, b in alive if b > deadline), None)
        if fire is not None:
            candidates.append((fire, "timeout"))
        if candidates:
            o.resumed_at, o.reason = min(candidates)
            o.resumes = 1
            if durable:
                store.tx([("UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?",
                           (o.resumed_at, t.tid))])
            end_alive = o.resumed_at
        else:
            end_alive = alive[-1][1]      # killed by a deploy and never restarted
        o.process_s = sum(max(0.0, min(b, end_alive) - a) for a, b in alive if a < end_alive)
        # Only deploys before the task resumed restart its process; each restart reads the checkpoint.
        for restart in restarts:
            if restart < end_alive:
                store.run("SELECT state, wake_at FROM tasks WHERE task_id = ?", (t.tid,))
                o.starts += 1
        out[t.tid] = o
    return out


def simulate_poll(tasks, world, args, store: Store, every_s: float, cost: dict):
    out = {t.tid: Outcome() for t in tasks}
    heap = []
    for t in tasks:
        deadline = t.start + args.deadline_h * HOUR
        store.tx([("INSERT INTO tasks VALUES (?, 'waiting', ?, ?, NULL, ?)",
                   (t.tid, STATE, deadline, t.start))])
        heapq.heappush(heap, (t.start + every_s, 1, "poll", t.tid))
        approval = t.start + t.review_delay
        if approval < deadline:
            out[t.tid].approval_sent = approval
        heapq.heappush(heap, (world.deliver_at(approval), 0, "webhook", t.tid))
        if t.duplicate_after is not None:
            heapq.heappush(heap, (world.deliver_at(approval + t.duplicate_after), 0, "webhook", t.tid))
    while heap:
        now, _, kind, tid = heapq.heappop(heap)
        o = out[tid]
        if kind == "webhook":
            store.tx([("INSERT INTO events VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                       (f"approval:{tid}", tid, '{"approved": true}', now))])
            continue
        if o.resumes:
            continue
        if world.down_until(now) is not None:            # scheduler is down: skip this run
            heapq.heappush(heap, (now + every_s, 1, "poll", tid))
            continue
        o.starts += 1
        o.process_s += cost["start_s"]
        row = store.run("SELECT status, wake_at FROM tasks WHERE task_id = ?", (tid,))[0]
        event = store.run("SELECT received_at FROM events WHERE correlation_key = ?",
                          (f"approval:{tid}",))
        if event and event[0][0] < row[1]:               # approved before the deadline
            o.resumed_at, o.reason, o.resumes = now, "approved", 1
        elif now >= row[1]:
            o.resumed_at, o.reason, o.resumes = now, "timeout", 1
        else:
            heapq.heappush(heap, (now + every_s, 1, "poll", tid))
            continue
        store.tx([("UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?",
                   (now, tid))])
    return out


def simulate_suspend(tasks, world, args, store: Store, cost: dict):
    """Suspend-and-wake. Workers run the claim query every claim_s; this
    simulation executes the query only at ticks where a task can be claimed,
    and counts every other tick as the cheap empty query it would be."""
    out = {t.tid: Outcome() for t in tasks}
    heap = []
    for t in tasks:
        deadline = t.start + args.deadline_h * HOUR

        # wait_for (Algorithm 5.1): look in the mailbox first, then suspend.
        def suspend(write, t=t, deadline=deadline):
            early = write("SELECT body FROM events WHERE correlation_key = ? "
                          "AND received_at < ?", (f"approval:{t.tid}", deadline))
            assert not early
            write("INSERT INTO wake_conditions VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                  (f"approval:{t.tid}", t.tid, deadline))
            write("INSERT INTO tasks VALUES (?, 'suspended', ?, ?, NULL, ?)",
                  (t.tid, STATE, deadline, t.start))

        store.tx_fn(suspend)
        approval = t.start + t.review_delay
        if approval < deadline:
            out[t.tid].approval_sent = approval
        heapq.heappush(heap, (world.deliver_at(approval), 0, "webhook", t.tid))
        if t.duplicate_after is not None:
            heapq.heappush(heap, (world.deliver_at(approval + t.duplicate_after), 0, "webhook", t.tid))
        heapq.heappush(heap, (deadline, 1, "due", t.tid))

    def next_tick(x):
        tick = math.ceil(x / args.claim_s) * args.claim_s
        return world.next_up(tick) if world.down_until(tick) is not None else tick

    claim_ticks = set()
    while heap:
        now, _, kind, tid = heapq.heappop(heap)
        if kind == "webhook":
            # on_event (Algorithm 5.2), one transaction: keep the event in the mailbox,
            # consume a live wake condition, and make the task runnable. A duplicate
            # delivery, or one after the deadline, finds no live wake condition.
            def wake(write, tid=tid, now=now):
                write("INSERT INTO events VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                      (f"approval:{tid}", tid, '{"approved": true}', now))
                gone = write("DELETE FROM wake_conditions WHERE correlation_key = ? "
                             "AND expires_at > ? RETURNING task_id", (f"approval:{tid}", now))
                if gone:
                    write("UPDATE tasks SET status = 'pending', wake_at = NULL, updated_at = ? "
                          "WHERE task_id = ? AND status = 'suspended'", (now, tid))
                return bool(gone)

            if store.tx_fn(wake):
                heapq.heappush(heap, (next_tick(now), 2, "claim", tid))
            continue
        if kind == "due":
            heapq.heappush(heap, (next_tick(now), 2, "claim", tid))
            continue
        # kind == "claim": a worker's claim query at this tick picks the task up.
        claim_ticks.add(now)
        rows = store.tx([("UPDATE tasks SET status = 'running', updated_at = ? "
                          "WHERE task_id = (SELECT task_id FROM tasks WHERE task_id = ? AND "
                          "(status = 'pending' OR (status = 'suspended' AND wake_at <= ?))) "
                          "RETURNING wake_at", (now, tid, now))])[0]
        if not rows:
            continue                                     # already claimed for the other reason
        o = out[tid]
        o.starts += 1
        o.process_s += cost["start_s"]
        o.resumed_at, o.resumes = now, o.resumes + 1
        deadline = tasks[tid].start + args.deadline_h * HOUR

        # The resumed agent replays to wait_for, which now finds the event or the deadline.
        def resume(write, tid=tid, deadline=deadline):
            event = write("SELECT body FROM events WHERE correlation_key = ? "
                          "AND received_at < ?", (f"approval:{tid}", deadline))
            if not event:
                write("DELETE FROM wake_conditions WHERE correlation_key = ?",
                      (f"approval:{tid}",))
            return bool(event)

        o.reason = "approved" if store.tx_fn(resume) else "timeout"
    horizon = max(o.resumed_at for o in out.values() if o.resumed_at is not None)
    up_seconds = horizon - sum(min(e, horizon) - s for s, e in world.windows if s < horizon)
    empty_ticks = max(0.0, args.workers * up_seconds / args.claim_s - len(claim_ticks))
    # What one empty claim query costs on this store, measured.
    probe = "SELECT task_id FROM tasks WHERE status = 'pending' " \
            "OR (status = 'suspended' AND wake_at <= ?) LIMIT 1"
    began = time.perf_counter()
    for _ in range(2000):
        store.db.execute(probe, (horizon,)).fetchall()
    empty_query_s = (time.perf_counter() - began) / 2000
    return out, empty_ticks, empty_query_s


# ---------------------------------------------------------------- running

def run_strategy(name, tasks, world, args, cost, scratch: Path) -> dict:
    path = scratch / f"{name}.db"
    store = Store(path)
    empty_claims = empty_query_s = 0.0
    if name == "held-memory":
        out = simulate_held(tasks, world, args, store, durable=False, cost=cost)
    elif name == "held-durable":
        out = simulate_held(tasks, world, args, store, durable=True, cost=cost)
    elif name.startswith("poll-"):
        out = simulate_poll(tasks, world, args, store, int(name[5:-1]) * 60, cost)
    else:
        out, empty_claims, empty_query_s = simulate_suspend(tasks, world, args, store, cost)
    store.close()
    n = len(tasks)
    os_ = list(out.values())
    approved = [o for o in os_ if o.reason == "approved"]
    timeouts = [o for o in os_ if o.reason == "timeout"]
    should_approve = [o for o in os_ if o.approval_sent is not None]
    latencies = [(o.resumed_at - o.approval_sent) / 60 for o in approved]
    late = [(o.resumed_at - (t.start + args.deadline_h * HOUR)) / 60
            for t, o in zip(tasks, os_) if o.reason == "timeout"]
    process_h = sum(o.process_s for o in os_) / HOUR
    return {
        "tasks": n,
        "approved": len(approved),
        "timed_out": len(timeouts),
        "stuck": sum(1 for o in os_ if o.reason == "stuck"),
        "approved_but_timed_out": sum(1 for o in should_approve if o.reason == "timeout"),
        "lost_wakeups": sum(o.lost_wakeups for o in os_),
        "double_resumes": sum(1 for o in os_ if o.resumes > 1),
        "wake_latency_mean_min": statistics.mean(latencies) if latencies else None,
        "wake_latency_p95_min": sorted(latencies)[int(0.95 * len(latencies))] if latencies else None,
        "timeout_late_mean_min": statistics.mean(late) if late else None,
        "process_hours_per_1000": 1000 * process_h / n,
        "memory_gb_hours_per_1000": 1000 * process_h * cost["idle_mb"] / 1024 / n,
        "process_starts_per_task": sum(o.starts for o in os_) / n,
        "db_reads_per_task": store.reads / n,
        "db_writes_per_task": store.writes / n,
        "db_commits_per_task": store.commits / n,
        "db_ms_per_task": 1000 * store.seconds / n,
        "shared_claim_queries": empty_claims,
        "shared_claim_queries_per_task": empty_claims / n,
        "empty_claim_query_us": 1e6 * empty_query_s,
        "shared_claim_ms_per_task": 1000 * empty_claims * empty_query_s / n,
    }


def mean_ci(values):
    values = [v for v in values if v is not None]
    if not values:
        return None, None
    if len(values) < 2:
        return values[0], None
    t = T_CRIT.get(len(values) - 1, 1.96)
    return statistics.mean(values), t * statistics.stdev(values) / len(values) ** 0.5


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=1000)
    parser.add_argument("--start-window-h", type=float, default=24)
    parser.add_argument("--review-mean-h", type=float, default=31)
    parser.add_argument("--deadline-h", type=float, default=72)
    parser.add_argument("--dup-prob", type=float, default=0.05)
    parser.add_argument("--dup-delay-s", type=float, default=600)
    parser.add_argument("--deploy-first-h", type=float, default=14)
    parser.add_argument("--deploy-every-h", type=float, default=24)
    parser.add_argument("--deploy-down-s", type=float, default=120)
    parser.add_argument("--retry-s", type=float, default=300)
    parser.add_argument("--claim-s", type=float, default=1.0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--measure-reps", type=int, default=30)
    args = parser.parse_args()
    if args.quick:
        args.seeds, args.tasks, args.measure_reps = 1, 100, 5

    clock = time.perf_counter()
    cost = measure_process(args.measure_reps)
    print(json.dumps({"measured": cost}), flush=True)
    world = World(args)
    per_seed = {s: [] for s in STRATEGIES}
    scratch = Path(tempfile.mkdtemp(prefix="e5-", dir=HERE))
    try:
        for seed in range(args.seeds):
            tasks = make_tasks(seed, args.tasks, args)
            for name in STRATEGIES:
                seed_dir = scratch / f"{seed}"
                seed_dir.mkdir(exist_ok=True)
                row = run_strategy(name, tasks, world, args, cost, seed_dir)
                per_seed[name].append(row)
                print(json.dumps({"seed": seed, "strategy": name,
                                  **{k: (round(v, 3) if isinstance(v, float) else v)
                                     for k, v in row.items()}}), flush=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    summary = []
    for name in STRATEGIES:
        rows = per_seed[name]
        entry = {"strategy": name}
        for key in rows[0]:
            m, h = mean_ci([r[key] for r in rows])
            entry[key] = None if m is None else round(m, 4)
            entry[key + "_ci95"] = None if h is None else round(h, 4)
        summary.append(entry)
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           **{k: v for k, v in vars(args).items() if k != "quick"},
           "measured_start_s": round(cost["start_s"], 4),
           "measured_start_s_p90": round(cost["start_s_p90"], 4),
           "measured_idle_mb": round(cost["idle_mb"], 2),
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    out = HERE / ("results-quick" if args.quick else "results")
    out.mkdir(exist_ok=True)
    (out / "e5_summary.json").write_text(json.dumps({"environment": env, "summary": summary,
                                                     "per_seed": per_seed}, indent=2),
                                         encoding="utf-8")
    print(json.dumps(env, indent=2))
    for entry in summary:
        print({k: v for k, v in entry.items() if not k.endswith("_ci95")})


if __name__ == "__main__":
    main()
