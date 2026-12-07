"""Chapter 5 companion: Scout's approval phase with suspend-and-wake (SQLite version).

One run of this script is one worker's turn at one task. It replays the task
from the top: send the approval request (through the effect ledger), wait for
the reviewer in three stages with two reminders, then publish the briefing if
it was approved or escalate if the deadline passed. Waiting does not keep the
process alive: wait_for (Algorithm 5.1) records a wake condition and the run
ends with exit code 3. The harness, acting as the claim query, starts a new
run when the task is woken or its timer fires.

Time is compressed: one "day" of the book's 24/48/72-hour stages is STAGE_S
seconds here.

Usage:
    python scout_wait.py <task_id> <workdir> <stage_s> <mail_ms>

Exit codes: 0 finished, 3 suspended.
"""

import json
import sqlite3
import sys
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id    TEXT PRIMARY KEY,
    status     TEXT NOT NULL,
    state      TEXT NOT NULL,
    wake_at    REAL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS effects (
    effect_key TEXT PRIMARY KEY,
    task_id    TEXT NOT NULL,
    action     TEXT NOT NULL,
    payload    TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN
               ('intended', 'done', 'failed', 'unknown', 'compensated')),
    outcome    TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    correlation_key TEXT PRIMARY KEY,
    body            TEXT NOT NULL,
    received_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS wake_conditions (
    correlation_key TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL,
    expires_at      REAL NOT NULL
);
"""

MAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail (
    message_id INTEGER PRIMARY KEY,
    idem_key   TEXT UNIQUE,
    kind       TEXT NOT NULL,
    sent_at    REAL NOT NULL
);
"""


def connect(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path, isolation_level=None, timeout=30)
    db.execute("PRAGMA busy_timeout = 30000")
    return db


class Mail:
    """The mail service: a separate system that honors idempotency keys."""

    def __init__(self, path: str, mail_ms: int):
        self.db = connect(path)
        self.db.executescript(MAIL_SCHEMA)
        self.half = mail_ms / 2000

    def send(self, payload: dict, idempotency_key: str) -> dict:
        time.sleep(self.half)
        row = self.db.execute("SELECT message_id, sent_at FROM mail WHERE idem_key = ?",
                              (idempotency_key,)).fetchone()
        if row is None:
            sent_at = time.time()
            cur = self.db.execute("INSERT INTO mail (idem_key, kind, sent_at) VALUES (?, ?, ?)",
                                  (idempotency_key, payload["kind"], sent_at))
            row = (cur.lastrowid, sent_at)
        time.sleep(self.half)
        return {"message_id": row[0], "sent_at": row[1]}


class EffectLedger:
    """Algorithm 4.1 on SQLite (keyed receivers only, so the resend path is safe)."""

    def __init__(self, db: sqlite3.Connection, task_id: str):
        self.db, self.task_id = db, task_id

    def perform(self, key: str, action: str, payload: dict, send) -> dict:
        row = self.db.execute("SELECT status, outcome FROM effects WHERE effect_key = ?",
                              (key,)).fetchone()
        if row and row[0] == "done":
            return json.loads(row[1])
        if row is None:
            self.db.execute("INSERT INTO effects VALUES (?, ?, ?, ?, 'intended', NULL, ?)",
                            (key, self.task_id, action, json.dumps(payload), time.time()))
        outcome = send(payload, idempotency_key=key)
        self.db.execute("UPDATE effects SET status = 'done', outcome = ?, updated_at = ? "
                        "WHERE effect_key = ?", (json.dumps(outcome), time.time(), key))
        return outcome


class Suspended(Exception):
    """Ends the current run. The task now waits in the store, not in memory."""


def wait_for(db: sqlite3.Connection, task_id: str, state: dict, key: str,
             deadline: float, wake_at: float | None = None) -> dict:
    """Algorithm 5.1 on SQLite. BEGIN IMMEDIATE takes the write lock that the
    advisory lock provides in PostgreSQL, so the event handler takes turns with us."""
    db.execute("BEGIN IMMEDIATE")
    try:
        event = db.execute("SELECT body FROM events WHERE correlation_key = ? "
                           "AND received_at < ?", (key, deadline)).fetchone()
        if event or time.time() >= deadline:
            db.execute("DELETE FROM wake_conditions WHERE correlation_key = ?", (key,))
            db.execute("COMMIT")
            return json.loads(event[0]) if event else {"timeout": True}
        db.execute("INSERT INTO wake_conditions VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                   (key, task_id, deadline))
        db.execute("UPDATE tasks SET status = 'suspended', state = ?, wake_at = ?, "
                   "updated_at = ? WHERE task_id = ?",
                   (json.dumps(state), wake_at or deadline, time.time(), task_id))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    raise Suspended(key)


def on_event(db: sqlite3.Connection, key: str, body: dict) -> str:
    """Algorithm 5.2 on SQLite. Called by the harness, which plays the webhook."""
    db.execute("BEGIN IMMEDIATE")
    try:
        now = time.time()
        db.execute("INSERT INTO events VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                   (key, json.dumps(body), now))
        woken = db.execute("DELETE FROM wake_conditions WHERE correlation_key = ? "
                           "AND expires_at > ? RETURNING task_id", (key, now)).fetchall()
        if woken:
            db.execute("UPDATE tasks SET status = 'pending', wake_at = NULL, updated_at = ? "
                       "WHERE task_id = ? AND status = 'suspended'", (now, woken[0][0]))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return "woken" if woken else "kept"


def approval_phase(db, task_id: str, ledger: EffectLedger, mail: Mail, stage_s: float) -> None:
    """Section 5.5's staged approval wait, and the request/publish effects around it."""
    state = json.loads(db.execute("SELECT state FROM tasks WHERE task_id = ?",
                                  (task_id,)).fetchone()[0])
    key = f"approval:{task_id}"
    request = ledger.perform(f"{key}:request", "email", {"kind": "request"}, mail.send)
    sent_at = request["sent_at"]                       # a recorded fact, not the clock

    answer = None
    for n in (1, 2, 3):
        answer = wait_for(db, task_id, state, key, deadline=sent_at + n * stage_s)
        if not answer.get("timeout"):
            break
        if n < 3:
            ledger.perform(f"{key}:reminder:{n}", "email", {"kind": f"reminder-{n}"}, mail.send)

    if answer.get("timeout"):
        ledger.perform(f"{key}:escalation", "email", {"kind": "escalation"}, mail.send)
    else:
        ledger.perform(f"{key}:publish", "email", {"kind": "publish"}, mail.send)
    db.execute("UPDATE tasks SET status = 'completed', updated_at = ? WHERE task_id = ?",
               (time.time(), task_id))


def main() -> int:
    task_id, workdir, stage_s, mail_ms = sys.argv[1:5]
    db = connect(f"{workdir}/store.db")
    db.executescript(SCHEMA)
    mail = Mail(f"{workdir}/mail.db", int(mail_ms))
    ledger = EffectLedger(db, task_id)
    print("READY", flush=True)
    try:
        approval_phase(db, task_id, ledger, mail, float(stage_s))
    except Suspended:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
