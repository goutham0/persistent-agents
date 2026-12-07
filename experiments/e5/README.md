# Experiment E5: what does it cost an agent to wait for days?

**Question.** An agent has sent a request for approval and must wait up to 72 hours for the answer, in a fleet that is redeployed every day. How do five ways of waiting compare on correctness (does every task resume, on the right branch, exactly once), on delay (time from the answer to the resume), and on cost (agent process time, memory, process starts, and store traffic)?

**Used in.** Chapter 5, section 5.6 (table 5.1, figure 5.1).

## Design

| Item | Setting |
| --- | --- |
| Tasks | 1,000 per seed, each starting its wait at a uniformly random time within one day |
| Reviewer | Answers after an exponentially distributed delay, mean 31 hours; about 1 in 10 answers misses the 72-hour deadline, and those tasks must escalate |
| Webhooks | Each answer arrives by webhook; 5% are delivered a second time, 1 to 600 s later. A webhook that finds the endpoint down is retried every 300 s |
| Deploys | Every day at 14:00, taking every worker and the webhook endpoint down for 120 s |
| Strategies | `held-memory` (section 5.3: a live process waits; nothing saved), `held-durable` (the same, plus a checkpoint and a supervisor that restarts waiting processes after a deploy), `poll-60m` and `poll-5m` (section 5.3: save, exit, and let a scheduler start the task at a fixed interval to check the mailbox), `suspend` (Algorithms 5.1 and 5.2: wake condition, webhook handler, claim query run by 4 workers once a second) |
| Clock | Simulated, so 72-hour waits run in seconds |
| Store | Real: every strategy runs its SQL against its own SQLite database file in time order; reads, writes, commits, and statement time are measured |
| Measured inputs | Process start cost and idle memory, from real processes on this machine at the start of the run: a stub that starts Python, imports `json`, `sqlite3`, `urllib.request`, `ssl`, `asyncio`, and `hashlib`, opens the store, and loads one task |
| Repetitions | 5 seeds; every strategy sees the same tasks, reviewers, duplicates, and deploys within a seed |
| Statistics | Mean of per-seed values with a 95% confidence interval (Student's t, 4 degrees of freedom) |

Definitions:

- **Resumed correctly**: the task resumed once, on the approval branch if the answer arrived before the deadline, and on the timeout branch otherwise.
- **Approvals lost**: the answer was sent before the deadline, but nothing received it.
- **Answer to resume**: from the reviewer's answer (the first webhook attempt) to the moment the task resumes. Includes webhook retries during deploys.
- **Process-hours**: agent process time while waiting and on resume. For held strategies, the process lives for the whole wait; for polling and suspend, each start costs the measured start time.
- **Memory GB-hours**: process-hours times the measured idle memory.

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs. The run took 3.5 minutes. Full numbers are in `results/e5_summary.json`, including per-seed rows.

Measured on this machine: starting the stub agent took a median of 0.143 s (90th percentile 0.153 s); an idle stub process held 41.5 MB.

Per 1,000 tasks (mean of 5 seeds):

| Strategy | Resumed correctly | Approvals lost | Never resumed | Answer to resume, mean (p95) | Process-hours | Memory GB-hours | Starts per task | Store reads + writes per task |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| held-memory | 302 ± 11 | 597 ± 21 | 698 ± 11 | 0 s (0 s) | 9,614 ± 176 | 390 | 0 | 0 |
| held-durable | 1,000 | 0 | 0 | 0.5 s (0 s) | 28,467 ± 721 | 1,154 | 1.17 | 1.2 + 2.0 |
| poll-60m | 1,000 | 0 | 0 | 30.2 min (57.0 min) | 1.15 | 0.047 | 28.9 | 57.8 + 3.1 |
| poll-5m | 1,000 | 0 | 0 | 2.5 min (4.8 min) | 13.6 | 0.55 | 342 | 684 + 3.1 |
| suspend | 1,000 | 0 | 0 | 1.0 s (0.9 s) | 0.040 | 0.0016 | 1 | 2.0 + 7.0 |

Approved and timed-out tasks: 899.4 and 100.6 per 1,000 on average, identical across the strategies that resumed every task.

**Correction, 6 December 2026.** The first run counted a held-durable restart, and the checkpoint read that comes with it, for every deploy up to the task's deadline, even after the task had resumed and its process was gone. That gave 3.09 starts and 3.1 reads per task. `run_e5.py` now counts only restarts before the task resumes, and `recount_held.py` re-simulated that one strategy with the same seeds and the process costs measured in the original run. Approvals, timeouts, lost wake-ups, and process-hours came out identical, and the counts fell to 1.17 starts and 1.2 reads per task. The recount's store time was measured on a busier machine, so it is not comparable with the other strategies' times. Nothing else changed.

Other measurements:

- Timeouts fired late by 2.9 min on average with hourly polling, 0.24 min with 5-minute polling, 0.8 s with suspend-and-wake, and 0.3 s with held-durable.
- Store time per task: 4.7 ms (held-durable, from the recount below), 6.4 ms (poll-60m), 24.2 ms (poll-5m), 5.5 ms (suspend).
- Suspend-and-wake's shared cost: 4 workers running the claim query once a second issue about 1.38 million empty claim queries over the roughly 4 days a seed takes, independent of the number of waiting tasks. An empty claim query took 28 µs on this SQLite store, about 39 s over the run, or about 10 s per day.
- No strategy resumed a task twice. Duplicate webhooks found no live wake condition (suspend) or a task already resumed (polling).

## Rerun

```
py run_e5.py            # as reported, about 3.5 minutes
py run_e5.py --quick    # 1 seed x 100 tasks, a few seconds
```

## Limitations

- Reviewer delays come from a distribution, not from real reviewers.
- The measured process is a stub. A real agent imports more and holds more memory, which raises the cost of the held strategies and of each polling start; suspend-and-wake starts a process only once per task.
- Model calls are not modeled; they are the same for every strategy.
- SQLite in-process. On PostgreSQL over a network, every statement, including the empty claim query, costs more in absolute terms.
- The held strategies assume the webhook reaches the waiting process directly. A design that puts a durable queue in front of held processes would lose fewer approvals than `held-memory` but would still hold a process per waiting task.
