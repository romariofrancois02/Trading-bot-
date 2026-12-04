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
# 1. PARAMÈT JENERAL - ROMARIO PRO (ADX >= 23 + IMPULSE PULLBACK + S/R 20, M1 60s, UTC-5)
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
MAX_SIGNALS_PER_RUN = 1         # Kanpe otomatikman aprè 1 sèl siyal
MAX_WAIT_SECONDS = 360          # Chèche yon opòtinite nan 6 minit max
MAX_STREAM_PAIRS = 5            # Siveye jiska 5 pè sou /v1/stream

# Paramèt endikatè & estrateji Pullback + S/R 20
EMA_PERIOD = 50
RSI_PERIOD = 14
ADX_PERIOD = 14

CALL_RSI_MIN = 42.0
CALL_RSI_MAX = 64.5             # Koupe pèt ki twò pre plafon an (tankou AMZN_otc a 65.9)
MIN_CONFIDENCE = 87             # Kenbe 87% pou pa bloke bon siyal tankou EUR/USD_otc

PUT_RSI_MIN = 34.0
PUT_RSI_MAX = 58.0

ADX_MIN = 24.0                  # Bloke tout mache mou (< 23.0)
SR_LOOKBACK = 20                # 20 dènye bouji ki fèmen pou Support/Resistance
SR_MARGIN_RATIO = 0.15          # Maj sekirite 15%

MAX_PULLBACK_BODY_MULT = 2.0    # Kò bouji a pa dwe > 2x mwayèn 5 dènye bouji yo
DOJI_BODY_RATIO = 0.25          # Règ 1: Blokaj Doji / bouji twò piti
EMA_TOUCH_BUFFER_RATIO = 0.15   # Règ 2: Distans minimòm ak liy EMA 50
PAIR_COOLDOWN_SECONDS = 180     # Règ 3: Tann omwen 3 minit (180s) sou menm pè a
LOSS_COOLDOWN_SECONDS = 3600    # Bloke yon pè pandan 60 minit (3600s) apre 1 LOSS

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
_pair_last_signal_ts = {}
pair_cooldown = {}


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
            "User-Agent": "RomarioProPullbackSR/4.0",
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


def register_loss(pair):
    """Bloke yon pè pandan 60 minit (3600s) apre 1 LOSS pou li pa ba ou 2 pèt youn apre lòt."""
    until_ts = time.time() + LOSS_COOLDOWN_SECONDS
    pair_cooldown[pair] = until_ts
    log(f"{pair}: LOSS registered -> blocked for {LOSS_COOLDOWN_SECONDS // 60} min (3600s).")


def get_pair_cooldown_remaining(symbol, now_ts):
    rem = 0.0
    blocked_until = pair_cooldown.get(symbol)
    if blocked_until is not None and blocked_until > now_ts:
        rem = max(rem, blocked_until - now_ts)

    last_ts = _pair_last_signal_ts.get(symbol)
    if last_ts is not None and (now_ts - last_ts) < PAIR_COOLDOWN_SECONDS:
        rem = max(rem, PAIR_COOLDOWN_SECONDS - (now_ts - last_ts))

    return rem


def is_pair_on_cooldown(symbol, now_ts):
    return get_pair_cooldown_remaining(symbol, now_ts) > 0


def mark_pair_signal_sent(symbol, now_ts):
    _pair_last_signal_ts[symbol] = now_ts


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
# 2. MESAJ TELEGRAM (FÒMIL ROMARIO PRO — ULTRA STRONG)
# =====================================================
def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction, rsi_val):
    display_pair = format_display_pair(symbol)
    msg = (
        f"⚡ PREPARE ({direction} | RSI: {rsi_val:.1f}): {display_pair} ({payout:.0f}%)\n"
        f"⏳ Siyal final nan ~{sec_left}s ({entry_time_str} UTC-5)"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    display_pair = format_display_pair(symbol)
    msg = f"❌ ANILE: {display_pair} ({direction}) — Pa konfime nan dènye segonn"
    return send_telegram_fn(msg)


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    display_pair = format_display_pair(pair)
    emoji = "🟢" if signal_data["direction"] == "CALL" else "🔴"
    quote_str = format_price(entry_quote) if entry_quote is not None else format_price(signal_data["ref_quote"])
    trend_label = "Haussier" if signal_data["direction"] == "CALL" else "Baissier"

    return (
        f"🤖 {VERSION} — ULTRA STRONG 💎\n"
        f"{emoji} {signal_data['direction']} | {display_pair} (Payout: {payout:.0f}%)\n"
        f"📊 Konfyans: {signal_data['win_prob']}% | {signal_data['passed_rules']}/{signal_data['total_rules']} estrateji pase ✅\n"
        f"📈 Tandans M1/M5: {trend_label} (ADX: {signal_data['adx']:.1f}) | RSI: {signal_data['rsi']:.1f} (Pullback)\n"
        f"🎯 Kot: {quote_str}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)"
    )


def handle_otcharts_60s_result(pair, payout, is_win, entry_quote, exit_quote, send_fn):
    display_pair = format_display_pair(pair)
    if is_win:
        msg = f"✅ WIN | {display_pair} (+{payout:.0f}%) | {format_price(entry_quote)} → {format_price(exit_quote)}"
    else:
        register_loss(pair)
        msg = f"❌ LOSS | {display_pair} | {format_price(entry_quote)} → {format_price(exit_quote)}"
    send_fn(msg)


# =====================================================
# 3. KALKIL EMA 50, RSI (14), AK ADX (14)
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


def calc_adx_latest(candles, period=ADX_PERIOD):
    n = len(candles)
    if n <= period * 2:
        return None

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

    def calc_dx(tr_v, p_v, m_v):
        if tr_v <= 1e-12:
            return 0.0
        p_di = 100.0 * (p_v / tr_v)
        m_di = 100.0 * (m_v / tr_v)
        di_sum = p_di + m_di
        return 0.0 if di_sum <= 1e-12 else (100.0 * abs(p_di - m_di) / di_sum)

    dx_vals.append(calc_dx(sm_tr, sm_plus, sm_minus))

    for i in range(period, len(tr_list)):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_plus = sm_plus - (sm_plus / period) + plus_dm_list[i]
        sm_minus = sm_minus - (sm_minus / period) + minus_dm_list[i]
        dx_vals.append(calc_dx(sm_tr, sm_plus, sm_minus))

    if len(dx_vals) < period:
        return None

    adx_val = sum(dx_vals[:period]) / period
    for pos in range(period, len(dx_vals)):
        adx_val = ((adx_val * (period - 1)) + dx_vals[pos]) / period

    return adx_val


# =====================================================
# 4. EVALYASYON PULLBACK + S/R 20 + IMPULSE + 3 RÈG SEKIRITE
# =====================================================
def check_pullback_setup(candles, rsi, adx, ema50, symbol=None, now_ts=None):
    """
    Verifye Pullback + Support/Resistance (20 dènye bouji yo) + Mouvman anvan Pullback la
    pou evite mache mou, mache ping-pong, ak antre nan fon/plafon.
    """
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    # Règ 3: Limit Siyal / Loss Cooldown
    if symbol is not None and now_ts is not None and is_pair_on_cooldown(symbol, now_ts):
        rem = int(max(1, get_pair_cooldown_remaining(symbol, now_ts)))
        return None, f"cooldown_active ({rem}s_left)"

    if rsi is None or adx is None or ema50 is None:
        return None, "indicators_unavailable"

    # 1. Bloke tout mache mou (< 23.0)
    if adx < ADX_MIN:
        return None, f"adx_too_low_{adx:.1f}"

    window = candles[-100:] if len(candles) >= 100 else candles
    if len(window) < max(SR_LOOKBACK + 2, 5):
        return None, "not_enough_sr_candles"

    # Kalkile Plafon (Highest High) ak Planche (Lowest Low) 20 dènye bouji yo
    recent_20 = window[-(SR_LOOKBACK + 1):-1]
    highest_20 = max(c["high"] for c in recent_20)
    lowest_20 = min
