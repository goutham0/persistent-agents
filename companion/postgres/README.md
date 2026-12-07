# PostgreSQL code

The book prints two code listings, the core schema (Listing 2.1, abridged) and the memory record (Listing 6.1). The rest of its shared-store code appears as numbered algorithms or is described in a section. The experiments and the other companion folders run SQLite versions of that code, so this folder holds the PostgreSQL version and checks it against a real server:

- `printed/` holds Listings 2.1 and 6.1 exactly as the book prints them, and `test_printed.py` runs them.
- `listings/` holds the complete, runnable PostgreSQL and Python (psycopg 3) code behind the book's algorithms and sections, one file per piece, including the full schema that Listing 2.1 abridges. `test_listings.py` runs each file and checks that it does what the book says.

The file names in `listings/` keep an older numbering, so they do not match the book's numbers. The table below maps each file to the Listing, Algorithm, or section that presents it.

## Numbering

| File | In the book |
| --- | --- |
| `printed/listing_2_1.sql` | Listing 2.1, as printed (abridged) |
| `printed/listing_6_1.sql` | Listing 6.1, as printed |
| `listings/listing_2_1.sql` | Listing 2.1 in full: the seven tables with their check constraints, timestamps, and comments (Sect. 2.4) |
| `listings/listing_2_2.sql` | Algorithm 2.1, procedure Claim (Sect. 2.5) |
| `listings/listing_2_3.py` | Algorithm 2.1: the worker loop and the fenced Save (Sect. 2.5) |
| `listings/listing_3_1.py` | Scout's task state with its version number (Sect. 3.2; versions in Sect. 3.7.1) |
| `listings/listing_3_2.py` | Algorithm 3.1, the journaled call (Sect. 3.4) |
| `listings/listing_3_3.py` | Algorithm 3.2, Scout's research task with a journal (Sect. 3.4) |
| `listings/listing_4_2.py` | Algorithm 4.1, with the resend and hold policies of Algorithm 4.2 (Sect. 4.4) |
| `listings/listing_4_4.py` | The transactional outbox and its relay (Sect. 4.6) |
| `listings/listing_4_5.py` | Compensation from the ledger's done rows (Sect. 4.6) |
| `listings/listing_5_3.py` | Algorithm 5.1, `wait_for` (Sect. 5.4) |
| `listings/listing_5_4.py` | Algorithm 5.2, `on_event` (Sect. 5.4) |
| `listings/listing_5_5.py` | The approval wait with reminders and escalation (Sect. 5.5) |
| `listings/listing_6_1.sql` | Listing 6.1, with a comment on each group of columns (Sect. 6.3) |
| `listings/listing_6_2.py` | Algorithm 6.1, the staged memory write (Sect. 6.4) |
| `listings/listing_6_3.sql` | Algorithm 6.2, valid-time recall (Sect. 6.5) |
| `listings/listing_6_4.sql` | Corroboration, Eq. (6.7) (Sect. 6.6) |
| `listings/listing_6_5.sql` | Algorithm 6.3, lines 1 and 2: memories that execution no longer stands behind (Sect. 6.8) |
| `listings/listing_6_6.sql` | Algorithm 6.4, tombstoned erasure (Sect. 6.8) |
| `listings/listing_7_1.sql` | The `manifests` table and the `manifest_ver` columns of tasks and effects (Sect. 7.3) |
| `listings/listing_7_3.py` | Algorithm 7.1, choosing the version for the next step (Sect. 7.4) |
| `listings/listing_7_4.sql` | The query that groups memories by attribute, key, version, and value type (Sect. 7.5) |
| `listings/listing_8_1.sql` | Partial indexes and a claim statement per branch (Sect. 8.3.1) |
| `listings/listing_8_2.sql` | The query that groups suspended tasks by what they wait for (Sect. 8.4) |
| `listings/listing_8_3.sql` | Journal compaction (Sect. 8.5) |
| `listings/listing_8_4.sql` | The two stuck-task queries (Sect. 8.7) |
| `listings/listing_8_5.py` | Algorithm 8.1, the budget check before each live model call (Sect. 8.7) |

## What the tests check

`test_printed.py` runs printed Listing 2.1, drops its first sketch of `memories`, runs printed Listing 6.1 in its place, as chapter 6 says, and checks that the seven tables, the new columns of `memories`, and its three indexes exist.

`test_listings.py` labels each check with the Listing, Algorithm, or section it tests:

| Book | Checks |
| --- | --- |
| Listing 2.1, Algorithm 2.1 | The schema is created. A task is claimed with its checkpoint, a live lease blocks a second claim, and an expired one does not. The old owner's save raises `LeaseLost` and changes nothing. Six workers claiming at once get each of 60 tasks exactly once. `work_forever` lets a task go on `LeaseLost` and carries on. |
| Algorithms 3.1 and 3.2, Sect. 3.3 | Replay answers from the journal, a changed request raises `ReplayDivergence`, `start_seq` skips covered entries, and a stale worker fails on the primary key. Scout's research loop, crashed in the middle of a step, resumes without asking the model or the tools again for what the journal holds. The claim in section 3.3 about PostgreSQL storage is measured: updates that change a large value grow its TOAST table, and updates of other columns do not. |
| Algorithms 4.1 and 4.2, Sect. 4.6 | The ledger's paths: done, in doubt at a keyed receiver, held, resent, failed, compensated. The outbox commits with the checkpoint, queues nothing once the lease is lost, and a relay that crashes in the middle of a batch sends it again with the same keys. Compensations run newest first, and one that crashes halfway is finished without repeating any undo. |
| Algorithms 5.1 and 5.2, Sect. 5.5 | An event before the wait, during it, twice, and after the deadline. A wait that times out. 300 races between `wait_for` and `on_event` with the advisory lock, and 300 with the lock taken out of both. Reminders and escalation under replay. |
| Listing 6.1, Algorithms 6.1 to 6.4, Sect. 6.6 | Staged memory writes commit with the checkpoint and only once. Valid-time and audit queries. With 60,000 claims, the recall and corroboration queries use the index. The restore check flags exactly the orphans. Erasure logs a hash, redacts the journal, and leaves a tombstone that a replayed step cannot overwrite. |
| Sects. 7.3 and 7.5, Algorithm 7.1 | The schema change works on a store that already has tasks. The version chosen for the next step under pin, at_wake, at_boundary, and an approaching retirement. The drift query, including rows whose value is a JSON scalar or JSON null. |
| Sects. 8.3.1, 8.4, 8.5, and 8.7, Algorithm 8.1 | The timer branch of the claim takes a batch of due tasks and is served by its partial index. The waiting query. Journal compaction that keeps the entries memories point to. The two stuck-task queries. Budgets that stop live calls and never stop replay. |

The test supplies only what the files leave to their surroundings: fake models and senders, the claim query of `listing_2_2.sql` in place of `CLAIM = "..."` in `listing_2_3.py`, the save extended with a status and a timer (line 8 of Algorithm 5.1), the `asdict` import that `listing_3_3.py` uses, and the tables that `listing_4_4.py` and `listing_6_6.sql` define in comments.

## Running it

You need PostgreSQL (11 or later, for `hashtextextended`) and psycopg 3. The argument is a connection string without a database name; each test creates a scratch database (`booktest_printed`, `booktest_listings`) and drops it at the end.

```
pip install "psycopg[binary]"
py test_printed.py "host=127.0.0.1 port=5432 user=postgres"
py test_listings.py --quick "host=127.0.0.1 port=5432 user=postgres"
py test_listings.py "host=127.0.0.1 port=5432 user=postgres"
```

`test_printed.py` takes a few seconds. `--quick` runs 50 races instead of 300 and finishes in under a minute; the full run takes about two. Each run ends with `ALL PASSED` and exit code 0, or lists the failures and exits with 1.

## Reference run

6 December 2026, Windows 11: PostgreSQL 18.7, psycopg 3.3.9, Python 3.14.6. All 76 checks of `test_listings.py` passed; the output is in `results/reference-run.log`. That log was recorded before the book's numbering changed, so its check labels carry the numbers in the file names (`2.2` for `listing_2_2.sql`, for example) instead of the book's numbers; the table above maps them. With the lock, no race lost a wake-up in any run. Without it, four full runs lost 272, 249, 274, and 233 of 300. `test_printed.py` passes its 6 checks on the same setup.

The first run found three problems in the code, all since fixed in these files: the staged write (`listing_6_2.py`) stored a note's value as JSON null rather than SQL NULL; the partial index in `listing_6_1.sql` could not serve valid-time recall (`listing_6_3.sql`), which must also see retracted claims; and `listing_7_1.sql` added `tasks.manifest_ver` as `NOT NULL` in one statement, which fails on a table that already has tasks. `listing_6_6.sql` also gained a comment that defines its `erasures` table.

## What it does not show

The tests check behavior on one server and one machine. They do not measure throughput: the capacity numbers in chapter 8 come from experiment E8, which ran on SQLite. The race counts without the lock depend on timing and will differ on your machine; with the lock, any lost wake-up is a failure. `listing_6_6.sql` is a script with `BEGIN` and `COMMIT`; from Python, run its statements one at a time inside a transaction, because psycopg will not send several statements with parameters in one call.
