from psycopg.types.json import Jsonb


def on_event(conn, key: str, body: dict) -> str:
    """Keep the event, and wake the task that waits for it, if any."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                     (key,))
        conn.execute(                                                # (1)
            "INSERT INTO events (correlation_key, body, received_at)"
            " VALUES (%s, %s, now()) ON CONFLICT (correlation_key) DO NOTHING",
            (key, Jsonb(body)))
        woken = conn.execute(                                        # (2)
            "DELETE FROM wake_conditions"
            " WHERE correlation_key = %s AND expires_at > now()"
            " RETURNING task_id", (key,)).fetchone()
        if woken:                                                    # (3)
            conn.execute(
                "UPDATE tasks SET status = 'pending', wake_at = NULL, updated_at = now()"
                " WHERE task_id = %s AND status = 'suspended'", (woken[0],))
    return "woken" if woken else "kept"
