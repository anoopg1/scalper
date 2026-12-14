# Changelog

Decisions not specified in the original brief.

## 1.2.2 — 2026-12-10: order gateway fixes

- **IPv6 exits caught:** the IP check now uses `api64.ipify.org`. `api.kite.trade` has an IPv6 address too, so if the gateway server ever gains IPv6, orders could leave from an unregistered IPv6 address while an IPv4-only check still passed. Now that case shows the gateway as down. The current server has no IPv6, so nothing changed in practice.
- **Tunnel death blocks orders at once:** orders are refused as soon as the SSH tunnel process has exited, instead of relying on the last check for up to 90 s. Those orders would have failed anyway; now the reason is clear.
- **One outside order closing several trades:** on 2026-12-10 the Mac slept through the auto square-off, so Kite's own 15:25 square-off closed two app trades (1 + 35 ITC) with a single 36-share order. The app only matched an outside order to one trade no larger than it, so both trades stayed "open, unprotected" while the account was flat. A finished outside order now closes several trades, oldest first, each with its share of the fill. It is stored once per trade as `<order id>/<trade id>`, and charges are still requested with Kite's real order id. Outside exits are also linked after a failed or finished square-off, not only when no halt is in force.
- **No false "DOWN" at startup:** right after starting ssh, the check retries for a few seconds while the tunnel connects, instead of reporting the gateway down and waiting 5 s.

## 1.2.1 — 2026-12-09: Linux verified

- **Tested on Linux:** Debian 13, Python 3.12 in Docker. All tests pass. The launcher works from scratch: it creates the environment, installs packages, creates a DRY RUN `.env`, starts the app, and refuses cross-site requests.
- **Launcher:** it uses `sha256sum` when present (many Linux systems lack `shasum`), and installs packages with retries (`--retries 10 --timeout 60`) for flaky networks. Linux users run it from a terminal.
- **Second-copy guard:** on a folder shared from macOS into Docker, the OS file lock wasn't enforced after the lock file was recreated, so a second copy started. On Mac and Linux, the lock file now also records the owner's process ID, and a new copy refuses to start while that process is a live kite-scalp. A stale ID left by a crash or reused by another program doesn't block. Windows keeps its own lock, which is reliable on its file system.

## 1.2.0 — 2026-12-09: order gateway for a static IP

Kite accepts orders only from the registered static IP, and SEBI requires it to be the client's
own. The user's connection is Airtel 5G/mobile: the IPv4 address is shared and the IPv6
address changes. Approved: route orders through the user's own server.

- **`order_gateway.py`:** the app starts and supervises `ssh -N -D 127.0.0.1:1080 user@server`, a local SOCKS5 proxy. SSH ships with macOS and Windows 10+, and the server needs only SSH. The tunnel restarts with backoff after a drop.
- **What goes through it:** only order requests (place/modify/cancel), on a separate Kite client with `proxies=` and the token copied from the logged-in client. Reads, prices, login and the ticker go direct, because Kite checks the IP only on order requests.
- **Safety check:** every 30 s the public IP is fetched through the tunnel (`socks5h`, so names resolve at the server) and must equal `ORDER_GATEWAY_IP`. Orders are refused with a new `GATEWAY` error unless that check passed within 90 s. They're never sent from another IP. `ORDER_GATEWAY_IP` is required whenever a gateway is configured.
- **Settings:** a new "Order gateway" section with a **Test gateway** button. Saving checks that the key file exists, and the host is validated as a plain name or IP. `ORDER_PROXY` allows an existing proxy instead of the managed tunnel.
- **Warnings:** a red banner in LIVE when the gateway isn't confirmed; a Diagnostics row; the IP-rejection hints now point to the gateway.
- **Guide:** `docs/ORDER_GATEWAY.md`, a step-by-step setup on AWS Lightsail Mumbai.
- **Dependency:** `PySocks` pinned.
- **Tests:** a real SOCKS5 hop, health and staleness, tunnel restart, refusal when unconfirmed, the separate order client, settings validation.

## 1.1.0 — 2026-12-09: trade history that can't be lost

- **Cloud copy:** within a minute of any trade activity, daily, and when the app stops, the database is copied (online backup, integrity-checked, written atomically) to `data/backups/` and to a cloud-synced folder. `CLOUD_DIR` blank detects iCloud Drive, Google Drive, OneDrive or Dropbox; Settings can change it. Each computer writes to its own `kite-scalp/<machine>/` folder, so two computers never overwrite each other.
- **Readable history:** the cloud folder also gets `history/trades.csv`, `orders.csv`, `journal_events.csv`, `daily_pnl.csv` and `audit_log.csv`, rewritten each time with the complete history. Trades from before the journal get their exit type and price rebuilt from their orders.
- **Retention:** the newest 30 daily copies plus the first copy of every month, kept forever. This replaces "last 14 days".
- **Cloud copies:** the Kite token and re-downloadable caches are removed (10 MB → 0.6 MB). `.env` is never copied.
- **Warnings:** a banner if history is only on this computer, if copying fails, or if the cloud copy is over a day old; **Copy now** retries. Copying runs in a worker thread on its own read-only connection, so it never pauses trading.

## 1.0.0 — 2026-12-09

The first finished release, for personal use on Mac and Windows.

Fixes from the 2026-12-09 audit:
- **Security (critical):** any website open in the browser could trigger the kill switch, log out, or Buy an Event row, by sending requests to http://127.0.0.1:8000. The server now accepts requests only addressed to this computer (blocks DNS rebinding) and only from its own page: if the browser sends an Origin it must be this server, and every state-changing request must carry the `X-Kite-Scalp` header, which other sites can't add. The browser WebSocket checks the same.
- **Sleep:** on 2026-12-03 the Mac slept 09:24–12:22 with the app running, so nothing was tracked and the square-off ran 13 min late. While the app runs it now prevents idle sleep (`caffeinate` on Mac, `SetThreadExecutionState` on Windows, `systemd-inhibit` on Linux; `KEEP_AWAKE`). A 5 s watchdog detects a suspension anyway (e.g. a closed lid). It logs it, re-polls orders, re-checks protection and the square-off at once, and shows a red banner if market hours were affected.
- **Duplicate copies:** a second copy on the same `data/` folder now refuses to start (an OS file lock). Two copies would both manage the same orders. A busy port gives a clear message.
- **Backups:** one SQLite online backup a day in `data/backups/`, keeping 14.
- **Permissions:** `.env` and the database are set to owner-only (POSIX).
- **Candle cache:** intraday candles are pruned after 10 days and daily candles after 200.
- **Live broker:** a LIMIT/SL order without a price, or with a zero quantity, is now a clean `BrokerError` instead of a raw `TypeError`.
- **Tab icon:** added; the browser no longer requests a missing favicon.

Checks that found nothing further: ruff lint, mypy (50 reports reviewed, none a real bug), 91% branch coverage, and a headless-browser pass over every page with no JavaScript errors.

Product:
- **Launchers:** `Start kite-scalp.command` (Mac) and `Start kite-scalp.bat` (Windows). On first run they create the environment, install requirements (again whenever `requirements.txt` changes), create a DRY RUN `.env` and open the browser. They restart the app when the Settings page asks (exit code 3).
- **Settings page:** API key and write-only secret, trading mode (LIVE needs a typed `GO LIVE`), auto square-off time, port, keep-awake and open-browser. Values are validated with the app's own parser before `.env` is rewritten; comments and unknown keys are kept, and line breaks can't inject settings.
- **Docs:** `docs/USER_GUIDE.md` (daily use, banners, troubleshooting); README quick start.
- Version 1.0.0.

## Audit fixes — 2026-12-03

The logs (Oct 22 – Dec 3) showed the LIVE app often running for days without a Kite session (tokens expire at 06:00 IST). Fixes:
- **Auto square-off without a session** used to start a run every 5 s and record it as failed: 634 FAILED runs over 10 trading days, and no square-off happened on those days. It now waits. One AUTO_BLOCKED alert per day, a red banner, entries blocked, and the square-off runs as soon as you log in (until 15:30).
- **Kill switch without a session** used to record a failed run and block entries. It is now refused with "Not logged in to Kite", and nothing else changes.
- **Background checks without a session:** the protection check used to log a full traceback every 3 s (6,777 times; one day's log reached 7 MB). It now makes no Kite calls; during market hours (09:00–15:35) the banner says protection can't be checked. Order polling is skipped. Repeated failures are logged once per distinct message.
- **Startup check before login** now waits ("log in to Kite first") instead of recording an error; it runs after login.
- **LIVE and logged out:** the login banner is red and says fills, stop-losses and the 15:10 square-off are not being handled.
- **Timed-out order requests:** a network error on place_order doesn't prove Kite refused the order. The engine now looks up the order book by the order's tag (`ks<trade><E|T|S|X>`) and adopts the order if Kite accepted it. Before, an entry could be marked "rejected" while a real order sat at Kite untracked and without a stop-loss, and a square-off exit could go unrecorded. Definite refusals (margin, IP, input) are never looked up.
- **The startup check adopts tagged orders** this app placed but doesn't track, and lists each as ORDER_RECOVERED for acknowledgement.
- `tzdata` pinned so the app starts on Windows (no system time-zone database there).

Confirmed from the Oct 22 live log: Zerodha accepted a target and a stop-loss open together on the same 1-share position (AXISBANK and ADANIPORTS), and cancelled the other leg when the target filled.

## Screener — 2026-10-22

Kite limits checked against kite.trade docs on 2026-10-22: 3 WebSocket connections × 3,000 instruments; quote mode carries volume, average traded price (VWAP) and OHLC; full mode adds OI; historical candles 3 req/s; quote endpoint 1 req/s. Kite doesn't document the maximum days per historical request; requests here stay within 5 days (≤15-minute candles), 30 days (30/60-minute) and 90 days (daily).

Decisions:
- No new subscriptions. The universe (watchlists + index constituents, capped at 1,000) is already streamed by the ticker. NFO instruments are switched to full mode for OI; everything else stays in quote mode.
- VWAP is Kite's "average traded price" from the tick.
- Volume vs average = today's volume so far ÷ the average of the last N completed sessions (default 20). Early in the day it is naturally below 1.
- OI change % = current OI vs the previous session's closing OI (from daily candles with `oi=1`).
- EMA is seeded with an SMA; RSI uses Wilder smoothing. The forming candle's close is the live LTP, as charting platforms show it.
- Intraday candles are re-fetched only after a new candle has closed; outside market hours, once after the close. Daily candles: once per instrument per day. Today's forming daily candle is stored but excluded from averages.
- Candle fetching follows the latest screener run: instruments passing the live filters first, in result order. It stops two minutes after the Screener was last refreshed, and only runs while logged in.
- A row with an active filter whose value isn't known yet is excluded and counted as "waiting for candle data". Stocks never match an OI filter.
- Saved screens live in SQLite (`screens`). The working settings live in the browser's localStorage.
- Refresh interval: 5–600 s; EMA period 2–200; RSI period 2–50; average-volume days 5–60.

## Journal — 2026-10-22

You approved these before the build:
- Charges come from Kite's virtual contract note (`get_virtual_contract_note`), one read-only call per closed trade.
- "Manual" exit = closed by orders this app didn't place (e.g. Kite web).
- DRY_RUN trades are journaled, marked and filterable.

Further decisions:
- Events live in `journal_events`. SQLite triggers abort any UPDATE or DELETE there, and any change to a record's instrument, side, mode or creation time. Only `notes` and `tags` are editable.
- Every summary field is computed from the events at read time by `journal.summarize()`; nothing in it is stored or edited.
- Fills are recorded incrementally. The price of each part-fill is worked out from the change in Kite's cumulative average price.
- P&L uses the final average entry price; gross P&L for a closed trade equals its net cash flow. Exit type is the type that closed the most quantity, and `exit_types` keeps the full breakdown.
- BOTH_LEGS_FILLED is added when target and stop-loss both filled and the trade was over-closed.
- Manual exits are linked only when the outside order is on the opposite side, placed after the trade's entry, and no larger than the open quantity. The trade's legs are then cancelled or shrunk, using the rules you approved for leg fills. No linking happens while a kill switch or square-off is running.
- Win rate and averages count closed trades with a fill. Cancelled-before-fill trades are counted separately.
- Trades from before the journal existed aren't backfilled.
- Kite's real static-IP rejection text is now matched and tested. When the rejected address is IPv6, the hint says so and suggests registering it or disabling IPv6.
- Numbers never appear in exponent form (`100`, not `1E+2`), in journal prices and tick sizes.

## Live broker — 2026-10-22 (approved: write it, keep it off)

- `LiveBroker` (in `broker.py`) has the same interface as the simulator. It runs only when `DRY_RUN=false` is set in `.env`; the app never changes that.
- It places orders via Kite `place_order` (MIS, variety regular, validity DAY). LIMIT and SL orders send prices as floats; MARKET orders send `market_protection=-1` and no price.
- Leg resizing uses `modify_order` with quantity and re-sends the order type and prices unchanged, so Kite gets a complete request.
- `cancel_order` uses the order's own variety from the order book, so manual AMO/CO orders can be cancelled by the kill switch.
- Kite errors become a classified `BrokerError`. A static-IP rejection carries the diagnostic hint and also shows in the status bar banner.
- Order updates come from KiteTicker's `on_order_update` (hopped onto the event loop), with a poll every 3 s as backup. Updates for unknown orders are kept, at most 500, in case one beats `place_order`'s reply.
- DRY_RUN and live state are kept apart by the `dry_run` column. Polling, reconciliation and the Position Page only look at the current mode.
- In live mode, the startup check runs again after login when it couldn't run without a session.
- A full-width red LIVE banner shows whenever `DRY_RUN=false`.
- Tests use a fake Kite client. `tests/conftest.py` still blocks the real `KiteConnect` order methods and `KiteTicker.connect`.

## Stage 6 — 2026-10-22

- Reconciliation runs at startup, before the app serves any request, and on demand via Re-check.
- "Before allowing new actions" is read as: new entries are blocked until the check has run, and until any findings are acknowledged. Cancel, the kill switch and auto square-off are never blocked.
- Orders that changed while the app was down go through the normal engine path. An entry that filled while the app was down therefore gets its protection placed during reconciliation, unless the engine is halted or the trade is flagged.
- Open MIS orders placed outside the app are warnings; they also need acknowledging. Position differences and unprotected positions are errors.
- Protection is "confirmed" only when each open trade has a live target and a live stop-loss whose remaining quantity equals the open quantity, and the trade has no flag. Any MIS position this app's trades don't explain counts as unprotected.
- A problem must last 3 s before the red banner shows, so legs being placed or resized right after a fill don't cause false alarms. If positions can't be read, protection counts as not confirmed.
- The protection check runs every 3 s, after the order poll.

## Stage 5 — 2026-10-22

You approved these before the build:
- The kill switch and auto square-off act on everything MIS in the account, including orders and positions placed outside the app. CNC/NRML are never touched.
- Market exits use `market_protection = -1` (automatic).
- After the kill switch, entries stay blocked until you click Resume. After 15:10, entries are blocked for the rest of the day.

Further decisions:
- Cancels are confirmed final (or time out after 10 s) before any exit is placed. A protective leg can't fill after its position has been exited, and a leg that fills during the cancel is simply not exited again.
- Exits are worked out from the broker's net positions. When this app's trades explain a position, each trade gets its own exit, so its P&L stays correct. Any remainder (e.g. manual shares) gets a separate exit tagged `ksX`. If the trades don't explain the position, the broker position is exited as one order and the trades are flagged MISMATCH.
- While halted, the engine places and modifies nothing on its own. A late entry fill gets no legs; the square-off exits it instead.
- Auto square-off runs only between AUTO_SQUAREOFF_TIME and 15:30, so a restart in the evening can't cancel after-market orders. It counts as done for the day only when it completes; otherwise it retries every 5 s.
- The kill-switch halt survives restarts. The auto square-off halt clears the next day.
- Each run is stored in the `squareoff_runs` table, with every action and its result.

## Stage 4 — 2026-10-22

You approved these before the build:
- Rounding away from entry. Long target and short trigger round up; long trigger and short target round down. The SL limit is always at least one tick beyond the trigger. This fixes the earlier cases where a short's limit equalled its trigger, and where a cheap stock's target equalled its entry.
- Target/SL are computed from the average fill price at the first fill. The Event Page preview uses the limit price.
- Options are disabled in Phase 1.
- Protective legs are resized by modifying quantity in place, replacing the brief's cancel/replace. This is the program's own resizing; rule 9 still stops you modifying placed orders.
- Leg prices stay fixed after the first fill; only quantities change.
- A partial exit on one leg shrinks the other leg to the open quantity.
- Cancelling an entry's remainder keeps the legs on the filled part.

Further decisions:
- A leg that is rejected, or cancelled by anyone other than this program (e.g. in Kite web), is not re-placed. The trade is flagged UNPROTECTED.
- OVER_CLOSED and MISMATCH flags stop all further automatic orders for that trade.
- Order updates are idempotent: filled quantity never decreases, and COMPLETE/CANCELLED/REJECTED are final. An update that arrives before place_order returns is buffered and applied afterwards.
- Orders are polled every 3 s as a backup to WebSocket updates.
- Order tags are `ks<trade id><E|T|S>`, so this app's orders can be told apart in Kite.
- A second Buy/Sell click on a row already being placed is refused, so no duplicate order goes out.
- The margin check uses Kite `order_margins` (required) against `margins("equity").net` (available), rounded to paise. If either call fails, the order is blocked.
- DRY_RUN simulator: a resting limit order fills at its price when touched. An order that can fill at once on arrival, or a stop-limit that has just triggered, fills at the current price. The simulated book is saved in SQLite, so it survives a restart.
- The app refuses to start with `DRY_RUN=false` until live mode is approved. No live order code exists yet.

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
