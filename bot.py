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
# 1. PARAMÈT CONFIG GLOBAL (M1, 60s, 92%+ PAYOUT, 1 SIYAL)
# =====================================================
VERSION = "ROMARIO PRO"

BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60                  # Graf 1 minit (M1)
EXPIRATION = 60                 # Ekspirasyon 60 segonn (1 minit)
MIN_PAYOUT = 92.0               # Sèlman mache ki gen 92%+ payout sou OTC
PRE_ALERT_MAX = 20.0            # Voye PREPARE nan dènye 6s–20s bouji a
PRE_ALERT_MIN = 6.0
CONFIRM_WINDOW_MAX = 3.0        # Verifikasyon final nan dènye 0s–3s anvan fèmti bouji a
CONFIRM_WINDOW_MIN = 0.0
MAX_SIGNALS_PER_RUN = 1         # Yon sèl siyal pa kouri
MAX_WAIT_SECONDS = 360          # Chèche yon opòtinite nan 6 minit max
MAX_STREAM_PAIRS = 5            # Siveye jiska 5 pè sou /v1/stream

# Chwazi ki estrateji ki aktif ("BOTH", "LEGACY", oswa "PULLBACK")
ACTIVE_STRATEGY_MODE = os.getenv("STRATEGY_MODE", "BOTH").strip().upper()

# Paramèt Ansyen Estrateji (Auto Chart, Levels+, POC 30, POC 120)
LEGACY_MIN_AGREEMENT = 3        # 3 estrateji sou 4 oblije dakò
LEGACY_TOTAL_STRATEGIES = 4
LEGACY_BLOCK_OPPOSITE = True    # Si gen yon estrateji ki bay direksyon opoze -> pa voye siyal

# Paramèt Nouvo Estrateji (Pullback Strik M1 + Blokaj Konsolidasyon EMA 50)
EMA_PERIOD = 50
RSI_PERIOD = 14
ADX_PERIOD = 14

EMA_FLAT_LOOKBACK = 6
EMA_FLAT_BODY_MULT = 0.25

CALL_RSI_MIN = 42.0
CALL_RSI_MAX = 66.0

PUT_RSI_MIN = 34.0
PUT_RSI_MAX = 58.0

ADX_MIN = 29.0
MIN_CONFIDENCE = 90
ADX_FALL_TOLERANCE = 1.5
SR_LOOKBACK = 20
SR_MARGIN = 0.08
RESCAN_INTERVAL = 180

MAX_PULLBACK_BODY_MULT = 2.0
DOJI_BODY_RATIO = 0.25
EMA_TOUCH_BUFFER_RATIO = 0.15
LOSS_COOLDOWN_SECONDS = 1800

CANDLE_LIMIT = 150
MIN_CANDLES = 60
MAX_RECONNECTS = 5

MAJOR_CURRENCIES = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"}

TOXIC_CURRENCIES = (
    "TRY", "ZAR", "MXN", "BRL", "PLN", "RUB", "INR", "CNH", "CNY", "THB",
    "HUF", "SEK", "NOK", "MYR", "SYP", "NGN", "IDR", "OMR", "PKR", "UAH",
    "JOD", "YER", "BDT", "DZD", "ARS", "COP", "EGP", "KES", "MAD", "PHP", "VND"
)

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10

TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (1, 2)

USER_TZ = timezone(timedelta(hours=-5))

API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

_thread_local = threading.local()

sent_candles = {}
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
    ts = int(ts)
    return ts // 1000 if ts > 10_000_000_000 else ts


def get_session():
    if not hasattr(_thread_local, "session"):
        _thread_local.session = requests.Session()
        _thread_local.session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": "RomarioProDualStrategy/11.0",
            "Accept": "application/json"
        })
    return _thread_local.session


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def format_display_pair(symbol):
    up = symbol.strip()
    suffix = ""
    core = up
    if up.lower().endswith("_otc") or up.lower().endswith("-otc"):
        core = up[:-4]
        suffix = "_otc"

    clean_core = core.replace("/", "").replace("#", "")
    if len(clean_core) == 6 and clean_core.isalpha() and "/" not in core and not core.startswith("#"):
        return f"{clean_core[:3].upper()}/{clean_core[3:].upper()}{suffix}"
    return up


def is_clean_pair(symbol):
    up = symbol.upper()
    if any(code in up for code in TOXIC_CURRENCIES):
        return False
    base = up.replace("_OTC", "").replace("-OTC", "").replace("/", "")
    if len(base) == 6 and base.isalpha():
        return base[:3] in MAJOR_CURRENCIES and base[3:] in MAJOR_CURRENCIES
    return True


def compute_utc5_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


# =====================================================
# 2. WOTASYON PÈ YO CHAK 3 MINIT
# =====================================================
def should_rescan_pairs(has_recent_signal=False):
    global last_scan_time
    now = time.time()
    if has_recent_signal:
        last_scan_time = now
        return False
    if now - last_scan_time >= RESCAN_INTERVAL:
        last_scan_time = now
        return True
    return False


# =====================================================
# 3. KONTWÒL DOUB MESAJ AK PÒZ APRE PÈT
# =====================================================
def can_send_signal(pair, next_candle_time, commit=False):
    now = time.time()
    if pair in pair_cooldown and now < pair_cooldown[pair]:
        return False, "pair_in_cooldown_30m"
    if sent_candles.get(pair) == next_candle_time:
        return False, "duplicate_candle_blocked"
    if commit:
        sent_candles[pair] = next_candle_time
    return True, "ok"


def register_loss(pair):
    """Bloke yon pè 30 minit apre 1 LOSS."""
    pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    attempts = 1 if stream else 4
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

            if response.status_code == 400 and stream:
                body = ""
                try:
                    body = response.text[:160]
                except Exception:
                    pass
                response.close()
                raise StreamBadRequestError(f"400 Bad Request: {body}")

            if response.status_code == 429:
                retry_hdr = response.headers.get("Retry-After", "30")
                try:
                    retry_after = max(25, int(float(retry_hdr)))
                except (TypeError, ValueError):
                    retry_after = 30
                response.close()
                raise StreamRateLimitError("Rate limit", retry_after)

            if response.status_code in (502, 503, 504):
                status_code = response.status_code
                response.close()
                if attempt < attempts:
                    delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                    log(f"HTTP {status_code} on {path}. Retrying in {delay:.1f}s ({attempt}/{attempts})...")
                    time.sleep(delay)
                    continue
                raise requests.HTTPError(f"{status_code} Server Error for url: {url}")

            if response.status_code in (401, 402, 403, 500):
                status_code = response.status_code
                response.close()
                if attempt < 2:
                    time.sleep(0.4)
                    continue
                raise requests.HTTPError(f"{status_code} Server Error for url: {url}")

            response.raise_for_status()
            if stream:
                return response
            return response.json()

        except (StreamRateLimitError, StreamBadRequestError):
            raise
        except Exception:
            if response is not None:
                response.close()
            if attempt >= attempts:
                raise
            delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
            time.sleep(delay)

    raise RuntimeError("Request failed.")


def send_telegram_fn(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing.")
        return False

    clean_msg = str(message).strip()
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for _ in range(1, TELEGRAM_ATTEMPTS + 1):
        response = None
        try:
            response = requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": clean_msg},
                timeout=TELEGRAM_TIMEOUT
            )
            if response.ok:
                return True
        except Exception:
            pass
        finally:
            if response is not None:
                response.close()
        time.sleep(0.2)
    return False


# =====================================================
# MESAJ TELEGRAM (SEPARE PAR ESTRATEJI)
# =====================================================
def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction, strategy_label, detail_str=""):
    display_pair = format_display_pair(symbol)
    extra = f" | {detail_str}" if detail_str else ""
    msg = (
        f"⚡ PREPARE [{strategy_label}] ({direction}{extra}): {display_pair} ({payout:.0f}%)\n"
        f"⏳ Siyal final nan ~{sec_left}s ({entry_time_str} UTC-5)"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction, strategy_label):
    display_pair = format_display_pair(symbol)
    msg = f"❌ ANILE [{strategy_label}]: {display_pair} ({direction}) — Pa konfime nan dènye segonn"
    return send_telegram_fn(msg)


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    display_pair = format_display_pair(pair)
    emoji = "🟢" if signal_data["direction"] == "CALL" else "🔴"
    quote_str = format_price(entry_quote) if entry_quote is not None else format_price(signal_data["ref_quote"])
    trend_label = "Haussier" if signal_data["direction"] == "CALL" else "Baissier"
    strategy_name = signal_data.get("strategy_name", "ROMARIO PRO")

    if signal_data.get("strategy_key") == "LEGACY":
        votes_info = signal_data.get("votes_summary", "Auto Chart, Levels+, POC 30, POC 120")
        return (
            f"🤖 {VERSION} — {strategy_name} 💎\n"
            f"{emoji} {signal_data['direction']} | {display_pair} (Payout: {payout:.0f}%)\n"
            f"📊 Akò: {signal_data['win_prob']}% | {signal_data['passed_rules']}/{signal_data['total_rules']} estrateji dakò ✅\n"
            f"🧩 Sub-estrateji: {votes_info}\n"
            f"🎯 Kot: {quote_str}\n"
            f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)"
        )

    return (
        f"🤖 {VERSION} — {strategy_name} 💎\n"
        f"{emoji} {signal_data['direction']} | {display_pair} (Payout: {payout:.0f}%)\n"
        f"📊 Konfyans: {signal_data['win_prob']}% | {signal_data['passed_rules']}/{signal_data['total_rules']} estrateji pase ✅\n"
        f"📈 Tandans M1/M5: {trend_label} (ADX: {signal_data['adx']:.1f}) | RSI: {signal_data['rsi']:.1f} (Pullback)\n"
        f"🎯 Kot: {quote_str}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)"
    )


def handle_otcharts_60s_result(pair, payout, is_win, entry_quote, exit_quote, send_fn, strategy_label=""):
    display_pair = format_display_pair(pair)
    tag = f" [{strategy_label}]" if strategy_label else ""
    if is_win:
        msg = f"✅ WIN{tag} | {display_pair} (+{payout:.0f}%) | {format_price(entry_quote)} → {format_price(exit_quote)}"
    else:
        register_loss(pair)
        msg = f"❌ LOSS{tag} | {display_pair} | {format_price(entry_quote)} → {format_price(exit_quote)}"
    send_fn(msg)


# =====================================================
# KALKIL ENDIKATÈ YO (EMA, RSI, ADX)
# =====================================================
def calc_ema_aligned(values, period=EMA_PERIOD):
    n = len(values)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema_val = sum(values[:period]) / period
    out[period - 1] = ema_val
    for i in range(period, n):
        ema_val = (values[i] - ema_val) * k + ema_val
        out[i] = ema_val
    return out


def calc_rsi_aligned(closes, period=RSI_PERIOD):
    n = len(closes)
    out = [None] * n
    if n <= period:
        return out

    gains = []
    losses = []
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def to_rsi(g, l):
        if l == 0.0 and g == 0.0:
            return 50.0
        if l == 0.0:
            return 100.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    out[period] = to_rsi(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i + 1] = to_rsi(avg_gain, avg_loss)

    return out


def calc_adx_series(candles, period=ADX_PERIOD):
    n = len(candles)
    out = [None] * n
    if n <= period * 2:
        return out

    tr_list = []
    plus_dm_list = []
    minus_dm_list = []

    for i in range(1, n):
        curr = candles[i]
        prev = candles[i - 1]
        tr = max(
            curr["high"] - curr["low"],
            abs(curr["high"] - prev["close"]),
            abs(curr["low"] - prev["close"])
        )
        up_move = curr["high"] - prev["high"]
        down_move = prev["low"] - curr["low"]

        plus_dm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0.0) else 0.0

        tr_list.append(tr)
        plus_dm_list.append(plus_dm)
        minus_dm_list.append(minus_dm)

    sm_tr = sum(tr_list[:period])
    sm_plus = sum(plus_dm_list[:period])
    sm_minus = sum(minus_dm_list[:period])

    dx_vals = []
    dx_indices = []

    def calc_dx(tr_v, p_v, m_v):
        if tr_v <= 1e-12:
            return 0.0
        p_di = 100.0 * (p_v / tr_v)
        m_di = 100.0 * (m_v / tr_v)
        di_sum = p_di + m_di
        return 0.0 if di_sum <= 1e-12 else (100.0 * abs(p_di - m_di) / di_sum)

    dx_vals.append(calc_dx(sm_tr, sm_plus, sm_minus))
    dx_indices.append(period)

    for i in range(period, len(tr_list)):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_plus = sm_plus - (sm_plus / period) + plus_dm_list[i]
        sm_minus = sm_minus - (sm_minus / period) + minus_dm_list[i]
        dx_vals.append(calc_dx(sm_tr, sm_plus, sm_minus))
        dx_indices.append(i + 1)

    if len(dx_vals) < period:
        return out

    adx_val = sum(dx_vals[:period]) / period
    out[dx_indices[period - 1]] = adx_val
    for pos in range(period, len(dx_vals)):
        adx_val = ((adx_val * (period - 1)) + dx_vals[pos]) / period
        out[dx_indices[pos]] = adx_val

    return out


def calc_confidence_pct(adx, rsi, direction):
    adx_bonus = min(5.0, max(0.0, (adx - ADX_MIN) * 0.5))
    if direction == "CALL":
        dist_from_edge = min(abs(rsi - CALL_RSI_MIN), abs(CALL_RSI_MAX - rsi))
    else:
        dist_from_edge = min(abs(rsi - PUT_RSI_MIN), abs(PUT_RSI_MAX - rsi))
    rsi_bonus = min(3.0, max(0.0, dist_from_edge * 0.25))
    return min(97, max(90, int(round(90.0 + adx_bonus + rsi_bonus))))


# =====================================================
# 4A. ANSYEN ESTRATEJI (Auto Chart, Levels+, POC 30, POC 120)
#     - 3 estrateji sou 4 oblije dakò
#     - Si gen yon direksyon opoze -> pa voye siyal
# =====================================================
def _vote_auto_chart(closes, ema20):
    if len(closes) < 2 or ema20 is None:
        return None
    price = closes[-1]
    prev_close = closes[-2]
    if price > ema20 and prev_close >= ema20:
        return "CALL"
    if price < ema20 and prev_close <= ema20:
        return "PUT"
    return None


def _vote_levels_plus(candles):
    if len(candles) < 21:
        return None
    recent_20 = candles[-21:-1]
    high_20 = max(c["high"] for c in recent_20)
    low_20 = min(c["low"] for c in recent_20)
    rng = high_20 - low_20
    if rng <= 1e-12:
        return None
    price = candles[-1]["close"]
    if price <= low_20 + (rng * 0.25) and candles[-1]["close"] >= candles[-1]["open"]:
        return "CALL"
    if price >= high_20 - (rng * 0.25) and candles[-1]["close"] <= candles[-1]["open"]:
        return "PUT"
    return None


def _vote_poc_window(candles, lookback_bars):
    if len(candles) < max(lookback_bars + 2, 10):
        return None
    subset = candles[-(lookback_bars + 1):-1]
    high_w = max(c["high"] for c in subset)
    low_w = min(c["low"] for c in subset)
    if high_w - low_w <= 1e-12:
        return None

    # Kalkile Point of Control (POC) apati distribisyon pri nan fenèt la
    bins = 12
    step = (high_w - low_w) / bins
    weights = [0.0] * bins
    for c in subset:
        typical = (c["high"] + c["low"] + c["close"]) / 3.0
        idx = min(bins - 1, max(0, int((typical - low_w) / step)))
        body_or_range = max(abs(c["close"] - c["open"]), (c["high"] - c["low"]) * 0.25, 1e-12)
        weights[idx] += body_or_range

    poc_idx = max(range(bins), key=lambda i: weights[i])
    poc_price = low_w + ((poc_idx + 0.5) * step)
    curr_price = candles[-1]["close"]
    prev_price = candles[-2]["close"]

    if curr_price > poc_price and prev_price >= poc_price * 0.9999:
        return "CALL"
    if curr_price < poc_price and prev_price <= poc_price * 1.0001:
        return "PUT"
    return None


def evaluate_legacy_strategy(candles, symbol=None, next_candle_time=None):
    """
    Egzekite sèlman Auto Chart, Levels+, POC 30, POC 120.
    Egzije omwen 3/4 dakò epi okenn vòt opoze.
    """
    if len(candles) < MIN_CANDLES:
        return None, "legacy_not_enough_candles"

    if symbol is not None and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    window = candles[-130:] if len(candles) >= 130 else candles
    closes = [c["close"] for c in window]
    ema20_series = calc_ema_aligned(closes, 20)
    ema20_val = ema20_series[-1]

    votes = {
        "Auto Chart": _vote_auto_chart(closes, ema20_val),
        "Levels+": _vote_levels_plus(window),
        "POC 30": _vote_poc_window(window, 30),
        "POC 120": _vote_poc_window(window, min(120, len(window) - 2)),
    }

    call_count = sum(1 for v in votes.values() if v == "CALL")
    put_count = sum(1 for v in votes.values() if v == "PUT")

    if call_count >= LEGACY_MIN_AGREEMENT:
        if LEGACY_BLOCK_OPPOSITE and put_count > 0:
            return None, f"legacy_opposite_direction_blocked (CALL={call_count}, PUT={put_count})"
        direction = "CALL"
        agreed = call_count
    elif put_count >= LEGACY_MIN_AGREEMENT:
        if LEGACY_BLOCK_OPPOSITE and call_count > 0:
            return None, f"legacy_opposite_direction_blocked (PUT={put_count}, CALL={call_count})"
        direction = "PUT"
        agreed = put_count
    else:
        return None, f"legacy_no_3of4_agreement (CALL={call_count}, PUT={put_count})"

    votes_summary = ", ".join(f"{k}: {v or 'NONE'}" for k, v in votes.items())
    conf_pct = 92 if agreed == 3 else 96

    return {
        "strategy_key": "LEGACY",
        "strategy_name": "LEGACY (Auto Chart / Levels+ / POC 30 / POC 120)",
        "direction": direction,
        "win_prob": conf_pct,
        "passed_rules": agreed,
        "total_rules": LEGACY_TOTAL_STRATEGIES,
        "votes_summary": votes_summary,
        "ref_quote": closes[-1],
        "candle_time": window[-1]["time"]
    }, f"legacy_valid_{direction.lower()} ({agreed}/{LEGACY_TOTAL_STRATEGIES} | {votes_summary})"


# =====================================================
# 4B. NOUVO ESTRATEJI (Pullback Strik M1 + Blokaj Konsolidasyon)
# =====================================================
def check_pullback_setup(
    candles,
    rsi,
    prev_rsi,
    adx,
    prev_adx,
    ema50,
    confidence=100,
    symbol=None,
    next_candle_time=None,
    ema_series=None
):
    """
    Verifye Tandans Fò (ADX >= 29) + Blokaj Konsolidasyon + Vrè Pullback 3 Bouji + Direksyon RSI + Support/Resistance.
    """
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    if symbol is not None and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    if rsi is None or prev_rsi is None or adx is None or ema50 is None:
        return None, "indicators_unavailable"

    prev_adx_ref = prev_adx if prev_adx is not None else adx

    if adx < ADX_MIN or (adx < prev_adx_ref - ADX_FALL_TOLERANCE):
        return None, f"adx_too_low (adx={adx:.1f})"

    if confidence < MIN_CONFIDENCE:
        return None, f"low_confidence ({confidence}%)"

    window = candles[-100:] if len(candles) >= 100 else candles
    if len(window) < max(SR_LOOKBACK + 2, 5):
        return None, "not_enough_sr_candles"

    prev_5 = window[-7:-2] if len(window) >= 7 else window[-6:-1]
    if len(prev_5) < 5:
        return None, "not_enough_prev_5_candles"

    avg_body_5 = sum(abs(c["close"] - c["open"]) for c in prev_5) / 5.0

    # Blokaj konsolidasyon lè EMA 50 a plat
    if ema_series and len(ema_series) > EMA_FLAT_LOOKBACK:
        past_ema = ema_series[-(EMA_FLAT_LOOKBACK + 1)]
        if past_ema is not None and avg_body_5 > 1e-12:
            ema_slope_move = abs(ema50 - past_ema)
            if ema_slope_move < (avg_body_5 * EMA_FLAT_BODY_MULT):
                return None, "blocked_consolidation_flat_ema"

    recent_20 = window[-(SR_LOOKBACK + 1):-1]
    highest_20 = max(c["high"] for c in recent_20)
    lowest_20 = min(c["low"] for c in recent_20)
    price_range = highest_20 - lowest_20
    if price_range <= 1e-12:
        return None, "flat_range_20"

    resistance_zone = highest_20 - (price_range * SR_MARGIN)
    support_zone = lowest_20 + (price_range * SR_MARGIN)

    c_minus_1 = window[-1]
    c_minus_2 = window[-2]
    c_minus_3 = window[-3]
    c_minus_4 = window[-4]
    price = c_minus_1["close"]

    curr_body = abs(c_minus_1["close"] - c_minus_1["open"])

    if curr_body <= 1e-12 or avg_body_5 <= 1e-12 or curr_body < (avg_body_5 * DOJI_BODY_RATIO):
        return None, f"doji_or_flat_candle (body={curr_body:.6f}, avg5={avg_body_5:.6f})"

    touches_or_crosses_ema = (c_minus_1["low"] <= ema50 <= c_minus_1["high"])
    min_dist_from_ema = avg_body_5 * EMA_TOUCH_BUFFER_RATIO
    if touches_or_crosses_ema or abs(price - ema50) < min_dist_from_ema:
        return None, f"too_close_or_touching_ema50 (price={price:.6f}, ema50={ema50:.6f}, rsi={rsi:.1f})"

    if curr_body > (avg_body_5 * MAX_PULLBACK_BODY_MULT):
        return None, f"oversized_candle (body={curr_body:.6f}, max={avg_body_5 * MAX_PULLBACK_BODY_MULT:.6f})"

    valid_uptrend_pullback = (
        (c_minus_2["close"] < c_minus_2["open"]) and
        (c_minus_3["close"] > c_minus_3["open"]) and
        (c_minus_4["close"] > c_minus_4["open"]) and
        (rsi > prev_rsi)
    )

    valid_downtrend_pullback = (
        (c_minus_2["close"] > c_minus_2["open"]) and
        (c_minus_3["close"] < c_minus_3["open"]) and
        (c_minus_4["close"] < c_minus_4["open"]) and
        (rsi < prev_rsi)
    )

    diag = (
        f"PRICE={price:.6f} EMA50={ema50:.6f} RSI={rsi:.1f} (prev={prev_rsi:.1f}) "
        f"ADX={adx:.1f} SUP={support_zone:.6f} RES={resistance_zone:.6f}"
    )

    if price > ema50 and (CALL_RSI_MIN <= rsi <= CALL_RSI_MAX):
        if price >= resistance_zone:
            return None, f"{diag} blocked_at_resistance"
        if valid_uptrend_pullback:
            conf_pct = calc_confidence_pct(adx, rsi, "CALL")
            if conf_pct < MIN_CONFIDENCE:
                return None, f"{diag} low_confidence ({conf_pct}%)"
            return {
                "strategy_key": "PULLBACK",
                "strategy_name": "PULLBACK STRIK M1",
                "direction": "CALL",
                "ema50": ema50,
                "rsi": rsi,
                "prev_rsi": prev_rsi,
                "adx": adx,
                "support_zone": support_zone,
                "resistance_zone": resistance_zone,
                "win_prob": conf_pct,
                "passed_rules": 6,
                "total_rules": 6,
                "ref_quote": price,
                "candle_time": c_minus_1["time"]
            }, f"{diag} valid_pullback_call (conf={conf_pct}%)"

    if price < ema50 and (PUT_RSI_MIN <= rsi <= PUT_RSI_MAX):
        if price <= support_zone:
            return None, f"{diag} blocked_at_support"
        if valid_downtrend_pullback:
            conf_pct = calc_confidence_pct(adx, rsi, "PUT")
            if conf_pct < MIN_CONFIDENCE:
                return None, f"{diag} low_confidence ({conf_pct}%)"
            return {
                "strategy_key": "PULLBACK",
                "strategy_name": "PULLBACK STRIK M1",
                "direction": "PUT",
                "ema50": ema50,
                "rsi": rsi,
                "prev_rsi": prev_rsi,
                "adx": adx,
                "support_zone": support_zone,
                "resistance_zone": resistance_zone,
                "win_prob": conf_pct,
                "passed_rules": 6,
                "total_rules": 6,
                "ref_quote": price,
                "candle_time": c_minus_1["time"]
            }, f"{diag} valid_pullback_put (conf={conf_pct}%)"

    return None, f"{diag} no_pullback_setup"


def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    window = candles[-100:] if len(candles) >= 100 else candles
    closes = [c["close"] for c in window]
    ema_vals = calc_ema_aligned(closes, EMA_PERIOD)
    rsi_vals = calc_rsi_aligned(closes, RSI_PERIOD)
    adx_series = calc_adx_series(window, ADX_PERIOD)

    rsi_val = rsi_vals[-1]
    prev_rsi_val = rsi_vals[-2] if len(rsi_vals) >= 2 else None
    adx_val = adx_series[-1]
    prev_adx_val = adx_series[-2] if len(adx_series) >= 2 else None
    ema50_val = ema_vals[-1]

    est_conf = 100
    if adx_val is not None and rsi_val is not None:
        est_conf = max(
            calc_confidence_pct(adx_val, rsi_val, "CALL"),
            calc_confidence_pct(adx_val, rsi_val, "PUT")
        )

    return check_pullback_setup(
        window,
        rsi=rsi_val,
        prev_rsi=prev_rsi_val,
        adx=adx_val,
        prev_adx=prev_adx_val,
        ema50=ema50_val,
        confidence=est_conf,
        symbol=symbol,
        next_candle_time=next_candle_time,
        ema_series=ema_vals
    )


def evaluate_strategy_by_key(strategy_key, candles, symbol=None, next_candle_time=None):
    if strategy_key == "LEGACY":
        return evaluate_legacy_strategy(candles, symbol=symbol, next_candle_time=next_candle_time)
    return evaluate_candles_pullback(candles, symbol=symbol, next_candle_time=next_candle_time)


def build_live_window(symbol, histories, current_bar):
    hist = histories.get(symbol, [])
    if len(hist) < 1 or current_bar is None:
        return []
    live_bar = {
        "time": current_bar["time"],
        "open": current_bar["open"],
        "high": current_bar["high"],
        "low": current_bar["low"],
        "close": current_bar["close"]
    }
    clean_hist = [c for c in hist if c["time"] < current_bar["time"]]
    return clean_hist[-(CANDLE_LIMIT - 1):] + [live_bar]


def score_setup_quality(candles):
    if not candles or len(candles) < MIN_CANDLES:
        return 0.0

    score = 20.0
    if ACTIVE_STRATEGY_MODE in ("BOTH", "PULLBACK"):
        sig_pb, _ = evaluate_candles_pullback(candles)
        if sig_pb is not None:
            score += 60.0

    if ACTIVE_STRATEGY_MODE in ("BOTH", "LEGACY"):
        sig_leg, _ = evaluate_legacy_strategy(candles)
        if sig_leg is not None:
            score += 55.0

    window = candles[-80:] if len(candles) >= 80 else candles
    adx_series = calc_adx_series(window, ADX_PERIOD)
    adx_val = adx_series[-1]
    if adx_val is not None and adx_val >= ADX_MIN:
        score += min(20.0, adx_val - ADX_MIN + 5.0)

    return round(score, 2)


# =====================================================
# DATA & STREAMING OTCHARTS
# =====================================================
def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible = []
    seen = set()

    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen:
            continue
        if not is_clean_pair(symbol):
            continue
        if item.get("open") is False:
            continue
        try:
            payout = float(item.get("payout", 0.0))
        except (TypeError, ValueError):
            payout = 0.0
        if payout < MIN_PAYOUT:
            continue
        seen.add(symbol)
        eligible.append({"symbol": symbol, "payout": payout})

    eligible.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return eligible


def get_candles(symbol):
    data = api_get(
        "/v1/candles",
        params={"venue": VENUE, "symbol": symbol, "tf": TIMEFRAME, "limit": CANDLE_LIMIT}
    )
    candles = data.get("candles", [])
    parsed = []
    for c in candles:
        try:
            parsed.append({
                "time": normalize_ts(c["time"]),
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"])
            })
        except (KeyError, TypeError, ValueError):
            continue
    parsed.sort(key=lambda x: x["time"])
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


def download_all_histories(eligible):
    histories, ranked = {}, []
    log(f"Scanning {len(eligible)} clean OTC pairs (>= {MIN_PAYOUT:.0f}%)...")

    def fetch_and_score(item):
        candles = get_candles(item["symbol"])
        setup_score = score_setup_quality(candles) if candles else 0.0
        enriched = dict(item)
        enriched["setup_score"] = setup_score
        return enriched, candles

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(fetch_and_score, item): item for item in eligible}
        for future in as_completed(futures):
            try:
                enriched, candles = future.result()
                if candles:
                    histories[enriched["symbol"]] = candles
                    ranked.append(enriched)
            except Exception:
                pass

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return histories, ranked


def refresh_ranked_pairs(eligible, histories):
    ranked = []
    for item in eligible:
        sym = item["symbol"]
        candles = histories.get(sym) or get_candles(sym)
        if candles:
            histories[sym] = candles
            enriched = dict(item)
            enriched["setup_score"] = score_setup_quality(candles)
            ranked.append(enriched)
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked if ranked else None


def finalize_pending_trade(pending, last_prices):
    sym = pending["symbol"]
    entry_price = pending["entry_price"]
    exit_price = pending["last_price"] if pending["last_price"] is not None else last_prices.get(sym)
    strat_label = pending.get("strategy_key", "")

    if entry_price is not None and exit_price is not None:
        is_win = (
            (pending["direction"] == "CALL" and exit_price > entry_price) or
            (pending["direction"] == "PUT" and exit_price < entry_price)
        )
        handle_otcharts_60s_result(
            sym,
            pending["payout"],
            is_win,
            entry_price,
            exit_price,
            send_telegram_fn,
            strategy_label=strat_label
        )
        log(f"{sym} [{strat_label}]: OTCharts 60s check -> {'WIN' if is_win else 'LOSS'}. Stopping bot.")
    else:
        log(f"{sym} [{strat_label}]: Missing entry/exit tick. Stopping bot.")


def _enabled_strategy_keys():
    if ACTIVE_STRATEGY_MODE == "LEGACY":
        return ["LEGACY"]
    if ACTIVE_STRATEGY_MODE == "PULLBACK":
        return ["PULLBACK"]
    return ["LEGACY", "PULLBACK"]


def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [item["symbol"] for item in monitored]
    payout_map = {item["symbol"]: item["payout"] for item in monitored}
    enabled_strategies = _enabled_strategy_keys()
    params = {"venue": VENUE, "symbol": ",".join(symbols)}

    log(f"Scanning {len(symbols)} pairs ({', '.join(symbols)}) | Strategies: {', '.join(enabled_strategies)}...")
    response = api_get("/v1/stream", params=params, stream=True)

    connected_symbols = set()
    last_prices = {}
    signals_sent = 0
    locked_order = None
    staged_setups = {}
    active_trade = None
    event_name = ""

    def emit_final_signal(sym, bar_time, quote_price, sec_left, signal_data):
        nonlocal signals_sent, active_trade, locked_order
        payout = payout_map.get(sym, MIN_PAYOUT)
        entry_ts = compute_utc5_entry_timestamp(bar_time)
        entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        strat_key = signal_data.get("strategy_key", "PULLBACK")

        allowed, reason = can_send_signal(sym, entry_ts)
        if not allowed:
            log(f"{sym} [{strat_key}]: Signal blocked ({reason}) for {entry_time_str}.")
            return False

        if locked_order is None or not locked_order.get("pre_alert_sent"):
            detail = f"RSI: {signal_data['rsi']:.1f}" if "rsi" in signal_data else f"{signal_data['passed_rules']}/{signal_data['total_rules']}"
            send_pre_signal_pair_alert(
                sym,
                payout,
                entry_time_str,
                max(1, int(round(sec_left))),
                signal_data["direction"],
                strat_key,
                detail_str=detail
            )
            time.sleep(0.3)

        msg = format_signal_message(
            sym,
            payout,
            entry_time_str,
            signal_data,
            entry_quote=quote_price
        )
        if send_telegram_fn(msg):
            should_rescan_pairs(has_recent_signal=True)
            signals_sent += 1
            active_trade = {
                "symbol": sym,
                "payout": payout,
                "direction": signal_data["direction"],
                "strategy_key": strat_key,
                "entry_time": entry_ts,
                "expiry_time": entry_ts + EXPIRATION,
                "entry_price": None,
                "last_price": quote_price
            }
            locked_order = None
            log(
                f"{sym} [{strat_key}]: SENT FINAL SIGNAL {signal_data['direction']} "
                f"-> Next Candle {entry_time_str}"
            )
            return True
        return False

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()

            if active_trade is not None:
                if active_trade["entry_price"] is None and now >= active_trade["entry_time"] + 2.0 and active_trade["last_price"] is not None:
                    active_trade["entry_price"] = active_trade["last_price"]
                if now >= active_trade["expiry_time"] + 2.0:
                    finalize_pending_trade(active_trade, last_prices)
                    return "stop"

            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"

            if active_trade is None and locked_order is None and should_rescan_pairs(has_recent_signal=False):
                log("Rescanning pairs after 180s...")
                return "rescan"

            if active_trade is None and locked_order is None and now >= deadline:
                log("Scan window ended with no signal.")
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

            if active_trade is not None:
                if symbol == active_trade["symbol"]:
                    active_trade["last_price"] = price
                    if active_trade["entry_price"] is None and feed_time >= active_trade["entry_time"]:
                        active_trade["entry_price"] = price
                        log(f"{symbol}: Entry price -> {format_price(price)}")

                if feed_time >= active_trade["expiry_time"] or now >= active_trade["expiry_time"] + 2.0:
                    finalize_pending_trade(active_trade, last_prices)
                    return "stop"
                continue

            if signals_sent >= MAX_SIGNALS_PER_RUN:
                return "stop"

            bucket = (feed_time // TIMEFRAME) * TIMEFRAME

            if symbol not in current_bars:
                hist = histories.get(symbol, [])
                matching = [c for c in hist if c["time"] == bucket]
                histories[symbol] = [c for c in hist if c["time"] < bucket]
                if matching:
                    base_bar = matching[-1]
                    current_bars[symbol] = {
                        "time": bucket,
                        "open": base_bar["open"],
                        "high": max(base_bar["high"], price),
                        "low": min(base_bar["low"], price),
                        "close": price
                    }
                else:
                    current_bars[symbol] = {
                        "time": bucket, "open": price, "high": price, "low": price, "close": price
                    }
                continue

            current = current_bars[symbol]

            if bucket > current["time"]:
                clean_bar = {
                    "time": current["time"],
                    "open": current["open"],
                    "high": current["high"],
                    "low": current["low"],
                    "close": current["close"]
                }
                histories.setdefault(symbol, []).append(clean_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]

                if (
                    locked_order is not None
                    and locked_order["symbol"] == symbol
                    and locked_order["bar_time"] == clean_bar["time"]
                ):
                    closed_window = histories[symbol][-CANDLE_LIMIT:]
                    next_candle_ts = compute_utc5_entry_timestamp(clean_bar["time"])
                    strat_key = locked_order["strategy_key"]
                    sig_closed, diag_closed = evaluate_strategy_by_key(
                        strat_key,
                        closed_window,
                        symbol=symbol,
                        next_candle_time=next_candle_ts
                    )
                    if sig_closed:
                        if emit_final_signal(symbol, clean_bar["time"], clean_bar["close"], 1, sig_closed):
                            active_trade["entry_price"] = price
                    else:
                        log(f"{symbol} [{strat_key}]: Cancelled at bar close ({diag_closed}).")
                        send_cancelled_pair_alert(symbol, locked_order["direction"], strat_key)
                        locked_order = None

                current_bars[symbol] = {
                    "time": bucket, "open": price, "high": price, "low": price, "close": price
                }
                current = current_bars[symbol]
                if active_trade is not None:
                    continue
            else:
                current["high"] = max(current["high"], price)
                current["low"] = min(current["low"], price)
                current["close"] = price

            seconds_left_in_bar = (current["time"] + TIMEFRAME) - feed_time

            # ETAP 1: Voye PREPARE sèlman nan dènye 6s–20s bouji a (chak estrateji evalye separeman)
            if locked_order is None and PRE_ALERT_MIN <= seconds_left_in_bar <= PRE_ALERT_MAX:
                stage_key = (symbol, current["time"])
                last_eval_ts = staged_setups.get(stage_key, 0)
                if now - last_eval_ts >= 2.0:
                    staged_setups[stage_key] = now
                    window = build_live_window(symbol, histories, current)
                    if len(window) >= MIN_CANDLES:
                        entry_ts = compute_utc5_entry_timestamp(current["time"])
                        for strat_key in enabled_strategies:
                            signal_data, diag = evaluate_strategy_by_key(
                                strat_key,
                                window,
                                symbol=symbol,
                                next_candle_time=entry_ts
                            )
                            log(f"{symbol} [{strat_key}] ({int(max(1, seconds_left_in_bar))}s): {diag}")
                            if signal_data:
                                entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
                                sec_left = max(1, int(round(seconds_left_in_bar)))
                                payout = payout_map.get(symbol, MIN_PAYOUT)
                                locked_order = {
                                    "symbol": symbol,
                                    "payout": payout,
                                    "bar_time": current["time"],
                                    "strategy_key": strat_key,
                                    "direction": signal_data["direction"],
                                    "win_prob": signal_data["win_prob"],
                                    "entry_ts": entry_ts,
                                    "entry_time_str": entry_time_str,
                                    "pre_alert_sent": False
                                }
                                detail = f"RSI: {signal_data['rsi']:.1f}" if "rsi" in signal_data else f"{signal_data['passed_rules']}/{signal_data['total_rules']}"
                                if send_pre_signal_pair_alert(
                                    symbol,
                                    payout,
                                    entry_time_str,
                                    sec_left,
                                    signal_data["direction"],
                                    strat_key,
                                    detail_str=detail
                                ):
                                    locked_order["pre_alert_sent"] = True
                                log(f"{symbol} [{strat_key}]: LOCKED ({signal_data['direction']}) at {sec_left}s left -> {diag}")
                                break

            if locked_order is not None and symbol != locked_order["symbol"]:
                continue

            # ETAP 2: Konfimasyon final nan dènye 0s–3s anvan bouji a fèmen
            if CONFIRM_WINDOW_MIN <= seconds_left_in_bar <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                window = build_live_window(symbol, histories, current)
                if len(window) >= MIN_CANDLES:
                    entry_ts = compute_utc5_entry_timestamp(current["time"])
                    strat_key = locked_order["strategy_key"] if locked_order is not None else enabled_strategies[0]
                    signal_data, diag = evaluate_strategy_by_key(
                        strat_key,
                        window,
                        symbol=symbol,
                        next_candle_time=entry_ts
                    )
                    if signal_data:
                        current["final_verified"] = True
                        emit_final_signal(symbol, current["time"], price, seconds_left_in_bar, signal_data)
                    elif seconds_left_in_bar <= 1.0:
                        current["final_verified"] = True
                        if locked_order is not None and locked_order["symbol"] == symbol:
                            log(f"{symbol} [{strat_key}]: Cancelled at final check ({diag}).")
                            send_cancelled_pair_alert(symbol, locked_order["direction"], strat_key)
                            locked_order = None

    finally:
        response.close()

    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


def fetch_eligible_with_retry(deadline):
    while True:
        try:
            return get_eligible_symbols()
        except Exception as e:
            remaining = deadline - datetime.now(USER_TZ).timestamp()
            if remaining <= 3.0:
                raise
            wait_sec = min(4.0, max(1.0, remaining - 1.0))
            log(f"Symbols fetch failed ({e}). Retrying in {wait_sec:.1f}s...")
            time.sleep(wait_sec)


def main():
    log(f"{VERSION} starting (Mode: {ACTIVE_STRATEGY_MODE})...")
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Credentials missing!")
        sys.exit(1)

    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS

    try:
        eligible = fetch_eligible_with_retry(deadline)
    except Exception as e:
        log(f"Unable to load eligible symbols: {e}")
        sys.exit(0)

    if not eligible:
        log(f"No clean pairs >= {MIN_PAYOUT:.0f}% open right now.")
        sys.exit(0)

    histories, ranked = download_all_histories(eligible)
    if not ranked:
        log("No candle history available.")
        sys.exit(0)

    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    top_pairs = ranked[:active_limit]
    log("Scanning pairs: " + ", ".join(f"{x['symbol']}(score={x['setup_score']})" for x in top_pairs))

    current_bars = {}

    reconnects = 0
    while datetime.now(USER_TZ).timestamp() < deadline:
        stream_subset = ranked[:active_limit]
        try:
            status = run_live_stream(stream_subset, histories, current_bars, deadline)
            if status in ("done", "stop"):
                log(f"{VERSION} finished.")
                sys.stdout.flush()
                os._exit(0)
            if status == "rescan":
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    current_bars.clear()
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    top_pairs = ranked[:active_limit]
                    log("Rescanned pairs: " + ", ".join(f"{x['symbol']}(score={x['setup_score']})" for x in top_pairs))
                continue
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            rem = deadline - datetime.now(USER_TZ).timestamp()
            wait_sec = min(7.0, max(2.0, rem))
            log(f"Reconnecting in {wait_sec:.1f}s...")
            time.sleep(wait_sec)
        except StreamBadRequestError as e:
            log(f"Stream error: {e}")
            if active_limit > 1:
                active_limit -= 1
                time.sleep(1.5)
                continue
            break
        except StreamRateLimitError as e:
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            rem = deadline - datetime.now(USER_TZ).timestamp()
            wait_sec = min(e.retry_after, max(0.0, rem))
            if wait_sec <= 2:
                break
            log(f"Rate limit. Waiting {wait_sec:.1f}s...")
            time.sleep(wait_sec)
        except Exception as e:
            log(f"Stream error: {e}")
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            rem = deadline - datetime.now(USER_TZ).timestamp()
            wait_sec = min(7.0, max(2.0, rem))
            if wait_sec <= 1:
                break
            time.sleep(wait_sec)

    log(f"{VERSION} finished.")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
