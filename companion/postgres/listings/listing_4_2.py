from psycopg.types.json import Jsonb


class PermanentError(Exception):
    """Raised by a sender when the receiver refuses a request for good."""


class EffectBlocked(Exception):
    """The action failed for good, or is waiting for a person to decide."""


class EffectLedger:
    def __init__(self, conn, task_id: str):
        self.conn, self.task_id = conn, task_id         # autocommit connection

    def perform(self, key: str, action: str, payload: dict, send, *,
                keyed: bool, on_doubt: str = "resend"):
        row = self.conn.execute(
            "SELECT status, outcome FROM effects WHERE effect_key = %s",
            (key,)).fetchone()
        if row and row[0] == "done":
            return row[1]                                       # (1)
        if row and row[0] in ("failed", "unknown", "compensated"):
            raise EffectBlocked(f"{key} is {row[0]}")           # (2)
        if row is None:
            self.conn.execute(                                  # (3)
                "INSERT INTO effects (effect_key, task_id, action, payload, status)"
                " VALUES (%s, %s, %s, %s, 'intended')",
                (key, self.task_id, action, Jsonb(payload)))
        elif not keyed and on_doubt == "hold":                  # (4)
            self._settle(key, "unknown", None)
            raise EffectBlocked(f"{key} is in doubt; held for review")
        try:
            outcome = send(payload, idempotency_key=key)        # (5)
        except PermanentError as err:
            self._settle(key, "failed", {"error": str(err)})
            raise
        self._settle(key, "done", outcome)                      # (6)
        return outcome

    def _settle(self, key: str, status: str, outcome) -> None:
        self.conn.execute(
            "UPDATE effects SET status = %s, outcome = %s, updated_at = now()"
            " WHERE effect_key = %s",
            (status, None if outcome is None else Jsonb(outcome), key))
