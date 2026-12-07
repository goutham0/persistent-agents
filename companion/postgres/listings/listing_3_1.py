from dataclasses import dataclass, field

STATE_VERSION = 2


@dataclass
class TaskInputs:
    goal: str
    companies: list[str]
    sources: list[str]
    briefing_day: str = "friday"


@dataclass
class ScoutState:
    task_id: str
    inputs: TaskInputs
    plan: list[str] = field(default_factory=list)
    step: int = 0                  # index of the next step to run
    notes: list[str] = field(default_factory=list)
    version: int = STATE_VERSION
