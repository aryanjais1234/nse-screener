"""Offline tests with synthetic data. Run: python test_scanner.py  (or pytest)"""
from dataclasses import replace
from datetime import date, datetime

import numpy as np
import pandas as pd

from config import IST, SETTINGS
from notifier import format_messages
from providers import SNAPSHOT_COLS, DataProvider
from scanner import TradingCalendar, next_scan_time, run_scan, scan_times_for_day

CFG = replace(SETTINGS, use_nse_holiday_api=False, time_adjust_volume=False)
SESSION = date(2026, 12, 18)  # a Friday
NOW = datetime(2026, 12, 18, 11, 0, tzinfo=IST)


class Fake(DataProvider):
    def __init__(self, session=SESSION):
        super().__init__(CFG)
        self.session = session

    def fetch_snapshot(self, symbols):
        def row(sym, cmp_, prev, high, vol, avg=100_000):
            return dict(symbol=sym, cmp=cmp_, prev_close=prev, day_high=high, day_low=prev,
                        vol_1d=vol, avg_vol_1w=avg, vwap=np.nan, session_date=self.session)
        rows = [
            row("AAA", 100, 95, 101, 300_000),       # +5.3%, 3x      -> passes
            row("EEE", 100, 90, 100, 500_000),       # +11.1%, 5x     -> passes, higher score
            row("PENNY", 8, 7, 8, 900_000),          # price <= 10    -> out
            row("LOWVOL", 100, 95, 100, 120_000),    # 1.2x           -> out
            row("FLAT", 100, 99, 100, 400_000),      # +1%            -> out
            row("THIN", 100, 90, 100, 5_000, 1_000), # avg vol < min  -> out
        ]
        return pd.DataFrame(rows, columns=SNAPSHOT_COLS)


def test_filters_and_ranking():
    res = run_scan(Fake(), [], CFG, set(), NOW)
    assert res.status == "ok"
    assert res.top["symbol"].tolist() == ["EEE", "AAA"]
    assert res.top["rank"].tolist() == [1, 2]
    assert res.candidates == 2
    assert (res.top["score"].between(0, 100)).all()


def test_new_entrants():
    first = run_scan(Fake(), [], CFG, set(), NOW)
    assert set(first.new_symbols) == {"EEE", "AAA"}
    second = run_scan(Fake(), [], CFG, {"AAA"}, NOW)
    assert second.new_symbols == ["EEE"]


def test_stale_guard_skips_holiday_data():
    res = run_scan(Fake(session=date(2026, 12, 17)), [], CFG, set(), NOW, require_fresh=True)
    assert res.status == "stale" and res.top.empty
    manual = run_scan(Fake(session=date(2026, 12, 17)), [], CFG, set(), NOW, require_fresh=False)
    assert manual.status == "ok"


def test_schedule():
    times = scan_times_for_day(SESSION, CFG)
    assert len(times) == 75
    assert (times[0].hour, times[0].minute) == (9, 20)
    assert (times[-1].hour, times[-1].minute) == (15, 30)
    cal = TradingCalendar(CFG)
    assert not cal.is_trading_day(date(2026, 12, 19))  # Saturday
    assert not cal.is_trading_day(date(2026, 12, 25))  # configured holiday
    nxt = next_scan_time(datetime(2026, 12, 18, 15, 31, tzinfo=IST), CFG, cal)
    assert nxt.date() == date(2026, 12, 21) and (nxt.hour, nxt.minute) == (9, 20)  # skips weekend


def test_telegram_format():
    res = run_scan(Fake(), [], CFG, {"AAA"}, NOW)
    only_new = format_messages(res.top, res.new_symbols, NOW, only_new=True)
    assert len(only_new) == 1 and "EEE" in only_new[0] and "AAA" not in only_new[0]
    full = format_messages(res.top, res.new_symbols, NOW, only_new=False)
    assert "AAA" in full[0] and "EEE" in full[0]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok ", name)
