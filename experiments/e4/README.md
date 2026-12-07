# Experiment E4: do side effects happen exactly once when an agent crashes?

**Question.** When a Scout task is hard-killed at random and restarted until it finishes, how many of its side effects reach the outside world more than once? How do sending with no key, with a key made fresh on every attempt, with a key derived from the task and step, and with the effect ledger compare, against a receiver that honors idempotency keys and one that ignores them? What does each policy for the ledger's in-doubt case (resend, hold, reconcile) cost? And what changes when the receiver forgets keys before a crashed task comes back (part C)?

**Used in.** Chapter 4, section 4.5 (table 4.3, figure 4.1); part C also in section 10.2.4.

## Design

| Item | Setting |
| --- | --- |
| Task | Scout's research loop from chapter 3: 1 planning call, then 12 steps of fetch, assess, and (for sources that matter) alert and summarize; a briefing at the end. Every third source matters, so every task has exactly 5 effects: alerts at steps 0, 3, 6, and 9, and the briefing |
| Decisions | Every variant uses chapter 3's step journal, so decisions never change after a crash. The variants differ only in how they perform effects |
| Model | Deterministic fake, 20 ms per call |
| Receiver | A fake message service inside the harness, on a local HTTP port, so it keeps running when an agent is killed. A request in flight when its agent dies still completes on the service side: the action happens, but the caller never hears back. 15 ms per request |
| Receivers | `keyed` honors the `Idempotency-Key` header (a repeated key returns the first response and delivers nothing; a concurrent repeat waits for the first). `plain` ignores it. `plain-lag` ignores it, and its lookup shows a message only 1 s after delivery (part B) |
| Variants | `naive` (no key), `key-random` (a new random key on every attempt), `key` (key derived from task and step), `ledger` (Algorithm 4.1), and on the plain receiver `ledger-resend`, `ledger-hold`, and `ledger-reconcile` (the policies of Algorithm 4.2; reconcile asks the receiver whether the message exists and sends only if it does not) |
| Crash model | Hard kill (`TerminateProcess` on Windows) after an exponential delay with mean MTBF, measured from the moment the agent reports ready |
| Crash levels | MTBF = T and T/4, where T = 0.806 s is the median crash-free task time; plus a crash-free baseline |
| Repetitions | 5 seeds x 100 tasks per configuration and crash level (20 per seed in the baseline). Every configuration sees the same kill schedule |
| Metrics | Duplicates: deliveries beyond the first, per 1,000 tasks. Tasks with at least one duplicate. Held: effects the ledger marked `unknown` for a person, and how many of those had in fact been delivered. Missing: effects never delivered. Effect latency: mean time per completed effect |
| Statistics | Mean of per-seed means with a 95% confidence interval (Student's t, 4 degrees of freedom) |

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 8 parallel workers. The main run took 23.7 minutes. Full numbers are in `results/e4_summary.json` and `results/e4_tasks.csv`.

Every task in every configuration finished. Crashes per task were 1.04 to 1.07 at MTBF = T and 4.41 to 4.70 at MTBF = T/4.

### Duplicates per 1,000 tasks (5 effects per task)

The most duplicates in a single task were 3 at MTBF = T and 7 at T/4 (no key and random key), and 5 at T/4 for the resend policy.

| Receiver | How effects are sent | MTBF = T | Tasks with a duplicate | MTBF = T/4 | Tasks with a duplicate |
| --- | --- | --- | --- | --- | --- |
| honors keys | no key | 232 ± 10 | 19.0% | 1,048 ± 82 | 60.8% |
| honors keys | new random key per attempt | 256 ± 81 | 21.4% | 1,026 ± 114 | 61.2% |
| honors keys | key derived from task and step | 0 | 0% | 0 | 0% |
| honors keys | effect ledger | 0 | 0% | 0 | 0% |
| ignores keys | no key | 236 ± 32 | 21.0% | 1,020 ± 111 | 59.8% |
| ignores keys | ledger, resend when in doubt | 126 ± 32 | 11.4% | 526 ± 148 | 39.2% |
| ignores keys | ledger, hold when in doubt | 0 | 0% | 0 | 0% |

### What the hold policy leaves for a person

| MTBF | Held per 1,000 tasks | Tasks with a held effect | Held effects that had in fact been delivered |
| --- | --- | --- | --- |
| T | 206 | 92 of 500 | 64 of 103 (62%) |
| T / 4 | 840 | 302 of 500 | 201 of 420 (48%) |

No effect was silently lost in any configuration. Under the hold policy, every effect that never reached the receiver is one of the held effects, marked `unknown` in the ledger and waiting for a person.

### Latency per effect (crash-free baseline)

| Variant | ms per effect |
| --- | --- |
| no key | 26.6 ± 1.0 (keys honored), 26.2 ± 1.3 (keys ignored) |
| derived key | 25.9 ± 1.2 |
| effect ledger | 29.6 ± 1.7 (keys honored), 29.5 ± 0.8 (resend), 30.0 ± 1.8 (hold) |

The ledger adds about 3.5 ms per effect: one insert and one update, each committed with SQLite's default durability.

### Part B: the reconcile policy

Run of 2026-12-06, same machine, 6.4 minutes, with `--ideal-t 0.8062` so the kill schedule matches the main run. Full numbers are in `results-b/e4_summary.json` and `results-b/e4_tasks.csv`.

| Receiver | How effects are sent | MTBF = T | Tasks with a duplicate | MTBF = T/4 | Tasks with a duplicate |
| --- | --- | --- | --- | --- | --- |
| ignores keys | ledger, ask the receiver when in doubt | 0 | 0% | 0 | 0% |
| ignores keys, lookup 1 s behind | ledger, ask the receiver when in doubt | 120 ± 37 | 11.2% | 442 ± 67 | 33.0% |

Crashes per task were 1.07 and 1.08 at MTBF = T, and 4.55 and 4.56 at T/4. Nothing was held and nothing was missing.

Reconcile removes every duplicate when the receiver's lookup sees its own latest write. When the lookup lags delivery by one second, a restarted agent asks before the message is visible, is told it does not exist, and sends it again: about 0.1 duplicates per crash, close to the resend policy (0.12). Reconcile only looks up effects that are in doubt, so its crash-free latency is the ledger's.

### Part C: a receiver that forgets keys

Real receivers keep idempotency keys only for a while (Stripe: at least 24 hours). A Scout task that crashes on Friday evening and resumes on Monday resends with a key the receiver has already forgotten. Part C compresses that into seconds:

- `keyed-ttl` honors keys like `keyed`, but forgets each key 1 s after it first answered it (`--retain-s 1`, standing for a day).
- A killed task is restarted only after a gap: 2 s (`--restart-gap 2`, longer than the retention, like a weekend) or 0.5 s (`--restart-gap 0.5`, so the restart can land on either side of the retention).
- Variants: `key` (derived key, no ledger), `ledger` (resend with the same key when in doubt), and `ledger-hold-old` (resend with the key while the intent is younger than the retention, and hold the effect for a person once it is older: line 1 of Algorithm 4.2).

Everything else is as in the main run, including `--ideal-t 0.8062`, so the kill schedule is the same. Full numbers are in `results-c-gap2/` and `results-c-gap0.5/`.

**Restart after the receiver forgot (gap 2 s).** Run of 2026-12-06, 46.5 minutes.

| How effects are sent | MTBF = T | Tasks with a duplicate | MTBF = T/4 | Tasks with a duplicate |
| --- | --- | --- | --- | --- |
| key derived from task and step | 284 ± 67 | 23.4% | 1,002 ± 174 | 59.2% |
| ledger, resend with the key when in doubt | 128 ± 48 | 10.6% | 508 ± 116 | 38.0% |
| ledger, hold once the intent is older than the retention | 0 | 0% | 0 | 0% |

Duplicates per 1,000 tasks (5 effects per task). Crashes per task were 1.07 to 1.13 at MTBF = T and 4.40 to 5.13 at T/4.

Once the receiver has forgotten the key, a derived key protects nothing: 0.25 and 0.23 duplicates per crash, the same as sending no key in the main run. The ledger with resend falls back to its rate at a receiver that ignores keys (0.12 and 0.11 per crash; 126 and 526 per 1,000 tasks in the main run). Holding old intents removed every duplicate. It held 184 and 1,196 effects per 1,000 tasks (92 and 598 effects) for a person, of which 56 (61%) and 231 (39%) had in fact been delivered. The effects that were never delivered (36 and 367) are exactly the held ones that had not been delivered: nothing was lost silently.

**Restart on either side of the retention (gap 0.5 s).** Run of 2026-12-06, 32.6 minutes. This run shared the machine with another long experiment, and it shows: at MTBF = T, crashes per task rose to 1.49 to 2.05 (1.04 to 1.13 in every other run) and the mean time per effect to 60 to 93 ms (about 30 ms otherwise). Because a restart that takes longer to start lands later, after the receiver has forgotten more keys, this part depends on machine load, and its numbers are indicative only.

| How effects are sent | MTBF = T | MTBF = T/4 |
| --- | --- | --- |
| key derived from task and step | 160 ± 231 | 354 ± 528 |
| ledger, resend with the key when in doubt | 278 ± 91 | 72 ± 22 |
| ledger, hold once the intent is older than the retention | 0 (432 held) | 0 (126 held) |

The hold policy again had no duplicate and lost nothing silently (104 and 24 undelivered effects, all among the held ones). The other two variants sit between the never-forget and the always-forgotten cases, with wide intervals. A rerun on an idle machine is needed before these numbers are used.

The machine during part C. Part C ran after the main run, on the same laptop, while another experiment kept long-waiting agents open; they used little CPU (total load about 33% including E4). The gap-2 run's crash counts stayed close to the main run's, so its kill schedule was little affected. Effect latencies in part C are not comparable with the main run's and are not reported.

## Rerun

```
py run_e4.py --ratios 1 0.25        # main run, about 24 minutes
py run_e4.py --configs plain/ledger-reconcile plain-lag/ledger-reconcile \
             --ratios 1 0.25 --ideal-t 0.8062 --out results-b      # part B
py run_e4.py --configs keyed-ttl/key keyed-ttl/ledger keyed-ttl/ledger-hold-old \
             --ratios 1 0.25 --ideal-t 0.8062 --retain-s 1 --restart-gap 2 \
             --out results-c-gap2                                   # part C, about 47 minutes
py run_e4.py --configs keyed-ttl/key keyed-ttl/ledger keyed-ttl/ledger-hold-old \
             --ratios 1 0.25 --ideal-t 0.8062 --retain-s 1 --restart-gap 0.5 \
             --out results-c-gap0.5                                 # part C, about 33 minutes
py run_e4.py --quick                # smoke test, under a minute
```

Run part C on an otherwise idle machine: how long a restarted agent takes to start decides whether it comes back before or after the receiver forgets.

`--ideal-t` reuses T from the main run, so part B sees exactly the same kill schedule as the main run (kill delays are seeded by seed, task, and crash level).

The harness log contains `ConnectionResetError` tracebacks from the HTTP server. They are expected: they are printed when an agent is killed while the server is reading its request, and they do not affect the results.

## Limitations

- The receiver is in-process and fast (15 ms). Real APIs are slower, which widens the in-flight window, so real duplicate rates without protection would be higher per crash, not lower.
- Crashes are far more frequent than in production, to make rare events countable. The ratios between variants are the result; the absolute rates are not a forecast.
- In the main run and part B, the keyed receiver remembers keys forever. Part C models one that forgets them, with a day of retention compressed into one second and a weekend into two; it tests the order of events (the restart comes after the receiver forgot), not real retention periods or the clock skew between agent and receiver that real ones add.
- SQLite on a laptop SSD. On PostgreSQL over a network, each ledger commit costs more, so the ledger's latency overhead is larger in absolute terms, though still small next to an API call or a model call.
