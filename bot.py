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
# ROMARIO PRO - M1 / 60s
# Estrateji orijinal yo konsève; lojik PREPARE/FINAL,
# deduplikasyon ak verifikasyon rezilta korije.
# =====================================================

VERSION = "ROMARIO PRO"
BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60
MIN_PAYOUT = 90.0
MIN_CONFIDENCE = 86                 # Nòt algoritm, PA yon win-rate verifye
MIN_STRATEGY_VOTES = 3

PRE_ALERT_MAX = 20.0
PRE_ALERT_MIN = 6.0
CONFIRM_WINDOW_MAX = 3.0
CONFIRM_WINDOW_MIN = 0.0

MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 360
MAX_STREAM_PAIRS = 5
RESCAN_INTERVAL = 90

EMA_FAST_PERIOD = 20
EMA_PERIOD = 50
RSI_PERIOD = 14
ADX_PERIOD = 14
EMA_GAP_MIN = 0.00025

CALL_RSI_MIN = 42.0
CALL_RSI_MAX = 68.0
PUT_RSI_MIN = 32.0
PUT_RSI_MAX = 58.0

ADX_MIN = 20.0
SR_LOOKBACK = 20
LOSS_COOLDOWN_SECONDS = 1800

CANDLE_LIMIT = 150
MIN_CANDLES = 60
MAX_RECONNECTS = 6

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10
TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (2, 5)

# UTC-5 janvye/desanm; kenbe menm referans lè itilizatè a mande UTC-5.
USER_TZ = timezone(timedelta(hours=-5))

API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
_thread_local = threading.local()

sent_candles = {}          # pair -> entry candle timestamp
pair_cooldown = {}         # pair -> unix timestamp
last_scan_time = time.time()
unsupported_candle_symbols = set()  # senbol API a make "not served by this instance"


class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=25):
        super().__init__(message)
        self.retry_after = retry_after


class StreamBadRequestError(Exception):
    pass


def log(message):
    logging.info(message)


def normalize_ts(value):
    value = int(value)
    return value // 1000 if value > 10_000_000_000 else value


def get_session():
    if not hasattr(_thread_local, "session"):
        session = requests.Session()
        session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": "RomarioPro/16.0",
            "Accept": "application/json"
        })
        _thread_local.session = session
    return _thread_local.session


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def format_display_pair(symbol):
    original = str(symbol).strip()
    core = original
    suffix = ""
    if core.lower().endswith("_otc") or core.lower().endswith("-otc"):
        core = core[:-4]
        suffix = "_otc"
    clean = core.replace("/", "").replace("#", "")
    if len(clean) == 6 and clean.isalpha() and not core.startswith("#"):
        return f"{clean[:3].upper()}/{clean[3:].upper()}{suffix}"
    return original


def is_pair_allowed(pair, payout=MIN_PAYOUT):
    if payout < MIN_PAYOUT:
        return False
    until = pair_cooldown.get(pair, 0)
    return time.time() >= until


def entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


def can_send_signal(pair, next_candle_time, commit=False):
    if time.time() < pair_cooldown.get(pair, 0):
        return False, "pair_in_cooldown"
    if sent_candles.get(pair) == int(next_candle_time):
        return False, "duplicate_candle_blocked"
    if commit:
        sent_candles[pair] = int(next_candle_time)
    return True, "ok"


def register_loss(pair):
    pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS
    log(f"{pair}: cooldown 30 min apre LOSS.")


def should_rescan_pairs():
    global last_scan_time
    now = time.time()
    if now - last_scan_time >= RESCAN_INTERVAL:
        last_scan_time = now
        return True
    return False


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    # Pa fè gwo rafal demann sou OTCharts; 503/502/504 se souvan
    # erè tanporè sèvis la. Retry ak backoff pi long.
    attempts = 1 if stream else 5
    backoffs = (2.0, 4.0, 8.0, 12.0)

    for attempt in range(1, attempts + 1):
        response = None
        try:
            response = get_session().get(
                url,
                params=params,
                timeout=(API_CONNECT_TIMEOUT, None if stream else API_READ_TIMEOUT),
                stream=stream
            )

            if response.status_code == 400 and stream:
                body = response.text[:160]
                response.close()
                raise StreamBadRequestError(f"400 Bad Request: {body}")

            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "25")
                try:
                    retry_after = max(20, int(float(retry)))
                except (TypeError, ValueError):
                    retry_after = 25
                response.close()
                raise StreamRateLimitError("Rate limit", retry_after)

            if response.status_code in (502, 503, 504):
                status = response.status_code
                body = (response.text or "")[:240].replace("\n", " ")
                retry_header = response.headers.get("Retry-After")
                response.close()
                # Sa a se pa yon pann tanporè: instance sa a pa sèvi senbòl la.
                if "not served by this instance" in body.lower():
                    raise requests.HTTPError(
                        f"{status} symbol unavailable on this instance: {body}"
                    )
                if attempt < attempts:
                    delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                    try:
                        if retry_header:
                            delay = max(delay, min(60.0, float(retry_header)))
                    except (TypeError, ValueError):
                        pass
                    time.sleep(delay)
                    continue
                raise requests.HTTPError(
                    f"{status} Server Error for url: {url}; body={body or 'empty'}"
                )

            if response.status_code in (401, 402, 403, 500):
                status = response.status_code
                response.close()
                if attempt < 2:
                    time.sleep(0.4)
                    continue
                raise requests.HTTPError(f"{status} Server Error for url: {url}")

            response.raise_for_status()
            return response if stream else response.json()

        except (StreamRateLimitError, StreamBadRequestError):
            raise
        except Exception:
            if response is not None:
                response.close()
            if attempt >= attempts:
                raise
            time.sleep(backoffs[min(attempt - 1, 2)])

    raise RuntimeError("Request failed")


def send_telegram_fn(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for attempt in range(TELEGRAM_ATTEMPTS):
        response = None
        try:
            response = requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": str(message).strip()},
                timeout=TELEGRAM_TIMEOUT
            )
            if response.ok:
                return True
            log(f"Telegram HTTP {response.status_code}: {response.text[:160]}")
        except Exception as exc:
            log(f"Telegram send error: {exc}")
        finally:
            if response is not None:
                response.close()
        if attempt + 1 < TELEGRAM_ATTEMPTS:
            time.sleep(0.5)
    return False


# =====================================================
# TELEGRAM
# =====================================================

def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction, rsi):
    msg = (
        f"⚡ PREPARE {direction}: {format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"RSI: {rsi:.1f}\n"
        f"⏳ Ap tann fèmti bouji a. Antre prevwa: {entry_time_str} UTC-5 "
        f"(apeprè {sec_left}s rete)."
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    return send_telegram_fn(
        f"❌ ANILE: {format_display_pair(symbol)} ({direction}) — "
        f"bouji fèmen an pa pase konfimasyon."
    )


def format_signal_message(pair, payout, entry_time_str, signal, entry_quote):
    emoji = "🟢" if signal["direction"] == "CALL" else "🔴"
    trend = "Haussier" if signal["direction"] == "CALL" else "Baissier"
    return (
        f"🤖 {VERSION} — SIGNAL KONFIME\n"
        f"{emoji} {signal['direction']} | {format_display_pair(pair)} "
        f"(Payout: {payout:.0f}%)\n"
        f"📊 Nòt algoritm: {signal['score']}/100 | "
        f"{signal['passed_rules']}/4 estrateji ({signal['reason']})\n"
        f"📈 Tandans: {trend} | ADX: {signal['adx']:.1f} | "
        f"RSI: {signal['rsi']:.1f}\n"
        f"🎯 Pri referans: {format_price(entry_quote)}\n"
        f"⏭️ Antre pwochen bouji: {entry_time_str} UTC-5 "
        f"(M1 / eksp. 60s)"
    )


def handle_result(pair, payout, result, entry_price=None, exit_price=None):
    display = format_display_pair(pair)
    if result == "WIN":
        msg = (
            f"✅ WIN | {display} (+{payout:.0f}%) | "
            f"{format_price(entry_price)} → {format_price(exit_price)}"
        )
    elif result == "LOSS":
        register_loss(pair)
        msg = (
            f"❌ LOSS | {display} | {format_price(entry_price)} → "
            f"{format_price(exit_price)} | Pòz 30 min"
        )
    else:
        msg = f"⚠️ REZILTA PA VERIFYE | {display} — done tick yo pa sifi."
    send_telegram_fn(msg)


# =====================================================
# INDIKATÈ
# =====================================================

def calc_ema_aligned(values, period):
    out = [None] * len(values)
    if len(values) < period:
        return out
    alpha = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    for i in range(period, len(values)):
        ema += alpha * (values[i] - ema)
        out[i] = ema
    return out


def calc_rsi_aligned(closes, period=RSI_PERIOD):
    out = [None] * len(closes)
    if len(closes) <= period:
        return out

    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def rsi_value(gain, loss):
        if gain == 0 and loss == 0:
            return 50.0
        if loss == 0:
            return 100.0
        return 100.0 - (100.0 / (1.0 + gain / loss))

    out[period] = rsi_value(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = ((avg_gain * (period - 1)) + gains[i]) / period
        avg_loss = ((avg_loss * (period - 1)) + losses[i]) / period
        out[i + 1] = rsi_value(avg_gain, avg_loss)
    return out


def calc_adx_di_series(candles, period=ADX_PERIOD):
    """Retounen ADX, +DI ak -DI; ADX mezire fòs, DI bay direksyon."""
    n = len(candles)
    adx_out = [None] * n
    plus_out = [None] * n
    minus_out = [None] * n
    if n <= period * 2:
        return adx_out, plus_out, minus_out

    tr_values, plus_dm, minus_dm = [], [], []
    for i in range(1, n):
        cur, prev = candles[i], candles[i - 1]
        tr_values.append(max(
            cur["high"] - cur["low"],
            abs(cur["high"] - prev["close"]),
            abs(cur["low"] - prev["close"])
        ))
        up = cur["high"] - prev["high"]
        down = prev["low"] - cur["low"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)

    sm_tr = sum(tr_values[:period])
    sm_plus = sum(plus_dm[:period])
    sm_minus = sum(minus_dm[:period])
    dx_values, dx_indices = [], []

    def values(tr, p, m):
        if tr <= 1e-12:
            return 0.0, 0.0, 0.0
        pdi = 100.0 * p / tr
        mdi = 100.0 * m / tr
        denom = pdi + mdi
        dx = 0.0 if denom <= 1e-12 else 100.0 * abs(pdi - mdi) / denom
        return dx, pdi, mdi

    dx, pdi, mdi = values(sm_tr, sm_plus, sm_minus)
    dx_values.append(dx)
    dx_indices.append(period)
    plus_out[period] = pdi
    minus_out[period] = mdi

    for i in range(period, len(tr_values)):
        sm_tr = sm_tr - sm_tr / period + tr_values[i]
        sm_plus = sm_plus - sm_plus / period + plus_dm[i]
        sm_minus = sm_minus - sm_minus / period + minus_dm[i]
        dx, pdi, mdi = values(sm_tr, sm_plus, sm_minus)
        idx = i + 1
        dx_values.append(dx)
        dx_indices.append(idx)
        plus_out[idx] = pdi
        minus_out[idx] = mdi

    if len(dx_values) >= period:
        adx = sum(dx_values[:period]) / period
        adx_out[dx_indices[period - 1]] = adx
        for pos in range(period, len(dx_values)):
            adx = ((adx * (period - 1)) + dx_values[pos]) / period
            adx_out[dx_indices[pos]] = adx

    return adx_out, plus_out, minus_out


# =====================================================
# 4 ESTRATEJI
# Remak: OTCharts candles ki disponib isit la pa gen volume.
# Se poutèt sa ansyen "POC" yo vin RANGE_MIDPOINT; yo PA prezante
# kòm vrè Point of Control ki mande done volume/profile.
# =====================================================

def compute_four_strategy_votes(window, rsi, prev_rsi, adx, plus_di, minus_di, ema20, ema50):
    cur, prev = window[-1], window[-2]
    price = cur["close"]

    votes = {
        "AUTO_CHART": None,
        "LEVELS_PLUS": None,
        "RANGE_MID_30": None,
        "RANGE_MID_120": None
    }

    # 1. AUTO_CHART: EMA alignment + candle direction + RSI + directional DI
    if (price > ema20 > ema50 and cur["close"] > cur["open"]
            and rsi >= 48 and plus_di > minus_di):
        votes["AUTO_CHART"] = "CALL"
    elif (price < ema20 < ema50 and cur["close"] < cur["open"]
            and rsi <= 52 and minus_di > plus_di):
        votes["AUTO_CHART"] = "PUT"

    # 2. LEVELS_PLUS: breakout anvan an, apre sa retest/rejection konfime
    lookback = window[-12:-2]
    if len(lookback) >= 5:
        swing_high = max(c["high"] for c in lookback)
        swing_low = min(c["low"] for c in lookback)

        bullish_break = prev["close"] > swing_high
        bearish_break = prev["close"] < swing_low

        bullish_retest = (
            cur["low"] <= swing_high and cur["close"] > swing_high
            and cur["close"] > cur["open"] and price > ema50
        )
        bearish_retest = (
            cur["high"] >= swing_low and cur["close"] < swing_low
            and cur["close"] < cur["open"] and price < ema50
        )

        if bullish_break and bullish_retest:
            votes["LEVELS_PLUS"] = "CALL"
        elif bearish_break and bearish_retest:
            votes["LEVELS_PLUS"] = "PUT"

    # 3. RANGE_MID_30: midpoint range 30 bouji, pa yon vrè volume POC
    range30 = window[-31:-1]
    if len(range30) >= 20:
        mid30 = (max(c["high"] for c in range30) + min(c["low"] for c in range30)) / 2
        if price > mid30 and rsi > prev_rsi and price > ema20 and plus_di > minus_di:
            votes["RANGE_MID_30"] = "CALL"
        elif price < mid30 and rsi < prev_rsi and price < ema20 and minus_di > plus_di:
            votes["RANGE_MID_30"] = "PUT"

    # 4. RANGE_MID_120: midpoint 120 bouji; sèlman si gen ase done
    range120 = window[-121:-1]
    if len(range120) >= 100 and adx >= ADX_MIN:
        mid120 = (max(c["high"] for c in range120) + min(c["low"] for c in range120)) / 2
        if price > mid120 and price > ema50 and plus_di > minus_di:
            votes["RANGE_MID_120"] = "CALL"
        elif price < mid120 and price < ema50 and minus_di > plus_di:
            votes["RANGE_MID_120"] = "PUT"

    return votes


def calc_algorithm_score(adx, rsi, direction, votes_count):
    # Nòt teknik sèlman. Pa yon pwobabilite WIN.
    adx_part = min(4.0, max(0.0, (adx - ADX_MIN) * 0.35))
    target = 55.0 if direction == "CALL" else 45.0
    rsi_part = max(0.0, 12.0 - abs(rsi - target)) * 0.2
    vote_part = {3: 3.5, 4: 6.0}.get(votes_count, 0.0)
    return min(97, max(MIN_CONFIDENCE, int(round(86 + adx_part + rsi_part + vote_part))))


def evaluate_four_strategies(window, indicators, symbol=None, next_candle_time=None):
    if len(window) < MIN_CANDLES:
        return None, "not_enough_candles"

    if symbol and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time)
        if not allowed:
            return None, reason

    rsi = indicators["rsi"]
    prev_rsi = indicators["prev_rsi"]
    adx = indicators["adx"]
    plus_di = indicators["plus_di"]
    minus_di = indicators["minus_di"]
    ema20 = indicators["ema20"]
    ema50 = indicators["ema50"]

    if any(v is None for v in (rsi, prev_rsi, adx, plus_di, minus_di, ema20, ema50)):
        return None, "indicators_unavailable"

    cur, prev = window[-1], window[-2]
    price = cur["close"]
    if price <= 1e-12:
        return None, "invalid_price"

    gap = abs(ema20 - ema50) / price
    if adx < ADX_MIN or gap < EMA_GAP_MIN:
        return None, f"weak_market(adx={adx:.1f},gap={gap:.6f})"

    # Pa antre kont yon breakout ki poko resevwa konfimasyon.
    sr = window[-(SR_LOOKBACK + 2):-2]
    if len(sr) >= SR_LOOKBACK:
        old_high = max(c["high"] for c in sr)
        old_low = min(c["low"] for c in sr)
        if prev["close"] > old_high:
            if not (cur["close"] > cur["open"] and cur["close"] >= prev["close"]):
                return None, "bullish_breakout_not_confirmed"
        if prev["close"] < old_low:
            if not (cur["close"] < cur["open"] and cur["close"] <= prev["close"]):
                return None, "bearish_breakout_not_confirmed"

    votes = compute_four_strategy_votes(
        window, rsi, prev_rsi, adx, plus_di, minus_di, ema20, ema50
    )
    call_count = sum(v == "CALL" for v in votes.values())
    put_count = sum(v == "PUT" for v in votes.values())

    diag = (
        f"EMA20={ema20:.6f} EMA50={ema50:.6f} RSI={rsi:.1f} "
        f"ADX={adx:.1f} +DI={plus_di:.1f} -DI={minus_di:.1f} "
        f"VOTES={call_count}CALL/{put_count}PUT"
    )

    direction = None
    count = 0
    if call_count >= MIN_STRATEGY_VOTES and call_count > put_count:
        if CALL_RSI_MIN <= rsi <= CALL_RSI_MAX and plus_di > minus_di:
            direction, count = "CALL", call_count
    elif put_count >= MIN_STRATEGY_VOTES and put_count > call_count:
        if PUT_RSI_MIN <= rsi <= PUT_RSI_MAX and minus_di > plus_di:
            direction, count = "PUT", put_count

    if direction is None:
        return None, f"{diag} no_valid_setup"

    score = calc_algorithm_score(adx, rsi, direction, count)
    if score < MIN_CONFIDENCE:
        return None, f"{diag} score_below_minimum"

    names = [name for name, value in votes.items() if value == direction]
    return {
        "direction": direction,
        "reason": "+".join(names),
        "rsi": rsi,
        "adx": adx,
        "ema20": ema20,
        "ema50": ema50,
        "plus_di": plus_di,
        "minus_di": minus_di,
        "score": score,
        "passed_rules": count,
        "total_rules": 4,
        "ref_quote": price,
        "candle_time": cur["time"]
    }, f"{diag} {direction}_VALID score={score}"


def evaluate_candles(candles, symbol=None, next_candle_time=None):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    # 150 candles kenbe ase done pou RANGE_MID_120 ak EMA.
    window = candles[-CANDLE_LIMIT:]
    closes = [c["close"] for c in window]

    ema20 = calc_ema_aligned(closes, EMA_FAST_PERIOD)[-1]
    ema50 = calc_ema_aligned(closes, EMA_PERIOD)[-1]
    rsi_series = calc_rsi_aligned(closes, RSI_PERIOD)
    adx_series, plus_series, minus_series = calc_adx_di_series(window, ADX_PERIOD)

    indicators = {
        "ema20": ema20,
        "ema50": ema50,
        "rsi": rsi_series[-1],
        "prev_rsi": rsi_series[-2] if len(rsi_series) >= 2 else None,
        "adx": adx_series[-1],
        "plus_di": plus_series[-1],
        "minus_di": minus_series[-1]
    }
    return evaluate_four_strategies(window, indicators, symbol, next_candle_time)


def build_live_window(symbol, histories, current_bar):
    history = histories.get(symbol, [])
    if not history or current_bar is None:
        return []
    closed = [c for c in history if c["time"] < current_bar["time"]]
    live = {
        "time": current_bar["time"],
        "open": current_bar["open"],
        "high": current_bar["high"],
        "low": current_bar["low"],
        "close": current_bar["close"]
    }
    return closed[-(CANDLE_LIMIT - 1):] + [live]


def score_setup_quality(candles):
    if len(candles) < MIN_CANDLES:
        return 0.0
    sig, _ = evaluate_candles(candles)
    if sig is None:
        return 0.0
    return round(
        40 + sig["passed_rules"] * 12 + (sig["score"] - MIN_CONFIDENCE), 2
    )


# =====================================================
# OTCHARTS DATA
# =====================================================

def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible, seen = [], set()
    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or item.get("open") is False:
            continue
        try:
            payout = float(item.get("payout", 0))
        except (TypeError, ValueError):
            continue
        if is_pair_allowed(symbol, payout):
            seen.add(symbol)
            eligible.append({"symbol": symbol, "payout": payout})
    eligible.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return eligible


def get_candles(symbol):
    data = api_get(
        "/v1/candles",
        params={"venue": VENUE, "symbol": symbol, "tf": TIMEFRAME, "limit": CANDLE_LIMIT}
    )
    parsed = []
    for candle in data.get("candles", []):
        try:
            parsed.append({
                "time": normalize_ts(candle["time"]),
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"])
            })
        except (KeyError, TypeError, ValueError):
            continue
    parsed.sort(key=lambda c: c["time"])
    # Retire bouji ki poko fèmen dapre lè aktyèl la.
    current_bucket = (int(time.time()) // TIMEFRAME) * TIMEFRAME
    parsed = [c for c in parsed if c["time"] < current_bucket]
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


def download_all_histories(eligible):
    """Chèche sèlman jiska 5 pè ki gen istwa bouji valab pou live stream."""
    histories, ranked = {}, []
    log(
        f"Checking eligible OTC symbols: {len(eligible)} | "
        f"collecting up to {MAX_STREAM_PAIRS} stream-ready pairs | "
        f"payout >= {MIN_PAYOUT:.0f}% | votes >= {MIN_STRATEGY_VOTES}/4"
    )

    # Pa voye 32 demann paralèl. Tcheke pi bon payout yo youn apre lòt,
    # sote senbòl instance la pa sèvi, epi sispann lè nou jwenn 5 pè pare.
    for item in eligible:
        symbol = item["symbol"]
        if symbol in unsupported_candle_symbols:
            continue
        try:
            candles = get_candles(symbol)
            if not candles:
                continue
            histories[symbol] = candles
            enriched = dict(item)
            enriched["setup_score"] = score_setup_quality(candles)
            ranked.append(enriched)
            log(f"History ready: {symbol} | candles={len(candles)} | payout={item['payout']:.1f}%")
            if len(ranked) >= MAX_STREAM_PAIRS:
                break
        except Exception as exc:
            message = str(exc)
            if "not served by this instance" in message.lower():
                unsupported_candle_symbols.add(symbol)
                log(f"Skipping unsupported candle symbol: {symbol}")
            else:
                log(f"History error {symbol}: {exc}")

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    if unsupported_candle_symbols:
        log(f"Skipped {len(unsupported_candle_symbols)} symbols not served by this candles instance.")
    return histories, ranked


def download_histories_with_retry(eligible, deadline):
    """Re-eseye telechaje istwa bouji yo si OTCharts bay 502/503/504."""
    attempt = 0
    # Pa re-lanse tout 30 pè yo chak 5 segonn pandan sèvis la ap bay 503.
    wait_steps = (15, 25, 40, 55, 60)
    while time.time() < deadline:
        attempt += 1
        histories, ranked = download_all_histories(eligible)
        if ranked:
            if attempt > 1:
                log(f"Candle history recovered after {attempt} attempt(s).")
            return histories, ranked

        remaining = deadline - time.time()
        if remaining <= 3:
            break
        wait = min(wait_steps[min(attempt - 1, len(wait_steps) - 1)], remaining - 1)
        log(
            f"No usable candle history yet; OTCharts may be unavailable. "
            f"Retrying full history scan in {wait:.0f}s (attempt {attempt})."
        )
        time.sleep(wait)

    return {}, []


def refresh_ranked_pairs(eligible, histories):
    ranked = []
    # Refresh only pairs already proven usable for both candle history and stream.
    eligible = [x for x in eligible if x["symbol"] in histories and x["symbol"] not in unsupported_candle_symbols]
    for item in eligible:
        symbol = item["symbol"]
        if not is_pair_allowed(symbol, item["payout"]):
            continue
        try:
            candles = get_candles(symbol)
            if candles:
                histories[symbol] = candles
                row = dict(item)
                row["setup_score"] = score_setup_quality(candles)
                ranked.append(row)
        except Exception as exc:
            if "not served by this instance" in str(exc).lower():
                unsupported_candle_symbols.add(symbol)
                histories.pop(symbol, None)
                log(f"Refresh skipped unsupported symbol: {symbol}")
            else:
                log(f"Refresh error {symbol}: {exc}")
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked


# =====================================================
# TRADE RESULT - sèlman si gen tick toupre lè antre/sòti
# =====================================================

def finalize_trade(trade):
    entry = trade.get("entry_price")
    exit_price = trade.get("exit_price")
    if entry is None or exit_price is None:
        handle_result(trade["symbol"], trade["payout"], "UNVERIFIED")
        log(f"{trade['symbol']}: rezilta pa verifye; pa konte WIN/LOSS.")
        return

    if trade["direction"] == "CALL":
        result = "WIN" if exit_price > entry else "LOSS" if exit_price < entry else "DRAW"
    else:
        result = "WIN" if exit_price < entry else "LOSS" if exit_price > entry else "DRAW"

    if result == "DRAW":
        send_telegram_fn(
            f"➖ DRAW | {format_display_pair(trade['symbol'])} | "
            f"{format_price(entry)} → {format_price(exit_price)}"
        )
    else:
        handle_result(trade["symbol"], trade["payout"], result, entry, exit_price)
    log(f"{trade['symbol']}: expiry result {result}.")


# =====================================================
# LIVE STREAM
# =====================================================

def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored]
    payout_map = {x["symbol"]: x["payout"] for x in monitored}
    response = api_get(
        "/v1/stream",
        params={"venue": VENUE, "symbol": ",".join(symbols)},
        stream=True
    )

    log("Streaming: " + ", ".join(symbols))
    connected = set()
    last_prices = {}
    last_tick_times = {}
    last_eval_by_sym = {}
    prepared = {}               # symbol -> PREPARE pou bouji aktyèl la
    final_checked = set()      # (symbol, bar_time)
    signals_sent = 0
    active_trade = None
    event_name = ""

    def emit_final(symbol, closed_bar, signal):
        nonlocal signals_sent, active_trade
        payout = payout_map.get(symbol, 0)
        if payout < MIN_PAYOUT or signal["score"] < MIN_CONFIDENCE:
            return False

        entry_ts = entry_timestamp(closed_bar["time"])
        allowed, why = can_send_signal(symbol, entry_ts, commit=False)
        if not allowed:
            log(f"{symbol}: signal blocked: {why}")
            return False

        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        # Pri antre a se premye tick ki vini nan nouvo bouji a; nou pa itilize
        # close ansyen bouji a kòm si se te pri egzak antre.
        message = format_signal_message(
            symbol, payout, entry_str, signal, closed_bar["close"]
        )
        if not send_telegram_fn(message):
            log(f"{symbol}: Telegram signal failed; pa make li kòm voye.")
            return False

        can_send_signal(symbol, entry_ts, commit=True)
        signals_sent += 1
        active_trade = {
            "symbol": symbol,
            "payout": payout,
            "direction": signal["direction"],
            "entry_time": entry_ts,
            "expiry_time": entry_ts + EXPIRATION,
            "entry_price": None,
            "entry_tick_time": None,
            "exit_price": None,
            "exit_tick_time": None,
            "last_price": None
        }
        prepared.pop(symbol, None)
        log(
            f"{symbol}: FINAL {signal['direction']} | "
            f"{signal['reason']} | score={signal['score']}"
        )
        return True

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = time.time()

            if active_trade:
                # Si feed la pa bay tick nan fen ekspire a, nou pa envante rezilta.
                if now > active_trade["expiry_time"] + 8:
                    finalize_trade(active_trade)
                    return "stop"

            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"

            if now >= deadline and active_trade is None:
                log("Scan window ended; no confirmed signal.")
                return "stop"

            if active_trade is None and should_rescan_pairs():
                log("Refreshing OTC pairs...")
                return "rescan"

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
                log("Connected: " + ", ".join(sorted(connected)))
                continue
            if event_name != "tick":
                continue

            symbol = data.get("symbol")
            if not symbol or (connected and symbol not in connected):
                continue
            try:
                price = float(data["price"])
                feed_time = normalize_ts(data["time"])
            except (KeyError, TypeError, ValueError):
                continue

            last_prices[symbol] = price
            last_tick_times[symbol] = feed_time

            # Jesyon trade la: pran tick ki pi pre lè antre ak lè ekspirasyon.
            if active_trade:
                if symbol == active_trade["symbol"]:
                    if (active_trade["entry_price"] is None
                            and feed_time >= active_trade["entry_time"]):
                        active_trade["entry_price"] = price
                        active_trade["entry_tick_time"] = feed_time
                    if feed_time >= active_trade["expiry_time"]:
                        active_trade["exit_price"] = price
                        active_trade["exit_tick_time"] = feed_time
                        finalize_trade(active_trade)
                        return "stop"
                continue

            bucket = (feed_time // TIMEFRAME) * TIMEFRAME

            if symbol not in current_bars:
                current_bars[symbol] = {
                    "time": bucket, "open": price, "high": price,
                    "low": price, "close": price
                }
                continue

            current = current_bars[symbol]

            if bucket < current["time"]:
                # Ignore tick ki rive an reta; pa retounen nan ansyen bouji.
                continue

            if bucket > current["time"]:
                closed = {
                    "time": current["time"],
                    "open": current["open"],
                    "high": current["high"],
                    "low": current["low"],
                    "close": current["close"]
                }
                histories.setdefault(symbol, []).append(closed)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]

                # Final validation fèt yon sèl fwa, sou bouji ki FÈMEN an.
                key = (symbol, closed["time"])
                candidate = prepared.get(symbol)
                if key not in final_checked and candidate and candidate["bar_time"] == closed["time"]:
                    final_checked.add(key)
                    closed_window = histories[symbol][-CANDLE_LIMIT:]
                    next_ts = entry_timestamp(closed["time"])
                    final_signal, diagnostic = evaluate_candles(
                        closed_window, symbol=symbol, next_candle_time=next_ts
                    )
                    if final_signal and final_signal["direction"] == candidate["direction"]:
                        emit_final(symbol, closed, final_signal)
                    else:
                        log(f"{symbol}: PREPARE rejte nan fèmti: {diagnostic}")
                        send_cancelled_pair_alert(symbol, candidate["direction"])
                    prepared.pop(symbol, None)

                current_bars[symbol] = {
                    "time": bucket, "open": price, "high": price,
                    "low": price, "close": price
                }
                continue

            current["high"] = max(current["high"], price)
            current["low"] = min(current["low"], price)
            current["close"] = price

            seconds_left = (current["time"] + TIMEFRAME) - feed_time

            # PREPARE: yon sèl pa pè/bouji; kandida a pa janm vin signal otomatik.
            if PRE_ALERT_MIN <= seconds_left <= PRE_ALERT_MAX:
                if (now - last_eval_by_sym.get(symbol, 0) >= 3
                        and symbol not in prepared):
                    last_eval_by_sym[symbol] = now
                    live_window = build_live_window(symbol, histories, current)
                    if len(live_window) >= MIN_CANDLES:
                        next_ts = entry_timestamp(current["time"])
                        candidate, diagnostic = evaluate_candles(
                            live_window, symbol=symbol, next_candle_time=next_ts
                        )
                        if candidate:
                            entry_str = datetime.fromtimestamp(
                                next_ts, tz=USER_TZ
                            ).strftime("%I:%M:%S %p")
                            sent = send_pre_signal_pair_alert(
                                symbol, payout_map.get(symbol, MIN_PAYOUT),
                                entry_str, int(max(1, seconds_left)),
                                candidate["direction"], candidate["rsi"]
                            )
                            if sent:
                                prepared[symbol] = {
                                    "bar_time": current["time"],
                                    "direction": candidate["direction"]
                                }
                                log(
                                    f"{symbol}: PREPARE {candidate['direction']} "
                                    f"once | {diagnostic}"
                                )

    finally:
        response.close()

    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


def fetch_eligible_with_retry(deadline):
    while True:
        try:
            return get_eligible_symbols()
        except Exception as exc:
            remaining = deadline - time.time()
            if remaining <= 3:
                raise
            wait = min(4.0, max(1.0, remaining - 1))
            log(f"Symbols fetch failed ({exc}); retry in {wait:.1f}s")
            time.sleep(wait)


def main():
    log(f"{VERSION} starting | M1 | expiry 60s | 4 strategies | payout >= {MIN_PAYOUT:.0f}%")
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Credentials missing: verify OTCHARTS_API_KEY, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID.")
        sys.exit(1)

    deadline = time.time() + MAX_WAIT_SECONDS
    try:
        eligible = fetch_eligible_with_retry(deadline)
    except Exception as exc:
        log(f"Unable to load symbols: {exc}")
        sys.exit(1)

    if not eligible:
        log(f"No open OTC pairs with payout >= {MIN_PAYOUT:.0f}%.")
        sys.exit(0)

    histories, ranked = download_histories_with_retry(eligible, deadline)
    if not ranked:
        log("No usable closed candle history after retries; no signal was sent.")
        sys.exit(0)

    current_bars = {}
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    reconnects = 0

    while time.time() < deadline:
        try:
            status = run_live_stream(
                ranked[:active_limit], histories, current_bars, deadline
            )
            if status == "stop":
                log(f"{VERSION} finished.")
                return
            if status == "rescan":
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    current_bars.clear()
                continue

            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                log("Maximum reconnects reached.")
                break
            time.sleep(min(5.0, max(1.0, deadline - time.time())))

        except StreamBadRequestError as exc:
            log(f"Stream bad request: {exc}")
            if active_limit > 1:
                active_limit -= 1
                time.sleep(1.5)
                continue
            break
        except StreamRateLimitError as exc:
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            wait = min(exc.retry_after, max(0.0, deadline - time.time()))
            if wait <= 2:
                break
            log(f"Rate limited; waiting {wait:.0f}s.")
            time.sleep(wait)
        except Exception as exc:
            reconnects += 1
            log(f"Stream error: {exc}")
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(min(5.0, max(1.0, deadline - time.time())))

    log(f"{VERSION} finished; no confirmed signal within scan window.")


if __name__ == "__main__":
    main()
