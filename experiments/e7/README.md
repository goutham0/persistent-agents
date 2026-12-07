# Experiment E7: what does a shadow run catch?

**Used in.** Chapter 7, section 7.7 (tables 7.1 to 7.4, figure 7.1). Algorithm 7.2 and the shadow journal described in section 7.6 are taken from this code.

A shadow run replays recorded Scout tasks under a candidate version of the agent and compares what the candidate would have done with what the agent did. Which planted regressions does it catch, how often does it raise a false alarm, and how large must the sample be? The two model versions are fake, so the regressions and the noise are known exactly. Nothing here needs paid model calls. (The scripts and result files keep the `e7a` name from an earlier draft.)

## Design

| Item | Setting |
| --- | --- |
| Agent | `shadow_scout.py`: one Scout step reads a page, asks the model whether it matters, and if so asks for a summary, raises an alert for severity 0.5 or more, and remembers the price on pricing pages. The same `run_step` runs live and in shadow runs |
| Corpus | 3,000 finished tasks of 12 steps, recorded live under manifest version 3 in a SQLite step journal, with effects and memories, and a checkpoint per step that keeps the step's journal range |
| Pages | Kind: pricing 40%, changelog 25%, blog 20%, review 15%. 5% not in English. 30% report a change, with a true severity drawn from Beta(2, 4). 15% are ambiguous |
| Fake model | Reads the page's features, not text. Says whether the page matters wrongly 10% of the time on ambiguous pages and 0.3% otherwise; adds noise to severity (sd 0.05); misreads the price 1% of the time. Every call draws fresh noise, so two runs of one version disagree |
| Candidates | Version 4 with no change (`none`), or with one planted regression: `price-format` (the price comes back as the string "$18" instead of the number 18), `severity-shift` (every severity 0.03 higher), `rare-language` (on non-English pages that changed, says "doesn't matter" half the time), `alert-route` (alerts about review pages go to #general), `extra-fetch` (on 3% of steps, asks to read the page's archive before deciding) |
| Shadow run | Sample n finished tasks (25, 50, 100, 200, 400, 800, 1,600). Replay every step from the checkpoint before it, under the candidate and, as the A/A arm, under version 3 again. Tools answer from the record (section 7.6; Algorithm 7.2, line 3); a tool request the record lacks ends the step as off-record. Effects and memories are captured, not made |
| Fields | Decisions: `matters`, `alert` (where both runs judged the page to matter), `price` (where both remembered one). Score: `severity` (difference from the record, where both judged the page to matter). Contract fields: `route` (where both alerted), `price_type`, `tools` (the tool requests, in order) |
| Detectors | `any-change`: any field differs anywhere. `threshold-5%`, `threshold-10%`: more than that share of steps differ in any decision or contract field. `vs-A/A-decisions`: contract fields flag on any change; each decision flags if the candidate differs from the record more often than the A/A arm does (one-sided Fisher exact test). `vs-A/A`: the same plus the severity score (two-sided Welch test on the mean difference). `vs-A/A-slices`: the same, with each decision and the score also tested within each page kind and each language. Significance 0.01, Bonferroni-corrected over the tests of each detector |
| Repetitions | 300 shadow runs for every sample size and candidate. Within a run, every candidate and the A/A arm replay the same sampled tasks |
| Statistics | Detection rate with a 95% Wilson interval (for 0 of 300, the upper bound is 1.3%) |

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs, 11 worker processes. The run took about 4 minutes. Full results are in `results/e7a_summary.json` (summary) and `results/e7a_trials.json` (every shadow run).

### How many steps each regression can change

Estimated by simulating 400,000 pages under version 3 (`make_page` and `FakeModel` from `shadow_scout.py`):

| Candidate | Steps it can change |
| --- | --- |
| price-format | 12.3% (pricing pages judged to matter) |
| severity-shift | 30.7% (every page judged to matter) |
| rare-language | 0.8% (half of the non-English pages judged to matter) |
| alert-route | 0.7% (review pages where both runs alert; 0.9% where one run alerts) |
| extra-fetch | 3% |

### How much version 3 disagrees with itself

Measured over the A/A arms at 1,600 tasks (300 runs):

| Field | Compared | Differ |
| --- | --- | --- |
| matters | 5,760,000 steps | 3.10% |
| alert (both judged the page to matter) | 1,677,499 | 7.06% |
| price (both remembered one) | 662,111 | 1.51% |
| route, price_type, tools | | 0 |
| any decision or contract field | 5,760,000 steps | 5.31% |
| severity difference from the record | 1,677,499 pairs | mean -0.0005, sd 0.0705 |

With the `severity-shift` candidate, the mean severity difference from the record was +0.0294 (sd 0.0707).

Model calls per replayed task: 15.69 for each arm (12 assessments plus a summary for each page judged to matter).

### Detection rate (percent of 300 shadow runs)

Columns are the number of tasks replayed per shadow run.

| Detector | Candidate | 25 | 50 | 100 | 200 | 400 | 800 | 1,600 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| any-change | none | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| any-change | price-format | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| any-change | severity-shift | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| any-change | rare-language | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| any-change | alert-route | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| any-change | extra-fetch | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| threshold-5% | none | 48.7 | 54.3 | 67.3 | 69.7 | 83.7 | 92.3 | 99.3 |
| threshold-5% | price-format | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| threshold-5% | severity-shift | 62.3 | 68.3 | 81.0 | 92.3 | 94.0 | 100.0 | 100.0 |
| threshold-5% | rare-language | 66.7 | 80.3 | 94.0 | 96.3 | 100.0 | 100.0 | 100.0 |
| threshold-5% | alert-route | 72.7 | 82.3 | 92.3 | 98.0 | 100.0 | 100.0 | 100.0 |
| threshold-5% | extra-fetch | 98.3 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| threshold-10% | none | 0.3 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| threshold-10% | price-format | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| threshold-10% | severity-shift | 0.3 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| threshold-10% | rare-language | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| threshold-10% | alert-route | 0.7 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| threshold-10% | extra-fetch | 8.3 | 6.3 | 1.7 | 0.0 | 0.0 | 0.0 | 0.0 |
| vs-A/A-decisions | none | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| vs-A/A-decisions | price-format | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A-decisions | severity-shift | 0.0 | 0.0 | 0.0 | 0.3 | 1.7 | 4.0 | 16.0 |
| vs-A/A-decisions | rare-language | 0.0 | 0.0 | 0.7 | 1.7 | 9.7 | 39.7 | 86.7 |
| vs-A/A-decisions | alert-route | 87.0 | 99.3 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A-decisions | extra-fetch | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A | none | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| vs-A/A | price-format | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A | severity-shift | 42.0 | 89.3 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A | rare-language | 0.0 | 0.0 | 0.7 | 1.7 | 9.7 | 39.7 | 86.7 |
| vs-A/A | alert-route | 87.0 | 99.3 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A | extra-fetch | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A-slices | none | 0.3 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| vs-A/A-slices | price-format | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A-slices | severity-shift | 19.7 | 70.3 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A-slices | rare-language | 1.0 | 0.7 | 9.7 | 51.0 | 96.7 | 100.0 | 100.0 |
| vs-A/A-slices | alert-route | 87.0 | 99.3 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| vs-A/A-slices | extra-fetch | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |

The `none` row is the false-alarm rate.

## Rerun

```
py run_e7a.py            # as reported, about 4 minutes
py run_e7a.py --quick    # 300-task corpus, 2 sample sizes, 10 runs each
```

The script exits with an assertion error if any A/A arm changes a contract field.

## Limitations

- The models are fake. The noise levels, and the size and reach of each regression, are inputs chosen to be plausible, not measurements of real models. How noisy a particular hosted model is depends on the model and the agent's traffic, and the A/A arm measures it on your own tasks. What E7 establishes is how the comparison method and the sample size determine what a shadow run can see, for regressions of a stated size.
- A real model reads page text. Here it reads the page's features, so a candidate cannot misread a page in ways the features don't describe.
- Steps are replayed one at a time from their checkpoints, so differences that build up across steps (a plan that drifts) are out of reach, as section 7.6 says.
- The slices are known in advance (page kind and language). A regression in a slice nobody defined is found only by the whole-sample test.
- The decision rule is a significance test with a Bonferroni correction. A real rollout would also set a minimum size of difference worth acting on; with very large samples, a test finds differences too small to matter.
