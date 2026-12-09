# kite-scalp

Manual intraday scalping UI for NSE equities and index F&O on Zerodha Kite Connect.
Entries happen only when you click Buy/Sell. All orders are MIS. Fixed 5x leverage.

**Version 1.0.0.** Simulated (DRY RUN) by default. LIVE sends real orders and is switched on from
the Settings page with a typed confirmation. The day-to-day manual is
[docs/USER_GUIDE.md](docs/USER_GUIDE.md).

## Quick start

1. Install **Python 3.12** from [python.org](https://www.python.org/downloads/) (on Mac, `uv` also works).
2. Start the app:
   - **Mac:** double-click **`Start kite-scalp.command`** (the first time: right-click → Open).
   - **Windows:** double-click **`Start kite-scalp.bat`**.
   - **Linux:** in a terminal, run `./"Start kite-scalp.command"`.

   The first run creates the Python environment, installs everything and creates `.env` in
   DRY RUN. The browser opens at http://127.0.0.1:8000.
3. On the **Settings** tab, enter your Kite API key and secret. In the Kite developer console,
   set the app's redirect URL to the one shown there. Then click **Restart now to apply**.
4. Click **Log in with Kite**. You need to do this every trading morning: Kite tokens expire at
   06:00 IST.

Keep the launcher window open while trading; closing it stops the app.

### Manual setup (developers)

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt     # Windows: .venv\Scripts\pip ...
cp .env.example .env
.venv/bin/python -m kite_scalp                     # Windows: .venv\Scripts\python -m kite_scalp
```
Without the launcher, the Settings page can't restart the app: stop it with Ctrl+C and start it again.

## Static IP for orders

Kite accepts orders only from your registered static IP. A 5G, mobile or changing connection
can't provide one, so kite-scalp can send order requests through your own small server in
Mumbai over an SSH tunnel it manages. Orders are refused unless a check confirms they leave
from the registered IP. Setup takes about 15 minutes: [docs/ORDER_GATEWAY.md](docs/ORDER_GATEWAY.md).

## Safety while running

- **Keep awake:** while the app runs, the computer doesn't idle-sleep (`caffeinate` on Mac,
  `SetThreadExecutionState` on Windows, `systemd-inhibit` on Linux desktops). A sleeping computer can't track fills or stop-losses.
  A closed MacBook lid still sleeps unless an external display is attached. If the computer
  slept during market hours anyway, a red banner says when, and everything is re-checked on wake.
- **One copy only:** a second copy using the same `data/` folder refuses to start, because two
  copies would both manage the same orders.
- **Local only:** the app accepts requests only from this computer and from its own page.
  Another website open in your browser can't press Buy or the kill switch.
- **Trade history is never only here:** within a minute of any trade activity, the app copies
  the database to `data/backups/` and to a cloud-synced folder. By default that's iCloud Drive;
  set `CLOUD_DIR` or use the Settings page for another. The cloud folder also gets readable CSVs
  of every trade, order, fill and daily P&L, which open on any device. Retention: the newest 30
  daily copies plus the first of every month, forever. The Kite token is removed from cloud
  copies and `.env` is never copied. A banner warns if the copy is missing, failing or stale.
  See the user guide.
- **Private files:** `.env` (API secret) and the database (today's Kite token) are readable
  only by your user account.

## Daily login

1. One-time setup: in the Kite developer console, set the app's redirect URL to
   `http://127.0.0.1:8000/login/callback`. Change the port if you changed `PORT`.
2. Each trading day, start the app and click **Log in with Kite**. Kite sends you back here,
   and the app stores the access token in SQLite.
3. The token is valid until 06:00 IST the next day and survives restarts. When it expires,
   or Kite rejects it, the top bar shows **Login needed**.

If the redirect cannot reach this machine, copy `request_token` from the redirected URL and
paste it into the box in the login banner.

After login, the app downloads the NSE and NFO instrument lists (once per day). It then
checks the API every 30 s, and the top bar shows whether the API is reachable. If Kite
rejects a request from an unregistered IP, a red banner says so.

## Watchlist Page

- **Watchlists:** create, rename and delete watchlists. Add any NSE or NFO instrument with the
  search box, or with **+ Watchlist** next to an index constituent.
- **Indices:** each index shows its live price and % change. Click an index to expand its
  constituents, each with live price and % change.
- **Live prices:** prices come from KiteTicker (quote mode) and reach the browser over a local
  WebSocket. Prices the ticker hasn't sent yet, such as outside market hours, are filled once
  from Kite's quote endpoint.
- **Send to Event:** this button is shown but disabled until Stage 4.

### Index constituents

[config/indices.toml](config/indices.toml) lists each index, its Kite symbol, and the URL of
its official constituent CSV on niftyindices.com (NSE Indices Ltd). To add or remove an index,
edit that file and restart. Constituents re-download automatically when older than
`refresh_days` (default 7), or whenever you click **Refresh constituents**. A failed download
keeps the previous list and shows the error under that index. Each downloaded CSV is saved in
`data/constituents/` so you can check where a list came from.

## Event Page → Position Page

1. In the Watchlist, click **Event** on an instrument (it stays in the watchlist). Choose
   side, limit price (on the instrument's tick), Manual quantity or Auto capital (5x), and target %
   / stop-loss % (defaults 0.5 / 0.3). The form previews quantity, exposure and exit prices.
2. Each Event row shows required margin from Kite's order-margins endpoint against your free
   margin. Buy/Sell is disabled when margin is insufficient. **Modify** changes limit, target % and
   SL % only; **Remove** deletes the row and cancels nothing.
3. **Buy/Sell** places an MIS limit entry and moves the row to Positions as Pending.
4. When the entry fills, the program places a target (limit) and a stop-loss (stop-limit) sized
   to the filled quantity, priced from the average fill:
   - more fills: leg quantities are modified in place (prices unchanged);
   - one leg fills fully: the other is cancelled;
   - one leg fills partly: the other shrinks to the open quantity;
   - before acting on any leg fill, the program re-reads the order book and positions. If the
     trade is over-closed or the position disagrees, it flags the trade and places nothing.
5. **Cancel** on Positions cancels only the unfilled part of an entry. Legs protecting the
   filled part stay.

In DRY_RUN, simulated orders fill against live ticks. Click a row on Positions to see its orders;
**Sim fill** fills any open order partly or fully, for testing.

Options are disabled in Phase 1 (NSE stocks and NFO futures only).

## Kill switch and auto square-off

- **Kill switch:** a red button in the header, visible on every page. After one confirmation it:
  - cancels every open MIS order in the account (including orders placed outside this app);
  - waits until those cancels are confirmed;
  - exits every MIS position at market with automatic market protection;
  - blocks new entries until you click **Resume trading**.
- **Auto square-off:** at `AUTO_SQUAREOFF_TIME` (default 15:10) the same sequence runs once
  per day. If it can't finish (e.g. an exit is rejected) it retries every 5 seconds until 15:30.
  New entries are blocked from that time until the next day.
- CNC/NRML positions are never touched.
- The Position Page shows each action (cancel or exit) and its result. Anything still open at
  the end is reported as INCOMPLETE, so you can close it manually in Kite.

## Startup check and protection banner

- **On every start**, the app reads the broker's orders and positions before allowing any new entry:
  - fills and cancellations that happened while it was down are applied, and protection is
    placed for any entry that filled;
  - it reports orders it believes are live that the broker doesn't have, open MIS orders
    placed outside the app, and net positions its trades don't explain.
- **If anything is found**, new entries stay blocked until you review the findings and click
  **Acknowledge & allow entries** on the Position Page. **Re-check** runs the check again. The
  kill switch always works.
- **Every 3 seconds**, the app confirms that each open MIS position is covered by a live
  target and stop-loss for exactly the open quantity. If that can't be confirmed for more
  than 3 seconds, a red **Protection not confirmed** banner lists the problems on the Position
  Page, and a red dot appears on the Positions tab. Causes include a missing or wrongly sized
  leg, a flagged trade, a position not opened by this app, or positions that can't be read.

## Going live

Live mode sends real orders through Kite. Switch it on in **Settings** (type `GO LIVE` to
confirm), or set `DRY_RUN=false` in `.env`. The app never switches to LIVE on its own. When live,
a red **LIVE** banner spans the top of the page.

What changes in live mode:
- Orders are placed, modified and cancelled through Kite: MIS, variety regular, validity DAY,
  tags `ks<trade><E|T|S|X>`. Market exits carry `market_protection=-1`.
- Order updates come from KiteTicker's order stream, with a poll of the order book every 3 s
  as backup.
- The startup check needs a Kite session. Entries stay blocked until you log in and the check
  passes.
- **Sim fill** is disabled. DRY_RUN trades are kept separately and don't appear in live mode.

**First live session, with 1 share of a liquid stock:**
1. Switch to LIVE in Settings, restart, log in. Confirm the LIVE banner and that the startup check is
   consistent.
2. Place a 1-share long. Confirm in Kite web that the entry is MIS LIMIT with tag `ks…E`.
3. When it fills, confirm that both the target (LIMIT) and the stop-loss (SL) appear in Kite.
   **This is the key check: Zerodha must accept two open exit orders for one share.** If one is
   rejected, the trade is flagged UNPROTECTED and the red banner shows the reason.
4. Run the kill switch. Confirm both legs are cancelled and the share is sold at market.
5. If any request is rejected for an unregistered IP, the red error banner shows Kite's exact
   message. Note it, so the static-IP detection can be matched to it.

Switch back to `DRY_RUN=true` at any time; live trades stay recorded in the database.

## Screener

The Screener only reads prices and candles; it never places orders.

- **Universe:** your watchlists and index constituents (tick the ones to include).
- **Filters (min/max):** LTP, % change, day volume, volume vs average daily volume, price vs VWAP, % below day high, % above day low, price vs EMA, RSI, and OI change for F&O.
- **Sorting:** click a column for the primary sort; Shift-click another for the secondary sort.
- **Saved screens:** name and save screens. Your current settings are remembered in the browser. Results refresh every N seconds (default 30).
- **From a result:** **Event** opens the same add form as the Watchlist; **Watchlist** adds the instrument to one of your watchlists.

**Where the numbers come from (Kite limits checked 2026-10-22):**

| Data | Source | Cost |
|---|---|---|
| LTP, % change, volume, VWAP, day high/low, OI | Live ticks already streamed for the universe (quote mode; F&O in full mode for OI) | No extra requests; far below 3,000 instruments per connection |
| EMA, RSI | Intraday candles (interval of your choice) | Fetched only after a new candle closes, at most 3 per second |
| Avg daily volume, previous-day OI | Daily candles | Fetched once per instrument per day |

Candles are cached in SQLite. Instruments that already pass the live filters are fetched first. Rows whose candle data hasn't arrived are counted as "waiting for candle data", never shown with stale numbers. A full first load of about 215 instruments takes about 80 seconds.

## Trade journal

- **What's recorded:** each Buy/Sell creates a journal record. Every state change is appended as an event with a timestamp: placed, each fill (incremental qty and price), legs placed/resized/filled/cancelled, exits, flags, protection not confirmed, status changes, charges. The database refuses any edit or delete of recorded events; only **notes** and **tags** can be changed.
- **Derived summary:** exit type (target, stop-loss, manual, auto square-off, kill switch, cancelled before fill), entry and exit prices, gross P&L, charges, net P&L, P&L % of capital used, time in trade, all order IDs, and flags such as BOTH_LEGS_FILLED and PROTECTION_NOT_CONFIRMED.
- **Charges:** come from Kite's contract-note calculator, fetched about a minute after a trade closes (or via **Fetch charges**). If Kite can't be reached, net P&L equals gross until the charges arrive.
- **Manual exits:** a filled MIS order this app didn't place (e.g. a sell in Kite web) that closes an open trade is linked to it as a manual exit, with its real order ID and price. The trade's legs are then cancelled or shrunk as usual.
- **Journal tab:** filter by date range, instrument, side, exit type, tag and mode (DRY RUN / LIVE). It shows trade count, win rate, average win/loss, total net P&L and P&L by exit type. **Export CSV** downloads the filtered rows. Click a trade to see its timeline and edit notes and tags.

## Test
Run `.venv/bin/ruff check kite_scalp` and `.venv/bin/coverage run -m pytest && .venv/bin/coverage report`
for lint and coverage.

```sh
.venv/bin/python -m pytest
```
Tests replace `KiteConnect.place_order / modify_order / cancel_order / exit_order` with
functions that fail the test, so no test can reach a live order endpoint.

## Configuration (`.env`)

| Key | Default | Notes |
|---|---|---|
| `API_KEY`, `API_SECRET` | — | Kite Connect app credentials. Never committed (`.env` is gitignored). |
| `TIMEZONE` | `Asia/Kolkata` | |
| `AUTO_SQUAREOFF_TIME` | `15:10` | HH:MM in `TIMEZONE`. |
| `PROTECTION_MODE` | `program` | `bo` is refused until it is implemented and approved. |
| `DRY_RUN` | `true` | Only `false`/`0`/`no` enables live orders. Any other value is a startup error. |
| `HOST`, `PORT` | `127.0.0.1`, `8000` | Local only. |
| `DB_PATH` | `data/kite_scalp.sqlite3` | |
| `INDICES_CONFIG` | `config/indices.toml` | Indices and constituent sources. |
| `KEEP_AWAKE` | `true` | Prevent idle sleep while the app runs. |
| `OPEN_BROWSER` | `true` | Open the browser on start. |
| `ORDER_GATEWAY_HOST`, `_USER`, `_KEY`, `_SSH_PORT`, `_IP` | *(off)* | Order gateway server, SSH user/key/port, and the static IP registered with Kite (required). `ORDER_PROXY` uses an existing proxy instead. |
| `CLOUD_DIR` | *(detect)* | Cloud-synced folder for trade history copies; `off` = this computer only. |
| `LOG_DIR`, `LOG_LEVEL` | `logs`, `INFO` | Daily rotating file, timestamps in IST. |

## Layout

```
kite_scalp/
  config.py         .env loading and validation
  logging_setup.py  console + rotating file logs
  db.py             SQLite schema (versioned migrations via PRAGMA user_version)
  pricing.py        tick/lot rounding, auto sizing, target/SL prices, P&L
  session.py        access token storage and 06:00 IST expiry
  kite_client.py    read-only async Kite gateway (no order methods)
  kite_errors.py    error classification (token, static IP, network, rate limit)
  throttle.py       rate limiter (quote 1/s, other calls 9/s)
  instruments.py    daily NSE/NFO instrument cache and search
  constituents.py   index constituent CSVs (config/indices.toml)
  watchlists.py     watchlist CRUD
  ticker.py         KiteTicker service (Twisted reactor thread <-> asyncio)
  prices.py         latest prices and push to browser WebSocket clients
  events.py         Event Page rows: validation, sizing, preview
  engine.py         trade state machine and protection logic
  broker.py         order placement (DRY_RUN simulator; MIS only; 9 req/s throttle)
  squareoff.py      kill switch and auto square-off
  reconcile.py      startup reconciliation, protection check, manual-exit linking
  journal.py        trade journal: append-only events, derived summaries, stats, CSV
  security.py       local-only request guards (Host, Origin, X-Kite-Scalp header)
  system.py         keep-awake, single-instance lock, sleep detection
  maintenance.py    file permissions, candle pruning
  cloudsync.py      trade history copies: local + cloud backups, readable CSV history
  order_gateway.py  static-IP order gateway: managed SSH tunnel, egress-IP check
  settings_store.py Settings page: validated .env editing
  screener.py       screener: config, universe, candle cache and budget, filters, sorting, saved screens
  indicators.py     EMA and RSI (Wilder)
config/
  indices.toml      indices and their constituent CSV sources
  app.py            FastAPI app
  static/           browser UI
tests/
```

## Pricing rules (pricing.py)

- Auto quantity = floor(capital x 5 / limit price), then floored to whole lots (lot 1 for stocks).
- Long: target = entry x 1.005, SL trigger = entry x 0.997, SL limit = trigger x 0.9995.
- Short: target = entry x 0.995, SL trigger = entry x 1.003, SL limit = trigger x 1.0005.
- Every price is floored to the instrument tick (0.05 default). SL limit is computed from the rounded trigger.
