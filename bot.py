import os
import sys
import json
import time
import logging
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# =====================================================
# ROMARIO PRO — 10 INDICATORS (5/10, NO BB20 OPPOSE)
# EMA9/21 + POC30 + RSI14 + ADX14 + BB + STOCH + ST + MACD + ICHIMOKU + PSAR
# M1 | EXPIRATION 60s | OTC
# Manual alerts only — NO AUTOMATIC TRADING
# =====================================================

VERSION = "ROMARIO PRO EMA9-21 5/10 (NO-BB-OPPOSE+VETO)"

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
MIN_STRATEGIES_PASS = 5
MIN_VOTES = 5

# =====================================================
# INDICATOR PARAMETERS (M1)
# =====================================================

EMA_FAST_PERIOD = 9
EMA_SLOW_PERIOD = 21
EMA_BOUNCE_TOLERANCE = 0.0018

POC30_PERIOD = 30
POC_BINS = 24
POC_BOUNCE_TOLERANCE = 0.0018

RSI_PERIOD = 14
RSI_CALL_MIN = 45.0
RSI_CALL_MAX = 62.0
RSI_PUT_MIN = 38.0
RSI_PUT_MAX = 55.0

ADX_PERIOD = 14
ADX_MIN = 22.0
ADX_MAX = 42.0

BB_PERIOD = 20
BB_STD_DEV = 2.0
BB_TOUCH_TOLERANCE = 0.0018

STOCH_K_PERIOD = 5
STOCH_SMOOTH_K = 3
STOCH_D_PERIOD = 3
STOCH_OVERSOLD = 20.0
STOCH_OVERBOUGHT = 80.0

SUPERTREND_PERIOD = 7
SUPERTREND_MULTIPLIER = 2.0

MACD_FAST = 6
MACD_SLOW = 13
MACD_SIGNAL = 5

ICHI_TENKAN = 9
ICHI_KIJUN = 26
ICHI_SENKOU_B = 52
ICHI_SHIFT = 26

PSAR_STEP = 0.02
PSAR_MAX = 0.2

# Skip dead/broken 503 OTC symbols + exotic/meme blacklist
SKIP_SYMBOLS = {
    "LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc",
    "GME_otc", "USDVND_otc", "IRRUSD_otc", "UAHUSD_otc", "USDSGD_otc",
    "USDARS_otc", "USDCOP_otc", "AEDCNY_otc", "USDIDR_otc", "BHDCNY_otc",
    "SARCNY_otc", "EURRUB_otc", "USDDZD_otc", "USDRUB_otc", "CHFNOK_otc",
}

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
            "User-Agent": "RomarioPro-EMA921-5of10/4.1",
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
                    wait = max(25, int(float(response.headers.get("Retry-After", 30))))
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


def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction):
    msg = (
        f"⚡ PREPARE {direction}: {format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"⏳ Siyal final ap tann konfimasyon ({MIN_VOTES}/10 ICHI + PSAR + VETO).\n"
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
        f"⚡ EMA9:   {format_price(signal_data['ema9'])}\n"
        f"📈 EMA21:  {format_price(signal_data['ema21'])}\n"
        f"📊 POC30:  {format_price(signal_data['poc30'])}\n"
        f"📉 RSI14:  {signal_data['rsi14']:.2f} (prev {signal_data['rsi_prev']:.2f})\n"
        f"💪 ADX14:  {signal_data['adx14']:.2f}\n"
        f"🎈 BB(20,2): {format_price(signal_data['bb_lower'])} / {format_price(signal_data['bb_upper'])}\n"
        f"🌀 STOCH:  K={signal_data['stoch_k']:.1f} D={signal_data['stoch_d']:.1f}\n"
        f"🛡️ SUPERTREND(7,2): {signal_data['supertrend_vote'] or '-'} ({format_price(signal_data['supertrend_val'])})\n"
        f"📶 MACD(6,13,5): {signal_data['macd_vote'] or '-'} (H={signal_data['macd_hist']:.6f})\n"
        f"☁️ ICHIMOKU: {signal_data['ichi_vote'] or '-'} (T={format_price(signal_data['tenkan'])} K={format_price(signal_data['kijun'])})\n"
        f"🔵 PSAR(0.02,0.2): {signal_data['psar_vote'] or '-'} ({format_price(signal_data['psar_val'])})\n"
        f"🎯 Kot referans: {format_price(quote)}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)\n"
        f"⚠️ Siyal teknik, pa garanti WIN. Verifye sou demo."
    )


def handle_trade_result(pair, payout, is_win, entry_price, exit_price):
    display = format_display_pair(pair)
    if is_win:
        msg = f"✅ WIN (estimasyon pri) | {display} | {format_price(entry_price)} → {format_price(exit_price)}"
    else:
        register_loss(pair)
        msg = (
            f"❌ LOSS (estimasyon pri) | {display} | "
            f"{format_price(entry_price)} → {format_price(exit_price)} | "
            f"Pè a an poz 30 minit"
        )
    send_telegram_fn(msg)


# =====================================================
# INDICATORS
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


def calculate_rsi_series(candles, period=14):
    if len(candles) < period + 1:
        return []

    closes = [c["close"] for c in candles]
    gains, losses = [], []
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def to_rsi(g, l):
        if l == 0:
            return 100.0 if g > 0 else 50.0
        return 100.0 - (100.0 / (1.0 + (g / l)))

    out = [to_rsi(avg_gain, avg_loss)]
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out.append(to_rsi(avg_gain, avg_loss))
    return out


def calculate_adx(candles, period=14):
    if len(candles) < (period * 2) + 1:
        return None

    trs, plus_dms, minus_dms = [], [], []
    for i in range(1, len(candles)):
        curr, prev = candles[i], candles[i - 1]
        high_diff = curr["high"] - prev["high"]
        low_diff = prev["low"] - curr["low"]
        plus_dms.append(high_diff if (high_diff > low_diff and high_diff > 0) else 0.0)
        minus_dms.append(low_diff if (low_diff > high_diff and low_diff > 0) else 0.0)
        trs.append(max(curr["high"] - curr["low"], abs(curr["high"] - prev["close"]), abs(curr["low"] - prev["close"])))

    atr = sum(trs[:period]) / period
    plus_dm_smooth = sum(plus_dms[:period]) / period
    minus_dm_smooth = sum(minus_dms[:period]) / period

    def calc_dx(tr_val, p_val, m_val):
        if tr_val <= 0:
            return 0.0
        plus_di = 100.0 * (p_val / tr_val)
        minus_di = 100.0 * (m_val / tr_val)
        denom = plus_di + minus_di
        return 0.0 if denom <= 0 else 100.0 * abs(plus_di - minus_di) / denom

    dxs = [calc_dx(atr, plus_dm_smooth, minus_dm_smooth)]
    for i in range(period, len(trs)):
        atr = ((atr * (period - 1)) + trs[i]) / period
        plus_dm_smooth = ((plus_dm_smooth * (period - 1)) + plus_dms[i]) / period
        minus_dm_smooth = ((minus_dm_smooth * (period - 1)) + minus_dms[i]) / period
        dxs.append(calc_dx(atr, plus_dm_smooth, minus_dm_smooth))

    if len(dxs) < period:
        return None

    adx = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx = ((adx * (period - 1)) + dx) / period
    return adx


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


def calculate_bollinger_bands(candles, period=20, std_dev=2.0):
    if len(candles) < period:
        return None
    closes = [c["close"] for c in candles[-period:]]
    mid = sum(closes) / period
    sd = (sum((p - mid) ** 2 for p in closes) / period) ** 0.5
    return mid - (std_dev * sd), mid, mid + (std_dev * sd)


def calculate_stochastic_5_3_3(candles):
    min_needed = STOCH_K_PERIOD + STOCH_SMOOTH_K + STOCH_D_PERIOD
    if len(candles) < min_needed:
        return None

    raw_k = []
    for i in range(STOCH_K_PERIOD - 1, len(candles)):
        window = candles[i - STOCH_K_PERIOD + 1:i + 1]
        lowest_low = min(c["low"] for c in window)
        highest_high = max(c["high"] for c in window)
        denom = highest_high - lowest_low
        raw_k.append(50.0 if denom <= 0 else ((candles[i]["close"] - lowest_low) / denom) * 100.0)

    if len(raw_k) < STOCH_SMOOTH_K:
        return None

    k_smooth = [sum(raw_k[i - STOCH_SMOOTH_K + 1:i + 1]) / STOCH_SMOOTH_K for i in range(STOCH_SMOOTH_K - 1, len(raw_k))]
    if len(k_smooth) < STOCH_D_PERIOD + 1:
        return None

    d_line = [sum(k_smooth[i - STOCH_D_PERIOD + 1:i + 1]) / STOCH_D_PERIOD for i in range(STOCH_D_PERIOD - 1, len(k_smooth))]
    if len(d_line) < 2:
        return None

    return k_smooth[-2], k_smooth[-1], d_line[-2], d_line[-1]


def calculate_supertrend(candles, period=7, multiplier=2.0):
    if len(candles) < period + 2:
        return None, None

    trs = [0.0]
    for i in range(1, len(candles)):
        curr, prev = candles[i], candles[i - 1]
        trs.append(max(curr["high"] - curr["low"], abs(curr["high"] - prev["close"]), abs(curr["low"] - prev["close"])))

    atr = [None] * len(candles)
    atr[period] = sum(trs[1:period + 1]) / period
    for i in range(period + 1, len(candles)):
        atr[i] = ((atr[i - 1] * (period - 1)) + trs[i]) / period

    final_upper = [None] * len(candles)
    final_lower = [None] * len(candles)
    trend = [1] * len(candles)

    for i in range(period, len(candles)):
        hl2 = (candles[i]["high"] + candles[i]["low"]) / 2.0
        basic_upper = hl2 + (multiplier * atr[i])
        basic_lower = hl2 - (multiplier * atr[i])

        if i == period:
            final_upper[i] = basic_upper
            final_lower[i] = basic_lower
            trend[i] = 1 if candles[i]["close"] >= hl2 else -1
            continue

        final_upper[i] = basic_upper if (basic_upper < final_upper[i - 1] or candles[i - 1]["close"] > final_upper[i - 1]) else final_upper[i - 1]
        final_lower[i] = basic_lower if (basic_lower > final_lower[i - 1] or candles[i - 1]["close"] < final_lower[i - 1]) else final_lower[i - 1]

        if trend[i - 1] == 1:
            trend[i] = -1 if candles[i]["close"] < final_lower[i] else 1
        else:
            trend[i] = 1 if candles[i]["close"] > final_upper[i] else -1

    last_idx = len(candles) - 1
    if trend[last_idx] == 1 and candles[last_idx]["close"] > final_lower[last_idx]:
        return "CALL", final_lower[last_idx]
    if trend[last_idx] == -1 and candles[last_idx]["close"] < final_upper[last_idx]:
        return "PUT", final_upper[last_idx]
    return None, final_lower[last_idx] if trend[last_idx] == 1 else final_upper[last_idx]


def calculate_macd_rapid(candles, fast=6, slow=13, signal=5):
    if len(candles) < slow + signal + 2:
        return None, 0.0

    closes = [c["close"] for c in candles]
    ema_fast = calculate_ema_series(closes, fast)
    ema_slow = calculate_ema_series(closes, slow)
    if len(ema_slow) < signal + 2:
        return None, 0.0

    offset = len(ema_fast) - len(ema_slow)
    macd_line = [ema_fast[i + offset] - ema_slow[i] for i in range(len(ema_slow))]
    sig_line = calculate_ema_series(macd_line, signal)
    if len(sig_line) < 2:
        return None, 0.0

    prev_macd, curr_macd = macd_line[-2], macd_line[-1]
    prev_sig, curr_sig = sig_line[-2], sig_line[-1]
    prev_hist = prev_macd - prev_sig
    curr_hist = curr_macd - curr_sig

    if curr_macd > curr_sig and curr_hist > 0 and curr_hist > prev_hist:
        return "CALL", curr_hist
    if curr_macd < curr_sig and curr_hist < 0 and curr_hist < prev_hist:
        return "PUT", curr_hist
    return None, curr_hist


def _midpoint(slice_candles):
    return (max(c["high"] for c in slice_candles) + min(c["low"] for c in slice_candles)) / 2.0


def calculate_ichimoku(candles, tenkan_p=9, kijun_p=26, senkou_b_p=52, shift=26):
    if len(candles) < senkou_b_p + shift:
        return None, None, None

    tenkan = _midpoint(candles[-tenkan_p:])
    kijun = _midpoint(candles[-kijun_p:])

    kumo_idx = len(candles) - 1 - shift
    tenkan_past = _midpoint(candles[kumo_idx - tenkan_p + 1:kumo_idx + 1])
    kijun_past = _midpoint(candles[kumo_idx - kijun_p + 1:kumo_idx + 1])
    senkou_a = (tenkan_past + kijun_past) / 2.0
    senkou_b = _midpoint(candles[kumo_idx - senkou_b_p + 1:kumo_idx + 1])

    cloud_top = max(senkou_a, senkou_b)
    cloud_bottom = min(senkou_a, senkou_b)
    close = candles[-1]["close"]

    if cloud_bottom <= close <= cloud_top:
        return None, tenkan, kijun
    if close > cloud_top and tenkan > kijun:
        return "CALL", tenkan, kijun
    if close < cloud_bottom and tenkan < kijun:
        return "PUT", tenkan, kijun
    return None, tenkan, kijun


def calculate_psar(candles, step=0.02, max_af=0.2):
    if len(candles) < 5:
        return None, None

    bull = candles[1]["close"] >= candles[0]["close"]
    af = step
    ep = candles[0]["high"] if bull else candles[0]["low"]
    sar = candles[0]["low"] if bull else candles[0]["high"]

    for i in range(1, len(candles)):
        prev, curr = candles[i - 1], candles[i]
        sar = sar + af * (ep - sar)
        if bull:
            if curr["low"] < sar:
                bull = False
                sar = ep
                ep = curr["low"]
                af = step
            else:
                if curr["high"] > ep:
                    ep = curr["high"]
                    af = min(max_af, af + step)
                sar = min(sar, prev["low"], curr["low"])
        else:
            if curr["high"] > sar:
                bull = True
                sar = ep
                ep = curr["high"]
                af = step
            else:
                if curr["low"] < ep:
                    ep = curr["low"]
                    af = min(max_af, af + step)
                sar = max(sar, prev["high"], curr["high"])

    last_close = candles[-1]["close"]
    if bull and sar < last_close:
        return "CALL", sar
    if (not bull) and sar > last_close:
        return "PUT", sar
    return None, sar


# =====================================================
# MAIN SIGNAL EVALUATION (5/10 EMA 9/21 + NO-BB-OPPOSE + VETO)
# =====================================================

def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None, confirm_hits=1):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    if symbol and str(symbol).strip() in SKIP_SYMBOLS:
        return None, "VETO_BLACKLIST_PAIR"

    if symbol and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    closes = [c["close"] for c in candles]
    ema9_series = calculate_ema_series(closes, EMA_FAST_PERIOD)
    ema21_series = calculate_ema_series(closes, EMA_SLOW_PERIOD)
    rsi_series = calculate_rsi_series(candles, RSI_PERIOD)
    adx = calculate_adx(candles, ADX_PERIOD)
    poc30 = calculate_poc(candles[:-1], POC30_PERIOD)
    bb = calculate_bollinger_bands(candles, BB_PERIOD, BB_STD_DEV)
    stoch = calculate_stochastic_5_3_3(candles)
    st_vote, st_val = calculate_supertrend(candles, SUPERTREND_PERIOD, SUPERTREND_MULTIPLIER)
    macd_vote, macd_hist = calculate_macd_rapid(candles, MACD_FAST, MACD_SLOW, MACD_SIGNAL)
    ichi_vote, tenkan, kijun = calculate_ichimoku(candles, ICHI_TENKAN, ICHI_KIJUN, ICHI_SENKOU_B, ICHI_SHIFT)
    psar_vote, psar_val = calculate_psar(candles, PSAR_STEP, PSAR_MAX)

    if (
        not ema9_series or not ema21_series or len(rsi_series) < 2
        or adx is None or poc30 is None or bb is None or stoch is None
        or st_val is None or tenkan is None or psar_val is None
    ):
        return None, "missing_indicator"

    ema9 = ema9_series[-1]
    ema21 = ema21_series[-1]
    rsi_prev = rsi_series[-2]
    rsi_curr = rsi_series[-1]
    bb_lower, bb_mid, bb_upper = bb
    prev_k, curr_k, prev_d, curr_d = stoch

    last = candles[-1]
    price = last["close"]
    is_green = last["close"] > last["open"]
    is_red = last["close"] < last["open"]

    # --- GADYEN ANTI-SPIKE & VETO OBLIGATWA ---
    # 1. ANTI-CHASE / ANTI-SPIKE RSI (6.5)
    rsi_jump = abs(rsi_curr - rsi_prev)
    if rsi_jump > 6.5:
        return None, f"VETO_CANDLE_SPIKE_TOO_FAST (jump={rsi_jump:.1f})"

    # 3. VETO ADX FATIGE
    if adx < 24.0 or adx > 40.0:
        return None, "VETO_ADX_EXHAUSTED"

    def vote_rule(call_ok, put_ok):
        if call_ok and not put_ok:
            return "CALL"
        if put_ok and not call_ok:
            return "PUT"
        return None

    ema_call = (ema9 > ema21) and (last["low"] <= ema9 * (1.0 + EMA_BOUNCE_TOLERANCE)) and (last["close"] > ema9)
    ema_put = (ema9 < ema21) and (last["high"] >= ema9 * (1.0 - EMA_BOUNCE_TOLERANCE)) and (last["close"] < ema9)

    poc_call = (last["close"] > poc30) and (last["low"] <= poc30 * (1.0 + POC_BOUNCE_TOLERANCE)) and is_green
    poc_put = (last["close"] < poc30) and (last["high"] >= poc30 * (1.0 - POC_BOUNCE_TOLERANCE)) and is_red

    rsi_call = (RSI_CALL_MIN <= rsi_curr <= RSI_CALL_MAX) and (rsi_curr > rsi_prev)
    rsi_put = (RSI_PUT_MIN <= rsi_curr <= RSI_PUT_MAX) and (rsi_curr < rsi_prev)

    adx_valid = ADX_MIN <= adx <= ADX_MAX
    adx_call = adx_valid and (ema9 > ema21)
    adx_put = adx_valid and (ema9 < ema21)

    bb_call = (last["low"] <= bb_lower * (1.0 + BB_TOUCH_TOLERANCE)) and is_green
    bb_put = (last["high"] >= bb_upper * (1.0 - BB_TOUCH_TOLERANCE)) and is_red

    stoch_call = (prev_k <= prev_d) and (curr_k > curr_d) and (prev_k <= STOCH_OVERSOLD + 10.0 or curr_k <= STOCH_OVERSOLD + 20.0)
    stoch_put = (prev_k >= prev_d) and (curr_k < curr_d) and (prev_k >= STOCH_OVERBOUGHT - 10.0 or curr_k >= STOCH_OVERBOUGHT - 20.0)

    votes = {
        "EMA9_21": vote_rule(ema_call, ema_put),
        "POC30": vote_rule(poc_call, poc_put),
        "RSI14": vote_rule(rsi_call, rsi_put),
        "ADX14": vote_rule(adx_call, adx_put),
        "BB20": vote_rule(bb_call, bb_put),
        "STOCH": vote_rule(stoch_call, stoch_put),
        "ST7_2": st_vote,
        "MACD": macd_vote,
        "ICHI": ichi_vote,
        "PSAR": psar_vote,
    }

    call_votes = sum(v == "CALL" for v in votes.values())
    put_votes = sum(v == "PUT" for v in votes.values())

    # Pa kite BB20 konte kòm vòt kontrè
    non_bb_put_votes = sum(v == "PUT" for k, v in votes.items() if k != "BB20")
    non_bb_call_votes = sum(v == "CALL" for k, v in votes.items() if k != "BB20")

    if call_votes >= MIN_VOTES and non_bb_put_votes == 0:
        direction = "CALL"
        passed = call_votes
    elif put_votes >= MIN_VOTES and non_bb_call_votes == 0:
        direction = "PUT"
        passed = put_votes
    else:
        return None, (
            f"NO_SETUP | {votes} | CALL={call_votes} PUT={put_votes} "
            f"| non_bb_put={non_bb_put_votes} non_bb_call={non_bb_call_votes} | ADX={adx:.1f}"
        )

    # 2. VETO RSI & STOCHASTIC
    if direction == "CALL" and (rsi_curr > 62.0 or curr_k > 75.0):
        return None, "VETO_OVERBOUGHT"
    if direction == "PUT" and (rsi_curr < 38.0 or curr_k < 25.0):
        return None, "VETO_
