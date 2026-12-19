"""Central configuration.

Every value can be overridden with an environment variable or a `.env` file
(see `.env.example`). Nothing else in the project hard-codes thresholds.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
from zoneinfo import ZoneInfo

try:  # python-dotenv is optional
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

IST = ZoneInfo("Asia/Kolkata")
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- env helpers
def _s(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


def _i(name: str, default: int) -> int:
    return int(_f(name, default))


def _b(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _t(name: str, default: str) -> time:
    hh, mm = _s(name, default).split(":")[:2]
    return time(int(hh), int(mm))


def _list(name: str, default: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in _s(name, default).split(",") if x.strip())


# Rough cumulative share of a normal NSE session's volume traded by N minutes
# after the open (U-shaped: heavy open and close). Only used when
# TIME_ADJUST_VOLUME=true. This is an approximation - calibrate it from your own
# intraday data if you rely on it.
INTRADAY_VOLUME_PROFILE: tuple[tuple[int, float], ...] = (
    (0, 0.00),
    (5, 0.04),
    (15, 0.09),
    (30, 0.15),
    (60, 0.25),
    (120, 0.38),
    (180, 0.50),
    (240, 0.63),
    (300, 0.78),
    (345, 0.91),
    (375, 1.00),
)


@dataclass(frozen=True)
class Settings:
    # ---- data source -------------------------------------------------------
    provider: str = _s("PROVIDER", "yfinance").lower()  # yfinance | nse | kite
    universe: str = _s("UNIVERSE", "nifty500").lower()  # nifty500 | all_eq | custom
    nse_indices: tuple = _list("NSE_INDICES", "NIFTY 500")  # used by provider=nse

    # ---- schedule (IST) ----------------------------------------------------
    market_open: time = _t("MARKET_OPEN", "09:15")
    market_close: time = _t("MARKET_CLOSE", "15:30")
    scan_interval_min: int = _i("SCAN_INTERVAL_MIN", 5)
    scan_delay_sec: int = _i("SCAN_DELAY_SEC", 15)  # let the 5-min boundary settle
    # Verify against the NSE holiday circular. The NSE holiday API (below) and the
    # "no fresh bar for today" guard also catch holidays automatically.
    holidays: tuple = _list("HOLIDAYS", "2026-12-25")
    use_nse_holiday_api: bool = _b("USE_NSE_HOLIDAY_API", True)

    # ---- filters -----------------------------------------------------------
    min_price: float = _f("MIN_PRICE", 10.0)
    min_vol_ratio: float = _f("MIN_VOL_RATIO", 2.0)
    min_return_pct: float = _f("MIN_RETURN_PCT", 3.0)
    # Extra guard against illiquid noise (not in the original spec; set 0 to disable)
    min_avg_volume: float = _f("MIN_AVG_VOLUME", 50_000)
    top_n: int = _i("TOP_N", 20)
    # If true, Vol 1d is divided by the expected share of the day's volume that
    # should have traded by now before comparing against MIN_VOL_RATIO.
    time_adjust_volume: bool = _b("TIME_ADJUST_VOLUME", False)

    # ---- composite score ---------------------------------------------------
    w_volume: float = _f("W_VOLUME", 0.40)
    w_momentum: float = _f("W_MOMENTUM", 0.35)
    w_strength: float = _f("W_STRENGTH", 0.25)  # closeness to day high (+ VWAP if known)
    vol_ratio_cap: float = _f("VOL_RATIO_CAP", 8.0)  # ratio at which volume score maxes out
    return_cap_pct: float = _f("RETURN_CAP_PCT", 15.0)  # % move at which momentum maxes out
    strength_band_pct: float = _f("STRENGTH_BAND_PCT", 3.0)  # >=3% below high => 0 strength

    # ---- reliability -------------------------------------------------------
    max_retries: int = _i("MAX_RETRIES", 3)
    backoff_base: float = _f("BACKOFF_BASE", 2.0)
    chunk_size: int = _i("CHUNK_SIZE", 100)  # symbols per yfinance request
    chunk_sleep: float = _f("CHUNK_SLEEP", 1.0)
    http_timeout: int = _i("HTTP_TIMEOUT", 15)

    # ---- Telegram ----------------------------------------------------------
    telegram_token: str = _s("TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = _s("TELEGRAM_CHAT_ID")
    telegram_mode: str = _s("TELEGRAM_MODE", "new_only").lower()  # off | new_only | all

    # ---- Zerodha Kite (provider=kite) -------------------------------------
    kite_api_key: str = _s("KITE_API_KEY")
    kite_access_token: str = _s("KITE_ACCESS_TOKEN")

    @property
    def holiday_dates(self) -> set[date]:
        out: set[date] = set()
        for d in self.holidays:
            try:
                out.add(date.fromisoformat(d))
            except ValueError:
                pass
        return out


SETTINGS = Settings()
