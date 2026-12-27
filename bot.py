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
# ROMARIO PRO — v6.1 BALANCED + GLOBAL GATE + SWARM
# M1 | EXPIRATION 60s | OTC | Manual alerts only
# =====================================================

VERSION = "ROMARIO PRO v6.1 (BALANCED + GLOBAL GATE)"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 90

CANDLE_LIMIT = 150
MIN_CANDLES = 85

# Voting rules (balanced so it still emits signals, without fake 10/0)
TOTAL_STRATEGIES = 9
MIN_STRATEGIES_PASS = 8
MAX_OPPOSING_VOTES = 1
REQUIRE_KELTNER = True

# Anti-spike & anti-reversal filters (M1 OTC)
ADX_MIN = 22.0
ADX_MAX = 42.0
MAX_EXTENSION_FROM_KELTNER_MID_ATR = 2.05
MAX_CANDLE_BODY_ATR = 2.25
MAX_OPPOSING_WICK_RATIO = 0.55

# Global gate + Swarm agreement (clean trend/velocity check)
REQUIRE_SWARM_GATE = True
EMA20_PERIOD = 20
SWARM_ATR_PERIOD = 14
MIN_DC10_ATR = 0.35
MIN_SLOPE_ATR = 0.20

# Indicator parameters
EMA_FAST_PERIOD = 9
EMA_SLOW_PERIOD = 21
EMA_BOUNCE_TOLERANCE = 0.0020

POC30_PERIOD = 30
POC_BINS = 24
POC_BOUNCE_TOLERANCE = 0.0020

RSI_PERIOD = 14
RSI_CALL_MIN = 44.0
RSI_CALL_MAX = 65.0
RSI_PUT_MIN = 35.0
RSI_PUT_MAX = 56.0

ADX_PERIOD = 14

KELTNER_EMA_PERIOD = 20
KELTNER_ATR_PERIOD = 14
KELTNER_MULTIPLIER = 1.5

ELDER_EMA_PERIOD = 13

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

SKIP_SYMBOLS = {"LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc"}

PRE_ALERT_MAX = 20.0
PRE_ALERT_MIN = 10.0

LOSS_COOLDOWN_SECONDS = 1800
SERVER_503_COOLDOWN_SECONDS = 1800
MAX_SESSION_LOSSES = 2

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
session_losses = 0
session_day = datetime.now(USER_TZ).strftime("%Y-%m-%d")
session_stop_notified = False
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
            "User-Agent": "RomarioPro-v6/6.1",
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


def sync_session_day_locked():
    global session_losses, session_day, session_stop_notified
    today = datetime.now(USER_TZ).strftime("%Y-%m-%d")
    if today != session_day:
        session_day = today
        session_losses = 0
        session_stop_notified = False


def is_session_stopped():
    with _state_lock:
        sync_session_day_locked()
        return session_losses >= MAX_SESSION_LOSSES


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
        sync_session_day_locked()
        if session_losses >= MAX_SESSION_LOSSES:
            return False, "session_stop_2_loss"
        if now < pair_cooldown.get(pair, 0):
            return False, "pair_in_30m_cooldown"
        if sent_candles.get(pair) == entry_time:
            return False, "duplicate_candle_blocked"
        if commit:
            sent_candles[pair] = entry_time
    return True, "ok"


def register_loss(pair):
    global session_losses, session_stop_notified
    should_notify_stop = False
    with _state_lock:
        sync_session_day_locked()
        pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS
        session_losses += 1
        if session_losses >= MAX_SESSION_LOSSES and not session_stop_notified:
            session_stop_notified = True
            should_notify_stop = True
    return should_notify_stop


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
            if response.status_code in (502, 503, 504):
                status = response.status_code
                response.close()
                if status == 503 and is_single_symbol:
                    register_symbol_503(symbol_param)
                    raise RuntimeError(f"503 Server Error for {symbol_param}")
                if attempt < attempts:
                    time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])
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
        f"⏳ Ap tann fèmti bouji M1 (gate ADX + KELTNER + SWARM).\n"
        f"Antre prevwa: {entry_time_str} UTC-5 | {int(max(1, sec_left))}s rete"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    return send_telegram_fn(
        f"❌ ANILE: {format_display_pair(symbol)} ({direction}) — pa konfime sou fèmti."
    )


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    direction = signal_data["direction"]
    emoji = "🟢" if direction == "CALL" else "🔴"
    quote = entry_quote if entry_quote is not None else signal_data["ref_quote"]
    votes = signal_data["votes"]
    vote_text = " | ".join(f"{k}:{v or '-'}" for k, v in votes.items())

    with _state_lock:
        losses_now = session_losses

    return (
        f"🤖 {VERSION}\n"
        f"{emoji} {direction} | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"🧭 Akò: {signal_data['agreement_tag']} ({signal_data['swarm_detail']})\n"
        f"📊 Vòt: {signal_data['passed_rules']}/{signal_data['opposing_rules']} (max kont: {MAX_OPPOSING_VOTES})\n"
        f"🧭 {vote_text}\n"
        f"🔒 ADX14(gate): {signal_data['adx14']:.2f} | KELTNER: {signal_data['keltner_vote'] or '-'}\n"
        f"⚡ EMA9: {format_price(signal_data['ema9'])} | EMA21: {format_price(signal_data['ema21'])}\n"
        f"📊 POC30: {format_price(signal_data['poc30'])} | RSI14: {signal_data['rsi14']:.2f}\n"
        f"🛑 Sesyon LOSS: {losses_now}/{MAX_SESSION_LOSSES} | Miz fiks rekòmande: $1\n"
        f"🎯 Kot referans: {format_price(quote)}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)\n"
        f"⚠️ Siyal teknik, pa garanti WIN. Verifye sou demo."
    )


def handle_trade_result(pair, payout, is_win, entry_price, exit_price):
    display = format_display_pair(pair)
    if is_win:
        msg = f"✅ WIN | {display} | {format_price(entry_price)} → {format_price(exit_price)}"
        send_telegram_fn(msg)
        return
    stop_now = register_loss(pair)
    with _state_lock:
        losses_now = session_losses
    msg = (
        f"❌ LOSS | {display} | {format_price(entry_price)} → {format_price(exit_price)} "
        f"| Poz 30m | Sesyon {losses_now}/{MAX_SESSION_LOSSES}"
    )
    send_telegram_fn(msg)
    if stop_now:
        send_telegram_fn(
            f"🛑 STOP SESYON: {MAX_SESSION_LOSSES} LOSS atenn pou jodi a. Pa antre sou kont reyèl ankò."
        )


def calculate_ema_series(values, period):
    if len(values) < period:
        return []
    mult = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    out = [ema]
    for price in values[period:]:
        ema = (price - ema) * mult + ema
        out.append(ema)
    return out


def calculate_atr_last(candles, period=14):
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        curr, prev = candles[i], candles[i - 1]
        trs.append(max(curr["high"] - curr["low"], abs(curr["high"] - prev["close"]), abs(curr["low"] - prev["close"])))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = ((atr * (period - 1)) + tr) / period
    return atr if atr > 0 else None


def calculate_keltner_channel(candles, ema_period=20, atr_period=14, mult=1.5):
    closes = [c["close"] for c in candles]
    ema_s = calculate_ema_series(closes, ema_period)
    atr = calculate_atr_last(candles, atr_period)
    if not ema_s or atr is None:
        return None
    mid = ema_s[-1]
    upper = mid + (mult * atr)
    lower = mid - (mult * atr)
    last_close = candles[-1]["close"]
    if last_close > mid and last_close <= upper * 1.0015:
        vote = "CALL"
    elif last_close < mid and last_close >= lower * 0.9985:
        vote = "PUT"
    else:
        vote = None
    return vote, lower, mid, upper, atr


def calculate_elder_ray(candles, ema_period=13):
    closes = [c["close"] for c in candles]
    ema_s = calculate_ema_series(closes, ema_period)
    if len(ema_s) < 2:
        return None
    ema_curr, ema_prev = ema_s[-1], ema_s[-2]
    last, prev = candles[-1], candles[-2]
    bull_power = last["high"] - ema_curr
    bear_power = last["low"] - ema_curr
    if ema_curr > ema_prev and bull_power > 0 and bear_power > (prev["low"] - ema_prev):
        return "CALL"
    if ema_curr < ema_prev and bear_power < 0 and bull_power < (prev["high"] - ema_prev):
        return "PUT"
    return None


def calculate_rsi_series(candles, period=14):
    if len(candles) < period + 1:
        return []
    closes = [c["close"] for c in candles]
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, len(closes))]
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period

    def to_rsi(g, l):
        if l == 0:
            return 100.0 if g > 0 else 50.0
        return 100.0 - (100.0 / (1.0 + (g / l)))

    out = [to_rsi(avg_g, avg_l)]
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        out.append(to_rsi(avg_g, avg_l))
    return out


def calculate_adx(candles, period=14):
    if len(candles) < (period * 2) + 1:
        return None
    trs, plus_dms, minus_dms = [], [], []
    for i in range(1, len(candles)):
        curr, prev = candles[i], candles[i - 1]
        hd = curr["high"] - prev["high"]
        ld = prev["low"] - curr["low"]
        plus_dms.append(hd if (hd > ld and hd > 0) else 0.0)
        minus_dms.append(ld if (ld > hd and ld > 0) else 0.0)
        trs.append(max(curr["high"] - curr["low"], abs(curr["high"] - prev["close"]), abs(curr["low"] - prev["close"])))
    atr = sum(trs[:period]) / period
    p_sm = sum(plus_dms[:period]) / period
    m_sm = sum(minus_dms[:period]) / period

    def dx(t, p, m):
        if t <= 0:
            return 0.0
        pdi, mdi = 100.0 * (p / t), 100.0 * (m / t)
        return 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0

    dxs = [dx(atr, p_sm, m_sm)]
    for i in range(period, len(trs)):
        atr = ((atr * (period - 1)) + trs[i]) / period
        p_sm = ((p_sm * (period - 1)) + plus_dms[i]) / period
        m_sm = ((m_sm * (period - 1)) + minus_dms[i]) / period
        dxs.append(dx(atr, p_sm, m_sm))
    if len(dxs) < period:
        return None
    adx = sum(dxs[:period]) / period
    for val in dxs[period:]:
        adx = ((adx * (period - 1)) + val) / period
    return adx


def calculate_poc(candles, period):
    if len(candles) < period:
        return None
    w = candles[-period:]
    low, high = min(c["low"] for c in w), max(c["high"] for c in w)
    if high <= low:
        return None
    step = (high - low) / POC_BINS
    bins = [0.0] * POC_BINS
    for c in w:
        typical = (c["high"] + c["low"] + c["close"]) / 3.0
        idx = max(0, min(POC_BINS - 1, int((typical - low) / step)))
        bins[idx] += max(0.0, float(c.get("volume", 1.0) or 1.0))
    if max(bins) <= 0:
        return None
    return low + (bins.index(max(bins)) + 0.5) * step


def calculate_stochastic_5_3_3(candles):
    min_needed = STOCH_K_PERIOD + STOCH_SMOOTH_K + STOCH_D_PERIOD
    if len(candles) < min_needed:
        return None
    raw_k = []
    for i in range(STOCH_K_PERIOD - 1, len(candles)):
        w = candles[i - STOCH_K_PERIOD + 1:i + 1]
        lo, hi = min(c["low"] for c in w), max(c["high"] for c in w)
        raw_k.append(50.0 if hi <= lo else ((candles[i]["close"] - lo) / (hi - lo)) * 100.0)
    k_s = [sum(raw_k[i - STOCH_SMOOTH_K + 1:i + 1]) / STOCH_SMOOTH_K for i in range(STOCH_SMOOTH_K - 1, len(raw_k))]
    if len(k_s) < STOCH_D_PERIOD + 1:
        return None
    d_s = [sum(k_s[i - STOCH_D_PERIOD + 1:i + 1]) / STOCH_D_PERIOD for i in range(STOCH_D_PERIOD - 1, len(k_s))]
    return k_s[-2], k_s[-1], d_s[-2], d_s[-1]


def calculate_supertrend(candles, period=7, multiplier=2.0):
    if len(candles) < period + 2:
        return None
    trs = [0.0] + [
        max(candles[i]["high"] - candles[i]["low"], abs(candles[i]["high"] - candles[i - 1]["close"]), abs(candles[i]["low"] - candles[i - 1]["close"]))
        for i in range(1, len(candles))
    ]
    atr = [None] * len(candles)
    atr[period] = sum(trs[1:period + 1]) / period
    for i in range(period + 1, len(candles)):
        atr[i] = ((atr[i - 1] * (period - 1)) + trs[i]) / period
    fu, fl, trend = [None] * len(candles), [None] * len(candles), [1] * len(candles)
    for i in range(period, len(candles)):
        hl2 = (candles[i]["high"] + candles[i]["low"]) / 2.0
        bu, bl = hl2 + multiplier * atr[i], hl2 - multiplier * atr[i]
        if i == period:
            fu[i], fl[i] = bu, bl
            trend[i] = 1 if candles[i]["close"] >= hl2 else -1
            continue
        fu[i] = bu if (bu < fu[i - 1] or candles[i - 1]["close"] > fu[i - 1]) else fu[i - 1]
        fl[i] = bl if (bl > fl[i - 1] or candles[i - 1]["close"] < fl[i - 1]) else fl[i - 1]
        trend[i] = (-1 if candles[i]["close"] < fl[i] else 1) if trend[i - 1] == 1 else (1 if candles[i]["close"] > fu[i] else -1)
    if trend[-1] == 1 and candles[-1]["close"] > fl[-1]:
        return "CALL"
    if trend[-1] == -1 and candles[-1]["close"] < fu[-1]:
        return "PUT"
    return None


def calculate_macd_rapid(candles, fast=6, slow=13, signal=5):
    if len(candles) < slow + signal + 2:
        return None
    closes = [c["close"] for c in candles]
    ef, es = calculate_ema_series(closes, fast), calculate_ema_series(closes, slow)
    if len(es) < signal + 2:
        return None
    offset = len(ef) - len(es)
    macd = [ef[i + offset] - es[i] for i in range(len(es))]
    sig = calculate_ema_series(macd, signal)
    if len(sig) < 2:
        return None
    ph, ch = macd[-2] - sig[-2], macd[-1] - sig[-1]
    if macd[-1] > sig[-1] and ch > 0 and ch > ph:
        return "CALL"
    if macd[-1] < sig[-1] and ch < 0 and ch < ph:
        return "PUT"
    return None


def _midpoint(slice_candles):
    return (max(c["high"] for c in slice_candles) + min(c["low"] for c in slice_candles)) / 2.0


def calculate_ichimoku(candles, tenkan_p=9, kijun_p=26, senkou_b_p=52, shift=26):
    if len(candles) < senkou_b_p + shift:
        return None
    tenkan = _midpoint(candles[-tenkan_p:])
    kijun = _midpoint(candles[-kijun_p:])
    kumo_idx = len(candles) - 1 - shift
    sa = (_midpoint(candles[kumo_idx - tenkan_p + 1:kumo_idx + 1]) + _midpoint(candles[kumo_idx - kijun_p + 1:kumo_idx + 1])) / 2.0
    sb = _midpoint(candles[kumo_idx - senkou_b_p + 1:kumo_idx + 1])
    top, bot = max(sa, sb), min(sa, sb)
    close = candles[-1]["close"]
    if close > top and tenkan > kijun:
        return "CALL"
    if close < bot and tenkan < kijun:
        return "PUT"
    return None


def calculate_psar(candles, step=0.02, max_af=0.2):
    if len(candles) < 5:
        return None
    bull = candles[1]["close"] >= candles[0]["close"]
    af = step
    ep = candles[0]["high"] if bull else candles[0]["low"]
    sar = candles[0]["low"] if bull else candles[0]["high"]
    for i in range(1, len(candles)):
        prev, curr = candles[i - 1], candles[i]
        sar = sar + af * (ep - sar)
        if bull:
            if curr["low"] < sar:
                bull, sar, ep, af = False, ep, curr["low"], step
            else:
                if curr["high"] > ep:
                    ep, af = curr["high"], min(max_af, af + step)
                sar = min(sar, prev["low"], curr["low"])
        else:
            if curr["high"] > sar:
                bull, sar, ep, af = True, ep, curr["high"], step
            else:
                if curr["low"] < ep:
                    ep, af = curr["low"], min(max_af, af + step)
                sar = max(sar, prev["high"], curr["high"])
    if bull and sar < candles[-1]["close"]:
        return "CALL"
    if (not bull) and sar > candles[-1]["close"]:
        return "PUT"
    return None


def evaluate_global_and_swarm(direction, candles, ema9, ema21, keltner_mid, keltner_vote, atr, adx):
    closes = [c["close"] for c in candles]
    ema20_s = calculate_ema_series(closes, EMA20_PERIOD)
    atr14 = calculate_atr_last(candles, SWARM_ATR_PERIOD)
    if not ema20_s or atr14 is None or atr14 <= 0 or atr is None or atr <= 0 or len(candles) < 12:
        return False, "CONFLICT", "NO_DATA"

    ema20 = ema20_s[-1]
    close_now = closes[-1]
    close_10 = closes[-11]
    dc10_atr = (close_now - close_10) / atr14
    slope_atr = (closes[-1] - closes[-6]) / atr14

    if direction == "CALL":
        ema_ok = ema9 > ema21
        ema20_ok = close_now > ema20
        dc10_ok = dc10_atr >= MIN_DC10_ATR
        slope_ok = slope_atr >= MIN_SLOPE_ATR
    else:
        ema_ok = ema9 < ema21
        ema20_ok = close_now < ema20
        dc10_ok = dc10_atr <= -MIN_DC10_ATR
        slope_ok = slope_atr <= -MIN_SLOPE_ATR

    detail = f"dC10={dc10_atr:.2f},slope={slope_atr:.2f}"
    if not ema_ok:
        return False, "CONFLICT", f"EMA_ALIGN|{detail}"
    if not ema20_ok:
        return False, "CONFLICT", f"EMA20_POS|{detail}"
    if REQUIRE_KELTNER and keltner_vote != direction:
        return False, "CONFLICT", f"KELTNER|{detail}"
    if not (dc10_ok and slope_ok):
        return False, "CONFLICT", f"MOMENTUM|{detail}"
    if not (ADX_MIN <= adx <= ADX_MAX):
        return False, "CONFLICT", f"ADX_GATE|{detail}"
    return True, "AGREED", detail


def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None, confirm_hits=1):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"
    if symbol and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    closes = [c["close"] for c in candles]
    ema9_s = calculate_ema_series(closes, EMA_FAST_PERIOD)
    ema21_s = calculate_ema_series(closes, EMA_SLOW_PERIOD)
    rsi_s = calculate_rsi_series(candles, RSI_PERIOD)
    adx = calculate_adx(candles, ADX_PERIOD)
    poc30 = calculate_poc(candles[:-1], POC30_PERIOD)
    keltner = calculate_keltner_channel(candles, KELTNER_EMA_PERIOD, KELTNER_ATR_PERIOD, KELTNER_MULTIPLIER)
    elder_vote = calculate_elder_ray(candles, ELDER_EMA_PERIOD)
    stoch = calculate_stochastic_5_3_3(candles)
    st_vote = calculate_supertrend(candles, SUPERTREND_PERIOD, SUPERTREND_MULTIPLIER)
    macd_vote = calculate_macd_rapid(candles, MACD_FAST, MACD_SLOW, MACD_SIGNAL)
    ichi_vote = calculate_ichimoku(candles, ICHI_TENKAN, ICHI_KIJUN, ICHI_SENKOU_B, ICHI_SHIFT)
    psar_vote = calculate_psar(candles, PSAR_STEP, PSAR_MAX)

    if not ema9_s or not ema21_s or len(rsi_s) < 2 or adx is None or poc30 is None or keltner is None:
        return None, "missing_indicator"

    # Hard ADX regime gate (no fake voting)
    if not (ADX_MIN <= adx <= ADX_MAX):
        return None, f"ADX_GATE | adx={adx:.1f}"

    keltner_vote, keltner_lower, keltner_mid, keltner_upper, atr = keltner
    ema9, ema21 = ema9_s[-1], ema21_s[-1]
    rsi_prev, rsi_curr = rsi_s[-2], rsi_s[-1]
    prev_k, curr_k, prev_d, curr_d = stoch if stoch else (50.0, 50.0, 50.0, 50.0)
    last = candles[-1]

    def vote_rule(call_ok, put_ok):
        if call_ok and not put_ok:
            return "CALL"
        if put_ok and not call_ok:
            return "PUT"
        return None

    ema_call = (ema9 > ema21) and (last["low"] <= ema9 * (1.0 + EMA_BOUNCE_TOLERANCE)) and (last["close"] > ema9)
    ema_put = (ema9 < ema21) and (last["high"] >= ema9 * (1.0 - EMA_BOUNCE_TOLERANCE)) and (last["close"] < ema9)

    poc_call = (last["close"] > poc30) and (last["low"] <= poc30 * (1.0 + POC_BOUNCE_TOLERANCE)) and (last["close"] > last["open"])
    poc_put = (last["close"] < poc30) and (last["high"] >= poc30 * (1.0 - POC_BOUNCE_TOLERANCE)) and (last["close"] < last["open"])

    rsi_call = (RSI_CALL_MIN <= rsi_curr <= RSI_CALL_MAX) and (rsi_curr > rsi_prev)
    rsi_put = (RSI_PUT_MIN <= rsi_curr <= RSI_PUT_MAX) and (rsi_curr < rsi_prev)

    stoch_call = bool(stoch) and (curr_k > curr_d) and (curr_k < 82.0)
    stoch_put = bool(stoch) and (curr_k < curr_d) and (curr_k > 18.0)

    votes = {
        "EMA9_21": vote_rule(ema_call, ema_put),
        "POC30": vote_rule(poc_call, poc_put),
        "RSI14": vote_rule(rsi_call, rsi_put),
        "ELDER": elder_vote,
        "STOCH": vote_rule(stoch_call, stoch_put),
        "ST7_2": st_vote,
        "MACD": macd_vote,
        "ICHI": ichi_vote,
        "PSAR": psar_vote,
    }

    call_votes = sum(v == "CALL" for v in votes.values())
    put_votes = sum(v == "PUT" for v in votes.values())

    if call_votes >= MIN_STRATEGIES_PASS and put_votes <= MAX_OPPOSING_VOTES:
        direction, passed, opposing = "CALL", call_votes, put_votes
    elif put_votes >= MIN_STRATEGIES_PASS and call_votes <= MAX_OPPOSING_VOTES:
        direction, passed, opposing = "PUT", put_votes, call_votes
    else:
        return None, f"NO_SETUP | CALL={call_votes} PUT={put_votes} ADX={adx:.1f}"

    gate_ok, agreement_tag, swarm_detail = evaluate_global_and_swarm(
        direction, candles, ema9, ema21, keltner_mid, keltner_vote, atr, adx
    )
    if REQUIRE_SWARM_GATE and not gate_ok:
        return None, f"GATE_BLOCKED | {agreement_tag} | {swarm_detail}"

    # Anti-spike & anti-wick reversal gates
    ext_atr = abs(last["close"] - keltner_mid) / atr
    body_atr = abs(last["close"] - last["open"]) / atr
    total_range = max(last["high"] - last["low"], 1e-9)
    upper_wick = max(0.0, last["high"] - max(last["open"], last["close"]))
    lower_wick = max(0.0, min(last["open"], last["close"]) - last["low"])

    if ext_atr > MAX_EXTENSION_FROM_KELTNER_MID_ATR or body_atr > MAX_CANDLE_BODY_ATR:
        return None, f"EXHAUSTION_BLOCKED | ext={ext_atr:.2f} body={body_atr:.2f}"

    if direction == "CALL" and (upper_wick / total_range) > MAX_OPPOSING_WICK_RATIO:
        return None, f"UPPER_WICK_BLOCKED | {direction}"
    if direction == "PUT" and (lower_wick / total_range) > MAX_OPPOSING_WICK_RATIO:
        return None, f"LOWER_WICK_BLOCKED | {direction}"

    return {
        "direction": direction,
        "agreement_tag": agreement_tag,
        "swarm_detail": swarm_detail,
        "passed_rules": passed,
        "opposing_rules": opposing,
        "votes": votes,
        "keltner_vote": keltner_vote,
        "ref_quote": last["close"],
        "ema9": ema9,
        "ema21": ema21,
        "poc30": poc30,
        "rsi14": rsi_curr,
        "adx14": adx,
    }, f"VALID_{direction} | {agreement_tag} | {passed}/{opposing} | ADX={adx:.1f}"


def score_setup_quality(candles):
    if len(candles) < MIN_CANDLES:
        return 0.0
    sig, _ = evaluate_candles_pullback(candles)
    if sig:
        return 100.0
    adx = calculate_adx(candles, ADX_PERIOD)
    return 50.0 if (adx is not None and ADX_MIN <= adx <= ADX_MAX) else 10.0


def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible, seen = [], set()
    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or not is_clean_pair(symbol) or item.get("open") is False:
            continue
        payout = normalize_payout(item.get("payout", 0.0))
        if payout >= MIN_PAYOUT:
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
            if (item.get("symbol") or "").strip() == symbol:
                return 0.0 if item.get("open") is False else normalize_payout(item.get("payout", 0.0))
    except Exception as exc:
        log(f"{symbol}: live payout check failed: {exc}")
    return None


def get_candles(symbol):
    if is_symbol_503_blocked(symbol):
        return []
    data = api_get("/v1/candles", params={"venue": VENUE, "symbol": symbol, "tf": TIMEFRAME, "limit": CANDLE_LIMIT})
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


def download_all_histories(eligible):
    histories, ranked = {}, []
    clean_eligible = [item for item in eligible if is_clean_pair(item["symbol"])]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(get_candles, item["symbol"]): item for item in clean_eligible}
        for future in as_completed(futures):
            item = futures[future]
            try:
                candles = future.result()
                if candles:
                    histories[item["symbol"]] = candles
                    row = dict(item)
                    row["setup_score"] = score_setup_quality(candles)
                    ranked.append(row)
            except Exception as exc:
                log(f"History error {item['symbol']}: {exc}")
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
        return
    is_win = (pending["direction"] == "CALL" and exit_price > entry) or (pending["direction"] == "PUT" and exit_price < entry)
    handle_trade_result(sym, pending["payout"], is_win, entry, exit_price)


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
    active_trade = None
    event_name = ""

    def emit_final_signal(sym, bar_time, quote, signal_data):
        nonlocal signals_sent, active_trade, locked_order
        live_payout = get_live_payout(sym)
        if live_payout is None or live_payout < MIN_PAYOUT:
            if locked_order and locked_order["symbol"] == sym:
                send_cancelled_pair_alert(sym, locked_order["direction"])
                locked_order = None
            return False
        payout_map[sym] = live_payout
        entry_ts = compute_entry_timestamp(bar_time)
        allowed, _ = can_send_signal(sym, entry_ts, commit=False)
        if not allowed:
            return False
        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        if not send_telegram_fn(format_signal_message(sym, live_payout, entry_str, signal_data, quote)):
            return False
        can_send_signal(sym, entry_ts, commit=True)
        signals_sent += 1
        active_trade = {
            "symbol": sym,
            "payout": live_payout,
            "direction": signal_data["direction"],
            "entry_time": entry_ts,
            "expiry_time": entry_ts + EXPIRATION,
            "entry_price": quote,
            "last_price": quote,
        }
        locked_order = None
        return True

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            if is_session_stopped():
                return "stop"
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
                    if feed_time >= active_trade["expiry_time"]:
                        finalize_pending_trade(active_trade, last_prices)
                        return "stop"
                continue
            bucket = (feed_time // TIMEFRAME) * TIMEFRAME
            if symbol not in current_bars:
                hist = histories.get(symbol, [])
                matching = [c for c in hist if c["time"] == bucket]
                histories[symbol] = [c for c in hist if c["time"] < bucket]
                base = matching[-1] if matching else {"open": price, "high": price, "low": price}
                current_bars[symbol] = {"time": bucket, "open": base["open"], "high": max(base["high"], price), "low": min(base["low"], price), "close": price}
                continue
            current = current_bars[symbol]
            if bucket > current["time"]:
                closed_bar = dict(current)
                histories.setdefault(symbol, []).append(closed_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]
                if locked_order and locked_order["symbol"] == symbol and locked_order["bar_time"] == closed_bar["time"]:
                    signal, diag = evaluate_candles_pullback(histories[symbol], symbol, compute_entry_timestamp(closed_bar["time"]))
                    if signal and signal["direction"] == locked_order["direction"]:
                        emit_final_signal(symbol, closed_bar["time"], price, signal)
                    else:
                        log(f"{symbol}: closed-bar cancelled: {diag}")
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
            if locked_order is None and PRE_ALERT_MIN <= seconds_left <= PRE_ALERT_MAX and (now - staged_at.get(symbol, 0) >= 2):
                staged_at[symbol] = now
                signal, diag = evaluate_candles_pullback(build_live_window(symbol, histories, current), symbol, compute_entry_timestamp(current["time"]))
                log(f"{symbol} ({int(seconds_left)}s): {diag}")
                if signal:
                    entry_str = datetime.fromtimestamp(compute_entry_timestamp(current["time"]), tz=USER_TZ).strftime("%I:%M:%S %p")
                    locked_order = {"symbol": symbol, "bar_time": current["time"], "direction": signal["direction"]}
                    send_pre_signal_pair_alert(symbol, payout_map.get(symbol, MIN_PAYOUT), entry_str, seconds_left, signal["direction"])
    finally:
        response.close()
    return "stop" if (signals_sent >= MAX_SIGNALS_PER_RUN or is_session_stopped()) else "reconnect"


def fetch_eligible_with_retry(deadline):
    while True:
        try:
            return get_eligible_symbols()
        except Exception:
            if deadline - datetime.now(USER_TZ).timestamp() <= 3:
                raise
            time.sleep(2.0)


def main():
    global last_scan_time
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Missing credentials")
        sys.exit(1)
    if is_session_stopped():
        log("Session stop already active for today")
        return
    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS
    eligible = fetch_eligible_with_retry(deadline)
    if not eligible:
        return
    histories, ranked = download_all_histories(eligible)
    if not ranked:
        return
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()
    while datetime.now(USER_TZ).timestamp() < deadline and not is_session_stopped():
        try:
            status = run_live_stream(ranked[:active_limit], histories, current_bars, deadline)
            if status == "stop":
                break
            if status == "rescan":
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
            time.sleep(3.0)
        except Exception as exc:
            reconnects += 1
            log(f"Stream error: {exc}")
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(3.0)


if __name__ == "__main__":
    main()
