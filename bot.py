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
# ROMARIO CANDLE SCAN 15 — PURE PRICE ACTION
# OTC M1 | 15 CLOSED CANDLES | 60s EXPIRATION
# Scans up to 5 pairs and selects the best valid setup.
# Manual Telegram alerts only — NO automatic trading.
# Result is an OTCharts candle estimate, not Pocket Option proof.
# ============================================================

VERSION = "ROMARIO CANDLE SCAN 15 — PURE PRICE ACTION"
BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60
CANDLE_LIMIT = 150
ANALYSIS_CANDLES = 15
MIN_HISTORY = 15

MIN_PAYOUT = 92.0
MAX_SCAN_PAIRS = 5
MAX_STREAM_PAIRS = 5
MAX_WAIT_SECONDS = 580
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 120

SIGNAL_SECONDS_MIN = 8
SIGNAL_SECONDS_MAX = 12

MIN_DIRECTION_SCORE = 6
MIN_SCORE_MARGIN = 2
SR_LOOKBACK = 10
SR_PROXIMITY = 0.18

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10
TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (2, 5)
RESULT_RETRIES = 4
RESULT_CHECK_DELAY = 4

SKIP_SYMBOLS = {"LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc"}
USER_TZ = timezone(timedelta(hours=-5))

API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

_thread_local = threading.local()
_lock = threading.Lock()
sent_candles = set()
blocked_symbols = {}
last_scan_time = time.time()


class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


class StreamBadRequestError(Exception):
    pass


def log(message):
    logging.info(message)


def normalize_ts(value):
    value = int(float(value))
    return value // 1000 if value > 10_000_000_000 else value


def get_session():
    if not hasattr(_thread_local, "session"):
        _thread_local.session = requests.Session()
        _thread_local.session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": "Romario-Candle-Scan-15/2.0",
            "Accept": "application/json"
        })
    return _thread_local.session


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    symbol = (params or {}).get("symbol", "")
    single = bool(symbol) and "," not in str(symbol)
    attempts = 1 if stream else (2 if single else 4)
    delays = (0.8, 1.5, 2.5)

    for attempt in range(attempts):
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
            if response.status_code in (502, 503, 504):
                status = response.status_code
                response.close()
                if status == 503 and single:
                    with _lock:
                        blocked_symbols[str(symbol)] = time.time() + 1800
                    raise RuntimeError(f"503 for {symbol}; cooldown 30 minutes")
                if attempt < attempts - 1:
                    time.sleep(delays[min(attempt, len(delays) - 1)])
                    continue
                raise RuntimeError(f"OTCharts HTTP {status}")
            response.raise_for_status()
            return response if stream else response.json()
        except (StreamRateLimitError, StreamBadRequestError):
            raise
        except Exception:
            if response is not None:
                response.close()
            if attempt >= attempts - 1:
                raise
            time.sleep(delays[min(attempt, len(delays) - 1)])
    raise RuntimeError("OTCharts request failed")


def symbol_blocked(symbol):
    with _lock:
        until = blocked_symbols.get(str(symbol), 0)
    return time.time() < until


def payout_value(value):
    payout = float(value)
    return payout * 100 if 0 < payout <= 1 else payout


def display_pair(symbol):
    raw = str(symbol).strip()
    suffix = ""
    core = raw
    if raw.lower().endswith("_otc") or raw.lower().endswith("-otc"):
        core, suffix = raw[:-4], "_otc"
    clean = core.replace("/", "").replace("#", "")
    if len(clean) == 6 and clean.isalpha() and not core.startswith("#"):
        return f"{clean[:3].upper()}/{clean[3:].upper()}{suffix}"
    return raw


def fmt_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def send_telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for _ in range(TELEGRAM_ATTEMPTS):
        response = None
        try:
            response = requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": str(message)},
                timeout=TELEGRAM_TIMEOUT
            )
            if response.ok:
                return True
            log(f"Telegram HTTP {response.status_code}: {response.text[:200]}")
        except Exception as exc:
            log(f"Telegram error: {exc}")
        finally:
            if response is not None:
                response.close()
        time.sleep(0.5)
    return False


def direction(candle):
    if candle["close"] > candle["open"]:
        return "CALL"
    if candle["close"] < candle["open"]:
        return "PUT"
    return "FLAT"


def candle_parts(c):
    span = max(c["high"] - c["low"], 1e-12)
    body = abs(c["close"] - c["open"])
    upper = max(0.0, c["high"] - max(c["open"], c["close"]))
    lower = max(0.0, min(c["open"], c["close"]) - c["low"])
    return {
        "range": span, "body": body, "body_ratio": body / span,
        "upper_ratio": upper / span, "lower_ratio": lower / span,
        "upper": upper, "lower": lower
    }


def analyze_price_action(candles):
    """Uses only the latest 15 fully closed candles."""
    if len(candles) < ANALYSIS_CANDLES:
        return None, "not_enough_closed_candles"

    cs = candles[-ANALYSIS_CANDLES:]
    last, prev = cs[-1], cs[-2]
    parts = [candle_parts(c) for c in cs]
    lp = parts[-1]
    call_score = put_score = 0
    reasons = []

    # 1. Structure: older 7 candles versus newer 8 candles.
    older, newer = cs[:7], cs[7:]
    oh = max(c["high"] for c in older)
    ol = min(c["low"] for c in older)
    nh = max(c["high"] for c in newer)
    nl = min(c["low"] for c in newer)
    if nh > oh and nl > ol:
        call_score += 2
        reasons.append("higher highs and higher lows")
    elif nh < oh and nl < ol:
        put_score += 2
        reasons.append("lower highs and lower lows")

    # 2. Buyers/sellers body pressure in the last five candles.
    recent = cs[-5:]
    buy_body = sum(abs(c["close"] - c["open"]) for c in recent if direction(c) == "CALL")
    sell_body = sum(abs(c["close"] - c["open"]) for c in recent if direction(c) == "PUT")
    if buy_body > sell_body * 1.25:
        call_score += 2
        reasons.append("buyers' body pressure")
    elif sell_body > buy_body * 1.25:
        put_score += 2
        reasons.append("sellers' body pressure")

    # 3. Engulfing body.
    ptop, pbottom = max(prev["open"], prev["close"]), min(prev["open"], prev["close"])
    ltop, lbottom = max(last["open"], last["close"]), min(last["open"], last["close"])
    if direction(prev) == "PUT" and direction(last) == "CALL" and ltop >= ptop and lbottom <= pbottom:
        call_score += 2
        reasons.append("bullish body engulfing")
    elif direction(prev) == "CALL" and direction(last) == "PUT" and ltop >= ptop and lbottom <= pbottom:
        put_score += 2
        reasons.append("bearish body engulfing")

    # 4. Rejection wick.
    if lp["lower"] >= max(lp["body"] * 1.5, 1e-12) and lp["lower_ratio"] >= 0.35:
        call_score += 2
        reasons.append("lower-wick rejection")
    if lp["upper"] >= max(lp["body"] * 1.5, 1e-12) and lp["upper_ratio"] >= 0.35:
        put_score += 2
        reasons.append("upper-wick rejection")

    # 5. Close location.
    close_pos = (last["close"] - last["low"]) / max(last["high"] - last["low"], 1e-12)
    if close_pos >= 0.80 and direction(last) == "CALL":
        call_score += 1
        reasons.append("strong bullish close")
    elif close_pos <= 0.20 and direction(last) == "PUT":
        put_score += 1
        reasons.append("strong bearish close")

    # 6. Breakout close beyond previous ten-candle range.
    prior = cs[-11:-1]
    prior_high = max(c["high"] for c in prior)
    prior_low = min(c["low"] for c in prior)
    if last["close"] > prior_high:
        call_score += 2
        reasons.append("close above recent resistance")
    elif last["close"] < prior_low:
        put_score += 2
        reasons.append("close below recent support")

    # 7. Nearby support/resistance rejection caution.
    avg_range = sum(p["range"] for p in parts[-SR_LOOKBACK:]) / SR_LOOKBACK
    support = min(c["low"] for c in cs[-SR_LOOKBACK:])
    resistance = max(c["high"] for c in cs[-SR_LOOKBACK:])
    near_support = last["close"] - support <= avg_range * SR_PROXIMITY
    near_resistance = resistance - last["close"] <= avg_range * SR_PROXIMITY
    if near_resistance and lp["upper_ratio"] > 0.20:
        put_score += 1
        reasons.append("resistance rejection risk for CALL")
    if near_support and lp["lower_ratio"] > 0.20:
        call_score += 1
        reasons.append("support rejection risk for PUT")

    # 8. Last three candle sequence.
    dirs = [direction(c) for c in cs[-3:]]
    if dirs == ["CALL", "CALL", "CALL"]:
        call_score += 1
        reasons.append("three bullish closes")
    elif dirs == ["PUT", "PUT", "PUT"]:
        put_score += 1
        reasons.append("three bearish closes")

    if lp["body_ratio"] < 0.12:
        return None, "last_closed_candle_indecision"

    if call_score >= MIN_DIRECTION_SCORE and call_score - put_score >= MIN_SCORE_MARGIN:
        side = "CALL"
    elif put_score >= MIN_DIRECTION_SCORE and put_score - call_score >= MIN_SCORE_MARGIN:
        side = "PUT"
    else:
        return None, f"not_clear_CALL_{call_score}_PUT_{put_score}"

    if side == "CALL" and near_resistance and lp["upper_ratio"] >= 0.35:
        return None, "blocked_CALL_near_resistance_rejection"
    if side == "PUT" and near_support and lp["lower_ratio"] >= 0.35:
        return None, "blocked_PUT_near_support_rejection"

    margin = abs(call_score - put_score)
    best = max(call_score, put_score)
    return {
        "direction": side,
        "call_score": call_score,
        "put_score": put_score,
        "best_score": best,
        "margin": margin,
        "grade": "HIGH" if margin >= 5 and best >= 9 else "MEDIUM",
        "reasons": reasons[:6],
        "support": support,
        "resistance": resistance
    }, "ok"


def rank_setup(analysis, payout):
    if not analysis:
        return -1
    # Ranking points only; not a win probability.
    return (
        analysis["best_score"] * 3
        + analysis["margin"] * 2
        + (3 if analysis["grade"] == "HIGH" else 0)
        + min(max(payout - MIN_PAYOUT, 0), 5) * 0.2
    )


def get_eligible_symbols():
    data = api_get("/v1/symbols", {"venue": VENUE})
    found, seen = [], set()
    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or symbol in SKIP_SYMBOLS or symbol_blocked(symbol):
            continue
        if item.get("open") is False:
            continue
        try:
            payout = payout_value(item.get("payout", 0))
        except (TypeError, ValueError):
            continue
        if payout < MIN_PAYOUT:
            continue
        seen.add(symbol)
        found.append({"symbol": symbol, "payout": payout})
    found.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return found[:MAX_SCAN_PAIRS]


def get_live_payout(symbol):
    if symbol_blocked(symbol):
        return None
    data = api_get("/v1/symbols", {"venue": VENUE})
    for item in data.get("symbols", []):
        if (item.get("symbol") or "").strip() == symbol:
            if item.get("open") is False:
                return 0.0
            try:
                return payout_value(item.get("payout", 0))
            except (TypeError, ValueError):
                return None
    return None


def parse_candle(c):
    return {
        "time": normalize_ts(c["time"]),
        "open": float(c["open"]),
        "high": float(c["high"]),
        "low": float(c["low"]),
        "close": float(c["close"]),
        "volume": float(c.get("volume", 0) or 0)
    }


def get_candles(symbol, limit=CANDLE_LIMIT):
    if symbol_blocked(symbol):
        return []
    data = api_get("/v1/candles", {
        "venue": VENUE, "symbol": symbol, "tf": TIMEFRAME, "limit": limit
    })
    by_time = {}
    for item in data.get("candles", []):
        try:
            c = parse_candle(item)
            by_time[c["time"]] = c
        except (KeyError, TypeError, ValueError):
            continue
    return [by_time[t] for t in sorted(by_time)][-limit:]


def download_histories(eligible):
    histories, ranked = {}, []

    def fetch(item):
        all_candles = get_candles(item["symbol"])
        current_minute = int(time.time()) // TIMEFRAME * TIMEFRAME
        closed = [c for c in all_candles if c["time"] < current_minute]
        analysis, why = analyze_price_action(closed)
        return item, closed, rank_setup(analysis, item["payout"]), why

    with ThreadPoolExecutor(max_workers=5) as pool:
        jobs = {pool.submit(fetch, x): x for x in eligible}
        for job in as_completed(jobs):
            try:
                item, closed, quality, why = job.result()
                if len(closed) < MIN_HISTORY:
                    log(f"{item['symbol']}: {len(closed)} closed candles; need {MIN_HISTORY}")
                    continue
                histories[item["symbol"]] = closed[-CANDLE_LIMIT:]
                ranked.append({**item, "quality": quality, "diagnostic": why})
                log(f"SCAN {item['symbol']}: {len(closed)} closed candles | rank={quality:.1f} | {why}")
            except Exception as exc:
                log(f"History error {jobs[job]['symbol']}: {exc}")

    ranked.sort(key=lambda x: (x["quality"], x["payout"]), reverse=True)
    return histories, ranked


def signal_message(symbol, payout, entry_ts, a):
    entry = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
    icon = "🟢" if a["direction"] == "CALL" else "🔴"
    reasons = "\n".join("• " + x for x in a["reasons"])
    return (
        f"🕯️ {VERSION}\n"
        f"{icon} {a['direction']} | {display_pair(symbol)}\n"
        f"💰 Payout: {payout:.0f}%\n"
        f"⏱️ M1 | Expiration: 60s\n"
        f"🔎 15 closed candles analyzed\n"
        f"📊 Setup: {a['grade']}\n"
        f"🟢 CALL score: {a['call_score']} | 🔴 PUT score: {a['put_score']}\n"
        f"📍 Support: {fmt_price(a['support'])}\n"
        f"📍 Resistance: {fmt_price(a['resistance'])}\n"
        f"🧠 Price action:\n{reasons}\n"
        f"🎯 Entry target: {entry} UTC-5\n"
        f"⚠️ Manual alert only. Score is not a win-rate or guarantee."
    )


def send_best_signal(symbol, bar_time, payout, analysis):
    entry_ts = int(bar_time) + TIMEFRAME
    key = (symbol, entry_ts)
    with _lock:
        if key in sent_candles:
            return None
    live_payout = get_live_payout(symbol)
    if live_payout is None or live_payout < MIN_PAYOUT:
        log(f"{symbol}: live payout unavailable/below minimum; signal skipped")
        return None
    if not send_telegram(signal_message(symbol, live_payout, entry_ts, analysis)):
        return None
    with _lock:
        sent_candles.add(key)
    log(f"BEST SIGNAL SENT: {analysis['direction']} {symbol} entry={entry_ts}")
    return {
        "symbol": symbol, "direction": analysis["direction"],
        "entry_ts": entry_ts, "payout": live_payout
    }


def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored if not symbol_blocked(x["symbol"])]
    if not symbols:
        return "rescan"

    payouts = {x["symbol"]: x["payout"] for x in monitored}
    response = api_get(
        "/v1/stream",
        {"venue": VENUE, "symbol": ",".join(symbols)},
        stream=True
    )
    event_name = ""
    connected = set()
    candidates = {}
    candidate_minute = None
    evaluated = set()

    try:
        for raw in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()
            if now >= deadline:
                return "stop"
            if time.time() - last_scan_time >= RESCAN_INTERVAL:
                return "rescan"

            if not raw:
                event_name = ""
                continue
            line = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, bytes) else raw.strip()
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
                log(f"Stream connected: {len(connected)} symbols")
                continue
            if event_name != "tick":
                continue

            symbol = data.get("symbol")
            if symbol not in payouts or (connected and symbol not in connected):
                continue
            try:
                price = float(data["price"])
                tick_time = normalize_ts(data["time"])
            except (KeyError, TypeError, ValueError):
                continue

            bucket = tick_time // TIMEFRAME * TIMEFRAME

            if symbol not in current_bars:
                old = histories.get(symbol, [])
                histories[symbol] = [c for c in old if c["time"] < bucket]
                same = [c for c in old if c["time"] == bucket]
                base = same[-1] if same else None
                current_bars[symbol] = {
                    "time": bucket,
                    "open": base["open"] if base else price,
                    "high": max(base["high"], price) if base else price,
                    "low": min(base["low"], price) if base else price,
                    "close": price
                }
                continue

            current = current_bars[symbol]
            if bucket > current["time"]:
                histories.setdefault(symbol, []).append({
                    "time": current["time"], "open": current["open"],
                    "high": current["high"], "low": current["low"],
                    "close": current["close"], "volume": 0.0
                })
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]
                current_bars[symbol] = {
                    "time": bucket, "open": price, "high": price,
                    "low": price, "close": price
                }
                current = current_bars[symbol]
                if candidate_minute != bucket:
                    candidate_minute = bucket
                    candidates.clear()
                    evaluated.clear()
            elif bucket < current["time"]:
                continue
            else:
                current["high"] = max(current["high"], price)
                current["low"] = min(current["low"], price)
                current["close"] = price

            seconds_left = current["time"] + TIMEFRAME - tick_time

            # Gather each pair's setup during the same 12-to-8 second window.
            if SIGNAL_SECONDS_MIN <= seconds_left <= SIGNAL_SECONDS_MAX:
                key = (symbol, current["time"])
                if key not in evaluated:
                    evaluated.add(key)
                    closed = histories.get(symbol, [])
                    if len(closed) < ANALYSIS_CANDLES:
                        log(f"{symbol}: only {len(closed)} closed candles")
                    else:
                        analysis, why = analyze_price_action(closed)
                        if analysis:
                            rank = rank_setup(analysis, payouts[symbol])
                            candidates[symbol] = {
                                "analysis": analysis, "rank": rank,
                                "bar_time": current["time"],
                                "payout": payouts[symbol]
                            }
                            log(
                                f"CANDIDATE {symbol}: {analysis['direction']} "
                                f"rank={rank:.1f} CALL={analysis['call_score']} "
                                f"PUT={analysis['put_score']}"
                            )
                        else:
                            log(f"{symbol}: no setup | {why}")

            # On the 8-second edge, select the strongest setup gathered so far.
            if seconds_left <= SIGNAL_SECONDS_MIN and candidates:
                best_symbol, best = max(
                    candidates.items(), key=lambda pair: pair[1]["rank"]
                )
                log(
                    f"BEST OF {len(candidates)} SETUP(S): "
                    f"{best_symbol}, rank={best['rank']:.1f}"
                )
                sent = send_best_signal(
                    best_symbol, best["bar_time"], best["payout"], best["analysis"]
                )
                return {"status": "signal", **sent} if sent else "stop"

    finally:
        response.close()
    return "reconnect"


def verify_result(symbol, side, entry_ts):
    """
    Uses the OTCharts candle whose open time equals entry_ts.
    Compares its OPEN with CLOSE as a one-minute directional estimate.
    This cannot confirm the actual Pocket Option fill or settlement.
    """
    for attempt in range(1, RESULT_RETRIES + 1):
        try:
            candles = get_candles(symbol, limit=20)
            candle = next((c for c in candles if c["time"] == entry_ts), None)
            if candle:
                if candle["close"] > candle["open"]:
                    result = "WIN" if side == "CALL" else "LOSS"
                elif candle["close"] < candle["open"]:
                    result = "WIN" if side == "PUT" else "LOSS"
                else:
                    result = "DRAW"
                return {
                    "result": result,
                    "open": candle["open"],
                    "close": candle["close"]
                }
            log(f"Result candle not available yet ({attempt}/{RESULT_RETRIES})")
        except Exception as exc:
            log(f"Result check error ({attempt}/{RESULT_RETRIES}): {exc}")
        if attempt < RESULT_RETRIES:
            time.sleep(3)
    return None


def send_result(symbol, side, entry_ts, outcome):
    entry = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
    if not outcome:
        send_telegram(
            f"⚪ RESULT NOT VERIFIED\n{display_pair(symbol)} | {side}\n"
            f"Entry target: {entry} UTC-5\n"
            f"OTCharts pa bay bouji ekspirasyon an. Pa gen WIN/LOSS konfime."
        )
        return

    result = outcome["result"]
    title = {
        "WIN": "🟢 WIN — OTCHARTS ESTIMATE",
        "LOSS": "🔴 LOSS — OTCHARTS ESTIMATE",
        "DRAW": "🟡 DRAW — OTCHARTS ESTIMATE"
    }[result]
    send_telegram(
        f"{title}\n{display_pair(symbol)} | {side}\n"
        f"Entry candle: {entry} UTC-5\n"
        f"Candle open: {fmt_price(outcome['open'])}\n"
        f"Expiry close: {fmt_price(outcome['close'])}\n"
        f"Sa se yon estimasyon OTCharts, pa yon rezilta Pocket Option konfime."
    )


def wait_until(target):
    while True:
        left = target - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 2))


def main():
    global last_scan_time

    log(
        f"{VERSION} starting | OTC M1 | 15 CLOSED candles | "
        f"scan up to 5 pairs | direct alert 8-12s before next candle | "
        f"payout >= {MIN_PAYOUT:.0f}%"
    )
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Missing OTCHARTS_API_KEY, TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
        sys.exit(1)

    deadline = time.time() + MAX_WAIT_SECONDS
    while True:
        try:
            eligible = get_eligible_symbols()
            break
        except Exception as exc:
            if time.time() >= deadline - 3:
                raise
            log(f"Symbol list error: {exc}; retrying")
            time.sleep(3)

    if not eligible:
        log("No eligible OTC pairs with payout >= minimum")
        return

    log("Pairs selected: " + ", ".join(x["symbol"] for x in eligible))
    histories, ranked = download_histories(eligible)
    if not ranked:
        log(
            f"No pairs have enough closed candle history. "
            f"Each pair needs at least {MIN_HISTORY} closed candles."
        )
        return

    monitored = ranked[:MAX_STREAM_PAIRS]
    log(
        "Monitoring: " + ", ".join(
            f"{x['symbol']} (rank {x['quality']:.1f})" for x in monitored
        )
    )

    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()
    signal = None

    while time.time() < deadline:
        try:
            status = run_live_stream(monitored, histories, current_bars, deadline)
            if isinstance(status, dict) and status.get("status") == "signal":
                signal = status
                break
            if status == "stop":
                break
            if status == "rescan":
                new_histories, new_ranked = download_histories(eligible)
                if new_ranked:
                    histories = new_histories
                    monitored = new_ranked[:MAX_STREAM_PAIRS]
                    current_bars.clear()
                    log("Rescan complete: " + ", ".join(x["symbol"] for x in monitored))
                last_scan_time = time.time()
                continue

            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(2)

        except StreamBadRequestError as exc:
            log(f"Stream bad request: {exc}")
            if len(monitored) > 1:
                monitored = monitored[:-1]
                current_bars.clear()
                time.sleep(1.5)
                continue
            break
        except StreamRateLimitError as exc:
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            wait = min(exc.retry_after, max(0, deadline - time.time()))
            if wait <= 2:
                break
            log(f"Rate limited; wait {wait}s")
            time.sleep(wait)
        except Exception as exc:
            reconnects += 1
            log(f"Stream error: {exc}")
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(3)

    if signal:
        # The selected entry candle should have finished after 60 seconds.
        wait_until(signal["entry_ts"] + EXPIRATION + RESULT_CHECK_DELAY)
        outcome = verify_result(
            signal["symbol"], signal["direction"], signal["entry_ts"]
        )
        send_result(
            signal["symbol"], signal["direction"], signal["entry_ts"], outcome
        )

    log(f"{VERSION} finished")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped by user")
