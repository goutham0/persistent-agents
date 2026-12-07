# Experiment E2: how often should an agent save, and in what form?

**Question.** How do saving a snapshot every N steps and appending to a step journal compare on overhead, lost work, and bytes written, under random hard kills? And does Young's (1974) rule for the best checkpoint interval hold for an agent loop?

**Used in.** Chapter 3, sections 3.3 (table 3.1) and 3.6 (figure 3.1, table 3.2).

## Design

### Part A: strategies under crashes (`run_e2.py`)

| Item | Setting |
| --- | --- |
| Strategies | `snapshot-10`, `snapshot-5`, `snapshot-2`, `snapshot-1` (whole state as JSON, overwritten), `journal` (one appended row per step, replayed on restart), and `none` (baseline only) |
| Task | 1 planning call + 40 step calls with the fake model, 25 ms each; each step adds a 2,000-byte note to the state |
| Storage | SQLite, default durability (sync on every commit), one database file per task |
| Crash model | Hard kill (`TerminateProcess` on Windows, `SIGKILL` elsewhere) after an exponential delay with mean MTBF |
| Crash levels | MTBF = 4, 1, 0.5, and 0.25 times the ideal task time T, plus a no-crash baseline |
| Restart policy | Restart immediately with the same task id, up to 50 attempts |
| Repetitions | 5 seeds x 20 tasks per configuration; every strategy sees the same kill schedule |
| Statistics | Mean of per-seed means with a 95% confidence interval (Student's t, 4 degrees of freedom) |

Side files written by the agent and flushed on every line, so they survive a kill: `exec.log` (one line per model call), `io.log` (bytes and seconds of every durable write), and `resume.log` (load or replay time at every start).

### Part B: cost of one save as the state grows (`bench_save_cost.py`)

Single process, no crashes. For states holding 10 to 1,000 finished steps (22 KB to 2 MB), it measures 40 snapshot saves, 40 journal appends, 40 snapshot loads, and 40 journal replays, and reports the median and the 10th and 90th percentiles.

Each snapshot save changes the state's size slightly. A first version saved identical bytes on every repetition, and SQLite skips rewriting pages whose content has not changed, so those saves measured almost nothing (0.04 ms). Real agent states change on every save, so the benchmark now does too.

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 8 parallel workers. Ideal task time T = 1.052 s. Part A took 8 minutes. Full numbers are in `results/e2_summary.json` and `results/e2_tasks.csv`; part B is in `results/e2b_save_cost.json`.

### Crash-free baseline

| Strategy | Work time (s) | Overhead | Writes per task | ms per write | KB written | KB stored |
| --- | --- | --- | --- | --- | --- | --- |
| none | 1.055 ± 0.009 | 0% | 0 | - | 0 | 0 |
| snapshot every 10 | 1.090 ± 0.015 | +3.3% | 5 | 6.00 | 204 | 152 |
| snapshot every 5 | 1.111 ± 0.011 | +5.3% | 9 | 5.57 | 367 | 160 |
| snapshot every 2 | 1.152 ± 0.024 | +9.2% | 21 | 4.68 | 857 | 168 |
| snapshot every step | 1.274 ± 0.034 | +20.7% | 41 | 5.35 | 1,674 | 168 |
| journal | 1.243 ± 0.045 | +17.8% | 41 | 4.84 | 80 | 96 |

"KB stored" is the size of the database file when the task ends. The snapshot files hold one 82 KB state but keep the space freed by earlier versions.

### Under crashes

| MTBF | Strategy | Calls vs. ideal | Crashes per task | Time to finish (s) | KB written per task |
| --- | --- | --- | --- | --- | --- |
| 4 T | snapshot every 10 | 1.033 ± 0.020 | 0.27 | 1.115 ± 0.026 | 204 |
| 4 T | snapshot every 5 | 1.017 ± 0.010 | 0.26 | 1.109 ± 0.006 | 367 |
| 4 T | snapshot every 2 | 1.010 ± 0.004 | 0.27 | 1.142 ± 0.014 | 857 |
| 4 T | snapshot every step | 1.007 ± 0.003 | 0.29 | 1.220 ± 0.038 | 1,674 |
| 4 T | journal | 1.007 ± 0.003 | 0.27 | 1.203 ± 0.028 | 80 |
| 1 T | snapshot every 10 | 1.129 ± 0.022 | 1.07 | 1.207 ± 0.023 | 204 |
| 1 T | snapshot every 5 | 1.080 ± 0.015 | 1.07 | 1.165 ± 0.018 | 367 |
| 1 T | snapshot every 2 | 1.037 ± 0.009 | 1.04 | 1.158 ± 0.011 | 857 |
| 1 T | snapshot every step | 1.027 ± 0.005 | 1.11 | 1.222 ± 0.015 | 1,674 |
| 1 T | journal | 1.026 ± 0.004 | 1.06 | 1.198 ± 0.021 | 80 |
| T / 2 | snapshot every 10 | 1.331 ± 0.067 | 2.80 | 1.400 ± 0.064 | 204 |
| T / 2 | snapshot every 5 | 1.174 ± 0.033 | 2.56 | 1.248 ± 0.032 | 367 |
| T / 2 | snapshot every 2 | 1.088 ± 0.024 | 2.43 | 1.193 ± 0.022 | 857 |
| T / 2 | snapshot every step | 1.060 ± 0.013 | 2.49 | 1.237 ± 0.017 | 1,673 |
| T / 2 | journal | 1.060 ± 0.014 | 2.45 | 1.215 ± 0.018 | 80 |
| T / 4 | snapshot every 10 | 1.792 ± 0.191 | 6.95 | 1.846 ± 0.187 | 203 |
| T / 4 | snapshot every 5 | 1.354 ± 0.078 | 5.23 | 1.419 ± 0.069 | 367 |
| T / 4 | snapshot every 2 | 1.166 ± 0.037 | 4.64 | 1.264 ± 0.031 | 856 |
| T / 4 | snapshot every step | 1.114 ± 0.024 | 4.77 | 1.278 ± 0.015 | 1,674 |
| T / 4 | journal | 1.111 ± 0.025 | 4.63 | 1.249 ± 0.014 | 80 |

Every strategy completed 100% of tasks at every level. Resume time (load or replay) was 0.26-0.32 ms for every strategy and is not a factor at 40 steps; see part B for larger states.

### Young's rule

Young (1974): best interval ≈ sqrt(2 x save cost x MTBF). With the measured save cost of 3-5 ms (about 3 ms in the crash runs, 5.35 ms in the baseline) and 25.65 ms per step:

| MTBF | Predicted best interval | Fastest measured snapshot interval |
| --- | --- | --- |
| 4 T | 6-8 steps | every 5 (tied with every 10) |
| 1 T | 3-4 steps | every 2 (tied with every 5) |
| T / 2 | 2-3 steps | every 2 |
| T / 4 | 1.5-2 steps | every 2 (tied with every step) |

`run_e2.py` writes its own version of this comparison to the `young` section of `e2_summary.json`, using the baseline save cost.

### Part B: one save as the state grows

| Steps finished | State size | Snapshot save | Journal append | Snapshot load | Journal replay |
| --- | --- | --- | --- | --- | --- |
| 10 | 22 KB | 1.70 ms | 1.64 ms | 0.10 ms | 0.17 ms |
| 50 | 102 KB | 1.96 ms | 1.74 ms | 0.29 ms | 0.28 ms |
| 100 | 201 KB | 2.31 ms | 1.59 ms | 0.54 ms | 0.41 ms |
| 250 | 501 KB | 2.48 ms | 1.83 ms | 0.94 ms | 0.62 ms |
| 500 | 1.0 MB | 4.79 ms | 1.97 ms | 2.88 ms | 1.40 ms |
| 1,000 | 2.0 MB | 9.96 ms | 1.72 ms | 5.50 ms | 4.88 ms |

Medians of 40 operations. Per-operation times in part B are lower than in part A because part B runs one process at a time, while part A runs 8 agents in parallel on the same disk.

## Rerun

```
py run_e2.py --ratios 4 1 0.5 0.25    # part A as reported, about 8 minutes
py run_e2.py --quick                  # smoke test, under 1 minute
py bench_save_cost.py                 # part B, under 1 minute
```

## Limitations

- The fake model has fixed latency and says nothing about how real models behave when a step is redone. Chapter 3 cites published measurements of that, and experiment E3 (`companion/ch03`, the pull-the-plug test) shows what an inconsistent model does to a resumed task.
- Steps take 25 ms instead of seconds, which inflates the relative cost of saving. Against real model calls of several seconds, a 3-5 ms commit is about 0.1% of a step.
- SQLite on a laptop SSD. PostgreSQL on network storage has slower commits and, under MVCC, writes a full new copy of a large updated value, so snapshot volume costs more there, not less.
- "KB written" counts the payload handed to the database. Page, journal, and index overhead make the real disk writes larger.
- Each restart starts a new Python process. Time to finish counts only time after the agent reports `READY`.
