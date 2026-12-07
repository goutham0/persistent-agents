UNDO = {
    "reserve_room": lambda out: ("cancel_room", {"booking_id": out["booking_id"]}),
    "create_event": lambda out: ("delete_event", {"event_id": out["event_id"]}),
    "post_agenda": lambda out: ("post_message", {
        "reply_to": out["message_id"],
        "text": "This meeting has been cancelled. Please ignore the agenda."}),
}


def compensate(conn, ledger: EffectLedger, task_id: str, senders: dict) -> None:
    """Undo every completed action that has an undo, newest first."""
    rows = conn.execute(
        "SELECT effect_key, action, outcome FROM effects"
        " WHERE task_id = %s AND status = 'done' AND action = ANY(%s)"
        " ORDER BY updated_at DESC", (task_id, list(UNDO))).fetchall()
    for key, action, outcome in rows:
        undo_action, payload = UNDO[action](outcome)
        ledger.perform(f"{key}:undo", undo_action, payload,
                       senders[undo_action], keyed=True)
        conn.execute("UPDATE effects SET status = 'compensated', updated_at = now()"
                     " WHERE effect_key = %s", (key,))
