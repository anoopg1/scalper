# Changelog

Decisions not specified in the original brief.

## Stage 2 — 2026-10-22

- Login: `/login` redirects to Kite, and `/login/callback` exchanges the request token. You can also paste a request token by hand.
- The access token is stored in SQLite (`data/`, gitignored), in plain text on this machine.
- The token expires at the first 06:00 IST after login (a 03:00 login expires at 06:00 the same day). Expiry is checked on every status poll.
- A token Kite rejects anywhere clears the session and shows "Login needed".
- Rate limits: quote/LTP 1 per 1.05 s, other calls 9 per second (Kite allows 1/s and 10/s).
- Kite's blocking calls run in a worker thread. Results come back to the event loop, which does all DB and state work.
- The read-only gateway has no place/modify/cancel methods. Order code will live in a separate module in Stage 4.
- The instrument cache covers NSE (equities and indices) and NFO. It refreshes after login and whenever the cached copy is not from today.
- Indices report a tick and lot of 0 in Kite's instrument dump. They are stored as 0.05 and 1; indices can't be traded, so this never reaches an order.
- Static-IP rejection is detected by matching "IP" / "IP address" / "whitelist" in the Kite error. The real message hasn't been seen yet, so this pattern needs checking against a real rejection.
- "Order API reachable" means Kite answered the last call (even with an error). A background `profile` call every 30 s keeps it fresh.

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
