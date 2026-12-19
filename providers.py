"""Pluggable market-data layer.

A provider turns a list of NSE symbols into one *snapshot* DataFrame with the
columns in SNAPSHOT_COLS. The scanner never talks to yfinance / NSE / a broker
directly, so swapping the data source means changing `PROVIDER` in `.env`.

Implemented:
    yfinance  - free, easiest, but delayed and rate-limited (default)
    nse       - live quotes from NSE's index API + cached yfinance baseline
    kite      - Zerodha Kite Connect quotes (needs paid API; untested skeleton)

To add Upstox / Angel One SmartAPI: subclass DataProvider, return SNAPSHOT_COLS
from fetch_snapshot(), and register it in get_provider().
"""
from __future__ import annotations

import logging
import random
import time
from abc import ABC, abstractmethod
from collections import Counter
from datetime import date, datetime
from typing import Callable, TypeVar

import numpy as np
import pandas as pd
import requests

from config import DATA_DIR, IST, Settings

log = logging.getLogger("providers")
T = TypeVar("T")

SNAPSHOT_COLS = [
    "symbol",
    "cmp",  # last traded price
    "prev_close",
    "day_high",
    "day_low",
    "vol_1d",  # today's cumulative volume (shares)
    "avg_vol_1w",  # mean volume of the 5 sessions BEFORE today
    "vwap",  # NaN when the source has no VWAP
    "session_date",  # trading date the quote belongs to
]

NSE_BASE = "https://www.nseindia.com"
NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": NSE_BASE,
}


# --------------------------------------------------------------------------- utils
def with_retries(fn: Callable[[], T], cfg: Settings, what: str) -> T:
    """Run fn with exponential backoff + jitter."""
    for attempt in range(cfg.max_retries + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - we re-raise on the last attempt
            if attempt >= cfg.max_retries:
                raise
            delay = cfg.backoff_base**attempt + random.random()
            log.warning("%s failed (%s); retry %d/%d in %.1fs", what, exc, attempt + 1, cfg.max_retries, delay)
            time.sleep(delay)
    raise RuntimeError("unreachable")


def download_daily(symbols: list[str], cfg: Settings, period: str = "1mo") -> dict[str, pd.DataFrame]:
    """Daily OHLCV per symbol from yfinance, in chunks, with retries.

    Failed chunks are skipped (logged) so one bad batch never kills a scan.
    """
    import yfinance as yf  # imported lazily so other providers don't need it

    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), cfg.chunk_size):
        part = symbols[i : i + cfg.chunk_size]
        tickers = [f"{s}.NS" for s in part]

        def _dl(tickers=tickers) -> pd.DataFrame:
            raw = yf.download(
                tickers,
                period=period,
                interval="1d",
                group_by="ticker",
                auto_adjust=False,
                threads=True,
                progress=False,
            )
            if raw is None or raw.empty:
                raise RuntimeError("yfinance returned no data")
            return raw

        try:
            raw = with_retries(_dl, cfg, f"yfinance chunk {i // cfg.chunk_size + 1}")
        except Exception as exc:  # noqa: BLE001
            log.error("Skipping %d symbols after retries: %s", len(part), exc)
            continue

        for sym, tkr in zip(part, tickers):
            try:
                df = raw[tkr] if isinstance(raw.columns, pd.MultiIndex) else raw
            except KeyError:
                continue
            if "Close" not in df.columns:
                continue
            df = df.dropna(subset=["Close"]).copy()
            df = df[~df.index.duplicated(keep="last")]  # yfinance sometimes repeats today's bar
            df["Volume"] = df["Volume"].fillna(0)
            if len(df) >= 3:
                out[sym] = df
        time.sleep(cfg.chunk_sleep)
    return out


def _empty_snapshot() -> pd.DataFrame:
    return pd.DataFrame(columns=SNAPSHOT_COLS)


# --------------------------------------------------------------------------- base
class DataProvider(ABC):
    name = "base"
    # True when the provider decides its own universe (e.g. NSE index constituents)
    provides_universe = False

    def __init__(self, cfg: Settings):
        self.cfg = cfg

    @abstractmethod
    def fetch_snapshot(self, symbols: list[str]) -> pd.DataFrame:
        """Return a DataFrame with exactly SNAPSHOT_COLS (missing values = NaN)."""


# --------------------------------------------------------------------------- baseline cache
class BaselineStore:
    """Avg volume of the 5 sessions before `session_date`, cached per day on disk.

    Used by providers whose live feed has no 1-week average volume (NSE, Kite).
    """

    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self._mem: dict[date, pd.DataFrame] = {}
        self._failed: dict[date, set[str]] = {}

    def get(self, symbols: list[str], session_date: date) -> pd.DataFrame:
        path = DATA_DIR / f"baseline_{session_date.isoformat()}.csv"
        cached = self._mem.get(session_date)
        if cached is None and path.exists():
            cached = pd.read_csv(path, index_col="symbol")
        if cached is None:
            cached = pd.DataFrame(columns=["avg_vol_1w", "prev_close"])
            cached.index.name = "symbol"

        failed = self._failed.setdefault(session_date, set())
        missing = [s for s in symbols if s not in cached.index and s not in failed]
        if missing:
            log.info("Building volume baseline for %d symbols", len(missing))
            frames = download_daily(missing, self.cfg)
            rows = {}
            for sym, df in frames.items():
                mask = [d < session_date for d in df.index.date]
                hist = df[mask]
                if len(hist) < 3:
                    continue
                rows[sym] = {
                    "avg_vol_1w": float(hist["Volume"].tail(5).mean()),
                    "prev_close": float(hist["Close"].iloc[-1]),
                }
            failed.update(set(missing) - set(rows))
            if rows:
                new = pd.DataFrame.from_dict(rows, orient="index")
                new.index.name = "symbol"
                cached = pd.concat([cached, new]) if len(cached) else new
                cached.to_csv(path)
        self._mem[session_date] = cached
        return cached


# --------------------------------------------------------------------------- yfinance
class YFinanceProvider(DataProvider):
    """Daily bars from Yahoo. The last bar is today's running OHLCV.

    Caveats: NSE data on Yahoo is typically delayed (often ~15 min) and no VWAP
    is available, so the strength score uses distance from day high only.
    """

    name = "yfinance"

    def fetch_snapshot(self, symbols: list[str]) -> pd.DataFrame:
        frames = download_daily(symbols, self.cfg, period="1mo")
        rows = []
        for sym, df in frames.items():
            last, hist = df.iloc[-1], df.iloc[:-1]
            rows.append(
                {
                    "symbol": sym,
                    "cmp": float(last["Close"]),
                    "prev_close": float(hist["Close"].iloc[-1]),
                    "day_high": float(last["High"]),
                    "day_low": float(last["Low"]),
                    "vol_1d": float(last["Volume"]),
                    "avg_vol_1w": float(hist["Volume"].tail(5).mean()),
                    "vwap": np.nan,
                    "session_date": df.index[-1].date(),
                }
            )
        return pd.DataFrame(rows, columns=SNAPSHOT_COLS) if rows else _empty_snapshot()


# --------------------------------------------------------------------------- NSE India
def _parse_nse_ts(ts: str | None) -> date:
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(ts or "", fmt).date()
        except ValueError:
            continue
    return datetime.now(IST).date()


class NSEIndiaProvider(DataProvider):
    """Live quotes from NSE's public index endpoint (one call per index).

    The endpoint returns lastPrice, previousClose, dayHigh/Low, totalTradedVolume
    and totalTradedValue (=> VWAP) for every constituent. It has no 1-week
    average volume, so that comes from a once-a-day yfinance baseline.

    NSE's site is unofficial, cookie-gated and can change or block you; keep
    request frequency modest and expect to adjust.
    """

    name = "nse"
    provides_universe = True

    def __init__(self, cfg: Settings):
        super().__init__(cfg)
        self.session: requests.Session | None = None
        self.baseline = BaselineStore(cfg)

    def _new_session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update(NSE_HEADERS)
        s.get(NSE_BASE, timeout=self.cfg.http_timeout)  # warm-up: sets cookies
        return s

    def _get_json(self, path: str, params: dict) -> dict:
        if self.session is None:
            self.session = self._new_session()
        resp = self.session.get(NSE_BASE + path, params=params, timeout=self.cfg.http_timeout)
        if resp.status_code in (401, 403):
            self.session = None  # force a fresh cookie jar on the next attempt
            raise RuntimeError(f"NSE rejected the request ({resp.status_code})")
        resp.raise_for_status()
        return resp.json()

    def fetch_snapshot(self, symbols: list[str]) -> pd.DataFrame:
        live: dict[str, dict] = {}
        session_date = datetime.now(IST).date()
        for idx in self.cfg.nse_indices:
            data = with_retries(
                lambda idx=idx: self._get_json("/api/equity-stockIndices", {"index": idx}),
                self.cfg,
                f"NSE index {idx}",
            )
            session_date = _parse_nse_ts(data.get("timestamp"))
            for r in data.get("data", []):
                sym = str(r.get("symbol", ""))
                if not sym or sym.upper().startswith("NIFTY"):  # first row is the index itself
                    continue
                live[sym] = r
        if not live:
            return _empty_snapshot()

        base = self.baseline.get(list(live), session_date)
        rows = []
        for sym, r in live.items():
            if sym not in base.index:
                continue
            cmp_ = pd.to_numeric(r.get("lastPrice"), errors="coerce")
            vol = pd.to_numeric(r.get("totalTradedVolume"), errors="coerce")
            value = pd.to_numeric(r.get("totalTradedValue"), errors="coerce")
            vwap = value / vol if vol and vol > 0 else np.nan
            if not (pd.notna(vwap) and pd.notna(cmp_) and 0.5 < vwap / cmp_ < 2):
                vwap = np.nan  # unit sanity check
            rows.append(
                {
                    "symbol": sym,
                    "cmp": cmp_,
                    "prev_close": pd.to_numeric(r.get("previousClose"), errors="coerce"),
                    "day_high": pd.to_numeric(r.get("dayHigh"), errors="coerce"),
                    "day_low": pd.to_numeric(r.get("dayLow"), errors="coerce"),
                    "vol_1d": vol,
                    "avg_vol_1w": float(base.loc[sym, "avg_vol_1w"]),
                    "vwap": vwap,
                    "session_date": session_date,
                }
            )
        return pd.DataFrame(rows, columns=SNAPSHOT_COLS) if rows else _empty_snapshot()


# --------------------------------------------------------------------------- Zerodha Kite
class KiteProvider(DataProvider):
    """Zerodha Kite Connect quotes. UNTESTED skeleton - needs a paid API plan.

    quote() accepts up to 500 instruments per call (~1 request/second limit).
    Fields used: last_price, volume, average_price (VWAP), ohlc{high,low,close}
    where ohlc.close is the previous close.
    """

    name = "kite"

    def __init__(self, cfg: Settings):
        super().__init__(cfg)
        from kiteconnect import KiteConnect  # pip install kiteconnect

        self.kite = KiteConnect(api_key=cfg.kite_api_key)
        self.kite.set_access_token(cfg.kite_access_token)
        self.baseline = BaselineStore(cfg)

    def fetch_snapshot(self, symbols: list[str]) -> pd.DataFrame:
        quotes: dict[str, dict] = {}
        for i in range(0, len(symbols), 500):
            part = [f"NSE:{s}" for s in symbols[i : i + 500]]
            quotes.update(with_retries(lambda part=part: self.kite.quote(part), self.cfg, "kite.quote"))
            time.sleep(1.0)
        if not quotes:
            return _empty_snapshot()

        dates = [q["last_trade_time"].date() for q in quotes.values() if q.get("last_trade_time")]
        session_date = Counter(dates).most_common(1)[0][0] if dates else datetime.now(IST).date()
        syms = [k.split(":", 1)[1] for k in quotes]
        base = self.baseline.get(syms, session_date)

        rows = []
        for key, q in quotes.items():
            sym = key.split(":", 1)[1]
            if sym not in base.index:
                continue
            ohlc = q.get("ohlc", {})
            rows.append(
                {
                    "symbol": sym,
                    "cmp": q.get("last_price"),
                    "prev_close": ohlc.get("close"),
                    "day_high": ohlc.get("high"),
                    "day_low": ohlc.get("low"),
                    "vol_1d": q.get("volume"),
                    "avg_vol_1w": float(base.loc[sym, "avg_vol_1w"]),
                    "vwap": q.get("average_price") or np.nan,
                    "session_date": session_date,
                }
            )
        return pd.DataFrame(rows, columns=SNAPSHOT_COLS) if rows else _empty_snapshot()


# --------------------------------------------------------------------------- registry
def get_provider(cfg: Settings) -> DataProvider:
    registry = {"yfinance": YFinanceProvider, "nse": NSEIndiaProvider, "kite": KiteProvider}
    try:
        return registry[cfg.provider](cfg)
    except KeyError:
        raise ValueError(f"Unknown PROVIDER '{cfg.provider}'. Choose from {sorted(registry)}") from None
