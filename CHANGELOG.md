# Changelog

Decisions not specified in the original brief.

## Stage 3 — 2026-10-22

- Indices: NIFTY 50 plus 17 NSE sectoral indices (Auto, Bank, Chemicals, Consumer Durables, Financial Services, Fin Services 25/50, Fin Services ex-Bank, FMCG, Healthcare, IT, Media, Metal, Oil & Gas, Pharma, Private Bank, PSU Bank, Realty). This follows your earlier "all sectoral" choice. The mid/small-cap sectoral variants are left out.
- Constituent CSV URLs are listed one by one in config/indices.toml because niftyindices.com file names follow no pattern. A wrong URL returns an HTML page with status 200, so the loader checks the CSV header rather than the HTTP status.
- niftyindices.com needs a browser-like User-Agent. Downloads are sent with one.
- Constituents re-download when older than 7 days (`refresh_days`). A failed download keeps the previous list.
- Constituents are matched to Kite instruments by NSE symbol. Any without a match are shown as "not in Kite".
- One Twisted reactor thread serves the whole process, and each login creates a new KiteTicker on it. Calls into the ticker go through `reactor.callFromThread`. Callbacks come back to asyncio via `call_soon_threadsafe` and are ignored if they come from a replaced ticker.
- The ticker subscribes in quote mode to every index, every constituent and every watchlist item (232 instruments today; Kite allows 3000 per connection). Watchlist changes subscribe or unsubscribe only the difference.
- % change = (LTP − previous close) / previous close, computed locally from the tick's or quote's close. Before 9:15 it reads 0.00% because Kite's LTP equals the close.
- Prices the ticker hasn't sent yet are filled once from the REST quote endpoint (up to 500 per call, 1 per second).
- Browser price pushes are batched every 250 ms.
- Watchlist names are unique regardless of case, collapse repeated spaces, and are limited to 50 characters. The same instrument may appear in several watchlists, but only once in each.
- Pages are tabs on one local page (Watchlist, Event, Positions, Diagnostics). The Stage 2 panels moved to Diagnostics.
- UI redesign:
  - a sidebar lists watchlists and indices, each index with its live price;
  - the main pane shows one table with a filter box and sortable columns;
  - row actions appear on hover;
  - "+ Watchlist" opens a menu of your watchlists;
  - success and error messages appear as short pop-up notices;
  - a light/dark theme follows the system and can be toggled;
  - the layout fits phone width.
- `requests` is pinned in requirements.txt because the code now imports it directly.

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
