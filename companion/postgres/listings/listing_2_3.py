import socket
import time
import uuid

import psycopg
from psycopg.types.json import Jsonb

CLAIM = "..."   # Claim of Algorithm 2.1: listing_2_2.sql

SAVE = """
UPDATE tasks
   SET state = %(state)s,
       lease_until = now() + interval '30 seconds',
       updated_at = now()
 WHERE task_id = %(task)s AND lease_owner = %(worker)s
"""


class LeaseLost(Exception):
    """Another worker owns this task now. Stop touching it."""


class TaskHandle:
    def __init__(self, conn, worker: str, task_id: str):
        self.conn, self.worker, self.task_id = conn, worker, task_id

    def save(self, state: dict) -> None:
        """Checkpoint and renew the lease in one fenced write."""
        with self.conn.transaction():
            cur = self.conn.execute(SAVE, {"state": Jsonb(state),
                                           "task": self.task_id,
                                           "worker": self.worker})
            if cur.rowcount == 0:
                raise LeaseLost(self.task_id)


def work_forever(dsn: str, runtime) -> None:
    worker = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        while True:
            with conn.transaction():
                row = conn.execute(CLAIM, {"worker": worker}).fetchone()
            if row is None:
                time.sleep(1.0)          # queue is empty; see note below
                continue
            task_id, agent_id, state = row
            try:
                runtime.run(agent_id, state, TaskHandle(conn, worker, task_id))
            except LeaseLost:
                continue                 # another worker took over; let it go
