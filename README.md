# kite-scalp

Manual intraday scalping UI for NSE equities and index F&O on Zerodha Kite Connect.
Entries happen only when you click Buy/Sell. All orders are MIS. Fixed 5x leverage.

**Status: Stage 2 of 7.** Kite login and read-only calls (profile, margins, LTP, quote,
instruments). There is no order code yet.

## Setup

Requires Python 3.12.

Linux / macOS:
```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env        # then fill in API_KEY / API_SECRET
```

Windows (PowerShell):
```powershell
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
copy .env.example .env
```

(`uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt` also works.)

## Run

```sh
.venv/bin/python -m kite_scalp          # Windows: .venv\Scripts\python -m kite_scalp
```
Open http://127.0.0.1:8000. The top banner shows **DRY RUN** (blue) or **LIVE** (red).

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

## Test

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
  app.py            FastAPI app
  static/           browser UI
tests/
```

## Pricing rules (pricing.py)

- Auto quantity = floor(capital x 5 / limit price), then floored to whole lots (lot 1 for stocks).
- Long: target = entry x 1.005, SL trigger = entry x 0.997, SL limit = trigger x 0.9995.
- Short: target = entry x 0.995, SL trigger = entry x 1.003, SL limit = trigger x 1.0005.
- Every price is floored to the instrument tick (0.05 default). SL limit is computed from the rounded trigger.
