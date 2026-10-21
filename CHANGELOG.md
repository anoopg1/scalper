# Changelog

Decisions not specified in the original brief.

## Stage 1 — 2026-10-21

- Pinned `kiteconnect==5.2.2` (latest). Its `place_order` / `modify_order` accept `market_protection` (`-1` = automatic, or 0–100 %).
- Prices are `Decimal` throughout and stored as TEXT in SQLite, so tick math is exact (e.g. 100.1 never floors to 100.05).
- The package sits at the top level and runs with `python -m kite_scalp`; there is no install step.
- The SQLite schema is versioned with `PRAGMA user_version`. It uses WAL with `synchronous=FULL` so state survives a crash. All tables Phase 1 needs are created now.
- Position-page rows (`trades`) store a frozen copy of the event's parameters at click time, so later edits cannot change them (rule 9).
- `DRY_RUN` accepts true/false/1/0/yes/no. Anything else, including empty, stops startup instead of guessing.
- `PROTECTION_MODE=bo` is refused at startup until it is implemented.
- FastAPI endpoints are async, so all DB/state access stays on the single event-loop thread.
- Tick size is a parameter (default 0.05). From Stage 2 it will come from each instrument's Kite `tick_size`.
- Auto quantity is returned in units (lots x lot size), which is what Kite's `quantity` field expects.
