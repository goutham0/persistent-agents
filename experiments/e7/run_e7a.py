"""Experiment E7, part A: what does a shadow run catch?

A corpus of finished Scout tasks is recorded under manifest v3. A candidate
manifest v4 carries one planted regression (or none). A shadow run samples n
finished tasks, replays every step under the candidate with tools answered from
the record (section 7.6), and compares what the candidate would have done with
what the recorded run did. Six ways of deciding whether the candidate is worse
are compared on the same replays:

  any-change      flag if any decision differs anywhere
  threshold-5%    flag if more than 5% of steps differ in any decision
  threshold-10%   the same with 10%
  vs-A/A-decisions  the vs-A/A test below without the severity score
  vs-A/A          replay the same steps under v3 again (an A/A run) and flag a
                  decision (matters, alert, price) only if the candidate
                  differs from the record significantly more often than v3 does
                  (one-sided Fisher exact test), or the severity score if the
                  candidate's scores move away from the record's by a different
                  amount on average than v3's do (two-sided Welch test);
                  Bonferroni over the four tests.
                  Contract fields (alert route, type of the remembered price,
                  tool requests) flag on any change.
  vs-A/A-slices   the same, with each decision and score also tested within slices
                  of the traffic (each page kind, each language)

Run:
    py run_e7a.py            # as reported
    py run_e7a.py --quick    # small corpus, few trials
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import random
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import shadow_scout as sc  # noqa: E402

DECISIONS = ("matters", "alert", "price")
SCORES = ("severity",)
CONTRACT = ("route", "price_type", "tools")
FIELDS = DECISIONS + CONTRACT
SLICES = ("all", "kind=pricing", "kind=changelog", "kind=blog", "kind=review",
          "lang=en", "lang=other")
ALPHA = 0.01
DETECTORS = ("any-change", "threshold-5%", "threshold-10%", "vs-A/A-decisions", "vs-A/A",
             "vs-A/A-slices")

CORPUS: list[dict] = []
WEB: sc.Web | None = None


# ---------------------------------------------------------------- corpus

def build_corpus(path: Path, tasks: int, seed: int) -> None:
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path, isolation_level=None)
    db.executescript(sc.SCHEMA)
    rng = random.Random(f"corpus-{seed}")
    pages = {}
    db.execute("BEGIN")
    for t in range(tasks):
        sources = [f"site-{t}-{s}.example/pricing" for s in range(sc.STEPS)]
        for src in sources:
            pages[src] = sc.make_page(rng, src)
            db.execute("INSERT INTO pages VALUES (?, ?)", (src, json.dumps(pages[src])))
        sc.record_task(db, f"task-{t}", sources, sc.Web(pages), rng)
    db.execute("COMMIT")
    db.close()


def load_corpus(path: Path) -> tuple[list[dict], sc.Web]:
    """Read every finished task back, as a shadow run would find it."""
    db = sqlite3.connect(path)
    pages = {s: json.loads(f) for s, f in db.execute("SELECT source, features FROM pages")}
    journal: dict[str, dict[int, tuple]] = {}
    for tid, seq, kind, h, resp in db.execute("SELECT * FROM step_journal"):
        journal.setdefault(tid, {})[seq] = (kind, h, json.loads(resp))
    effects = {k: (a, json.loads(p)) for k, _, _, a, p in db.execute("SELECT * FROM effects")}
    memories = {k: json.loads(v) for k, _, _, _, _, v, _ in db.execute("SELECT * FROM memories")}
    corpus = []
    for tid, _, raw in db.execute("SELECT * FROM tasks ORDER BY rowid"):
        state = json.loads(raw)
        rows = journal[tid]
        task = {"task_id": tid, "sources": state["sources"], "tools": [], "record": [],
                "slices": []}
        for step, (first, last) in enumerate(state["step_seqs"]):
            in_step = [rows[q] for q in range(first, last + 1)]
            tools = {h: resp for kind, h, resp in in_step if kind == "tool"}
            task["tools"].append(tools)
            assessed = [resp for kind, _, resp in in_step
                        if kind == "model" and "matters" in resp]
            task["record"].append(sc.decisions_of(
                state["verdicts"][step], assessed[-1].get("severity"),
                effects.get(f"{tid}:alert:{step}"),
                memories.get(f"{tid}:mem:{step}"),
                [h for kind, h, _ in in_step if kind == "tool"]))
            page = pages[state["sources"][step]]
            task["slices"].append(("all", f"kind={page['kind']}", f"lang={page['lang']}"))
        corpus.append(task)
    db.close()
    return corpus, sc.Web(pages)


def init_worker(path: str) -> None:
    global CORPUS, WEB
    CORPUS, WEB = load_corpus(Path(path))


# ---------------------------------------------------------------- comparing

def compare(rec: dict, rep: dict) -> dict:
    """Which fields differ at one step. A field is compared only where it exists in both.

    Decision fields map to True or False; a score maps to the candidate's score
    minus the recorded one.
    """
    if rep.get("off_record"):
        return {"tools": True}
    out = {"matters": rec["matters"] != rep["matters"],
           "tools": rec["tools"] != rep["tools"]}
    if rec["matters"] and rep["matters"]:
        out["severity"] = rep["severity"] - rec["severity"]
        out["alert"] = rec["alert"] != rep["alert"]
        if rec["price"] is not None and rep["price"] is not None:
            out["price"] = rec["price"] != rep["price"]
            out["price_type"] = type(rec["price"]) is not type(rep["price"])
    if rec["alert"] and rep["alert"]:
        out["route"] = rec["route"] != rep["route"]
    return out


def tally(sample: list[dict], replays: list[list[dict]]) -> dict:
    """Counts per (field, slice): steps compared and steps that differ."""
    counts: dict[tuple[str, str], list[int]] = {}
    scores: dict[tuple[str, str], list[float]] = {}
    any_diff = steps = calls = 0
    for task, rep_steps in zip(sample, replays):
        for step, rep in enumerate(rep_steps):
            diff = compare(task["record"][step], rep)
            steps += 1
            calls += rep.get("calls", 0)
            any_diff += any(d for f, d in diff.items() if f not in SCORES)
            for f, d in diff.items():
                for sl in task["slices"][step]:
                    if f in SCORES:
                        c = scores.setdefault((f, sl), [0, 0.0, 0.0])
                        c[0] += 1
                        c[1] += d
                        c[2] += d * d
                    else:
                        c = counts.setdefault((f, sl), [0, 0])
                        c[0] += 1
                        c[1] += d
    return {"counts": counts, "scores": scores, "any_diff": any_diff, "steps": steps,
            "calls": calls}


def log_comb(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_greater(k1: int, n1: int, k2: int, n2: int) -> float:
    """One-sided Fisher exact test: is the rate k1/n1 greater than k2/n2?"""
    total, hits = n1 + n2, k1 + k2
    if n1 == 0 or n2 == 0 or hits == 0:
        return 1.0
    denom = log_comb(total, n1)
    p = 0.0
    for x in range(k1, min(hits, n1) + 1):
        if hits - x > n2:
            continue
        p += math.exp(log_comb(hits, x) + log_comb(total - hits, n1 - x) - denom)
    return min(1.0, p)


def mean_shift_p(a: list[float], b: list[float]) -> float:
    """Two-sided test that two sets of score differences have the same mean (Welch, normal approx.)."""
    (n1, s1, q1), (n2, s2, q2) = a, b
    if n1 < 2 or n2 < 2:
        return 1.0
    m1, m2 = s1 / n1, s2 / n2
    v1 = max(0.0, (q1 - n1 * m1 * m1) / (n1 - 1))
    v2 = max(0.0, (q2 - n2 * m2 * m2) / (n2 - 1))
    se = math.sqrt(v1 / n1 + v2 / n2)
    if se == 0:
        return 1.0 if m1 == m2 else 0.0
    return math.erfc(abs(m1 - m2) / se / math.sqrt(2))


def worse(cand: dict, aa: dict, slices: tuple, alpha: float = ALPHA) -> str | None:
    """Algorithm 7.2: why the candidate is worse than the current version, or None.

    cand and aa map (field, slice) to tallies over the sampled steps:
    (compared, differ) for decisions and contract fields,
    (count, sum, sum of squares) of the differences for scores.
    """
    for f in CONTRACT:
        if cand.get((f, "all"), (0, 0))[1] > 0:
            return f
    tests = (len(DECISIONS) + len(SCORES)) * len(slices)
    for s in slices:
        for f in DECISIONS:
            n1, k1 = cand.get((f, s), (0, 0))
            n2, k2 = aa.get((f, s), (0, 0))
            if fisher_greater(k1, n1, k2, n2) < alpha / tests:
                return f"{f}@{s}"
        for f in SCORES:
            p = mean_shift_p(cand.get((f, s), (0, 0.0, 0.0)),
                             aa.get((f, s), (0, 0.0, 0.0)))
            if p < alpha / tests:
                return f"{f}@{s}"
    return None


def detect(cand: dict, aa: dict) -> dict[str, str | None]:
    """For each detector, the reason it flags the candidate, or None."""
    out: dict[str, str | None] = {}
    out["any-change"] = "any" if cand["any_diff"] > 0 else None
    out["threshold-5%"] = "rate" if cand["any_diff"] > 0.05 * cand["steps"] else None
    out["threshold-10%"] = "rate" if cand["any_diff"] > 0.10 * cand["steps"] else None
    c = {**cand["counts"], **cand["scores"]}
    a = {**aa["counts"], **aa["scores"]}
    out["vs-A/A-decisions"] = worse(cand["counts"], aa["counts"], ("all",))
    out["vs-A/A"] = worse(c, a, ("all",))
    out["vs-A/A-slices"] = worse(c, a, SLICES)
    return out


# ---------------------------------------------------------------- trials

def run_trial(job: tuple[int, int, int]) -> dict:
    n, trial, seed = job
    rng = random.Random(f"sample-{seed}-{n}-{trial}")
    sample = rng.sample(CORPUS, n)

    def replay(manifest_ver: int, regression: str, label: str) -> dict:
        model = sc.FakeModel(sc.MANIFESTS[manifest_ver],
                             random.Random(f"{label}-{seed}-{n}-{trial}"), regression)
        reps = [[sc.shadow_step(t, s, manifest_ver, model, WEB) for s in range(sc.STEPS)]
                for t in sample]
        return tally(sample, reps)

    aa = replay(3, "none", "aa")
    result = {"n": n, "trial": trial,
              "aa_rates": {f"{f}": aa["counts"].get((f, "all"), [0, 0]) for f in FIELDS},
              "aa_contract_changes": sum(aa["counts"].get((f, "all"), [0, 0])[1]
                                         for f in CONTRACT),
              "aa_any_diff": [aa["any_diff"], aa["steps"]], "aa_calls": aa["calls"],
              "aa_severity": aa["scores"].get(("severity", "all"), [0, 0.0, 0.0]),
              "scenarios": {}}
    for reg in sc.REGRESSIONS:
        cand = replay(4, reg, "cand")
        result["scenarios"][reg] = {"flags": detect(cand, aa), "calls": cand["calls"],
                                    "any_diff": [cand["any_diff"], cand["steps"]],
                                    "severity": cand["scores"].get(("severity", "all"),
                                                                   [0, 0.0, 0.0])}
    return result


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (round(100 * (centre - half), 1), round(100 * (centre + half), 1))


def summarize(results: list[dict], sizes: list[int]) -> dict:
    summary: dict = {"detection_percent": {}, "flag_reasons": {}}
    for det in DETECTORS:
        summary["detection_percent"][det] = {}
        for reg in sc.REGRESSIONS:
            row = {}
            for n in sizes:
                rs = [r for r in results if r["n"] == n]
                k = sum(r["scenarios"][reg]["flags"][det] is not None for r in rs)
                row[str(n)] = {"percent": round(100 * k / len(rs), 1),
                               "ci95": wilson(k, len(rs))}
            summary["detection_percent"][det][reg] = row
    for det in ("vs-A/A-decisions", "vs-A/A", "vs-A/A-slices"):
        summary["flag_reasons"][det] = {}
        for reg in sc.REGRESSIONS:
            reasons: dict[str, int] = {}
            for r in results:
                why = r["scenarios"][reg]["flags"][det]
                if why:
                    reasons[why] = reasons.get(why, 0) + 1
            summary["flag_reasons"][det][reg] = dict(sorted(reasons.items(),
                                                            key=lambda kv: -kv[1])[:6])
    big = [r for r in results if r["n"] == max(sizes)]
    noise = {}
    for f in FIELDS:
        n_cmp = sum(r["aa_rates"][f][0] for r in big)
        k = sum(r["aa_rates"][f][1] for r in big)
        noise[f] = {"compared": n_cmp, "differ": k,
                    "percent": round(100 * k / n_cmp, 3) if n_cmp else None}
    any_k = sum(r["aa_any_diff"][0] for r in big)
    any_n = sum(r["aa_any_diff"][1] for r in big)
    noise["any decision"] = {"compared": any_n, "differ": any_k,
                             "percent": round(100 * any_k / any_n, 3)}
    summary["aa_noise_at_largest_n"] = noise
    summary["aa_contract_changes_total"] = sum(r["aa_contract_changes"] for r in results)
    cand_any = {}
    for reg in sc.REGRESSIONS:
        k = sum(r["scenarios"][reg]["any_diff"][0] for r in big)
        m = sum(r["scenarios"][reg]["any_diff"][1] for r in big)
        cand_any[reg] = round(100 * k / m, 3)
    summary["candidate_any_decision_differs_percent_at_largest_n"] = cand_any

    def score_stats(rows: list[list[float]]) -> dict:
        n = sum(r[0] for r in rows)
        s = sum(r[1] for r in rows)
        q = sum(r[2] for r in rows)
        mean = s / n
        return {"pairs": n, "mean_difference": round(mean, 4),
                "sd_difference": round(math.sqrt(q / n - mean * mean), 4)}

    summary["severity_difference_at_largest_n"] = {
        "aa": score_stats([r["aa_severity"] for r in big]),
        **{reg: score_stats([r["scenarios"][reg]["severity"] for r in big])
           for reg in sc.REGRESSIONS}}
    summary["model_calls_per_task"] = {
        "aa": round(sum(r["aa_calls"] for r in results)
                    / sum(r["n"] for r in results), 2),
        "candidate": round(sum(r["scenarios"]["none"]["calls"] for r in results)
                           / sum(r["n"] for r in results), 2)}
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--corpus", type=int, default=3000)
    parser.add_argument("--sizes", type=int, nargs="+", default=[25, 50, 100, 200, 400, 800, 1600])
    parser.add_argument("--trials", type=int, default=300)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    args = parser.parse_args()
    if args.quick:
        args.corpus, args.sizes, args.trials = 300, [25, 100], 10

    clock = time.perf_counter()
    work = HERE / ".work"
    work.mkdir(exist_ok=True)
    corpus_path = work / ("corpus-quick.db" if args.quick else "corpus.db")
    build_corpus(corpus_path, args.corpus, args.seed)
    built = time.perf_counter() - clock

    jobs = [(n, t, args.seed) for n in args.sizes for t in range(args.trials)]
    with ProcessPoolExecutor(args.workers, initializer=init_worker,
                             initargs=(str(corpus_path),)) as pool:
        results = list(pool.map(run_trial, jobs, chunksize=4))

    summary = summarize(results, args.sizes)
    env = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
           "platform": platform.platform(), "cpus": os.cpu_count(),
           **{k: v for k, v in vars(args).items() if k != "quick"},
           "corpus_build_seconds": round(built, 1),
           "run_minutes": round((time.perf_counter() - clock) / 60, 2),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    out_dir = HERE / ("results-quick" if args.quick else "results")
    out_dir.mkdir(exist_ok=True)
    (out_dir / "e7a_summary.json").write_text(json.dumps(
        {"environment": env, "summary": summary}, indent=2))
    (out_dir / "e7a_trials.json").write_text(json.dumps(results))
    print(json.dumps({"environment": env, "summary": summary}, indent=2))

    if not args.quick:
        assert summary["aa_contract_changes_total"] == 0, "contract fields changed in A/A runs"


if __name__ == "__main__":
    main()
