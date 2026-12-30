# Database Reset and Initialization Guide

## Supported Strategy

The project supports one database upgrade path: stop the service, optionally
back up the SQLite file, reset it, and initialize a fresh database from
[`models/schema.py`](../../models/schema.py).

The application does not maintain schema versions or perform in-place schema
conversion during startup. `Database.initialize()` installs the complete
current schema and idempotent built-in seeds into an empty database.

## Before Resetting

1. Stop every application process using the database.
2. Confirm the target file is under `data/db/`.
3. Export any business data that must be retained.
4. Decide whether to keep a file backup for manual inspection.

The reset utility rejects directories, symbolic links, files outside
`data/db/`, and databases with active SQLite WAL/SHM sidecars.

## Dry Run

Inspect the target without changing it:

```bash
python tools/reset_database.py data/db/arthas.db
```

The command prints the resolved path and reports `"dry_run": true`.

## Reset an Existing Database

Reset and keep a timestamped backup:

```bash
python tools/reset_database.py data/db/arthas.db --confirm --backup
```

Reset without a backup only when data loss is explicitly accepted:

```bash
python tools/reset_database.py data/db/arthas.db --confirm
```

After removing the selected file, the utility calls
`Database.for_path(...).initialize()`. This creates all authoritative tables,
indexes, and built-in seed rows in one transaction.

## Empty-Database Initialization

For a new deployment, point `DB_FILE` at a non-existent file under `data/db/`
and start the application. The server calls `Database.initialize()` before
registering runtime services. Task Center and diagnosis modules consume those
schema-owned tables and do not create or reshape them.

## Validation

After initialization, verify that:

- required tables match [`docs/references/database-schema.md`](database-schema.md);
- removed legacy tables are absent;
- built-in diagnosis capabilities and script templates exist;
- running initialization again does not duplicate seed rows.

Use the database authority tests for this verification:

```bash
python -m pytest tests/test_database_authority_schema.py -q
```

## Rollback

Rollback means stopping the service and restoring an explicitly created backup
file. The project does not synthesize reverse migrations. A backup created by
the reset utility is only a recovery artifact; it is not automatically made
compatible with newer application code.
