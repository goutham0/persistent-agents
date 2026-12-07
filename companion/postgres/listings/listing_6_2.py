from psycopg.types.json import Jsonb


def remember(state: dict, step: int, journal_seq: int, claim: dict) -> None:
    """Stage a memory. It reaches the store with the step's checkpoint, or not at all."""
    n = sum(1 for m in state["staged"] if m["step"] == step)
    state["staged"].append({
        "key": f"{state['task_id']}:mem:{step}:{n}",               # (1)
        "step": step, "journal_seq": journal_seq, **claim})


def finish_step(worker, state: dict) -> None:
    """Checkpoint the step and write its staged memories in one transaction."""
    conn = worker.conn
    with conn.transaction():                                       # (2)
        for m in state["staged"]:
            conn.execute(
                "INSERT INTO memories (agent_id, memory_key, subject, attribute,"
                " value, content, as_of, as_of_stated, source_url, source_site,"
                " task_id, step, journal_seq, manifest_ver)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (memory_key) DO NOTHING",                # (3)
                (worker.agent_id, m["key"], m["subject"], m["attribute"],
                 None if m["value"] is None else Jsonb(m["value"]),  # a note: NULL
                 m["content"], m["as_of"], m["as_of_stated"], m["source_url"],
                 m["source_site"], worker.task_id, m["step"], m["journal_seq"],
                 worker.manifest_ver))
        state["staged"] = []
        worker.save(state)                                         # (4)
