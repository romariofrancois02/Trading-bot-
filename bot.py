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
# ROMARIO PRO — 10 INDICATORS (8/10)
# HMA9/21 + VWAP30 + CCI14 + CHOP14 + KC20 + WR14 + DON14 + PPO6/13/5 + KIJUN_CHIKOU + ATR_STOP
# + Anti-Whipsaw Flip + Exhaustion Wick Guard + Direction Lock Guard
# M1 | EXPIRATION 60s | OTC
# Manual alerts only — NO AUTOMATIC TRADING
# =====================================================

VERSION = "ROMARIO PRO 8/10 (HMA+VWAP+CCI+CHOP+KC+WR14+DON+PPO+KUMO+ATR+ANTI-FLIP)"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 120

CANDLE_LIMIT = 150
MIN_CANDLES = 85

TOTAL_STRATEGIES = 10
MIN_STRATEGIES_PASS = 8

# =====================================================
# INDICATOR PARAMETERS (M1)
# =====================================================

# 1. HMA 9/21 (replaces EMA 9/21)
HMA_FAST_PERIOD = 9
HMA_SLOW_PERIOD = 21
HMA_BOUNCE_TOLERANCE = 0.0018

# 2. VWAP 30 (replaces POC 30)
VWAP_PERIOD = 30
VWAP_BOUNCE_TOLERANCE = 0.0018

# 3. CCI 14 (kept)
CCI_PERIOD = 14

# 4. Choppiness Index 14 (replaces ADX 14)
CHOP_PERIOD = 14
CHOP_MAX = 52.0  # Lower = trending, higher = choppy range

# 5. Keltner Channel 20, 1.5 (replaces BB 20, 2)
KC_PERIOD = 20
KC_EMA_PERIOD = 20
KC_ATR_PERIOD = 14
KC_MULT = 1.5
KC_TOUCH_TOLERANCE = 0.0018

# 6. Williams %R 14 (kept)
WR_PERIOD = 14

# 7. Donchian Midline 14 (replaces Supertrend 7, 2)
DON_PERIOD = 14

# 8. PPO Rapid (6, 13, 5) + Histogram Expansion (replaces MACD Rapid)
PPO_FAST = 6
PPO_SLOW = 13
PPO_SIGNAL = 5
REQUIRE_PPO_EXPANSION = True

# 9. Ichimoku Kijun-Sen (26) + Chikou (replaces full cloud vote)
KIJUN_PERIOD = 26
CHIKOU_SHIFT = 26

# 10. ATR Trailing Stop (10, 2.0) (replaces PSAR)
ATR_STOP_PERIOD = 10
ATR_STOP_MULT = 2.0

# Entry quality & anti-reversal guards
MAX_CHASE_DIST = 0.0018
WR_CALL_MAX_EXTREME = -5.0
WR_PUT_MIN_EXTREME = -95.0
WHIPSAW_LOOKBACK = 4
EXHAUSTION_WICK_RATIO = 1.8

# Skip dead/broken 503 OTC symbols
SKIP_SYMBOLS = {"LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc"}

# =====================================================
# PRE-ALERT / CONFIRMATION
# =====================================================

PRE_ALERT_MAX = 20.0
PRE_ALERT_MIN = 10.0

CONFIRM_WINDOW_MAX = 3.0
CONFIRM_WINDOW_MIN = 2.0
MIN_CONFIRM_HITS = 2

# =====================================================
# PAIR FILTERING — TOUT MACHE YO
# =====================================================

LOSS_COOLDOWN_SECONDS = 1800
SERVER_503_COOLDOWN_SECONDS = 1800

# =====================================================
# API SETTINGS
# =====================================================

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

last_scan_time = time.time()


# =====================================================
# CUSTOM ERRORS
# =====================================================

class StreamRateLimitError(Exception):

    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


class StreamBadRequestError(Exception):
    pass


# =====================================================
# GENERAL FUNCTIONS
# =====================================================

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
            "User-Agent": "RomarioPro-8of10/5.1",
            "Accept": "application/json"
        })
    return _thread_local.session


def normalize_payout(raw_value):
    payout = float(raw_value)
    if 0.0 < payout <= 1.0:
        payout *= 100.0
    return payout


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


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
    if s in SKIP_SYMBOLS:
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


def is_clean_pair(symbol):
    s = str(symbol).strip()
    return bool(s) and not is_symbol_503_blocked(s)


def compute_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


def can_send_signal(pair, entry_time, commit=False):
    now = time.time()

    with _state_lock:
        if now < pair_cooldown.get(pair, 0):
            return False, "pair_in_30m_cooldown"

        if sent_candles.get(pair) == entry_time:
            return False, "duplicate_candle_blocked"

        if commit:
            sent_candles[pair] = entry_time

    return True, "ok"


def register_loss(pair):
    with _state_lock:
        pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


# =====================================================
# API REQUEST
# =====================================================

def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    symbol_param = (params or {}).get("symbol", "")
    is_single_symbol = bool(symbol_param) and ("," not in str(symbol_param))
    attempts = 1 if stream else (2 if is_single_symbol else 4)
    backoffs = (0.8, 1.5, 2.5)

    for attempt in range(1, attempts + 1):
        response = None
        try:
            response = get_session().get(
                url,
                params=params,
                timeout=(
                    API_CONNECT_TIMEOUT,
                    None if stream else API_READ_TIMEOUT
                ),
                stream=stream
            )

            if stream and response.status_code == 400:
                body = response.text[:200]
                response.close()
                raise StreamBadRequestError(f"400 Bad Request: {body}")

            if response.status_code == 429:
                try:
                    wait = max(
                        25,
                        int(float(response.headers.get("Retry-After", 30)))
                    )
                except (TypeError, ValueError):
                    wait = 30
                response.close()
                raise StreamRateLimitError("OTCharts rate limit", wait)

            if response.status_code in (502, 503, 504):
                status = response.status_code
                response.close()
                if status == 503 and is_single_symbol:
                    register_symbol_503(symbol_param)
                    raise RuntimeError(f"503 Server Error for {symbol_param} (cooldown 30m)")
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


# =====================================================
# TELEGRAM
# =====================================================

def send_telegram_fn(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

    for _ in range(TELEGRAM_ATTEMPTS):
        response = None
        try:
            response = requests.post(
                url,
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": str(message)
                },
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


def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction):
    msg = (
        f"⚡ PREPARE {direction}: {format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"⏳ Siyal final ap tann konfimasyon ({MIN_STRATEGIES_PASS}/10 PPO + CHOP + HMA + Anti-Flip).\n"
        f"Antre prevwa: {entry_time_str} UTC-5 | {int(max(1, sec_left))}s rete"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    return send_telegram_fn(
        f"❌ ANILE: {format_display_pair(symbol)} ({direction}) — kondisyon yo pa konfime."
    )


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    direction = signal_data["direction"]
    emoji = "🟢" if direction == "CALL" else "🔴"
    quote = entry_quote if entry_quote is not None else signal_data["ref_quote"]
    votes = signal_data["votes"]
    vote_text = " | ".join(f"{k}:{v or '-'}" for k, v in votes.items())

    return (
        f"🤖 {VERSION}\n"
        f"{emoji} {direction} | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"🎯 Win rate estimasyon: {signal_data['win_prob']}% ({signal_data['signal_grade']})\n"
        f"📊 Estrateji dakò: {signal_data['passed_rules']}/{TOTAL_STRATEGIES}\n"
        f"🧭 {vote_text}\n"
        f"⚡ HMA9/21: {format_price(signal_data['hma9'])} / {format_price(signal_data['hma21'])}\n"
        f"📊 VWAP30:  {format_price(signal_data['vwap30'])}\n"
        f"📉 CCI14:   {signal_data['cci14']:.2f} (prev {signal_data['cci_prev']:.2f})\n"
        f"🧱 CHOP14:  {signal_data['chop14']:.2f}\n"
        f"🎈 KC(20,1.5): {format_price(signal_data['kc_lower'])} / {format_price(signal_data['kc_upper'])}\n"
        f"🌀 WR14:    {signal_data['wr14']:.1f} (prev {signal_data['wr_prev']:.1f})\n"
        f"📐 DON14:   {format_price(signal_data['don_mid'])}\n"
        f"📶 PPO(6,13,5): {signal_data['ppo_vote'] or '-'} | {signal_data['ppo_state']} (H={signal_data['ppo_hist']:.6f})\n"
        f"☁️ KIJUN26: {format_price(signal_data['kijun26'])} | CHIKOU:{signal_data['chikou_vote'] or '-'}\n"
        f"🔵 ATR_STOP: {format_price(signal_data['atr_stop'])}\n"
        f"🎯 Kot referans: {format_price(quote)}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)\n"
        f"⚠️ Siyal teknik, pa garanti WIN. Verifye sou demo."
    )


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
            f"Pè a an poz 30 minit"
        )

    send_telegram_fn(msg)


# =====================================================
# INDICATORS & ANTI-REVERSAL FILTERS
# =====================================================

def calculate_ema_series(values, period):
    if len(values) < period:
        return []
    multiplier = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    out = [ema]
    for price in values[period:]:
        ema = (price - ema) * multiplier + ema
        out.append(ema)
    return out


def calculate_wma_series(values, period):
    if len(values) < period:
        return []
    weights = list(range(1, period + 1))
    w_sum = sum(weights)
    out = []
    for i in range(period - 1, len(values)):
        window = values[i - period + 1:i + 1]
        out.append(sum(v * w for v, w in zip(window, weights)) / w_sum)
    return out


def calculate_hma_series(values, period):
    half = max(1, period // 2)
    sqrt_p = max(1, int(round(math.sqrt(period))))
    wma_half = calculate_wma_series(values, half)
    wma_full = calculate_wma_series(values, period)
    if not wma_half or not wma_full:
        return []
    offset = len(wma_half) - len(wma_full)
    diff = [2.0 * wma_half[i + offset] - wma_full[i] for i in range(len(wma_full))]
    return calculate_wma_series(diff, sqrt_p)


def calculate_vwap(candles, period=30):
    if len(candles) < period:
        return None
    w = candles[-period:]
    pv = 0.0
    vol_sum = 0.0
    for c in w:
        typical = (c["high"] + c["low"] + c["close"]) / 3.0
        vol = max(1e-9, float(c.get("volume", 1.0) or 1.0))
        pv += typical * vol
        vol_sum += vol
    return pv / vol_sum if vol_sum > 0 else None


def calculate_cci(candles, period=14):
    if len(candles) < period + 1:
        return None, None

    def cci_at(slice_candles):
        tp_list = [(c["high"] + c["low"] + c["close"]) / 3.0 for c in slice_candles]
        mean_tp = sum(tp_list) / period
        mean_dev = sum(abs(tp - mean_tp) for tp in tp_list) / period
        if mean_dev == 0:
            return 0.0
        return (tp_list[-1] - mean_tp) / (0.015 * mean_dev)

    curr_cci = cci_at(candles[-period:])
    prev_cci = cci_at(candles[-period - 1:-1])
    return prev_cci, curr_cci


def calculate_choppiness(candles, period=14):
    if len(candles) < period + 1:
        return None
    w = candles[-(period + 1):]
    atr_sum = 0.0
    for i in range(1, len(w)):
        curr = w[i]
        prev = w[i - 1]
        tr = max(
            curr["high"] - curr["low"],
            abs(curr["high"] - prev["close"]),
            abs(curr["low"] - prev["close"]),
        )
        atr_sum += tr
    max_hi = max(c["high"] for c in w[1:])
    min_lo = min(c["low"] for c in w[1:])
    denom = max_hi - min_lo
    if denom <= 0 or atr_sum <= 0:
        return 50.0
    val = 100.0 * math.log10(atr_sum / denom) / math.log10(period)
    return max(0.0, min(100.0, val))


def calculate_atr_series(candles, period=14):
    if len(candles) < period + 1:
        return []
    trs = []
    for i in range(1, len(candles)):
        curr = candles[i]
        prev = candles[i - 1]
        tr = max(
            curr["high"] - curr["low"],
            abs(curr["high"] - prev["close"]),
            abs(curr["low"] - prev["close"]),
        )
        trs.append(tr)
    atr = sum(trs[:period]) / period
    out = [atr]
    for tr in trs[period:]:
        atr = ((atr * (period - 1)) + tr) / period
        out.append(atr)
    return out


def calculate_keltner_channel(candles, ema_period=20, atr_period=14, mult=1.5):
    closes = [c["close"] for c in candles]
    ema_s = calculate_ema_series(closes, ema_period)
    atr_s = calculate_atr_series(candles, atr_period)
    if not ema_s or not atr_s:
        return None
    mid = ema_s[-1]
    atr = atr_s[-1]
    return mid - mult * atr, mid, mid + mult * atr


def calculate_williams_r(candles, period=14):
    if len(candles) < period + 1:
        return None

    def wr_at(slice_candles):
        highest_high = max(c["high"] for c in slice_candles)
        lowest_low = min(c["low"] for c in slice_candles)
        denom = highest_high - lowest_low
        if denom <= 0:
            return -50.0
        return ((highest_high - slice_candles[-1]["close"]) / denom) * -100.0

    prev_wr = wr_at(candles[-period - 1:-1])
    curr_wr = wr_at(candles[-period:])
    return prev_wr, curr_wr


def calculate_donchian_mid(candles, period=14):
    if len(candles) < period:
        return None
    w = candles[-period:]
    hi = max(c["high"] for c in w)
    lo = min(c["low"] for c in w)
    return (hi + lo) / 2.0


def calculate_ppo_rapid(candles, fast=6, slow=13, signal=5):
    if len(candles) < slow + signal + 2:
        return None, 0.0, "NO_DATA"

    closes = [c["close"] for c in candles]
    ema_fast = calculate_ema_series(closes, fast)
    ema_slow = calculate_ema_series(closes, slow)
    if len(ema_slow) < signal + 2:
        return None, 0.0, "NO_DATA"

    offset = len(ema_fast) - len(ema_slow)
    ppo_line = []
    for i in range(len(ema_slow)):
        s_val = ema_slow[i]
        f_val = ema_fast[i + offset]
        ppo_line.append(((f_val - s_val) / max(abs(s_val), 1e-9)) * 100.0)

    sig_line = calculate_ema_series(ppo_line, signal)
    if len(sig_line) < 2:
        return None, 0.0, "NO_DATA"

    prev_hist = ppo_line[-2] - sig_line[-2]
    curr_hist = ppo_line[-1] - sig_line[-1]

    green_expand = (curr_hist > 0) and (curr_hist > prev_hist)
    red_expand = (curr_hist < 0) and (curr_hist < prev_hist)

    if green_expand:
        state = "PPO_GREEN_EXPAND"
    elif curr_hist > 0:
        state = "PPO_GREEN_FADE"
    elif red_expand:
        state = "PPO_RED_EXPAND"
    elif curr_hist < 0:
        state = "PPO_RED_FADE"
    else:
        state = "PPO_FLAT"

    if ppo_line[-1] > sig_line[-1] and green_expand:
        return "CALL", curr_hist, state
    if ppo_line[-1] < sig_line[-1] and red_expand:
        return "PUT", curr_hist, state
    return None, curr_hist, state


def calculate_kijun_chikou(candles, kijun_period=26, shift=26):
    if len(candles) < max(kijun_period, shift + 1):
        return None, None, None
    w = candles[-kijun_period:]
    kijun = (max(c["high"] for c in w) + min(c["low"] for c in w)) / 2.0
    curr_close = candles[-1]["close"]
    past_close = candles[-1 - shift]["close"]

    if curr_close > kijun and curr_close > past_close:
        return "CALL", kijun, "CALL"
    if curr_close < kijun and curr_close < past_close:
        return "PUT", kijun, "PUT"
    return None, kijun, None


def calculate_atr_trailing_stop(candles, period=10, mult=2.0):
    atr_s = calculate_atr_series(candles, period)
    if not atr_s or len(candles) < period + 2:
        return None, None
    closes = [c["close"] for c in candles]
    atr = atr_s[-1]
    last_close = closes[-1]
    prev_close = closes[-2]

    if last_close > prev_close:
        stop = last_close - mult * atr
        return "CALL", stop
    if last_close < prev_close:
        stop = last_close + mult * atr
        return "PUT", stop
    return None, last_close


def is_whipsaw_flip(candles, lookback=4):
    if len(candles) < lookback + 1:
        return False
    dirs = []
    for c in candles[-lookback:]:
        if c["close"] > c["open"]:
            dirs.append("G")
        elif c["close"] < c["open"]:
            dirs.append("R")
        else:
            dirs.append("F")
    return all(dirs[i] != dirs[i - 1] and dirs[i] != "F" for i in range(1, len(dirs)))


def has_exhaustion_wick(candle, direction, ratio=1.8):
    body = max(abs(candle["close"] - candle["open"]), 1e-9)
    lower_wick = min(candle["open"], candle["close"]) - candle["low"]
    upper_wick = candle["high"] - max(candle["open"], candle["close"])

    if direction == "PUT" and lower_wick > body * ratio:
        return True
    if direction == "CALL" and upper_wick > body * ratio:
        return True
    return False


# =====================================================
# MAIN SIGNAL EVALUATION (8/10)
# =====================================================

def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None, confirm_hits=1):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    if symbol and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    closes = [c["close"] for c in candles]
    hma9_s = calculate_hma_series(closes, HMA_FAST_PERIOD)
    hma21_s = calculate_hma_series(closes, HMA_SLOW_PERIOD)
    vwap30 = calculate_vwap(candles, VWAP_PERIOD)
    cci_prev, cci_curr = calculate_cci(candles, CCI_PERIOD)
    chop14 = calculate_choppiness(candles, CHOP_PERIOD)
    kc = calculate_keltner_channel(candles, KC_EMA_PERIOD, KC_ATR_PERIOD, KC_MULT)
    wr = calculate_williams_r(candles, WR_PERIOD)
    don_mid = calculate_donchian_mid(candles, DON_PERIOD)
    ppo_vote, ppo_hist, ppo_state = calculate_ppo_rapid(candles, PPO_FAST, PPO_SLOW, PPO_SIGNAL)
    kumo_vote, kijun26, chikou_vote = calculate_kijun_chikou(candles, KIJUN_PERIOD, CHIKOU_SHIFT)
    atr_vote, atr_stop = calculate_atr_trailing_stop(candles, ATR_STOP_PERIOD, ATR_STOP_MULT)

    if (
        not hma9_s
        or not hma21_s
        or vwap30 is None
        or cci_prev is None
        or cci_curr is None
        or chop14 is None
        or kc is None
        or wr is None
        or don_mid is None
        or kijun26 is None
        or atr_stop is None
    ):
        return None, "missing_indicator"

    hma9 = hma9_s[-1]
    hma21 = hma21_s[-1]
    kc_lower, kc_mid, kc_upper = kc
    prev_wr, curr_wr = wr

    last = candles[-1]
    is_green = last["close"] > last["open"]
    is_red = last["close"] < last["open"]

    def vote_rule(call_ok, put_ok):
        if call_ok and not put_ok:
            return "CALL"
        if put_ok and not call_ok:
            return "PUT"
        return None

    hma_call = (hma9 > hma21) and (last["low"] <= hma9 * (1.0 + HMA_BOUNCE_TOLERANCE)) and (last["close"] >= hma9 * (1.0 - HMA_BOUNCE_TOLERANCE))
    hma_put = (hma9 < hma21) and (last["high"] >= hma9 * (1.0 - HMA_BOUNCE_TOLERANCE)) and (last["close"] <= hma9 * (1.0 + HMA_BOUNCE_TOLERANCE))

    vwap_call = (last["close"] > vwap30) and (last["low"] <= vwap30 * (1.0 + VWAP_BOUNCE_TOLERANCE)) and is_green
    vwap_put = (last["close"] < vwap30) and (last["high"] >= vwap30 * (1.0 - VWAP_BOUNCE_TOLERANCE)) and is_red

    cci_call = (cci_curr > 0.0) and (cci_curr > cci_prev)
    cci_put = (cci_curr < 0.0) and (cci_curr < cci_prev)

    chop_ok = chop14 <= CHOP_MAX
    chop_call = chop_ok and (hma9 > hma21)
    chop_put = chop_ok and (hma9 < hma21)

    kc_call = (last["low"] <= kc_lower * (1.0 + KC_TOUCH_TOLERANCE)) and is_green
    kc_put = (last["high"] >= kc_upper * (1.0 - KC_TOUCH_TOLERANCE)) and is_red

    wr_call = (curr_wr > prev_wr) and (curr_wr >= -80.0) and (curr_wr <= WR_CALL_MAX_EXTREME)
    wr_put = (curr_wr < prev_wr) and (curr_wr <= -20.0) and (curr_wr >= WR_PUT_MIN_EXTREME)

    don_call = last["close"] > don_mid
    don_put = last["close"] < don_mid

    votes = {
        "HMA": vote_rule(hma_call, hma_put),
        "VWAP": vote_rule(vwap_call, vwap_put),
        "CCI": vote_rule(cci_call, cci_put),
        "CHOP": vote_rule(chop_call, chop_put),
        "KC": vote_rule(kc_call, kc_put),
        "WR14": vote_rule(wr_call, wr_put),
        "DON": vote_rule(don_call, don_put),
        "PPO": ppo_vote,
        "KUMO": kumo_vote,
        "ATR": atr_vote,
    }

    call_votes = sum(v == "CALL" for v in votes.values())
    put_votes = sum(v == "PUT" for v in votes.values())

    if call_votes >= MIN_STRATEGIES_PASS and call_votes > put_votes:
        direction = "CALL"
        passed = call_votes
        if REQUIRE_PPO_EXPANSION and ppo_state != "PPO_GREEN_EXPAND":
            return None, f"PPO_TRAP_CALL | state={ppo_state}"
    elif put_votes >= MIN_STRATEGIES_PASS and put_votes > call_votes:
        direction = "PUT"
        passed = put_votes
        if REQUIRE_PPO_EXPANSION and ppo_state != "PPO_RED_EXPAND":
            return None, f"PPO_TRAP_PUT | state={ppo_state}"
    else:
        return None, f"NO_SETUP | CALL={call_votes} PUT={put_votes} | CHOP={chop14:.1f}"

    # Anti-reversal guards
    if is_whipsaw_flip(candles, lookback=WHIPSAW_LOOKBACK):
        return None, f"WHIPSAW_FLIP_BLOCKED_{direction}"

    if has_exhaustion_wick(last, direction, ratio=EXHAUSTION_WICK_RATIO):
        return None, f"EXHAUSTION_WICK_BLOCKED_{direction}"

    chase_dist = abs(last["close"] - hma9) / max(abs(hma9), 1e-9)
    if chase_dist > MAX_CHASE_DIST:
        return None, f"CHASE_TRAP_{direction} | dist={chase_dist:.5f}"

    spread = abs(hma9 - hma21) / max(abs(hma21), 1e-9)
    ratio_score = (passed / float(TOTAL_STRATEGIES)) * 24.0
    chop_score = max(0.0, (CHOP_MAX - chop14) / CHOP_MAX) * 10.0
    spread_score = min(10.0, (spread / 0.003) * 10.0)
    confirm_bonus = 6.0 if confirm_hits >= MIN_CONFIRM_HITS else 0.0
    prob_int = int(max(65, min(95, round(48.0 + ratio_score + chop_score + spread_score + confirm_bonus))))

    if prob_int >= 85:
        grade = "GOOD SIGNAL (A+)"
    elif prob_int >= 78:
        grade = "GOOD SIGNAL (A)"
    else:
        grade = "MODERATE (B)"

    return {
        "direction": direction,
        "win_prob": prob_int,
        "signal_grade": grade,
        "passed_rules": passed,
        "total_rules": TOTAL_STRATEGIES,
        "votes": votes,
        "ref_quote": last["close"],
        "candle_time": last["time"],
        "hma9": hma9,
        "hma21": hma21,
        "vwap30": vwap30,
        "cci14": cci_curr,
        "cci_prev": cci_prev,
        "chop14": chop14,
        "kc_lower": kc_lower,
        "kc_upper": kc_upper,
        "wr14": curr_wr,
        "wr_prev": prev_wr,
        "don_mid": don_mid,
        "ppo_vote": ppo_vote,
        "ppo_hist": ppo_hist,
        "ppo_state": ppo_state,
        "kijun26": kijun26,
        "chikou_vote": chikou_vote,
        "atr_stop": atr_stop,
    }, (
        f"VALID_{direction} | win={prob_int}% ({grade}) | votes={passed}/{TOTAL_STRATEGIES} | "
        f"CHOP={chop14:.1f} WR={curr_wr:.1f} PPO={ppo_state}"
    )


# =====================================================
# SETUP QUALITY
# =====================================================

def score_setup_quality(candles):
    if len(candles) < MIN_CANDLES:
        return 0.0
    signal, _ = evaluate_candles_pullback(candles)
    if signal:
        return 100.0
    closes = [c["close"] for c in candles]
    hma9_s = calculate_hma_series(closes, HMA_FAST_PERIOD)
    hma21_s = calculate_hma_series(closes, HMA_SLOW_PERIOD)
    chop14 = calculate_choppiness(candles, CHOP_PERIOD)
    score = 0.0
    if hma9_s and hma21_s and abs(hma9_s[-1] - hma21_s[-1]) > 0:
        score += 35.0
    if chop14 is not None and chop14 <= CHOP_MAX:
        score += 45.0
    return round(score, 2)


# =====================================================
# OTCHARTS SYMBOLS & LIVE PAYOUT
# =====================================================

def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible = []
    seen = set()
    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or not is_clean_pair(symbol):
            continue
        if item.get("open") is False:
            continue
        try:
            payout = normalize_payout(item.get("payout", 0.0))
        except (TypeError, ValueError):
            continue
        if payout < MIN_PAYOUT:
            continue
        seen.add(symbol)
        eligible.append({"symbol": symbol, "payout": payout})
    eligible.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return eligible


def get_live_payout(symbol):
    if is_symbol_503_blocked(symbol):
        return None
    try:
        data = api_get("/v1/symbols", params={"venue": VENUE})
        for item in data.get("symbols", []):
            sym = (item.get("symbol") or "").strip()
            if sym == symbol:
                if item.get("open") is False:
                    return 0.0
                return normalize_payout(item.get("payout", 0.0))
    except Exception as exc:
        log(f"{symbol}: live payout check failed: {exc}")
    return None


# =====================================================
# GET CANDLES
# =====================================================

def get_candles(symbol):
    if is_symbol_503_blocked(symbol):
        return []
    data = api_get(
        "/v1/candles",
        params={
            "venue": VENUE,
            "symbol": symbol,
            "tf": TIMEFRAME,
            "limit": CANDLE_LIMIT,
        }
    )
    parsed = []
    for c in data.get("candles", []):
        try:
            parsed.append({
                "time": normalize_ts(c["time"]),
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"]),
                "volume": float(c.get("volume", 1.0) or 1.0),
            })
        except (KeyError, TypeError, ValueError):
            continue
    parsed.sort(key=lambda x: x["time"])
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


# =====================================================
# DOWNLOAD HISTORIES & REFRESH
# =====================================================

def download_all_histories(eligible):
    histories = {}
    ranked = []
    clean_eligible = [item for item in eligible if is_clean_pair(item["symbol"])]
    log(f"Scanning {len(clean_eligible)} OTC pairs with payout >= {MIN_PAYOUT:.0f}%")

    def fetch(item):
        candles = get_candles(item["symbol"])
        enriched = dict(item)
        enriched["setup_score"] = score_setup_quality(candles) if candles else 0.0
        return enriched, candles

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch, item): item for item in clean_eligible}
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
        if not is_clean_pair(sym):
            continue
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
    is_win = (
        (pending["direction"] == "CALL" and exit_price > entry)
        or (pending["direction"] == "PUT" and exit_price < entry)
    )
    handle_trade_result(sym, pending["payout"], is_win, entry, exit_price)
    log(f"{sym}: estimated result {'WIN' if is_win else 'LOSS'}")


# =====================================================
# LIVE STREAM
# =====================================================

def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored if is_clean_pair(x["symbol"])]
    if not symbols:
        return "rescan"

    payout_map = {x["symbol"]: x["payout"] for x in monitored}
    response = api_get("/v1/stream", params={"venue": VENUE, "symbol": ",".join(symbols)}, stream=True)

    connected_symbols = set()
    last_prices = {}
    signals_sent = 0
    locked_order = None
    staged_at = {}
    confirm_hits = {}
    active_trade = None
    event_name = ""

    def emit_final_signal(sym, bar_time, quote, sec_left, signal_data):
        nonlocal signals_sent, active_trade, locked_order

        live_payout = get_live_payout(sym)
        if live_payout is None or live_payout < MIN_PAYOUT:
            log(f"{sym}: SIGNAL BLOCKED — live payout={live_payout}% < {MIN_PAYOUT:.0f}%")
            if locked_order and locked_order["symbol"] == sym:
                send_cancelled_pair_alert(sym, locked_order["direction"])
                locked_order = None
            return False

        payout_map[sym] = live_payout
        payout = live_payout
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
            "symbol": sym,
            "payout": payout,
            "direction": signal_data["direction"],
            "entry_time": entry_ts,
            "expiry_time": entry_ts + EXPIRATION,
            "entry_price": None,
            "last_price": quote,
        }
        locked_order = None
        confirm_hits.clear()

        log(
            f"{sym}: FINAL {signal_data['direction']} payout={payout:.0f}% win={signal_data['win_prob']}% "
            f"{signal_data['passed_rules']}/{TOTAL_STRATEGIES}; next candle {entry_str}"
        )
        return True

    log("Stream monitoring: " + ", ".join(symbols))

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()

            if active_trade and now >= active_trade["expiry_time"] + 3:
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
                base = matching[-1] if matching else None
                current_bars[symbol] = {
                    "time": bucket,
                    "open": base["open"] if base else price,
                    "high": max(base["high"], price) if base else price,
                    "low": min(base["low"], price) if base else price,
                    "close": price,
                }
                continue

            current = current_bars[symbol]

            if bucket > current["time"]:
                closed_bar = dict(current)
                histories.setdefault(symbol, []).append(closed_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]

                if (
                    locked_order
                    and locked_order["symbol"] == symbol
                    and locked_order["bar_time"] == closed_bar["time"]
                ):
                    hits = confirm_hits.get((symbol, closed_bar["time"], locked_order["direction"]), 0)
                    signal, diag = evaluate_candles_pullback(
                        histories[symbol],
                        symbol,
                        compute_entry_timestamp(closed_bar["time"]),
                        confirm_hits=hits
                    )
                    if signal and signal["direction"] == locked_order["direction"] and hits >= MIN_CONFIRM_HITS:
                        if emit_final_signal(symbol, closed_bar["time"], price, 1, signal):
                            active_trade["entry_price"] = price
                    else:
                        log(f"{symbol}: pre-alert cancelled: {diag}")
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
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
                    window = build_live_window(symbol, histories, current)
                    signal, diag = evaluate_candles_pullback(window, symbol, compute_entry_timestamp(current["time"]), confirm_hits=1)
                    log(f"{symbol} ({int(seconds_left)}s): {diag}")
                    if signal:
                        entry_str = datetime.fromtimestamp(compute_entry_timestamp(current["time"]), tz=USER_TZ).strftime("%I:%M:%S %p")
                        payout = payout_map.get(symbol, MIN_PAYOUT)
                        locked_order = {"symbol": symbol, "bar_time": current["time"], "direction": signal["direction"]}
                        send_pre_signal_pair_alert(symbol, payout, entry_str, seconds_left, signal["direction"])

            if locked_order and symbol != locked_order["symbol"]:
                continue

            if CONFIRM_WINDOW_MIN <= seconds_left <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                key = (symbol, current["time"], locked_order["direction"] if locked_order else "")
                next_hits = confirm_hits.get(key, 0) + 1
                window = build_live_window(symbol, histories, current)
                signal, diag = evaluate_candles_pullback(window, symbol, compute_entry_timestamp(current["time"]), confirm_hits=next_hits)
                if signal:
                    # Block direction flip on the same candle
                    if locked_order and locked_order["symbol"] == symbol and signal["direction"] != locked_order["direction"]:
                        log(f"{symbol}: direction flip blocked ({locked_order['direction']} -> {signal['direction']})")
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
                        locked_order = None
                        current["final_verified"] = True
                        continue

                    key = (symbol, current["time"], signal["direction"])
                    confirm_hits[key] = confirm_hits.get(key, 0) + 1
                    if confirm_hits[key] >= MIN_CONFIRM_HITS:
                        current["final_verified"] = True
                        emit_final_signal(symbol, current["time"], price, seconds_left, signal)
                elif seconds_left <= 1.0:
                    current["final_verified"] = True
                    if locked_order and locked_order["symbol"] == symbol:
                        log(f"{symbol}: final check failed: {diag}")
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
                        locked_order = None

    finally:
        response.close()

    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


# =====================================================
# SYMBOL RETRY & MAIN
# =====================================================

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
    log(f"{VERSION} starting | M1 | expiry 60s | {MIN_STRATEGIES_PASS}/{TOTAL_STRATEGIES} | min payout {MIN_PAYOUT:.0f}%")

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
        log(f"No open OTC pairs with payout >= {MIN_PAYOUT:.0f}%")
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
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped by user")
