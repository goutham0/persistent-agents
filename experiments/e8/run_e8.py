"""Experiment E8: what does a fleet of persistent agents ask of its store?

Each agent is a Scout-like task. A worker claims it with the claim query of
Algorithm 2.1, runs one research step (a fetch and an assessment recorded in the
step journal, and on three steps in ten a summary, a staged memory, and
sometimes an alert intent), saves a fenced checkpoint, and suspends the task
until its next wake. Workers are separate processes sharing one SQLite database
in WAL mode, as in the companion code for chapters 3 to 6.

Parts:
  A  capacity    every task is always due; how many steps a second does the store
                 sustain, with and without the claim indexes, at 1,000 / 10,000 /
                 100,000 tasks?
  B  durability  the same at 10,000 tasks with synchronous=FULL (an fsync per commit)
  C  wake lag    tasks wake on a schedule that offers half the measured capacity;
                 how late is each wake, at each fleet size?
  D  storage     10,000 tasks run one simulated day (12 steps each); bytes per
                 agent-day, with page bodies journaled inline or as pointers
  E  leases      long model calls with heartbeats; every worker is killed at once;
                 how long until each in-flight task is claimed again, for leases
                 of 10, 30, and 60 seconds, and how many heartbeat writes it costs

Usage:
    py run_e8.py              # everything, about 25 minutes
    py run_e8.py --quick      # a smoke test, about a minute
    py run_e8.py --parts A C  # selected parts
"""

from __future__ import annotations

import argparse
import hashlib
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
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
T_CRIT = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571}

SCHEMA = """
CREATE TABLE tasks (
    task_id      TEXT PRIMARY KEY,
    agent_id     TEXT NOT NULL,
    status       TEXT NOT NULL,
    state        TEXT NOT NULL,
    manifest_ver INT  NOT NULL DEFAULT 3,
    lease_owner  TEXT,
    lease_until  REAL,
    wake_at      REAL,
    updated_at   REAL
);
CREATE TABLE step_journal (
    task_id      TEXT NOT NULL,
    seq          INT  NOT NULL,
    kind         TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response     TEXT NOT NULL,
    recorded_at  REAL NOT NULL,
    PRIMARY KEY (task_id, seq)
);
CREATE TABLE effects (
    effect_key   TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    action       TEXT NOT NULL,
    payload      TEXT NOT NULL,
    status       TEXT NOT NULL,
    manifest_ver INT,
    updated_at   REAL
);
CREATE TABLE memories (
    memory_id    INTEGER PRIMARY KEY,
    memory_key   TEXT NOT NULL UNIQUE,
    agent_id     TEXT NOT NULL,
    subject      TEXT NOT NULL,
    attribute    TEXT NOT NULL,
    value        TEXT,
    content      TEXT NOT NULL,
    as_of        REAL NOT NULL,
    written_at   REAL NOT NULL,
    source_url   TEXT NOT NULL,
    source_site  TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    step         INT  NOT NULL,
    journal_seq  INT  NOT NULL,
    manifest_ver INT  NOT NULL
);
CREATE INDEX memories_by_task ON memories (task_id, step);
"""

CLAIM_INDEXES = """
CREATE INDEX tasks_due   ON tasks (status, wake_at);
CREATE INDEX tasks_lease ON tasks (status, lease_until);
"""

# The claim of Algorithm 2.1 for SQLite: no SKIP LOCKED, because SQLite runs one writer at a time.
CLAIM = """
UPDATE tasks
SET status = 'running', lease_owner = :worker, lease_until = :now + :lease,
    updated_at = :now
WHERE task_id = COALESCE(
    (SELECT task_id FROM tasks
      WHERE status = 'suspended' AND wake_at <= :now ORDER BY wake_at LIMIT 1),
    (SELECT task_id FROM tasks
      WHERE status = 'running' AND lease_until < :now ORDER BY lease_until LIMIT 1))
RETURNING task_id, state, wake_at
"""

SAVE = """
UPDATE tasks
SET state = :state, status = :status, wake_at = :wake_at,
    lease_owner = NULL, lease_until = NULL, updated_at = :now
WHERE task_id = :task AND lease_owner = :worker
"""

HEARTBEAT = """
UPDATE tasks SET lease_until = :now + :lease
WHERE task_id = :task AND lease_owner = :worker
"""

WORDS = ("pricing", "plan", "seat", "tier", "update", "changed", "large", "teams",
         "discount", "annual", "monthly", "enterprise", "starter", "notice", "the",
         "for", "and", "now", "per", "user", "billing", "contract", "minimum")


def text(rng: random.Random, n_words: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(n_words))


def connect(path: Path, sync: str) -> sqlite3.Connection:
    db = sqlite3.connect(path, isolation_level=None, timeout=30)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute(f"PRAGMA synchronous = {sync}")
    db.execute("PRAGMA busy_timeout = 30000")
    return db


def initial_state(rng: random.Random, task_id: str) -> dict:
    companies = [f"company-{rng.randrange(100000)}" for _ in range(12)]
    return {"task_id": task_id, "version": 5,
            "inputs": {"goal": "Track pricing changes for large teams at the companies "
                               "in this list and brief the analyst on Friday.",
                       "companies": companies, "briefing_day": "friday",
                       "sources": [f"https://{c}.example/pricing" for c in companies]},
            "plan": [f"{c} pricing page" for c in companies],
            "step": 0, "seq": 0, "note_refs": [], "answer_refs": []}


def populate(path: Path, n: int, indexes: bool, due_spread: float, seed: int) -> None:
    """Create n suspended tasks, due within due_spread seconds of now (negative: already due)."""
    path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    db = connect(path, "NORMAL")
    db.executescript(SCHEMA)
    if indexes:
        db.executescript(CLAIM_INDEXES)
    rng = random.Random(seed)
    now = time.time()
    db.execute("BEGIN")
    for i in range(n):
        tid = f"task-{i:06d}"
        wake = now + rng.uniform(min(0.0, due_spread), max(0.0, due_spread))
        db.execute("INSERT INTO tasks (task_id, agent_id, status, state, wake_at, updated_at)"
                   " VALUES (?, 'scout', 'suspended', ?, ?, ?)",
                   (tid, json.dumps(initial_state(rng, tid)), wake, now))
    db.execute("COMMIT")
    db.close()


# ---------------------------------------------------------------- the worker

class Worker:
    def __init__(self, args):
        self.args = args
        self.db = connect(Path(args.db), args.sync)
        self.name = f"w{args.wid}-{os.getpid()}"
        self.rng = random.Random(f"{args.seed}-{args.wid}-{os.getpid()}")
        self.stats = {"steps": 0, "empty_claims": 0, "lease_lost": 0, "heartbeats": 0,
                      "claim_ms": [], "save_ms": [], "step_ms": [], "lag_s": [],
                      "claims": []}

    def call(self, task: str, seq: int, kind: str, request: dict, make):
        """Algorithm 3.1 in brief: answer from the record if this call was made before."""
        if seq in self.recorded:
            return json.loads(self.recorded[seq])
        if kind == "model" and not self.model_wait(task):
            return None                                  # the lease was lost meanwhile
        response = make()
        h = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        self.db.execute("INSERT INTO step_journal VALUES (?, ?, ?, ?, ?, ?)",
                        (task, seq, kind, h, json.dumps(response), time.time()))
        return response

    def model_wait(self, task: str) -> bool:
        """A model call: no transaction is open while it runs. Heartbeat if it is long."""
        a = self.args
        if a.model_ms <= 0:
            return True
        end = time.time() + a.model_ms / 1000
        interval = a.lease / 3
        while True:
            left = end - time.time()
            if left <= 0:
                return True
            time.sleep(min(left, interval))
            if time.time() < end:
                cur = self.db.execute(HEARTBEAT, {"now": time.time(), "lease": a.lease,
                                                  "task": task, "worker": self.name})
                self.stats["heartbeats"] += 1
                if cur.rowcount == 0:
                    return False

    def step(self, task: str, state: dict) -> str:
        """One research step; returns the status the task is saved with."""
        a, rng = self.args, self.rng
        n = state["step"] % len(state["plan"])
        company = state["inputs"]["companies"][n]
        url = state["inputs"]["sources"][n]
        seq = state["seq"]
        self.recorded = dict(self.db.execute(
            "SELECT seq, response FROM step_journal WHERE task_id = ? AND seq > ?",
            (task, seq)).fetchall())

        def fetch() -> dict:
            # The page body inline, or a pointer to it in a content store.
            page = {"url": url, "fetched_at": time.time(), "status": 200,
                    "digest": hashlib.sha256(f"{url}{seq}".encode()).hexdigest(),
                    "length": 18000, "excerpt": text(rng, 60)}
            if a.inline_pages:
                page["body"] = text(rng, 3000)
            return page

        seq += 1
        page = self.call(task, seq, "tool", {"op": "fetch", "url": url}, fetch)

        def assess() -> dict:
            return {"matters": rng.random() < 0.30, "severity": round(rng.betavariate(2, 4), 3),
                    "subject": f"company/{company}", "attribute": "price.large_team",
                    "value": {"usd_per_seat": rng.choice((9, 12, 15, 18, 24, 29))},
                    "as_of": time.time(), "reason": text(rng, 25)}

        seq += 1
        verdict = self.call(task, seq, "model", {"op": "assess", "model": "model-x@2027-03-01",
                                                 "digest": page["digest"]}, assess)
        if verdict is None:
            return "lost"
        state["answer_refs"] = (state["answer_refs"] + [seq])[-24:]
        staged_memory = staged_effect = None
        if verdict["matters"]:
            seq += 1
            note = self.call(task, seq, "model", {"op": "summarize", "model": "model-x@2027-03-01",
                                                  "url": url},
                             lambda: {"note": text(rng, 70)})
            if note is None:
                return "lost"
            state["note_refs"] = (state["note_refs"] + [seq])[-24:]
            staged_memory = (f"{task}:mem:{state['step']}:0", verdict, url, seq)
            if verdict["severity"] >= 0.5:
                staged_effect = (f"{task}:alert:{state['step']}",
                                 {"channel": "#pricing-alerts", "url": url,
                                  "severity": verdict["severity"], "note": note["note"][:200]})
        state["step"] += 1
        state["seq"] = seq
        done = a.steps_per_task and state["step"] >= a.steps_per_task
        status = "completed" if done else "suspended"
        now = time.time()
        wake = now + (a.interval * rng.uniform(0.9, 1.1) if a.interval > 0 else 0.0)
        t0 = time.perf_counter()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if staged_memory:
                key, v, src, mseq = staged_memory
                self.db.execute(
                    "INSERT INTO memories (memory_key, agent_id, subject, attribute, value,"
                    " content, as_of, written_at, source_url, source_site, task_id, step,"
                    " journal_seq, manifest_ver) VALUES (?, 'scout', ?, ?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?, 3) ON CONFLICT DO NOTHING",
                    (key, v["subject"], v["attribute"], json.dumps(v["value"]),
                     f"{company} charges ${v['value']['usd_per_seat']} a seat for large teams.",
                     v["as_of"], now, src, src.split("/")[2], task, state["step"] - 1, mseq))
            if staged_effect:
                key, payload = staged_effect
                self.db.execute("INSERT INTO effects VALUES (?, ?, 'alert', ?, 'intended', 3, ?)"
                                " ON CONFLICT DO NOTHING", (key, task, json.dumps(payload), now))
            cur = self.db.execute(SAVE, {"state": json.dumps(state), "status": status,
                                         "wake_at": wake, "now": now, "task": task,
                                         "worker": self.name})
            if cur.rowcount == 0:
                self.db.execute("ROLLBACK")
                return "lost"
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.stats["save_ms"].append((time.perf_counter() - t0) * 1000)
        return status

    def run(self) -> None:
        a = self.args
        stop_at = time.time() + a.duration
        while time.time() < stop_at:
            t0 = time.perf_counter()
            now = time.time()
            row = self.db.execute(CLAIM, {"worker": self.name, "now": now,
                                          "lease": a.lease}).fetchone()
            claim_ms = (time.perf_counter() - t0) * 1000
            if row is None:
                self.stats["empty_claims"] += 1
                if a.steps_per_task and self.db.execute(
                        "SELECT 1 FROM tasks WHERE status != 'completed' LIMIT 1"
                        ).fetchone() is None:
                    break
                time.sleep(a.idle_sleep)
                continue
            task, raw, wake_at = row
            self.stats["claim_ms"].append(claim_ms)
            self.stats["lag_s"].append(now - wake_at)
            if a.log_claims:
                self.stats["claims"].append((task, now))
            s0 = time.perf_counter()
            status = self.step(task, json.loads(raw))
            if status == "lost":
                self.stats["lease_lost"] += 1
                continue
            self.stats["step_ms"].append((time.perf_counter() - s0) * 1000)
            self.stats["steps"] += 1
        self.dump()

    def dump(self) -> None:
        Path(self.args.out).write_text(json.dumps(self.stats))


# ---------------------------------------------------------------- the harness

def start_workers(db: Path, n: int, out_dir: Path, **opts) -> list[subprocess.Popen]:
    out_dir.mkdir(parents=True, exist_ok=True)
    procs = []
    for w in range(n):
        cmd = [sys.executable, str(Path(__file__).resolve()), "--worker", "--db", str(db),
               "--wid", str(w), "--out", str(out_dir / f"w{w}.json")]
        for k, v in opts.items():
            flag = "--" + k.replace("_", "-")
            if isinstance(v, bool):
                if v:
                    cmd.append(flag)
            else:
                cmd += [flag, str(v)]
        procs.append(subprocess.Popen(cmd))
    return procs


def collect(out_dir: Path) -> dict:
    merged: dict = {}
    for f in sorted(out_dir.glob("w*.json")):
        s = json.loads(f.read_text())
        for k, v in s.items():
            if isinstance(v, list):
                merged.setdefault(k, []).extend(v)
            else:
                merged[k] = merged.get(k, 0) + v
    return merged


def pct(xs: list[float], q: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def mean_ci(xs: list[float]) -> tuple[float, float]:
    m = statistics.mean(xs)
    if len(xs) < 2:
        return m, float("nan")
    return m, T_CRIT[len(xs) - 1] * statistics.stdev(xs) / math.sqrt(len(xs))


def run_fleet(work: Path, label: str, workers: int, duration: float, **opts) -> dict:
    out = work / f"out-{label}"
    shutil.rmtree(out, ignore_errors=True)
    t0 = time.time()
    procs = start_workers(work / "fleet.db", workers, out, duration=duration, **opts)
    for p in procs:
        p.wait()
    wall = time.time() - t0
    s = collect(out)
    s["wall_s"] = wall
    return s


def part_a_b(args, work: Path) -> dict:
    """Capacity: every task is always due (interval 0)."""
    configs = []
    for n in args.sizes:
        for idx in (True, False):
            configs.append({"tasks": n, "indexes": idx, "sync": "NORMAL"})
    configs.append({"tasks": args.sizes[1] if len(args.sizes) > 1 else args.sizes[0],
                    "indexes": True, "sync": "FULL"})
    results = []
    for cfg in configs:
        if not cfg["indexes"] and cfg["tasks"] > args.max_unindexed:
            continue
        reps = []
        for r in range(args.reps):
            populate(work / "fleet.db", cfg["tasks"], cfg["indexes"], -60.0, seed=r)
            s = run_fleet(work, "cap", args.workers, args.cap_seconds, sync=cfg["sync"],
                          interval=0, lease=30, seed=r)
            # Steps per second over the measured window (workers start within ~0.5 s).
            reps.append({"steps_per_s": s["steps"] / args.cap_seconds,
                         "claim_ms_p50": pct(s["claim_ms"], 0.5),
                         "claim_ms_p99": pct(s["claim_ms"], 0.99),
                         "save_ms_p50": pct(s["save_ms"], 0.5),
                         "save_ms_p99": pct(s["save_ms"], 0.99),
                         "step_ms_p50": pct(s["step_ms"], 0.5),
                         "lease_lost": s["lease_lost"]})
            print(f"A/B {cfg} rep {r}: {reps[-1]['steps_per_s']:.0f} steps/s", flush=True)
        m, ci = mean_ci([x["steps_per_s"] for x in reps])
        results.append({**cfg, "steps_per_s": round(m, 1), "ci95": round(ci, 1),
                        "claim_ms_p50": round(statistics.mean(x["claim_ms_p50"] for x in reps), 3),
                        "claim_ms_p99": round(statistics.mean(x["claim_ms_p99"] for x in reps), 3),
                        "save_ms_p50": round(statistics.mean(x["save_ms_p50"] for x in reps), 3),
                        "save_ms_p99": round(statistics.mean(x["save_ms_p99"] for x in reps), 3),
                        "step_ms_p50": round(statistics.mean(x["step_ms_p50"] for x in reps), 3),
                        "lease_lost": sum(x["lease_lost"] for x in reps),
                        "per_rep": [round(x["steps_per_s"], 1) for x in reps]})
    return {"capacity": results}


def part_c(args, work: Path, capacity: list[dict]) -> dict:
    """Wake lag at half the measured capacity."""
    out = []
    for n in args.sizes:
        cap = next(c["steps_per_s"] for c in capacity
                   if c["tasks"] == n and c["indexes"] and c["sync"] == "NORMAL")
        offered = 0.5 * cap
        interval = n / offered                      # each task wakes every `interval` s
        populate(work / "fleet.db", n, True, interval, seed=7)
        duration = max(args.lag_seconds, interval)
        s = run_fleet(work, "lag", args.workers, duration, sync="NORMAL",
                      interval=interval, lease=30, seed=7, idle_sleep=1.0)
        lag = [x for x in s["lag_s"]]
        out.append({"tasks": n, "offered_steps_per_s": round(offered, 1),
                    "wake_interval_s": round(interval, 2), "duration_s": round(duration, 1),
                    "wakes": len(lag), "lag_s_p50": round(pct(lag, 0.5), 3),
                    "lag_s_p95": round(pct(lag, 0.95), 3), "lag_s_p99": round(pct(lag, 0.99), 3),
                    "lag_s_max": round(max(lag), 3) if lag else None,
                    "empty_claims": s["empty_claims"]})
        print(f"C {out[-1]}", flush=True)
    return {"wake_lag": out}


def table_bytes(db: sqlite3.Connection) -> dict:
    q = {"tasks": "SELECT SUM(length(task_id) + length(state) + 40) FROM tasks",
         "step_journal": "SELECT SUM(length(task_id) + length(kind) + length(request_hash)"
                         " + length(response) + 16) FROM step_journal",
         "memories": "SELECT SUM(length(memory_key) + length(subject) + length(attribute)"
                     " + length(value) + length(content) + length(source_url)"
                     " + length(source_site) + length(task_id) + 48) FROM memories",
         "effects": "SELECT SUM(length(effect_key) + length(task_id) + length(payload) + 32)"
                    " FROM effects"}
    return {k: db.execute(v).fetchone()[0] or 0 for k, v in q.items()}


def part_d(args, work: Path) -> dict:
    """Storage for one simulated agent-day: 12 steps per task."""
    out = []
    n = args.storage_tasks
    for inline in (False, True):
        populate(work / "fleet.db", n, True, -60.0, seed=11)
        db = connect(work / "fleet.db", "NORMAL")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = os.path.getsize(work / "fleet.db")
        db.close()
        s = run_fleet(work, "storage", args.workers, 3600, sync="NORMAL", interval=0,
                      lease=30, seed=11, steps_per_task=12, inline_pages=inline)
        db = connect(work / "fleet.db", "NORMAL")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        logical = table_bytes(db)
        rows = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("step_journal", "memories", "effects")}
        db.execute("VACUUM")
        after = os.path.getsize(work / "fleet.db")
        db.close()
        out.append({"page_bodies": "inline" if inline else "pointer", "tasks": n,
                    "steps": s["steps"], "wall_s": round(s["wall_s"], 1),
                    "file_bytes_before": before, "file_bytes_after_vacuum": after,
                    "file_bytes_per_agent_day": round((after - before) / n),
                    "logical_bytes_per_agent_day": {k: round(v / n) for k, v in
                                                    logical.items()},
                    "rows_per_agent_day": {k: round(v / n, 2) for k, v in rows.items()}})
        print(f"D {out[-1]}", flush=True)
    return {"storage": out}


def part_e(args, work: Path) -> dict:
    """Leases: kill every worker during long model calls; time until each task is reclaimed."""
    out = []
    for lease in args.leases:
        samples, hb_rates = [], []
        for r in range(args.kill_reps):
            populate(work / "fleet.db", 2000, True, -60.0, seed=100 + r)
            first = work / "out-lease-a"
            shutil.rmtree(first, ignore_errors=True)
            procs = start_workers(work / "fleet.db", args.lease_workers, first,
                                  duration=3600, sync="NORMAL", interval=3600, lease=lease,
                                  model_ms=args.lease_model_ms, seed=r)
            run_for = lease + random.Random(r).uniform(2, 6)
            time.sleep(run_for)
            kill_at = time.time()
            for p in procs:
                p.kill()
            for p in procs:
                p.wait()
            db = connect(work / "fleet.db", "NORMAL")
            in_flight = dict(db.execute("SELECT task_id, lease_until FROM tasks"
                                        " WHERE status = 'running'").fetchall())
            db.close()
            second = work / "out-lease-b"
            shutil.rmtree(second, ignore_errors=True)
            procs = start_workers(work / "fleet.db", args.lease_workers, second,
                                  duration=lease + 8, sync="NORMAL", interval=3600,
                                  lease=lease, model_ms=0, seed=50 + r, log_claims=True,
                                  idle_sleep=1.0)
            for p in procs:
                p.wait()
            s = collect(second)
            reclaimed = {}
            for task, t in s.get("claims", []):
                if task in in_flight and task not in reclaimed:
                    reclaimed[task] = t - kill_at
            samples.extend(reclaimed.values())
            missing = len(in_flight) - len(reclaimed)
            print(f"E lease {lease} rep {r}: {len(in_flight)} in flight, "
                  f"{len(reclaimed)} reclaimed, {missing} missing", flush=True)
        # Heartbeat cost: a clean run of the same workers for 2 leases' time.
        populate(work / "fleet.db", 2000, True, -60.0, seed=200)
        s = run_fleet(work, "hb", args.lease_workers, max(20.0, 2 * lease), sync="NORMAL",
                      interval=3600, lease=lease, model_ms=args.lease_model_ms, seed=200)
        hb_per_s = s["heartbeats"] / s["wall_s"]
        steps_per_s = s["steps"] / s["wall_s"]
        out.append({"lease_s": lease, "in_flight_samples": len(samples),
                    "reclaim_s_mean": round(statistics.mean(samples), 2) if samples else None,
                    "reclaim_s_p50": round(pct(samples, 0.5), 2),
                    "reclaim_s_max": round(max(samples), 2) if samples else None,
                    "heartbeats_per_s": round(hb_per_s, 2),
                    "steps_per_s": round(steps_per_s, 2),
                    "heartbeats_per_step": round(s["heartbeats"] / max(1, s["steps"]), 2)})
        print(f"E {out[-1]}", flush=True)
    return {"leases": out}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--worker", action="store_true")
    p.add_argument("--db")
    p.add_argument("--wid", type=int, default=0)
    p.add_argument("--out")
    p.add_argument("--duration", type=float, default=10)
    p.add_argument("--sync", default="NORMAL")
    p.add_argument("--interval", type=float, default=0)
    p.add_argument("--lease", type=float, default=30)
    p.add_argument("--model-ms", type=float, default=0)
    p.add_argument("--idle-sleep", type=float, default=0.05)
    p.add_argument("--steps-per-task", type=int, default=0)
    p.add_argument("--inline-pages", action="store_true")
    p.add_argument("--log-claims", action="store_true")
    p.add_argument("--seed", type=int, default=0)
    # harness options
    p.add_argument("--quick", action="store_true")
    p.add_argument("--parts", nargs="+", default=["A", "C", "D", "E"])
    p.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000, 100000])
    p.add_argument("--max-unindexed", type=int, default=100000)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--cap-seconds", type=float, default=15)
    p.add_argument("--lag-seconds", type=float, default=60)
    p.add_argument("--storage-tasks", type=int, default=2000)
    p.add_argument("--leases", type=float, nargs="+", default=[10, 30, 60])
    p.add_argument("--kill-reps", type=int, default=2)
    p.add_argument("--lease-workers", type=int, default=16)
    p.add_argument("--lease-model-ms", type=float, default=4000)
    args = p.parse_args()

    if args.worker:
        Worker(args).run()
        return

    if args.quick:
        args.sizes, args.reps, args.cap_seconds = [1000, 5000], 1, 3
        args.lag_seconds, args.storage_tasks = 8, 500
        args.leases, args.kill_reps, args.lease_workers = [5], 1, 6
    work = HERE / ".work"
    work.mkdir(exist_ok=True)
    clock = time.perf_counter()
    results: dict = {}
    if "A" in args.parts or "C" in args.parts:
        results.update(part_a_b(args, work))
    if "C" in args.parts:
        results.update(part_c(args, work, results["capacity"]))
    if "D" in args.parts:
        results.update(part_d(args, work))
    if "E" in args.parts:
        results.update(part_e(args, work))
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           **{k: v for k, v in vars(args).items()
              if k not in ("worker", "db", "wid", "out", "quick")},
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    out_dir = HERE / ("results-quick" if args.quick else "results")
    out_dir.mkdir(exist_ok=True)
    (out_dir / "e8_summary.json").write_text(json.dumps({"environment": env, **results},
                                                        indent=2))
    print(json.dumps({"environment": env, **results}, indent=2))


if __name__ == "__main__":
    main()
