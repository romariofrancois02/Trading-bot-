import os
import sys
import json
import time
import logging
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# ============================================================
# ROMARIO CANDLE SCAN 15 — LOW API USAGE 1.1
# PURE PRICE ACTION
#
# OTC | M1 | 15 CLOSED CANDLES | EXPIRATION 60s
# Maximum 5 pairs downloaded and monitored
# One history download per pair per Run
# One signal maximum per Run
#
# MANUAL ALERTS ONLY — NO AUTOMATIC TRADING
# ============================================================

VERSION = "ROMARIO CANDLE SCAN 15 — LOW API USAGE 1.1"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

# API USAGE CONTROL
CANDLE_LIMIT = 60
ANALYSIS_CANDLES = 15
MIN_HISTORY = 30

MAX_PAIRS_TO_SCAN = 5
MAX_SIGNALS_PER_RUN = 1

MIN_PAYOUT = 92.0

MAX_WAIT_SECONDS = 580
MAX_RECONNECTS = 3

# Direct alert 8–12 seconds before next candle
SIGNAL_SECONDS_MIN = 8
SIGNAL_SECONDS_MAX = 12

# PRICE ACTION SETTINGS
MIN_DIRECTION_SCORE = 6
MIN_SCORE_MARGIN = 2

SR_LOOKBACK = 10
SR_PROXIMITY = 0.18

SKIP_SYMBOLS = {
    "LBPUSD_otc",
    "LBPUSD-OTC",
    "LBPUSD-otc"
}

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10

TELEGRAM_ATTEMPTS = 2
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

sent_candles = set()
symbol_503_until = {}


# ============================================================
# EXCEPTIONS
# ============================================================

class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


class StreamBadRequestError(Exception):
    pass


# ============================================================
# BASIC FUNCTIONS
# ============================================================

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
            "User-Agent": "Romario-Candle-Scan-15/1.1",
            "Accept": "application/json"
        })

    return _thread_local.session


def normalize_payout(raw_value):

    payout = float(raw_value)

    if 0.0 < payout <= 1.0:
        payout *= 100.0

    return payout


def format_display_pair(symbol):

    raw = str(symbol).strip()

    suffix = ""
    core = raw

    if raw.lower().endswith("_otc") or raw.lower().endswith("-otc"):
        core = raw[:-4]
        suffix = "_otc"

    clean = core.replace("/", "").replace("#", "")

    if len(clean) == 6 and clean.isalpha():
        return (
            f"{clean[:3].upper()}/"
            f"{clean[3:].upper()}{suffix}"
        )

    return raw


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def is_symbol_blocked(symbol):

    s = str(symbol).strip()

    if s in SKIP_SYMBOLS:
        return True

    with _state_lock:
        until = symbol_503_until.get(s, 0.0)

    return time.time() < until


def register_symbol_503(symbol):

    with _state_lock:
        symbol_503_until[str(symbol).strip()] = time.time() + 1800


# ============================================================
# API REQUEST
# ============================================================

def api_get(path, params=None, stream=False):

    url = BASE_URL + path

    symbol_param = (params or {}).get("symbol", "")

    single_symbol = (
        bool(symbol_param)
        and "," not in str(symbol_param)
    )

    attempts = 1 if stream else (2 if single_symbol else 3)

    backoffs = (1.0, 2.0, 3.0)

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
                        int(float(
                            response.headers.get("Retry-After", 30)
                        ))
                    )
                except (TypeError, ValueError):
                    wait = 30

                response.close()

                raise StreamRateLimitError(
                    "OTCharts rate limit",
                    wait
                )

            if response.status_code in (502, 503, 504):

                status = response.status_code
                response.close()

                if status == 503 and single_symbol:

                    register_symbol_503(symbol_param)

                    raise RuntimeError(
                        f"503 for {symbol_param}; cooldown 30 minutes"
                    )

                if attempt < attempts:

                    time.sleep(
                        backoffs[min(
                            attempt - 1,
                            len(backoffs) - 1
                        )]
                    )

                    continue

                raise RuntimeError(
                    f"OTCharts HTTP {status}"
                )

            response.raise_for_status()

            return response if stream else response.json()

        except (
            StreamRateLimitError,
            StreamBadRequestError
        ):
            raise

        except Exception:

            if response is not None:
                response.close()

            if attempt >= attempts:
                raise

            time.sleep(
                backoffs[min(
                    attempt - 1,
                    len(backoffs) - 1
                )]
            )

    raise RuntimeError("OTCharts request failed")


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(message):

    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:

        log("Telegram credentials missing")
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_TOKEN}/sendMessage"
    )

    for attempt in range(TELEGRAM_ATTEMPTS):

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
                f"{response.text[:150]}"
            )

        except Exception as exc:

            log(f"Telegram error: {exc}")

        finally:

            if response is not None:
                response.close()

        if attempt + 1 < TELEGRAM_ATTEMPTS:
            time.sleep(0.5)

    return False


# ============================================================
# CANDLE ANALYSIS
# ============================================================

def candle_direction(c):

    if c["close"] > c["open"]:
        return "CALL"

    if c["close"] < c["open"]:
        return "PUT"

    return "FLAT"


def candle_parts(c):

    full_range = max(
        c["high"] - c["low"],
        1e-12
    )

    body = abs(c["close"] - c["open"])

    upper = max(
        0.0,
        c["high"] - max(c["open"], c["close"])
    )

    lower = max(
        0.0,
        min(c["open"], c["close"]) - c["low"]
    )

    return {
        "range": full_range,
        "body": body,
        "body_ratio": body / full_range,
        "upper_wick": upper,
        "lower_wick": lower,
        "upper_ratio": upper / full_range,
        "lower_ratio": lower / full_range
    }


def analyze_price_action(candles):

    """
    Exactly 15 latest CLOSED candles.
    Score is NOT a win probability.
    """

    if len(candles) < ANALYSIS_CANDLES:
        return None, "not_enough_closed_candles"

    cs = candles[-ANALYSIS_CANDLES:]

    last = cs[-1]
    previous = cs[-2]

    parts = [candle_parts(c) for c in cs]

    last_parts = parts[-1]

    call_score = 0
    put_score = 0

    reasons = []

    # 1. MARKET STRUCTURE

    older = cs[:7]
    newer = cs[7:]

    old_high = max(c["high"] for c in older)
    old_low = min(c["low"] for c in older)

    new_high = max(c["high"] for c in newer)
    new_low = min(c["low"] for c in newer)

    if new_high > old_high and new_low > old_low:

        call_score += 2
        reasons.append("structure higher highs/lows")

    elif new_high < old_high and new_low < old_low:

        put_score += 2
        reasons.append("structure lower highs/lows")

    # 2. LAST FIVE CANDLE PRESSURE

    recent = cs[-5:]

    call_bodies = sum(
        abs(c["close"] - c["open"])
        for c in recent
        if candle_direction(c) == "CALL"
    )

    put_bodies = sum(
        abs(c["close"] - c["open"])
        for c in recent
        if candle_direction(c) == "PUT"
    )

    if call_bodies > put_bodies * 1.25:

        call_score += 2
        reasons.append("buyers' body pressure")

    elif put_bodies > call_bodies * 1.25:

        put_score += 2
        reasons.append("sellers' body pressure")

    # 3. ENGULFING PATTERN

    prev_top = max(
        previous["open"],
        previous["close"]
    )

    prev_bottom = min(
        previous["open"],
        previous["close"]
    )

    last_top = max(
        last["open"],
        last["close"]
    )

    last_bottom = min(
        last["open"],
        last["close"]
    )

    if (
        candle_direction(previous) == "PUT"
        and candle_direction(last) == "CALL"
        and last_top >= prev_top
        and last_bottom <= prev_bottom
    ):

        call_score += 2
        reasons.append("bullish body engulfing")

    elif (
        candle_direction(previous) == "CALL"
        and candle_direction(last) == "PUT"
        and last_top >= prev_top
        and last_bottom <= prev_bottom
    ):

        put_score += 2
        reasons.append("bearish body engulfing")

    # 4. REJECTION WICKS

    if (
        last_parts["lower_wick"]
        >= max(last_parts["body"] * 1.5, 1e-12)
        and last_parts["lower_ratio"] >= 0.35
    ):

        call_score += 2
        reasons.append("lower-wick rejection")

    if (
        last_parts["upper_wick"]
        >= max(last_parts["body"] * 1.5, 1e-12)
        and last_parts["upper_ratio"] >= 0.35
    ):

        put_score += 2
        reasons.append("upper-wick rejection")

    # 5. CLOSE LOCATION

    close_location = (
        (last["close"] - last["low"])
        / max(last["high"] - last["low"], 1e-12)
    )

    if (
        close_location >= 0.80
        and candle_direction(last) == "CALL"
    ):

        call_score += 1
        reasons.append("strong bullish close")

    elif (
        close_location <= 0.20
        and candle_direction(last) == "PUT"
    ):

        put_score += 1
        reasons.append("strong bearish close")

    # 6. BREAKOUT OF PRIOR TEN CANDLES

    prior = cs[-11:-1]

    prior_high = max(c["high"] for c in prior)
    prior_low = min(c["low"] for c in prior)

    if last["close"] > prior_high:

        call_score += 2
        reasons.append("close above recent resistance")

    elif last["close"] < prior_low:

        put_score += 2
        reasons.append("close below recent support")

    # 7. SUPPORT AND RESISTANCE

    recent_ranges = [
        p["range"]
        for p in parts[-SR_LOOKBACK:]
    ]

    avg_range = (
        sum(recent_ranges)
        / max(len(recent_ranges), 1)
    )

    support = min(
        c["low"] for c in cs[-SR_LOOKBACK:]
    )

    resistance = max(
        c["high"] for c in cs[-SR_LOOKBACK:]
    )

    near_support = (
        last["close"] - support
    ) <= avg_range * SR_PROXIMITY

    near_resistance = (
        resistance - last["close"]
    ) <= avg_range * SR_PROXIMITY

    if near_resistance:

        if last_parts["upper_ratio"] > 0.20:

            put_score += 1
            reasons.append(
                "resistance rejection risk for CALL"
            )

    if near_support:

        if last_parts["lower_ratio"] > 0.20:

            call_score += 1
            reasons.append(
                "support rejection risk for PUT"
            )

    # 8. LAST THREE CANDLE SEQUENCE

    dirs = [
        candle_direction(c)
        for c in cs[-3:]
    ]

    if dirs.count("CALL") == 3:

        call_score += 1
        reasons.append("three bullish closes")

    elif dirs.count("PUT") == 3:

        put_score += 1
        reasons.append("three bearish closes")

    # 9. AVOID DOJI / TINY CANDLE

    tiny_last = last_parts["body_ratio"] < 0.12

    if tiny_last:
        return None, "last_closed_candle_indecision"

    # 10. FINAL DIRECTION

    if (
        call_score >= MIN_DIRECTION_SCORE
        and call_score - put_score >= MIN_SCORE_MARGIN
    ):

        direction = "CALL"

    elif (
        put_score >= MIN_DIRECTION_SCORE
        and put_score - call_score >= MIN_SCORE_MARGIN
    ):

        direction = "PUT"

    else:

        return None, (
            f"price_action_not_clear "
            f"(CALL {call_score} / PUT {put_score})"
        )

    # BLOCK STRONG OPPOSING REJECTION

    if (
        direction == "CALL"
        and near_resistance
        and last_parts["upper_ratio"] >= 0.35
    ):

        return None, "blocked_call_near_resistance_rejection"

    if (
        direction == "PUT"
        and near_support
        and last_parts["lower_ratio"] >= 0.35
    ):

        return None, "blocked_put_near_support_rejection"

    margin = abs(call_score - put_score)

    grade = (
        "HIGH"
        if margin >= 5 and max(call_score, put_score) >= 9
        else "MEDIUM"
    )

    details = {
        "direction": direction,
        "call_score": call_score,
        "put_score": put_score,
        "grade": grade,
        "reasons": reasons[:6],
        "support": support,
        "resistance": resistance,
        "last_close": last["close"],
        "candles_used": ANALYSIS_CANDLES,
        "candle_time": last["time"]
    }

    return details, "ok"


# ============================================================
# SIGNAL MESSAGE
# ============================================================

def format_signal(symbol, payout, entry_ts, analysis):

    entry_str = datetime.fromtimestamp(
        entry_ts,
        tz=USER_TZ
    ).strftime("%I:%M:%S %p")

    emoji = (
        "🟢"
        if analysis["direction"] == "CALL"
        else "🔴"
    )

    reason_text = "\n".join(
        f"• {r}"
        for r in analysis["reasons"]
    ) or "• Price-action structure"

    return (
        f"🕯️ {VERSION}\n"
        f"{emoji} {analysis['direction']} | "
        f"{format_display_pair(symbol)}\n"
        f"💰 Payout: {payout:.0f}%\n"
        f"⏱️ M1 | Expiration: 60s\n"
        f"🔎 Bouji fèmen analize: 15\n"
        f"📊 Price action: {analysis['grade']}\n"
        f"🟢 CALL score: {analysis['call_score']} | "
        f"🔴 PUT score: {analysis['put_score']}\n"
        f"📍 Support: {format_price(analysis['support'])}\n"
        f"📍 Resistance: {format_price(analysis['resistance'])}\n"
        f"🧠 Sa analiz la jwenn:\n"
        f"{reason_text}\n"
        f"🎯 Entry: {entry_str} UTC-5\n"
        f"⚠️ Score la pa yon win-rate ni garanti. "
        f"Alèt manyèl sèlman."
    )


# ============================================================
# SYMBOL SELECTION
# ONE SYMBOL LIST REQUEST PER RUN
# ============================================================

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

        if is_symbol_blocked(symbol):
            continue

        if item.get("open") is False:
            continue

        try:

            payout = normalize_payout(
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

    # Highest payout first
    eligible.sort(
        key=lambda x: (
            -x["payout"],
            x["symbol"]
        )
    )

    # IMPORTANT:
    # Only five pairs are downloaded.
    selected = eligible[:MAX_PAIRS_TO_SCAN]

    log(
        f"Eligible pairs: {len(eligible)} | "
        f"Selected for candle download: {len(selected)}"
    )

    return selected


# ============================================================
# CANDLE DOWNLOAD
# ONLY SELECTED PAIRS
# ONE DOWNLOAD PER PAIR
# ============================================================

def get_candles(symbol, limit=CANDLE_LIMIT):

    if is_symbol_blocked(symbol):
        return []

    data = api_get(
        "/v1/candles",
        params={
            "venue": VENUE,
            "symbol": symbol,
            "tf": TIMEFRAME,
            "limit": limit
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
                "volume": float(c.get("volume", 0) or 0)
            })

        except (KeyError, TypeError, ValueError):
            continue

    parsed.sort(
        key=lambda x: x["time"]
    )

    return parsed[-limit:]


def download_histories(selected):

    histories = {}
    ranked = []
    forming_candles = {}

    current_bucket = (
        int(time.time()) // TIMEFRAME
    ) * TIMEFRAME

    def fetch(item):

        candles = get_candles(
            item["symbol"],
            CANDLE_LIMIT
        )

        closed = [
            c for c in candles
            if c["time"] < current_bucket
        ]

        # Preserve the API's current forming candle
        # as a starting point for live aggregation.
        forming = next(
            (
                c for c in candles
                if c["time"] == current_bucket
            ),
            None
        )

        analysis, _ = analyze_price_action(closed)

        quality = 0

        if analysis:

            quality = max(
                analysis["call_score"],
                analysis["put_score"]
            )

        return item, closed, forming, quality

    with ThreadPoolExecutor(
        max_workers=min(5, len(selected) or 1)
    ) as pool:

        futures = {
            pool.submit(fetch, item): item
            for item in selected
        }

        for future in as_completed(futures):

            try:

                item, candles, forming, quality = (
                    future.result()
                )

                symbol = item["symbol"]

                if len(candles) < MIN_HISTORY:

                    log(
                        f"{symbol}: insufficient history "
                        f"({len(candles)} candles)"
                    )

                    continue

                histories[symbol] = candles[-CANDLE_LIMIT:]

                if forming is not None:
                    forming_candles[symbol] = forming

                row = dict(item)
                row["quality"] = quality

                ranked.append(row)

                log(
                    f"{symbol} | payout={item['payout']:.0f}% "
                    f"| history={len(candles)} "
                    f"| quality={quality}"
                )

            except Exception as exc:

                log(
                    f"History error "
                    f"{futures[future]['symbol']}: {exc}"
                )

    ranked.sort(
        key=lambda x: (
            -x["quality"],
            -x["payout"],
            x["symbol"]
        )
    )

    return histories, ranked, forming_candles


# ============================================================
# SEND ONE SIGNAL
# NO EXTRA PAYOUT API REQUEST
# ============================================================

def send_direct_signal(
    symbol,
    bar_time,
    payout,
    analysis
):

    entry_ts = int(bar_time) + TIMEFRAME

    key = (
        symbol,
        entry_ts
    )

    with _state_lock:

        if key in sent_candles:
            return False

    if payout < MIN_PAYOUT:
        return False

    message = format_signal(
        symbol,
        payout,
        entry_ts,
        analysis
    )

    if not send_telegram(message):
        return False

    with _state_lock:
        sent_candles.add(key)

    log(
        f"DIRECT {analysis['direction']} sent: "
        f"{symbol} | entry={entry_ts}"
    )

    return True


# ============================================================
# LIVE STREAM
# ONE CONNECTION
# MAXIMUM FIVE PAIRS
# ============================================================

def run_live_stream(
    monitored,
    histories,
    current_bars,
    deadline
):

    symbols = [
        x["symbol"]
        for x in monitored
        if not is_symbol_blocked(x["symbol"])
    ]

    if not symbols:
        return "stop"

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

    signals_sent = 0

    last_eval_key = set()

    event_name = ""

    try:

        for raw_line in response.iter_lines(
            decode_unicode=True,
            chunk_size=1
        ):

            now = time.time()

            if signals_sent >= MAX_SIGNALS_PER_RUN:
                return "stop"

            if now >= deadline:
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
                    f"Stream connected: "
                    f"{len(connected_symbols)} pairs"
                )

                continue

            if event_name != "tick":
                continue

            symbol = data.get("symbol")

            if symbol not in payout_map:
                continue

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

            except (
                KeyError,
                TypeError,
                ValueError
            ):
                continue

            bucket = (
                feed_time // TIMEFRAME
            ) * TIMEFRAME

            # FIRST TICK FOR SYMBOL

            if symbol not in current_bars:

                current_bars[symbol] = {
                    "time": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "trusted": False
                }

                continue

            current = current_bars[symbol]

            # NEW MINUTE = PREVIOUS CANDLE CLOSED

            if bucket > current["time"]:

                # Append previous candle only if it was
                # seeded from API or observed from its start.
                if current.get("trusted", False):

                    closed_bar = {
                        "time": current["time"],
                        "open": current["open"],
                        "high": current["high"],
                        "low": current["low"],
                        "close": current["close"],
                        "volume": 0.0
                    }

                    histories.setdefault(
                        symbol, []
                    ).append(closed_bar)

                    histories[symbol] = histories[symbol][
                        -CANDLE_LIMIT:
                    ]

                current_bars[symbol] = {
                    "time": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "trusted": True
                }

                current = current_bars[symbol]

            elif bucket < current["time"]:

                # Ignore late/out-of-order ticks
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

            # SECONDS REMAINING

            seconds_left = (
                current["time"] + TIMEFRAME
            ) - feed_time

            if not (
                SIGNAL_SECONDS_MIN
                <= seconds_left
                <= SIGNAL_SECONDS_MAX
            ):
                continue

            eval_key = (
                symbol,
                current["time"]
            )

            if eval_key in last_eval_key:
                continue

            last_eval_key.add(eval_key)

            closed_history = histories.get(
                symbol,
                []
            )

            if len(closed_history) < ANALYSIS_CANDLES:

                log(
                    f"{symbol}: not enough closed candles"
                )

                continue

            # EXACTLY 15 CLOSED CANDLES

            analysis, diagnostic = analyze_price_action(
                closed_history
            )

            log(
                f"{symbol} | {int(seconds_left)}s left | "
                f"{diagnostic} | "
                f"{analysis if analysis else 'NO SIGNAL'}"
            )

            if not analysis:
                continue

            if send_direct_signal(
                symbol,
                current["time"],
                payout_map[symbol],
                analysis
            ):

                signals_sent += 1

                return "stop"

    finally:

        response.close()

    return "reconnect"


# ============================================================
# MAIN
# ============================================================

def main():

    log(
        f"{VERSION} starting | "
        f"OTC M1 | 15 CLOSED candles | "
        f"MAX PAIRS={MAX_PAIRS_TO_SCAN} | "
        f"PAYOUT >= {MIN_PAYOUT:.0f}%"
    )

    if (
        not API_KEY
        or not TELEGRAM_TOKEN
        or not TELEGRAM_CHAT_ID
    ):

        log(
            "Missing OTCHARTS_API_KEY, "
            "TELEGRAM_TOKEN or TELEGRAM_CHAT_ID"
        )

        sys.exit(1)

    deadline = time.time() + MAX_WAIT_SECONDS

    # STEP 1: ONE SYMBOL LIST REQUEST

    try:

        selected = get_eligible_symbols()

    except Exception as exc:

        log(f"Symbol list error: {exc}")
        return

    if not selected:

        log("No eligible OTC pairs")
        return

    # STEP 2: DOWNLOAD ONLY FIVE PAIRS

    histories, ranked, forming = download_histories(
        selected
    )

    if not ranked:

        log("No pairs have enough closed candle history")
        return

    # STEP 3: PREPARE LIVE CANDLES

    active_limit = min(
        MAX_PAIRS_TO_SCAN,
        len(ranked)
    )

    monitored = ranked[:active_limit]

    current_bars = {}

    for symbol, candle in forming.items():

        current_bars[symbol] = {
            "time": candle["time"],
            "open": candle["open"],
            "high": candle["high"],
            "low": candle["low"],
            "close": candle["close"],
            "trusted": True
        }

    log(
        f"Scanner ready | "
        f"Monitoring {len(monitored)} pairs"
    )

    for item in monitored:

        log(
            f"MONITOR: {item['symbol']} | "
            f"Payout {item['payout']:.0f}%"
        )

    # STEP 4: ONE LIVE STREAM

    reconnects = 0

    while time.time() < deadline:

        try:

            status = run_live_stream(
                monitored,
                histories,
                current_bars,
                deadline
            )

            if status == "stop":
                break

            reconnects += 1

            if reconnects > MAX_RECONNECTS:
                break

            log(
                f"Stream reconnect "
                f"{reconnects}/{MAX_RECONNECTS}"
            )

            time.sleep(2)

        except StreamBadRequestError as exc:

            log(f"Stream bad request: {exc}")
            break

        except StreamRateLimitError as exc:

            log(
                f"OTCharts rate limit: "
                f"{exc.retry_after}s"
            )

            break

        except Exception as exc:

            reconnects += 1

            log(f"Stream error: {exc}")

            if reconnects > MAX_RECONNECTS:
                break

            time.sleep(3)

    log(
        f"{VERSION} finished | "
        f"Signals sent: {len(sent_candles)}"
    )


# ============================================================
# START
# ============================================================

if __name__ == "__main__":

    try:

        main()

    except KeyboardInterrupt:

        log("Stopped by user")
