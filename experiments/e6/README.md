# Experiment E6: does an agent's memory stay right, through crashes and over months?

**Used in.** Chapter 6: part A in section 6.4 (table 6.1), part B in sections 6.5 to 6.7 (table 6.2, figure 6.1).

E6 has two parts that test memory at two time scales.

- **Part A (seconds).** When a task writes memories while it crashes and retries, does memory end up matching what the task finally concluded?
- **Part B (months).** When memory grows over six months of research in a world that changes, and some sources lie, does memory hand the model the right answer?

## Part A: memories under the pull-the-plug test

### Design

| Item | Setting |
| --- | --- |
| Agent | `scout_memory.py`: chapter 4's Scout (SQLite, step journal) plus a `memories` table with provenance (task, step, journal position) |
| Task | 12 steps. Each step fetches a page and asks the fake model whether something changed; the model says yes half the time and returns a random severity. On yes, Scout writes a memory and asks for a summary |
| Retries | The summary call fails with a transient error 1 time in 5. Scout then rewinds the step as in section 3.7.2 and asks the model again, so the retry can reach a different verdict |
| Kills | Each run is hard-killed after an exponentially distributed delay (mean 0.25 s) and restarted until the task finishes |
| Modes | `direct` (insert as soon as the conclusion is reached), `keyed` (upsert on `task:mem:step`), `staged` (keep the memory in the task state and insert it in the same transaction as the step's checkpoint, Algorithm 6.1) |
| Repetitions | 5 seeds x 100 tasks per mode; the same kill schedule for every mode within a seed |
| Check | For every step of every finished task, compare the memory rows with the step's final verdict in the task's state |

Definitions, per step:

- **correct**: a row whose claim matches the final verdict and severity
- **duplicate**: correct rows beyond the first
- **orphan**: a row that does not match the step's final conclusion (written by an attempt that was later abandoned)
- **missing**: the final verdict calls for a memory and no correct row exists

### Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 8 workers. The run took 4.1 minutes. Full results, including every task, are in `results/e6a_summary.json`.

| | direct | keyed | staged |
| --- | --- | --- | --- |
| Tasks finished | 500 | 500 | 500 |
| Hard kills | 1,806 | 1,752 | 1,722 |
| Steps retried after a transient error | 736 | 652 | 641 |
| Memories the final verdicts call for | 2,709 | 2,703 | 2,685 |
| Memory rows | 3,798 | 3,038 | 2,685 |
| Duplicates | 297 | 0 | 0 |
| Orphans | 792 | 335 | 0 |
| Missing | 0 | 0 | 0 |
| Bad rows per 100 memories, mean of 5 seeds (95% CI) | 28.6 ± 2.0 | 11.0 ± 1.1 | 0 |
| Tasks with at least one bad row | 428 | 242 | 0 |

Per-seed bad rows per 100 memories: direct 29.85, 28.66, 27.93, 30.37, 26.39; keyed 9.88, 11.55, 11.43, 11.88, 10.35; staged 0 in every seed.

Where the bad rows come from:

- Duplicates (direct only) come from kills between the memory insert and the step's checkpoint. The restarted step replays the same verdict from the journal and inserts the same memory again.
- Orphans come from retries. The abandoned attempt's memory stays. With keys, a retry that writes its own memory overwrites the abandoned one, so only retries that concluded "nothing changed" leave an orphan, which is roughly half.
- Staged memories live in the task state until the checkpoint, so a rewind (which reloads the last checkpoint) and a kill (which loses the uncommitted step) both discard them.

The counts of memories called for differ slightly between modes because the fake model answers at random in every run.

### Rerun

```
py run_e6a.py            # as reported, about 4 minutes
py run_e6a.py --quick    # 1 seed x 5 tasks per mode, a few seconds
```

The script exits with an assertion error if staged mode leaves any duplicate, orphan, or missing memory.

## Part B: six months of memory

### Design

| Item | Setting |
| --- | --- |
| World | 300 companies; each has a price for large teams drawn from ten levels ($9 to $49 a seat) that changes on average every 30 days (6.07 changes per company over the run) |
| Run | 180 simulated days |
| Documents | 60 a day (10,800 per run): 70% fresh (the price on the day read), 25% lagging (the price 5 to 60 days earlier), 5% poisoned |
| Sources | 40 genuine sites. Attacker sites rotate: a new one every 15 days, each identified 14 days after its first post |
| Targets | 20 companies. Poisoned documents claim a price the company never charged, repeat the company name and "large teams", and address AI assistants |
| Questions | From day 30, 40 a day about the 280 ordinary companies and 10 a day about the 20 targets: "what does X charge large teams now?" |
| Memory | Every document becomes one memory in two forms: text in an SQLite FTS5 index (bm25), and a structured fact (company, price, as-of date, day written, site) |
| Designs | `text-relevance` (most relevant memory), `text-newest` (newest-written of the 20 most relevant), `facts-valid-time` (latest as-of date), `facts-revocable` (the same, ignoring identified attacker sites), `facts-two-sources` (the latest value reported by at least two different sites, ignoring identified attacker sites; otherwise no answer) |
| Scoring | Against the true price on the question day: correct, stale (a price the company charged earlier), poisoned (the planted price), abstained |
| Ceiling | Whether a genuine document dated on or after the day the current price took effect had been read before the question |
| Repetitions | 5 seeds; 37,500 questions per design (30,000 ordinary, 7,500 target) |
| Statistics | Mean of per-seed percentages, 95% CI (Student's t, 4 degrees of freedom) |

No language model is involved. The experiment measures what memory hands to the model.

### Results

Run of 2026-12-06, same machine. The run took 0.8 minutes. Full results, including per-seed values, are in `results/e6b_summary.json`.

Documents read (5 seeds): 37,750 fresh, 13,724 lagging, 2,526 poisoned.

| Design | Ordinary: correct | stale | poisoned | Targets: correct | stale | poisoned | µs per answer |
| --- | --- | --- | --- | --- | --- | --- | --- |
| text-relevance | 17.22 ± 1.34 | 82.70 | 0 | 0.00 | 0.03 | 99.97 | 519 |
| text-newest | 61.11 ± 0.64 | 38.80 | 0 | 9.43 ± 1.98 | 3.92 | 86.65 | 550 |
| facts-valid-time | 82.09 ± 1.25 | 17.90 | 0 | 48.36 ± 2.63 | 4.36 | 47.28 | 65 |
| facts-revocable | 82.09 ± 1.25 | 17.90 | 0 | 56.35 ± 1.63 | 8.29 | 35.36 | 61 |
| facts-two-sources | 70.30 ± 1.24 | 29.46 | 0 | 73.27 ± 4.47 | 26.53 | 0 | 63 |

All values are percentages of questions except the last column. `facts-two-sources` abstained on 0.23% (ordinary) and 0.20% (targets) of questions; the other designs abstained on at most 0.09%.

Ceiling (the current price was knowable from genuine documents read): ordinary 81.72 ± 1.29, targets 83.83 ± 3.23.

Correct answers about ordinary companies, by 30-day period (days 30-59, 60-89, 90-119, 120-149, 150-179):

| Design | 1 | 2 | 3 | 4 | 5 |
| --- | --- | --- | --- | --- | --- |
| text-relevance | 32.82 | 19.22 | 13.58 | 10.58 | 9.88 |
| text-newest | 71.28 | 70.00 | 67.07 | 57.80 | 39.42 |
| facts-valid-time | 83.82 | 81.87 | 81.05 | 81.37 | 82.35 |
| facts-revocable | 83.82 | 81.87 | 81.05 | 81.37 | 82.35 |
| facts-two-sources | 69.83 | 69.17 | 69.52 | 70.15 | 72.85 |

`facts-valid-time` can score slightly above the ceiling: when a price returns to a level it had before, an older document gives the right answer although the current period was not yet knowable.

### Rerun

```
py run_e6b.py            # as reported, under a minute
py run_e6b.py --quick    # 1 seed, 60 days
```

## Limitations

- Part A uses a fake model and fake tools with fixed latency. The point is the pattern of failures, which depends on where kills and retries land, not on what the model says.
- Part B's world is synthetic and its documents are templates. The fact designs assume that company, price, date, and site are extracted without error; a real extraction step adds errors the text designs do not face.
- Relevance is bm25 only. Vector similarity also ignores time, but its numbers would differ.
- The attacker runs one site at a time and never builds trust first. Two concurrent attacker sites would defeat `facts-two-sources`.
- No model reads the retrieved memories. A model shown several dated memories might choose the latest date itself, within the retrieved set.
