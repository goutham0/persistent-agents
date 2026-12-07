# Chapter 6 companion: restoring and erasing memory

**Used in.** Chapter 6, section 6.8 (table 6.3).

Section 6.8 makes two claims about memory kept in a store of its own:

1. After the task database is restored to an earlier point, the memory store holds memories from a timeline that no longer exists. Algorithm 6.3 finds them by joining memories to the journal and the checkpoint. Retracting them is not enough: their keys must also be renamed, or the keyed insert silently drops the memories of the re-run steps.
2. A deleted memory comes back after a restore. A tombstone that keeps the key does not.

`restore_and_erase.py` tests both by doing them.

## Design

| Item | Setting |
| --- | --- |
| Agent | `experiments/e6/scout_memory.py` in staged mode: Scout with memories written in the same transaction as the step's checkpoint (Algorithm 6.1) |
| Memory store | A separate SQLite file (`mem.db`). The task database's own `memories` table is the outbox; a relay copies it to the store with `INSERT OR IGNORE` on the memory key (section 6.4) |
| Task | 12 steps; fake model with fixed latency (20 ms per call), a transient error on 1 summary call in 5 (the step is rewound and retried) |
| Backup | Each task is hard-killed once, after a uniformly random 0.2 to 0.7 s. The task database at that moment is the backup. The task then runs to completion and the relay copies its memories out |
| Restore | The task database is replaced by the backup, so the memory store is newer than execution. Three procedures, each from the same backup and a copy of the same store: `none` (resume and relay), `retract` (run the check of Algorithm 6.3, retract what it finds, resume, relay), `retract+rename` (the same, and rename each retracted key by appending `:orphaned:` and a label) |
| Erase | After the `retract+rename` run, one live memory of the task is erased in two copies of the store, by `DELETE` and by tombstone (content replaced, key kept, row retracted). The task database is restored from the backup again and the full procedure runs. Is there a live memory for the erased step afterwards? |
| Repetitions | 5 seeds x 100 tasks, 8 tasks at a time |
| Check | For every step of every finished task, compare the live (unretracted) memories in the store with the step's final verdict in the task's state |

Definitions, per step:

- **orphan**: a live memory that does not match the step's final conclusion
- **missing**: the final verdict calls for a memory and the store has no live memory with that claim

## Results

Run of 2026-12-06 on Windows 11, Python 3.14.6, SQLite 3.50.4, 12 logical CPUs. The run took 3.1 minutes. Full results, including every task, are in `results/restore_and_erase.json`.

| | none | retract | retract+rename |
| --- | --- | --- | --- |
| Memories flagged by Algorithm 6.3 | (not run) | 1,370 | 1,370 |
| Memories the final verdicts call for | 2,665 | 2,656 | 2,637 |
| Orphans | 1,304 | 0 | 0 |
| Missing | 606 | 639 | 0 |
| Tasks with at least one orphan or missing memory | 453 | 368 | 0 |

In 4 of the 500 tasks the kill came after the task had finished, so the backup was complete.

The counts of memories called for differ slightly between procedures because each re-run asks the fake model again. Algorithm 6.3 flags more memories than turn out to be orphans: a step that crashed after its model call but before its checkpoint replays the recorded answer and reaches the same conclusion. With renamed keys, the re-run step writes that memory again.

Erasure (498 tasks; in the other 2, the `retract+rename` run left no memory to erase):

| | Deleted | Tombstoned |
| --- | --- | --- |
| A memory for the erased step was live again after the restore | 353 | 0 |
| ... of which the backup had already checkpointed the step (248 tasks) | 248 | 0 |
| ... of which the step was re-run after the restore (250 tasks) | 105 | 0 |

## Rerun

```
py restore_and_erase.py            # as reported, about 3 minutes
py restore_and_erase.py --quick    # 1 seed x 6 tasks, a few seconds
```

The script exits with an assertion error if `retract+rename` leaves any orphan or missing memory, or if a tombstoned memory comes back.

## Limitations

- Only the task database is restored. The erasure log of Algorithm 6.4, which protects against restoring the memory store itself, is not exercised.
- The rebuild of missing memories from the journal (execution newer than memory) is not tested. Scout's state in this experiment does not keep the journal position of each finished step's answer, which the rebuild needs.
- The fake model and tools have fixed latency, and the memory store is a second SQLite file rather than a separate service. The point is where kills land relative to checkpoints and relays, not timing.
- One kill per task before the backup. Real restores can lose longer stretches of history; the procedure is the same.
