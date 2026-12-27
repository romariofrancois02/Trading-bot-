import os
import sys
import json
import time
import logging
import threading
import requests

import numpy as np
import pandas as pd

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# =====================================================
# ROMARIO PRO — PRICE ACTION SCANNER (30 BOUIJI COMPLETE)
# =====================================================

VERSION = "ROMARIO PRO — PRICE ACTION SCANNER (30 BOUIJI)"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 88.0
BATCH_SECONDS = 120
RESCAN_INTERVAL = BATCH_SECONDS
SIGNAL_SECONDS_LEFT = 10.0

MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5

CANDLE_LIMIT = 60
MIN_CANDLES = 35

SYMBOLS_CACHE_TTL = 180.0
HISTORY_WORKERS = 2

LOSS_COOLDOWN_SECONDS = 3600
SERVER_503_COOLDOWN_SECONDS = 300

EXOTIC_BLACKLIST = {"IRRUSD_otc", "GME_otc"}

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10

TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (2, 5)

USER_TZ = timezone(timedelta(hours=-5))

API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

_thread_local = threading.local()
_state_lock = threading.Lock()

sent_candles = {}
pair_cooldown = {}
symbol_503_until = {}
_symbols_cache = {"ts": 0.0, "data": []}

last_scan_time = time.time()


class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=35):
        super().__init__(message)
        self.retry_after = retry_after


class StreamBadRequestError(Exception):
    pass


def log(message):
    logging.info(message)


def normalize_ts(ts):
    ts = int(float(ts))
    return ts // 1000 if ts > 10_000_000_000 else ts


def get_session():
    if not hasattr(_thread_local, "session"):
        _thread_local.session = requests.Session()
        _thread_local.session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": "RomarioPro-PAScanner30/5.0",
            "Accept": "application/json"
        })
    return _thread_local.session


def normalize_payout(raw_value):
    payout = float(raw_value)
    if 0.0 < payout <= 1.0:
        payout *= 100.0
    return payout


def format_price(value):
    return f"{float(value):.5f}"


def format_display_pair(symbol):
    raw = str(symbol).strip()
    suffix = ""
    core = raw

    if raw.lower().endswith("_otc") or raw.lower().endswith("-otc"):
        core = raw[:-4]
        suffix = "_otc"

    clean = core.replace("/", "").replace("#", "")
    if len(clean) == 6 and clean.isalpha() and not core.startswith("#"):
        return f"{clean[:3].upper()}/{clean[3:].upper()}{suffix}"

    return raw


def is_symbol_503_blocked(symbol):
    s = str(symbol).strip()
    if not s:
        return True
    with _state_lock:
        until = symbol_503_until.get(s, 0.0)
    return time.time() < until


def register_symbol_503(symbol):
    s = str(symbol).strip()
    if not s:
        return
    with _state_lock:
        symbol_503_until[s] = time.time() + SERVER_503_COOLDOWN_SECONDS


def compute_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


def is_pair_ready(pair, payout, next_candle_time):
    now = time.time()
    if payout < MIN_PAYOUT or pair in EXOTIC_BLACKLIST:
        return False
    with _state_lock:
        if now < pair_cooldown.get(pair, 0.0):
            return False
        if sent_candles.get(pair) == next_candle_time:
            return False
    return True


def mark_sent(pair, next_candle_time):
    with _state_lock:
        sent_candles[pair] = next_candle_time


def register_loss(pair):
    with _state_lock:
        pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    symbol_param = (params or {}).get("symbol", "")
    is_single_symbol = bool(symbol_param) and ("," not in str(symbol_param))
    attempts = 1 if stream else (2 if is_single_symbol else 3)
    backoffs = (1.0, 2.0, 3.0)

    for attempt in range(1, attempts + 1):
        response = None
        try:
            response = get_session().get(
                url,
                params=params,
                timeout=(API_CONNECT_TIMEOUT, None if stream else API_READ_TIMEOUT),
                stream=stream
            )

            if stream and response.status_code == 400:
                body = response.text[:240]
                response.close()
                raise StreamBadRequestError(f"400 Bad Request: {body}")

            if response.status_code == 429:
                try:
                    wait = max(35, int(float(response.headers.get("Retry-After", 35))))
                except (TypeError, ValueError):
                    wait = 35
                response.close()
                raise StreamRateLimitError("OTCharts rate limit", wait)

            if response.status_code in (502, 503, 504):
                status = response.status_code
                response.close()
                if status == 503 and is_single_symbol:
                    register_symbol_503(symbol_param)
                    raise RuntimeError(f"503 Server Error for {symbol_param} (cooldown 5m)")
                if attempt < attempts:
                    delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                    log(f"HTTP {status} {path}; retry in {delay}s")
                    time.sleep(delay)
                    continue
                response.raise_for_status()

            response.raise_for_status()
            return response if stream else response.json()

        except (StreamRateLimitError, StreamBadRequestError):
            raise
        except Exception:
            if response is not None:
                response.close()
            if attempt >= attempts:
                raise
            time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])

    raise RuntimeError("OTCharts request failed")


def send_telegram_fn(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing")
        return False

    url = f"https://telegram.org{TELEGRAM_TOKEN}/sendMessage"

    for _ in range(TELEGRAM_ATTEMPTS):
        response = None
        try:
            response = requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": str(message)},
                timeout=TELEGRAM_TIMEOUT
            )
            if response.ok:
                return True
            log(f"Telegram HTTP {response.status_code}: {response.text[:200]}")
        except Exception as exc:
            log(f"Telegram send error: {exc}")
        finally:
            if response is not None:
                response.close()
        time.sleep(0.5)

    return False


def handle_trade_result(pair, payout, is_win, entry_price, exit_price):
    display = format_display_pair(pair)
    if is_win:
        msg = (
            f"✅ WIN (estimasyon pri) | {display} | "
            f"{format_price(entry_price)} → {format_price(exit_price)}"
        )
    else:
        register_loss(pair)
        msg = (
            f"❌ LOSS (estimasyon pri) | {display} | "
            f"{format_price(entry_price)} → {format_price(exit_price)} | "
            f"Pè a an poz 60 minit"
        )
    send_telegram_fn(msg)


def _to_dataframe(candles_or_df):
    if isinstance(candles_or_df, pd.DataFrame):
        return candles_or_df.reset_index(drop=True)
    if not candles_or_df:
        return pd.DataFrame()
    return pd.DataFrame(candles_or_df).reset_index(drop=True)


def evaluate_price_action(candles_or_df, pair, payout, next_candle_str):
    """Scanner 30 Bouji (Sipò/Rezistans 30m + Estrikti 15m + Pullback & Breakout pwòp)."""
    df = _to_dataframe(candles_or_df)
    if len(df) < MIN_CANDLES:
        return None, None, 0.0

    required = {"open", "high", "low", "close"}
    if not required.issubset(df.columns):
        return None, None, 0.0

    try:
        w30 = df.iloc[-31:-1]
        w15 = df.iloc[-16:-1]
        last5 = df.iloc[-6:-1]
        last4 = df.iloc[-4:]
        c_prev1 = df.iloc[-2]
        c_curr = df.iloc[-1]

        price = float(c_curr["close"])
        if not np.isfinite(price):
            return None, None, 0.0

        # 1. ANTI-OVEREXTENSION: Bloke 4 bouji menm koulè youn apre lòt
        if bool((last4["close"] > last4["open"]).all()) or bool((last4["close"] < last4["open"]).all()):
            return None, None, 0.0

        # 2. Gran Sipò & Rezistans sou 30 bouji (tout ekran 30 minit lan)
        res_30 = float(w30["high"].max())
        sup_30 = float(w30["low"].min())
        range_30 = (res_30 - sup_30) + 1e-9

        # Sipò & Rezistans lokal
        box = df.iloc[-15:-3]
        res_local = float(box["high"].max())
        sup_local = float(box["low"].min())
        box_height = (res_local - sup_local) + 1e-9

        # 3. Estrikti 15 Bouji (Premye 7 vs Dènye 8)
        part1 = w15.iloc[:7]
        part2 = w15.iloc[7:]
        hh = float(part2["high"].max()) > float(part1["high"].max())
        hl = float(part2["low"].min()) > float(part1["low"].min())
        lh = float(part2["high"].max()) < float(part1["high"].max())
        ll = float(part2["low"].min()) < float(part1["low"].min())

        # 4. Anatomi Bouji Aktyèl la
        curr_high = float(c_curr["high"])
        curr_low = float(c_curr["low"])
        curr_open = float(c_curr["open"])
        curr_range = (curr_high - curr_low) + 1e-9
        curr_body = abs(price - curr_open)
        body_pct = (curr_body / curr_range) * 100.0
        top_wick_pct = ((curr_high - max(curr_open, price)) / curr_range) * 100.0
        bot_wick_pct = ((min(curr_open, price) - curr_low) / curr_range) * 100.0

