@dataclass
class ScoutState:
    task_id: str
    inputs: TaskInputs
    plan: list[str] = field(default_factory=list)
    step: int = 0                  # index of the next step to run
    seq: int = 0                   # journal entries used by finished steps
    note_refs: list[int] = field(default_factory=list)  # journal rows with notes
    legacy_notes: list[str] = field(default_factory=list)  # see section 3.7.1
    version: int = 3


def research(task, state: ScoutState, model, tools) -> None:
    journal = StepJournal(task.conn, state.task_id, start_seq=state.seq)

    if not state.plan:
        state.plan = journal.call(
            "model", {"op": "plan", "model": model.name, **asdict(state.inputs)},
            model.plan)
        state.seq = journal.seq
        task.save(asdict(state))

    while state.step < len(state.plan):
        source = state.plan[state.step]
        page = journal.call("tool", {"op": "fetch", "source": source}, tools.fetch)
        about = {"model": model.name, "source": source, "digest": page["digest"]}
        verdict = journal.call("model", {"op": "assess", **about}, model.assess)
        if verdict["matters"]:
            journal.call("model", {"op": "summarize", **about}, model.summarize)
            state.note_refs.append(journal.seq)
        state.step += 1
        state.seq = journal.seq
        task.save(asdict(state))       # fenced Save of Algorithm 2.1
