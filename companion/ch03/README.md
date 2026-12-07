# Chapter 3 companion: the step journal and the pull-the-plug test (experiment E3)

SQLite versions of Algorithm 3.1 (the journaled call) and Algorithm 3.2 (Scout's research task with a journal), and the consistency check of the pull-the-plug test (section 3.8). The PostgreSQL versions, in `companion/postgres`, differ only in SQL syntax.

| File | What it is |
| --- | --- |
| `scout.py` | One Scout task in a child process. Mode `journal` replays model and tool responses from the journal. Mode `reask` has no journal and asks the model again after a crash. |
| `pull_the_plug.py` | Runs many tasks in both modes, hard-kills them at random, restarts them until they finish, and checks every alert that escaped against the finished task. |

The fake model is deliberately moody. Its "does this matter?" answer is a fresh coin flip on every call (from `random.SystemRandom`), so asking twice gives a different answer half the time. That exaggerates the nondeterminism of real models on purpose, so that a design that lets decisions change fails loudly. Run at scale, the test is experiment E3 in section 3.8 of the book: how often does a resumed task contradict a decision it has already acted on, with and without the journal?

## Results

Run of 2026-12-06: Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 8 workers. 5 seeds x 100 tasks per mode, 12 steps per task, 20 ms per fake call, kills after exponential delays with a mean of 0.25 s. The run took 2.4 minutes. Full per-task results are in `results/pull_the_plug.json`.

| | reask (no journal) | journal |
| --- | --- | --- |
| Tasks finished | 500 / 500 | 500 / 500 |
| Hard kills | 1,486 | 1,585 |
| Alerts contradicted by the final verdicts | 142 (in 126 tasks) | 0 |
| Duplicate alerts | 121 | 335 |
| Live model and tool calls vs. a crash-free run | 1.171 | 1.096 |

The journal turns contradictions into duplicates. When a crash lands between posting an alert and saving the step, the replayed verdict is the same, so the alert is posted again. Removing duplicates is chapter 4's job (the effect ledger).

## Rerun

```
py pull_the_plug.py --tasks 100    # as reported, about 2.5 minutes
py pull_the_plug.py --quick        # 1 seed x 5 tasks per mode, a few seconds
```

The script exits with an assertion error if any journaled task fails to finish or any alert is contradicted in journal mode.
