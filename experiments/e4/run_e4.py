"""Experiment E4: do side effects happen exactly once when an agent crashes?

A fake message service runs inside this harness, on a local HTTP port, so it
keeps running when an agent process is killed. It records every message it
delivers. Requests in flight when an agent dies still complete on the service
side, exactly the ambiguous case a real network creates: the action happened,
but the caller never heard back.

Two kinds of service:

  keyed   honours the Idempotency-Key header: a repeated key returns the first
          response and delivers nothing new (a concurrent repeat waits for the first)
  plain   ignores keys; every request is a new delivery
  plain-lag  like plain, but its search (used by ledger-reconcile) shows a message
          only LAG_S seconds after delivery, like a search index that refreshes
  keyed-ttl  like keyed, but it forgets a key --retain-s seconds after it first
          answered it, as payment APIs that keep keys for a day do (part C)

Seven configurations (service / variant):

  keyed / naive, keyed / key-random, keyed / key, keyed / ledger,
  plain / naive, plain / ledger-resend, plain / ledger-hold

and two more, run separately with --configs (part B of the experiment):

  plain / ledger-reconcile, plain-lag / ledger-reconcile

Part C asks what happens when the receiver forgets keys and a crashed task is
restarted only after a gap (--restart-gap, in multiples of --retain-s), the way
a task that crashes on Friday evening resumes on Monday:

  keyed-ttl / key, keyed-ttl / ledger, keyed-ttl / ledger-hold-old

ledger-hold-old resends with the same key while the intent is younger than the
receiver's retention, and holds the effect for review once it is older.

Every Scout task has a known set of effects: an alert for every third source
and one briefing at the end (5 effects for 12 steps). After all tasks finish,
the harness counts duplicates (deliveries beyond the first), missing effects
(never delivered), and effects held for review (ledger-hold only).

Usage:
    python run_e4.py            # full run
    python run_e4.py --quick    # smoke test
"""

import argparse
import csv
import json
import os
import platform
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE / "agent.py"
CONFIGS = [("keyed", "naive"), ("keyed", "key-random"), ("keyed", "key"), ("keyed", "ledger"),
           ("plain", "naive"), ("plain", "ledger-resend"), ("plain", "ledger-hold")]
EXTRA_CONFIGS = [("plain", "ledger-reconcile"), ("plain-lag", "ledger-reconcile"),
                 ("keyed-ttl", "key"), ("keyed-ttl", "ledger"), ("keyed-ttl", "ledger-hold-old")]
LAG_S = 1.0
T_CRIT = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447,
          7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228, 14: 2.145, 19: 2.093}


class MessageService:
    def __init__(self, latency_s: float, retain_s: float | None = None):
        self.latency = latency_s
        self.retain = retain_s                        # keyed-ttl only
        self.lock = threading.Lock()
        self.deliveries: Counter = Counter()          # (task, ref) -> deliveries
        self.first_delivered: dict[tuple, tuple] = {}  # (task, ref) -> (time, message_id)
        self.responses: dict[str, dict] = {}          # idempotency key -> first response
        self.answered_at: dict[str, float] = {}       # idempotency key -> when it was stored
        self.forgotten = 0                            # keys dropped after the retention window
        self.inflight: dict[str, threading.Event] = {}
        self.counter = 0

    def deliver(self, payload: dict) -> dict:
        time.sleep(self.latency)                      # the outside world is slow
        with self.lock:
            self.counter += 1
            ref = (payload["task"], payload["ref"])
            self.deliveries[ref] += 1
            self.first_delivered.setdefault(ref, (time.perf_counter(), self.counter))
            return {"message_id": self.counter}

    def lookup(self, service: str, task: str, ref: str) -> dict:
        with self.lock:
            hit = self.first_delivered.get((task, ref))
        if hit is None:
            return {}
        if service == "plain-lag" and time.perf_counter() - hit[0] < LAG_S:
            return {}                                 # not in the search index yet
        return {"message_id": hit[1]}

    def handle(self, service: str, key: str | None, payload: dict) -> dict:
        if service not in ("keyed", "keyed-ttl") or not key:
            return self.deliver(payload)
        while True:
            with self.lock:
                if (service == "keyed-ttl" and key in self.responses
                        and time.perf_counter() - self.answered_at[key] > self.retain):
                    del self.responses[key]           # retention window over: key forgotten
                    self.forgotten += 1
                if key in self.responses:
                    return {**self.responses[key], "replayed": True}
                event = self.inflight.get(key)
                if event is None:
                    event = threading.Event()
                    self.inflight[key] = event
                    break
            event.wait(timeout=30)                    # same key in flight: wait for it
        try:
            response = self.deliver(payload)
            with self.lock:
                self.responses[key] = response
                self.answered_at[key] = time.perf_counter()
            return response
        finally:
            with self.lock:
                self.inflight.pop(key, None)
            event.set()


SERVICE: MessageService | None = None


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path, _, query = self.path.partition("?")
        service = path.strip("/").split("/")[0]
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        from urllib.parse import unquote_plus
        found = SERVICE.lookup(service, unquote_plus(params.get("task", "")),
                               unquote_plus(params.get("ref", "")))
        self._reply(found)

    def do_POST(self):
        service = self.path.strip("/").split("/")[0]
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        response = SERVICE.handle(service, self.headers.get("Idempotency-Key"), payload)
        self._reply(response)

    def _reply(self, response):
        body = json.dumps(response).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass                                      # the caller was killed mid-request

    def log_message(self, *args):
        pass


@dataclass
class TaskResult:
    service: str
    variant: str
    ratio: float | None
    seed: int
    task: int
    task_id: str
    completed: bool
    attempts: int
    crashes: int
    uptime_s: float
    work_s: float | None
    held: int                    # ledger rows left as 'unknown'
    held_refs: str               # JSON list of the effects held for review
    effect_ms: float | None      # mean time per completed effect, all attempts
    duplicates: int = 0          # filled in after the run
    missing: int = 0
    held_delivered: int = 0      # held for review, but the service did deliver it


def run_task(service: str, variant: str, ratio, mtbf_s, seed: int, task: int, steps: int,
             call_ms: int, port: int, max_attempts: int, scratch: Path,
             restart_gap_s: float = 0.0, retain_s: float = 1.0) -> TaskResult:
    rng = random.Random(f"{seed}-{task}-{ratio}")    # same kills for every configuration
    task_id = f"{service}-{variant}-{ratio}-{seed}-{task}"
    work = scratch / task_id
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    attempts = crashes = 0
    completed, work_s, uptime = False, None, 0.0
    while attempts < max_attempts:
        attempts += 1
        proc = subprocess.Popen([sys.executable, str(AGENT), variant, service, task_id,
                                 str(work), str(steps), str(call_ms), str(port)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env={**os.environ, "E4_RETAIN_S": str(retain_s)})
        if proc.stdout.readline().strip() != "READY":
            proc.kill()
            raise RuntimeError(proc.stderr.read())
        ready = time.perf_counter()
        try:
            proc.wait(timeout=None if mtbf_s is None else rng.expovariate(1 / mtbf_s))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        uptime += time.perf_counter() - ready
        out, err = proc.stdout.read(), proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        if proc.returncode == 0:
            completed = True
            work_s = float(out.split("DONE ")[1].split()[0])
            break
        if mtbf_s is None:
            raise RuntimeError(err)
        crashes += 1
        if restart_gap_s:
            time.sleep(restart_gap_s)                 # the task stays down before it resumes

    db = sqlite3.connect(work / "scout.db")
    held_keys = [k for (k,) in db.execute(
        "SELECT effect_key FROM effects WHERE status = 'unknown'").fetchall()]
    db.close()
    held_refs = [k[len(task_id) + 1:] for k in held_keys]
    log = work / "effects.log"
    times = [float(x) for x in log.read_text().split()] if log.exists() else []
    shutil.rmtree(work, ignore_errors=True)
    return TaskResult(service, variant, ratio, seed, task, task_id, completed, attempts,
                      crashes, uptime, work_s, len(held_refs), json.dumps(held_refs),
                      statistics.mean(times) if times else None)


def mean_ci(values):
    if not values:
        return float("nan"), float("nan")
    if len(values) < 2:
        return values[0], float("nan")
    t = T_CRIT.get(len(values) - 1, 1.96)
    return statistics.mean(values), t * statistics.stdev(values) / len(values) ** 0.5


def summarize(results, seeds):
    rows = []
    for ratio in sorted({r.ratio for r in results}, key=lambda v: (v is not None, -(v or 0))):
        for service, variant in CONFIGS:
            group = [r for r in results if (r.service, r.variant, r.ratio) == (service, variant, ratio)]
            if not group:
                continue
            per_seed = [[r for r in group if r.seed == s] for s in range(seeds)]
            metrics = {
                "completion_pct": [100 * sum(r.completed for r in g) / len(g) for g in per_seed],
                "crashes_per_task": [statistics.mean(r.crashes for r in g) for g in per_seed],
                "duplicates_per_1000": [1000 * statistics.mean(r.duplicates for r in g) for g in per_seed],
                "tasks_with_duplicate_pct": [100 * statistics.mean(r.duplicates > 0 for r in g) for g in per_seed],
                "missing_per_1000": [1000 * statistics.mean(r.missing for r in g) for g in per_seed],
                "held_per_1000": [1000 * statistics.mean(r.held for r in g) for g in per_seed],
                "effect_ms": [statistics.mean(r.effect_ms for r in g if r.effect_ms is not None) for g in per_seed],
            }
            if ratio is None:
                metrics["work_s"] = [statistics.mean(r.work_s for r in g) for g in per_seed]
            row = {"service": service, "variant": variant, "mtbf_ratio": ratio, "tasks": len(group)}
            for name, vals in metrics.items():
                m, h = mean_ci(vals)
                row[name], row[name + "_ci95"] = round(m, 3), round(h, 3)
            row["total_duplicates"] = sum(r.duplicates for r in group)
            row["total_missing"] = sum(r.missing for r in group)
            row["total_held"] = sum(r.held for r in group)
            row["total_held_delivered"] = sum(r.held_delivered for r in group)
            rows.append(row)
    return rows


def main() -> None:
    global SERVICE
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--steps", type=int, default=12)
    parser.add_argument("--call-ms", type=int, default=20)
    parser.add_argument("--service-ms", type=int, default=15)
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--baseline-tasks", type=int, default=20)
    parser.add_argument("--ratios", type=float, nargs="+", default=[0.5])
    parser.add_argument("--max-attempts", type=int, default=100)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--configs", nargs="+", default=None,
                        help="service/variant pairs to run, e.g. plain/ledger-reconcile")
    parser.add_argument("--ideal-t", type=float, default=None,
                        help="reuse T from an earlier run and skip the baseline")
    parser.add_argument("--out", default=None, help="results folder name")
    parser.add_argument("--retain-s", type=float, default=1.0,
                        help="how long keyed-ttl remembers a key (part C)")
    parser.add_argument("--restart-gap", type=float, default=0.0,
                        help="wait before restarting a crashed task, in multiples of --retain-s")
    args = parser.parse_args()
    global CONFIGS
    if args.configs:
        known = CONFIGS + EXTRA_CONFIGS
        CONFIGS = [tuple(c.split("/")) for c in args.configs]
        assert all(c in known for c in CONFIGS), CONFIGS
    if args.quick:
        args.seeds, args.tasks, args.baseline_tasks = 2, 4, 2
    out = HERE / (args.out or ("results-quick" if args.quick else "results"))
    out.mkdir(exist_ok=True)

    SERVICE = MessageService(args.service_ms / 1000, args.retain_s)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    scratch = HERE / ".scratch"
    shutil.rmtree(scratch, ignore_errors=True)
    common = dict(steps=args.steps, call_ms=args.call_ms, port=port,
                  max_attempts=args.max_attempts, scratch=scratch,
                  restart_gap_s=args.restart_gap * args.retain_s, retain_s=args.retain_s)
    clock = time.perf_counter()

    def batch(ratio, mtbf, tasks):
        jobs = [dict(service=sv, variant=v, ratio=ratio, mtbf_s=mtbf, seed=s, task=t, **common)
                for sv, v in CONFIGS for s in range(args.seeds) for t in range(tasks)]
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            return list(pool.map(lambda j: run_task(**j), jobs))

    if args.ideal_t is None:
        print("baseline: no crashes", flush=True)
        results = batch(None, None, args.baseline_tasks)
        ideal_t = statistics.median(r.work_s for r in results if r.variant == "naive")
    else:
        results, ideal_t = [], args.ideal_t
    print(f"ideal task time T = {ideal_t:.3f} s", flush=True)
    for ratio in args.ratios:
        print(f"crash level: MTBF = {ratio} x T", flush=True)
        results += batch(ratio, ratio * ideal_t, args.tasks)
    time.sleep(1.0)                                   # let in-flight requests land
    server.shutdown()

    expected = [f"alert:{i}" for i in range(args.steps) if i % 3 == 0] + ["briefing"]
    for r in results:
        counts = [SERVICE.deliveries[(r.task_id, ref)] for ref in expected]
        r.duplicates = sum(max(0, n - 1) for n in counts)
        r.missing = sum(1 for n in counts if n == 0)
        r.held_delivered = sum(1 for ref in json.loads(r.held_refs)
                               if SERVICE.deliveries[(r.task_id, ref)] > 0)

    summary = summarize(results, args.seeds)
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           "steps": args.steps, "effects_per_task": len(expected), "call_ms": args.call_ms,
           "service_ms": args.service_ms, "seeds": args.seeds, "tasks_per_seed": args.tasks,
           "baseline_tasks_per_seed": args.baseline_tasks,
           "workers": args.workers, "ideal_task_s": round(ideal_t, 4),
           "retain_s": args.retain_s, "restart_gap_s": args.restart_gap * args.retain_s,
           "keys_forgotten": SERVICE.forgotten,
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    with open(out / "e4_tasks.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(results[0])))
        writer.writeheader()
        writer.writerows(asdict(r) for r in results)
    (out / "e4_summary.json").write_text(json.dumps({"environment": env, "summary": summary},
                                                    indent=2), encoding="utf-8")
    print(json.dumps(env, indent=2))
    for row in summary:
        print({k: v for k, v in row.items() if not k.endswith("_ci95")})


if __name__ == "__main__":
    main()
