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
# 1. PARAMÈT JENERAL - ROMARIO PRO (16 STRATEGIES + CONFLUENCE M1 60s, UTC-5)
# =====================================================
VERSION = "ROMARIO PRO"

BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60               # Graf 1 minit (M1)
EXPIRATION = 60              # Ekspirasyon 60 segonn (1 minit)
MIN_PAYOUT = 92.0            # Sèlman mache ki gen 92%+ payout sou OTC
PRE_ALERT_MAX = 25.0         # Voye PREPARE nan dènye 6s–25s bouji a
PRE_ALERT_MIN = 6.0
CONFIRM_WINDOW_MAX = 3.0     # Verifikasyon final nan dènye 0s–3s anvan fèmti bouji a
CONFIRM_WINDOW_MIN = 0.0
MAX_SIGNALS_PER_RUN = 1      # Kanpe otomatikman aprè 1 sèl siyal
MAX_WAIT_SECONDS = 420       # Chèche yon opòtinite nan 7 minit max
MAX_STREAM_PAIRS = 5         # Siveye jiska 5 pè sou /v1/stream

MIN_STRATEGY_CONFLUENCE = 5  # Omwen 5/16 estrateji dwe bay menm direksyon (CALL oswa PUT)
MIN_CONFLUENCE_LEAD = 2      # Direksyon ki genyen an dwe gen omwen +2 estrateji anplis sou lòt bò a
MIN_REAL_WIN_RATE = 50.0     # Pousantaj win reyèl minimòm sou istwa bouji pè a
MIN_BACKTEST_TRADES = 3      # Omwen 3 siyal istorik pou valide win rate la
MIN_ADX = 18.0               # Filtè fòs tandans
MAX_CONSECUTIVE_CANDLES = 4  # Evite antre aprè 5+ bouji menm koulè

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
            "User-Agent": "RomarioProM1/7.1",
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
def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, matched_count, total_strats, direction):
    msg = (
        f"⚡ PREPARE ({direction} | {matched_count}/{total_strats} strat): {symbol} ({payout:.0f}%)\n"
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
        wr_text = f"Konfliyans: {signal_data['win_prob']}%"

    matched_list = ", ".join(signal_data["matched_strategies"][:6])
    extra_count = len(signal_data["matched_strategies"]) - 6
    if extra_count > 0:
        matched_list += f" +{extra_count}"

    return (
        f"{emoji} {signal_data['direction']} | {pair} ({payout:.0f}%)\n"
        f"🎯 Kot: {quote_str} | ⏭️ {entry_time_str} (60s)\n"
        f"🧩 Konfliyans: {signal_data['matched_count']}/{signal_data['total_strategies']} estrateji ({matched_list})\n"
        f"📊 {wr_text} | {sec_left}s anvan fèmti"
    )


def handle_otcharts_60s_result(pair, payout, is_win, entry_quote, exit_quote, send_fn):
    if is_win:
        msg = f"✅ WIN | {pair} (+{payout:.0f}%) | {format_price(entry_quote)} → {format_price(exit_quote)}"
    else:
        msg = f"❌ LOSS | {pair} | {format_price(entry_quote)} → {format_price(exit_quote)}"
    send_fn(msg)


# =====================================================
# 3. KALKIL TOUT ENDIKATÈ YO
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


def calc_supertrend_aligned(candles, period=10, mult=3.0):
    n = len(candles)
    trend_dir = [None] * n
    if n < period + 1:
        return trend_dir

    tr = [0.0] * n
    for i in range(1, n):
        tr[i] = max(
            candles[i]["high"] - candles[i]["low"],
            abs(candles[i]["high"] - candles[i - 1]["close"]),
            abs(candles[i]["low"] - candles[i - 1]["close"])
        )

    atr = [None] * n
    atr[period] = sum(tr[1:period + 1]) / period
    for i in range(period + 1, n):
        atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period

    final_upper = [None] * n
    final_lower = [None] * n

    for i in range(period, n):
        hl2 = (candles[i]["high"] + candles[i]["low"]) / 2.0
        basic_upper = hl2 + mult * atr[i]
        basic_lower = hl2 - mult * atr[i]

        if i == period or final_upper[i - 1] is None:
            final_upper[i] = basic_upper
            final_lower[i] = basic_lower
            trend_dir[i] = 1 if candles[i]["close"] >= hl2 else -1
        else:
            prev_close = candles[i - 1]["close"]
            final_upper[i] = basic_upper if (basic_upper < final_upper[i - 1] or prev_close > final_upper[i - 1]) else final_upper[i - 1]
            final_lower[i] = basic_lower if (basic_lower > final_lower[i - 1] or prev_close < final_lower[i - 1]) else final_lower[i - 1]

            prev_dir = trend_dir[i - 1]
            if prev_dir == -1 and candles[i]["close"] > final_upper[i - 1]:
                trend_dir[i] = 1
            elif prev_dir == 1 and candles[i]["close"] < final_lower[i - 1]:
                trend_dir[i] = -1
            else:
                trend_dir[i] = prev_dir

    return trend_dir


def calc_cci_aligned(candles, period=20):
    n = len(candles)
    out = [None] * n
    if n < period:
        return out

    tp = [(c["high"] + c["low"] + c["close"]) / 3.0 for c in candles]
    for i in range(period - 1, n):
        window = tp[i - period + 1:i + 1]
        mean = sum(window) / period
        mean_dev = sum(abs(x - mean) for x in window) / period
        if mean_dev <= 1e-12:
            out[i] = 0.0
        else:
            out[i] = (tp[i] - mean) / (0.015 * mean_dev)
    return out


def calc_williams_r_aligned(candles, period=14):
    n = len(candles)
    out = [None] * n
    if n < period:
        return out

    for i in range(period - 1, n):
        sub = candles[i - period + 1:i + 1]
        hh = max(c["high"] for c in sub)
        ll = min(c["low"] for c in sub)
        denom = hh - ll
        if denom <= 1e-12:
            out[i] = -50.0
        else:
            out[i] = ((hh - candles[i]["close"]) / denom) * -100.0
    return out


def calc_stoch_rsi_aligned(closes, rsi_period=14, stoch_period=14, k_smooth=3, d_smooth=3):
    rsi_vals = calc_rsi_aligned(closes, rsi_period)
    n = len(closes)
    raw_k = [None] * n

    for i in range(n):
        if rsi_vals[i] is None:
            continue
        start = max(0, i - stoch_period + 1)
        sub = [v for v in rsi_vals[start:i + 1] if v is not None]
        if len(sub) < stoch_period:
            continue
        lo = min(sub)
        hi = max(sub)
        raw_k[i] = 50.0 if (hi - lo) <= 1e-12 else ((rsi_vals[i] - lo) / (hi - lo)) * 100.0

    k_line = [None] * n
    for i in range(n):
        if raw_k[i] is None:
            continue
        start = max(0, i - k_smooth + 1)
        sub = [v for v in raw_k[start:i + 1] if v is not None]
        if len(sub) == k_smooth:
            k_line[i] = sum(sub) / k_smooth

    d_line = [None] * n
    for i in range(n):
        if k_line[i] is None:
            continue
        start = max(0, i - d_smooth + 1)
        sub = [v for v in k_line[start:i + 1] if v is not None]
        if len(sub) == d_smooth:
            d_line[i] = sum(sub) / d_smooth

    return k_line, d_line


def calc_parabolic_sar_aligned(candles, step=0.02, max_step=0.2):
    n = len(candles)
    sar_dir = [None] * n
    if n < 3:
        return sar_dir

    is_uptrend = candles[1]["close"] >= candles[0]["close"]
    af = step
    ep = candles[1]["high"] if is_uptrend else candles[1]["low"]
    sar = candles[0]["low"] if is_uptrend else candles[0]["high"]
    sar_dir[1] = 1 if is_uptrend else -1

    for i in range(2, n):
        prev_sar = sar
        sar = prev_sar + af * (ep - prev_sar)

        if is_uptrend:
            sar = min(sar, candles[i - 1]["low"], candles[i - 2]["low"])
            if candles[i]["low"] < sar:
                is_uptrend = False
                sar = ep
                ep = candles[i]["low"]
                af = step
                sar_dir[i] = -1
            else:
                if candles[i]["high"] > ep:
                    ep = candles[i]["high"]
                    af = min(max_step, af + step)
                sar_dir[i] = 1
        else:
            sar = max(sar, candles[i - 1]["high"], candles[i - 2]["high"])
            if candles[i]["high"] > sar:
                is_uptrend = True
                sar = ep
                ep = candles[i]["high"]
                af = step
                sar_dir[i] = 1
            else:
                if candles[i]["low"] < ep:
                    ep = candles[i]["low"]
                    af = min(max_step, af + step)
                sar_dir[i] = -1

    return sar_dir


def calc_aroon_aligned(candles, period=14):
    n = len(candles)
    aroon_up = [None] * n
    aroon_down = [None] * n
    if n < period + 1:
        return aroon_up, aroon_down

    for i in range(period, n):
        window = candles[i - period:i + 1]
        max_idx = 0
        min_idx = 0
        for j in range(1, len(window)):
            if window[j]["high"] >= window[max_idx]["high"]:
                max_idx = j
            if window[j]["low"] <= window[min_idx]["low"]:
                min_idx = j
        days_since_high = period - max_idx
        days_since_low = period - min_idx
        aroon_up[i] = ((period - days_since_high) / period) * 100.0
        aroon_down[i] = ((period - days_since_low) / period) * 100.0

    return aroon_up, aroon_down


def calc_vortex_aligned(candles, period=14):
    n = len(candles)
    vi_plus = [None] * n
    vi_minus = [None] * n
    if n <= period:
        return vi_plus, vi_minus

    vm_plus = [0.0] * n
    vm_minus = [0.0] * n
    tr = [0.0] * n

    for i in range(1, n):
        vm_plus[i] = abs(candles[i]["high"] - candles[i - 1]["low"])
        vm_minus[i] = abs(candles[i]["low"] - candles[i - 1]["high"])
        tr[i] = max(
            candles[i]["high"] - candles[i]["low"],
            abs(candles[i]["high"] - candles[i - 1]["close"]),
            abs(candles[i]["low"] - candles[i - 1]["close"])
        )

    for i in range(period, n):
        sum_tr = sum(tr[i - period + 1:i + 1])
        if sum_tr <= 1e-12:
            vi_plus[i] = 1.0
            vi_minus[i] = 1.0
        else:
            vi_plus[i] = sum(vm_plus[i - period + 1:i + 1]) / sum_tr
            vi_minus[i] = sum(vm_minus[i - period + 1:i + 1]) / sum_tr

    return vi_plus, vi_minus


# =====================================================
# 4. EVALYASYON 16 ESTRATEJI YO + KONFLIYANS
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
    return flips >= 5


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


def evaluate_all_strategies(candles):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    window = candles[-90:] if len(candles) >= 90 else candles
    closes = [c["close"] for c in window]
    bar = window[-1]
    prev_bar = window[-2]
    price = bar["close"]

    ema_fast = calc_ema_aligned(closes, 8)
    ema_mid = calc_ema_aligned(closes, 21)
    ema_slow = calc_ema_aligned(closes, 50)
    rsi14 = calc_rsi_aligned(closes, 14)
    macd_line, signal_line, _ = calc_macd_aligned(closes, 12, 26, 9)
    bb_upper, bb_mid, bb_lower = calc_bollinger_aligned(closes, 20, 2.0)
    stoch_k, stoch_d = calc_stochastic_aligned(window, 14, 3, 3)
    st_dir = calc_supertrend_aligned(window, 10, 3.0)
    cci20 = calc_cci_aligned(window, 20)
    willr14 = calc_williams_r_aligned(window, 14)
    srsi_k, srsi_d = calc_stoch_rsi_aligned(closes, 14, 14, 3, 3)
    sar_dir = calc_parabolic_sar_aligned(window, 0.02, 0.2)
    adx14, _, _ = calc_adx_aligned(window, 14)
    aroon_up, aroon_down = calc_aroon_aligned(window, 14)
    vi_plus, vi_minus = calc_vortex_aligned(window, 14)

    required_last = [
        ema_fast[-1], ema_mid[-1], ema_slow[-1],
        ema_fast[-2], ema_mid[-2],
        rsi14[-1], rsi14[-2],
        macd_line[-1], signal_line[-1], macd_line[-2], signal_line[-2],
        bb_upper[-1], bb_mid[-1], bb_lower[-1],
        stoch_k[-1], stoch_d[-1], stoch_k[-2], stoch_d[-2],
        st_dir[-1], st_dir[-2],
        cci20[-1], cci20[-2],
        willr14[-1], willr14[-2],
        srsi_k[-1], srsi_d[-1], srsi_k[-2], srsi_d[-2],
        sar_dir[-1], sar_dir[-2],
        adx14[-1],
        aroon_up[-1], aroon_down[-1], aroon_up[-2], aroon_down[-2],
        vi_plus[-1], vi_minus[-1], vi_plus[-2], vi_minus[-2],
    ]
    if any(v is None for v in required_last):
        return None, "indicators_unavailable"

    body = abs(bar["close"] - bar["open"])
    recent_bodies = [abs(c["close"] - c["open"]) for c in window[-11:-1]]
    avg_body = (sum(recent_bodies) / len(recent_bodies)) if recent_bodies else 0.0
    if body <= 1e-12 or (avg_body > 0 and body < avg_body * 0.15):
        return None, "doji_or_weak_candle"
    if avg_body > 0 and body > avg_body * 2.8:
        return None, "exhaustion_spike_candle"
    if is_choppy_market(window):
        return None, "choppy_market"

    call_votes = []
    put_votes = []

    def vote(name, direction):
        if direction == "CALL":
            call_votes.append(name)
        elif direction == "PUT":
            put_votes.append(name)

    # 1. RSI Reversal (rebondisman soti nan oversold/overbought oswa pouse nan zòn fò)
    if (rsi14[-2] < 32.0 and rsi14[-1] >= 32.0 and rsi14[-1] > rsi14[-2]) or (48.0 <= rsi14[-1] <= 68.0 and rsi14[-1] > rsi14[-2]):
        vote("RSI Rev", "CALL")
    elif (rsi14[-2] > 68.0 and rsi14[-1] <= 68.0 and rsi14[-1] < rsi14[-2]) or (32.0 <= rsi14[-1] <= 52.0 and rsi14[-1] < rsi14[-2]):
        vote("RSI Rev", "PUT")

    # 2. EMA Cross (kwazman resan oswa pozisyon EMA rapid > EMA mwayen)
    if (ema_fast[-2] <= ema_mid[-2] and ema_fast[-1] > ema_mid[-1]) or (ema_fast[-1] > ema_mid[-1] and price > ema_fast[-1] and ema_fast[-1] >= ema_fast[-2]):
        vote("EMA Cross", "CALL")
    elif (ema_fast[-2] >= ema_mid[-2] and ema_fast[-1] < ema_mid[-1]) or (ema_fast[-1] < ema_mid[-1] and price < ema_fast[-1] and ema_fast[-1] <= ema_fast[-2]):
        vote("EMA Cross", "PUT")

    # 3. Bollinger Bounce
    if (prev_bar["low"] <= bb_lower[-1] and bar["close"] > bb_lower[-1] and bar["close"] > bar["open"]) or (bar["low"] <= bb_lower[-1] and bar["close"] > bar["open"]):
        vote("BB Bounce", "CALL")
    elif (prev_bar["high"] >= bb_upper[-1] and bar["close"] < bb_upper[-1] and bar["close"] < bar["open"]) or (bar["high"] >= bb_upper[-1] and bar["close"] < bar["open"]):
        vote("BB Bounce", "PUT")

    # 4. MACD Cross
    if (macd_line[-2] <= signal_line[-2] and macd_line[-1] > signal_line[-1]) or (macd_line[-1] > signal_line[-1] and macd_line[-1] > macd_line[-2]):
        vote("MACD Cross", "CALL")
    elif (macd_line[-2] >= signal_line[-2] and macd_line[-1] < signal_line[-1]) or (macd_line[-1] < signal_line[-1] and macd_line[-1] < macd_line[-2]):
        vote("MACD Cross", "PUT")

    # 5. Stochastic Cross
    if (stoch_k[-2] <= stoch_d[-2] and stoch_k[-1] > stoch_d[-1] and stoch_k[-1] < 80.0) or (stoch_k[-1] > stoch_d[-1] and stoch_k[-2] < 30.0 and stoch_k[-1] > stoch_k[-2]):
        vote("Stoch Cross", "CALL")
    elif (stoch_k[-2] >= stoch_d[-2] and stoch_k[-1] < stoch_d[-1] and stoch_k[-1] > 20.0) or (stoch_k[-1] < stoch_d[-1] and stoch_k[-2] > 70.0 and stoch_k[-1] < stoch_k[-2]):
        vote("Stoch Cross", "PUT")

    # 6. SuperTrend Flip
    if st_dir[-1] == 1 and (st_dir[-2] == -1 or price > bb_mid[-1]):
        vote("SuperTrend", "CALL")
    elif st_dir[-1] == -1 and (st_dir[-2] == 1 or price < bb_mid[-1]):
        vote("SuperTrend", "PUT")

    # 7. Combo (RSI + Bollinger + EMA trend vote)
    combo_call = 0
    combo_put = 0
    if rsi14[-1] > 50.0:
        combo_call += 1
    elif rsi14[-1] < 50.0:
        combo_put += 1
    if bar["close"] > bb_mid[-1]:
        combo_call += 1
    elif bar["close"] < bb_mid[-1]:
        combo_put += 1
    if ema_fast[-1] > ema_mid[-1]:
        combo_call += 1
    elif ema_fast[-1] < ema_mid[-1]:
        combo_put += 1
    if combo_call >= 2 and combo_put == 0:
        vote("Combo", "CALL")
    elif combo_put >= 2 and combo_call == 0:
        vote("Combo", "PUT")

    # 8. Triple EMA
    aligned_up_now = ema_fast[-1] > ema_mid[-1] > ema_slow[-1]
    aligned_dn_now = ema_fast[-1] < ema_mid[-1] < ema_slow[-1]
    if aligned_up_now:
        vote("Triple EMA", "CALL")
    elif aligned_dn_now:
        vote("Triple EMA", "PUT")

    # 9. CCI Extreme
    if (cci20[-2] < -90.0 and cci20[-1] >= -90.0) or (cci20[-1] > -90.0 and cci20[-1] < 120.0 and cci20[-1] > cci20[-2]):
        vote("CCI Ext", "CALL")
    elif (cci20[-2] > 90.0 and cci20[-1] <= 90.0) or (cci20[-1] < 90.0 and cci20[-1] > -120.0 and cci20[-1] < cci20[-2]):
        vote("CCI Ext", "PUT")

    # 10. Williams %R Extreme
    if (willr14[-2] < -75.0 and willr14[-1] >= -75.0) or (willr14[-1] > -75.0 and willr14[-1] < -20.0 and willr14[-1] > willr14[-2]):
        vote("Will %R", "CALL")
    elif (willr14[-2] > -25.0 and willr14[-1] <= -25.0) or (willr14[-1] < -25.0 and willr14[-1] > -80.0 and willr14[-1] < willr14[-2]):
        vote("Will %R", "PUT")

    # 11. Stoch RSI Cross
    if (srsi_k[-2] <= srsi_d[-2] and srsi_k[-1] > srsi_d[-1] and srsi_k[-1] < 85.0) or (srsi_k[-1] > srsi_d[-1] and srsi_k[-1] > srsi_k[-2]):
        vote("StochRSI", "CALL")
    elif (srsi_k[-2] >= srsi_d[-2] and srsi_k[-1] < srsi_d[-1] and srsi_k[-1] > 15.0) or (srsi_k[-1] < srsi_d[-1] and srsi_k[-1] < srsi_k[-2]):
        vote("StochRSI", "PUT")

    # 12. Parabolic SAR Flip
    if sar_dir[-1] == 1 and (sar_dir[-2] == -1 or price > ema_fast[-1]):
        vote("SAR Flip", "CALL")
    elif sar_dir[-1] == -1 and (sar_dir[-2] == 1 or price < ema_fast[-1]):
        vote("SAR Flip", "PUT")

    # 13. ADX Trend
    if adx14[-1] >= MIN_ADX:
        if ema_fast[-1] > ema_mid[-1] and bar["close"] >= bar["open"]:
            vote("ADX Trend", "CALL")
        elif ema_fast[-1] < ema_mid[-1] and bar["close"] <= bar["open"]:
            vote("ADX Trend", "PUT")

    # 14. Aroon Cross
    if (aroon_up[-2] <= aroon_down[-2] and aroon_up[-1] > aroon_down[-1]) or (aroon_up[-1] > aroon_down[-1] and aroon_up[-1] >= 50.0):
        vote("Aroon Cross", "CALL")
    elif (aroon_up[-2] >= aroon_down[-2] and aroon_up[-1] < aroon_down[-1]) or (aroon_down[-1] > aroon_up[-1] and aroon_down[-1] >= 50.0):
        vote("Aroon Cross", "PUT")

    # 15. Vortex Cross
    if (vi_plus[-2] <= vi_minus[-2] and vi_plus[-1] > vi_minus[-1]) or (vi_plus[-1] > vi_minus[-1] and vi_plus[-1] >= vi_plus[-2]):
        vote("Vortex Cross", "CALL")
    elif (vi_plus[-2] >= vi_minus[-2] and vi_plus[-1] < vi_minus[-1]) or (vi_minus[-1] > vi_plus[-1] and vi_minus[-1] >= vi_minus[-2]):
        vote("Vortex Cross", "PUT")

    # 16. Donchian Breakout (last 8 closed candles before current bar)
    prev_8 = window[-9:-1]
    highest_8 = max(c["high"] for c in prev_8)
    lowest_8 = min(c["low"] for c in prev_8)
    if bar["close"] > highest_8:
        vote("Donchian", "CALL")
    elif bar["close"] < lowest_8:
        vote("Donchian", "PUT")

    total_strategies = 16
    c_count = len(call_votes)
    p_count = len(put_votes)

    upper_wick = bar["high"] - max(bar["open"], bar["close"])
    lower_wick = min(bar["open"], bar["close"]) - bar["low"]
    live_bullish = bar["close"] > bar["open"]
    live_bearish = bar["close"] < bar["open"]
    consec_green = count_consecutive_color(window, True)
    consec_red = count_consecutive_color(window, False)

    diag = (
        f"CALL={c_count}/{total_strategies} PUT={p_count}/{total_strategies} "
        f"ADX={adx14[-1]:.1f} RSI={rsi14[-1]:.1f}"
    )

    if c_count >= MIN_STRATEGY_CONFLUENCE and (c_count - p_count) >= MIN_CONFLUENCE_LEAD:
        if not live_bullish or upper_wick > body * 1.3 or consec_green > MAX_CONSECUTIVE_CANDLES:
            return None, f"{diag} call_candle_filtered"
        conf_pct = min(95, int(round((c_count / total_strategies) * 100)))
        return {
            "direction": "CALL",
            "matched_count": c_count,
            "total_strategies": total_strategies,
            "matched_strategies": call_votes,
            "win_prob": conf_pct,
            "adx": adx14[-1],
            "ref_quote": price,
            "candle_time": bar["time"]
        }, f"{diag} CALL_CONFIRMED ({','.join(call_votes)})"

    if p_count >= MIN_STRATEGY_CONFLUENCE and (p_count - c_count) >= MIN_CONFLUENCE_LEAD:
        if not live_bearish or lower_wick > body * 1.3 or consec_red > MAX_CONSECUTIVE_CANDLES:
            return None, f"{diag} put_candle_filtered"
        conf_pct = min(95, int(round((p_count / total_strategies) * 100)))
        return {
            "direction": "PUT",
            "matched_count": p_count,
            "total_strategies": total_strategies,
            "matched_strategies": put_votes,
            "win_prob": conf_pct,
            "adx": adx14[-1],
            "ref_quote": price,
            "candle_time": bar["time"]
        }, f"{diag} PUT_CONFIRMED ({','.join(put_votes)})"

    return None, f"{diag} low_confluence"


def calc_real_backtest_winrate(candles):
    """
    Teste estrateji a sou bouji ki deja fèmen yo pou jwenn pousantaj WIN reyèl pè a.
    """
    if len(candles) < MIN_CANDLES + 2:
        return 0, 0, 0.0

    wins = 0
    total = 0
    for i in range(MIN_CANDLES, len(candles) - 1):
        sub = candles[:i + 1]
        sig, _ = evaluate_all_strategies(sub)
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
    if not candles or len(candles) < MIN_CANDLES:
        return 0.0

    wins, total, real_wr = calc_real_backtest_winrate(candles)
    sig, _ = evaluate_all_strategies(candles)

    score = 10.0
    if sig is not None:
        score += 50.0 + sig["matched_count"] * 2.0

    window = candles[-80:] if len(candles) >= 80 else candles
    adx14, _, _ = calc_adx_aligned(window, 14)
    if adx14[-1] is not None and adx14[-1] >= MIN_ADX:
        score += min(25.0, adx14[-1])

    if total >= MIN_BACKTEST_TRADES:
        score += real_wr * 0.4

    return round(score, 2)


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
            send_pre_signal_pair_alert(
                sym,
                payout,
                entry_time_str,
                max(1, int(round(sec_left))),
                signal_data["matched_count"],
                signal_data["total_strategies"],
                signal_data["direction"]
            )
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
            log(
                f"{sym}: SENT FINAL SIGNAL {signal_data['direction']} "
                f"({signal_data['matched_count']}/{signal_data['total_strategies']}) -> Next Candle {entry_time_str}"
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
                    sig_closed, diag_closed = evaluate_all_strategies(closed_window)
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
                if now - last_eval_ts >= 2.0:
                    staged_setups[symbol] = now
                    window = build_live_window(symbol, histories, current)
                    if len(window) >= MIN_CANDLES:
                        signal_data, diag = evaluate_all_strategies(window)
                        log(f"{symbol} ({int(max(1, seconds_left_in_bar))}s): {diag}")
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
                            if send_pre_signal_pair_alert(
                                symbol,
                                payout,
                                entry_time_str,
                                sec_left,
                                signal_data["matched_count"],
                                signal_data["total_strategies"],
                                signal_data["direction"]
                            ):
                                locked_order["pre_alert_sent"] = True
                            log(f"{symbol}: LOCKED ({signal_data['direction']}) at {sec_left}s left -> {diag}")

            if locked_order is not None and symbol != locked_order["symbol"]:
                continue

            # ETAP 2: Konfimasyon final nan dènye 0s–3s anvan bouji a fèmen
            if CONFIRM_WINDOW_MIN <= seconds_left_in_bar <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                window = build_live_window(symbol, histories, current)
                if len(window) >= MIN_CANDLES:
                    signal_data, diag = evaluate_all_strategies(window)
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
