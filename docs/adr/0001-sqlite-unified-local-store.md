---
status: accepted
---

# Unify Local Persistence into a Single SQLite Store

We collapsed the split persistence (`data/monitor.db` plus `data/history.json`) into a single path-configured SQLite store (`MonitorStore` in `db.py`) with a new `closed_bars_5m` table, removing global mutable paths (`db.PATH`, `server.CACHE`). On startup, if `closed_bars_5m` is empty and a valid version-2 `history.json` exists in the same data directory, `MonitorStore.init()` imports its closed bars once and renames the legacy file to `history.json.migrated` as a non-destructive backup.

## Considered Options

- **Keep `history.json` behind `MonitorStore`**: lower migration risk and human-readable file, but retains two storage engines, ad-hoc `.tmp -> replace` writes, and a 24-day disk truncation cap.
- **Move closed 5m bars into SQLite (`closed_bars_5m`)** *(chosen)*: unifies atomic WAL persistence across all 6 tables, retains full bar history on disk while keeping the in-memory working set capped at 24 trading days, and eliminates global cache paths across callers and tests.

## Consequences

- Operators inspecting raw 5-minute history query `closed_bars_5m` in `monitor.db` rather than opening `history.json`.
- Existing deployments keep a one-time `history.json.migrated` backup file in the data directory after upgrade; `.gitignore` and `.dockerignore` exclude it.
- All callers and tests construct `MonitorStore(data_dir)` explicitly; no module-level compatibility wrappers remain in `db.py`.
