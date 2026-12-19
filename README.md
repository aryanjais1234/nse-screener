# NSE Momentum & Volume-Spike Screener

Scans NSE stocks every 5 minutes during market hours (09:15–15:30 IST, Mon–Fri, holidays skipped) and shows the **Top 20** by a composite momentum score on a dark Streamlit dashboard. New entrants since the previous scan are highlighted; optional Telegram alerts.

## Stack

Python 3.10+ · pandas/numpy · yfinance (default data) · Streamlit (UI) · background thread scheduler · SQLite-free CSV persistence. One process, no database, no message broker, so it is easy to run and debug.

## Structure

```
app.py            Streamlit dashboard (reads engine state, auto-refreshes every 15s)
scanner.py        Universe, calendar, filters, scoring, ScanEngine (also: python scanner.py = headless)
providers.py      Data layer: yfinance / NSE India API / Zerodha Kite (swap via PROVIDER)
notifier.py       Telegram alerts
config.py         All thresholds, env-overridable
test_scanner.py   Offline tests (synthetic data)
.env.example      Copy to .env
.streamlit/config.toml   Dark theme
data/             Created at runtime: caches, last_scan.csv, scan_log.csv
```

## Setup

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                    # edit if needed
python test_scanner.py                                  # optional sanity check
streamlit run app.py
```

Open http://localhost:8501. Leave it running; scans fire at 09:20:15, 09:25:15 … 15:30:15 IST. Click **Scan now** any time (works outside market hours on the latest bars).

Headless / server mode (alerts only, no UI): `python scanner.py`.

## Logic

Filters: CMP > ₹10, Vol 1d ≥ 2x Avg Vol 1Wk (mean of the previous 5 sessions), 1-day return > 3%, plus an extra liquidity guard (avg volume ≥ 50,000; set `MIN_AVG_VOLUME=0` to disable).

Score (0–100) = 40% volume + 35% momentum + 25% strength, each normalised to 0–1:
- volume: log2(ratio)/log2(8), capped (2x ≈ 0.33, 8x+ = 1)
- momentum: 1d % / 15, capped
- strength: closeness to day high (within 3% band); with a real VWAP (NSE/Kite providers) it is 70% high-proximity + 30% above-VWAP

Weights and caps are in `.env`.

## Important caveats

1. **Partial-day volume.** Today's volume so far vs a *full-day* average means a strict 2x rarely triggers before midday. Set `TIME_ADJUST_VOLUME=true` to compare against the volume expected by this time (uses a rough U-shaped profile in `config.py`; calibrate it with your own data).
2. **yfinance is not real-time.** NSE quotes are typically delayed and Yahoo may throttle (HTTP 429). The default `nifty500` universe keeps requests modest; `all_eq` is ~1800 symbols per scan and may get throttled. For true live data use `PROVIDER=nse` (unofficial, may break/block) or a broker API.
3. **No true VWAP with yfinance**, so strength uses distance from day high only.
4. **Holidays:** handled by weekends, the `HOLIDAYS` list (verify vs NSE circular), NSE's holiday API (best effort), and a guard that skips a scan if the latest bars aren't from today.
5. The Kite provider is an untested skeleton.

## Telegram

Create a bot with @BotFather, message it once, get your chat id from `https://api.telegram.org/bot<TOKEN>/getUpdates`, then set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_MODE` (`new_only` | `all` | `off`). Use the sidebar "Send test message" button to verify.

## Adding a data source (Upstox, Angel One SmartAPI…)

Subclass `DataProvider` in `providers.py`, implement `fetch_snapshot(symbols)` returning the columns in `SNAPSHOT_COLS` (cmp, prev_close, day_high, day_low, vol_1d, avg_vol_1w, vwap, session_date), register it in `get_provider()`, set `PROVIDER=yourname`. Reuse `BaselineStore` for the 1-week average volume and `with_retries` for backoff.

## Deploying

Run it on an always-on machine (VPS, `tmux`/`systemd`). Free hosts that sleep will miss scans. The engine lives in the server process, so it keeps scanning with no browser open.

For information only, not investment advice.
# nse-screener
