"""Chapter 5 companion: the pull-the-plug test for a task that waits.

Each task runs Scout's approval phase (scout_wait.py): send the request, wait
in three stages with two reminders, then publish or escalate. The harness
plays three roles at once:

  worker      it starts a run of the task whenever the task can be claimed
              (pending, crashed while running, or suspended with its timer due),
              and hard-kills runs at random
  reviewer    it answers the approval request at a random time, sometimes
              before the task has even suspended, sometimes after the deadline,
              sometimes never; one answer in five is delivered twice
  checker     when the task finishes, it checks what the mail service received

Time is compressed: a stage of the book's 24 hours lasts --stage-s seconds.

Checks, for every task:

  finished        the task completed
  one request     exactly one approval request was sent
  one outcome     exactly one of publish or escalation was sent
  right outcome   published if and only if the answer arrived before the final
                  deadline (as recorded in the mailbox)
  reminders       exactly the reminders whose stage deadlines passed before the
                  answer arrived, each sent once
  no lost wake    no task that was answered in time reported a timeout

Usage:
    python pull_the_plug.py            # 5 seeds x 100 tasks
    python pull_the_plug.py --quick    # 1 seed x 8 tasks
"""

import argparse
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from scout_wait import MAIL_SCHEMA, SCHEMA, connect, on_event  # noqa: E402

SCOUT = HERE / "scout_wait.py"


def reviewer_plan(rng: random.Random, stage_s: float) -> dict:
    """When the reviewer answers, measured from the moment the request was sent."""
    roll = rng.random()
    if roll < 0.15:
        delay, kind = rng.uniform(0, 0.02), "immediate"       # often before the task suspends
    elif roll < 0.75:
        delay, kind = rng.uniform(0, 3 * stage_s), "in time"
    elif roll < 0.90:
        delay, kind = rng.uniform(3 * stage_s, 3.5 * stage_s), "late"
    else:
        delay, kind = None, "never"
    duplicate_after = rng.uniform(0, 0.5 * stage_s) if delay is not None and rng.random() < 0.2 \
        else None
    return {"delay": delay, "kind": kind, "duplicate_after": duplicate_after}


def run_task(seed: int, task: int, stage_s: float, mail_ms: int, mean_kill_s: float,
             poll_s: float, scratch: Path) -> dict:
    rng = random.Random(f"{seed}-{task}")
    plan = reviewer_plan(rng, stage_s)
    task_id = f"task-{seed}-{task}"
    work = scratch / task_id
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    store = connect(str(work / "store.db"))
    store.executescript(SCHEMA)
    store.execute("INSERT INTO tasks VALUES (?, 'pending', '{}', NULL, ?)", (task_id, time.time()))
    mail = connect(str(work / "mail.db"))
    mail.executescript(MAIL_SCHEMA)
    key = f"approval:{task_id}"

    # The reviewer: a thread that waits for the request email, then answers.
    answered = {"first": None, "results": [], "error": None}
    stop = threading.Event()

    def reviewer():
        try:
            answer()
        except BaseException as err:                 # surfaced after the task finishes
            answered["error"] = repr(err)

    def answer():
        reviewer_store = connect(str(work / "store.db"))
        reviewer_mail = connect(str(work / "mail.db"))
        try:
            deliver(reviewer_store, reviewer_mail)
        finally:
            reviewer_store.close()
            reviewer_mail.close()

    def deliver(reviewer_store, reviewer_mail):
        sent_at = None
        while sent_at is None and not stop.is_set():
            row = reviewer_mail.execute("SELECT sent_at FROM mail WHERE kind = 'request'").fetchone()
            if row:
                sent_at = row[0]
            else:
                time.sleep(0.002)
        if sent_at is None or plan["delay"] is None:
            return
        deliveries = [sent_at + plan["delay"]]
        if plan["duplicate_after"] is not None:
            deliveries.append(deliveries[0] + plan["duplicate_after"])
        for at in deliveries:
            while time.time() < at and not stop.is_set():
                time.sleep(min(0.005, max(0.0, at - time.time())))
            if stop.is_set():
                return
            answered["results"].append(on_event(reviewer_store, key, {"approved": True}))
            if answered["first"] is None:
                answered["first"] = time.time()

    thread = threading.Thread(target=reviewer, daemon=True)
    thread.start()

    runs = crashes = suspends = 0
    wake_latencies = []
    started = time.time()
    while True:
        status, wake_at = store.execute("SELECT status, wake_at FROM tasks WHERE task_id = ?",
                                        (task_id,)).fetchone()
        if status == "completed":
            break
        if status == "suspended" and (wake_at is None or time.time() < wake_at):
            time.sleep(poll_s)                       # the claim query finds nothing to do
            continue
        if status == "pending" and runs and answered["first"] is not None:
            wake_latencies.append(time.time() - answered["first"])
        if time.time() - started > 60:
            raise RuntimeError(f"{task_id} did not finish")
        store.execute("UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?",
                      (time.time(), task_id))
        runs += 1
        proc = subprocess.Popen([sys.executable, str(SCOUT), task_id, str(work), str(stage_s),
                                 str(mail_ms)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.stdout.readline().strip() != "READY":
            proc.kill()
            raise RuntimeError(proc.stderr.read())
        try:
            proc.wait(timeout=rng.expovariate(1 / mean_kill_s))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        err = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        if proc.returncode == 3:
            suspends += 1
        elif proc.returncode != 0:
            if "Traceback" in err:                   # a real error, not a kill
                raise RuntimeError(err)
            crashes += 1                             # its lease expires; claim it again

    stop.set()
    thread.join()
    if answered["error"]:
        raise RuntimeError(f"{task_id}: the reviewer failed: {answered['error']}")

    events = store.execute("SELECT received_at FROM events WHERE correlation_key = ?",
                           (key,)).fetchone()
    sent = mail.execute("SELECT kind, COUNT(*) FROM mail GROUP BY kind").fetchall()
    sent_at = mail.execute("SELECT sent_at FROM mail WHERE kind = 'request'").fetchone()[0]
    for db in (store, mail):
        db.close()
    shutil.rmtree(work, ignore_errors=True)

    counts = dict(sent)
    received = events[0] - sent_at if events else None
    in_time = received is not None and received < 3 * stage_s
    expected_reminders = 2 if not in_time else min(2, int(received // stage_s))
    reminders = [counts.get(f"reminder-{n}", 0) for n in (1, 2)]
    outcome = "publish" if counts.get("publish") else "escalation" if counts.get("escalation") \
        else "none"
    return {
        "seed": seed, "task": task, "reviewer": plan["kind"],
        "duplicate_delivery": plan["duplicate_after"] is not None,
        "runs": runs, "crashes": crashes, "suspends": suspends,
        "requests": counts.get("request", 0),
        "outcomes": counts.get("publish", 0) + counts.get("escalation", 0),
        "outcome": outcome,
        "right_outcome": outcome == ("publish" if in_time else "escalation"),
        "reminders_sent": reminders,
        "reminders_right": reminders == [1 if n <= expected_reminders else 0 for n in (1, 2)],
        "lost_wakeup": in_time and outcome == "escalation",
        "answer_recorded": events is not None,
        "deliveries": answered["results"],
        "early_answer": plan["kind"] == "immediate",
        "wake_latency_ms": [round(1000 * w, 1) for w in wake_latencies],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--stage-s", type=float, default=1.0)
    parser.add_argument("--mail-ms", type=int, default=20)
    parser.add_argument("--mean-kill-s", type=float, default=0.03)
    parser.add_argument("--poll-s", type=float, default=0.01)
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()
    if args.quick:
        args.seeds, args.tasks = 1, 8

    scratch = HERE / ".scratch"
    shutil.rmtree(scratch, ignore_errors=True)
    clock = time.perf_counter()
    jobs = [dict(seed=s, task=t, stage_s=args.stage_s, mail_ms=args.mail_ms,
                 mean_kill_s=args.mean_kill_s, poll_s=args.poll_s, scratch=scratch)
            for s in range(args.seeds) for t in range(args.tasks)]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda j: run_task(**j), jobs))
    shutil.rmtree(scratch, ignore_errors=True)

    latencies = [w for r in results for w in r["wake_latency_ms"]]
    by_kind = {}
    for r in results:
        by_kind.setdefault(r["reviewer"], 0)
        by_kind[r["reviewer"]] += 1
    summary = {
        "tasks": len(results),
        "reviewer_answers": by_kind,
        "duplicate_deliveries": sum(r["duplicate_delivery"] for r in results),
        "runs": sum(r["runs"] for r in results),
        "hard_kills": sum(r["crashes"] for r in results),
        "suspensions": sum(r["suspends"] for r in results),
        "finished": len(results),
        "exactly_one_request": sum(r["requests"] == 1 for r in results),
        "exactly_one_outcome": sum(r["outcomes"] == 1 for r in results),
        "right_outcome": sum(r["right_outcome"] for r in results),
        "right_reminders": sum(r["reminders_right"] for r in results),
        "lost_wakeups": sum(r["lost_wakeup"] for r in results),
        "answers_recorded": sum(r["answer_recorded"] for r in results),
        "deliveries_that_woke_the_task": sum(r["deliveries"].count("woken") for r in results),
        "deliveries_kept_in_mailbox": sum(r["deliveries"].count("kept") for r in results),
        "published": sum(r["outcome"] == "publish" for r in results),
        "escalated": sum(r["outcome"] == "escalation" for r in results),
        "wake_latency_ms_median": round(statistics.median(latencies), 1) if latencies else None,
        "wake_latency_ms_p95": round(sorted(latencies)[int(0.95 * len(latencies))], 1)
        if latencies else None,
    }
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           **{k: v for k, v in vars(args).items() if k != "quick"},
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    out = HERE / ("results-quick" if args.quick else "results")
    out.mkdir(exist_ok=True)
    (out / "pull_the_plug.json").write_text(
        json.dumps({"environment": env, "summary": summary, "tasks": results}, indent=2),
        encoding="utf-8")
    print(json.dumps({"environment": env, "summary": summary}, indent=2))

    n = summary["tasks"]
    assert summary["exactly_one_request"] == n, "an approval request was sent twice or not at all"
    assert summary["exactly_one_outcome"] == n, "a task published and escalated, or neither"
    assert summary["right_outcome"] == n, "a task took the wrong branch"
    assert summary["right_reminders"] == n, "a reminder was missed or sent twice"
    assert summary["lost_wakeups"] == 0, "an answer that arrived in time was lost"
    print("PASS: every task finished with one request, the right reminders, and the right outcome.")


if __name__ == "__main__":
    main()
