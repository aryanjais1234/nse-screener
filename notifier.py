"""Telegram alerts (optional).

Setup: talk to @BotFather -> /newbot -> copy the token. Send any message to your
bot, then open https://api.telegram.org/bot<TOKEN>/getUpdates to find your chat id.
Put both in `.env` (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID).

TELEGRAM_MODE:
    off       - never send
    new_only  - send only when new stocks enter the Top 20 (default)
    all       - send the full Top 20 every scan
"""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime

import pandas as pd
import requests

from config import Settings

log = logging.getLogger("notifier")
MAX_LEN = 3800  # Telegram hard limit is 4096 chars


def format_messages(top: pd.DataFrame, new_symbols: set[str] | list[str], scanned_at: datetime, only_new: bool) -> list[str]:
    """Build one or more HTML messages (split to stay under Telegram's limit)."""
    df = top[top["symbol"].isin(new_symbols)] if only_new else top
    if df.empty:
        return []
    title = "NSE Momentum - new entrants" if only_new else "NSE Momentum - Top %d" % len(top)
    header = f"<b>{html.escape(title)}</b>  {scanned_at.strftime('%H:%M')} IST\n"
    col_hdr = "# SYMBOL        CMP    CHG%   VOLx  SCORE\n"

    lines = []
    for r in df.itertuples():
        mark = "*" if getattr(r, "is_new", False) and not only_new else " "
        lines.append(
            f"{int(r.rank):<2}{mark}{str(r.symbol)[:11]:<11}{r.cmp:>8.2f} {r.change_pct:>+6.1f} {r.vol_ratio:>6.1f} {r.score:>6.1f}"
        )

    msgs, chunk = [], []
    size = 0
    for line in lines:
        if size + len(line) > MAX_LEN and chunk:
            msgs.append(chunk)
            chunk, size = [], 0
        chunk.append(line)
        size += len(line) + 1
    msgs.append(chunk)

    out = []
    for i, ch in enumerate(msgs):
        body = col_hdr + "\n".join(ch)
        foot = "\n<i>* = new entrant</i>" if not only_new and i == len(msgs) - 1 else ""
        out.append((header if i == 0 else "") + f"<pre>{html.escape(body)}</pre>" + foot)
    return out


class TelegramNotifier:
    API = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.token = cfg.telegram_token
        self.chat_id = cfg.telegram_chat_id
        self.mode = cfg.telegram_mode

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id and self.mode in {"new_only", "all"})

    def notify(self, top: pd.DataFrame, new_symbols, scanned_at: datetime) -> None:
        """Never raises: alert failures must not break the scan loop."""
        if not self.enabled or top.empty:
            return
        try:
            only_new = self.mode == "new_only"
            for text in format_messages(top, set(new_symbols), scanned_at, only_new):
                self._post(text)
        except Exception:  # noqa: BLE001
            log.exception("Telegram notification failed")

    def send_test(self) -> bool:
        if not (self.token and self.chat_id):
            return False
        try:
            self._post("NSE screener: Telegram link works.")
            return True
        except Exception:  # noqa: BLE001
            log.exception("Telegram test failed")
            return False

    def _post(self, text: str) -> None:
        url = self.API.format(token=self.token)
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        for attempt in range(self.cfg.max_retries + 1):
            resp = requests.post(url, json=payload, timeout=self.cfg.http_timeout)
            if resp.status_code == 429:  # rate limited: honour Telegram's retry_after
                wait = resp.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(min(float(wait), 30))
                continue
            if resp.ok:
                return
            if attempt >= self.cfg.max_retries:
                resp.raise_for_status()
            time.sleep(self.cfg.backoff_base**attempt)
