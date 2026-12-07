# CREATE TABLE outbox (
#     effect_key TEXT PRIMARY KEY,  task_id TEXT NOT NULL REFERENCES tasks,
#     topic TEXT NOT NULL,  payload JSONB NOT NULL,
#     created_at TIMESTAMPTZ NOT NULL DEFAULT now(),  sent_at TIMESTAMPTZ);

import time
from psycopg.types.json import Jsonb


def finish_step(worker, state, alerts) -> None:
    """Queue the step's alerts and save the step, in one transaction."""
    with worker.conn.transaction():
        for key, payload in alerts:
            worker.conn.execute(
                "INSERT INTO outbox (effect_key, task_id, topic, payload)"
                " VALUES (%s, %s, 'alerts', %s) ON CONFLICT (effect_key) DO NOTHING",
                (key, worker.task_id, Jsonb(payload)))
        worker.save(state)          # Save of Algorithm 2.1: fenced; raises LeaseLost


def relay(conn, publish, batch: int = 100) -> None:
    """Publish unsent rows, oldest first. Runs forever, apart from the agents."""
    while True:
        with conn.transaction():
            rows = conn.execute(
                "SELECT effect_key, topic, payload FROM outbox"
                " WHERE sent_at IS NULL ORDER BY created_at"
                " LIMIT %s FOR UPDATE SKIP LOCKED", (batch,)).fetchall()
            for key, topic, payload in rows:
                publish(topic, payload, idempotency_key=key)
                conn.execute("UPDATE outbox SET sent_at = now() WHERE effect_key = %s",
                             (key,))
        if not rows:
            time.sleep(1.0)
