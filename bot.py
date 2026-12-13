import os
import sys
import json
import time
import math
import logging
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# =====================================================
# ROMARIO PRO — OTC M1 / EXPIRATION 60s
# Estrateji (15):
#  1. AUTO_CHART  2. LEVELS_PLUS  3. POC_30      4. POC_120
#  5. EMA9_VWAP   6. VWAP_TREND   7. RSI_14      8. WICK_REJ
#  9. BODY_MOM   10. ZONE_GUARD  11. BB_BOUNCE  12. MACD_MOM
# 13. STOCH_RSI  14. ATR_GUARD  15. ENGULF_REJ
# Final: min 10/15 + WICK_REJ + opp <= 3 + Konfidans >= 78.0%.
# PREPARE: min 9/15 + WICK_REJ + opp <= 3 + Konfidans >= 76.0%.
# Manual alerts only. No automatic trading.
# =====================================================
VERSION = "ROMARIO PRO"
BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60
EXPIRATION = 60
MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 360
MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 180
CANDLE_LIMIT = 150
MIN_CANDLES = 122

# Strategy & confidence settings (15 strategies)
TOTAL_STRATEGIES = 15
MIN_STRATEGIES_PASS = 10
PREPARE_MIN_STRATEGIES = 9
MIN_CONFIDENCE = 78.0
PREPARE_MIN_CONFIDENCE = 76.0
MAX_OPPOSITE_VOTES = 3
REQUIRE_WICK_AGREEMENT = True
ALLOW_CRYPTO_STOCK_OTC = False
SEND_CANCELLED_TELEGRAM = False

AUTO_CHART_LOOKBACK = 12
LEVELS_LOOKBACK = 40
POC30_PERIOD = 30
POC120_PERIOD = 120
POC_BINS = 24
LEVEL_TOUCH_TOLERANCE = 0.0015

# EMA 9 + VWAP settings
EMA9_PERIOD = 9
VWAP_LOOKBACK = 30
PULLBACK_LOOKBACK = 5
MAX_CROSSES_FLAT = 3
FLAT_SPREAD_RATIO = 0.00035
MAX_EXTENSION_RATIO = 0.0035

# RSI 14 settings
RSI_PERIOD = 14
RSI_OVERBOUGHT_MAX = 72.0
RSI_OVERSOLD_MIN = 28.0
RSI_CALL_MIN = 45.0
RSI_PUT_MAX = 55.0

# Wick rejection & body momentum settings
WICK_MIN_RATIO = 0.35
OPPOSITE_WICK_MAX_RATIO = 0.25
MIN_BODY_TO_RANGE_RATIO = 0.45

# Zone reversal guard settings
ZONE_LOOKBACK = 20
ZONE_TOLERANCE = 0.0020

# Bollinger Bands settings (Strategy 11)
BB_PERIOD = 20
BB_STD_MULT = 2.0

# MACD settings (Strategy 12)
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9

# Stochastic RSI settings (Strategy 13)
STOCH_RSI_PERIOD = 14
STOCH_K_PERIOD = 3
STOCH_D_PERIOD = 3

# ATR volatility / spike guard settings (Strategy 14)
ATR_PERIOD = 14
MAX_SPIKE_ATR_MULT = 2.1

# Pre-alert / confirmation timing
PRE_ALERT_MAX = 18.0
PRE_ALERT_MIN = 5.0
CONFIRM_WINDOW_MAX = 2.0
CONFIRM_WINDOW_MIN = 0.0

# Pair filtering and cooldown
MAJOR_CURRENCIES = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"}
CRYPTO_TICKERS = {"BTC", "ETH", "BNB", "SOL", "XRP", "ADA", "DOGE", "LTC", "TRX", "TON", "AVAX", "LINK", "DOT", "MATIC"}
TOXIC_CURRENCIES = (
    "TRY", "ZAR", "MXN", "BRL", "PLN", "RUB", "INR", "CNH", "CNY", "THB",
    "HUF", "SEK", "NOK", "MYR", "SYP", "NGN", "IDR", "OMR", "PKR", "UAH",
    "JOD", "YER", "BDT", "DZD", "ARS", "COP", "EGP", "KES", "MAD", "PHP", "VND"
)
LOSS_COOLDOWN_SECONDS = 1800

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10
TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (2, 5)
USER_TZ = timezone(timedelta(hours=-5))

API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
_thread_local = threading.local()
sent_candles = {}
sent_pre_alerts = {}
pair_cooldown = {}
last_scan_time = time.time()


class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=30):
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
            "User-Agent": "RomarioPro-15Strategy/1.5",
            "Accept": "application/json"
        })
    return _thread_local.session


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def format_display_pair(symbol):
    raw = str(symbol).strip()
    suffix = ""
    core = raw
    if raw.lower().endswith("_otc") or raw.lower().endswith("-otc"):
        core, suffix = raw[:-4], "_otc"
    clean = core.replace("/", "").replace("#", "")
    if len(clean) == 6 and clean.isalpha() and not core.startswith("#"):
        return f"{clean[:3].upper()}/{clean[3:].upper()}{suffix}"
    return raw


def is_clean_pair(symbol):
    up = symbol.strip().upper()
    if up.startswith("#"):
        return ALLOW_CRYPTO_STOCK_OTC
    base = up.replace("_OTC", "").replace("-OTC", "").replace("/", "")
    if any(code in base for code in TOXIC_CURRENCIES):
        return False
    if len(base) == 6 and base.isalpha():
        c1, c2 = base[:3], base[3:]
        if not ALLOW_CRYPTO_STOCK_OTC and (c1 in CRYPTO_TICKERS or c2 in CRYPTO_TICKERS):
            return False
        return c1 in MAJOR_CURRENCIES and c2 in MAJOR_CURRENCIES
    if not ALLOW_CRYPTO_STOCK_OTC and any(t in base for t in CRYPTO_TICKERS):
        return False
    return ALLOW_CRYPTO_STOCK_OTC


def compute_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


def can_send_signal(pair, entry_time, commit=False):
    now = time.time()
    if now < pair_cooldown.get(pair, 0):
        return False, "pair_in_30m_cooldown"
    if sent_candles.get(pair) == entry_time:
        return False, "duplicate_candle_blocked"
    if commit:
        sent_candles[pair] = entry_time
    return True, "ok"


def can_send_pre_alert(pair, bar_time, commit=False):
    key = (pair, int(bar_time))
    if sent_pre_alerts.get(key):
        return False
    if commit:
        sent_pre_alerts[key] = True
    return True


def register_loss(pair):
    pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    attempts = 1 if stream else 4
    backoffs = (0.8, 1.5, 2.5)
    for attempt in range(1, attempts + 1):
        response = None
        try:
            response = get_session().get(
                url, params=params,
                timeout=(API_CONNECT_TIMEOUT, None if stream else API_READ_TIMEOUT),
                stream=stream
            )
            if stream and response.status_code == 400:
                body = response.text[:200]
                response.close()
                raise StreamBadRequestError(f"400 Bad Request: {body}")
            if response.status_code == 429:
                try:
                    wait = max(25, int(float(response.headers.get("Retry-After", 30))))
                except (TypeError, ValueError):
                    wait = 30
                response.close()
                raise StreamRateLimitError("OTCharts rate limit", wait)
            if response.status_code in (502, 503, 504) and attempt < attempts:
                status = response.status_code
                response.close()
                delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                log(f"HTTP {status} {path}; retry in {delay}s")
                time.sleep(delay)
                continue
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
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for _ in range(TELEGRAM_ATTEMPTS):
        response = None
        try:
            response = requests.post(
                url, json={"chat_id": TELEGRAM_CHAT_ID, "text": str(message)},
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


def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction, confidence):
    msg = (
        f"⚡ PREPARE {direction}: {format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"📈 Konfidans: {confidence:.1f}%\n"
        f"⏳ Siyal final ap tann konfimasyon. Antre prevwa: {entry_time_str} UTC-5"
        f" | {int(max(1, sec_left))}s rete"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction, reason=""):
    if not SEND_CANCELLED_TELEGRAM:
        return False
    detail = f" ({reason})" if reason else ""
    return send_telegram_fn(
        f"❌ ANILE: {format_display_pair(symbol)} ({direction}) — kondisyon yo pa konfime{detail}."
    )


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    direction = signal_data["direction"]
    emoji = "🟢" if direction == "CALL" else "🔴"
    quote = entry_quote if entry_quote is not None else signal_data["ref_quote"]
    return (
        f"🤖 {VERSION}\n"
        f"{emoji} {direction} | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"📈 Konfidans: {signal_data['confidence']:.1f}% (Min: {MIN_CONFIDENCE:.0f}%)\n"
        f"📊 Konfime: {signal_data['passed_rules']}/{TOTAL_STRATEGIES}\n"
        f"🎯 Kot referans: {format_price(quote)}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)\n"
        f"⚠️ Siyal teknik, pa garanti WIN. Verifye sou demo."
    )


def handle_trade_result(pair, payout, is_win, entry_price, exit_price, signal_data=None):
    display = format_display_pair(pair)
    extra = ""
    if signal_data:
        extra = f" | conf={signal_data.get('confidence', 0):.1f}% | {signal_data.get('passed_rules', 0)}/{TOTAL_STRATEGIES}"
    if is_win:
        msg = f"✅ WIN (estimasyon pri) | {display} | {format_price(entry_price)} → {format_price(exit_price)}{extra}"
    else:
        register_loss(pair)
        msg = f"❌ LOSS (estimasyon pri) | {display} | {format_price(entry_price)} → {format_price(exit_price)}{extra} | Pè a an poz 30 minit"
    send_telegram_fn(msg)


# =====================================================
# STRATEGY 1 — AUTO CHART
# =====================================================
def candle_direction(candle):
    if candle["close"] > candle["open"]:
        return 1
    if candle["close"] < candle["open"]:
        return -1
    return 0


def auto_chart_signal(candles):
    if len(candles) < AUTO_CHART_LOOKBACK:
        return None
    w = candles[-AUTO_CHART_LOOKBACK:]
    highs, lows = [c["high"] for c in w], [c["low"] for c in w]
    first_high, last_high = max(highs[:6]), max(highs[-6:])
    first_low, last_low = min(lows[:6]), min(lows[-6:])
    up_count = sum(candle_direction(c) == 1 for c in w[-5:])
    down_count = sum(candle_direction(c) == -1 for c in w[-5:])
    if last_high > first_high and last_low > first_low and up_count >= 3 and w[-1]["close"] > w[-5]["close"]:
        return "CALL"
    if last_high < first_high and last_low < first_low and down_count >= 3 and w[-1]["close"] < w[-5]["close"]:
        return "PUT"
    return None


# =====================================================
# STRATEGY 2 — LEVELS+
# =====================================================
def levels_plus_signal(candles):
    if len(candles) < LEVELS_LOOKBACK + 2:
        return None
    w = candles[-(LEVELS_LOOKBACK + 1):-1]
    support = min(c["low"] for c in w)
    resistance = max(c["high"] for c in w)
    prev, last = candles[-2], candles[-1]
    rng = last["high"] - last["low"]
    if rng <= 0:
        return None
    lower_wick = min(last["open"], last["close"]) - last["low"]
    upper_wick = last["high"] - max(last["open"], last["close"])
    near_support = last["low"] <= support * (1 + LEVEL_TOUCH_TOLERANCE)
    near_resistance = last["high"] >= resistance * (1 - LEVEL_TOUCH_TOLERANCE)
    if near_support and last["close"] > support and last["close"] > last["open"] and lower_wick / rng >= 0.30 and prev["close"] <= prev["open"]:
        return "CALL"
    if near_resistance and last["close"] < resistance and last["close"] < last["open"] and upper_wick / rng >= 0.30 and prev["close"] >= prev["open"]:
        return "PUT"
    return None


# =====================================================
# STRATEGIES 3 & 4 — POC 30 / POC 120
# =====================================================
def calculate_poc(candles, period):
    if len(candles) < period:
        return None
    w = candles[-period:]
    low = min(c["low"] for c in w)
    high = max(c["high"] for c in w)
    if high <= low:
        return None
    step = (high - low) / POC_BINS
    bins = [0.0] * POC_BINS
    for c in w:
        typical = (c["high"] + c["low"] + c["close"]) / 3.0
        idx = max(0, min(POC_BINS - 1, int((typical - low) / step)))
        try:
            volume = float(c.get("volume", 1.0) or 1.0)
        except (TypeError, ValueError):
            volume = 1.0
        bins[idx] += max(0.0, volume)
    if max(bins) <= 0:
        return None
    idx = bins.index(max(bins))
    return low + (idx + 0.5) * step


def poc_signal(candles, period):
    if len(candles) < period + 1:
        return None
    poc = calculate_poc(candles[:-1], period)
    if poc is None:
        return None
    prev, last = candles[-2], candles[-1]
    if prev["close"] < poc and last["close"] > poc and last["close"] > last["open"]:
        return "CALL"
    if prev["close"] > poc and last["close"] < poc and last["close"] < last["open"]:
        return "PUT"
    return None


def poc30_signal(candles):
    return poc_signal(candles, POC30_PERIOD)


def poc120_signal(candles):
    return poc_signal(candles, POC120_PERIOD)


# =====================================================
# STRATEGIES 5 & 6 — EMA 9 + VWAP PULLBACK & VWAP TREND
# =====================================================
def compute_ema_series(values, period):
    if not values or len(values) < period:
        return []
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    series = [ema]
    for price in values[period:]:
        ema = (price - ema) * k + ema
        series.append(ema)
    return series


def compute_vwap_series(candles, lookback=VWAP_LOOKBACK):
    if len(candles) < lookback:
        return []
    series = []
    for end_idx in range(lookback, len(candles) + 1):
        window = candles[end_idx - lookback:end_idx]
        pv_sum = 0.0
        vol_sum = 0.0
        for c in window:
            typical = (c["high"] + c["low"] + c["close"]) / 3.0
            try:
                vol = float(c.get("volume", 1.0) or 1.0)
            except (TypeError, ValueError):
                vol = 1.0
            vol = max(1e-9, vol)
            pv_sum += typical * vol
            vol_sum += vol
        series.append(pv_sum / vol_sum if vol_sum > 0 else window[-1]["close"])
    return series


def align_ema_and_vwap(candles):
    min_needed = max(EMA9_PERIOD + PULLBACK_LOOKBACK + 2, VWAP_LOOKBACK + PULLBACK_LOOKBACK + 2)
    if len(candles) < min_needed:
        return None
    closes = [c["close"] for c in candles]
    ema_raw = compute_ema_series(closes, EMA9_PERIOD)
    vwap_raw = compute_vwap_series(candles, VWAP_LOOKBACK)
    if not ema_raw or not vwap_raw:
        return None
    n = min(len(ema_raw), len(vwap_raw))
    return candles[-n:], ema_raw[-n:], vwap_raw[-n:]


def is_ema_vwap_flat(ema_series, vwap_series):
    check_len = min(len(ema_series), len(vwap_series), 8)
    if check_len < 4:
        return True
    e_sub = ema_series[-check_len:]
    v_sub = vwap_series[-check_len:]
    crosses = 0
    for i in range(1, check_len):
        prev_diff = e_sub[i - 1] - v_sub[i - 1]
        curr_diff = e_sub[i] - v_sub[i]
        if prev_diff == 0 or (prev_diff > 0 > curr_diff) or (prev_diff < 0 < curr_diff):
            crosses += 1
    ref_price = max(1e-9, abs(v_sub[-1]))
    avg_gap = sum(abs(e_sub[i] - v_sub[i]) for i in range(check_len)) / check_len
    if crosses >= MAX_CROSSES_FLAT and (avg_gap / ref_price) < FLAT_SPREAD_RATIO:
        return True
    return False


def is_overextended(last_candle, ema9, vwap):
    ref_price = max(1e-9, abs(ema9))
    dist_ema = abs(last_candle["close"] - ema9) / ref_price
    dist_vwap = abs(last_candle["close"] - vwap) / ref_price
    return dist_ema > MAX_EXTENSION_RATIO and dist_vwap > MAX_EXTENSION_RATIO


def ema9_vwap_pullback_signal(candles):
    aligned = align_ema_and_vwap(candles)
    if aligned is None:
        return None
    bars, ema_s, vwap_s = aligned
    if len(bars) < PULLBACK_LOOKBACK + 1:
        return None
    if is_ema_vwap_flat(ema_s, vwap_s):
        return None

    last_bar = bars[-1]
    ema9 = ema_s[-1]
    vwap = vwap_s[-1]

    if is_overextended(last_bar, ema9, vwap):
        return None

    recent_bars = bars[-(PULLBACK_LOOKBACK + 1):-1]
    recent_ema = ema_s[-(PULLBACK_LOOKBACK + 1):-1]
    recent_vwap = vwap_s[-(PULLBACK_LOOKBACK + 1):-1]

    if ema9 > vwap and last_bar["close"] > last_bar["open"] and last_bar["close"] > ema9:
        broke_vwap_down = any(
            b["low"] < v * (1.0 - LEVEL_TOUCH_TOLERANCE)
            for b, v in zip(recent_bars, recent_vwap)
        ) or (last_bar["low"] < vwap * (1.0 - LEVEL_TOUCH_TOLERANCE))

        touched_zone_call = any(
            b["low"] <= max(e, v) * (1.0 + LEVEL_TOUCH_TOLERANCE * 0.5)
            and b["high"] >= min(e, v) * (1.0 - LEVEL_TOUCH_TOLERANCE * 0.5)
            for b, e, v in zip(recent_bars, recent_ema, recent_vwap)
        ) or (
            last_bar["low"] <= max(ema9, vwap) * (1.0 + LEVEL_TOUCH_TOLERANCE * 0.5)
            and last_bar["high"] >= min(ema9, vwap) * (1.0 - LEVEL_TOUCH_TOLERANCE * 0.5)
        )

        if touched_zone_call and not broke_vwap_down:
            return "CALL"

    if ema9 < vwap and last_bar["close"] < last_bar["open"] and last_bar["close"] < ema9:
        broke_vwap_up = any(
            b["high"] > v * (1.0 + LEVEL_TOUCH_TOLERANCE)
            for b, v in zip(recent_bars, recent_vwap)
        ) or (last_bar["high"] > vwap * (1.0 + LEVEL_TOUCH_TOLERANCE))

        touched_zone_put = any(
            b["high"] >= min(e, v) * (1.0 - LEVEL_TOUCH_TOLERANCE * 0.5)
            and b["low"] <= max(e, v) * (1.0 + LEVEL_TOUCH_TOLERANCE * 0.5)
            for b, e, v in zip(recent_bars, recent_ema, recent_vwap)
        ) or (
            last_bar["high"] >= min(ema9, vwap) * (1.0 - LEVEL_TOUCH_TOLERANCE * 0.5)
            and last_bar["low"] <= max(ema9, vwap) * (1.0 + LEVEL_TOUCH_TOLERANCE * 0.5)
        )

        if touched_zone_put and not broke_vwap_up:
            return "PUT"

    return None


def vwap_trend_signal(candles):
    aligned = align_ema_and_vwap(candles)
    if aligned is None:
        return None
    bars, ema_s, vwap_s = aligned
    if is_ema_vwap_flat(ema_s, vwap_s):
        return None
    last_bar = bars[-1]
    ema9 = ema_s[-1]
    vwap = vwap_s[-1]
    if is_overextended(last_bar, ema9, vwap):
        return None
    if ema9 > vwap and last_bar["close"] > vwap and last_bar["close"] >= last_bar["open"]:
        return "CALL"
    if ema9 < vwap and last_bar["close"] < vwap and last_bar["close"] <= last_bar["open"]:
        return "PUT"
    return None


# =====================================================
# STRATEGY 7 — RSI 14
# =====================================================
def compute_rsi_series(closes, period=RSI_PERIOD):
    if not closes or len(closes) <= period:
        return []
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def to_rsi(g, l):
        if l == 0:
            return 100.0 if g > 0 else 50.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    rsi_vals = [to_rsi(avg_gain, avg_loss)]
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsi_vals.append(to_rsi(avg_gain, avg_loss))
    return rsi_vals


def rsi14_signal(candles):
    if len(candles) < RSI_PERIOD + 2:
        return None
    closes = [c["close"] for c in candles]
    rsi_vals = compute_rsi_series(closes, RSI_PERIOD)
    if len(rsi_vals) < 2:
        return None
    prev_rsi, curr_rsi = rsi_vals[-2], rsi_vals[-1]
    last = candles[-1]
    if RSI_CALL_MIN <= curr_rsi <= RSI_OVERBOUGHT_MAX and curr_rsi > prev_rsi and last["close"] > last["open"]:
        return "CALL"
    if RSI_OVERSOLD_MIN <= curr_rsi <= RSI_PUT_MAX and curr_rsi < prev_rsi and last["close"] < last["open"]:
        return "PUT"
    return None


# =====================================================
# STRATEGY 8 — WICK REJECTION
# =====================================================
def wick_rejection_signal(candles):
    if len(candles) < 2:
        return None
    last = candles[-1]
    rng = last["high"] - last["low"]
    if rng <= 0:
        return None
    upper_wick = last["high"] - max(last["open"], last["close"])
    lower_wick = min(last["open"], last["close"]) - last["low"]
    upper_ratio = upper_wick / rng
    lower_ratio = lower_wick / rng

    if last["close"] > last["open"] and lower_ratio >= WICK_MIN_RATIO and upper_ratio <= OPPOSITE_WICK_MAX_RATIO:
        return "CALL"
    if last["close"] < last["open"] and upper_ratio >= WICK_MIN_RATIO and lower_ratio <= OPPOSITE_WICK_MAX_RATIO:
        return "PUT"
    return None


# =====================================================
# STRATEGY 9 — CANDLE BODY MOMENTUM
# =====================================================
def candle_body_momentum_signal(candles):
    if len(candles) < 2:
        return None
    last = candles[-1]
    rng = last["high"] - last["low"]
    if rng <= 0:
        return None
    body = abs(last["close"] - last["open"])
    body_ratio = body / rng
    if body_ratio < MIN_BODY_TO_RANGE_RATIO:
        return None
    if last["close"] > last["open"]:
        return "CALL"
    if last["close"] < last["open"]:
        return "PUT"
    return None


# =====================================================
# STRATEGY 10 — ZONE REVERSAL GUARD
# =====================================================
def zone_reversal_guard_signal(candles):
    if len(candles) < ZONE_LOOKBACK + 2:
        return None
    zone_bars = candles[-(ZONE_LOOKBACK + 1):-1]
    prev, last = candles[-2], candles[-1]
    zone_low = min(c["low"] for c in zone_bars)
    zone_high = max(c["high"] for c in zone_bars)

    support_bounces = sum(
        1 for c in zone_bars
        if c["low"] <= zone_low * (1.0 + ZONE_TOLERANCE)
        and (c["close"] > c["open"] or (c["high"] - c["low"] > 0 and (min(c["open"], c["close"]) - c["low"]) / (c["high"] - c["low"]) >= 0.30))
    )
    resistance_rejections = sum(
        1 for c in zone_bars
        if c["high"] >= zone_high * (1.0 - ZONE_TOLERANCE)
        and (c["close"] < c["open"] or (c["high"] - c["low"] > 0 and (c["high"] - max(c["open"], c["close"])) / (c["high"] - c["low"]) >= 0.30))
    )

    if (
        last["close"] > last["open"]
        and last["low"] <= zone_low * (1.0 + ZONE_TOLERANCE * 1.5)
        and support_bounces >= 2
        and not (prev["close"] < prev["open"] and last["close"] < prev["low"])
    ):
        return "CALL"

    if (
        last["close"] < last["open"]
        and last["high"] >= zone_high * (1.0 - ZONE_TOLERANCE * 1.5)
        and resistance_rejections >= 2
        and not (prev["close"] > prev["open"] and last["close"] > prev["high"])
    ):
        return "PUT"

    return None


# =====================================================
# STRATEGY 11 — BOLLINGER BANDS BOUNCE (20, 2.0)
# =====================================================
def bb_bounce_signal(candles):
    if len(candles) < BB_PERIOD + 1:
        return None
    w = candles[-BB_PERIOD:]
    closes = [c["close"] for c in w]
    mean = sum(closes) / BB_PERIOD
    variance = sum((x - mean) ** 2 for x in closes) / BB_PERIOD
    std = math.sqrt(max(0.0, variance))
    if std <= 0:
        return None
    upper = mean + BB_STD_MULT * std
    lower = mean - BB_STD_MULT * std
    last = candles[-1]
    if last["low"] <= lower * (1.0 + LEVEL_TOUCH_TOLERANCE) and last["close"] > lower and last["close"] > last["open"]:
        return "CALL"
    if last["high"] >= upper * (1.0 - LEVEL_TOUCH_TOLERANCE) and last["close"] < upper and last["close"] < last["open"]:
        return "PUT"
    return None


# =====================================================
# STRATEGY 12 — MACD MOMENTUM (12, 26, 9)
# =====================================================
def macd_momentum_signal(candles):
    min_req = MACD_SLOW + MACD_SIGNAL + 2
    if len(candles) < min_req:
        return None
    closes = [c["close"] for c in candles]
    ema_fast = compute_ema_series(closes, MACD_FAST)
    ema_slow = compute_ema_series(closes, MACD_SLOW)
    if not ema_fast or not ema_slow:
        return None
    n = min(len(ema_fast), len(ema_slow))
    macd_line = [ema_fast[-n + i] - ema_slow[-n + i] for i in range(n)]
    if len(macd_line) < MACD_SIGNAL + 2:
        return None
    signal_line = compute_ema_series(macd_line, MACD_SIGNAL)
    m = min(len(macd_line), len(signal_line))
    if m < 2:
        return None
    hist_prev = macd_line[-2] - signal_line[-2]
    hist_curr = macd_line[-1] - signal_line[-1]
    if macd_line[-1] > signal_line[-1] and hist_curr > hist_prev and hist_curr > 0:
        return "CALL"
    if macd_line[-1] < signal_line[-1] and hist_curr < hist_prev and hist_curr < 0:
        return "PUT"
    return None


# =====================================================
# STRATEGY 13 — STOCHASTIC RSI (14, 3, 3)
# =====================================================
def stoch_rsi_signal(candles):
    rsi_vals = compute_rsi_series([c["close"] for c in candles], STOCH_RSI_PERIOD)
    if len(rsi_vals) < STOCH_RSI_PERIOD + STOCH_K_PERIOD + STOCH_D_PERIOD:
        return None
    k_series = []
    for end_i in range(STOCH_RSI_PERIOD, len(rsi_vals) + 1):
        sub = rsi_vals[end_i - STOCH_RSI_PERIOD:end_i]
        lo, hi = min(sub), max(sub)
        if hi - lo <= 1e-9:
            k_series.append(50.0)
        else:
            k_series.append(((sub[-1] - lo) / (hi - lo)) * 100.0)
    if len(k_series) < STOCH_D_PERIOD + 2:
        return None
    d_series = []
    for end_i in range(STOCH_D_PERIOD, len(k_series) + 1):
        d_series.append(sum(k_series[end_i - STOCH_D_PERIOD:end_i]) / STOCH_D_PERIOD)
    if len(d_series) < 2:
        return None
    k_prev, k_curr = k_series[-2], k_series[-1]
    d_prev, d_curr = d_series[-2], d_series[-1]
    if k_curr < 82.0 and k_curr > d_curr and k_curr > k_prev:
        return "CALL"
    if k_curr > 18.0 and k_curr < d_curr and k_curr < k_prev:
        return "PUT"
    return None


# =====================================================
# STRATEGY 14 — ATR SPIKE GUARD (14)
# =====================================================
def compute_atr(candles, period=ATR_PERIOD):
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        prev_close = candles[i - 1]["close"]
        cur = candles[i]
        tr = max(
            cur["high"] - cur["low"],
            abs(cur["high"] - prev_close),
            abs(cur["low"] - prev_close)
        )
        trs.append(tr)
    if len(trs) < period:
        return None
    return sum(trs[-period:]) / float(period)


def atr_spike_guard_signal(candles):
    atr = compute_atr(candles, ATR_PERIOD)
    if atr is None or atr <= 0 or len(candles) < 2:
        return None
    last = candles[-1]
    rng = last["high"] - last["low"]
    if rng > atr * MAX_SPIKE_ATR_MULT:
        return None
    if last["close"] > last["open"]:
        return "CALL"
    if last["close"] < last["open"]:
        return "PUT"
    return None


# =====================================================
# STRATEGY 15 — ENGULFING & OPPOSITE WICK FILTER
# =====================================================
def engulfing_rejection_signal(candles):
    if len(candles) < 2:
        return None
    prev, last = candles[-2], candles[-1]
    rng = last["high"] - last["low"]
    if rng <= 0:
        return None
    upper_wick = last["high"] - max(last["open"], last["close"])
    lower_wick = min(last["open"], last["close"]) - last["low"]

    if last["close"] > last["open"] and (upper_wick / rng) <= OPPOSITE_WICK_MAX_RATIO:
        if prev["close"] < prev["open"] and last["close"] >= prev["open"]:
            return "CALL"
    if last["close"] < last["open"] and (lower_wick / rng) <= OPPOSITE_WICK_MAX_RATIO:
        if prev["close"] > prev["open"] and last["close"] <= prev["open"]:
            return "PUT"
    return None


def compute_confidence(candles, direction, passed, votes):
    """Calculates a 0-100 confidence score based on vote agreement + candle structure."""
    vote_ratio = passed / float(TOTAL_STRATEGIES)
    base_conf = vote_ratio * 100.0 + 12.0

    last = candles[-1]
    rng = max(1e-12, last["high"] - last["low"])
    body = abs(last["close"] - last["open"])
    body_strength = min(1.0, body / rng)

    bonus = 0.0
    if direction == "CALL" and last["close"] > last["open"]:
        bonus += 3.5 * body_strength
        if votes.get("EMA9_VWAP") == "CALL" and votes.get("VWAP_TREND") == "CALL":
            bonus += 2.5
        if votes.get("ZONE_GUARD") == "CALL" or votes.get("LEVELS_PLUS") == "CALL":
            bonus += 2.0
        if votes.get("ATR_GUARD") == "CALL":
            bonus += 1.5
        if votes.get("WICK_REJ") == "CALL":
            bonus += 2.0
    elif direction == "PUT" and last["close"] < last["open"]:
        bonus += 3.5 * body_strength
        if votes.get("EMA9_VWAP") == "PUT" and votes.get("VWAP_TREND") == "PUT":
            bonus += 2.5
        if votes.get("ZONE_GUARD") == "PUT" or votes.get("LEVELS_PLUS") == "PUT":
            bonus += 2.0
        if votes.get("ATR_GUARD") == "PUT":
            bonus += 1.5
        if votes.get("WICK_REJ") == "PUT":
            bonus += 2.0

    if direction == "CALL" and last["close"] < last["open"]:
        bonus -= 10.0
    elif direction == "PUT" and last["close"] > last["open"]:
        bonus -= 10.0

    return round(max(0.0, min(100.0, base_conf + bonus)), 1)


def evaluate_best_setup(candles, symbol=None, next_candle_time=None, for_prepare=False):
    """Evaluates all 15 strategies and returns the highest-confidence setup."""
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"
    if symbol and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    votes = {
        "AUTO_CHART": auto_chart_signal(candles),
        "LEVELS_PLUS": levels_plus_signal(candles),
        "POC_30": poc30_signal(candles),
        "POC_120": poc120_signal(candles),
        "EMA9_VWAP": ema9_vwap_pullback_signal(candles),
        "VWAP_TREND": vwap_trend_signal(candles),
        "RSI_14": rsi14_signal(candles),
        "WICK_REJ": wick_rejection_signal(candles),
        "BODY_MOM": candle_body_momentum_signal(candles),
        "ZONE_GUARD": zone_reversal_guard_signal(candles),
        "BB_BOUNCE": bb_bounce_signal(candles),
        "MACD_MOM": macd_momentum_signal(candles),
        "STOCH_RSI": stoch_rsi_signal(candles),
        "ATR_GUARD": atr_spike_guard_signal(candles),
        "ENGULF_REJ": engulfing_rejection_signal(candles),
    }

    min_pass_req = PREPARE_MIN_STRATEGIES if for_prepare else MIN_STRATEGIES_PASS
    min_conf_req = PREPARE_MIN_CONFIDENCE if for_prepare else MIN_CONFIDENCE
    reasons = []
    candidates = []

    for direction in ("CALL", "PUT"):
        passed = sum(v == direction for v in votes.values())
        opp = sum(v == ("PUT" if direction == "CALL" else "CALL") for v in votes.values())
        if opp > MAX_OPPOSITE_VOTES:
            reasons.append(f"{direction}:opp({opp})>{MAX_OPPOSITE_VOTES}")
            continue
        if passed <= opp:
            reasons.append(f"{direction}:opp({opp})>=pass({passed})")
            continue
        if REQUIRE_WICK_AGREEMENT and votes.get("WICK_REJ") != direction:
            reasons.append(f"{direction}:WICK_REJ={votes.get('WICK_REJ') or 'none'}")
            continue
        conf = compute_confidence(candles, direction, passed, votes)
        if passed < min_pass_req:
            reasons.append(f"{direction}:pass={passed}/{min_pass_req}")
            continue
        if conf < min_conf_req:
            reasons.append(f"{direction}:conf={conf:.1f}%<{min_conf_req:.1f}%")
            continue
        candidates.append((conf, passed, direction))

    if not candidates:
        return None, " | ".join(reasons) if reasons else "no_setup"

    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    best_conf, best_passed, best_dir = candidates[0]
    last = candles[-1]
    return {
        "direction": best_dir,
        "confidence": best_conf,
        "win_prob": int(round(best_conf)),
        "passed_rules": best_passed,
        "total_rules": TOTAL_STRATEGIES,
        "ref_quote": last["close"],
        "candle_time": last["time"],
        "votes": votes
    }, f"BEST_{best_dir} | conf={best_conf:.1f}% | votes={best_passed}/{TOTAL_STRATEGIES}"


def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None):
    return evaluate_best_setup(candles, symbol, next_candle_time, for_prepare=False)


def score_setup_quality(candles):
    if len(candles) < MIN_CANDLES:
        return 0.0
    best, _ = evaluate_best_setup(candles, for_prepare=True)
    if best:
        return round(100.0 + best["confidence"], 2)
    votes = [
        auto_chart_signal(candles),
        levels_plus_signal(candles),
        poc30_signal(candles),
        poc120_signal(candles),
        ema9_vwap_pullback_signal(candles),
        vwap_trend_signal(candles),
        rsi14_signal(candles),
        wick_rejection_signal(candles),
        candle_body_momentum_signal(candles),
        zone_reversal_guard_signal(candles),
        bb_bounce_signal(candles),
        macd_momentum_signal(candles),
        stoch_rsi_signal(candles),
        atr_spike_guard_signal(candles),
        engulfing_rejection_signal(candles),
    ]
    return round(16.0 + 5.6 * sum(v is not None for v in votes), 2)


# =====================================================
# OTCHARTS DATA
# =====================================================
def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible, seen = [], set()
    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or not is_clean_pair(symbol):
            continue
        if item.get("open") is False:
            continue
        try:
            payout = float(item.get("payout", 0.0))
        except (TypeError, ValueError):
            continue
        if payout < MIN_PAYOUT:
            continue
        seen.add(symbol)
        eligible.append({"symbol": symbol, "payout": payout})
    eligible.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return eligible


def get_candles(symbol):
    data = api_get("/v1/candles", params={
        "venue": VENUE, "symbol": symbol, "tf": TIMEFRAME, "limit": CANDLE_LIMIT
    })
    parsed = []
    for c in data.get("candles", []):
        try:
            parsed.append({
                "time": normalize_ts(c["time"]),
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"]),
                "volume": float(c.get("volume", 1.0) or 1.0)
            })
        except (KeyError, TypeError, ValueError):
            continue
    parsed.sort(key=lambda x: x["time"])
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


def download_all_histories(eligible):
    histories, ranked = {}, []
    log(f"Scanning {len(eligible)} OTC pairs with payout >= {MIN_PAYOUT:.0f}%")
    def fetch(item):
        candles = get_candles(item["symbol"])
        enriched = dict(item)
        enriched["setup_score"] = score_setup_quality(candles) if candles else 0.0
        return enriched, candles
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch, item): item for item in eligible}
        for future in as_completed(futures):
            try:
                item, candles = future.result()
                if candles:
                    histories[item["symbol"]] = candles
                    ranked.append(item)
            except Exception as exc:
                log(f"History error {futures[future]['symbol']}: {exc}")
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return histories, ranked


def refresh_ranked_pairs(eligible, histories):
    ranked = []
    for item in eligible:
        sym = item["symbol"]
        try:
            candles = get_candles(sym)
            if candles:
                histories[sym] = candles
                row = dict(item)
                row["setup_score"] = score_setup_quality(candles)
                ranked.append(row)
        except Exception as exc:
            log(f"Refresh error {sym}: {exc}")
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked or None


def build_live_window(symbol, histories, current_bar):
    hist = histories.get(symbol, [])
    clean = [c for c in hist if c["time"] < current_bar["time"]]
    return clean[-(CANDLE_LIMIT - 1):] + [dict(current_bar)]


def finalize_pending_trade(pending, last_prices):
    sym = pending["symbol"]
    entry = pending.get("entry_price")
    exit_price = pending.get("last_price") or last_prices.get(sym)
    if entry is None or exit_price is None:
        log(f"{sym}: no entry/exit tick; result not reported")
        return
    is_win = ((pending["direction"] == "CALL" and exit_price > entry) or
              (pending["direction"] == "PUT" and exit_price < entry))
    handle_trade_result(sym, pending["payout"], is_win, entry, exit_price, pending.get("signal_data"))
    log(f"{sym}: estimated result {'WIN' if is_win else 'LOSS'}")


def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored]
    payout_map = {x["symbol"]: x["payout"] for x in monitored}
    response = api_get("/v1/stream", params={"venue": VENUE, "symbol": ",".join(symbols)}, stream=True)
    connected_symbols = set()
    last_prices = {}
    signals_sent = 0
    locked_order = None
    staged_at = {}
    active_trade = None
    event_name = ""

    def emit_final_signal(sym, bar_time, quote, sec_left, signal_data):
        nonlocal signals_sent, active_trade, locked_order
        if signal_data["passed_rules"] < MIN_STRATEGIES_PASS or signal_data["confidence"] < MIN_CONFIDENCE:
            return False
        if REQUIRE_WICK_AGREEMENT and signal_data.get("votes", {}).get("WICK_REJ") != signal_data["direction"]:
            return False
        payout = payout_map.get(sym, MIN_PAYOUT)
        entry_ts = compute_entry_timestamp(bar_time)
        allowed, reason = can_send_signal(sym, entry_ts, commit=False)
        if not allowed:
            log(f"{sym}: signal blocked: {reason}")
            return False
        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        msg = format_signal_message(sym, payout, entry_str, signal_data, quote)
        if not send_telegram_fn(msg):
            return False
        can_send_signal(sym, entry_ts, commit=True)
        signals_sent += 1
        active_trade = {
            "symbol": sym, "payout": payout, "direction": signal_data["direction"],
            "entry_time": entry_ts, "expiry_time": entry_ts + EXPIRATION,
            "entry_price": None, "last_price": quote, "signal_data": signal_data
        }
        locked_order = None
        log(f"{sym}: FINAL {signal_data['direction']} conf={signal_data['confidence']:.1f}% {signal_data['passed_rules']}/{TOTAL_STRATEGIES}; next candle {entry_str}")
        return True

    log("Stream monitoring: " + ", ".join(symbols))
    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()
            if active_trade:
                if now >= active_trade["expiry_time"] + 3:
                    finalize_pending_trade(active_trade, last_prices)
                    return "stop"
            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"
            if active_trade is None and locked_order is None and time.time() - last_scan_time >= RESCAN_INTERVAL:
                return "rescan"
            if active_trade is None and locked_order is None and now >= deadline:
                return "stop"
            if not raw_line:
                event_name = ""
                continue
            line = raw_line.decode("utf-8", errors="replace").strip() if isinstance(raw_line, bytes) else raw_line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            try:
                data = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            if event_name == "connected":
                connected_symbols = set(data.get("symbols", []))
                log("Connected: " + ", ".join(sorted(connected_symbols)))
                continue
            if event_name != "tick":
                continue
            symbol = data.get("symbol")
            if connected_symbols and symbol not in connected_symbols:
                continue
            try:
                price = float(data["price"])
                feed_time = normalize_ts(data["time"])
            except (KeyError, TypeError, ValueError):
                continue
            last_prices[symbol] = price

            if active_trade:
                if symbol == active_trade["symbol"]:
                    active_trade["last_price"] = price
                    if active_trade["entry_price"] is None and feed_time >= active_trade["entry_time"]:
                        active_trade["entry_price"] = price
                        log(f"{symbol}: entry quote {format_price(price)}")
                    if feed_time >= active_trade["expiry_time"]:
                        finalize_pending_trade(active_trade, last_prices)
                        return "stop"
                continue

            bucket = (feed_time // TIMEFRAME) * TIMEFRAME
            if symbol not in current_bars:
                hist = histories.get(symbol, [])
                matching = [c for c in hist if c["time"] == bucket]
                histories[symbol] = [c for c in hist if c["time"] < bucket]
                if matching:
                    base = matching[-1]
                    current_bars[symbol] = {
                        "time": bucket, "open": base["open"],
                        "high": max(base["high"], price), "low": min(base["low"], price), "close": price
                    }
                else:
                    current_bars[symbol] = {"time": bucket, "open": price, "high": price, "low": price, "close": price}
                continue

            current = current_bars[symbol]
            if bucket > current["time"]:
                closed_bar = dict(current)
                histories.setdefault(symbol, []).append(closed_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]
                if locked_order and locked_order["symbol"] == symbol and locked_order["bar_time"] == closed_bar["time"]:
                    signal, diag = evaluate_best_setup(histories[symbol], symbol, compute_entry_timestamp(closed_bar["time"]), for_prepare=False)
                    if signal:
                        if emit_final_signal(symbol, closed_bar["time"], price, 1, signal):
                            active_trade["entry_price"] = price
                    else:
                        log(f"{symbol}: pre-alert cancelled: {diag}")
                        send_cancelled_pair_alert(symbol, locked_order["direction"], diag)
                        locked_order = None
                current_bars[symbol] = {"time": bucket, "open": price, "high": price, "low": price, "close": price}
                current = current_bars[symbol]
                if active_trade:
                    continue
            else:
                current["high"] = max(current["high"], price)
                current["low"] = min(current["low"], price)
                current["close"] = price

            seconds_left = (current["time"] + TIMEFRAME) - feed_time

            if locked_order is None and PRE_ALERT_MIN <= seconds_left <= PRE_ALERT_MAX:
                if now - staged_at.get(symbol, 0) >= 2:
                    staged_at[symbol] = now
                    best_prep = None
                    best_sym = None
                    best_cur = None
                    for sym_item in monitored:
                        s_code = sym_item["symbol"]
                        c_bar = current_bars.get(s_code)
                        if not c_bar:
                            continue
                        s_left = (c_bar["time"] + TIMEFRAME) - feed_time
                        if not (PRE_ALERT_MIN <= s_left <= PRE_ALERT_MAX):
                            continue
                        win = build_live_window(s_code, histories, c_bar)
                        cand, _ = evaluate_best_setup(win, s_code, compute_entry_timestamp(c_bar["time"]), for_prepare=True)
                        if cand and (best_prep is None or (cand["confidence"], cand["passed_rules"]) > (best_prep["confidence"], best_prep["passed_rules"])):
                            best_prep = cand
                            best_sym = s_code
                            best_cur = c_bar
                    if best_prep and best_sym and best_cur and can_send_pre_alert(best_sym, best_cur["time"], commit=False):
                        can_send_pre_alert(best_sym, best_cur["time"], commit=True)
                        locked_order = {"symbol": best_sym, "bar_time": best_cur["time"], "direction": best_prep["direction"]}
                        entry_str = datetime.fromtimestamp(compute_entry_timestamp(best_cur["time"]), tz=USER_TZ).strftime("%I:%M:%S %p")
                        payout = payout_map.get(best_sym, MIN_PAYOUT)
                        s_left_best = max(1.0, (best_cur["time"] + TIMEFRAME) - feed_time)
                        log(f"PREPARE {best_sym}: {best_prep['direction']} conf={best_prep['confidence']:.1f}% ({best_prep['passed_rules']}/{TOTAL_STRATEGIES})")
                        send_pre_signal_pair_alert(best_sym, payout, entry_str, s_left_best, best_prep["direction"], best_prep["confidence"])

            if locked_order and symbol != locked_order["symbol"]:
                continue

            if CONFIRM_WINDOW_MIN <= seconds_left <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                window = build_live_window(symbol, histories, current)
                signal, diag = evaluate_best_setup(window, symbol, compute_entry_timestamp(current["time"]), for_prepare=False)
                if signal:
                    current["final_verified"] = True
                    emit_final_signal(symbol, current["time"], price, seconds_left, signal)
                elif seconds_left <= 0.6:
                    current["final_verified"] = True
                    if locked_order and locked_order["symbol"] == symbol:
                        log(f"{symbol}: final check failed: {diag}")
                        send_cancelled_pair_alert(symbol, locked_order["direction"], diag)
                        locked_order = None
    finally:
        response.close()
    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


def fetch_eligible_with_retry(deadline):
    while True:
        try:
            return get_eligible_symbols()
        except Exception as exc:
            remaining = deadline - datetime.now(USER_TZ).timestamp()
            if remaining <= 3:
                raise
            wait = min(4.0, max(1.0, remaining - 1.0))
            log(f"Symbols request failed ({exc}); retrying in {wait:.1f}s")
            time.sleep(wait)


def main():
    global last_scan_time
    log(f"{VERSION} starting | M1 | expiry 60s | {TOTAL_STRATEGIES} strats (min {MIN_STRATEGIES_PASS}) | min conf {MIN_CONFIDENCE:.0f}% | min payout {MIN_PAYOUT:.0f}%")
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Missing credentials: set OTCHARTS_API_KEY, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID")
        sys.exit(1)
    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS
    try:
        eligible = fetch_eligible_with_retry(deadline)
    except Exception as exc:
        log(f"Unable to load eligible symbols: {exc}")
        sys.exit(0)
    if not eligible:
        log(f"No open clean OTC pairs with payout >= {MIN_PAYOUT:.0f}%")
        sys.exit(0)
    histories, ranked = download_all_histories(eligible)
    if not ranked:
        log("No usable candle history available")
        sys.exit(0)
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()
    log("Selected: " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in ranked[:active_limit]))
    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            status = run_live_stream(ranked[:active_limit], histories, current_bars, deadline)
            if status == "stop":
                break
            if status == "rescan":
                log("Refreshing pair ranking...")
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    current_bars.clear()
                last_scan_time = time.time()
                continue
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            wait = min(7.0, max(2.0, deadline - datetime.now(USER_TZ).timestamp()))
            log(f"Stream disconnected; reconnecting in {wait:.1f}s")
            time.sleep(wait)
        except StreamBadRequestError as exc:
            log(f"Stream rejected request: {exc}")
            if active_limit > 1:
                active_limit -= 1
                time.sleep(1.5)
                continue
            break
        except StreamRateLimitError as exc:
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            wait = min(exc.retry_after, max(0, deadline - datetime.now(USER_TZ).timestamp()))
            if wait <= 2:
                break
            log(f"Rate limited; waiting {wait}s")
            time.sleep(wait)
        except Exception as exc:
            reconnects += 1
            log(f"Stream error: {exc}")
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(min(7.0, max(2.0, deadline - datetime.now(USER_TZ).timestamp())))
    log(f"{VERSION} finished")


if __name__ == "__main__":
    main()
