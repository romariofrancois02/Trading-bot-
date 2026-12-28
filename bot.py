import os
import sys
import json
import time
import logging
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# ============================================================
# ROMARIO CANDLE SCAN 15 — PURE PRICE ACTION (KORIJE)
# M1 | 15 CANDLES + LIVE 50s CANDLE | 60s EXPIRATION
# Direct Telegram alert 8-12 seconds before next candle.
# Manual alerts only — NO automatic trading.
# ============================================================

VERSION = "ROMARIO CANDLE SCAN 15 — PURE PRICE ACTION"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60
CANDLE_LIMIT = 150
ANALYSIS_CANDLES = 15
MIN_HISTORY = 30

MIN_PAYOUT = 88.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580
MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 120

SIGNAL_SECONDS_MIN = 8
SIGNAL_SECONDS_MAX = 12

MIN_DIRECTION_SCORE = 6
MIN_SCORE_MARGIN = 2
SR_LOOKBACK = 10
SR_PROXIMITY = 0.18

SKIP_SYMBOLS = {"LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc", "IRRUSD_otc", "GME_otc"}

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
sent_candles = set()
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
            "User-Agent": "Romario-Candle-Scan-15/1.1",
            "Accept": "application/json"
        })
    return _thread_local.session


def normalize_payout(raw_value):
    payout = float(raw_value)
    if 0.0 < payout <= 1.0:
        payout *= 100.0
    return payout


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


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def is_symbol_blocked(symbol):
    s = str(symbol).strip()
    if s in SKIP_SYMBOLS:
        return True
    with _state_lock:
        until = symbol_503_until.get(s, 0.0)
    return time.time() < until


def register_symbol_503(symbol):
    with _state_lock:
        symbol_503_until[str(symbol).strip()] = time.time() + 1800


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    symbol_param = (params or {}).get("symbol", "")
    single_symbol = bool(symbol_param) and "," not in str(symbol_param)
    attempts = 1 if stream else (2 if single_symbol else 3)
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
                body = response.text[:200]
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
                if status == 503 and single_symbol:
                    register_symbol_503(symbol_param)
                    raise RuntimeError(f"503 for {symbol_param}; 30-minute cooldown")
                if attempt < attempts:
                    time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])
                    continue
                raise RuntimeError(f"OTCharts HTTP {status}")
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


def send_telegram(message):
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
            log(f"Telegram error: {exc}")
        finally:
            if response is not None:
                response.close()
        time.sleep(0.5)
    return False


def candle_direction(c):
    if c["close"] > c["open"]:
        return "CALL"
    if c["close"] < c["open"]:
        return "PUT"
    return "FLAT"


def candle_parts(c):
    full_range = max(c["high"] - c["low"], 1e-12)
    body = abs(c["close"] - c["open"])
    upper = max(0.0, c["high"] - max(c["open"], c["close"]))
    lower = max(0.0, min(c["open"], c["close"]) - c["low"])
    return {
        "range": full_range,
        "body": body,
        "body_ratio": body / full_range,
        "upper_wick": upper,
        "lower_wick": lower,
        "upper_ratio": upper / full_range,
        "lower_ratio": lower / full_range,
    }


def analyze_price_action(candles):
    """
    Analize 15 dènye bouji yo (enkli bouji aktif la nan 50yèm segonn li).
    """
    if len(candles) < ANALYSIS_CANDLES:
        return None, "not_enough_candles"

    cs = candles[-ANALYSIS_CANDLES:]
    last = cs[-1]
    previous = cs[-2]
    parts = [candle_parts(c) for c in cs]
    last_parts = parts[-1]

    # Pwoteksyon kont 4 bouji menm koulè youn apre lòt (evite bout kous la)
    last4_dirs = [candle_direction(c) for c in cs[-4:]]
    if last4_dirs.count("CALL") == 4 or last4_dirs.count("PUT") == 4:
        return None, "blocked_4_same_color_overextended"

    call_score = 0
    put_score = 0
    reasons = []

    older = cs[:7]
    newer = cs[7:]
    old_high = max(c["high"] for c in older)
    old_low = min(c["low"] for c in older)
    new_high = max(c["high"] for c in newer)
    new_low = min(c["low"] for c in newer)

    if new_high > old_high and new_low > old_low:
        call_score += 2
        reasons.append("structure higher highs/lows")
    elif new_high < old_high and new_low < old_low:
        put_score += 2
        reasons.append("structure lower highs/lows")

    recent = cs[-5:]
    call_bodies = sum(
        abs(c["close"] - c["open"]) for c in recent if candle_direction(c) == "CALL"
    )
    put_bodies = sum(
        abs(c["close"] - c["open"]) for c in recent if candle_direction(c) == "PUT"
    )
    if call_bodies > put_bodies * 1.25:
        call_score += 2
        reasons.append("buyers' body pressure")
    elif put_bodies > call_bodies * 1.25:
        put_score += 2
        reasons.append("sellers' body pressure")

    prev_top = max(previous["open"], previous["close"])
    prev_bottom = min(previous["open"], previous["close"])
    last_top = max(last["open"], last["close"])
    last_bottom = min(last["open"], last["close"])

    if (candle_direction(previous) == "PUT"
            and candle_direction(last) == "CALL"
            and last_top >= prev_top and last_bottom <= prev_bottom):
        call_score += 2
        reasons.append("bullish body engulfing")
    elif (candle_direction(previous) == "CALL"
            and candle_direction(last) == "PUT"
            and last_top >= prev_top and last_bottom <= prev_bottom):
        put_score += 2
        reasons.append("bearish body engulfing")

    if last_parts["lower_wick"] >= max(last_parts["body"] * 1.5, 1e-12) and last_parts["lower_ratio"] >= 0.35:
        call_score += 2
        reasons.append("lower-wick rejection")
    if last_parts["upper_wick"] >= max(last_parts["body"] * 1.5, 1e-12) and last_parts["upper_ratio"] >= 0.35:
        put_score += 2
        reasons.append("upper-wick rejection")

    close_location = (last["close"] - last["low"]) / max(last["high"] - last["low"], 1e-12)
    if close_location >= 0.80 and candle_direction(last) == "CALL":
        call_score += 1
        reasons.append("strong bullish close")
    elif close_location <= 0.20 and candle_direction(last) == "PUT":
        put_score += 1
        reasons.append("strong bearish close")

