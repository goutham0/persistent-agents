# Chapter 4 companion: the effect ledger and the pull-the-plug test

A SQLite version of the effect ledger (Algorithm 4.1, with the resend and hold policies of Algorithm 4.2) added to chapter 3's Scout, and the pull-the-plug test from section 4.8. The PostgreSQL version, in `companion/postgres`, differs only in SQL syntax.

| File | What it is |
| --- | --- |
| `scout.py` | One Scout task in a child process. Mode `reask` has no journal. Mode `journal` replays model and tool responses from the step journal. Mode `ledger` adds the effect ledger and sends every alert with its effect key. |
| `pull_the_plug.py` | Runs many tasks in all three modes, hard-kills them at random, restarts them until they finish, and checks every alert in the channel against the finished task and the ledger. |

Alerts go to a channel that keeps its own database file (`channel.db`), like a chat service would. It honors idempotency keys: a request that repeats a key gets the original message back. The `reask` and `journal` modes send no key, as in chapter 3. Each channel request takes 20 ms, half before the message is stored and half after, so a kill can land while the request is on its way or while the reply is on its way back.

The checks, for every finished task:

- **contradicted**: an alert for a step whose final verdict says it did not matter
- **duplicate**: more than one alert for the same step
- **missing**: no alert for a step whose final verdict says it mattered
- **unrecorded** (ledger mode): a message in the channel that does not match a ledger row marked `done` with the same message ID, or a ledger row left in any other state

## Results

Run of 2026-12-06: Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 8 workers. 5 seeds x 100 tasks per mode, 12 steps per task, 20 ms per fake call, kills after exponential delays with a mean of 0.25 s. The run took 4.4 minutes. Full per-task results are in `results/pull_the_plug.json`.

| | reask (no journal) | journal | journal + ledger |
| --- | --- | --- | --- |
| Tasks finished | 500 / 500 | 500 / 500 | 500 / 500 |
| Hard kills | 1,816 | 1,884 | 1,931 |
| Alerts contradicted by the final verdicts | 201 (in 160 tasks) | 0 | 0 |
| Duplicate alerts | 195 (in 162 tasks) | 465 (in 278 tasks) | 0 |
| Missing alerts | 0 | 0 | 0 |
| Alerts the ledger does not account for | - | - | 0 |
| Live model and tool calls vs. a crash-free run | 1.211 | 1.096 | 1.094 |

The numbers for `reask` and `journal` differ from chapter 3's because the channel adds 20 ms per alert, so tasks run longer and meet more kills (about 3.8 per task, against about 3 in chapter 3). The pattern is the same: the journal turns every contradiction into a duplicate, and the ledger removes the duplicates.

## Rerun

```
py pull_the_plug.py            # as reported, about 4.5 minutes
py pull_the_plug.py --quick    # 1 seed x 5 tasks per mode, a few seconds
```

The script exits with an assertion error if any ledger task fails to finish, or if any alert in ledger mode is contradicted, duplicated, missing, or unrecorded.

## What this test does not cover

The channel honors keys and never forgets them, so the test exercises the ledger's keyed path only. The doubt policies for receivers that ignore keys (resend, hold, reconcile) are measured in experiment E4 (`experiments/e4`).
