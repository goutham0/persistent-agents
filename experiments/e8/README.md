# Experiment E8: what does a fleet of persistent agents ask of its store?

**Used in.** Chapter 8: sections 8.2 to 8.5 cite its results, and section 8.6 reports them (tables 8.1 to 8.3, figure 8.1).

Every task is a Scout-like agent. A worker claims it with the claim query of Algorithm 2.1, runs one research step, saves a fenced checkpoint, and suspends the task until its next wake. A step is a fetch and an assessment recorded in the step journal. On three steps in ten it also makes a summary call, stages a memory, and sometimes an alert intent, all written in the same transaction as the checkpoint (Algorithm 6.1). Workers are separate processes sharing one SQLite database in WAL mode, as in the companion code for chapters 3 to 6. The model is not called: model time is either zero, to measure the store alone, or a fixed wait, to test leases.

## Design

| Part | Question | Setting |
| --- | --- | --- |
| A, capacity | How many steps a second does the store sustain? | 1,000, 10,000, and 100,000 tasks, every task always due; claim indexes on `(status, wake_at)` and `(status, lease_until)`, or none; `synchronous = NORMAL`; 8 worker processes; 15 seconds per run; 3 runs per setting |
| B, durability | What does an fsync on every commit cost? | As A at 10,000 tasks with indexes, `synchronous = FULL` |
| C, wake lag | How late is a wake when the fleet runs at half its capacity? | Each fleet size from A with indexes; every task wakes every n / (0.5 x capacity) seconds, times a random factor between 0.9 and 1.1; idle workers sleep 1 second; at least 60 seconds and one full wake interval; lag = claim time minus `wake_at` |
| D, storage | How many bytes does one agent-day leave behind? | 2,000 tasks, 12 steps each (one simulated day); page bodies journaled as a pointer (digest, metadata, 60-word excerpt) or inline (about 3,000 words); database file size after `VACUUM`, minus the file before the run; row data by table |
| E, leases | How long until a dead worker's tasks run again, and what do heartbeats cost? | 2,000 tasks, 16 workers, each model call a 4-second wait with a heartbeat every third of the lease; leases of 10, 30, and 60 seconds; all workers hard-killed together after one lease plus 2 to 6 seconds; a fresh set of workers started at once; reclaim time = first claim of each in-flight task minus the kill time; 2 kills per lease; heartbeat cost from a separate clean run |

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs. The run took about 24 minutes. Full results are in `results/e8_summary.json`, and the progress log is `run.log`.

### Capacity (parts A and B)

Steps a second over 15-second runs, 8 worker processes, every task always due.

| Tasks | Claim indexes | synchronous | Steps/s, mean | Each run | Claim ms, p50 / p99 | Save ms, p50 / p99 |
| ---: | --- | --- | ---: | --- | --- | --- |
| 1,000 | yes | NORMAL | 1,345 | 1,965; 973; 1,096 | 0.117 / 9.134 | 0.136 / 11.056 |
| 1,000 | no | NORMAL | 374 | 474; 232; 415 | 2.621 / 5.946 | 0.06 / 0.4 |
| 10,000 | yes | NORMAL | 1,298 | 936; 1,376; 1,583 | 0.109 / 10.632 | 0.119 / 11.418 |
| 10,000 | no | NORMAL | 48.5 | 52.7; 39.3; 53.6 | 17.873 / 152.19 | 0.053 / 0.58 |
| 100,000 | yes | NORMAL | 1,289 | 1,115; 1,844; 908 | 0.15 / 10.66 | 0.137 / 12.448 |
| 100,000 | no | NORMAL | 4.8 | 4.7; 4.8; 4.8 | 215.714 / 16951.309 | 0.098 / 0.712 |
| 10,000 | yes | FULL | 488 | 467; 471; 525 | 0.388 / 4.91 | 0.41 / 3.093 |

No run lost a lease.

### Wake lag at half capacity (part C)

| Tasks | Offered steps/s | Wake interval (s) | Duration (s) | Wakes | p50 (s) | p95 (s) | p99 (s) | Max (s) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 672.3 | 1.49 | 60 | 32,272 | 0.385 | 0.626 | 0.813 | 0.937 |
| 10,000 | 649.1 | 15.4 | 60 | 38,591 | 0.27 | 0.75 | 0.848 | 0.967 |
| 100,000 | 644.4 | 155.18 | 155.2 | 104,315 | 0.272 | 1.875 | 5.838 | 6.903 |

The tail at 100,000 tasks is not explained; the run did not log claims per second.

### Storage per agent-day (part D)

| Page bodies | File bytes | Journal | Tasks | Memories | Effects | Journal rows | Wall time for 24,000 steps (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| pointer | 18,950 | 15,535 | 1,443 | 851 | 233 | 27.52 | 17.6 |
| inline | 291,512 | 250,493 | 1,444 | 874 | 246 | 27.62 | 40.2 |

File bytes are database file growth after `VACUUM`, divided by 2,000 agents; the other byte columns are row data by table.

### Leases (part E)

| Lease (s) | Tasks in flight at the kill | Reclaim mean (s) | p50 (s) | Max (s) | Heartbeats/s | Steps/s | Heartbeats per step |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 32 | 9.43 | 9.53 | 10.39 | 3.35 | 2.67 | 1.26 |
| 30 | 32 | 27.22 | 26.72 | 29.6 | 0.0 | 2.8 | 0.0 |
| 60 | 32 | 57.3 | 58.09 | 58.82 | 0.0 | 2.96 | 0.0 |

Every task in flight at a kill was claimed again (2 kills per lease, 16 tasks each). Heartbeats come from a separate clean run; with 4-second calls, only the 10-second lease (a heartbeat every 3.3 seconds) needed any.

## Rerun

```
py run_e8.py                # as reported, about 25 minutes
py run_e8.py --quick        # a smoke test, about a minute
py run_e8.py --parts A C    # selected parts (C needs A's capacity)
```

## Limitations

- **SQLite, not PostgreSQL.** One file, one writer at a time. Chapter 2's production shape is PostgreSQL with `SKIP LOCKED`, which spreads claims over many connections. A PostgreSQL run of the same parts needs a PostgreSQL server, which this machine doesn't have.
- **One laptop, short runs.** Capacity varied by up to a factor of two between 15-second runs of the same setting, so means are reported with each run's value. The machine was otherwise idle, but Windows background work was not controlled.
- **No model.** Steps in parts A to D take no model time, so they measure the store's ceiling, not a fleet's throughput. Section 8.2 explains why a real fleet reaches the provider's limits long before this ceiling.
- **Storage is SQLite's.** PostgreSQL stores rows, indexes, and JSON differently, and its file sizes will differ. The ratio between pointer and inline page bodies is the transferable result.
- **Part E kills every worker at once,** with tasks mid-call. A single worker dying is the same case for its own tasks. Graceful shutdowns that release leases (section 8.3.2) are not tested.
