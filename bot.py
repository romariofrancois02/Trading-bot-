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
# ROMARIO EMA20-50 v4.0 — M1 CHART | 2:00 / 3:00 EXPIRY
# Rèsèt Egzak (tout lòt estrateji efase):
#  - EMA 20 (Rapid) & EMA 50 (Tandans) separe
#  - ADX (14) ant 25 ak 40
#  - Pullback 1-2 bouji opoze touche EMA 20 san kase EMA 50
#  - RSI (14): CALL [45..60], PUT [40..55]
#  - Deklanchè: Premye bouji aliyen fèmen sou lòt bò EMA 20
#
# Telegram voye sèlman:
#  - ⚡ PREPARE (avèk Konfidans %)
#  - Siyal Final (CALL / PUT pou 2 oswa 3 minit)
#  - ✅ WIN (lè estimasyon pri a montre li genyen)
# Manual alerts only. No automatic trading.
# =====================================================
VERSION = "ROMARIO EMA20-50 v4.0"
BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60
EXPIRATION_MINUTES = 2          # Mete 2 oswa 3 (2:00 oswa 3:00 expiry)
EXPIRATION = EXPIRATION_MINUTES * 60
MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 360
MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 180
CANDLE_LIMIT = 120
MIN_CANDLES = 65

# Exact indicator parameters
EMA_FAST_PERIOD = 20
EMA_SLOW_PERIOD = 50
RSI_PERIOD = 14
ADX_PERIOD = 14

ADX_MIN = 25.0
ADX_MAX = 40.0

RSI_CALL_MIN = 45.0
RSI_CALL_MAX = 60.0
RSI_PUT_MIN = 40.0
RSI_PUT_MAX = 55.0

MIN_EMA_SEPARATION_RATIO = 0.0004   # 2 liy yo separe (yo pa kole ansanm)
EMA_TOUCH_TOLERANCE = 0.0008       # Bouji pullback la vin touche EMA 20
MAX_PULLBACK_CANDLES = 2           # 1 oswa 2 bouji pullback

PREPARE_MIN_CONFIDENCE = 75.0
FINAL_MIN_CONFIDENCE = 80.0
ALLOW_CRYPTO_STOCK_OTC = False

# Timing (seconds before M1 candle close)
PREPARE_MAX_SEC = 10.0
PREPARE_MIN_SEC = 4.0
CONFIRM_MAX_SEC = 2.0
CONFIRM_MIN_SEC = 0.0

# Telegram visibility (PREPARE, FINAL, WIN only)
SEND_PREPARE_TELEGRAM = True
SEND_FINAL_TELEGRAM = True
SEND_WIN_TELEGRAM = True
SEND_LOSS_TELEGRAM = False
SEND_CANCELLED_TELEGRAM = False

# Pair filters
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
            "User-Agent": "RomarioEMA20-50/4.0",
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
        return False, "cooldown"
    if sent_candles.get(pair) == entry_time:
        return False, "duplicate"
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


def send_prepare_alert(symbol, payout, entry_time_str, sec_left, direction, confidence):
    if not SEND_PREPARE_TELEGRAM:
        return False
    msg = (
        f"⚡ PREPARE {direction} | {format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"📈 Konfidans: {confidence:.1f}%\n"
        f"⏱️ Ekspirasyon: {EXPIRATION_MINUTES} min | Next Candle: {entry_time_str} UTC-5 ({int(max(1, sec_left))}s rete)"
    )
    return send_telegram_fn(msg)


def send_final_signal_alert(pair, payout, entry_time_str, signal_data, entry_quote=None):
    if not SEND_FINAL_TELEGRAM:
        return False
    direction = signal_data["direction"]
    emoji = "🟢" if direction == "CALL" else "🔴"
    quote = entry_quote if entry_quote is not None else signal_data["ref_quote"]
    msg = (
        f"🤖 {VERSION}\n"
        f"{emoji} {direction} | {format_display_pair(pair)} ({payout:.0f}%)\n"
        f"📈 Konfidans: {signal_data['confidence']:.1f}%\n"
        f"🎯 Kot: {format_price(quote)}\n"
        f"⏱️ Ekspirasyon: {EXPIRATION_MINUTES} min ({EXPIRATION}s)\n"
        f"⏭️ Next Candle: {entry_time_str} (UTC-5)"
    )
    return send_telegram_fn(msg)


def handle_trade_result(pair, payout, is_win, entry_price, exit_price, signal_data=None):
    display = format_display_pair(pair)
    conf_txt = f" | Konfidans: {signal_data['confidence']:.1f}%" if signal_data else ""
    if is_win:
        log(f"WIN {display}: {format_price(entry_price)} -> {format_price(exit_price)}{conf_txt}")
        if SEND_WIN_TELEGRAM:
            msg = (
                f"✅ WIN | {display} ({EXPIRATION_MINUTES} min)\n"
                f"📈 Konfidans: {signal_data['confidence']:.1f}%\n" if signal_data else f"✅ WIN | {display}\n"
            )
            if signal_data:
                msg = (
                    f"✅ WIN | {display} ({EXPIRATION_MINUTES} min)\n"
                    f"📈 Konfidans: {signal_data['confidence']:.1f}%\n"
                    f"🎯 {format_price(entry_price)} → {format_price(exit_price)}"
                )
            else:
                msg = f"✅ WIN | {display} | {format_price(entry_price)} → {format_price(exit_price)}"
            send_telegram_fn(msg)
    else:
        register_loss(pair)
        log(f"LOSS {display}: {format_price(entry_price)} -> {format_price(exit_price)}{conf_txt} (30m cooldown)")
        if SEND_LOSS_TELEGRAM:
            send_telegram_fn(f"❌ LOSS | {display} | {format_price(entry_price)} → {format_price(exit_price)}")


# =====================================================
# INDICATORS: EMA 20, EMA 50, RSI 14, ADX 14
# =====================================================
def compute_ema_series(values, period):
    if not values or len(values) < period:
        return []
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / float(period)
    series = [ema]
    for v in values[period:]:
        ema = (v - ema) * k + ema
        series.append(ema)
    return series


def compute_rsi_last(closes, period=RSI_PERIOD):
    if not closes or len(closes) <= period:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    avg_g = sum(gains[:period]) / float(period)
    avg_l = sum(losses[:period]) / float(period)
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / float(period)
        avg_l = (avg_l * (period - 1) + losses[i]) / float(period)
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return 100.0 - (100.0 / (1.0 + rs))


def compute_adx_last(candles, period=ADX_PERIOD):
    if len(candles) < (period * 2) + 1:
        return None
    trs, plus_dms, minus_dms = [], [], []
    for i in range(1, len(candles)):
        prev = candles[i - 1]
        cur = candles[i]
        up_move = cur["high"] - prev["high"]
        down_move = prev["low"] - cur["low"]

        plus_dm = up_move if (up_move > down_move and up_move > 0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0) else 0.0
        tr = max(
            cur["high"] - cur["low"],
            abs(cur["high"] - prev["close"]),
            abs(cur["low"] - prev["close"])
        )
        trs.append(tr)
        plus_dms.append(plus_dm)
        minus_dms.append(minus_dm)

    if len(trs) < period:
        return None

    sm_tr = sum(trs[:period])
    sm_plus = sum(plus_dms[:period])
    sm_minus = sum(minus_dms[:period])
    dxs = []

    def calc_dx(atr_s, p_s, m_s):
        if atr_s <= 0:
            return 0.0
        plus_di = 100.0 * (p_s / atr_s)
        minus_di = 100.0 * (m_s / atr_s)
        denom = plus_di + minus_di
        if denom <= 0:
            return 0.0
        return 100.0 * abs(plus_di - minus_di) / denom

    dxs.append(calc_dx(sm_tr, sm_plus, sm_minus))
    for i in range(period, len(trs)):
        sm_tr = sm_tr - (sm_tr / float(period)) + trs[i]
        sm_plus = sm_plus - (sm_plus / float(period)) + plus_dms[i]
        sm_minus = sm_minus - (sm_minus / float(period)) + minus_dms[i]
        dxs.append(calc_dx(sm_tr, sm_plus, sm_minus))

    if len(dxs) < period:
        return None
    adx = sum(dxs[:period]) / float(period)
    for dx in dxs[period:]:
        adx = ((adx * (period - 1)) + dx) / float(period)
    return adx


def is_red_candle(c):
    return c["close"] < c["open"]


def is_green_candle(c):
    return c["close"] > c["open"]


def evaluate_ema20_50_setup(candles, symbol=None, next_candle_time=None, is_prepare=False):
    """
    Evaluates the exact 2-3 min M1 setup:
    - EMA 20 vs EMA 50 clear separation
    - ADX (14) between 25 and 40
    - Pullback of 1-2 opposite candles touching EMA 20 without breaking EMA 50
    - RSI (14) in range
    - Trigger candle closed on the right side of EMA 20
    """
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"
    if symbol and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    closes = [c["close"] for c in candles]
    ema20_s = compute_ema_series(closes, EMA_FAST_PERIOD)
    ema50_s = compute_ema_series(closes, EMA_SLOW_PERIOD)
    if not ema20_s or not ema50_s:
        return None, "no_ema"

    n = min(len(ema20_s), len(ema50_s), len(candles))
    bars = candles[-n:]
    e20 = ema20_s[-n:]
    e50 = ema50_s[-n:]

    rsi = compute_rsi_last(closes, RSI_PERIOD)
    adx = compute_adx_last(candles, ADX_PERIOD)
    if rsi is None or adx is None:
        return None, "no_rsi_or_adx"

    if not (ADX_MIN < adx < ADX_MAX):
        return None, f"adx={adx:.1f}_out_of_25_40"

    last_bar = bars[-1]
    last_e20 = e20[-1]
    last_e50 = e50[-1]
    if last_e50 <= 0 or last_e20 <= 0:
        return None, "invalid_ema"

    sep_ratio = abs(last_e20 - last_e50) / last_e50
    if sep_ratio < MIN_EMA_SEPARATION_RATIO:
        return None, "ema20_ema50_too_close"

    # Check CALL setup
    if last_e20 > last_e50 and is_green_candle(last_bar) and last_bar["close"] > last_e20:
        if not (RSI_CALL_MIN <= rsi <= RSI_CALL_MAX):
            return None, f"call_rsi={rsi:.1f}_out_of_45_60"

        # Look back over prior candles for 1-2 red pullback candles touching EMA 20
        prior_bars = bars[:-1]
        prior_e20 = e20[:-1]
        prior_e50 = e50[:-1]

        pullback_count = 0
        touched_ema20 = False
        broke_ema50 = False

        # Scan up to last 4 bars before trigger for the pullback leg
        start_idx = max(0, len(prior_bars) - 4)
        for idx in range(start_idx, len(prior_bars)):
            b = prior_bars[idx]
            b_e20 = prior_e20[idx]
            b_e50 = prior_e50[idx]
            if b["low"] <= b_e50 * (1.0 - EMA_TOUCH_TOLERANCE) or b["close"] < b_e50:
                broke_ema50 = True
                break
            if is_red_candle(b):
                pullback_count += 1
                if b["high"] >= b_e20 * (1.0 - EMA_TOUCH_TOLERANCE) and b["low"] <= b_e20 * (1.0 + EMA_TOUCH_TOLERANCE):
                    touched_ema20 = True

        # Also allow last bar low to touch EMA 20 on bounce
        if last_bar["low"] <= last_e20 * (1.0 + EMA_TOUCH_TOLERANCE):
            touched_ema20 = True
        if last_bar["low"] < last_e50 * (1.0 - EMA_TOUCH_TOLERANCE):
            broke_ema50 = True

        if broke_ema50:
            return None, "call_broke_ema50"
        if not (1 <= pullback_count <= MAX_PULLBACK_CANDLES + 1):
            return None, f"call_pullback_count={pullback_count}"
        if not touched_ema20:
            return None, "call_no_ema20_touch"

        # Confidence calculation based on ADX strength, EMA separation, RSI sweet spot, and candle body
        adx_score = max(0.0, min(1.0, (adx - ADX_MIN) / (ADX_MAX - ADX_MIN)))
        sep_score = max(0.0, min(1.0, sep_ratio / 0.0025))
        rsi_center_dist = abs(rsi - 52.5) / 7.5
        rsi_score = max(0.0, min(1.0, 1.0 - rsi_center_dist))
        rng = max(1e-12, last_bar["high"] - last_bar["low"])
        body_score = max(0.0, min(1.0, abs(last_bar["close"] - last_bar["open"]) / rng))

        conf = 74.0 + (adx_score * 8.0) + (sep_score * 7.0) + (rsi_score * 5.0) + (body_score * 4.0)
        conf = round(max(0.0, min(98.5, conf)), 1)

        min_conf = PREPARE_MIN_CONFIDENCE if is_prepare else FINAL_MIN_CONFIDENCE
        if conf < min_conf:
            return None, f"call_conf={conf:.1f}%<{min_conf:.1f}%"

        return {
            "direction": "CALL",
            "confidence": conf,
            "ref_quote": last_bar["close"],
        }, f"CALL conf={conf:.1f}% adx={adx:.1f} rsi={rsi:.1f}"

    # Check PUT setup
    if last_e20 < last_e50 and is_red_candle(last_bar) and last_bar["close"] < last_e20:
        if not (RSI_PUT_MIN <= rsi <= RSI_PUT_MAX):
            return None, f"put_rsi={rsi:.1f}_out_of_40_55"

        prior_bars = bars[:-1]
        prior_e20 = e20[:-1]
        prior_e50 = e50[:-1]

        pullback_count = 0
        touched_ema20 = False
        broke_ema50 = False

        start_idx = max(0, len(prior_bars) - 4)
        for idx in range(start_idx, len(prior_bars)):
            b = prior_bars[idx]
            b_e20 = prior_e20[idx]
            b_e50 = prior_e50[idx]
            if b["high"] >= b_e50 * (1.0 + EMA_TOUCH_TOLERANCE) or b["close"] > b_e50:
                broke_ema50 = True
                break
            if is_green_candle(b):
                pullback_count += 1
                if b["low"] <= b_e20 * (1.0 + EMA_TOUCH_TOLERANCE) and b["high"] >= b_e20 * (1.0 - EMA_TOUCH_TOLERANCE):
                    touched_ema20 = True

        if last_bar["high"] >= last_e20 * (1.0 - EMA_TOUCH_TOLERANCE):
            touched_ema20 = True
        if last_bar["high"] > last_e50 * (1.0 + EMA_TOUCH_TOLERANCE):
            broke_ema50 = True

        if broke_ema50:
            return None, "put_broke_ema50"
        if not (1 <= pullback_count <= MAX_PULLBACK_CANDLES + 1):
            return None, f"put_pullback_count={pullback_count}"
        if not touched_ema20:
            return None, "put_no_ema20_touch"

        adx_score = max(0.0, min(1.0, (adx - ADX_MIN) / (ADX_MAX - ADX_MIN)))
        sep_score = max(0.0, min(1.0, sep_ratio / 0.0025))
        rsi_center_dist = abs(rsi - 47.5) / 7.5
        rsi_score = max(0.0, min(1.0, 1.0 - rsi_center_dist))
        rng = max(1e-12, last_bar["high"] - last_bar["low"])
        body_score = max(0.0, min(1.0, abs(last_bar["close"] - last_bar["open"]) / rng))

        conf = 74.0 + (adx_score * 8.0) + (sep_score * 7.0) + (rsi_score * 5.0) + (body_score * 4.0)
        conf = round(max(0.0, min(98.5, conf)), 1)

        min_conf = PREPARE_MIN_CONFIDENCE if is_prepare else FINAL_MIN_CONFIDENCE
        if conf < min_conf:
            return None, f"put_conf={conf:.1f}%<{min_conf:.1f}%"

        return {
            "direction": "PUT",
            "confidence": conf,
            "ref_quote": last_bar["close"],
        }, f"PUT conf={conf:.1f}% adx={adx:.1f} rsi={rsi:.1f}"

    return None, "no_ema20_50_trigger"


def score_pair(candles):
    if len(candles) < MIN_CANDLES:
        return 0.0
    setup, _ = evaluate_ema20_50_setup(candles, is_prepare=True)
    if setup:
        return round(100.0 + setup["confidence"], 2)
    closes = [c["close"] for c in candles]
    e20 = compute_ema_series(closes, EMA_FAST_PERIOD)
    e50 = compute_ema_series(closes, EMA_SLOW_PERIOD)
    adx = compute_adx_last(candles, ADX_PERIOD)
    if not e20 or not e50 or adx is None:
        return 10.0
    sep = abs(e20[-1] - e50[-1]) / max(1e-9, e50[-1])
    adx_bonus = 25.0 if (ADX_MIN < adx < ADX_MAX) else 0.0
    return round(30.0 + adx_bonus + min(35.0, sep * 15000.0), 2)


# =====================================================
# OTCHARTS STREAM & SESSION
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
            })
        except (KeyError, TypeError, ValueError):
            continue
    parsed.sort(key=lambda x: x["time"])
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


def download_histories(eligible):
    histories, ranked = {}, []
    log(f"Scanning {len(eligible)} OTC pairs (payout >= {MIN_PAYOUT:.0f}%)")
    def fetch(item):
        candles = get_candles(item["symbol"])
        row = dict(item)
        row["setup_score"] = score_pair(candles) if candles else 0.0
        return row, candles
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch, item): item for item in eligible}
        for future in as_completed(futures):
            try:
                row, candles = future.result()
                if candles:
                    histories[row["symbol"]] = candles
                    ranked.append(row)
            except Exception as exc:
                log(f"History error {futures[future]['symbol']}: {exc}")
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return histories, ranked


def refresh_pairs(eligible, histories):
    ranked = []
    for item in eligible:
        sym = item["symbol"]
        try:
            candles = get_candles(sym)
            if candles:
                histories[sym] = candles
                row = dict(item)
                row["setup_score"] = score_pair(candles)
                ranked.append(row)
        except Exception as exc:
            log(f"Refresh error {sym}: {exc}")
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked or None


def build_window(symbol, histories, cur_bar):
    hist = [c for c in histories.get(symbol, []) if c["time"] < cur_bar["time"]]
    return hist[-(CANDLE_LIMIT - 1):] + [dict(cur_bar)]


def finalize_trade(pending, last_prices):
    sym = pending["symbol"]
    entry = pending.get("entry_price")
    exit_p = pending.get("last_price") or last_prices.get(sym)
    if entry is None or exit_p is None:
        return
    is_win = (pending["direction"] == "CALL" and exit_p > entry) or (pending["direction"] == "PUT" and exit_p < entry)
    handle_trade_result(sym, pending["payout"], is_win, entry, exit_p, pending.get("signal_data"))


def run_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored]
    payout_map = {x["symbol"]: x["payout"] for x in monitored}
    response = api_get("/v1/stream", params={"venue": VENUE, "symbol": ",".join(symbols)}, stream=True)
    connected = set()
    last_prices = {}
    signals_sent = 0
    locked = None
    staged_at = {}
    active_trade = None
    event_name = ""

    def emit_final(sym, bar_time, quote, signal_data):
        nonlocal signals_sent, active_trade, locked
        entry_ts = compute_entry_timestamp(bar_time)
        allowed, reason = can_send_signal(sym, entry_ts, commit=False)
        if not allowed:
            log(f"{sym}: blocked ({reason})")
            return False
        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        if not send_final_signal_alert(sym, payout_map.get(sym, MIN_PAYOUT), entry_str, signal_data, quote):
            return False
        can_send_signal(sym, entry_ts, commit=True)
        signals_sent += 1
        active_trade = {
            "symbol": sym,
            "payout": payout_map.get(sym, MIN_PAYOUT),
            "direction": signal_data["direction"],
            "entry_time": entry_ts,
            "expiry_time": entry_ts + EXPIRATION,
            "entry_price": None,
            "last_price": quote,
            "signal_data": signal_data,
        }
        locked = None
        log(f"FINAL {sym} {signal_data['direction']} conf={signal_data['confidence']:.1f}% expiry={EXPIRATION_MINUTES}m next={entry_str}")
        return True

    log("Monitoring: " + ", ".join(symbols))
    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()
            if active_trade and now >= active_trade["expiry_time"] + 3:
                finalize_trade(active_trade, last_prices)
                return "stop"
            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"
            if active_trade is None and locked is None and time.time() - last_scan_time >= RESCAN_INTERVAL:
                return "rescan"
            if active_trade is None and locked is None and now >= deadline:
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
                connected = set(data.get("symbols", []))
                continue
            if event_name != "tick":
                continue
            sym = data.get("symbol")
            if connected and sym not in connected:
                continue
            try:
                price = float(data["price"])
                feed_time = normalize_ts(data["time"])
            except (KeyError, TypeError, ValueError):
                continue
            last_prices[sym] = price

            if active_trade:
                if sym == active_trade["symbol"]:
                    active_trade["last_price"] = price
                    if active_trade["entry_price"] is None and feed_time >= active_trade["entry_time"]:
                        active_trade["entry_price"] = price
                    if feed_time >= active_trade["expiry_time"]:
                        finalize_trade(active_trade, last_prices)
                        return "stop"
                continue

            bucket = (feed_time // TIMEFRAME) * TIMEFRAME
            if sym not in current_bars:
                hist = histories.get(sym, [])
                matching = [c for c in hist if c["time"] == bucket]
                histories[sym] = [c for c in hist if c["time"] < bucket]
                if matching:
                    base = matching[-1]
                    current_bars[sym] = {
                        "time": bucket, "open": base["open"],
                        "high": max(base["high"], price), "low": min(base["low"], price), "close": price
                    }
                else:
                    current_bars[sym] = {"time": bucket, "open": price, "high": price, "low": price, "close": price}
                continue

            cur = current_bars[sym]
            if bucket > cur["time"]:
                closed = dict(cur)
                histories.setdefault(sym, []).append(closed)
                histories[sym] = histories[sym][-CANDLE_LIMIT:]
                if locked and locked["symbol"] == sym and locked["bar_time"] == closed["time"]:
                    sig, diag = evaluate_ema20_50_setup(histories[sym], sym, compute_entry_timestamp(closed["time"]), is_prepare=False)
                    if sig:
                        if emit_final(sym, closed["time"], price, sig):
                            active_trade["entry_price"] = price
                    else:
                        log(f"Cancelled {sym} ({locked['direction']}): {diag}")
                        locked = None
                current_bars[sym] = {"time": bucket, "open": price, "high": price, "low": price, "close": price}
                cur = current_bars[sym]
                if active_trade:
                    continue
            else:
                cur["high"] = max(cur["high"], price)
                cur["low"] = min(cur["low"], price)
                cur["close"] = price

            sec_left = (cur["time"] + TIMEFRAME) - feed_time

            if locked is None and PREPARE_MIN_SEC <= sec_left <= PREPARE_MAX_SEC:
                if now - staged_at.get(sym, 0) >= 2:
                    staged_at[sym] = now
                    best_prep, best_sym, best_cur = None, None, None
                    for item in monitored:
                        s_code = item["symbol"]
                        c_bar = current_bars.get(s_code)
                        if not c_bar:
                            continue
                        s_left = (c_bar["time"] + TIMEFRAME) - feed_time
                        if not (PREPARE_MIN_SEC <= s_left <= PREPARE_MAX_SEC):
                            continue
                        win = build_window(s_code, histories, c_bar)
                        cand, _ = evaluate_ema20_50_setup(win, s_code, compute_entry_timestamp(c_bar["time"]), is_prepare=True)
                        if cand and (best_prep is None or cand["confidence"] > best_prep["confidence"]):
                            best_prep, best_sym, best_cur = cand, s_code, c_bar
                    if best_prep and best_sym and best_cur and can_send_pre_alert(best_sym, best_cur["time"], commit=False):
                        can_send_pre_alert(best_sym, best_cur["time"], commit=True)
                        locked = {"symbol": best_sym, "bar_time": best_cur["time"], "direction": best_prep["direction"]}
                        entry_str = datetime.fromtimestamp(compute_entry_timestamp(best_cur["time"]), tz=USER_TZ).strftime("%I:%M:%S %p")
                        s_left_best = max(1.0, (best_cur["time"] + TIMEFRAME) - feed_time)
                        log(f"PREPARE {best_sym} {best_prep['direction']} conf={best_prep['confidence']:.1f}%")
                        send_prepare_alert(best_sym, payout_map.get(best_sym, MIN_PAYOUT), entry_str, s_left_best, best_prep["direction"], best_prep["confidence"])

            if locked and sym != locked["symbol"]:
                continue

            if CONFIRM_MIN_SEC <= sec_left <= CONFIRM_MAX_SEC and not cur.get("final_verified"):
                win = build_window(sym, histories, cur)
                sig, diag = evaluate_ema20_50_setup(win, sym, compute_entry_timestamp(cur["time"]), is_prepare=False)
                if sig:
                    cur["final_verified"] = True
                    emit_final(sym, cur["time"], price, sig)
                elif sec_left <= 0.6:
                    cur["final_verified"] = True
                    if locked and locked["symbol"] == sym:
                        log(f"Cancelled {sym} ({locked['direction']}): {diag}")
                        locked = None
    finally:
        response.close()
    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


def main():
    global last_scan_time
    log(f"{VERSION} starting | M1 | {EXPIRATION_MINUTES}m expiry")
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Missing OTCHARTS_API_KEY, TELEGRAM_TOKEN, or TELEGRAM_CHAT_ID")
        sys.exit(1)
    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS
    try:
        eligible = get_eligible_symbols()
    except Exception as exc:
        log(f"Symbols load failed: {exc}")
        sys.exit(0)
    if not eligible:
        log("No eligible OTC pairs")
        sys.exit(0)
    histories, ranked = download_histories(eligible)
    if not ranked:
        log("No candle history available")
        sys.exit(0)
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()
    log("Selected: " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in ranked[:active_limit]))
    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            status = run_stream(ranked[:active_limit], histories, current_bars, deadline)
            if status == "stop":
                break
            if status == "rescan":
                refreshed = refresh_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    current_bars.clear()
                last_scan_time = time.time()
                continue
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(min(7.0, max(2.0, deadline - datetime.now(USER_TZ).timestamp())))
        except StreamBadRequestError as exc:
            log(f"Stream 400: {exc}")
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
