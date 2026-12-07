from datetime import timedelta

STAGES = [timedelta(hours=24), timedelta(hours=48), timedelta(hours=72)]


def await_approval(worker, ledger, state: dict, week: str, sent_at, mail) -> dict:
    """Wait up to 72 hours for the reviewer, with two reminders on the way."""
    key = f"approval:briefing-{week}"
    for n, after in enumerate(STAGES, start=1):
        answer = wait_for(worker, state, key, deadline=sent_at + after)
        if not answer.get("timeout"):
            return answer                              # approved or rejected
        if n < len(STAGES):
            ledger.perform(f"{key}:reminder:{n}", "email",
                           reminder(state, n), mail.send, keyed=True)
    ledger.perform(f"{key}:escalation", "email",
                   escalation(state), mail.send, keyed=True)
    return {"timeout": True}
