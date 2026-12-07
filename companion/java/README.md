# Java versions of Algorithms 1.1, 3.1, and 4.1

The book presents its core mechanisms as algorithms and runs them in Python. This folder holds Java versions of three of them, for teams whose agents run on the JVM, with a test that interrupts each one the way a crash would, resumes it, and checks what ran twice and what did not.

## Numbering

| File | In the book |
| --- | --- |
| `CheckpointedLoop.java` | Algorithm 1.1, the checkpointed research loop (Sect. 1.6): `AgentState`, `CheckpointStore`, and the `run` loop. The store writes each task's state to a JSON file, replaced atomically, where the book's experiment commits a SQLite row. `run` is a method of `CheckpointedAgent`, with the model calls left abstract. |
| `StepJournal.java` | Algorithm 3.1, the journaled call (Sect. 3.4). |
| `EffectLedger.java` | Algorithm 4.1, executing an effect through the ledger, with the resend and hold policies of Algorithm 4.2 (Sect. 4.4). |
| `schema.sql` | The `agents`, `tasks`, `step_journal`, and `effects` tables of the reference schema (Sect. 2.4; printed abridged as Listing 2.1). |
| `ListingsTest.java` | The test: 24 checks, no test framework. Each check is labelled with the algorithm it tests. |

## What the test checks

- **Algorithm 1.1.** A run crashes in its third step. A fresh agent with the same checkpoint directory finishes the task without planning again or repeating the first two steps, and runs the crashed step once more.
- **Algorithm 3.1.** Two calls are journaled. A resumed journal answers them from the database without calling the model, returns the original answers, and sends the next call live. A different request on replay raises `ReplayDivergence`. A journal opened at a later sequence number replays only the rows after it.
- **Algorithms 4.1 and 4.2.** A finished effect is never sent twice. An effect in doubt is resent with the same key at a keyed receiver, held for review at an unkeyed receiver under `HOLD`, and resent under `RESEND`. A permanent error marks the effect failed, a failed effect is not retried, and a compensated one is not sent again.

## Running it

You need Java 21, PostgreSQL, and four jars from Maven Central in a `libs` folder: `jackson-databind`, `jackson-core`, and `jackson-annotations` (2.x), and the PostgreSQL JDBC driver. Create a scratch database first; the test drops and recreates its four tables.

```
createdb booktest
javac -cp "libs/*" -d out *.java
java -cp "out;libs/*" ListingsTest "jdbc:postgresql://127.0.0.1:5432/booktest?user=postgres" schema.sql
```

On Linux or macOS, use `out:libs/*` as the class path. The run ends with `ALL PASSED` and exit code 0, or lists the failures and exits with 1.

## Reference run

6 December 2026, Windows 11: Eclipse Temurin 21.0.13.1, Jackson 2.23.0, PostgreSQL JDBC 42.7.15, PostgreSQL 18.7. All 24 checks passed; the output is in `results/reference-run.log`. That log was recorded before the book's numbering changed, so its labels read `1.3`, `3.4`, and `4.3` where the test now prints Algorithm 1.1, Algorithm 3.1, and Algorithm 4.1 or 4.2.
