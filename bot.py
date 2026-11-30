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
# 1. PARAMÈT JENERAL - ROMARIO PRO (6/6 STRICT, PULLBACK ENTRY, VOLATILITY/FLAT FILTER, 2-3s ENTRY, UTC-5)
# =====================================================
VERSION = "ROMARIO PRO"

BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60            # Graf 1 minit (M1)
EXPIRATION = 60           # Ekspirasyon 60 segonn (1 minit)
MIN_PAYOUT = 85.0         # Chanje a 85.0 oswa 92.0 selon sa w vle aksepte sou OTCharts
CONFIRM_WINDOW_MAX = 3    # Verifikasyon nan dènye 2-3 segonn anvan fèmti bouji a
CONFIRM_WINDOW_MIN = 2    # Omwen 2s anvan fèmti bouji a
MAX_SIGNALS_PER_RUN = 1   # Kanpe otomatikman aprè 1 sèl siyal
MAX_WAIT_SECONDS = 300    # Chèche yon opòtinite nan 5 minit max
MAX_STREAM_PAIRS = 4      # Siveye 4 pè sou /v1/stream

CANCEL_COOLDOWN_SEC = 12  # Poz 12s aprè yon anilasyon pou pa voye lòt siyal rapid

MIN_STRONG_SCORE = 12     # 6/6 endikatè = 12 pwen (pa gen 5/6)
MIN_STRATEGIES_PASS = 6   # Egzije 6/6 estrateji pase
MIN_ADX = 18.0            # Filtè tandans
MIN_HIST_SAMPLES = 5      # Minimòm ka istorik pou kalkile istwa reyèl
MIN_REAL_WIN_PCT = 40     # Ranje pousantaj 40% rive 100%

CANDLE_LIMIT = 100
MIN_CANDLES = 55
MAX_RECONNECTS = 5

# Evite mache ki gen spik brital, mache plat lannwit, oswa pè tankou KES / VIX
TOXIC_CURRENCIES = (
    "TRY", "ZAR", "MXN", "BRL", "PLN", "RUB", "INR", "CNH", "THB",
    "HUF", "SEK", "NOK", "MYR", "SYP", "NGN", "IDR", "OMR", "MAD", "YER", "CNY",
    "KES", "VIX"
)

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10

TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (1, 2)

# Lè egzak itilizatè a: UTC-5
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
            "User-Agent": "RomarioProM1/7.2",
            "Accept": "application/json"
        })
    return _thread_local.session


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def is_clean_pair(symbol):
    up = symbol.upper()
    return not any(code in up for code in TOXIC_CURRENCIES)


def compute_utc5_entry_timestamp(seconds_left_in_bar):
    """
    Kalkile timestamp pwochen ouvèti bouji 60s la apati lè UTC-5 aktyèl la.
    """
    rem = max(1, min(TIMEFRAME, int(round(seconds_left_in_bar))))
    now_utc5_epoch = datetime.now(USER_TZ).timestamp()
    next_minute_utc5 = ((int(now_utc5_epoch) // TIMEFRAME) + 1) * TIMEFRAME
    if abs(next_minute_utc5 - (now_utc5_epoch + rem)) <= 4:
        return next_minute_utc5
    return int(round(now_utc5_epoch + rem))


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
    for attempt in range(1, TELEGRAM_ATTEMPTS + 1):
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


def send_pre_signal_pair_alert(symbol, sec_left):
    msg = f"⚡ {symbol} | {sec_left}s"
    send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, reason):
    msg = f"❌ {symbol} anile ({reason})"
    send_telegram_fn(msg)


# =====================================================
# 2. KALKIL ENDIKATÈ YO (RSI 14, MACD, BB, EMA 9/21/50, STOCH, ADX +DI/-DI)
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


def calc_dmi_adx_aligned(candles, period=14):
    """
    Retounen (adx_out, plus_di_out, minus_di_out) aliyen ak chak bouji.
    """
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

    def calc_di_and_dx(tr_v, p_v, m_v):
        if tr_v <= 1e-12:
            return 0.0, 0.0, 0.0
        p_di = 100.0 * (p_v / tr_v)
        m_di = 100.0 * (m_v / tr_v)
        di_sum = p_di + m_di
        if di_sum <= 1e-12:
            return p_di, m_di, 0.0
        dx = 100.0 * abs(p_di - m_di) / di_sum
        return p_di, m_di, dx

    p0, m0, dx0 = calc_di_and_dx(sm_tr, sm_plus, sm_minus)
    plus_di_out[period] = p0
    minus_di_out[period] = m0
    dx_vals.append(dx0)
    dx_indices.append(period)

    for i in range(period, len(tr_list)):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_plus = sm_plus - (sm_plus / period) + plus_dm_list[i]
        sm_minus = sm_minus - (sm_minus / period) + minus_dm_list[i]
        p_i, m_i, dx_i = calc_di_and_dx(sm_tr, sm_plus, sm_minus)
        plus_di_out[i + 1] = p_i
        minus_di_out[i + 1] = m_i
        dx_vals.append(dx_i)
        dx_indices.append(i + 1)

    if len(dx_vals) >= period:
        adx_val = sum(dx_vals[:period]) / period
        adx_out[dx_indices[period - 1]] = adx_val
        for pos in range(period, len(dx_vals)):
            adx_val = ((adx_val * (period - 1)) + dx_vals[pos]) / period
            adx_out[dx_indices[pos]] = adx_val

    return adx_out, plus_di_out, minus_di_out


# =====================================================
# 3. FILTÈ VOLATILITE, PULLBACK (1M), MÈCH, EMA 50, DOJI LOCK & KALKIL 40%-100%
# =====================================================
def is_flat_market(window):
    """
    Filtè volatilite: bloke mache plat / ti mouvman lannwit ki pa bay bon konfimasyon 60s.
    """
    if len(window) < 16:
        return True

    recent_20 = window[-20:]
    avg_price = sum(c["close"] for c in recent_20) / len(recent_20)
    if avg_price <= 1e-12:
        return True

    # Relatif range mwayèn sou dènye 14 bouji yo (an pwen/pousantaj pri)
    rel_ranges = [max(c["high"] - c["low"], 0.0) / avg_price for c in window[-14:]]
    avg_rel_range = sum(rel_ranges) / len(rel_ranges)

    # Si mouvman mwayèn chak bouji mwens pase 0.012% (0.00012), mache a twò plat
    if avg_rel_range < 0.00012:
        return True

    # Verifye tou si dènye 6 bouji yo prèske kole menm pri
    last_6 = window[-6:]
    hi_6 = max(c["high"] for c in last_6)
    lo_6 = min(c["low"] for c in last_6)
    if ((hi_6 - lo_6) / avg_price) < 0.00025:
        return True

    return False


def passes_pullback_rule(window, ema9_val, ema21_val, direction):
    """
    Antre sou Pullback (1m):
    - CALL: tandans ap monte (EMA 9 > EMA 21) epi dènye bouji ki fèmen an se yon ti bouji WOUJ (close < open),
      pa twò gwo pou pa kase tandans lan.
    - PUT: tandans ap desann (EMA 9 < EMA 21) epi dènye bouji ki fèmen an se yon ti bouji VÈT (close > open),
      pa twò gwo pou pa kase tandans lan.
    """
    if len(window) < 12 or ema9_val is None or ema21_val is None:
        return False

    closed = window[:-1] if len(window) >= 3 else window
    last_closed = closed[-1]
    c_open = last_closed["open"]
    c_close = last_closed["close"]
    c_body = abs(c_close - c_open)

    avg_body = sum(abs(c["close"] - c["open"]) for c in closed[-10:]) / min(10, len(closed))
    if avg_body <= 1e-12:
        return False

    # Dwe yon ti pullback (pa pi gwo pase 1.35x kò mwayèn nan)
    if c_body > (avg_body * 1.35):
        return False

    if direction == "CALL":
        return (ema9_val > ema21_val) and (c_close < c_open)
    if direction == "PUT":
        return (ema9_val < ema21_val) and (c_close > c_open)
    return False


def passes_wick_rejection_rule(bar, direction):
    total_range = max(bar["high"] - bar["low"], 1e-12)
    body_top = max(bar["open"], bar["close"])
    body_bot = min(bar["open"], bar["close"])
    upper_wick = max(0.0, bar["high"] - body_top)
    lower_wick = max(0.0, body_bot - bar["low"])

    if direction == "CALL":
        return (upper_wick / total_range) <= 0.50
    if direction == "PUT":
        return (lower_wick / total_range) <= 0.50
    return False


def passes_ema50_key(price, ema50_val, direction):
    if ema50_val is None:
        return True
    if direction == "CALL":
        return price >= ema50_val
    if direction == "PUT":
        return price <= ema50_val
    return False


def passes_doji_lock_rule(window, bar):
    if len(window) < 2:
        return True

    curr_body = abs(bar["close"] - bar["open"])
    prev_bar = window[-2]
    prev_body = abs(prev_bar["close"] - prev_bar["open"])
    prev_range = max(prev_bar["high"] - prev_bar["low"], 1e-12)

    if (prev_body / prev_range) >= 0.20 and prev_body > 1e-12:
        ref_body = prev_body
    else:
        prior_3 = window[-4:-1] if len(window) >= 4 else window[:-1]
        bodies = [abs(c["close"] - c["open"]) for c in prior_3 if abs(c["close"] - c["open"]) > 1e-12]
        if not bodies:
            return True
        ref_body = sum(bodies) / len(bodies)

    if ref_body <= 1e-12:
        return True

    return (curr_body / ref_body) >= 0.30


def compute_real_historical_win_rate(candles, direction, adx_val):
    """
    Kalkile pousantaj reyèl apati istwa bouji fèmen yo pou pwochen bouji 60s la.
    Retounen (win_pct_or_none, sample_count).
    """
    if not candles or len(candles) < MIN_CANDLES + 2:
        return None, 0

    closed = candles[:-1]
    n = len(closed)
    if n < MIN_CANDLES + 1:
        return None, 0

    closes = [c["close"] for c in closed]
    ema9 = calc_ema_aligned(closes, 9)
    ema21 = calc_ema_aligned(closes, 21)
    ema50 = calc_ema_aligned(closes, 50)
    adx_arr, pdi_arr, mdi_arr = calc_dmi_adx_aligned(closed, 14)

    wins = 0
    total = 0

    for i in range(50, n - 1):
        if any(
            x is None for x in (
                ema9[i], ema21[i], ema50[i], adx_arr[i], pdi_arr[i], mdi_arr[i]
            )
        ):
            continue
        if adx_arr[i] < MIN_ADX:
            continue

        if direction == "CALL":
            cond = (
                closed[i]["close"] >= ema50[i]
                and ema9[i] > ema21[i]
                and pdi_arr[i] >= mdi_arr[i]
                and abs(adx_arr[i] - adx_val) <= 15.0
            )
            if cond:
                total += 1
                if closed[i + 1]["close"] > closed[i]["close"]:
                    wins += 1

        elif direction == "PUT":
            cond = (
                closed[i]["close"] <= ema50[i]
                and ema9[i] < ema21[i]
                and mdi_arr[i] >= pdi_arr[i]
                and abs(adx_arr[i] - adx_val) <= 15.0
            )
            if cond:
                total += 1
                if closed[i + 1]["close"] < closed[i]["close"]:
                    wins += 1

    if total < MIN_HIST_SAMPLES:
        return None, total

    win_pct = int(round((wins / total) * 100.0))
    return win_pct, total


def calc_real_strength_pct(strategies_passed, total_strategies, score_val, hist_win_pct):
    strat_ratio = strategies_passed / max(1, total_strategies)
    score_ratio = min(1.0, score_val / 12.0)

    if hist_win_pct is not None:
        base_pct = (strat_ratio * 45.0) + (score_ratio * 25.0) + (hist_win_pct * 0.30)
    else:
        base_pct = (strat_ratio * 60.0) + (score_ratio * 40.0)

    return int(round(max(40.0, min(100.0, base_pct))))


# =====================================================
# 4. EVALYASYON 6/6 ESTRATEJI + PULLBACK + VOLATILITE
# =====================================================
def evaluate_six_indicators(candles):
    if len(candles) < MIN_CANDLES:
        return None, "not enough candles"

    window = candles[-80:] if len(candles) >= 80 else candles
    if is_flat_market(window):
        return None, "flat_low_volatility"

    closes = [c["close"] for c in window]
    bar = window[-1]
    price = bar["close"]

    ema9 = calc_ema_aligned(closes, 9)
    ema21 = calc_ema_aligned(closes, 21)
    ema50 = calc_ema_aligned(closes, 50)
    rsi14 = calc_rsi_aligned(closes, 14)
    macd_line, signal_line, hist_line = calc_macd_aligned(closes, 12, 26, 9)
    bb_upper, bb_mid, bb_lower = calc_bollinger_aligned(closes, 20, 2.0)
    stoch_k, stoch_d = calc_stochastic_aligned(window, 14, 3, 3)
    adx14, plus_di14, minus_di14 = calc_dmi_adx_aligned(window, 14)

    if any(
        x is None for x in (
            ema9[-1], ema21[-1], ema50[-1], rsi14[-1],
            macd_line[-1], signal_line[-1], hist_line[-1],
            bb_upper[-1], bb_mid[-1], bb_lower[-1],
            stoch_k[-1], stoch_d[-1], adx14[-1], plus_di14[-1], minus_di14[-1]
        )
    ):
        return None, "indicators unavailable"

    bb_span = max(bb_upper[-1] - bb_lower[-1], 1e-12)
    bb_pos = (price - bb_lower[-1]) / bb_span
    rsi_val = rsi14[-1]
    sk = stoch_k[-1]
    sd = stoch_d[-1]
    adx_val = adx14[-1]
    pdi_val = plus_di14[-1]
    mdi_val = minus_di14[-1]

    if adx_val < MIN_ADX:
        return None, f"adx={adx_val:.1f} < {MIN_ADX:.1f}"

    def build_for_direction(direction):
        if not passes_ema50_key(price, ema50[-1], direction):
            return None, f"{direction.lower()}_ema50_block"
        if not passes_pullback_rule(window, ema9[-1], ema21[-1], direction):
            return None, f"{direction.lower()}_no_pullback"
        if not passes_doji_lock_rule(window, bar):
            return None, f"{direction.lower()}_doji_lock"
        if not passes_wick_rejection_rule(bar, direction):
            return None, f"{direction.lower()}_wick_rejection"

        passed = 0
        score = 0

        if direction == "CALL":
            # 1. EMA 9/21
            if ema9[-1] > ema21[-1]:
                passed += 1
                score += 2
            else:
                return None, "call_ema_against"

            # 2. MACD
            if macd_line[-1] > signal_line[-1] and hist_line[-1] > 0:
                passed += 1
                score += 2
            else:
                return None, "call_macd_against"

            # 3. RSI (14)
            if 48.0 <= rsi_val <= 70.0:
                passed += 1
                score += 2
            else:
                return None, "call_rsi_against"

            # 4. Bollinger Bands (anile si vote kont CALL)
            if price > bb_mid[-1] and bb_pos <= 0.85:
                passed += 1
                score += 2
            else:
                return None, "call_bb_against"

            # 5. Stochastique (anile si vote kont CALL)
            if sk > sd and 25.0 <= sk <= 78.0:
                passed += 1
                score += 2
            else:
                return None, "call_stoch_against"

            # 6. ADX +DI/-DI
            if pdi_val > mdi_val:
                passed += 1
                score += 2
            else:
                return None, "call_dmi_against"

        elif direction == "PUT":
            # 1. EMA 9/21
            if ema9[-1] < ema21[-1]:
                passed += 1
                score += 2
            else:
                return None, "put_ema_against"

            # 2. MACD
            if macd_line[-1] < signal_line[-1] and hist_line[-1] < 0:
                passed += 1
                score += 2
            else:
                return None, "put_macd_against"

            # 3. RSI (14)
            if 30.0 <= rsi_val <= 52.0:
                passed += 1
                score += 2
            else:
                return None, "put_rsi_against"

            # 4. Bollinger Bands (anile si vote kont PUT)
            if price < bb_mid[-1] and bb_pos >= 0.15:
                passed += 1
                score += 2
            else:
                return None, "put_bb_against"

            # 5. Stochastique (anile si vote kont PUT)
            if sk < sd and 22.0 <= sk <= 75.0:
                passed += 1
                score += 2
            else:
                return None, "put_stoch_against"

            # 6. ADX +DI/-DI
            if mdi_val > pdi_val:
                passed += 1
                score += 2
            else:
                return None, "put_dmi_against"
        else:
            return None, "invalid_direction"

        if passed < MIN_STRATEGIES_PASS or score < MIN_STRONG_SCORE:
            return None, f"{direction.lower()}_not_6_of_6({passed}/6)"

        hist_win_pct, samples = compute_real_historical_win_rate(candles, direction, adx_val)
        if hist_win_pct is not None and hist_win_pct < MIN_REAL_WIN_PCT:
            return None, f"{direction.lower()}_hist_below_{MIN_REAL_WIN_PCT}%"

        pct = calc_real_strength_pct(passed, 6, score, hist_win_pct)
        sample_note = f" ({samples} trades)" if hist_win_pct is not None else ""

        return {
            "direction": direction,
            "score": score,
            "passed": passed,
            "total_strategies": 6,
            "pct": pct,
            "sample_note": sample_note,
            "adx": adx_val,
            "ref_quote": price,
            "candle_time": bar["time"]
        }, f"{direction}_6OF6 pct={pct}% score={score}"

    call_data, call_diag = build_for_direction("CALL")
    if call_data:
        return call_data, call_diag

    put_data, put_diag = build_for_direction("PUT")
    if put_data:
        return put_data, put_diag

    return None, f"{call_diag} | {put_diag}"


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
    return hist[-(CANDLE_LIMIT - 1):] + [live_bar]


def score_setup_quality(candles):
    if not candles or len(candles) < MIN_CANDLES:
        return 0.0

    window = candles[-80:] if len(candles) >= 80 else candles
    if is_flat_market(window):
        return 0.0

    sig, _ = evaluate_six_indicators(window)
    if sig is not None:
        return round(200.0 + float(sig["pct"]) + min(25.0, float(sig["adx"])), 2)

    closes = [c["close"] for c in window]
    ema9 = calc_ema_aligned(closes, 9)
    ema21 = calc_ema_aligned(closes, 21)
    ema50 = calc_ema_aligned(closes, 50)
    adx14, pdi14, mdi14 = calc_dmi_adx_aligned(window, 14)

    quality = 0.0
    price = window[-1]["close"]
    if ema9[-1] is not None and ema21[-1] is not None:
        if ema9[-1] > ema21[-1] or ema9[-1] < ema21[-1]:
            quality += 20.0
    if ema50[-1] is not None and ema9[-1] is not None and ema21[-1] is not None:
        if (ema9[-1] > ema21[-1] and price >= ema50[-1]) or (ema9[-1] < ema21[-1] and price <= ema50[-1]):
            quality += 20.0
    if adx14[-1] is not None and adx14[-1] >= MIN_ADX:
        quality += min(35.0, adx14[-1])
    if pdi14[-1] is not None and mdi14[-1] is not None:
        quality += min(15.0, abs(pdi14[-1] - mdi14[-1]) * 0.5)

    return round(quality, 2)


# =====================================================
# 5. MESAJ TELEGRAM SENP & VERIFIKASYON OTCHARTS 60S
# =====================================================
def format_signal_message(pair, entry_time_str, signal_data, entry_quote=None):
    emoji = "🟢" if signal_data["direction"] == "CALL" else "🔴"
    quote_str = format_price(entry_quote) if entry_quote is not None else format_price(signal_data["ref_quote"])
    return (
        f"🤖 {VERSION} — STRONG (6/6)\n"
        f"{emoji} {signal_data['direction']} | {pair}\n"
        f"📊 {signal_data['pct']}%{signal_data['sample_note']} | {signal_data['passed']}/{signal_data['total_strategies']} estrateji pase\n"
        f"🎯 Kot: {quote_str}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)"
    )


def handle_otcharts_60s_result(pair, payout, is_win, entry_quote, exit_quote, send_fn):
    if is_win:
        msg = (
            f"✅ WIN | {pair} (+{payout:.0f}%)\n"
            f"{format_price(entry_quote)} -> {format_price(exit_quote)}"
        )
    else:
        msg = (
            f"❌ LOSS | {pair}\n"
            f"{format_price(entry_quote)} -> {format_price(exit_quote)}"
        )
    send_fn(msg)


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
            item = futures[future]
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

    log(f"Scanning 4 pairs ({', '.join(symbols)}) silently until one pair triggers...")
    response = api_get("/v1/stream", params=params, stream=True)

    connected_symbols = set()
    last_prices = {}
    signals_sent = 0
    locked_order = None
    staged_setups = {}
    cancel_cooldown_until = 0.0
    active_trade = None
    event_name = ""

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()

            if active_trade is not None:
                if active_trade["entry_price"] is None and now >= active_trade["entry_time"] and active_trade["last_price"] is not None:
                    active_trade["entry_price"] = active_trade["last_price"]
                    log(f"{active_trade['symbol']}: Entry price at entry time -> {format_price(active_trade['entry_price'])}")

                if now >= active_trade["expiry_time"]:
                    finalize_pending_trade(active_trade, last_prices)
                    return "stop"

            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                log("Single signal completed. Stopping bot.")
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
            now = datetime.now(USER_TZ).timestamp()

            if active_trade is not None:
                if symbol == active_trade["symbol"]:
                    active_trade["last_price"] = price
                    if active_trade["entry_price"] is None and now >= active_trade["entry_time"]:
                        active_trade["entry_price"] = price
                        log(f"{symbol}: Entry price at entry time -> {format_price(price)}")

                if now >= active_trade["expiry_time"]:
                    finalize_pending_trade(active_trade, last_prices)
                    return "stop"
                continue

            if signals_sent >= MAX_SIGNALS_PER_RUN:
                log("Single signal limit reached. Stopping bot.")
                return "stop"

            bucket = (feed_time // TIMEFRAME) * TIMEFRAME

            if symbol not in current_bars:
                histories[symbol] = [c for c in histories.get(symbol, []) if c["time"] < bucket]
                current_bars[symbol] = {
                    "time": bucket, "open": price, "high": price, "low": price, "close": price
                }
                continue

            current = current_bars[symbol]

            if bucket > current["time"]:
                if locked_order is not None and locked_order["symbol"] == symbol and locked_order["bar_time"] == current["time"]:
                    log(f"{symbol}: Locked setup expired at bar close without final confirmation. Releasing lock.")
                    send_cancelled_pair_alert(symbol, "bouji fèmen")
                    locked_order = None
                    cancel_cooldown_until = now + CANCEL_COOLDOWN_SEC

                clean_bar = {
                    "time": current["time"],
                    "open": current["open"],
                    "high": current["high"],
                    "low": current["low"],
                    "close": current["close"]
                }
                histories.setdefault(symbol, []).append(clean_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]

                current_bars[symbol] = {
                    "time": bucket, "open": price, "high": price, "low": price, "close": price
                }
                current = current_bars[symbol]
            else:
                current["high"] = max(current["high"], price)
                current["low"] = min(current["low"], price)
                current["close"] = price

            seconds_left_in_bar = (current["time"] + TIMEFRAME) - feed_time

            if locked_order is None and now >= cancel_cooldown_until and seconds_left_in_bar > CONFIRM_WINDOW_MAX:
                last_eval_ts = staged_setups.get(symbol, 0)
                if now - last_eval_ts >= 3.0:
                    staged_setups[symbol] = now
                    window = build_live_window(symbol, histories, current)
                    if len(window) >= MIN_CANDLES:
                        signal_data, diag = evaluate_six_indicators(window)
                        if signal_data:
                            entry_ts = compute_utc5_entry_timestamp(seconds_left_in_bar)
                            entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
                            sec_left = max(1, int(round(seconds_left_in_bar)))
                            payout = payout_map.get(symbol, MIN_PAYOUT)
                            locked_order = {
                                "symbol": symbol,
                                "payout": payout,
                                "bar_time": current["time"],
                                "direction": signal_data["direction"],
                                "entry_ts": entry_ts,
                                "entry_time_str": entry_time_str
                            }
                            send_pre_signal_pair_alert(symbol, sec_left)
                            log(f"{symbol}: PRE-ALERTED ({sec_left}s) | {diag}")

            if locked_order is not None and symbol != locked_order["symbol"]:
                continue

            if CONFIRM_WINDOW_MIN <= seconds_left_in_bar <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                if locked_order is None and now < cancel_cooldown_until:
                    continue
                current["final_verified"] = True
                window = build_live_window(symbol, histories, current)
                if len(window) >= MIN_CANDLES:
                    signal_data, diag = evaluate_six_indicators(window)
                    if signal_data:
                        payout = payout_map.get(symbol, MIN_PAYOUT)
                        entry_ts = compute_utc5_entry_timestamp(seconds_left_in_bar)
                        entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
                        sec_left = max(1, int(round(seconds_left_in_bar)))

                        if locked_order is None:
                            send_pre_signal_pair_alert(symbol, sec_left)

                        msg = format_signal_message(
                            symbol,
                            entry_time_str,
                            signal_data,
                            entry_quote=price
                        )
                        if send_telegram_fn(msg):
                            signals_sent += 1
                            active_trade = {
                                "symbol": symbol,
                                "payout": payout,
                                "direction": signal_data["direction"],
                                "entry_time": entry_ts,
                                "expiry_time": entry_ts + EXPIRATION,
                                "entry_price": None,
                                "last_price": price
                            }
                            locked_order = None
                            log(f"{symbol}: SENT 6/6 SIGNAL {signal_data['direction']} -> {entry_time_str} | {diag}")
                    else:
                        if locked_order is not None and locked_order["symbol"] == symbol:
                            log(f"{symbol}: Cancelled at 2-3s check ({diag}). Cooling down {CANCEL_COOLDOWN_SEC}s.")
                            send_cancelled_pair_alert(symbol, "2-3s pa pase")
                            locked_order = None
                            cancel_cooldown_until = now + CANCEL_COOLDOWN_SEC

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
    log("Scanning 4 pairs silently: " + ", ".join(f"{x['symbol']}(score={x['setup_score']})" for x in top_pairs))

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
                log(f"Reducing stream batch to {active_limit} pairs and retrying...")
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
