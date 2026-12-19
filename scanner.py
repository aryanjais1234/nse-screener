"""Screening logic + background scan engine.

Pipeline per scan:
    provider snapshot -> metrics -> filters -> composite score -> Top N
                      -> new-entrant diff -> persist -> Telegram

Run headless (no dashboard):  python scanner.py
"""
from __future__ import annotations

import logging
import threading
import time as time_mod
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

import numpy as np
import pandas as pd
import requests

from config import DATA_DIR, INTRADAY_VOLUME_PROFILE, IST, SETTINGS, Settings
from notifier import TelegramNotifier
from providers import NSE_BASE, NSE_HEADERS, DataProvider, get_provider

log = logging.getLogger("scanner")

EQUITY_LIST_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
NIFTY500_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"

# Last-resort universe if the NSE CSVs can't be downloaded and nothing is cached.
FALLBACK_UNIVERSE = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "SBIN", "BHARTIARTL", "ITC", "LT", "AXISBANK",
    "KOTAKBANK", "HINDUNILVR", "MARUTI", "SUNPHARMA", "TATAMOTORS", "TATASTEEL", "ADANIENT", "ADANIPORTS",
    "BAJFINANCE", "NTPC", "POWERGRID", "ONGC", "COALINDIA", "WIPRO", "HCLTECH", "M&M", "ZOMATO", "IRFC",
    "YESBANK", "SUZLON", "IDEA", "PNB", "BANKBARODA", "RVNL", "NHPC", "JIOFIN",
]

RESULT_COLS = [
    "rank", "symbol", "cmp", "change_pct", "vol_1d", "avg_vol_1w", "vol_ratio",
    "score", "dist_high_pct", "vwap", "is_new", "last_updated",
]


def now_ist() -> datetime:
    return datetime.now(IST)


# =========================================================================== universe
def _download_csv(url: str, cache_name: str, max_age_days: int = 7) -> pd.DataFrame:
    cache = DATA_DIR / cache_name
    fresh = cache.exists() and (time_mod.time() - cache.stat().st_mtime) < max_age_days * 86400
    if not fresh:
        try:
            r = requests.get(url, headers=NSE_HEADERS, timeout=20)
            r.raise_for_status()
            cache.write_bytes(r.content)
        except Exception as exc:  # noqa: BLE001
            if not cache.exists():
                raise
            log.warning("Could not refresh %s (%s); using stale cache", cache_name, exc)
    df = pd.read_csv(cache)
    df.columns = [c.strip() for c in df.columns]
    return df


def load_universe(cfg: Settings = SETTINGS) -> list[str]:
    """NSE symbols to scan. Never raises - falls back to a small list."""
    try:
        if cfg.universe == "custom":
            lines = (DATA_DIR / "custom_universe.txt").read_text().splitlines()
            syms = {s.strip().upper() for s in lines if s.strip() and not s.startswith("#")}
        elif cfg.universe == "all_eq":
            df = _download_csv(EQUITY_LIST_URL, "EQUITY_L.csv")
            syms = set(df.loc[df["SERIES"].str.strip() == "EQ", "SYMBOL"].str.strip())
        else:
            df = _download_csv(NIFTY500_URL, "nifty500.csv")
            syms = set(df["Symbol"].str.strip())
        if syms:
            return sorted(syms)
    except Exception as exc:  # noqa: BLE001
        log.error("Universe load failed (%s); using fallback list", exc)
    return sorted(FALLBACK_UNIVERSE)


# =========================================================================== calendar
class TradingCalendar:
    """Weekends + configured holidays + (best effort) NSE's holiday API."""

    def __init__(self, cfg: Settings = SETTINGS):
        self.cfg = cfg
        self._manual = cfg.holiday_dates
        self._nse: set[date] = set()
        self._loaded_at = 0.0

    def _refresh(self) -> None:
        if not self.cfg.use_nse_holiday_api or time_mod.time() - self._loaded_at < 12 * 3600:
            return
        self._loaded_at = time_mod.time()
        try:
            s = requests.Session()
            s.headers.update(NSE_HEADERS)
            s.get(NSE_BASE, timeout=8)
            r = s.get(f"{NSE_BASE}/api/holiday-master", params={"type": "trading"}, timeout=8)
            r.raise_for_status()
            self._nse = {datetime.strptime(d["tradingDate"], "%d-%b-%Y").date() for d in r.json().get("CM", [])}
        except Exception as exc:  # noqa: BLE001
            log.info("NSE holiday API unavailable (%s); relying on HOLIDAYS + stale-data guard", exc)

    def is_trading_day(self, d: date) -> bool:
        if d.weekday() >= 5:
            return False
        self._refresh()
        return d not in self._manual and d not in self._nse


def scan_times_for_day(d: date, cfg: Settings = SETTINGS) -> list[datetime]:
    """09:20, 09:25 ... 15:30 (+ delay): one scan per interval after the open."""
    open_dt = datetime.combine(d, cfg.market_open, IST)
    close_dt = datetime.combine(d, cfg.market_close, IST)
    step = timedelta(minutes=cfg.scan_interval_min)
    out, t = [], open_dt + step
    while t <= close_dt:
        out.append(t + timedelta(seconds=cfg.scan_delay_sec))
        t += step
    return out


def next_scan_time(now: datetime, cfg: Settings, cal: TradingCalendar) -> datetime:
    for offset in range(0, 15):
        day = now.date() + timedelta(days=offset)
        if not cal.is_trading_day(day):
            continue
        for t in scan_times_for_day(day, cfg):
            if t > now:
                return t
    return now + timedelta(hours=1)  # should never happen


def is_market_open(now: datetime, cfg: Settings, cal: TradingCalendar) -> bool:
    return cal.is_trading_day(now.date()) and cfg.market_open <= now.time() <= cfg.market_close


# =========================================================================== scoring
def expected_volume_fraction(now: datetime, cfg: Settings) -> float:
    """Approx. share of a full session's volume that should have traded by `now`."""
    mins = (now - datetime.combine(now.date(), cfg.market_open, IST)).total_seconds() / 60
    xs, ys = zip(*INTRADAY_VOLUME_PROFILE)
    return float(np.clip(np.interp(mins, xs, ys), 0.05, 1.0))


def compute_metrics(snap: pd.DataFrame, cfg: Settings, vol_fraction: float = 1.0) -> pd.DataFrame:
    df = snap.copy()
    for c in ["cmp", "prev_close", "day_high", "day_low", "vol_1d", "avg_vol_1w", "vwap"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["cmp", "prev_close", "vol_1d", "avg_vol_1w"])
    df = df[(df["prev_close"] > 0) & (df["avg_vol_1w"] > 0) & (df["cmp"] > 0)].copy()
    if df.empty:
        return df

    df["change_pct"] = (df["cmp"] / df["prev_close"] - 1) * 100
    raw_ratio = df["vol_1d"] / df["avg_vol_1w"]
    df["vol_ratio"] = raw_ratio / vol_fraction if cfg.time_adjust_volume else raw_ratio
    high = df["day_high"].fillna(df["cmp"]).where(lambda s: s > 0, df["cmp"])
    df["dist_high_pct"] = ((high - df["cmp"]) / high * 100).clip(lower=0)

    # ---- composite score (0-100) ----
    w = np.array([cfg.w_volume, cfg.w_momentum, cfg.w_strength], dtype=float)
    w = w / w.sum()
    vol_c = (np.log2(df["vol_ratio"].clip(lower=1)) / np.log2(cfg.vol_ratio_cap)).clip(0, 1)
    mom_c = (df["change_pct"] / cfg.return_cap_pct).clip(0, 1)
    high_prox = 1 - (df["dist_high_pct"] / cfg.strength_band_pct).clip(0, 1)
    above_vwap = (df["cmp"] >= df["vwap"]).astype(float)
    strength = np.where(df["vwap"].notna(), 0.7 * high_prox + 0.3 * above_vwap, high_prox)
    df["score"] = 100 * (w[0] * vol_c + w[1] * mom_c + w[2] * strength)
    return df


def apply_filters(df: pd.DataFrame, cfg: Settings) -> pd.DataFrame:
    if df.empty:
        return df
    mask = (
        (df["cmp"] > cfg.min_price)
        & (df["vol_ratio"] >= cfg.min_vol_ratio)
        & (df["change_pct"] > cfg.min_return_pct)
        & (df["avg_vol_1w"] >= cfg.min_avg_volume)
    )
    return df[mask]


# =========================================================================== single scan
@dataclass
class ScanResult:
    top: pd.DataFrame
    scanned_at: datetime
    universe_size: int = 0
    snapshot_size: int = 0
    candidates: int = 0
    new_symbols: list = field(default_factory=list)
    session_date: Optional[date] = None
    status: str = "ok"  # ok | stale | no_data | error | restored
    message: str = ""


def _empty_top() -> pd.DataFrame:
    return pd.DataFrame(columns=RESULT_COLS)


def run_scan(
    provider: DataProvider,
    symbols: list[str],
    cfg: Settings,
    prev_symbols: set[str],
    now: Optional[datetime] = None,
    require_fresh: bool = False,
) -> ScanResult:
    """One full scan. `require_fresh` skips the scan if data isn't from today
    (holiday / feed delay) - used for scheduled runs, not manual ones."""
    now = now or now_ist()
    snap = provider.fetch_snapshot(symbols)
    universe = len(symbols) or len(snap)
    if snap.empty:
        return ScanResult(_empty_top(), now, universe, 0, status="no_data", message="Provider returned no rows.")

    session_date = pd.Series(snap["session_date"]).mode().iloc[0]
    if require_fresh and session_date != now.date():
        return ScanResult(
            _empty_top(), now, universe, len(snap), session_date=session_date, status="stale",
            message=f"Latest bars are from {session_date}, not today - holiday or data delay. Scan skipped.",
        )

    live = session_date == now.date() and now.time() < cfg.market_close
    frac = expected_volume_fraction(now, cfg) if live else 1.0

    metrics = compute_metrics(snap, cfg, frac)
    candidates = apply_filters(metrics, cfg)
    ranked = candidates.sort_values("score", ascending=False).head(cfg.top_n).reset_index(drop=True)

    top = ranked.copy()
    top.insert(0, "rank", np.arange(1, len(top) + 1))
    top["is_new"] = top["symbol"].isin(set(top["symbol"]) - prev_symbols)
    top["last_updated"] = now.strftime("%H:%M:%S")
    for c in RESULT_COLS:
        if c not in top.columns:
            top[c] = np.nan
    top = top[RESULT_COLS]

    return ScanResult(
        top=top,
        scanned_at=now,
        universe_size=universe,
        snapshot_size=len(metrics),
        candidates=len(candidates),
        new_symbols=top.loc[top["is_new"], "symbol"].tolist(),
        session_date=session_date,
        status="ok",
        message="" if len(top) else "No stocks currently pass all filters.",
    )


# =========================================================================== engine
class ScanEngine:
    """Background thread that scans every N minutes during market hours."""

    def __init__(self, cfg: Settings = SETTINGS, provider: Optional[DataProvider] = None,
                 notifier: Optional[TelegramNotifier] = None):
        self.cfg = cfg
        self.provider = provider or get_provider(cfg)
        self.notifier = notifier or TelegramNotifier(cfg)
        self.calendar = TradingCalendar(cfg)

        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._symbols: list[str] = []
        self._symbols_day: Optional[date] = None
        self._prev_symbols: set[str] = set()
        self._prev_day: Optional[date] = None

        self.result: Optional[ScanResult] = None
        self.next_run: Optional[datetime] = None
        self.running = False
        self.last_error = ""
        self.history: deque = deque(maxlen=200)
        self._restore()

    # ---- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="scan-engine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def trigger_now(self) -> None:
        """Manual scan (works outside market hours; uses the latest available bars)."""
        self._wake.set()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "result": self.result,
                "next_run": self.next_run,
                "running": self.running,
                "last_error": self.last_error,
                "history": list(self.history),
                "market_open": is_market_open(now_ist(), self.cfg, self.calendar),
            }

    # ---- loop -----------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            now = now_ist()
            nxt = next_scan_time(now, self.cfg, self.calendar)
            with self._lock:
                self.next_run = nxt
            woke = self._wake.wait(timeout=min(max(0.0, (nxt - now).total_seconds()), 60))
            if self._stop.is_set():
                break
            if woke:
                self._wake.clear()
                self._execute(manual=True)
            elif now_ist() >= nxt:
                self._execute(manual=False)

    def _execute(self, manual: bool) -> None:
        with self._lock:
            if self.running:
                return
            self.running = True
        try:
            now = now_ist()
            if self._prev_day != now.date():
                self._prev_symbols, self._prev_day = set(), now.date()  # new session: reset entrants
            if not self.provider.provides_universe and self._symbols_day != now.date():
                self._symbols, self._symbols_day = load_universe(self.cfg), now.date()

            res = run_scan(self.provider, self._symbols, self.cfg, self._prev_symbols, now, require_fresh=not manual)
            with self._lock:
                self.last_error = ""
                if res.status == "ok":
                    self.result = res
                    self._prev_symbols = set(res.top["symbol"])
                    self.history.append(
                        {"time": res.scanned_at.strftime("%H:%M:%S"), "candidates": res.candidates,
                         "shown": len(res.top), "new": len(res.new_symbols)}
                    )
                elif self.result is None or manual:
                    self.result = res  # show why nothing was produced
                else:
                    self.last_error = res.message
            if res.status == "ok":
                self._persist(res, log_it=not manual)
                if not manual:
                    self.notifier.notify(res.top, res.new_symbols, res.scanned_at)
            log.info("Scan %s: %d candidates, %d new (%s)", res.status, res.candidates, len(res.new_symbols), res.message)
        except Exception as exc:  # noqa: BLE001 - keep the loop alive no matter what
            log.exception("Scan failed")
            with self._lock:
                self.last_error = f"{type(exc).__name__}: {exc}"
        finally:
            with self._lock:
                self.running = False

    # ---- persistence ----------------------------------------------------
    def _persist(self, res: ScanResult, log_it: bool) -> None:
        try:
            out = res.top.copy()
            out.insert(0, "scanned_at", res.scanned_at.isoformat(timespec="seconds"))
            out.to_csv(DATA_DIR / "last_scan.csv", index=False)
            if log_it:
                path = DATA_DIR / "scan_log.csv"
                out.to_csv(path, mode="a", header=not path.exists(), index=False)
        except Exception:  # noqa: BLE001
            log.exception("Could not persist scan")

    def _restore(self) -> None:
        path = DATA_DIR / "last_scan.csv"
        if not path.exists():
            return
        try:
            df = pd.read_csv(path)
            if df.empty:
                return
            at = datetime.fromisoformat(df["scanned_at"].iloc[0])
            top = df.drop(columns=["scanned_at"])
            self.result = ScanResult(top=top, scanned_at=at, status="restored",
                                     message="Showing the last saved scan (engine restarted).")
            if at.date() == now_ist().date():
                self._prev_symbols, self._prev_day = set(top["symbol"]), at.date()
        except Exception:  # noqa: BLE001
            log.exception("Could not restore last scan")


# =========================================================================== headless mode
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    engine = ScanEngine(SETTINGS)
    engine.start()
    print(f"Scanner running (provider={SETTINGS.provider}). Ctrl+C to stop.")
    shown = None
    try:
        while True:
            time_mod.sleep(5)
            res = engine.snapshot()["result"]
            if res is not None and res.scanned_at != shown and res.status == "ok":
                shown = res.scanned_at
                print(f"\n=== {res.scanned_at:%H:%M:%S} | candidates={res.candidates} new={res.new_symbols} ===")
                print(res.top.drop(columns=["last_updated"]).to_string(index=False, float_format=lambda v: f"{v:,.2f}"))
    except KeyboardInterrupt:
        engine.stop()


if __name__ == "__main__":
    main()
