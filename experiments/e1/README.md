# Experiment E1: crash loss in stateless vs. checkpointed agents

**Question.** How much work does a stateless agent lose to crashes, and how much does per-step checkpointing recover?

**Used in.** Chapter 1, section 1.6 (Algorithm 1.1, figure 1.2).

## Design

| Item | Setting |
| --- | --- |
| Variants | `stateless` (Algorithm 1.1 without its lines 1, 2, 4, and 9) and `checkpointed` (Algorithm 1.1, SQLite, commit after every step) |
| Task | 1 planning call + 20 step calls, each a fake model call with 25 ms latency |
| Crash model | Hard kill (`TerminateProcess` on Windows, `SIGKILL` elsewhere) after an exponential delay with mean MTBF |
| Crash levels | MTBF = 4, 2, 1, 0.5, and 0.25 times the ideal task time T, plus a no-crash baseline |
| Restart policy | Restart immediately with the same task id, up to 50 attempts per task |
| Repetitions | 5 seeds x 20 tasks per configuration; both variants see the same kill schedule |
| Statistics | Mean of per-seed means, with a 95% confidence interval (Student's t, 4 degrees of freedom) |

The kill timer starts when the agent prints `READY`, after interpreter start-up, so start-up time does not count as exposure to crashes. It does count toward time to finish.

## Metrics

- **Completion rate:** share of tasks finished within 50 attempts
- **Calls vs. ideal:** model calls actually started, divided by the 21 calls a crash-free run needs. This is a proxy for wasted cost.
- **Crashes per task:** hard kills before the task finished or gave up
- **Time to finish:** wall time from first start to completion, including restarts (completed tasks only)
- **Work time (baseline only):** time spent inside the task loop, used to measure checkpoint overhead

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 8 parallel workers. Ideal task time T = 0.541 s. Full numbers are in `results/e1_summary.json`; one row per task is in `results/e1_tasks.csv`.

| MTBF | Stateless: calls vs. ideal | Checkpointed: calls vs. ideal | Stateless: crashes per task | Checkpointed: crashes per task | Stateless: tasks completed |
| --- | --- | --- | --- | --- | --- |
| no crashes | 1.00 | 1.00 | 0 | 0 | 100% |
| 4 T | 1.14 ± 0.09 | 1.01 ± 0.01 | 0.28 | 0.27 | 100% |
| 2 T | 1.38 ± 0.17 | 1.03 ± 0.01 | 0.78 | 0.65 | 100% |
| 1 T | 1.84 ± 0.26 | 1.05 ± 0.01 | 1.77 | 1.06 | 100% |
| T / 2 | 3.40 ± 0.86 | 1.12 ± 0.03 | 6.46 | 2.47 | 100% |
| T / 4 | 9.49 ± 1.48 | 1.22 ± 0.05 | 32.96 | 4.66 | 58% ± 24 |

The checkpointed variant completed 100% of tasks at every level. Values after ± are 95% confidence half-widths over 5 seeds.

**Checks against theory.**

- Stateless, expected crashes before a clean run: `exp(T/MTBF) - 1`. That gives 0.28, 0.65, 1.72, and 6.39 for 4T, 2T, T, and T/2, against 0.28, 0.78, 1.77, and 6.46 measured. At T/4 the prediction (53.6) is above the 50-attempt cap, which is why 42% of tasks gave up.
- Checkpointed, calls vs. ideal: about `1 + crashes / 21`, since each crash re-runs only the step in flight. That gives 1.22 at T/4, against 1.215 measured.

**Checkpoint overhead.** With no crashes, work time was 0.550 s (stateless) against 0.612 s (checkpointed): about 3 ms per save over 21 saves, or 11% of a task whose fake calls take 25 ms each.

**Run history.** A first run (`results-v1-startup-confounded/`) measured time to finish including process start-up, which drifted from about 0.7 s to 0.15 s during the run as the machine warmed up. That made time comparisons between crash levels unreliable. The harness now records start-up time and run time separately, and the results above are from the second run. The first run also counted more crashes per task in both variants (for example, 2.11 against 1.77 for the stateless loop at MTBF = T), so its call counts were somewhat higher. The gap between the two variants had the same direction and a similar size. Only the second run is used in the book.

## Rerun

```
py run_e1.py            # full run, about 4 minutes on a 12-core laptop
py run_e1.py --quick    # smoke test, under 1 minute
```

Outputs go to `results/`: `e1_tasks.csv` holds one row per task, and `e1_summary.json` holds the aggregated table plus the environment (Python, SQLite, OS, CPU count, parameters, date).

## Limitations

- The fake model has fixed latency. Real model calls vary in latency and cost, which changes absolute numbers but not the direction of the result.
- Steps are scaled down (25 ms instead of seconds), so MTBF is reported as a ratio of task time rather than in absolute hours.
- Each restart starts a new Python process (about 0.08-0.11 s per attempt in the second run). Long-lived worker pools restart faster, so time to finish overstates restart cost. Call counts are not affected.
- Crashes are independent and exponential. Real outages cluster, for example during deploys.
