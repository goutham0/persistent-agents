import hashlib
import json

from psycopg.types.json import Jsonb


class ReplayDivergence(Exception):
    """The code asked a different question from the one on record."""


def request_hash(request: dict) -> str:
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class StepJournal:
    def __init__(self, conn, task_id: str, start_seq: int = 0):
        self.conn, self.task_id = conn, task_id
        self.seq = start_seq                 # last entry already used
        rows = conn.execute(
            "SELECT seq, request_hash, response FROM step_journal"
            " WHERE task_id = %s AND seq > %s ORDER BY seq",
            (task_id, start_seq)).fetchall()
        self.recorded = {seq: (h, resp) for seq, h, resp in rows}

    def call(self, kind: str, request: dict, fn):
        self.seq += 1
        h = request_hash(request)
        if self.seq in self.recorded:        # replay: answer from the record
            recorded_hash, response = self.recorded.pop(self.seq)
            if recorded_hash != h:
                raise ReplayDivergence(self.task_id, self.seq)
            return response
        response = fn(request)               # live: really ask
        self.conn.execute(
            "INSERT INTO step_journal"
            " (task_id, seq, kind, request_hash, response)"
            " VALUES (%s, %s, %s, %s, %s)",
            (self.task_id, self.seq, kind, h, Jsonb(response)))
        return response
