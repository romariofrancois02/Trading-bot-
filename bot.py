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
# ROMARIO PRO — OTC M1 / EXPIRATION 60s
# Estrateji: Auto Chart + Levels+ + POC 30 + POC 120 + EMA 9/21
# Manual alerts only. No automatic trading.
# =====================================================
VERSION = "ROMARIO PRO OTC STOCKS + FOREX"
BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60
EXPIRATION = 60
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 540
MAX_STREAM_PAIRS = 5
BATCH_SCAN_SECONDS = 180
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 180
CANDLE_LIMIT = 150
MIN_CANDLES = 122

# --- 1. PARAMÈT CONFIG ---
MIN_PAYOUT = 85
MIN_VOTES = 3           # Egzije 3/5 estrateji dakò
ADX_MIN = 24.0
CALL_RSI_MIN, CALL_RSI_MAX = 42.0, 62.5
PUT_RSI_MIN, PUT_RSI_MAX = 38.5, 58.0

EXOTIC_BLACKLIST = set()
pair_cooldown = {}      # Pòz 60 minit apre 1 LOSS
LOSS_COOLDOWN_SECONDS = 3600

# Strategy settings
AUTO_CHART_LOOKBACK = 12
LEVELS_LOOKBACK = 40
POC30_PERIOD = 30
POC120_PERIOD = 120
POC_BINS = 24
LEVEL_TOUCH_TOLERANCE = 0.0015

# Pre-alert / confirmation timing
PRE_ALERT_MAX = 20.0
PRE_ALERT_MIN = 6.0
CONFIRM_WINDOW_MAX = 1.0
CONFIRM_WINDOW_MIN = 0.0

# Accept stocks/equities and all currency pairs (major and exotic).
# Crypto, indices and commodities are excluded when OTCharts identifies their class.
CURRENCY_CODES = {
    "USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "TRY", "ZAR",
    "MXN", "BRL", "PLN", "RUB", "INR", "CNH", "CNY", "THB", "HUF", "SEK",
    "NOK", "MYR", "SYP", "NGN", "IDR", "OMR", "PKR", "UAH", "JOD", "YER",
    "BDT", "DZD", "ARS", "COP", "EGP", "KES", "MAD", "PHP", "VND", "SGD",
    "HKD", "TWD", "KRW", "SAR", "AED", "QAR", "KWD", "ILS", "DKK", "CZK",
    "RON", "BGN", "HRK", "ISK"
}
CRYPTO_CODES = {
    "BTC", "ETH", "LTC", "XRP", "BCH", "ADA", "DOGE", "SOL", "DOT", "BNB",
    "AVAX", "TRX", "XLM", "ETC", "LINK", "SHIB", "TON", "NEAR", "ATOM"
}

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
            "User-Agent": "RomarioPro-5Strategy/1.0",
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


def is_pair_allowed(pair, payout):
    if pair in EXOTIC_BLACKLIST or payout < MIN_PAYOUT:
        return False
    if pair in pair_cooldown and time.time() < pair_cooldown[pair]:
        return False
    return True


def register_loss(pair):
    pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


def is_allowed_asset(item):
    """Allow equities/stocks and Forex currency pairs; reject other classes when known."""
    if isinstance(item, str):
        symbol = item.strip()
        metadata = {}
    elif isinstance(item, dict):
        symbol = str(item.get("symbol") or "").strip()
        metadata = item
    else:
        return False
    if not symbol:
        return False

    class_value = " ".join(
        str(metadata.get(key, ""))
        for key in ("asset_type", "assetClass", "asset_class", "category",
                    "type", "instrument_type", "kind", "market")
    ).lower()
    if class_value:
        if any(word in class_value for word in ("stock", "equity", "share")):
            return True
        if any(word in class_value for word in ("forex", "foreign exchange", "currency")):
            return True
        if any(word in class_value for word in
               ("crypto", "digital asset", "index", "indices", "commodity", "commodities")):
            return False

    base = symbol.upper().replace("_OTC", "").replace("-OTC", "")
    base = base.replace("/", "").replace("#", "").strip()
    if len(base) == 6 and base[:3] in CURRENCY_CODES and base[3:] in CURRENCY_CODES:
        return True
    if base.isalpha() and 1 <= len(base) <= 6 and base not in CRYPTO_CODES:
        return True
    return False


def compute_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


def can_send_signal(pair, entry_time, commit=False):
    now = time.time()
    if pair in pair_cooldown and now < pair_cooldown[pair]:
        return False, "pair_in_60m_cooldown"
    if sent_candles.get(pair) == entry_time:
        return False, "duplicate_candle_blocked"
    if commit:
        sent_candles[pair] = entry_time
    return True, "ok"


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


def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction):
    msg = (
        f"⚡ PREPARE {direction}: {format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"⏳ Siyal final ap tann konfimasyon. Antre prevwa: {entry_time_str} UTC-5"
        f" | {int(max(1, sec_left))}s rete"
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
    guardian = signal_data.get("guardian", {})
    adx_val = guardian.get("adx", 0.0)
    ema20_val = guardian.get("ema20", 0.0)
    ema50_val = guardian.get("ema50", 0.0)
    rsi_val = guardian.get("rsi", 0.0)
    ema_pos = "ABOVE" if quote > ema20_val and quote > ema50_val else (
        "BELOW" if quote < ema20_val and quote < ema50_val else "MIXED"
    )
    return (
        f"🤖 {VERSION}\n"
        f"{emoji} {direction} | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"📊 Estrateji dakò: {signal_data['passed_rules']}/5\n"
        f"🧭 {vote_text}\n"
        f"🛡️ ADX: {adx_val:.1f} | EMA20/50: {ema_pos} ({format_price(ema20_val)}/{format_price(ema50_val)}) | RSI: {rsi_val:.1f}\n"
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
        msg = f"❌ LOSS (estimasyon pri) | {display} | {format_price(entry_price)} → {format_price(exit_price)} | Pè a an poz 60 minit"
    send_telegram_fn(msg)


# =====================================================
# KALKIL ENDKATÈ (EMA, RSI, ADX)
# =====================================================
def calc_ema_series(values, period):
    if not values or period <= 0:
        return []
    k = 2.0 / (period + 1.0)
    ema = [float(values[0])]
    for v in values[1:]:
        ema.append((float(v) - ema[-1]) * k + ema[-1])
    return ema


def calc_rsi_series(closes, period=14):
    n = len(closes)
    if n < period + 2:
        return []
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        diff = float(closes[i]) - float(closes[i - 1])
        gains[i] = max(diff, 0.0)
        losses[i] = max(-diff, 0.0)

    avg_gain = sum(gains[1:period + 1]) / period
    avg_loss = sum(losses[1:period + 1]) / period
    rsi_vals = [50.0] * n

    def _to_rsi(g, l):
        if l == 0.0 and g == 0.0:
            return 50.0
        if l == 0.0:
            return 100.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    rsi_vals[period] = _to_rsi(avg_gain, avg_loss)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsi_vals[i] = _to_rsi(avg_gain, avg_loss)
    return rsi_vals


def calc_adx(candles, period=14):
    n = len(candles)
    if n < period * 2 + 2:
        return 0.0
    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, n):
        high, low = float(candles[i]["high"]), float(candles[i]["low"])
        prev_high, prev_low = float(candles[i - 1]["high"]), float(candles[i - 1]["low"])
        prev_close = float(candles[i - 1]["close"])

        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        up_move = high - prev_high
        down_move = prev_low - low

        pdm = up_move if (up_move > down_move and up_move > 0) else 0.0
        mdm = down_move if (down_move > up_move and down_move > 0) else 0.0

        trs.append(tr)
        plus_dm.append(pdm)
        minus_dm.append(mdm)

    if len(trs) < period:
        return 0.0

    sm_tr = sum(trs[:period])
    sm_pdm = sum(plus_dm[:period])
    sm_mdm = sum(minus_dm[:period])
    dx_list = []

    def _dx(tr_s, p_s, m_s):
        if tr_s <= 0:
            return 0.0
        pdi = 100.0 * (p_s / tr_s)
        mdi = 100.0 * (m_s / tr_s)
        denom = pdi + mdi
        if denom <= 0:
            return 0.0
        return 100.0 * abs(pdi - mdi) / denom

    dx_list.append(_dx(sm_tr, sm_pdm, sm_mdm))
    for i in range(period, len(trs)):
        sm_tr = sm_tr - (sm_tr / period) + trs[i]
        sm_pdm = sm_pdm - (sm_pdm / period) + plus_dm[i]
        sm_mdm = sm_mdm - (sm_mdm / period) + minus_dm[i]
        dx_list.append(_dx(sm_tr, sm_pdm, sm_mdm))

    if len(dx_list) < period:
        return round(sum(dx_list) / max(1, len(dx_list)), 2)

    adx = sum(dx_list[:period]) / period
    for d in dx_list[period:]:
        adx = (adx * (period - 1) + d) / period
    return round(adx, 2)


# =====================================================
# STRATEGY 1 — AUTO CHART (candle structure trend)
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
# STRATEGY 2 — LEVELS+ (support/resistance rejection)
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
# STRATEGY 5 — EMA 9 / 21 CROSS & ALIGNMENT
# =====================================================
def ema_9_21_signal(candles):
    if len(candles) < 22:
        return None
    closes = [c["close"] for c in candles]
    ema9 = calc_ema_series(closes, 9)
    ema21 = calc_ema_series(closes, 21)
    if ema9[-1] > ema21[-1] and (ema9[-2] <= ema21[-2] or candles[-1]["close"] > ema9[-1]):
        return "CALL"
    if ema9[-1] < ema21[-1] and (ema9[-2] >= ema21[-2] or candles[-1]["close"] < ema9[-1]):
        return "PUT"
    return None


# --- 2. FONKSYON FINAL: 3/5 ESTRATEJI + GADYEN (🛡️) ---
def check_romario_pro_signal(candles, votes_dict, rsi, prev_rsi, adx, ema20, ema50):
    """
    votes_dict dwe gen 5 kle:
    {'AUTO_CHART': 'CALL'/'PUT'/None, 'LEVELS_PLUS': ..., 'POC_30': ..., 'POC_120': ..., 'EMA_9_21': ...}
    """
    if not candles:
        return None, "no_candles"
    price = candles[-1]["close"]
    if not price or price <= 0:
        return None, "invalid_price"

    # A. Gadyen Anti-Konsolidasyon & Fòs Mache (ADX + EMA Gap)
    ema_gap = abs(ema20 - ema50) / price
    if adx < ADX_MIN or ema_gap < 0.0003:
        return None, f"blocked_weak_or_flat (adx={adx:.1f})"

    # B. Konte vòt pou CALL ak PUT pami 5 estrateji yo
    call_votes = sum(1 for v in votes_dict.values() if v == "CALL")
    put_votes = sum(1 for v in votes_dict.values() if v == "PUT")

    direction = None
    total_votes = 0

    if call_votes >= MIN_VOTES and put_votes == 0:
        direction = "CALL"
        total_votes = call_votes
    elif put_votes >= MIN_VOTES and call_votes == 0:
        direction = "PUT"
        total_votes = put_votes
    else:
        return None, f"votes_not_ready (CALL={call_votes}/5, PUT={put_votes}/5)"

    # C. Egzije Pilye #1 (EMA_9_21) AK Pilye #2 (omwen 1 nivo: LEVELS_PLUS, POC_30, oswa POC_120)
    if votes_dict.get("EMA_9_21") != direction:
        return None, "missing_EMA_9_21_confirmation"

    level_votes = [votes_dict.get("LEVELS_PLUS"), votes_dict.get("POC_30"), votes_dict.get("POC_120")]
    if direction not in level_votes:
        return None, "missing_level_or_poc_confirmation"

    # D. Gadyen Final: EMA 20/50 + RSI + Direksyon RSI
    if direction == "CALL":
        if price > ema20 and price > ema50 and (CALL_RSI_MIN <= rsi <= CALL_RSI_MAX) and (rsi > prev_rsi):
            return "CALL", f"VALID_CALL ({total_votes}/5 + Guardians)"
        return None, "blocked_by_ema_or_rsi"

    if direction == "PUT":
        if price < ema20 and price < ema50 and (PUT_RSI_MIN <= rsi <= PUT_RSI_MAX) and (rsi < prev_rsi):
            return "PUT", f"VALID_PUT ({total_votes}/5 + Guardians)"
        return None, "blocked_by_ema_or_rsi"

    return None, "no_setup"


def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None):
    """Kept same function name so the existing streaming code can call it."""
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
        "EMA_9_21": ema_9_21_signal(candles),
    }

    closes = [c["close"] for c in candles]
    ema20 = calc_ema_series(closes, 20)[-1]
    ema50 = calc_ema_series(closes, 50)[-1]
    rsi_series = calc_rsi_series(closes, 14)
    rsi = rsi_series[-1]
    prev_rsi = rsi_series[-2]
    adx = calc_adx(candles, 14)

    direction, diag = check_romario_pro_signal(
        candles, votes, rsi, prev_rsi, adx, ema20, ema50
    )
    if not direction:
        return None, f"{diag} | {votes}"

    passed = sum(1 for v in votes.values() if v == direction)
    last = candles[-1]
    return {
        "direction": direction,
        "win_prob": int(passed / 5 * 100),  # agreement score, NOT win probability
        "passed_rules": passed,
        "total_rules": 5,
        "ref_quote": last["close"],
        "candle_time": last["time"],
        "votes": votes,
        "guardian": {
            "adx": adx,
            "ema20": ema20,
            "ema50": ema50,
            "rsi": rsi,
            "prev_rsi": prev_rsi,
        },
    }, f"VALID_{direction} | votes={passed}/5 | {votes}"


def score_setup_quality(candles):
    if len(candles) < MIN_CANDLES:
        return 0.0
    signal, _ = evaluate_candles_pullback(candles)
    if signal:
        return 100.0
    votes = [
        auto_chart_signal(candles),
        levels_plus_signal(candles),
        poc30_signal(candles),
        poc120_signal(candles),
        ema_9_21_signal(candles),
    ]
    return round(20.0 * sum(v is not None for v in votes), 2)


# =====================================================
# OTCHARTS DATA
# =====================================================
def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible, seen = [], set()
    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or not is_allowed_asset(item):
            continue
        if item.get("open") is False:
            continue
        try:
            payout = float(item.get("payout", 0.0))
        except (TypeError, ValueError):
            continue
        if not is_pair_allowed(symbol, payout):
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
    log(f"Scanning {len(eligible)} OTC stocks + Forex pairs with payout >= {MIN_PAYOUT:.0f}%")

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
        if not is_pair_allowed(sym, item["payout"]):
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
    is_win = ((pending["direction"] == "CALL" and exit_price > entry) or
              (pending["direction"] == "PUT" and exit_price < entry))
    handle_trade_result(sym, pending["payout"], is_win, entry, exit_price)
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
    batch_started = time.monotonic()

    def emit_final_signal(sym, bar_time, quote, sec_left, signal_data):
        nonlocal signals_sent, active_trade, locked_order
        payout = payout_map.get(sym, MIN_PAYOUT)
        if not is_pair_allowed(sym, payout):
            log(f"{sym}: blocked by pair filter/cooldown")
            return False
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
            "entry_price": None, "last_price": quote
        }
        locked_order = None
        log(f"{sym}: FINAL {signal_data['direction']} {signal_data['passed_rules']}/5; next candle {entry_str}")
        return True

    log("Stream monitoring: " + ", ".join(symbols))
    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            if (active_trade is None and locked_order is None and
                    time.monotonic() - batch_started >= BATCH_SCAN_SECONDS):
                log(f"Batch finished after {BATCH_SCAN_SECONDS}s; moving to next OTC batch")
                return "next_batch"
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
                    signal, diag = evaluate_candles_pullback(histories[symbol], symbol, compute_entry_timestamp(closed_bar["time"]))
                    if signal:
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
                    signal, diag = evaluate_candles_pullback(window, symbol, compute_entry_timestamp(current["time"]))
                    log(f"{symbol} ({int(seconds_left)}s): {diag}")
                    if signal:
                        entry_str = datetime.fromtimestamp(compute_entry_timestamp(current["time"]), tz=USER_TZ).strftime("%I:%M:%S %p")
                        payout = payout_map.get(symbol, MIN_PAYOUT)
                        locked_order = {"symbol": symbol, "bar_time": current["time"], "direction": signal["direction"]}
                        send_pre_signal_pair_alert(symbol, payout, entry_str, seconds_left, signal["direction"])
            if locked_order and symbol != locked_order["symbol"]:
                continue
            if CONFIRM_WINDOW_MIN <= seconds_left <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                window = build_live_window(symbol, histories, current)
                signal, diag = evaluate_candles_pullback(window, symbol, compute_entry_timestamp(current["time"]))
                if signal:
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
    log(f"{VERSION} starting | M1 | expiry 60s | 5 strategies | min payout {MIN_PAYOUT:.0f}%")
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
        log(f"No open OTC stocks + Forex pairs with payout >= {MIN_PAYOUT:.0f}%")
        sys.exit(0)
    histories, ranked = download_all_histories(eligible)
    if not ranked:
        log("No usable candle history available")
        sys.exit(0)
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    batch_start = 0
    last_scan_time = time.time()
    log("Selected: " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in ranked[:active_limit]))
    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            monitored = ranked[batch_start:batch_start + active_limit]
            if not monitored:
                batch_start = 0
                monitored = ranked[:active_limit]
            status = run_live_stream(monitored, histories, current_bars, deadline)
            if status == "stop":
                break
            if status == "next_batch":
                batch_start += active_limit
                if batch_start >= len(ranked):
                    batch_start = 0
                current_bars.clear()
                log(f"Next OTC batch: {batch_start // active_limit + 1}")
                continue
            if status == "rescan":
                log("Refreshing pair ranking...")
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    batch_start = 0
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
