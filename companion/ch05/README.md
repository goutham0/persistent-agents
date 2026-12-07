# Chapter 5 companion: suspend-and-wake and the pull-the-plug test for a task that waits

SQLite versions of Algorithms 5.1 (`wait_for`) and 5.2 (`on_event`) and of Scout's staged approval wait (section 5.5), with the effect ledger from chapter 4 sending every email. The book's algorithms, and the PostgreSQL versions in `companion/postgres`, take an advisory lock where this version uses `BEGIN IMMEDIATE`; otherwise the PostgreSQL versions differ only in SQL syntax.

| File | What it is |
| --- | --- |
| `scout_wait.py` | One worker's turn at one task: send the approval request through the ledger, wait in three stages with two reminders, then publish or escalate. Waiting does not keep the process alive: `wait_for` records a wake condition and the run exits with code 3. |
| `pull_the_plug.py` | Plays the worker (claims the task whenever it is runnable and hard-kills runs at random), the reviewer (answers at a random time, sometimes twice), and the checker. |

Time is compressed: one stage of the book's 24/48/72-hour schedule lasts 1 second here.

The reviewer answers:

- **immediately** (15%): within 20 ms of the request, often before the task has suspended
- **in time** (60%): at a random moment within the three stages
- **late** (15%): after the final deadline
- **never** (10%)

One answer in five is delivered twice, as webhooks sometimes are.

The checks, for every task:

- **finished**: the task completed
- **one request**: exactly one approval request was sent
- **one outcome**: exactly one of publish or escalation was sent
- **right outcome**: published if and only if the answer was recorded before the final deadline
- **reminders**: exactly the reminders whose stage deadlines passed before the answer, each sent once
- **no lost wake**: no task that was answered in time escalated

## Results

Run of 2026-12-06: Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 16 concurrent tasks. 5 seeds x 100 tasks, stage of 1 s, 20 ms per email, kills after exponential delays with a mean of 30 ms after a run starts, claim poll every 10 ms. The run took 1.1 minutes. Full per-task results are in `results/pull_the_plug.json`.

| | |
| --- | --- |
| Tasks finished | 500 of 500 |
| Runs started | 3,122 |
| Hard kills | 1,966 |
| Suspensions | 739 |
| Exactly one request | 500 of 500 |
| Exactly one outcome | 500 of 500 (383 published, 117 escalated) |
| Right outcome | 500 of 500 |
| Right reminders | 500 of 500 (both reminders in 214 tasks, one in 109, none in 177) |
| Lost wake-ups | 0 |
| Wake latency (answer to claim) | median 4.6 ms, 95th percentile 10.7 ms |

How the answers were received:

| What happened to the first delivery | Tasks |
| --- | --- |
| Woke a suspended task | 258 |
| Arrived while the task was not suspended (before it suspended, between a kill and the next claim, or while it was sending a reminder) and was kept in the mailbox; the next run found it | 125 |
| Arrived after the final deadline and was kept but ignored | 29 |
| Never delivered (reviewer never answered, or answered after the task had finished) | 88 |

All 40 second deliveries that arrived before the task finished were kept and ignored.

## Rerun

```
py pull_the_plug.py            # as reported, about 1 minute
py pull_the_plug.py --quick    # 1 seed x 8 tasks, a few seconds
```

The script exits with an assertion error if any check fails for any task.

## What this test does not cover

The reviewer, the worker, and the store share one machine and one clock, and SQLite's write lock serializes `wait_for` and `on_event` the way the advisory lock does in the PostgreSQL version. Clock skew between machines, and a webhook endpoint that is down, are not tested here; experiment E5 models deploy downtime and webhook retries.
