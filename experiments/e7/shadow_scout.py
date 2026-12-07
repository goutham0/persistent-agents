"""Scout under a manifest, recorded and shadowed (experiment E7, part A).

One Scout step reads a page, asks the model whether it matters, and if so asks
for a summary, raises an alert for severe changes, and remembers the price on
pricing pages. The same step function runs in two ways:

  live     against a step journal in SQLite, as in chapters 3 and 4. This is how
           the corpus of finished tasks is recorded under manifest v3.
  shadow   against a ShadowJournal that answers tool calls from the record, asks
           a candidate model, and captures effects and memories instead of
           making them (section 7.6).

The fake models stand in for two versions of a real model. They read a page's
features rather than its text, answer with seeded noise (so two runs of the same
version disagree now and then, as real models do), and can carry one planted
regression each.
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
from dataclasses import asdict, dataclass, field

STEPS = 12
KINDS = (("pricing", 0.40), ("changelog", 0.25), ("blog", 0.20), ("review", 0.15))
PRICES = (9, 12, 15, 18, 24, 29, 39, 49)
ALERT_AT = 0.5
WORDS = ("pricing", "plan", "seat", "tier", "update", "changed", "large", "teams",
         "discount", "annual", "monthly", "enterprise", "starter", "notice")

MANIFESTS = {
    3: {"manifest_ver": 3, "model": "fake-model-2027-03", "prompt": "scout-system@v3"},
    4: {"manifest_ver": 4, "model": "fake-model-2027-09", "prompt": "scout-system@v4"},
}

# What each planted regression does; "none" is a candidate that behaves like v3.
REGRESSIONS = ("none", "price-format", "severity-shift", "rare-language",
               "alert-route", "extra-fetch")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (task_id TEXT PRIMARY KEY, manifest_ver INT, state TEXT);
CREATE TABLE IF NOT EXISTS pages (source TEXT PRIMARY KEY, features TEXT);
CREATE TABLE IF NOT EXISTS step_journal (
    task_id TEXT, seq INT, kind TEXT, request_hash TEXT, response TEXT,
    PRIMARY KEY (task_id, seq));
CREATE TABLE IF NOT EXISTS effects (
    effect_key TEXT PRIMARY KEY, task_id TEXT, step INT, action TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS memories (
    memory_key TEXT PRIMARY KEY, task_id TEXT, step INT, subject TEXT,
    attribute TEXT, value TEXT, manifest_ver INT);
"""


def request_hash(request: dict) -> str:
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


# ---------------------------------------------------------------- the world

def make_page(rng: random.Random, source: str) -> dict:
    kind = rng.choices([k for k, _ in KINDS], [w for _, w in KINDS])[0]
    changed = rng.random() < 0.30
    return {"source": source, "kind": kind,
            "lang": "en" if rng.random() < 0.95 else "other",
            "changed": changed,
            "severity": round(rng.betavariate(2, 4), 3) if changed else 0.0,
            "ambiguous": rng.random() < 0.15,
            "price": rng.choice(PRICES) if kind == "pricing" else None,
            "digest": hashlib.sha256(source.encode()).hexdigest()[:16]}


class Web:
    """The fetch tool: deterministic, read-only."""

    def __init__(self, pages: dict[str, dict]):
        self.pages = pages

    def fetch(self, request: dict) -> dict:
        source = request["source"]
        base = source.removesuffix("/archive")
        page = dict(self.pages[base])
        page["source"] = source
        return page


# ---------------------------------------------------------------- the models

class FakeModel:
    """Two versions of one model: the same judgement, seeded noise, an optional regression."""

    def __init__(self, manifest: dict, rng: random.Random, regression: str = "none"):
        self.manifest, self.rng, self.regression = manifest, rng, regression

    def assess(self, request: dict) -> dict:
        page, rng, reg = request["page"], self.rng, self.regression
        if reg == "extra-fetch" and "archive" not in request and rng.random() < 0.03:
            return {"fetch": page["source"] + "/archive"}
        flip = 0.10 if page["ambiguous"] else 0.003
        matters = page["changed"] != (rng.random() < flip)
        if reg == "rare-language" and page["lang"] != "en" and matters and rng.random() < 0.5:
            matters = False
        out = {"matters": matters}
        if matters:
            base = page["severity"] if page["changed"] else rng.uniform(0.05, 0.4)
            shift = 0.03 if reg == "severity-shift" else 0.0
            out["severity"] = round(min(1.0, max(0.0, base + rng.gauss(0, 0.05) + shift)), 3)
            out["route"] = ("#general" if reg == "alert-route" and page["kind"] == "review"
                            else "#pricing-alerts")
            if page["kind"] == "pricing":
                price = page["price"] if rng.random() > 0.01 else rng.choice(PRICES)
                out["price"] = f"${price}" if reg == "price-format" else price
        return out

    def summarize(self, request: dict) -> dict:
        return {"note": " ".join(self.rng.choice(WORDS) for _ in range(12))}


# ---------------------------------------------------------------- journals

class LiveJournal:
    """Algorithm 3.1 on SQLite, without the replay branch (the corpus never crashes)."""

    def __init__(self, db: sqlite3.Connection, task_id: str):
        self.db, self.task_id, self.seq = db, task_id, 0

    def call(self, kind: str, request: dict, fn):
        self.seq += 1
        response = fn(request)
        self.db.execute("INSERT INTO step_journal VALUES (?, ?, ?, ?, ?)",
                        (self.task_id, self.seq, kind, request_hash(request),
                         json.dumps(response)))
        return response


class OffRecord(Exception):
    """The candidate asked a tool a question the recorded run never asked."""


class ShadowJournal:
    """Section 7.6: tools answer from the record, the model is asked live."""

    def __init__(self, recorded_tools: dict[str, dict]):
        self.tools = recorded_tools          # request hash -> recorded response
        self.asked: list[str] = []           # tool requests, in order
        self.model_calls = 0

    def call(self, kind: str, request: dict, fn):
        if kind == "tool":
            h = request_hash(request)
            self.asked.append(h)
            if h not in self.tools:
                raise OffRecord(request)
            return self.tools[h]
        self.model_calls += 1
        return fn(request)


class LiveEffects:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def intend(self, key: str, task_id: str, step: int, action: str, payload: dict) -> None:
        self.db.execute("INSERT INTO effects VALUES (?, ?, ?, ?, ?)",
                        (key, task_id, step, action, json.dumps(payload)))

    def remember(self, key: str, task_id: str, step: int, subject: str,
                 attribute: str, value, manifest_ver: int) -> None:
        self.db.execute("INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (key, task_id, step, subject, attribute, json.dumps(value),
                         manifest_ver))


class CapturedEffects:
    """Shadow runs record what they would have done and do none of it."""

    def __init__(self):
        self.effects: dict[str, tuple[str, dict]] = {}
        self.memories: dict[str, object] = {}

    def intend(self, key, task_id, step, action, payload) -> None:
        self.effects[key] = (action, payload)

    def remember(self, key, task_id, step, subject, attribute, value, manifest_ver) -> None:
        self.memories[key] = value


# ---------------------------------------------------------------- the agent

@dataclass
class ScoutState:
    task_id: str
    sources: list[str]
    manifest_ver: int
    step: int = 0
    seq: int = 0
    verdicts: list[bool] = field(default_factory=list)
    step_seqs: list[list[int]] = field(default_factory=list)   # journal range per step


def run_step(state: ScoutState, journal, effects, model: FakeModel, web: Web) -> dict:
    """One research step. The same code runs live and in a shadow run."""
    m = MANIFESTS[state.manifest_ver]
    source = state.sources[state.step]
    page = journal.call("tool", {"op": "fetch", "source": source}, web.fetch)
    ask = {"op": "assess", "model": m["model"], "prompt": m["prompt"],
           "source": source, "page": page}
    verdict = journal.call("model", ask, model.assess)
    if "fetch" in verdict:                       # the model wants to read more first
        extra = journal.call("tool", {"op": "fetch", "source": verdict["fetch"]}, web.fetch)
        verdict = journal.call("model", {**ask, "archive": extra}, model.assess)
    key = f"{state.task_id}:{{}}:{state.step}"
    if verdict["matters"]:
        journal.call("model", {"op": "summarize", "model": m["model"], "prompt": m["prompt"],
                               "source": source}, model.summarize)
        if verdict["severity"] >= ALERT_AT:
            effects.intend(key.format("alert"), state.task_id, state.step, "alert",
                           {"channel": verdict["route"], "source": source})
        if "price" in verdict:
            effects.remember(key.format("mem"), state.task_id, state.step, source,
                             "price_large_teams", verdict["price"], m["manifest_ver"])
    state.verdicts.append(verdict["matters"])
    return verdict


def record_task(db: sqlite3.Connection, task_id: str, sources: list[str], web: Web,
                rng: random.Random) -> None:
    """Run one task live under manifest v3, checkpointing at every step boundary."""
    state = ScoutState(task_id, sources, manifest_ver=3)
    model = FakeModel(MANIFESTS[3], rng)
    journal = LiveJournal(db, task_id)
    effects = LiveEffects(db)
    while state.step < len(sources):
        first = journal.seq + 1
        run_step(state, journal, effects, model, web)
        state.step_seqs.append([first, journal.seq])
        state.step += 1
        state.seq = journal.seq
        db.execute("INSERT INTO tasks VALUES (?, ?, ?) ON CONFLICT(task_id) DO UPDATE "
                   "SET state = excluded.state", (task_id, 3, json.dumps(asdict(state))))


# ---------------------------------------------------------------- decisions

def decisions_of(matters: bool, severity, effect, memory, tools: list[str]) -> dict:
    """What the agent did at one step, in the terms a shadow run compares."""
    return {"matters": matters,
            "severity": severity,
            "alert": effect is not None,
            "route": effect[1]["channel"] if effect else None,
            "price": memory,
            "tools": tools}


def shadow_step(recorded: dict, step: int, manifest_ver: int, model: FakeModel,
                web: Web) -> dict:
    """Replay one recorded step under a manifest, from the checkpoint before it."""
    state = ScoutState(recorded["task_id"], recorded["sources"], manifest_ver, step=step)
    journal = ShadowJournal(recorded["tools"][step])
    effects = CapturedEffects()
    try:
        verdict = run_step(state, journal, effects, model, web)
    except OffRecord:
        return {"off_record": True, "tools": journal.asked, "calls": journal.model_calls}
    tid = recorded["task_id"]
    d = decisions_of(state.verdicts[-1], verdict.get("severity"),
                     effects.effects.get(f"{tid}:alert:{step}"),
                     effects.memories.get(f"{tid}:mem:{step}"), journal.asked)
    d["calls"] = journal.model_calls
    return d
