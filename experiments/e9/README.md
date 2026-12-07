# Experiment E9: three persistent agents, four simulated weeks, two runtimes

**Used in.** Chapter 9, the case studies (tables 9.2 and 9.4 to 9.7, figure 9.1).

**Question.** When whole agents run for weeks with crashes, lost responses, an outage, daily deploys, duplicate events, and a model upgrade, how many of their tasks end correctly on a conventional runtime and on the one this book describes, and what does the difference cost?

Each case study is one agent, written once as a step function (`agents.py`), and run on two runtimes (`sim.py`):

- **Baseline**, a careful conventional build. It saves the task's state after every step, as most agent frameworks do, and runs a crashed or failed step again from that checkpoint, up to three retries 4, 8, and 16 seconds apart; after that the task fails. Tools and the model are called directly. Effects are sent without idempotency keys. Memories are written as soon as they are known. A wait is a status on the task row. The event endpoint resumes a task that is waiting for the event; for event kinds the developer expected out of turn (here, cancellations and shipping notices) it also keeps a flag the agent can check later; anything else gets a 409, and the sender may retry.
- **Durable**, the book's design: the step journal (chapter 3), the effect ledger with keys derived from the task and effect name and an in-doubt policy per receiver (chapter 4), suspend-and-wake with a mailbox that stores every event (chapter 5), memories staged and committed with the checkpoint (chapter 6), tasks that move to a new manifest version only at a step boundary (chapter 7), and refused model calls that suspend the task with exponential backoff and jitter instead of failing it (chapter 8).

Both runtimes keep their state in a real SQLite database (in memory). Time is simulated: a discrete-event loop runs the weeks in seconds. A step runs as one unit at its claim time, and each operation advances a local clock, so a crash, a deploy, or the outage can land between any two operations of a step.

## Design

| Item | Setting |
| --- | --- |
| Scout | 600 tasks a run: 150 accounts, a weekly briefing for each over 4 weeks. A task fetches and assesses 10 sources over about 3.5 days (a summary for each page that matters, a chat alert at severity 0.5 or more, and a memory of the price on pricing pages), drafts a briefing on Thursday afternoon, and mails it to a reviewer for approval. The reviewer approves, asks for a revision (up to 2 rounds), or rejects; after 20 hours of silence the request goes to a backup; the final deadline is Monday 08:00. The fake model is E7's version 3 |
| IT onboarding | 300 hires a run, accepted over 28 days, starting 5 to 14 days later. A plan call, a manager's approval (48 hours, then the IT lead, 24 hours), a laptop order, directory and email accounts, 1 to 3 SaaS apps, and the ERP for 30% of hires; a wait for the vendor's shipping notice until the day before the start, and a "laptop late" ticket if it hasn't come; on the start date, a welcome email and a day-one ticket; three days later, a chat check-in. HR cancels 5% of hires between acceptance and start; the agent then deprovisions every account and cancels the laptop (a compensation) |
| Customer follow-up | 2,000 closed support tickets a run, over 28 days. A follow-up email and a "sent" field in the CRM; a wait of 3 days for a reply, then a reminder and a wait to day 7. A reply is classified (positive, neutral, negative, unsubscribe), recorded in the CRM, and remembered as the customer's sentiment; a negative reply also opens a task for the account owner. 55% of customers reply within 3 days (median 10 hours), 15% between days 3 and 7, 30% never; 10% send an auto-reply to each email |
| Receivers and in-doubt policies | Mail (approval requests, the briefing, the welcome email): honors keys, so resend. Directory, SCIM, CRM fields: upsert on a natural key (hire and app, ticket and field), so resend. Procurement, ERP, helpdesk, customer email, CRM tasks: no keys, but searchable by the reference sent, so reconcile. Chat: no keys and no search, so hold for a person, who checks the channel after a median of 2 hours and settles the effect |
| Faults | Worker crashes with a mean of 600 seconds of step execution between them (an exponential clock per attempt). Effect responses lost 2% of the time (the effect was applied); requests refused 1% (nothing applied); tool timeouts 2%; transient model errors 0.3%. A 2-hour provider outage on day 8 (10:00 to 12:00). A deploy every day at 14:00 that takes workers and the event endpoint down for 120 seconds. 5% of events delivered a second time, 1 to 600 seconds later. A new manifest version (model and prompts) ships on day 14 at 14:00 |
| Senders | Reviewer and manager clicks retry after 60 seconds twice, then 80% of people try once more 5 to 60 minutes later, then twice more. The vendor's webhook retries 3 times, 5 minutes apart. Inbound mail retries every 10 minutes for an hour. The HR system retries every 15 minutes for a day |
| Same world | Every behavior of the world (pages, reviewers, managers, customers, vendors, HR) comes from a random stream keyed by seed, task, and occurrence, so both runtimes face the same world in a seed. Fault draws and the fake model's noise come from a stream per runtime: the rates are the same, the draws land on different operations |
| Runs | 3 studies × 2 runtimes × 20 seeds, each with faults and without; the onboarding baseline with an endpoint that keeps only cancellations (no shipped flag), 20 seeds with and without faults; and three stronger baselines for each study, 20 seeds with faults: one that sends idempotency keys derived from the task and effect name, one that retries a failed step up to 15 times with backoff capped at 30 minutes (about 3.5 hours in all), and one with both. 460 runs. Each run simulates 60 days; every task finishes within 5 weeks |
| Scoring | Per task, from what reached each receiver (`check` in `agents.py`). A task is handled correctly if it completed, on time, with the right outcome, and with no duplicate, missing, or unrecorded action and none of the study's own errors (access left open, a laptop not cancelled, a false escalation, an early welcome, an email after an unsubscribe, a reminder after a reply, a CRM record that disagrees with the task). Memory errors (a duplicate, wrong, or orphaned memory) are counted separately, per 100 memories, and are not part of the correctness score |
| Statistics | Mean over seeds, with the half-width of a 95% t interval |

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 10 worker processes. The 460 runs took 43 seconds. Full results are in `results/e9_summary.json` (by group) and `results/e9_runs.json` (every run); `py tables.py` prints the tables below.

Mean ± 95% confidence half-width over 20 seeds.

### Scout

| Measure | Baseline, no faults | Durable, no faults | Baseline, faults | Durable, faults |
| --- | ---: | ---: | ---: | ---: |
| Tasks handled correctly (%) | 100.0 | 100.0 | 87.8 ± 0.6 | 100.0 |
| Tasks failed (%) | 0.00 | 0.00 | 6.25 ± 0.50 | 0.00 |
| Duplicate actions per 1,000 tasks | 0.0 | 0.0 | 60.7 ± 4.6 | 0.0 |
|   of which after a crash | – | – | 2.9 ± 0.8 | – |
|   of which after a failed step | – | – | 57.8 ± 4.7 | – |
| Unrecorded actions per 1,000 tasks | 0.0 | 0.0 | 2.3 ± 0.9 | 0.0 |
| Model calls per completed task | 14.30 ± 0.02 | 14.30 ± 0.02 | 14.84 ± 0.03 | 14.46 ± 0.02 |
| Wasted model calls per task | 0.000 | 0.000 | 0.262 ± 0.011 | 0.156 ± 0.009 |
| Crashes per 100 step attempts | 0.00 | 0.00 | 1.42 ± 0.07 | 1.32 ± 0.06 |
| Steps killed by deploys, per run | 0.0 | 0.0 | 0.1 ± 0.2 | 0.2 ± 0.2 |
| Effects held for a person per 1,000 tasks | 0.0 | 0.0 | 0.0 | 12.2 ± 2.2 |
| Effects resent with their key per 1,000 tasks | 0.0 | 0.0 | 0.0 | 54.0 ± 3.3 |
| Backoffs per 1,000 tasks | 0.0 | 0.0 | 0.0 | 487.4 ± 38.8 |
| Tasks that ran under both versions, per run | 150.0 | 150.0 | 150.0 | 150.0 |
| Replay divergences | 0 | 0 | 0 | 0 |
| Journal rows per task | – | 25.7 | – | 25.7 |
| Ledger rows per task | – | 2.9 | – | 2.9 |
| Mailbox rows per task | – | 1.26 ± 0.01 | – | 1.27 ± 0.01 |

### IT onboarding

| Measure | Baseline, no faults | Durable, no faults | Baseline, faults | Durable, faults | Baseline without shipped flag, no faults | Baseline without shipped flag, faults |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Tasks handled correctly (%) | 100.0 | 100.0 | 87.7 ± 1.0 | 100.0 | 23.9 ± 1.3 | 20.6 ± 1.3 |
| Tasks failed (%) | 0.00 | 0.00 | 1.35 ± 0.28 | 0.00 | 0.00 | 1.35 ± 0.28 |
| Duplicate actions per 1,000 tasks | 0.0 | 0.0 | 141.3 ± 14.3 | 0.0 | 0.0 | 162.5 ± 13.0 |
|   of which after a crash | – | – | 5.2 ± 1.9 | – | – | 9.0 ± 2.9 |
|   of which after a failed step | – | – | 136.2 ± 13.3 | – | – | 153.5 ± 12.4 |
| False escalations per 1,000 tasks | 0.0 | 0.0 | 0.0 | 0.0 | 761.0 ± 12.6 | 755.5 ± 14.5 |
| Laptops not cancelled per 1,000 tasks | 0.0 | 0.0 | 0.8 ± 0.9 | 0.0 | 0.0 | 1.3 ± 0.9 |
| Wrong outcomes per 1,000 tasks | 0.0 | 0.0 | 0.7 ± 0.8 | 0.0 | 0.0 | 0.7 ± 0.8 |
| Lost events per 1,000 tasks | – | – | – | – | 814.8 ± 10.6 | 807.2 ± 13.2 |
| Model calls per completed task | 2.83 ± 0.01 | 2.83 ± 0.01 | 2.99 ± 0.02 | 2.86 ± 0.02 | 2.83 ± 0.01 | 2.99 ± 0.02 |
| Wasted model calls per task | 0.000 | 0.000 | 0.150 ± 0.012 | 0.026 ± 0.004 | 0.000 | 0.151 ± 0.008 |
| Crashes per 100 step attempts | 0.00 | 0.00 | 0.31 ± 0.04 | 0.29 ± 0.04 | 0.00 | 0.29 ± 0.05 |
| Steps killed by deploys, per run | 0.0 | 0.0 | 0.1 ± 0.1 | 0.1 ± 0.1 | 0.0 | 0.1 ± 0.1 |
| Effects held for a person per 1,000 tasks | 0.0 | 0.0 | 0.0 | 18.5 ± 2.8 | 0.0 | 0.0 |
| Effects reconciled per 1,000 tasks | 0.0 | 0.0 | 0.0 | 42.2 ± 6.6 | 0.0 | 0.0 |
| Effects resent with their key per 1,000 tasks | 0.0 | 0.0 | 0.0 | 132.3 ± 11.0 | 0.0 | 0.0 |
| Backoffs per 1,000 tasks | 0.0 | 0.0 | 0.0 | 95.2 ± 19.7 | 0.0 | 0.0 |
| Tasks that ran under both versions, per run | 119.5 ± 4.9 | 119.5 ± 4.9 | 116.7 ± 4.9 | 119.5 ± 4.9 | 119.5 ± 4.9 | 116.7 ± 4.9 |
| Replay divergences | 0 | 0 | 0 | 0 | 0 | 0 |
| Journal rows per task | – | 14.0 ± 0.1 | – | 14.0 ± 0.1 | – | – |
| Ledger rows per task | – | 9.2 | – | 9.2 | – | – |
| Mailbox rows per task | – | 2.01 ± 0.01 | – | 2.03 ± 0.01 | – | – |

### Customer follow-up

| Measure | Baseline, no faults | Durable, no faults | Baseline, faults | Durable, faults |
| --- | ---: | ---: | ---: | ---: |
| Tasks handled correctly (%) | 100.0 | 100.0 | 92.2 ± 0.3 | 100.0 |
| Tasks failed (%) | 0.00 | 0.00 | 1.44 ± 0.10 | 0.00 |
| Duplicate actions per 1,000 tasks | 0.0 | 0.0 | 67.0 ± 3.0 | 0.0 |
|   of which after a crash | – | – | 2.6 ± 0.5 | – |
|   of which after a failed step | – | – | 64.4 ± 3.0 | – |
| Unrecorded actions per 1,000 tasks | 0.0 | 0.0 | 0.2 ± 0.2 | 0.0 |
| Missing actions per 1,000 tasks | 0.0 | 0.0 | 9.2 ± 1.0 | 0.0 |
| Bad memories per 100 memories | 0.00 | 0.00 | 3.64 ± 0.29 | 0.00 |
| Lost events per 1,000 tasks | – | – | 1.3 ± 0.4 | – |
| Model calls per completed task | 2.15 | 2.15 | 2.28 ± 0.01 | 2.17 |
| Wasted model calls per task | 0.000 | 0.000 | 0.122 ± 0.003 | 0.016 ± 0.001 |
| Crashes per 100 step attempts | 0.00 | 0.00 | 0.74 ± 0.05 | 0.71 ± 0.05 |
| Steps killed by deploys, per run | 0.0 | 0.0 | 0.8 ± 0.4 | 0.8 ± 0.4 |
| Effects reconciled per 1,000 tasks | 0.0 | 0.0 | 0.0 | 32.9 ± 2.0 |
| Effects resent with their key per 1,000 tasks | 0.0 | 0.0 | 0.0 | 42.7 ± 2.2 |
| Backoffs per 1,000 tasks | 0.0 | 0.0 | 0.0 | 92.0 ± 6.2 |
| Tasks that ran under both versions, per run | 231.4 ± 8.2 | 231.4 ± 8.2 | 225.7 ± 7.9 | 231.6 ± 8.3 |
| Replay divergences | 0 | 0 | 0 | 0 |
| Journal rows per task | – | 3.7 | – | 3.7 |
| Ledger rows per task | – | 3.6 | – | 3.6 |
| Mailbox rows per task | – | 0.85 ± 0.01 | – | 0.85 ± 0.01 |

### Share of tasks with each kind of failure, baseline runtime with faults (%)

| Failure | Scout | IT onboarding | Customer follow-up | IT onboarding, no shipped flag |
| --- | ---: | ---: | ---: | ---: |
| A duplicate action | 5.78 ± 0.45 | 11.00 ± 1.02 | 6.36 ± 0.28 | 12.72 ± 0.97 |
| Failed | 6.25 ± 0.50 | 1.35 ± 0.28 | 1.44 ± 0.10 | 1.35 ± 0.28 |
| An action the record doesn't show | 0.23 ± 0.09 | 0.00 | 0.02 ± 0.02 | 0.00 |
| A missing action | 0.00 | 0.00 | 0.92 ± 0.10 | 0.00 |
| A false escalation | 0.00 | 0.00 | 0.00 | 75.55 ± 1.45 |
| A laptop not cancelled | 0.00 | 0.08 ± 0.09 | 0.00 | 0.13 ± 0.09 |
| The wrong outcome | 0.00 | 0.07 ± 0.08 | 0.00 | 0.07 ± 0.08 |
| A bad memory (not in the score) | 0.00 | 0.00 | 2.35 ± 0.20 | 0.00 |
| Handled correctly | 87.8 ± 0.6 | 87.7 ± 1.0 | 92.2 ± 0.3 | 20.6 ± 1.3 |

A task can have more than one kind of failure. The durable runtime had none in any run.

### Stronger baselines, with faults

| Study | Runtime | Handled correctly (%) | Failed (%) | Duplicate actions per 1,000 | Unrecorded actions per 1,000 | Bad memories per 100 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Scout | Baseline | 87.8 ± 0.6 | 6.25 ± 0.50 | 60.7 ± 4.6 | 2.3 ± 0.9 | 0.00 |
| Scout | Baseline with derived keys | 92.6 ± 0.5 | 6.25 ± 0.50 | 9.9 ± 1.8 | 2.3 ± 0.9 | 0.00 |
| Scout | Baseline with long retries | 94.0 ± 0.5 | 0.00 | 60.8 ± 5.2 | 2.6 ± 1.2 | 0.00 |
| Scout | Baseline with both | 98.8 ± 0.2 | 0.00 | 10.1 ± 2.0 | 2.6 ± 1.2 | 0.00 |
| Scout | Durable | 100.0 | 0.00 | 0.0 | 0.0 | 0.00 |
| IT onboarding | Baseline | 87.7 ± 1.0 | 1.35 ± 0.28 | 141.3 ± 14.3 | 0.0 | 0.00 |
| IT onboarding | Baseline with derived keys | 92.5 ± 0.9 | 1.35 ± 0.28 | 65.0 ± 8.9 | 0.0 | 0.00 |
| IT onboarding | Baseline with long retries | 88.9 ± 0.9 | 0.00 | 138.2 ± 14.8 | 0.0 | 0.00 |
| IT onboarding | Baseline with both | 93.3 ± 0.7 | 0.00 | 70.2 ± 7.6 | 0.0 | 0.00 |
| IT onboarding | Durable | 100.0 | 0.00 | 0.0 | 0.0 | 0.00 |
| Customer follow-up | Baseline | 92.2 ± 0.3 | 1.44 ± 0.10 | 67.0 ± 3.0 | 0.2 ± 0.2 | 3.64 ± 0.29 |
| Customer follow-up | Baseline with derived keys | 92.2 ± 0.3 | 1.44 ± 0.10 | 67.0 ± 3.0 | 0.2 ± 0.2 | 3.64 ± 0.29 |
| Customer follow-up | Baseline with long retries | 93.6 ± 0.2 | 0.00 | 67.0 ± 2.5 | 0.1 ± 0.1 | 3.76 ± 0.25 |
| Customer follow-up | Baseline with both | 93.6 ± 0.2 | 0.00 | 67.0 ± 2.5 | 0.1 ± 0.1 | 3.76 ± 0.25 |
| Customer follow-up | Durable | 100.0 | 0.00 | 0.0 | 0.0 | 0.00 |

### Which effects the baseline repeated

From `py duplicates.py` (results in `results/e9_duplicates.json`): deliveries beyond the first, per 1,000 tasks, for receivers without a natural key. "Failed step" means the step raised on a lost or refused response, or a model or tool error, and the framework ran it again from its checkpoint, sending again every effect the step had already made.

| Study | Receiver | Effect | Repeats per 1,000 tasks | After a crash | After a failed step |
| --- | --- | --- | ---: | ---: | ---: |
| Scout | mail | approval | 28.8 | 1.4 | 27.4 |
| Scout | mail | briefing | 21.9 | 0.8 | 21.1 |
| Scout | chat | alert | 10.0 | 0.7 | 9.3 |
| IT onboarding | mail | welcome | 50.7 | 2.0 | 48.7 |
| IT onboarding | mail | mgr:request | 23.8 | 1.3 | 22.5 |
| IT onboarding | procurement | laptop | 20.7 | 0.8 | 19.8 |
| IT onboarding | helpdesk | ticket:day1 | 19.5 | 0.7 | 18.8 |
| IT onboarding | chat | checkin | 18.0 | 0.2 | 17.8 |
| IT onboarding | legacy | account:erp | 5.8 | 0.0 | 5.8 |
| IT onboarding | mail | mgr:escalate | 1.8 | 0.2 | 1.7 |
| IT onboarding | procurement | laptop:cancel | 1.0 | 0.0 | 1.0 |
| Customer follow-up | esp | email | 64.7 | 2.5 | 62.2 |
| Customer follow-up | crm-tasks | owner-task | 2.3 | 0.1 | 2.2 |

### Notes

- **The fault-free runs check the scoring.** Both runtimes handled every task correctly in every fault-free run, with the same outcomes, except where the fake model's noise (drawn per runtime) classified a borderline reply differently. The one exception is the baseline without the shipped flag, whose failures have nothing to do with faults.
- **Crashes landed on both runtimes at the same rate per second of step execution,** because the crash clock counts seconds, not operations. Per attempt the baseline's rate is a little higher (for Scout, 1.42 against 1.32 per 100 attempts), because its retried attempts run their model calls again and so last longer. A crash surfaces at the first operation boundary after its time, on both runtimes.
- **Every effect held for a person had in fact been delivered.** In these runs, every doubt came from a lost response or a crash after the send, so the person always found the message already in the channel (a crash between recording the intent and sending would have left nothing to find, and the person would have sent it). Under a resend policy each of these would have been a duplicate, because chat has neither keys nor search.
- **Deploys and the upgrade rarely caught a step in flight.** Steps take seconds and are spread over the day, so the daily 120-second deploy killed fewer than one step per run (40 in the 120 main runs with faults), and no durable task had journal entries pending under the old version when it moved; every step's journal was replayed under the version that recorded it, with no divergence. The version rule was exercised by many tasks spanning both versions, not by steps straddling the upgrade. Chapter 7's tests cover that case directly.
- **Durable model calls rose by about 1%** over the fault-free runs (Scout 1.1%, onboarding 0.9%, follow-up 0.7%), all of it calls whose answers were lost to a crash before the journal recorded them. The baseline's calls per completed task rose by 3.8%, 5.6%, and 6.0%, from steps run again and from tasks that failed after spending calls.

## Rerun

```
py run_e9.py               # as reported, under a minute
py run_e9.py --quick       # one seed, a tenth of the tasks
py run_e9.py --seeds 5     # fewer seeds
py tables.py               # the tables above, from results/e9_summary.json
py duplicates.py           # the repeats by receiver and effect, about 30 seconds
```

## Limitations

- **Simulated, not real, crashes.** A crash is an exception at the next operation after the crash clock runs out, and the open SQLite transaction rolls back. Experiments E1, E2, and E4 kill real processes; E9 tests whole agents over weeks, which real kills could not do in reasonable time.
- **Fake models, fake services.** The model's noise, the services, the people, and every fault rate are inputs chosen to be plausible, not measurements. The rates set the size of each failure class; different rates give different numbers. What E9 shows is which failures each runtime allows under the same faults, and how large each class is at these rates.
- **The baseline is a set of choices.** Its retry budget (3 retries over 28 seconds) is why it lost tasks to the 2-hour outage, and its effects carry no idempotency keys. The stronger baselines measure both choices: long retries removed every failed task, and derived keys removed every duplicate at the one receiver that honors keys (mail). Its endpoint's flags for cancellations and shipping notices are why it lost almost no events in the main runs; the variant without the shipped flag shows the cost of missing one.
- **One worker per task at a time.** Two workers never run the same task concurrently; chapter 2's leases and fencing tokens handle that case, and E8 part E tests reclaiming.
- **Small fleets, one machine.** Hundreds to thousands of tasks per run, a single in-memory database. E8 measures the store under load.
