"""The three case-study agents of experiment E9, and the checks that score them.

Each agent is a step function: it reads the task's state and the event that woke
it, makes model, tool, and effect calls through the context, and returns what
happens next (Next, Wait, or Done). The same function runs on both runtimes.
Each agent also describes its world: the services its effects go to, how its
fake model answers, and how the people and systems around it behave.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict

from sim import DAY, HOUR, MIN, Done, Next, Wait, lognormal, rng_for


class Study:
    name = ""
    services: dict = {}
    MODEL_OPS: dict = {}

    def __init__(self, sim, scale: float):
        self.sim, self.scale = sim, scale
        self.triggered: set = set()

    def manifest(self, version: int, op: str) -> dict:
        return {"model": f"fake-model-v{version}", "prompt": f"{self.name}-{op}@v{version}"}

    def first(self, d: dict) -> bool:
        """True for the first delivery of a logical effect (people react once)."""
        k = (d["task"], d["logical"])
        if k in self.triggered:
            return False
        self.triggered.add(k)
        return True

    def deliveries(self) -> dict:
        """task -> logical effect -> list of deliveries, across every service."""
        out = defaultdict(lambda: defaultdict(list))
        for svc in self.sim.services.values():
            for d in svc.deliveries:
                out[d["task"]][d["logical"]].append(d)
        return out


# ====================================================================== Scout

class Scout(Study):
    """A week of research, a drafted briefing, a person's approval, then delivery."""

    name = "scout"
    services = {"chat": ("plain", False),    # alerts: no keys, no way to look a post up
                "mail": ("keys", False)}     # approval requests and the briefing
    MODEL_OPS = {"assess": (2400, 120, 2, 5), "summarize": (3000, 350, 4, 9),
                 "draft": (9000, 1500, 20, 40), "revise": (10000, 1500, 20, 40)}
    SOURCES = 10

    def __init__(self, sim, scale):
        super().__init__(sim, scale)
        self.pages: dict = {}
        self.params: dict = {}

    def tasks(self):
        seed = self.sim.seed
        for a in range(int(150 * self.scale)):
            for w in range(4):
                tid = f"scout-{a:03d}-w{w}"
                rng = rng_for(seed, "scout", "task", tid)
                start = w * 7 * DAY + 6 * HOUR + rng.uniform(0, 2 * HOUR)
                times = [start] + [start + i * 78 * HOUR / 9 + rng.uniform(0, HOUR)
                                   for i in range(1, self.SOURCES)]
                sources = []
                for i in range(self.SOURCES):
                    src = f"{tid}/s{i}"
                    kind = rng.choices(["pricing", "changelog", "blog", "review"],
                                       [40, 25, 20, 15])[0]
                    changed = rng.random() < 0.30
                    self.pages[src] = {
                        "kind": kind, "changed": changed,
                        "severity": round(rng.betavariate(2, 4), 3) if changed else 0.0,
                        "ambiguous": rng.random() < 0.15,
                        "price": rng.choice([9, 12, 15, 18, 24, 29, 39, 49])
                        if kind == "pricing" else None}
                    sources.append(src)
                p = {"sources": sources, "times": times,
                     "draft_at": w * 7 * DAY + 3 * DAY + 16 * HOUR + rng.uniform(0, 30 * MIN),
                     "final_deadline": (w + 1) * 7 * DAY + 8 * HOUR,
                     "due": (w + 1) * 7 * DAY + 9 * HOUR}
                self.params[tid] = p
                yield tid, start, {"phase": "research", "i": 0, "findings": [], "round": 0,
                                   "escalated": False, "p": p}

    # -- the agent
    def step(self, ctx, st):
        p, phase = st["p"], st["phase"]
        if phase == "research":
            i = st["i"]
            src = p["sources"][i]
            page = ctx.tool("fetch", source=src)
            v = ctx.model("assess", source=src, digest=page["digest"])
            rec = {"i": i, "matters": v["matters"]}
            if v["matters"]:
                ctx.model("summarize", source=src, digest=page["digest"])
                if v["severity"] >= 0.5:
                    ctx.effect(f"alert:{i}", "chat", {"source": src})
                    rec["alert"] = True
                if v.get("price") is not None:
                    ctx.remember(src, "price", v["price"])
                    rec["price"] = v["price"]
            st["findings"].append(rec)
            st["i"] = i + 1
            if st["i"] < len(p["sources"]):
                return Wait([], p["times"][st["i"]])
            st["phase"] = "draft"
            return Wait([], p["draft_at"])
        if phase == "draft":
            ctx.model("draft", findings=sum(1 for f in st["findings"] if f["matters"]))
            return self.ask_for_approval(ctx, st)
        if phase == "await":
            ev, r = ctx.event, st["round"]
            if ev.get("timeout"):
                if not st["escalated"]:
                    ctx.effect(f"approval:{r}:escalate", "mail")
                    st["escalated"] = True
                    return Wait([f"approval:{ctx.task}:{r}"], p["final_deadline"])
                return Done("unapproved")
            answer = ev["body"]["answer"]
            if answer == "approve" or (answer == "revise" and r >= 2):
                ctx.effect("briefing", "mail")
                return Done("delivered")
            if answer == "reject":
                return Done("rejected")
            ctx.model("revise", round=r)
            st["round"], st["escalated"] = r + 1, False
            return self.ask_for_approval(ctx, st)
        raise ValueError(phase)

    def ask_for_approval(self, ctx, st):
        r = st["round"]
        sent = ctx.effect(f"approval:{r}:request", "mail")
        st["phase"] = "await"
        return Wait([f"approval:{ctx.task}:{r}"],
                    min(sent["at"] + 20 * HOUR, st["p"]["final_deadline"]))

    # -- the world
    def tool(self, request):
        return {"source": request["source"],
                "digest": hashlib.sha256(request["source"].encode()).hexdigest()[:16]}

    def answer(self, request, rng):
        op = request["op"]
        if op == "assess":
            page = self.pages[request["source"]]
            flip = 0.10 if page["ambiguous"] else 0.003
            matters = page["changed"] != (rng.random() < flip)
            out = {"matters": matters, "severity": 0.0}
            if matters:
                base = page["severity"] if page["changed"] else rng.uniform(0.05, 0.4)
                out["severity"] = round(min(1.0, max(0.0, base + rng.gauss(0, 0.05))), 3)
                if page["kind"] == "pricing":
                    out["price"] = page["price"] if rng.random() > 0.01 else rng.choice(
                        [9, 12, 15, 18, 24, 29, 39, 49])
            return out
        return {"text": f"{op} {rng.random():.6f}"}

    def on_delivery(self, svc, d):
        if svc.name != "mail" or not self.first(d):
            return
        task, logical = d["task"], d["logical"]
        parts = logical.split(":")
        if parts[0] != "approval":
            return
        r, kind = int(parts[1]), parts[2]
        who = "reviewer" if kind == "request" else "backup"
        rng = rng_for(self.sim.seed, "scout", who, task, r)
        silent = 0.08 if who == "reviewer" else 0.02
        if rng.random() < silent:
            return
        delay = lognormal(rng, 3 * HOUR if who == "reviewer" else 2 * HOUR, 1.0)
        x = rng.random()
        if r == 0:
            answer = "approve" if x < 0.75 else "revise" if x < 0.97 else "reject"
        else:
            answer = "approve" if x < 0.95 else "revise" if x < 0.98 else "reject"
        self.sim.emit(d["t"] + delay, f"approval:{task}:{r}",
                      {"task": task, "answer": answer, "msg": who}, "ui")

    # -- the checks
    def check(self, final, memories):
        dl = self.deliveries()
        mem = defaultdict(list)
        for task, subject, attribute, value in memories:
            mem[(task, subject)].append(value)
        out = {}
        for tid, (status, st) in final.items():
            p, f = self.params[tid], Counter()
            got = dl[tid]
            findings = {r["i"]: r for r in st.get("findings", [])}
            for i in range(self.SOURCES):
                n = len(got.get(f"alert:{i}", []))
                if findings.get(i, {}).get("alert"):
                    f["duplicate_actions"] += max(0, n - 1)
                    f["missing_actions"] += n == 0
                else:
                    f["unrecorded_actions"] += n
            for logical, ds in got.items():
                if logical.startswith("approval:"):
                    f["duplicate_actions"] += len(ds) - 1
            nb = len(got.get("briefing", []))
            if st.get("_outcome") == "delivered":
                f["duplicate_actions"] += max(0, nb - 1)
                f["missing_actions"] += nb == 0
            else:
                f["unrecorded_actions"] += nb
            expected = {p["sources"][r["i"]]: r["price"] for r in findings.values()
                        if "price" in r}
            for src in p["sources"]:
                rows = mem.get((tid, src), [])
                f["memories"] += len(rows)
                if src not in expected:
                    f["bad_memories"] += len(rows)
                else:
                    f["bad_memories"] += max(0, len(rows) - 1)
                    f["bad_memories"] += sum(1 for v in rows[:1] if v != str(expected[src]))
            f["completed"] = status == "completed"
            f["failed"] = status == "failed"
            f["late"] = f["completed"] and st.get("_done_at", 0) > p["due"]
            f["outcome_" + str(st.get("_outcome", status))] += 1
            out[tid] = f
        return out


# ====================================================================== IT onboarding

CORE_APPS = ["directory", "email"]
SAAS = ["crm", "wiki", "design", "payroll-view", "ticketing"]


def service_for(app: str) -> str:
    return "directory" if app in CORE_APPS else "legacy" if app == "erp" else "scim"


class Onboarding(Study):
    """Accounts, a laptop, and a first week for each new hire; or undo it all."""

    name = "onboarding"
    services = {"mail": ("keys", False),         # approval requests, the welcome email
                "directory": ("natural", True),   # directory and email accounts
                "scim": ("natural", True),        # SaaS apps, provisioned by external id
                "legacy": ("plain", True),        # an old ERP: no keys, but searchable
                "procurement": ("plain", True),   # laptop orders: no keys, searchable by reference
                "helpdesk": ("plain", True),      # tickets: searchable by external id
                "chat": ("plain", False)}         # the check-in message
    MODEL_OPS = {"plan": (1500, 250, 3, 6), "compose": (2000, 400, 4, 8)}

    def __init__(self, sim, scale):
        super().__init__(sim, scale)
        self.hires: dict = {}
        self.ship_emitted: dict = {}

    def tasks(self):
        seed = self.sim.seed
        for i in range(int(300 * self.scale)):
            tid = f"hire-{i:04d}"
            rng = rng_for(seed, "onboarding", "hire", tid)
            day = rng.randrange(0, 28)
            accepted = day * DAY + rng.uniform(9 * HOUR, 17 * HOUR)
            start = (day + rng.randint(5, 14)) * DAY + 8 * HOUR
            apps = CORE_APPS + rng.sample(SAAS, rng.randint(1, 3))
            if rng.random() < 0.30:
                apps.append("erp")
            h = {"accepted": accepted, "start": start, "apps": apps,
                 "borderline": rng.random() < 0.20,
                 "cancel_at": None}
            if rng.random() < 0.05 and start - DAY > accepted + DAY:
                h["cancel_at"] = rng.uniform(accepted + DAY, start - DAY)
                self.sim.emit(h["cancel_at"], f"cancel:{tid}", {"task": tid, "msg": "hr"}, "hr")
            self.hires[tid] = h
            p = {"start": start, "role": tid}
            yield tid, accepted, {"phase": "plan", "p": p, "prov": [], "deprov": [],
                                  "ordered": False, "escalated": False}

    # -- the agent
    def step(self, ctx, st):
        p, phase, tid = st["p"], st["phase"], ctx.task
        cancel = f"cancel:{tid}"
        ev = ctx.event or {}
        if ev.get("key") == cancel or (phase in ("order", "core", "licenses")
                                       and ctx.peek(cancel)):
            st["phase"] = "compensate"
            return Next()
        if phase == "plan":
            st["apps"] = ctx.model("plan", role=p["role"])["apps"]
            sent = ctx.effect("mgr:request", "mail")
            st["phase"] = "mgr"
            return Wait([f"mgr:{tid}", cancel], sent["at"] + 48 * HOUR)
        if phase == "mgr":
            if ev.get("timeout"):
                if not st["escalated"]:
                    sent = ctx.effect("mgr:escalate", "mail")
                    st["escalated"] = True
                    return Wait([f"mgr:{tid}", cancel], sent["at"] + 24 * HOUR)
                return Done("not-approved")
            if ev["body"]["answer"] == "deny":
                return Done("denied")
            st["phase"] = "order"
            return Next()
        if phase == "order":
            ctx.effect("laptop", "procurement", {"hire": tid})
            st["ordered"], st["phase"] = True, "core"
            return Next()
        if phase in ("core", "licenses"):
            todo = [a for a in st["apps"] if a not in st["prov"]
                    and (a in CORE_APPS) == (phase == "core")]
            if todo:
                app = todo[0]
                ctx.effect(f"account:{app}", service_for(app), {"app": app}, natural=(tid, app))
                st["prov"].append(app)
                return Next()
            if phase == "core":
                st["phase"] = "licenses"
                return Wait([cancel], p["start"] - 3 * DAY + HOUR)
            st["phase"] = "ship"
            if ctx.peek(f"shipped:{tid}"):   # the notice may have come while we slept
                st["phase"] = "day1"
                return Wait([cancel], p["start"])
            return Wait([f"shipped:{tid}", cancel], p["start"] - DAY + 4 * HOUR)
        if phase == "ship":
            if ev.get("timeout"):
                ctx.effect("ticket:laptop-late", "helpdesk")
                st["late_ticket"] = True
            st["phase"] = "day1"
            return Wait([cancel], p["start"])
        if phase == "day1":
            ctx.model("compose", kind="welcome")
            ctx.effect("welcome", "mail")
            ctx.effect("ticket:day1", "helpdesk")
            st["phase"] = "checkin"
            return Wait([], p["start"] + 3 * DAY + 2 * HOUR)
        if phase == "checkin":
            ctx.model("compose", kind="checkin")
            ctx.effect("checkin", "chat")
            return Done("onboarded")
        if phase == "compensate":
            for app in st["prov"]:
                if app not in st["deprov"]:
                    ctx.effect(f"deprov:{app}", service_for(app), {"app": app, "off": True},
                               natural=(tid, app, "off"))
                    st["deprov"].append(app)
                    return Next()
            if st["ordered"] and not st.get("order_cancelled"):
                ctx.effect("laptop:cancel", "procurement", {"hire": tid})
                st["order_cancelled"] = True
            return Done("cancelled")
        raise ValueError(phase)

    # -- the world
    def tool(self, request):
        return {}

    def answer(self, request, rng):
        if request["op"] == "plan":
            h = self.hires[request["role"]]
            apps = list(h["apps"])
            if h["borderline"] and rng.random() < 0.5:
                apps.append("analytics")
            return {"apps": apps}
        return {"text": f"{request['kind']} {rng.random():.6f}"}

    def on_delivery(self, svc, d):
        task, logical, seed = d["task"], d["logical"], self.sim.seed
        if logical in ("mgr:request", "mgr:escalate") and self.first(d):
            who = "manager" if logical == "mgr:request" else "it-lead"
            rng = rng_for(seed, "onboarding", who, task)
            if rng.random() < (0.10 if who == "manager" else 0.02):
                return
            delay = lognormal(rng, 6 * HOUR if who == "manager" else 3 * HOUR, 1.0)
            answer = "deny" if rng.random() < 0.03 else "approve"
            self.sim.emit(d["t"] + delay, f"mgr:{task}", {"task": task, "answer": answer,
                                                          "msg": who}, "ui")
        if svc.name == "procurement" and logical == "laptop":
            rng = rng_for(seed, "onboarding", "vendor", task, d["id"])
            ship = d["t"] + rng.uniform(1 * DAY, 4 * DAY)
            self.sim.at(ship, self.ship, task, d)
        if svc.name == "procurement" and logical == "laptop:cancel":
            active = [o for o in svc.deliveries if o["task"] == task
                      and o["logical"] == "laptop" and o["active"]]
            if active:
                active[-1]["active"] = False
        if logical.startswith("deprov:"):
            app = logical.split(":", 1)[1]
            accounts = [a for a in svc.deliveries if a["task"] == task
                        and a["logical"] == f"account:{app}" and a["active"]]
            if accounts:
                accounts[-1]["active"] = False

    def ship(self, task, order):
        if order["active"]:
            self.ship_emitted.setdefault(task, self.sim.now)
            self.sim.emit(self.sim.now, f"shipped:{task}",
                          {"task": task, "msg": f"order-{order['id']}"}, "vendor")

    # -- the checks
    def check(self, final, memories):
        dl = self.deliveries()
        out = {}
        for tid, (status, st) in final.items():
            h, f, got = self.hires[tid], Counter(), dl[tid]
            outcome = st.get("_outcome", status)
            f["completed"] = status == "completed"
            f["failed"] = status == "failed"
            f["outcome_" + str(outcome)] += 1
            active = Counter()
            for logical, ds in got.items():
                if logical.startswith("account:"):
                    active[logical.split(":", 1)[1]] += sum(1 for d in ds if d["active"])
            laptops = sum(1 for d in got.get("laptop", []) if d["active"])
            for logical in ("mgr:request", "mgr:escalate", "welcome", "ticket:day1", "checkin",
                            "ticket:laptop-late", "laptop:cancel"):
                f["duplicate_actions"] += max(0, len(got.get(logical, [])) - 1)
            if h["cancel_at"] is not None:
                f["expected_cancel"] = 1
                f["wrong_outcome"] += outcome not in ("cancelled", "denied", "not-approved")
                f["access_left_open"] += sum(active.values())
                f["duplicate_actions"] += max(0, len(got.get("laptop", [])) - 1)
                f["laptop_not_cancelled"] += laptops
                f["unrecorded_actions"] += sum(1 for d in got.get("welcome", [])
                                               if d["t"] > h["cancel_at"])
            elif outcome == "onboarded":
                plan = st.get("apps", [])
                for app in plan:
                    f["duplicate_actions"] += max(0, active[app] - 1)
                    f["missing_actions"] += active[app] == 0
                f["unrecorded_actions"] += sum(n for app, n in active.items() if app not in plan)
                f["duplicate_actions"] += max(0, laptops - 1)
                f["missing_actions"] += laptops == 0
                for logical in ("welcome", "ticket:day1", "checkin"):
                    f["missing_actions"] += len(got.get(logical, [])) == 0
                f["early_welcome"] += sum(1 for d in got.get("welcome", []) if d["t"] < h["start"])
                shipped = self.ship_emitted.get(tid)
                if got.get("ticket:laptop-late") and shipped is not None \
                        and shipped < h["start"] - DAY + 4 * HOUR:
                    f["false_escalation"] += 1
                f["late"] = st.get("_done_at", 0) > h["start"] + 4 * DAY
            elif outcome in ("denied", "not-approved"):
                f["access_left_open"] += sum(active.values())
                f["laptop_not_cancelled"] += laptops
            out[tid] = f
        return out


# ====================================================================== Customer follow-up

class FollowUp(Study):
    """A follow-up email after a closed ticket, up to two reminders' worth of waiting,
    and whatever the customer's reply calls for."""

    name = "followup"
    services = {"esp": ("plain", True),          # customer email: searchable by message id
                "crm": ("natural", True),        # upserts by ticket and field
                "crm-tasks": ("plain", True)}    # tasks for the account owner
    MODEL_OPS = {"compose": (2000, 400, 4, 8), "classify": (1200, 60, 1, 3)}

    def __init__(self, sim, scale):
        super().__init__(sim, scale)
        self.customers: dict = {}
        self.reply_at: dict = {}

    def tasks(self):
        seed = self.sim.seed
        for i in range(int(2000 * self.scale)):
            tid = f"ticket-{i:05d}"
            rng = rng_for(seed, "followup", "ticket", tid)
            closed = rng.randrange(0, 28) * DAY + rng.uniform(9 * HOUR, 17 * HOUR)
            x = rng.random()
            offset = (min(lognormal(rng, 10 * HOUR, 1.0), 3 * DAY - HOUR) if x < 0.55
                      else rng.uniform(3 * DAY + HOUR, 7 * DAY - HOUR) if x < 0.70 else None)
            y = rng.random()
            kind = ("positive" if y < 0.60 else "neutral" if y < 0.80
                    else "negative" if y < 0.95 else "unsubscribe")
            self.customers[tid] = {"offset": offset, "kind": kind,
                                   "borderline": kind in ("neutral", "negative")
                                   and rng.random() < 0.15,
                                   "auto1": rng.random() < 0.10, "auto2": rng.random() < 0.10,
                                   "closed": closed}
            yield tid, closed, {"phase": "first", "p": {"customer": f"cust-{i:05d}"}}

    # -- the agent
    def step(self, ctx, st):
        tid, phase = ctx.task, st["phase"]
        reply = f"reply:{tid}"
        if phase == "first":
            ctx.model("compose", kind="followup")
            sent = ctx.effect("email:first", "esp")
            ctx.effect("crm:sent", "crm", {"sent": True}, natural=(tid, "sent"))
            st["first_at"], st["phase"] = sent["at"], "wait1"
            return Wait([reply], sent["at"] + 3 * DAY)
        if phase in ("wait1", "wait2"):
            ev = ctx.event
            if ev.get("timeout"):
                if phase == "wait1":
                    ctx.model("compose", kind="reminder")
                    ctx.effect("email:reminder", "esp")
                    st["phase"] = "wait2"
                    return Wait([reply], st["first_at"] + 7 * DAY)
                ctx.effect("crm:outcome", "crm", {"outcome": "no-response"},
                           natural=(tid, "outcome"))
                return Done("no-response")
            body = ev["body"]
            if body.get("auto"):
                deadline = st["first_at"] + (3 if phase == "wait1" else 7) * DAY
                return Wait([reply], deadline)
            label = ctx.model("classify", message=body["msg"], ticket=tid)["label"]
            if label == "unsubscribe":
                ctx.effect("crm:unsubscribe", "crm", {"unsubscribed": True},
                           natural=(tid, "unsubscribe"))
                return Done("unsubscribed")
            ctx.remember(st["p"]["customer"], "sentiment", label)
            ctx.effect("crm:outcome", "crm", {"outcome": label}, natural=(tid, "outcome"))
            if label == "negative":
                ctx.effect("owner-task", "crm-tasks", {"reason": "negative reply"})
            st["label"] = label
            return Done(label)
        raise ValueError(phase)

    # -- the world
    def tool(self, request):
        return {}

    def answer(self, request, rng):
        if request["op"] == "classify":
            c = self.customers[request["ticket"]]
            label = c["kind"]
            if c["borderline"] and rng.random() < 0.3:
                label = "negative" if label == "neutral" else "neutral"
            return {"label": label}
        return {"text": f"{request['kind']} {rng.random():.6f}"}

    def on_delivery(self, svc, d):
        if svc.name != "esp" or not self.first(d):
            return
        task, c = d["task"], self.customers[d["task"]]
        rng = rng_for(self.sim.seed, "followup", "customer", task, d["logical"])
        if d["logical"] == "email:first":
            if c["auto1"]:
                self.sim.emit(d["t"] + rng.uniform(10, 60), f"reply:{task}",
                              {"task": task, "auto": True, "msg": "auto1"}, "mail")
            if c["offset"] is not None:
                t = d["t"] + c["offset"]
                self.reply_at[task] = t
                self.sim.emit(t, f"reply:{task}", {"task": task, "auto": False,
                                                   "msg": "reply"}, "mail")
        elif d["logical"] == "email:reminder" and c["auto2"]:
            self.sim.emit(d["t"] + rng.uniform(10, 60), f"reply:{task}",
                          {"task": task, "auto": True, "msg": "auto2"}, "mail")

    # -- the checks
    def check(self, final, memories):
        dl = self.deliveries()
        mem = defaultdict(list)
        for task, subject, attribute, value in memories:
            mem[task].append(value)
        out = {}
        for tid, (status, st) in final.items():
            c, f, got = self.customers[tid], Counter(), dl[tid]
            outcome = st.get("_outcome", status)
            f["completed"] = status == "completed"
            f["failed"] = status == "failed"
            f["outcome_" + str(outcome)] += 1
            for logical in ("email:first", "email:reminder"):
                f["duplicate_actions"] += max(0, len(got.get(logical, [])) - 1)
            f["missing_actions"] += len(got.get("email:first", [])) == 0
            replied = self.reply_at.get(tid)
            if replied is not None:
                late = [d for d in got.get("email:reminder", []) if d["t"] > replied + 5 * MIN]
                if c["kind"] == "unsubscribe":
                    f["email_after_unsubscribe"] += len(late)
                else:
                    f["reminder_after_reply"] += len(late)
            crm = got.get("crm:outcome", [])
            final_label = st.get("label")
            if final_label is not None and crm and crm[0]["payload"].get("outcome") != final_label:
                f["record_disagrees"] += 1
            tasks_made = len(got.get("owner-task", []))
            if final_label == "negative":
                f["duplicate_actions"] += max(0, tasks_made - 1)
                f["missing_actions"] += tasks_made == 0
            else:
                f["unrecorded_actions"] += tasks_made
            rows = mem.get(tid, [])
            f["memories"] += len(rows)
            if final_label is None:
                f["bad_memories"] += len(rows)
            else:
                f["bad_memories"] += max(0, len(rows) - 1)
                f["bad_memories"] += sum(1 for v in rows[:1] if v != f'"{final_label}"')
            due = (st.get("first_at") or c["closed"]) + 8 * DAY
            f["late"] = f["completed"] and st.get("_done_at", 0) > due
            out[tid] = f
        return out


STUDIES = {"scout": Scout, "onboarding": Onboarding, "followup": FollowUp}
