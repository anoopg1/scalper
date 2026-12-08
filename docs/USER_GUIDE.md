# kite-scalp user guide (v1.0)

kite-scalp is a manual intraday scalping app for Zerodha Kite. You choose every entry; the app
places the stop-loss and target for you, watches them, and closes everything at the end of the
day. This guide covers daily use. The README covers setup details and configuration.

## First-time setup

1. Install Python 3.12 from python.org.
2. Double-click **Start kite-scalp.command** (Mac; the first time, right-click → Open) or
   **Start kite-scalp.bat** (Windows). The first start takes a minute while it installs.
3. In the app, open **Settings**:
   - enter your Kite **API key** and **API secret**;
   - copy the **redirect URL** shown there into your app on the Kite developer console;
   - click **Save settings**, then **Restart now to apply**.
4. In the Kite developer console, register the **static IP** your computer uses. If Kite says an
   IP like `2401:…` is not allowed, your connection is using IPv6: register that address too,
   or turn IPv6 off for your network connection.
5. Leave **DRY RUN** on until you have practised a few trades.

## Every trading day

| When | What to do |
|---|---|
| Before 09:15 | Start the app (double-click the launcher) and click **Log in with Kite**. Kite tokens expire at 06:00 every morning, so this is needed every day, even if the app was left running. |
| After login | Open **Positions**. If the **Startup check** lists anything, read it and click **Acknowledge**; new entries stay blocked until then. |
| Throughout | Keep the four dots in the header green: **Kite** (logged in), **Order API** (Kite reachable), **Ticker** (live prices), **Live** (page connected). Keep the launcher window open and the computer plugged in. |
| 15:10 | The app cancels all open MIS orders and exits all MIS positions (auto square-off). New entries are blocked for the rest of the day. |
| After 15:30 | Close the launcher window, or leave it running. It's safe either way, but you still need to log in again tomorrow. |

## Placing a trade

1. In **Watchlist** (or **Screener**), click **Event** on an instrument.
2. Choose Long or Short, the limit price, and Manual quantity or Auto capital (5x). Adjust target
   % and stop-loss % if needed. The form shows quantity, exposure and the exact exit prices.
3. On the **Event** page, check the margin column and click **Buy** or **Sell**. The entry is an
   MIS limit order. Before you click, **Modify** changes limit, target % and stop-loss %, and
   **Remove** deletes the row without touching any order.
4. On **Positions**, when the entry fills, the target and stop-loss are placed automatically.
   When one fills, the other is cancelled. **Cancel** removes only the unfilled part of an entry.

## What the app handles for you

- Stop-loss and target on every fill, resized as more of the entry fills.
- Cancelling the other leg when one exits; shrinking it on partial exits.
- Auto square-off at 15:10 (or your setting).
- Re-checking everything with Kite on start, after login, every few seconds, and after the
  computer wakes from sleep.
- Keeping the computer awake while running.
- A daily backup of all data in `data/backups/` (last 14 days).
- A journal of every trade, with Kite's charges, on the **Journal** tab.

## Banners: what they mean

| Banner | Meaning | What to do |
|---|---|---|
| Red **LIVE — real orders** | LIVE mode. | Nothing; it's a reminder. |
| Red **LIVE but not logged in** | Without a Kite session nothing is tracked: no fills, no stop-losses, no square-off. | Log in now. |
| Red **Auto square-off could not run** | It's past 15:10 and you're not logged in. | Log in: it runs immediately (until 15:30). Otherwise close positions in Kite. |
| Red **Protection not confirmed** | An open position has no confirmed stop-loss/target. The banner lists which. | Check the position in Kite; use the kill switch if unsure. |
| Red **The computer was asleep …** | The app was frozen for that time during market hours. | Review Positions; everything was re-checked on wake. |
| Yellow **New entries blocked: …** | Kill switch used, startup check needs acknowledging, or it's after 15:10. | Follow the reason shown. |

## Kill switch

The red **Kill switch** button (top right, on every page) cancels **every** open MIS order in the
account, including ones placed in Kite web, and exits **every** MIS position at market. It needs
one confirmation. Afterwards, new entries stay blocked until you click **Resume trading**. It
needs a Kite login; without one, use Kite web or the Kite app.

## Settings

- **Trading mode:** switching to LIVE needs you to type `GO LIVE`. Switching back to DRY RUN
  needs no confirmation.
- **API secret:** never shown. Leave the box blank to keep the current one.
- Changes take effect after **Restart now to apply** (with the launcher), or after you stop
  and start the app yourself.

## Moving to another computer

1. Copy the whole folder, or `git clone`, then copy `.env` and `data/kite_scalp.sqlite3` across.
   Stop the app on both machines first.
2. Never run two copies against the same Kite account at the same time: both would manage the
   same stop-losses and both would square off. A second copy on the same `data/` folder refuses
   to start on its own.
3. Register the new machine's static IP with Kite.

## Troubleshooting

| Problem | Fix |
|---|---|
| "Another copy of kite-scalp is already running" | Use the browser tab that's already open, or close the other launcher window. |
| "Port 8000 is already in use" | Another program uses the port: close it, or change **Port** in Settings. |
| Orders rejected: "IP … is not allowed" | Register that IP in the Kite developer console (see First-time setup, step 4). |
| Prices not moving | The **Ticker** dot should be green. Check the internet connection and that you're logged in. |
| The Mac still sleeps | A closed MacBook lid sleeps unless an external display is attached. Keep the lid open and plugged in. |
| Something looks wrong | Diagnostics shows the connection details, and `logs/kite_scalp.log` the full record. A backup from each of the last 14 days is in `data/backups/`. |
