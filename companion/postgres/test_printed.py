"""Runs the two listings the book prints against a real PostgreSQL server.

printed/ holds Listing 2.1 (the core schema, abridged) and Listing 6.1 (the
memory record) exactly as the book prints them. The test creates a scratch
database, runs Listing 2.1, drops its first sketch of `memories`, runs
Listing 6.1 in its place, as chapter 6 says, and checks that the seven tables
and the indexes of `memories` exist.

    py test_printed.py "host=127.0.0.1 port=5432 user=postgres"

The argument is a libpq connection string without a database name. The test
creates a scratch database, booktest_printed, and drops it at the end. It
needs psycopg 3 (pip install "psycopg[binary]").
"""

import sys
from pathlib import Path

import psycopg

HERE = Path(__file__).parent
PRINTED = HERE / "printed"
DBNAME = "booktest_printed"
if "--help" in sys.argv or "-h" in sys.argv:
    print(__doc__)
    sys.exit(0)
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
BASE = ARGS[0] if ARGS else "host=127.0.0.1 port=5432 user=postgres"
DSN = f"{BASE} dbname={DBNAME}"

TABLES = ["agents", "tasks", "step_journal", "effects", "wake_conditions", "events", "memories"]
MEMORY_INDEXES = ["memories_current", "memories_by_task", "memories_by_site"]
MEMORY_COLUMNS = ["memory_key", "subject", "attribute", "value", "as_of", "written_at",
                  "source_site", "journal_seq", "manifest_ver", "retracted_at"]

failures = 0


def check(ok, what):
    global failures
    print(("PASS  " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        failures += 1


def src(name):
    return (PRINTED / name).read_text(encoding="utf-8")


def tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_schema = 'public' AND table_type = 'BASE TABLE'")}


def run(conn):
    conn.execute(src("listing_2_1.sql"))
    found = tables(conn)
    check(found == set(TABLES),
          "Listing 2.1: creates the seven tables " + ", ".join(TABLES)
          + ("" if found == set(TABLES) else f" (found {', '.join(sorted(found))})"))

    conn.execute("DROP TABLE memories")
    conn.execute(src("listing_6_1.sql"))
    found = tables(conn)
    check(found == set(TABLES),
          "Listing 6.1: replaces the first sketch of memories; the seven tables are there"
          + ("" if found == set(TABLES) else f" (found {', '.join(sorted(found))})"))
    columns = {r[0] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'memories'")}
    missing = [c for c in MEMORY_COLUMNS if c not in columns]
    check(not missing and "confidence" not in columns,
          "Listing 6.1: memories has the new record's columns, not the sketch's"
          + ("" if not missing else f" (missing {', '.join(missing)})"))
    indexes = {r[0] for r in conn.execute(
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'memories'")}
    for name in MEMORY_INDEXES:
        check(name in indexes, f"Listing 6.1: index {name} exists")


def main():
    with psycopg.connect(f"{BASE} dbname=postgres", autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {DBNAME}")
        admin.execute(f"CREATE DATABASE {DBNAME}")
        version = admin.execute("SHOW server_version").fetchone()[0]
    print(f"PostgreSQL {version}, psycopg {psycopg.__version__}, Python {sys.version.split()[0]}")
    try:
        with psycopg.connect(DSN, autocommit=True) as conn:
            try:
                run(conn)
            except Exception as e:
                check(False, f"stopped: {type(e).__name__}: {e}")
    finally:
        with psycopg.connect(f"{BASE} dbname=postgres", autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {DBNAME} WITH (FORCE)")
    print("ALL PASSED" if failures == 0 else f"{failures} FAILED")
    sys.exit(0 if failures == 0 else 1)


if __name__ == "__main__":
    main()
