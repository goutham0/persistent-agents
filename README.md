# Persistent Agents: companion code and results

Code, experiments, and reference results for the book *Persistent Agents: Durable Execution, Memory, and Identity for Long-Running LLM Agents* by Goutham Vemula.

Every number in the book comes from a program in this repository. The programs crash agents on purpose, by killing their processes in the middle of a step, and then check, against records the agent cannot touch, what was lost, repeated, or decided twice.

Everything except `companion/java` and `companion/postgres` runs on a laptop with Python and nothing else. The code uses only the standard library, keeps its data in SQLite, and calls no model provider: fake models and a simulated world stand in for both, so a run costs nothing and repeats from its seeds.

## Layout

| Folder | What it holds | Book |
| --- | --- | --- |
| `companion/ch03` | Step journal and the pull-the-plug test (experiment E3) | Sect. 3.8 |
| `companion/ch04` | Effect ledger and its pull-the-plug test | Sect. 4.8 |
| `companion/ch05` | Suspend-and-wake and the pull-the-plug test for a task that waits | Sect. 5.7 |
| `companion/ch06` | Restoring and erasing memory | Sect. 6.8 |
| `companion/java` | Java versions of Algorithms 1.1, 3.1, and 4.1 (with the policies of 4.2) and a crash-and-resume test; needs Java 21 and PostgreSQL | Sects. 1.6, 3.4, 4.4 |
| `companion/postgres` | Listings 2.1 and 6.1 as printed, and the full PostgreSQL code behind the algorithms and queries of Chaps. 2 to 8, with tests that run each file; needs PostgreSQL and psycopg 3 | Chaps. 2 to 8 |
| `experiments/e1` | Crash loss in stateless and checkpointed agents | Sects. 1.6, 3.6 |
| `experiments/e2` | How often to save, and in what form | Sects. 3.3, 3.6 |
| `experiments/e4` | Exactly-once side effects under crashes | Sect. 4.5 |
| `experiments/e5` | What waiting for days costs | Sects. 5.3, 5.6 |
| `experiments/e6` | Memory through crashes (part A) and over six months (part B) | Sects. 6.4 to 6.7 |
| `experiments/e7` | What a shadow run catches | Sect. 7.7 |
| `experiments/e8` | What a fleet asks of its store | Sects. 8.2 to 8.6 |
| `experiments/e9` | Three agents, four simulated weeks, two runtimes | Chap. 9 |

Each folder has its own README with the design, the results of the reference run, the commands to rerun it, and its limitations. The reference results are in each folder's `results/` (and `results-b/` or `results-c-*/` where an experiment has more parts), next to the log of the run that produced them.

## Rerunning an experiment

You need Python 3. The reference runs used Python 3.14.6 with its bundled SQLite 3.50.4 on Windows 11 (Appendix A of the book describes the machine).

Change to a folder and run the smoke test first. It finishes in about a minute and writes to `results-quick/`:

```
py run_e1.py --quick
```

Then run the full experiment with no flag and compare its summary with the folder's README. Every script takes `--help`. On Linux or macOS, use `python3` in place of `py`.

Your numbers will not match the book's digit for digit: the operating system's scheduler decides how far each task gets before a kill, and machines differ. Counts and ratios should land close to the reported values, usually inside the printed intervals; absolute times will differ more.

## License

Copyright 2026 Goutham Vemula. The code and the results are released under the Apache License 2.0 (see `LICENSE`).

## Citing

If you use this code or these results, please cite the book:

> Goutham Vemula. *Persistent Agents: Durable Execution, Memory, and Identity for Long-Running LLM Agents.* 2026.
