import os
import sys
import json
import math
import time
import logging
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# =====================================================
# 1. PARAMÈT JENERAL - ROMARIO PRO (BALANCED M1 60s, >=92% PAYOUT, UTC-5)
# =====================================================
VERSION = "ROMARIO PRO"

BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60            # Graf 1 minit (M1)
EXPIRATION = 60           # Ekspirasyon 60 segonn (1 minit)
MIN_PAYOUT = 92.0         # Sèlman mache ki gen 92%+ payout sou OTC
PRE_ALERT_MAX = 25.0      # Voye PREPARE sèlman nan dènye 6s–25s bouji a
PRE_ALERT_MIN = 6.0
CONFIRM_WINDOW_MAX = 3.0  # Verifikasyon final nan dènye 0s–3s anvan fèmti bouji a
CONFIRM_WINDOW_MIN = 0.0
MAX_SIGNALS_PER_RUN = 1   # Kanpe otomatikman aprè 1 sèl siyal
MAX_WAIT_SECONDS = 300    # Chèche yon opòtinite nan 5 minit max
MAX_STREAM_PAIRS = 5      # Siveye pè yo sou /v1/stream

MIN_CONFIDENCE = 80.0     # Konfyans teknik minimòm (>= 80%)
MIN_REAL_WIN_RATE = 60.0  # Pousantaj win reyèl minimòm sou istwa bouji pè a
MIN_BACKTEST_TRADES = 4   # Omwen 4 siyal istorik pou valide win rate la
MIN_ADX = 20.0            # Filtè fòs tandans balanse pou l ka jwenn siyal
MAX_CONSECUTIVE_CANDLES = 3  # Evite antre apre 4+ bouji menm koulè (fatig / rebondisman)

# Paramèt Advanced Trendline Strategy
TRENDLINE_LOOKBACK = 45
TRENDLINE_SWING_ORDER = 2
TRENDLINE_TOUCH_TOLERANCE = 0.0018   # ~0.18% distans ak liy tandans lan
TRENDLINE_BREAK_THRESHOLD = 0.0008   # ~0.08% kasaj klè sou liy tandans lan

CANDLE_LIMIT = 150
MIN_CANDLES = 55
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
            "User-Agent": "RomarioProM1/6.6-TL",
            "Accept": "application/json"
        })
    return _thread_local.session


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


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
# 2. MESAJ TELEGRAM KOUT EPI KLÈ
# =====================================================
def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left):
    msg = (
        f"⚡ PREPARE: {symbol} ({payout:.0f}%)\n"
        f"⏳ Siyal final nan ~{sec_left}s ({entry_time_str} UTC-5)"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    msg = f"❌ ANILE: {symbol} ({direction}) — Pa konfime nan dènye segonn"
    return send_telegram_fn(msg)


def format_signal_message(pair, payout, entry_time_str, sec_left, signal_data, real_wr_info, entry_quote=None):
    emoji = "🟢" if signal_data["direction"] == "CALL" else "🔴"
    quote_str = format_price(entry_quote) if entry_quote is not None else format_price(signal_data["ref_quote"])

    wins, total, real_wr = real_wr_info
    if total >= MIN_BACKTEST_TRADES:
        wr_text = f"Win Reyèl: {real_wr:.0f}% ({wins}/{total})"
    else:
        wr_text = f"Konfyans: {signal_data['win_prob']}%"

    tl_tag = signal_data.get("tl_mode", "TL:NONE")
    return (
        f"{emoji} {signal_data['direction']} | {pair} ({payout:.0f}%)\n"
        f"🎯 Kot: {quote_str} | ⏭️ {entry_time_str} (60s)\n"
        f"📊 {wr_text} | {tl_tag} | {sec_left}s anvan fèmti"
    )


def handle_otcharts_60s_result(pair, payout, is_win, entry_quote, exit_quote, send_fn):
    if is_win:
        msg = f"✅ WIN | {pair} (+{payout:.0f}%) | {format_price(entry_quote)} → {format_price(exit_quote)}"
    else:
        msg = f"❌ LOSS | {pair} | {format_price(entry_quote)} → {format_price(exit_quote)}"
    send_fn(msg)


# =====================================================
# 3. KALKIL ENDIKATÈ YO + ADVANCED TRENDLINE STRATEGY
# =====================================================
def calc_ema_aligned(values, period):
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


def calc_rsi_aligned(closes, period=14):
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


def calc_macd_aligned(closes, fast=12, slow=26, signal=9):
    n = len(closes)
    macd_line = [None] * n
    signal_line = [None] * n
    hist_line = [None] * n

    ema_fast = calc_ema_aligned(closes, fast)
    ema_slow = calc_ema_aligned(closes, slow)

    valid_indices = []
    valid_macd_vals = []
    for i in range(n):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            val = ema_fast[i] - ema_slow[i]
            macd_line[i] = val
            valid_indices.append(i)
            valid_macd_vals.append(val)

    if len(valid_macd_vals) >= signal:
        sig_aligned = calc_ema_aligned(valid_macd_vals, signal)
        for idx_pos, candle_idx in enumerate(valid_indices):
            s_val = sig_aligned[idx_pos]
            if s_val is not None:
                signal_line[candle_idx] = s_val
                hist_line[candle_idx] = macd_line[candle_idx] - s_val

    return macd_line, signal_line, hist_line


def calc_bollinger_aligned(closes, period=20, mult=2.0):
    n = len(closes)
    upper = [None] * n
    middle = [None] * n
    lower = [None] * n

    for i in range(period - 1, n):
        window = closes[i - period + 1:i + 1]
        mean = sum(window) / period
        variance = sum((x - mean) ** 2 for x in window) / period
        std = math.sqrt(max(variance, 0.0))
        middle[i] = mean
        upper[i] = mean + mult * std
        lower[i] = mean - mult * std

    return upper, middle, lower


def calc_stochastic_aligned(candles, k_period=14, d_period=3, smooth_k=3):
    n = len(candles)
    raw_k = [None] * n
    k_line = [None] * n
    d_line = [None] * n

    for i in range(k_period - 1, n):
        sub = candles[i - k_period + 1:i + 1]
        highest_h = max(c["high"] for c in sub)
        lowest_l = min(c["low"] for c in sub)
        denom = highest_h - lowest_l
        if denom <= 1e-12:
            raw_k[i] = 50.0
        else:
            raw_k[i] = ((candles[i]["close"] - lowest_l) / denom) * 100.0

    valid_k_idx = [i for i in range(n) if raw_k[i] is not None]
    valid_k_vals = [raw_k[i] for i in valid_k_idx]

    if len(valid_k_vals) >= smooth_k:
        for pos in range(smooth_k - 1, len(valid_k_vals)):
            c_idx = valid_k_idx[pos]
            k_line[c_idx] = sum(valid_k_vals[pos - smooth_k + 1:pos + 1]) / smooth_k

    valid_s_idx = [i for i in range(n) if k_line[i] is not None]
    valid_s_vals = [k_line[i] for i in valid_s_idx]

    if len(valid_s_vals) >= d_period:
        for pos in range(d_period - 1, len(valid_s_vals)):
            c_idx = valid_s_idx[pos]
            d_line[c_idx] = sum(valid_s_vals[pos - d_period + 1:pos + 1]) / d_period

    return k_line, d_line


def calc_adx_aligned(candles, period=14):
    n = len(candles)
    adx_out = [None] * n
    plus_di_out = [None] * n
    minus_di_out = [None] * n
    if n <= period * 2:
        return adx_out, plus_di_out, minus_di_out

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

    def calc_di_dx(tr_v, p_v, m_v):
        if tr_v <= 1e-12:
            return 0.0, 0.0, 0.0
        p_di = 100.0 * (p_v / tr_v)
        m_di = 100.0 * (m_v / tr_v)
        di_sum = p_di + m_di
        dx = 0.0 if di_sum <= 1e-12 else (100.0 * abs(p_di - m_di) / di_sum)
        return p_di, m_di, dx

    p_di0, m_di0, dx0 = calc_di_dx(sm_tr, sm_plus, sm_minus)
    dx_vals.append(dx0)
    dx_indices.append(period)
    plus_di_out[period] = p_di0
    minus_di_out[period] = m_di0

    for i in range(period, len(tr_list)):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_plus = sm_plus - (sm_plus / period) + plus_dm_list[i]
        sm_minus = sm_minus - (sm_minus / period) + minus_dm_list[i]
        p_di, m_di, dx = calc_di_dx(sm_tr, sm_plus, sm_minus)
        dx_vals.append(dx)
        dx_indices.append(i + 1)
        plus_di_out[i + 1] = p_di
        minus_di_out[i + 1] = m_di

    if len(dx_vals) >= period:
        adx_val = sum(dx_vals[:period]) / period
        adx_out[dx_indices[period - 1]] = adx_val
        for pos in range(period, len(dx_vals)):
            adx_val = ((adx_val * (period - 1)) + dx_vals[pos]) / period
            adx_out[dx_indices[pos]] = adx_val

    return adx_out, plus_di_out, minus_di_out


def _find_swing_pivots(sub_candles, order=2, kind="low"):
    """
    Jwenn pwen pivot lokal (swing lows oswa swing highs) sou bouji ki deja etabli yo.
    """
    pivots = []
    n = len(sub_candles)
    if n < order * 2 + 1:
        return pivots

    for i in range(order, n - order):
        val = sub_candles[i]["low"] if kind == "low" else sub_candles[i]["high"]
        is_pivot = True
        for j in range(i - order, i + order + 1):
            if j == i:
                continue
            other = sub_candles[j]["low"] if kind == "low" else sub_candles[j]["high"]
            if kind == "low" and other <= val:
                is_pivot = False
                break
            if kind == "high" and other >= val:
                is_pivot = False
                break
        if is_pivot:
            pivots.append((i, val))
    return pivots


def calc_trendline_signal(candles):
    """
    Advanced Trendline Strategy:
    - Trase liy sipò òs (2+ swing lows k ap monte) -> chèche Bounce CALL oswa Break PUT.
    - Trase liy rezistans bès (2+ swing highs k ap desann) -> chèche Bounce PUT oswa Break CALL.
    - Verifye tou si gen yon liy trendline ki opoze dirèkteman ak antre a.
    """
    result = {
        "call_boost": 0,
        "put_boost": 0,
        "block_call": False,
        "block_put": False,
        "mode": "TL:NONE",
        "detail": "none"
    }

    if len(candles) < TRENDLINE_LOOKBACK + 2:
        return result

    # Itilize bouji anvan bouji k ap fòme a pou pa gen repainting sou pivot yo
    history = candles[-TRENDLINE_LOOKBACK - 1:-1]
    curr = candles[-1]
    price = curr["close"]
    body = abs(curr["close"] - curr["open"])
    bullish = curr["close"] > curr["open"]
    bearish = curr["close"] < curr["open"]
    lower_wick = min(curr["open"], curr["close"]) - curr["low"]
    upper_wick = curr["high"] - max(curr["open"], curr["close"])

    n_hist = len(history)
    curr_idx = n_hist  # pozisyon pwojeksyon pou bouji aktyèl la

    # 1. Trendline Sipò Òs (Ascending Support Trendline)
    swing_lows = _find_swing_pivots(history, order=TRENDLINE_SWING_ORDER, kind="low")
    if len(swing_lows) >= 2:
        (i1, p1), (i2, p2) = swing_lows[-2], swing_lows[-1]
        if i2 > i1 and p2 > p1 and (curr_idx - i2) <= 22:
            slope = (p2 - p1) / float(i2 - i1)
            tl_val = p2 + slope * (curr_idx - i2)
            if tl_val > 1e-12:
                rel_diff = (price - tl_val) / tl_val
                low_diff = (curr["low"] - tl_val) / tl_val

                # Rebondisman pwòp sou trendline òs -> CALL
                if low_diff <= TRENDLINE_TOUCH_TOLERANCE and -0.0005 <= rel_diff <= TRENDLINE_TOUCH_TOLERANCE * 1.5:
                    if bullish and (lower_wick >= body * 0.35 or price >= tl_val):
                        result["call_boost"] += 2
                        result["mode"] = "TL:BOUNCE_UP"
                        result["detail"] = f"asc_tl_bounce@{format_price(tl_val)}"

                # Kasaj klè anba trendline òs -> PUT
                elif rel_diff < -TRENDLINE_BREAK_THRESHOLD and bearish and body > 0:
                    result["put_boost"] += 2
                    result["mode"] = "TL:BREAK_DOWN"
                    result["detail"] = f"asc_tl_break@{format_price(tl_val)}"

    # 2. Trendline Rezistans Bès (Descending Resistance Trendline)
    swing_highs = _find_swing_pivots(history, order=TRENDLINE_SWING_ORDER, kind="high")
    if len(swing_highs) >= 2:
        (h1, v1), (h2, v2) = swing_highs[-2], swing_highs[-1]
        if h2 > h1 and v2 < v1 and (curr_idx - h2) <= 22:
            slope_d = (v2 - v1) / float(h2 - h1)
            tl_down_val = v2 + slope_d * (curr_idx - h2)
            if tl_down_val > 1e-12:
                rel_diff_d = (price - tl_down_val) / tl_down_val
                high_diff_d = (curr["high"] - tl_down_val) / tl_down_val

                # Rebondisman pwòp sou trendline bès -> PUT
                if high_diff_d >= -TRENDLINE_TOUCH_TOLERANCE and -TRENDLINE_TOUCH_TOLERANCE * 1.5 <= rel_diff_d <= 0.0005:
                    if bearish and (upper_wick >= body * 0.35 or price <= tl_down_val):
                        result["put_boost"] += 2
                        result["mode"] = "TL:BOUNCE_DN"
                        result["detail"] = f"desc_tl_bounce@{format_price(tl_down_val)}"

                # Kasaj klè anwo trendline bès -> CALL
                elif rel_diff_d > TRENDLINE_BREAK_THRESHOLD and bullish and body > 0:
                    result["call_boost"] += 2
                    result["mode"] = "TL:BREAK_UP"
                    result["detail"] = f"desc_tl_break@{format_price(tl_down_val)}"

                # Bloke CALL si pri a ap frape dirèkteman anba trendline bès san l pa kase l
                if -0.0006 <= rel_diff_d <= TRENDLINE_BREAK_THRESHOLD and not (bullish and rel_diff_d > TRENDLINE_BREAK_THRESHOLD):
                    result["block_call"] = True

    # Verifye si gen yon trendline sipò òs ki bloke PUT jis anba pri a
    if len(swing_lows) >= 2:
        (i1, p1), (i2, p2) = swing_lows[-2], swing_lows[-1]
        if i2 > i1 and p2 > p1 and (curr_idx - i2) <= 22:
            slope = (p2 - p1) / float(i2 - i1)
            tl_val = p2 + slope * (curr_idx - i2)
            if tl_val > 1e-12:
                rel_diff = (price - tl_val) / tl_val
                if -TRENDLINE_BREAK_THRESHOLD <= rel_diff <= 0.0006 and not (bearish and rel_diff < -TRENDLINE_BREAK_THRESHOLD):
                    result["block_put"] = True

    return result


# =====================================================
# 4. EVALYASYON 6 ENDIKATÈ + TRENDLINE (BALANSE POU L JWE PWÒP EPI VOYE SIYAL)
# =====================================================
def is_choppy_market(candles, lookback=6):
    if len(candles) < lookback + 1:
        return False
    dirs = []
    for c in candles[-lookback - 1:-1]:
        if c["close"] > c["open"]:
            dirs.append(1)
        elif c["close"] < c["open"]:
            dirs.append(-1)
    if len(dirs) < 4:
        return False
    flips = sum(1 for i in range(1, len(dirs)) if dirs[i] != dirs[i - 1])
    return flips >= 4


def count_consecutive_color(candles, is_green):
    count = 0
    for c in reversed(candles):
        if is_green and c["close"] > c["open"]:
            count += 1
        elif not is_green and c["close"] < c["open"]:
            count += 1
        else:
            break
    return count


def evaluate_six_indicators(candles):
    if len(candles) < MIN_CANDLES:
        return None, "not enough candles"

    window = candles[-80:] if len(candles) >= 80 else candles
    closes = [c["close"] for c in window]
    bar = window[-1]
    price = bar["close"]

    ema5 = calc_ema_aligned(closes, 5)
    ema9 = calc_ema_aligned(closes, 9)
    ema21 = calc_ema_aligned(closes, 21)
    rsi14 = calc_rsi_aligned(closes, 14)
    macd_line, signal_line, hist_line = calc_macd_aligned(closes, 12, 26, 9)
    bb_upper, bb_mid, bb_lower = calc_bollinger_aligned(closes, 20, 2.0)
    stoch_k, stoch_d = calc_stochastic_aligned(window, 14, 3, 3)
    adx14, plus_di, minus_di = calc_adx_aligned(window, 14)
    tl_info = calc_trendline_signal(candles)

    if any(
        x is None for x in (
            ema5[-1], ema9[-1], ema21[-1], rsi14[-1],
            macd_line[-1], signal_line[-1], hist_line[-1],
            bb_upper[-1], bb_mid[-1], bb_lower[-1],
            stoch_k[-1], stoch_d[-1],
            adx14[-1], plus_di[-1], minus_di[-1]
        )
    ):
        return None, "indicators unavailable"

    body = abs(bar["close"] - bar["open"])
    recent_bodies = [abs(c["close"] - c["open"]) for c in window[-11:-1]]
    avg_body = (sum(recent_bodies) / len(recent_bodies)) if recent_bodies else 0.0
    if body <= 1e-12 or (avg_body > 0 and body < avg_body * 0.20):
        return None, "doji_or_weak_candle"
    if avg_body > 0 and body > avg_body * 2.5:
        return None, "exhaustion_spike_candle"
    if is_choppy_market(window):
        return None, "choppy_market"

    recent_high = max(c["high"] for c in window[-20:-1])
    recent_low = min(c["low"] for c in window[-20:-1])
    range_span = max(recent_high - recent_low, 1e-12)
    room_up = (recent_high - price) / range_span
    room_down = (price - recent_low) / range_span

    upper_wick = bar["high"] - max(bar["open"], bar["close"])
    lower_wick = min(bar["open"], bar["close"]) - bar["low"]
    live_bullish = bar["close"] > bar["open"]
    live_bearish = bar["close"] < bar["open"]

    consec_green = count_consecutive_color(window, True)
    consec_red = count_consecutive_color(window, False)

    score_call = tl_info["call_boost"]
    score_put = tl_info["put_boost"]

    # 1. EMA 9 / 21 + Pri sou bon bò EMA 9 (2 pwen)
    if ema9[-1] > ema21[-1] and price > ema9[-1]:
        score_call += 2
        ema_state = "Haussier"
    elif ema9[-1] < ema21[-1] and price < ema9[-1]:
        score_put += 2
        ema_state = "Baissier"
    else:
        ema_state = "Neutre"

    # 2. MACD (12, 26, 9) (2 pwen)
    if macd_line[-1] > signal_line[-1] and hist_line[-1] > 0:
        score_call += 2
        macd_state = "Haussier"
    elif macd_line[-1] < signal_line[-1] and hist_line[-1] < 0:
        score_put += 2
        macd_state = "Baissier"
    else:
        macd_state = "Neutre"

    # 3. RSI (14) (2 pwen)
    rsi_val = rsi14[-1]
    if 50.0 < rsi_val <= 72.0:
        score_call += 2
    elif 28.0 <= rsi_val < 50.0:
        score_put += 2

    # 4. Bollinger Bands (20, 2) (2 pwen)
    bb_span = max(bb_upper[-1] - bb_lower[-1], 1e-12)
    bb_pos = (price - bb_lower[-1]) / bb_span
    if price > bb_mid[-1] and bb_pos <= 0.88:
        score_call += 2
    elif price < bb_mid[-1] and bb_pos >= 0.12:
        score_put += 2

    # 5. Stochastique (14, 3, 3) (2 pwen)
    sk = stoch_k[-1]
    sd = stoch_d[-1]
    if sk > sd and 20.0 <= sk <= 82.0:
        score_call += 2
    elif sk < sd and 18.0 <= sk <= 80.0:
        score_put += 2

    # 6. ADX (14) + DI+/DI- (2 pwen)
    adx_val = adx14[-1]
    if adx_val >= MIN_ADX:
        if plus_di[-1] > minus_di[-1]:
            score_call += 2
        elif minus_di[-1] > plus_di[-1]:
            score_put += 2

    diag = (
        f"CALL={score_call} PUT={score_put} ADX={adx_val:.1f} "
        f"RSI={rsi_val:.1f} STOCH={sk:.1f} MACD={macd_state} "
        f"BBPOS={bb_pos:.2f} TL={tl_info['mode']}"
    )

    if adx_val < MIN_ADX:
        return None, f"{diag} adx_below_{MIN_ADX:.0f}"

    tl_bonus = 3.0 if (tl_info["call_boost"] > 0 or tl_info["put_boost"] > 0) else 0.0
    adx_bonus = min(4.0, max(0.0, (adx_val - MIN_ADX) * 0.25))
    score_bonus = min(4.0, max(0.0, (abs(score_call - score_put) - 4) * 0.6))
    win_prob = int(round(max(80.0, min(92.0, 80.0 + adx_bonus + score_bonus + tl_bonus))))

    if score_call >= 8 and score_call > score_put and win_prob >= MIN_CONFIDENCE:
        if (
            tl_info["block_call"]
            or not live_bullish
            or upper_wick > body * 1.0
            or consec_green > MAX_CONSECUTIVE_CANDLES
            or ema_state != "Haussier"
            or rsi_val > 72.0
            or bb_pos > 0.88
            or room_up < 0.25
        ):
            return None, f"{diag} call_filtered"
        return {
            "direction": "CALL",
            "score_call": score_call,
            "score_put": score_put,
            "win_prob": win_prob,
            "adx": adx_val,
            "tl_mode": tl_info["mode"],
            "ref_quote": price,
            "candle_time": bar["time"]
        }, f"{diag} CALL_SIGNAL conf={win_prob}%"

    if score_put >= 8 and score_put > score_call and win_prob >= MIN_CONFIDENCE:
        if (
            tl_info["block_put"]
            or not live_bearish
            or lower_wick > body * 1.0
            or consec_red > MAX_CONSECUTIVE_CANDLES
            or ema_state != "Baissier"
            or rsi_val < 28.0
            or bb_pos < 0.12
            or room_down < 0.25
        ):
            return None, f"{diag} put_filtered"
        return {
            "direction": "PUT",
            "score_call": score_call,
            "score_put": score_put,
            "win_prob": win_prob,
            "adx": adx_val,
            "tl_mode": tl_info["mode"],
            "ref_quote": price,
            "candle_time": bar["time"]
        }, f"{diag} PUT_SIGNAL conf={win_prob}%"

    return None, f"{diag} no_strong_clean_setup"


def calc_real_backtest_winrate(candles):
    """
    Teste estrateji a tout bon sou bouji ki deja fèmen yo pou jwenn pousantaj WIN reyèl pè a.
    """
    if len(candles) < MIN_CANDLES + 2:
        return 0, 0, 0.0

    wins = 0
    total = 0
    for i in range(MIN_CANDLES, len(candles) - 1):
        sub = candles[:i + 1]
        sig, _ = evaluate_six_indicators(sub)
        if sig is None:
            continue
        next_c = candles[i + 1]
        if next_c["close"] == next_c["open"]:
            continue
        total += 1
        if sig["direction"] == "CALL" and next_c["close"] > next_c["open"]:
            wins += 1
        elif sig["direction"] == "PUT" and next_c["close"] < next_c["open"]:
            wins += 1

    wr = (wins / total) * 100.0 if total > 0 else 0.0
    return wins, total, wr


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
    wins, total, real_wr = calc_real_backtest_winrate(candles)
    if total >= MIN_BACKTEST_TRADES and real_wr < MIN_REAL_WIN_RATE:
        return 0.0

    sig, _ = evaluate_six_indicators(candles)
    if sig is not None:
        base = real_wr if total >= MIN_BACKTEST_TRADES else float(sig["win_prob"])
        return round(100.0 + base, 2)

    if len(candles) < MIN_CANDLES:
        return 0.0

    window = candles[-80:] if len(candles) >= 80 else candles
    closes = [c["close"] for c in window]
    ema5 = calc_ema_aligned(closes, 5)
    ema9 = calc_ema_aligned(closes, 9)
    ema21 = calc_ema_aligned(closes, 21)
    adx14, _, _ = calc_adx_aligned(window, 14)
    tl_info = calc_trendline_signal(candles)

    quality = 0.0
    if (
        ema5[-1] is not None and ema9[-1] is not None and ema21[-1] is not None
        and ((ema5[-1] > ema9[-1] > ema21[-1]) or (ema5[-1] < ema9[-1] < ema21[-1]))
    ):
        quality += 25.0
    if adx14[-1] is not None and adx14[-1] >= MIN_ADX:
        quality += min(30.0, adx14[-1])
    if tl_info["call_boost"] > 0 or tl_info["put_boost"] > 0:
        quality += 15.0
    if total >= MIN_BACKTEST_TRADES:
        quality += real_wr * 0.5

    return round(quality, 2)


# =====================================================
# 5. DATA & STREAMING OTCHARTS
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
    passing = [x for x in ranked if x["setup_score"] > 0.0]
    if passing:
        ranked = passing
    return histories, ranked


def finalize_pending_trade(pending, last_prices):
    sym = pending["symbol"]
    entry_price = pending["entry_price"]
    exit_price = pending["last_price"] if pending["last_price"] is not None else last_prices.get(sym)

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
            send_telegram_fn
        )
        log(f"{sym}: OTCharts 60s check -> {'WIN' if is_win else 'LOSS'}. Stopping bot.")
    else:
        log(f"{sym}: Missing entry/exit tick. Stopping bot.")


def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [item["symbol"] for item in monitored]
    payout_map = {item["symbol"]: item["payout"] for item in monitored}
    params = {"venue": VENUE, "symbol": ",".join(symbols)}

    log(f"Scanning {len(symbols)} pairs ({', '.join(symbols)})...")
    response = api_get("/v1/stream", params=params, stream=True)

    connected_symbols = set()
    last_prices = {}
    signals_sent = 0
    locked_order = None
    staged_setups = {}
    active_trade = None
    event_name = ""

    def emit_final_signal(sym, bar_time, quote_price, sec_left, signal_data, real_wr_info):
        nonlocal signals_sent, active_trade, locked_order
        payout = payout_map.get(sym, MIN_PAYOUT)
        entry_ts = compute_utc5_entry_timestamp(bar_time)
        entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")

        if locked_order is None or not locked_order.get("pre_alert_sent"):
            send_pre_signal_pair_alert(sym, payout, entry_time_str, max(1, int(round(sec_left))))
            time.sleep(0.3)

        msg = format_signal_message(
            sym,
            payout,
            entry_time_str,
            max(1, int(round(sec_left))),
            signal_data,
            real_wr_info,
            entry_quote=quote_price
        )
        if send_telegram_fn(msg):
            signals_sent += 1
            active_trade = {
                "symbol": sym,
                "payout": payout,
                "direction": signal_data["direction"],
                "entry_time": entry_ts,
                "expiry_time": entry_ts + EXPIRATION,
                "entry_price": None,
                "last_price": quote_price
            }
            locked_order = None
            log(f"{sym}: SENT FINAL SIGNAL {signal_data['direction']} -> Next Candle {entry_time_str}")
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

                if locked_order is not None and locked_order["symbol"] == symbol and locked_order["bar_time"] == clean_bar["time"]:
                    closed_window = histories[symbol][-CANDLE_LIMIT:]
                    sig_closed, diag_closed = evaluate_six_indicators(closed_window)
                    real_wr_info = calc_real_backtest_winrate(histories[symbol][:-1])
                    _, total_bt, real_wr_bt = real_wr_info
                    if sig_closed and not (total_bt >= MIN_BACKTEST_TRADES and real_wr_bt < MIN_REAL_WIN_RATE):
                        if emit_final_signal(symbol, clean_bar["time"], clean_bar["close"], 1, sig_closed, real_wr_info):
                            active_trade["entry_price"] = price
                    else:
                        log(f"{symbol}: Cancelled at bar close ({diag_closed}).")
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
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

            # ETAP 1: Voye PREPARE sèlman nan dènye 6s–25s bouji a
            if locked_order is None and PRE_ALERT_MIN <= seconds_left_in_bar <= PRE_ALERT_MAX:
                last_eval_ts = staged_setups.get(symbol, 0)
                if now - last_eval_ts >= 1.5:
                    staged_setups[symbol] = now
                    window = build_live_window(symbol, histories, current)
                    if len(window) >= MIN_CANDLES:
                        signal_data, diag = evaluate_six_indicators(window)
                        if signal_data:
                            wins, total, real_wr = calc_real_backtest_winrate(histories.get(symbol, []))
                            if total >= MIN_BACKTEST_TRADES and real_wr < MIN_REAL_WIN_RATE:
                                log(f"{symbol}: Skipped pre-alert (real WR {real_wr:.0f}% < {MIN_REAL_WIN_RATE:.0f}%)")
                                continue

                            entry_ts = compute_utc5_entry_timestamp(current["time"])
                            entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
                            sec_left = max(1, int(round(seconds_left_in_bar)))
                            payout = payout_map.get(symbol, MIN_PAYOUT)
                            locked_order = {
                                "symbol": symbol,
                                "payout": payout,
                                "bar_time": current["time"],
                                "direction": signal_data["direction"],
                                "win_prob": signal_data["win_prob"],
                                "entry_ts": entry_ts,
                                "entry_time_str": entry_time_str,
                                "pre_alert_sent": False
                            }
                            if send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left):
                                locked_order["pre_alert_sent"] = True
                            log(f"{symbol}: LOCKED ({signal_data['direction']}) at {sec_left}s left -> {diag}")

            if locked_order is not None and symbol != locked_order["symbol"]:
                continue

            # ETAP 2: Konfimasyon final nan dènye 0s–3s anvan bouji a fèmen
            if CONFIRM_WINDOW_MIN <= seconds_left_in_bar <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                window = build_live_window(symbol, histories, current)
                if len(window) >= MIN_CANDLES:
                    signal_data, diag = evaluate_six_indicators(window)
                    if signal_data:
                        real_wr_info = calc_real_backtest_winrate(histories.get(symbol, []))
                        _, total_bt, real_wr_bt = real_wr_info
                        if total_bt >= MIN_BACKTEST_TRADES and real_wr_bt < MIN_REAL_WIN_RATE:
                            current["final_verified"] = True
                            if locked_order is not None:
                                send_cancelled_pair_alert(symbol, locked_order["direction"])
                                locked_order = None
                            continue

                        current["final_verified"] = True
                        emit_final_signal(symbol, current["time"], price, seconds_left_in_bar, signal_data, real_wr_info)
                    elif seconds_left_in_bar <= 1.0:
                        current["final_verified"] = True
                        if locked_order is not None and locked_order["symbol"] == symbol:
                            log(f"{symbol}: Cancelled at final check ({diag}).")
                            send_cancelled_pair_alert(symbol, locked_order["direction"])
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
    log(f"{VERSION} starting...")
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
