class Suspended(Exception):
    """Ends the current run. The task now waits in the store, not in memory."""


def wait_for(worker, state: dict, key: str, deadline, wake_at=None):
    """Return the event with this key, or {"timeout": True}, or suspend.

    Safe to call again after a wake-up: replay reaches the same call, and this
    time the event is in the mailbox or the deadline has passed.
    """
    conn = worker.conn
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                     (key,))                                        # (1)
        event = conn.execute(
            "SELECT body FROM events"
            " WHERE correlation_key = %s AND received_at < %s",
            (key, deadline)).fetchone()
        expired = conn.execute("SELECT now() >= %s", (deadline,)).fetchone()[0]
        if event or expired:                                         # (2)
            conn.execute("DELETE FROM wake_conditions WHERE correlation_key = %s",
                         (key,))
            return event[0] if event else {"timeout": True}
        conn.execute(                                                # (3)
            "INSERT INTO wake_conditions (correlation_key, task_id, expires_at)"
            " VALUES (%s, %s, %s) ON CONFLICT (correlation_key) DO NOTHING",
            (key, worker.task_id, deadline))
        worker.save(state, status="suspended", wake_at=wake_at or deadline)  # (4)
    raise Suspended(key)                                             # (5)
