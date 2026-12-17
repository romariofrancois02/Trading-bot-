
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
# ROMARIO PRO — EMA 9/20/50 + RSI 14 + 5 STRATEGIES
# M1 | EXPIRATION 60s | OTC
# Manual alerts only — NO AUTOMATIC TRADING
# =====================================================

VERSION = "ROMARIO PRO EMA RSI"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 360

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 180

CANDLE_LIMIT = 150
MIN_CANDLES = 122

# =====================================================
# EMA / RSI FILTER
# =====================================================

EMA_FAST_PERIOD = 9
EMA_MID_PERIOD = 20
EMA_SLOW_PERIOD = 50

RSI_PERIOD = 14
RSI_MIN = 40.0
RSI_MAX = 60.0

# =====================================================
# FIVE STRATEGIES
# =====================================================

MIN_STRATEGIES_PASS = 3

AUTO_CHART_LOOKBACK = 12
LEVELS_LOOKBACK = 40

POC30_PERIOD = 30
POC60_PERIOD = 60
POC120_PERIOD = 120
POC_BINS = 24

LEVEL_TOUCH_TOLERANCE = 0.0015

# =====================================================
# PRE-ALERT / CONFIRMATION
# =====================================================

PRE_ALERT_MAX = 20.0
PRE_ALERT_MIN = 6.0

CONFIRM_WINDOW_MAX = 3.0
CONFIRM_WINDOW_MIN = 0.0

# =====================================================
# PAIR FILTERING
# =====================================================

MAJOR_CURRENCIES = {
    "USD", "EUR", "GBP", "JPY",
    "AUD", "CAD", "CHF", "NZD"
}

TOXIC_CURRENCIES = (
    "TRY", "ZAR", "MXN", "BRL", "PLN", "RUB",
    "INR", "CNH", "CNY", "THB", "HUF", "SEK",
    "NOK", "MYR", "SYP", "NGN", "IDR", "OMR",
    "PKR", "UAH", "JOD", "YER", "BDT", "DZD",
    "ARS", "COP", "EGP", "KES", "MAD", "PHP", "VND"
)

LOSS_COOLDOWN_SECONDS = 1800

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

sent_candles = {}
pair_cooldown = {}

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
            "User-Agent": "RomarioPro-EMA-RSI/2.0",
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

        core = raw[:-4]
        suffix = "_otc"

    clean = core.replace("/", "").replace("#", "")

    if len(clean) == 6 and clean.isalpha() and not core.startswith("#"):

        return f"{clean[:3].upper()}/{clean[3:].upper()}{suffix}"

    return raw


def is_clean_pair(symbol):

    up = symbol.upper()

    base = up.replace("_OTC", "").replace("-OTC", "").replace("/", "")

    if any(code in base for code in TOXIC_CURRENCIES):
        return False

    if len(base) == 6 and base.isalpha():

        return (
            base[:3] in MAJOR_CURRENCIES
            and base[3:] in MAJOR_CURRENCIES
        )

    return True


def compute_entry_timestamp(bar_time):

    return int(bar_time) + TIMEFRAME


def can_send_signal(pair, entry_time, commit=False):

    now = time.time()

    if now < pair_cooldown.get(pair, 0):
        return False, "pair_in_30m_cooldown"

    if sent_candles.get(pair) == entry_time:
        return False, "duplicate_candle_blocked"

    if commit:
        sent_candles[pair] = entry_time

    return True, "ok"


def register_loss(pair):

    pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


# =====================================================
# API REQUEST
# =====================================================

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

            if stream and response.status_code == 400:

                body = response.text[:200]

                response.close()

                raise StreamBadRequestError(
                    f"400 Bad Request: {body}"
                )

            if response.status_code == 429:

                try:

                    wait = max(
                        25,
                        int(float(response.headers.get("Retry-After", 30)))
                    )

                except (TypeError, ValueError):

                    wait = 30

                response.close()

                raise StreamRateLimitError(
                    "OTCharts rate limit",
                    wait
                )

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


# =====================================================
# TELEGRAM
# =====================================================

def send_telegram_fn(message):

    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:

        log("Telegram credentials missing")

        return False

    url = (
        f"https://api.telegram.org/bot"
        f"{TELEGRAM_TOKEN}/sendMessage"
    )

    for _ in range(TELEGRAM_ATTEMPTS):

        response = None

        try:

            response = requests.post(
                url,
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": str(message)
                },
                timeout=TELEGRAM_TIMEOUT
            )

            if response.ok:
                return True

            log(
                f"Telegram HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )

        except Exception as exc:

            log(f"Telegram send error: {exc}")

        finally:

            if response is not None:
                response.close()

        time.sleep(0.5)

    return False


def send_pre_signal_pair_alert(
    symbol,
    payout,
    entry_time_str,
    sec_left,
    direction
):

    msg = (
        f"⚡ PREPARE {direction}: "
        f"{format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"⏳ Siyal final ap tann konfimasyon.\n"
        f"Antre prevwa: {entry_time_str} UTC-5"
        f" | {int(max(1, sec_left))}s rete"
    )

    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):

    return send_telegram_fn(
        f"❌ ANILE: {format_display_pair(symbol)} "
        f"({direction}) — kondisyon yo pa konfime."
    )


def format_signal_message(
    pair,
    payout,
    entry_time_str,
    signal_data,
    entry_quote=None
):

    direction = signal_data["direction"]

    emoji = "🟢" if direction == "CALL" else "🔴"

    quote = (
        entry_quote
        if entry_quote is not None
        else signal_data["ref_quote"]
    )

    votes = signal_data["votes"]

    vote_text = " | ".join(
        f"{k}:{v or '-'}"
        for k, v in votes.items()
    )

    return (
        f"🤖 {VERSION}\n"
        f"{emoji} {direction} | "
        f"{format_display_pair(pair)} "
        f"(Payout: {payout:.0f}%)\n"
        f"📊 Estrateji dakò: "
        f"{signal_data['passed_rules']}/5\n"
        f"🧭 {vote_text}\n"
        f"📈 EMA9: {format_price(signal_data['ema9'])}\n"
        f"📈 EMA20: {format_price(signal_data['ema20'])}\n"
        f"📉 EMA50: {format_price(signal_data['ema50'])}\n"
        f"📊 RSI14: {signal_data['rsi14']:.2f}\n"
        f"🎯 Kot referans: {format_price(quote)}\n"
        f"⏭️ Next Candle: {entry_time_str} "
        f"(60s | UTC-5)\n"
        f"⚠️ Siyal teknik, pa garanti WIN. Verifye sou demo."
    )


def handle_trade_result(
    pair,
    payout,
    is_win,
    entry_price,
    exit_price
):

    display = format_display_pair(pair)

    if is_win:

        msg = (
            f"✅ WIN (estimasyon pri) | {display} | "
            f"{format_price(entry_price)} → "
            f"{format_price(exit_price)}"
        )

    else:

        register_loss(pair)

        msg = (
            f"❌ LOSS (estimasyon pri) | {display} | "
            f"{format_price(entry_price)} → "
            f"{format_price(exit_price)} | "
            f"Pè a an poz 30 minit"
        )

    send_telegram_fn(msg)


# =====================================================
# EMA CALCULATION
# =====================================================

def calculate_ema(values, period):

    if len(values) < period:
        return None

    multiplier = 2.0 / (period + 1)

    ema = sum(values[:period]) / period

    for price in values[period:]:

        ema = (
            (price - ema) * multiplier
            + ema
        )

    return ema


# =====================================================
# RSI 14 — WILDER METHOD
# =====================================================

def calculate_rsi(candles, period=14):

    if len(candles) < period + 1:
        return None

    closes = [c["close"] for c in candles]

    gains = []
    losses = []

    for i in range(1, len(closes)):

        change = closes[i] - closes[i - 1]

        gains.append(max(change, 0.0))

        losses.append(max(-change, 0.0))

    avg_gain = sum(gains[:period]) / period

    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):

        avg_gain = (
            avg_gain * (period - 1)
            + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1)
            + losses[i]
        ) / period

    if avg_loss == 0:

        return 100.0 if avg_gain > 0 else 50.0

    rs = avg_gain / avg_loss

    return 100.0 - (100.0 / (1.0 + rs))


# =====================================================
# EMA 9 / 20 / 50 + RSI CONFIRMATION
# =====================================================

def ema_rsi_confirmation(candles, direction):

    closes = [c["close"] for c in candles]

    ema9 = calculate_ema(
        closes,
        EMA_FAST_PERIOD
    )

    ema20 = calculate_ema(
        closes,
        EMA_MID_PERIOD
    )

    ema50 = calculate_ema(
        closes,
        EMA_SLOW_PERIOD
    )

    rsi = calculate_rsi(
        candles,
        RSI_PERIOD
    )

    if (
        ema9 is None
        or ema20 is None
        or ema50 is None
        or rsi is None
    ):

        return False, ema9, ema20, ema50, rsi

    # RSI MUST BE BETWEEN 40 AND 60

    if not RSI_MIN <= rsi <= RSI_MAX:

        return False, ema9, ema20, ema50, rsi

    # CALL: EMA9 > EMA20 > EMA50

    if direction == "CALL":

        if not (ema9 > ema20 > ema50):

            return False, ema9, ema20, ema50, rsi

    # PUT: EMA9 < EMA20 < EMA50

    elif direction == "PUT":

        if not (ema9 < ema20 < ema50):

            return False, ema9, ema20, ema50, rsi

    return True, ema9, ema20, ema50, rsi


# =====================================================
# STRATEGY 1 — AUTO CHART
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

    highs = [c["high"] for c in w]

    lows = [c["low"] for c in w]

    first_high = max(highs[:6])

    last_high = max(highs[-6:])

    first_low = min(lows[:6])

    last_low = min(lows[-6:])

    up_count = sum(
        candle_direction(c) == 1
        for c in w[-5:]
    )

    down_count = sum(
        candle_direction(c) == -1
        for c in w[-5:]
    )

    if (
        last_high > first_high
        and last_low > first_low
        and up_count >= 3
        and w[-1]["close"] > w[-5]["close"]
    ):

        return "CALL"

    if (
        last_high < first_high
        and last_low < first_low
        and down_count >= 3
        and w[-1]["close"] < w[-5]["close"]
    ):

        return "PUT"

    return None


# =====================================================
# STRATEGY 2 — LEVELS+
# =====================================================

def levels_plus_signal(candles):

    if len(candles) < LEVELS_LOOKBACK + 2:
        return None

    w = candles[-(LEVELS_LOOKBACK + 1):-1]

    support = min(c["low"] for c in w)

    resistance = max(c["high"] for c in w)

    prev = candles[-2]

    last = candles[-1]

    rng = last["high"] - last["low"]

    if rng <= 0:
        return None

    lower_wick = (
        min(last["open"], last["close"])
        - last["low"]
    )

    upper_wick = (
        last["high"]
        - max(last["open"], last["close"])
    )

    near_support = (
        last["low"]
        <= support * (1 + LEVEL_TOUCH_TOLERANCE)
    )

    near_resistance = (
        last["high"]
        >= resistance * (1 - LEVEL_TOUCH_TOLERANCE)
    )

    if (
        near_support
        and last["close"] > support
        and last["close"] > last["open"]
        and lower_wick / rng >= 0.30
        and prev["close"] <= prev["open"]
    ):

        return "CALL"

    if (
        near_resistance
        and last["close"] < resistance
        and last["close"] < last["open"]
        and upper_wick / rng >= 0.30
        and prev["close"] >= prev["open"]
    ):

        return "PUT"

    return None


# =====================================================
# STRATEGIES 3, 4 & 5 — POC 30 / 60 / 120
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

        typical = (
            c["high"]
            + c["low"]
            + c["close"]
        ) / 3.0

        idx = max(
            0,
            min(
                POC_BINS - 1,
                int((typical - low) / step)
            )
        )

        try:

            volume = float(
                c.get("volume", 1.0) or 1.0
            )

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

    poc = calculate_poc(
        candles[:-1],
        period
    )

    if poc is None:
        return None

    prev = candles[-2]

    last = candles[-1]

    if (
        prev["close"] < poc
        and last["close"] > poc
        and last["close"] > last["open"]
    ):

        return "CALL"

    if (
        prev["close"] > poc
        and last["close"] < poc
        and last["close"] < last["open"]
    ):

        return "PUT"

    return None


def poc30_signal(candles):

    return poc_signal(
        candles,
        POC30_PERIOD
    )


def poc60_signal(candles):

    return poc_signal(
        candles,
        POC60_PERIOD
    )


def poc120_signal(candles):

    return poc_signal(
        candles,
        POC120_PERIOD
    )


# =====================================================
# MAIN SIGNAL EVALUATION
# =====================================================

def evaluate_candles_pullback(
    candles,
    symbol=None,
    next_candle_time=None
):

    if len(candles) < MIN_CANDLES:

        return None, "not_enough_candles"

    if symbol and next_candle_time is not None:

        allowed, reason = can_send_signal(
            symbol,
            next_candle_time,
            commit=False
        )

        if not allowed:

            return None, reason

    # FIVE STRATEGIES

    votes = {

        "AUTO_CHART": auto_chart_signal(candles),

        "LEVELS_PLUS": levels_plus_signal(candles),

        "POC_30": poc30_signal(candles),

        "POC_60": poc60_signal(candles),

        "POC_120": poc120_signal(candles)

    }

    call_votes = sum(
        v == "CALL"
        for v in votes.values()
    )

    put_votes = sum(
        v == "PUT"
        for v in votes.values()
    )

    if (
        call_votes >= MIN_STRATEGIES_PASS
        and call_votes > put_votes
    ):

        direction = "CALL"

        passed = call_votes

    elif (
        put_votes >= MIN_STRATEGIES_PASS
        and put_votes > call_votes
    ):

        direction = "PUT"

        passed = put_votes

    else:

        return None, (
            f"NO_SETUP | {votes} | "
            f"CALL={call_votes} PUT={put_votes}"
        )

    # =================================================
    # EMA 9 / 20 / 50 + RSI 14 FILTER
    # =================================================

    confirmed, ema9, ema20, ema50, rsi = ema_rsi_confirmation(
        candles,
        direction
    )

    if not confirmed:

        return None, (
            f"EMA_RSI_FILTER_FAILED | "
            f"Direction={direction} | "
            f"EMA9={ema9} | "
            f"EMA20={ema20} | "
            f"EMA50={ema50} | "
            f"RSI14={rsi}"
        )

    last = candles[-1]

    return {

        "direction": direction,

        "win_prob": int(passed / 5 * 100),

        "passed_rules": passed,

        "total_rules": 5,

        "ref_quote": last["close"],

        "candle_time": last["time"],

        "votes": votes,

        "ema9": ema9,

        "ema20": ema20,

        "ema50": ema50,

        "rsi14": rsi

    }, (
        f"VALID_{direction} | "
        f"votes={passed}/5 | "
        f"EMA9={format_price(ema9)} | "
        f"EMA20={format_price(ema20)} | "
        f"EMA50={format_price(ema50)} | "
        f"RSI14={rsi:.2f}"
    )


# =====================================================
# SETUP QUALITY
# =====================================================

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
        poc60_signal(candles),
        poc120_signal(candles)
    ]

    return round(
        20.0 + 16.0 * sum(
            v is not None for v in votes
        ),
        2
    )


# =====================================================
# OTCHARTS SYMBOLS
# =====================================================

def get_eligible_symbols():

    data = api_get(
        "/v1/symbols",
        params={"venue": VENUE}
    )

    eligible = []

    seen = set()

    for item in data.get("symbols", []):

        symbol = (
            item.get("symbol") or ""
        ).strip()

        if not symbol:
            continue

        if symbol in seen:
            continue

        if not is_clean_pair(symbol):
            continue

        if item.get("open") is False:
            continue

        try:

            payout = float(
                item.get("payout", 0.0)
            )

        except (TypeError, ValueError):

            continue

        if payout < MIN_PAYOUT:
            continue

        seen.add(symbol)

        eligible.append({

            "symbol": symbol,

            "payout": payout

        })

    eligible.sort(
        key=lambda x: (
            -x["payout"],
            x["symbol"]
        )
    )

    return eligible


# =====================================================
# GET CANDLES
# =====================================================

def get_candles(symbol):

    data = api_get(
        "/v1/candles",
        params={
            "venue": VENUE,
            "symbol": symbol,
            "tf": TIMEFRAME,
            "limit": CANDLE_LIMIT
        }
    )

    parsed = []

    for c in data.get("candles", []):

        try:

            parsed.append({

                "time": normalize_ts(c["time"]),

                "open": float(c["open"]),

                "high": float(c["high"]),

                "low": float(c["low"]),

                "close": float(c["close"]),

                "volume": float(
                    c.get("volume", 1.0) or 1.0
                )

            })

        except (KeyError, TypeError, ValueError):

            continue

    parsed.sort(
        key=lambda x: x["time"]
    )

    return (
        parsed[-CANDLE_LIMIT:]
        if len(parsed) >= MIN_CANDLES
        else []
    )


# =====================================================
# DOWNLOAD HISTORIES
# =====================================================

def download_all_histories(eligible):

    histories = {}

    ranked = []

    log(
        f"Scanning {len(eligible)} OTC pairs "
        f"with payout >= {MIN_PAYOUT:.0f}%"
    )

    def fetch(item):

        candles = get_candles(
            item["symbol"]
        )

        enriched = dict(item)

        enriched["setup_score"] = (
            score_setup_quality(candles)
            if candles else 0.0
        )

        return enriched, candles

    with ThreadPoolExecutor(max_workers=6) as pool:

        futures = {
            pool.submit(fetch, item): item
            for item in eligible
        }

        for future in as_completed(futures):

            try:

                item, candles = future.result()

                if candles:

                    histories[item["symbol"]] = candles

                    ranked.append(item)

            except Exception as exc:

                log(
                    f"History error "
                    f"{futures[future]['symbol']}: {exc}"
                )

    ranked.sort(
        key=lambda x: (
            -x["setup_score"],
            -x["payout"],
            x["symbol"]
        )
    )

    return histories, ranked


# =====================================================
# REFRESH PAIRS
# =====================================================

def refresh_ranked_pairs(eligible, histories):

    ranked = []

    for item in eligible:

        sym = item["symbol"]

        try:

            candles = get_candles(sym)

            if candles:

                histories[sym] = candles

                row = dict(item)

                row["setup_score"] = score_setup_quality(
                    candles
                )

                ranked.append(row)

        except Exception as exc:

            log(f"Refresh error {sym}: {exc}")

    ranked.sort(
        key=lambda x: (
            -x["setup_score"],
            -x["payout"],
            x["symbol"]
        )
    )

    return ranked or None


# =====================================================
# BUILD LIVE WINDOW
# =====================================================

def build_live_window(symbol, histories, current_bar):

    hist = histories.get(symbol, [])

    clean = [
        c for c in hist
        if c["time"] < current_bar["time"]
    ]

    return (
        clean[-(CANDLE_LIMIT - 1):]
        + [dict(current_bar)]
    )


# =====================================================
# TRADE RESULT
# =====================================================

def finalize_pending_trade(pending, last_prices):

    sym = pending["symbol"]

    entry = pending.get("entry_price")

    exit_price = (
        pending.get("last_price")
        or last_prices.get(sym)
    )

    if entry is None or exit_price is None:

        log(
            f"{sym}: no entry/exit tick; "
            f"result not reported"
        )

        return

    is_win = (
        (
            pending["direction"] == "CALL"
            and exit_price > entry
        )
        or
        (
            pending["direction"] == "PUT"
            and exit_price < entry
        )
    )

    handle_trade_result(
        sym,
        pending["payout"],
        is_win,
        entry,
        exit_price
    )

    log(
        f"{sym}: estimated result "
        f"{'WIN' if is_win else 'LOSS'}"
    )


# =====================================================
# LIVE STREAM
# =====================================================

def run_live_stream(
    monitored,
    histories,
    current_bars,
    deadline
):

    symbols = [
        x["symbol"]
        for x in monitored
    ]

    payout_map = {
        x["symbol"]: x["payout"]
        for x in monitored
    }

    response = api_get(
        "/v1/stream",
        params={
            "venue": VENUE,
            "symbol": ",".join(symbols)
        },
        stream=True
    )

    connected_symbols = set()

    last_prices = {}

    signals_sent = 0

    locked_order = None

    staged_at = {}

    active_trade = None

    event_name = ""

    # ---------------------------------------------
    # FINAL SIGNAL
    # ---------------------------------------------

    def emit_final_signal(
        sym,
        bar_time,
        quote,
        sec_left,
        signal_data
    ):

        nonlocal signals_sent
        nonlocal active_trade
        nonlocal locked_order

        payout = payout_map.get(
            sym,
            MIN_PAYOUT
        )

        entry_ts = compute_entry_timestamp(
            bar_time
        )

        allowed, reason = can_send_signal(
            sym,
            entry_ts,
            commit=False
        )

        if not allowed:

            log(
                f"{sym}: signal blocked: {reason}"
            )

            return False

        entry_str = datetime.fromtimestamp(
            entry_ts,
            tz=USER_TZ
        ).strftime("%I:%M:%S %p")

        msg = format_signal_message(
            sym,
            payout,
            entry_str,
            signal_data,
            quote
        )

        if not send_telegram_fn(msg):
            return False

        can_send_signal(
            sym,
            entry_ts,
            commit=True
        )

        signals_sent += 1

        active_trade = {

            "symbol": sym,

            "payout": payout,

            "direction": signal_data["direction"],

            "entry_time": entry_ts,

            "expiry_time": entry_ts + EXPIRATION,

            "entry_price": None,

            "last_price": quote

        }

        locked_order = None

        log(
            f"{sym}: FINAL "
            f"{signal_data['direction']} "
            f"{signal_data['passed_rules']}/5; "
            f"next candle {entry_str}"
        )

        return True

    log(
        "Stream monitoring: "
        + ", ".join(symbols)
    )

    try:

        for raw_line in response.iter_lines(
            decode_unicode=True,
            chunk_size=1
        ):

            now = datetime.now(
                USER_TZ
            ).timestamp()

            if active_trade:

                if now >= active_trade["expiry_time"] + 3:

                    finalize_pending_trade(
                        active_trade,
                        last_prices
                    )

                    return "stop"

            if (
                signals_sent >= MAX_SIGNALS_PER_RUN
                and active_trade is None
            ):

                return "stop"

            if (
                active_trade is None
                and locked_order is None
                and time.time() - last_scan_time >= RESCAN_INTERVAL
            ):

                return "rescan"

            if (
                active_trade is None
                and locked_order is None
                and now >= deadline
            ):

                return "stop"

            if not raw_line:

                event_name = ""

                continue

            line = (
                raw_line.decode(
                    "utf-8",
                    errors="replace"
                ).strip()
                if isinstance(raw_line, bytes)
                else raw_line.strip()
            )

            if not line or line.startswith(":"):
                continue

            if line.startswith("event:"):

                event_name = line[6:].strip()

                continue

            if not line.startswith("data:"):
                continue

            try:

                data = json.loads(
                    line[5:].strip()
                )

            except json.JSONDecodeError:

                continue

            if event_name == "connected":

                connected_symbols = set(
                    data.get("symbols", [])
                )

                log(
                    "Connected: "
                    + ", ".join(
                        sorted(connected_symbols)
                    )
                )

                continue

            if event_name != "tick":
                continue

            symbol = data.get("symbol")

            if (
                connected_symbols
                and symbol not in connected_symbols
            ):

                continue

            try:

                price = float(data["price"])

                feed_time = normalize_ts(
                    data["time"]
                )

            except (KeyError, TypeError, ValueError):

                continue

            last_prices[symbol] = price

            # -------------------------------------
            # ACTIVE TRADE MONITORING
            # -------------------------------------

            if active_trade:

                if symbol == active_trade["symbol"]:

                    active_trade["last_price"] = price

                    if (
                        active_trade["entry_price"] is None
                        and feed_time >= active_trade["entry_time"]
                    ):

                        active_trade["entry_price"] = price

                        log(
                            f"{symbol}: entry quote "
                            f"{format_price(price)}"
                        )

                    if feed_time >= active_trade["expiry_time"]:

                        finalize_pending_trade(
                            active_trade,
                            last_prices
                        )

                        return "stop"

                continue

            # -------------------------------------
            # CANDLE MANAGEMENT
            # -------------------------------------

            bucket = (
                feed_time // TIMEFRAME
            ) * TIMEFRAME

            if symbol not in current_bars:

                hist = histories.get(
                    symbol,
                    []
                )

                matching = [
                    c for c in hist
                    if c["time"] == bucket
                ]

                histories[symbol] = [
                    c for c in hist
                    if c["time"] < bucket
                ]

                if matching:

                    base = matching[-1]

                    current_bars[symbol] = {

                        "time": bucket,

                        "open": base["open"],

                        "high": max(
                            base["high"],
                            price
                        ),

                        "low": min(
                            base["low"],
                            price
                        ),

                        "close": price

                    }

                else:

                    current_bars[symbol] = {

                        "time": bucket,

                        "open": price,

                        "high": price,

                        "low": price,

                        "close": price

                    }

                continue

            current = current_bars[symbol]

            if bucket > current["time"]:

                closed_bar = dict(current)

                histories.setdefault(
                    symbol,
                    []
                ).append(closed_bar)

                histories[symbol] = histories[symbol][
                    -CANDLE_LIMIT:
                ]

                # ---------------------------------
                # PRE-ALERT FINAL RECHECK
                # ---------------------------------

                if (
                    locked_order
                    and locked_order["symbol"] == symbol
                    and locked_order["bar_time"] == closed_bar["time"]
                ):

                    signal, diag = evaluate_candles_pullback(
                        histories[symbol],
                        symbol,
                        compute_entry_timestamp(
                            closed_bar["time"]
                        )
                    )

                    if signal:

                        if emit_final_signal(
                            symbol,
                            closed_bar["time"],
                            price,
                            1,
                            signal
                        ):

                            active_trade["entry_price"] = price

                    else:

                        log(
                            f"{symbol}: pre-alert cancelled: "
                            f"{diag}"
                        )

                        send_cancelled_pair_alert(
                            symbol,
                            locked_order["direction"]
                        )

                        locked_order = None

                current_bars[symbol] = {

                    "time": bucket,

                    "open": price,

                    "high": price,

                    "low": price,

                    "close": price

                }

                current = current_bars[symbol]

                if active_trade:
                    continue

            else:

                current["high"] = max(
                    current["high"],
                    price
                )

                current["low"] = min(
                    current["low"],
                    price
                )

                current["close"] = price

            seconds_left = (
                current["time"] + TIMEFRAME
            ) - feed_time

            # -------------------------------------
            # PRE-ALERT
            # -------------------------------------

            if (
                locked_order is None
                and PRE_ALERT_MIN <= seconds_left <= PRE_ALERT_MAX
            ):

                if now - staged_at.get(symbol, 0) >= 2:

                    staged_at[symbol] = now

                    window = build_live_window(
                        symbol,
                        histories,
                        current
                    )

                    signal, diag = evaluate_candles_pullback(
                        window,
                        symbol,
                        compute_entry_timestamp(
                            current["time"]
                        )
                    )

                    log(
                        f"{symbol} "
                        f"({int(seconds_left)}s): {diag}"
                    )

                    if signal:

                        entry_str = datetime.fromtimestamp(
                            compute_entry_timestamp(
                                current["time"]
                            ),
                            tz=USER_TZ
                        ).strftime("%I:%M:%S %p")

                        payout = payout_map.get(
                            symbol,
                            MIN_PAYOUT
                        )

                        locked_order = {

                            "symbol": symbol,

                            "bar_time": current["time"],

                            "direction": signal["direction"]

                        }

                        send_pre_signal_pair_alert(
                            symbol,
                            payout,
                            entry_str,
                            seconds_left,
                            signal["direction"]
                        )

            if (
                locked_order
                and symbol != locked_order["symbol"]
            ):

                continue

            # -------------------------------------
            # FINAL CONFIRMATION WINDOW
            # -------------------------------------

            if (
                CONFIRM_WINDOW_MIN <= seconds_left <= CONFIRM_WINDOW_MAX
                and not current.get("final_verified")
            ):

                window = build_live_window(
                    symbol,
                    histories,
                    current
                )

                signal, diag = evaluate_candles_pullback(
                    window,
                    symbol,
                    compute_entry_timestamp(
                        current["time"]
                    )
                )

                if signal:

                    current["final_verified"] = True

                    emit_final_signal(
                        symbol,
                        current["time"],
                        price,
                        seconds_left,
                        signal
                    )

                elif seconds_left <= 1.0:

                    current["final_verified"] = True

                    if (
                        locked_order
                        and locked_order["symbol"] == symbol
                    ):

                        log(
                            f"{symbol}: final check failed: "
                            f"{diag}"
                        )

                        send_cancelled_pair_alert(
                            symbol,
                            locked_order["direction"]
                        )

                        locked_order = None

    finally:

        response.close()

    return (
        "stop"
        if signals_sent >= MAX_SIGNALS_PER_RUN
        else "reconnect"
    )


# =====================================================
# SYMBOL RETRY
# =====================================================

def fetch_eligible_with_retry(deadline):

    while True:

        try:

            return get_eligible_symbols()

        except Exception as exc:

            remaining = (
                deadline
                - datetime.now(USER_TZ).timestamp()
            )

            if remaining <= 3:
                raise

            wait = min(
                4.0,
                max(1.0, remaining - 1.0)
            )

            log(
                f"Symbols request failed ({exc}); "
                f"retrying in {wait:.1f}s"
            )

            time.sleep(wait)


# =====================================================
# MAIN
# =====================================================

def main():

    global last_scan_time

    log(
        f"{VERSION} starting | "
        f"M1 | expiry 60s | "
        f"5 strategies | "
        f"EMA9/20/50 | RSI14 40-60 | "
        f"min payout {MIN_PAYOUT:.0f}%"
    )

    if (
        not API_KEY
        or not TELEGRAM_TOKEN
        or not TELEGRAM_CHAT_ID
    ):

        log(
            "Missing credentials: set "
            "OTCHARTS_API_KEY, TELEGRAM_TOKEN, "
            "TELEGRAM_CHAT_ID"
        )

        sys.exit(1)

    deadline = (
        datetime.now(USER_TZ).timestamp()
        + MAX_WAIT_SECONDS
    )

    try:

        eligible = fetch_eligible_with_retry(
            deadline
        )

    except Exception as exc:

        log(
            f"Unable to load eligible symbols: {exc}"
        )

        sys.exit(0)

    if not eligible:

        log(
            f"No open clean OTC pairs with "
            f"payout >= {MIN_PAYOUT:.0f}%"
        )

        sys.exit(0)

    histories, ranked = download_all_histories(
        eligible
    )

    if not ranked:

        log(
            "No usable candle history available"
        )

        sys.exit(0)

    active_limit = min(
        MAX_STREAM_PAIRS,
        len(ranked)
    )

    current_bars = {}

    reconnects = 0

    last_scan_time = time.time()

    log(
        "Selected: "
        + ", ".join(
            f"{x['symbol']}({x['setup_score']})"
            for x in ranked[:active_limit]
        )
    )

    while (
        datetime.now(USER_TZ).timestamp()
        < deadline
    ):

        try:

            status = run_live_stream(
                ranked[:active_limit],
                histories,
                current_bars,
                deadline
            )

            if status == "stop":
                break

            if status == "rescan":

                log(
                    "Refreshing pair ranking..."
                )

                refreshed = refresh_ranked_pairs(
                    eligible,
                    histories
                )

                if refreshed:

                    ranked = refreshed

                    active_limit = min(
                        MAX_STREAM_PAIRS,
                        len(ranked)
                    )

                    current_bars.clear()

                last_scan_time = time.time()

                continue

            reconnects += 1

            if reconnects > MAX_RECONNECTS:
                break

            wait = min(
                7.0,
                max(
                    2.0,
                    deadline
                    - datetime.now(USER_TZ).timestamp()
                )
            )

            log(
                f"Stream disconnected; "
                f"reconnecting in {wait:.1f}s"
            )

            time.sleep(wait)

        except StreamBadRequestError as exc:

            log(
                f"Stream rejected request: {exc}"
            )

            if active_limit > 1:

                active_limit -= 1

                time.sleep(1.5)

                continue

            break

        except StreamRateLimitError as exc:

            reconnects += 1

            if reconnects > MAX_RECONNECTS:
                break

            wait = min(
                exc.retry_after,
                max(
                    0,
                    deadline
                    - datetime.now(USER_TZ).timestamp()
                )
            )

            if wait <= 2:
                break

            log(
                f"Rate limited; waiting {wait}s"
            )

            time.sleep(wait)

        except Exception as exc:

            reconnects += 1

            log(
                f"Stream error: {exc}"
            )

            if reconnects > MAX_RECONNECTS:
                break

            time.sleep(
                min(
                    7.0,
                    max(
                        2.0,
                        deadline
                        - datetime.now(USER_TZ).timestamp()
                    )
                )
            )

    log(
        f"{VERSION} finished"
    )


if __name__ == "__main__":

    main()
