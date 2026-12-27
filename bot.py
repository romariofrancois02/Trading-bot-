import os
import sys
import json
import time
import logging
import threading
import requests

import numpy as np
import pandas as pd

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# =====================================================
# ROMARIO PRO — PRICE ACTION PULLBACK (COMPLETE)
# PLAN LIMIT: MAX 5 STREAM PAIRS | FULL OTC SCAN
# SYMBOLS CACHE (120s) + 429 BACKOFF | LOW WORKER LOAD
# ANTI-OVEREXTENSION (4 CANDLES) | NO BREAKOUT
# BATCH 120s | 10s SIGNAL ONLY | M1 | 60s EXPIRY | OTC
# Manual alerts only — NO AUTOMATIC TRADING
# =====================================================

VERSION = "ROMARIO PRO — PRICE ACTION PULLBACK"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 88.0
BATCH_SECONDS = 120          # Eskane gwoup 5 pè pandan 2 minit konplè
RESCAN_INTERVAL = BATCH_SECONDS
SIGNAL_SECONDS_LEFT = 10.0   # Voye siyal la dirèkteman a <= 10s rete (san PREPARE)

MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5         # Limit plan OTCharts: 5 pè pa stream
MAX_RECONNECTS = 5

CANDLE_LIMIT = 60
MIN_CANDLES = 25

SYMBOLS_CACHE_TTL = 120.0
HISTORY_WORKERS = 3

LOSS_COOLDOWN_SECONDS = 3600        # 60 minit apre 1 LOSS sou menm pè a
SERVER_503_COOLDOWN_SECONDS = 300   # 5 minit si sèvè a bay 503

EXOTIC_BLACKLIST = set()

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
_state_lock = threading.Lock()

sent_candles = {}
pair_cooldown = {}
symbol_503_until = {}
_symbols_cache = {"ts": 0.0, "data": []}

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
            "User-Agent": "RomarioPro-PAPullback-Complete/4.4",
            "Accept": "application/json"
        })
    return _thread_local.session


def normalize_payout(raw_value):
    payout = float(raw_value)
    if 0.0 < payout <= 1.0:
        payout *= 100.0
    return payout


def format_price(value):
    return f"{float(value):.5f}"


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


def is_symbol_503_blocked(symbol):
    s = str(symbol).strip()
    if not s:
        return True
    with _state_lock:
        until = symbol_503_until.get(s, 0.0)
    return time.time() < until


def register_symbol_503(symbol):
    s = str(symbol).strip()
    if not s:
        return
    with _state_lock:
        symbol_503_until[s] = time.time() + SERVER_503_COOLDOWN_SECONDS


def is_clean_pair(symbol):
    s = str(symbol).strip()
    return bool(s) and s not in EXOTIC_BLACKLIST and not is_symbol_503_blocked(s)


def compute_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


def is_pair_ready(pair, payout, next_candle_time):
    now = time.time()
    if payout < MIN_PAYOUT:
        return False
    with _state_lock:
        if now < pair_cooldown.get(pair, 0.0):
            return False
        if sent_candles.get(pair) == next_candle_time:
            return False
    return True


def mark_sent(pair, next_candle_time):
    with _state_lock:
        sent_candles[pair] = next_candle_time


def register_loss(pair):
    """Pòz 60 minit apre 1 LOSS sou menm pè a."""
    with _state_lock:
        pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


# =====================================================
# API REQUEST
# =====================================================

def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    symbol_param = (params or {}).get("symbol", "")
    is_single_symbol = bool(symbol_param) and ("," not in str(symbol_param))
    attempts = 1 if stream else (2 if is_single_symbol else 4)
    backoffs = (0.8, 1.5, 2.5)

    for attempt in range(1, attempts + 1):
        response = None
        try:
            response = get_session().get(
                url,
                params=params,
                timeout=(API_CONNECT_TIMEOUT, None if stream else API_READ_TIMEOUT),
                stream=stream
            )

            if stream and response.status_code == 400:
                body = response.text[:240]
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
                if status == 503 and is_single_symbol:
                    register_symbol_503(symbol_param)
                    raise RuntimeError(f"503 Server Error for {symbol_param} (cooldown 5m)")
                if attempt < attempts:
                    delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                    log(f"HTTP {status} {path}; retry in {delay}s")
                    time.sleep(delay)
                    continue
                response.raise_for_status()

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
            log(f"Telegram send error: {exc}")
        finally:
            if response is not None:
                response.close()
        time.sleep(0.5)

    return False


def handle_trade_result(pair, payout, is_win, entry_price, exit_price):
    display = format_display_pair(pair)
    if is_win:
        msg = (
            f"✅ WIN (estimasyon pri) | {display} | "
            f"{format_price(entry_price)} → {format_price(exit_price)}"
        )
    else:
        register_loss(pair)
        msg = (
            f"❌ LOSS (estimasyon pri) | {display} | "
            f"{format_price(entry_price)} → {format_price(exit_price)} | "
            f"Pè a an poz 60 minit"
        )
    send_telegram_fn(msg)


# =====================================================
# MOTÈ PRICE ACTION PULLBACK (15 BOUJI + ANTI-OVEREXTENSION)
# =====================================================

def _to_dataframe(candles_or_df):
    if isinstance(candles_or_df, pd.DataFrame):
        return candles_or_df.reset_index(drop=True)
    if not candles_or_df:
        return pd.DataFrame()
    return pd.DataFrame(candles_or_df).reset_index(drop=True)


def evaluate_price_action(candles_or_df, pair, payout, next_candle_str):
    """Retounen (direction, msg, quality_score)."""
    df = _to_dataframe(candles_or_df)
    if len(df) < 25:
        return None, None, 0.0

    required = {"open", "high", "low", "close"}
    if not required.issubset(df.columns):
        return None, None, 0.0

    try:
        w15 = df.iloc[-16:-1]
        last5 = df.iloc[-6:-1]
        last4 = df.iloc[-4:]
        c_prev1 = df.iloc[-2]
        c_curr = df.iloc[-1]

        price = float(c_curr["close"])
        if not np.isfinite(price):
            return None, None, 0.0

        # 1. ANTI-OVEREXTENSION: Bloke si gen 4 bouji menm koulè youn apre lòt
        all_green_4 = bool((last4["close"] > last4["open"]).all())
        all_red_4 = bool((last4["close"] < last4["open"]).all())
        if all_green_4 or all_red_4:
            return None, None, 0.0

        # 2. Estrikti 15 Bouji (Premye 7 vs Dènye 8)
        part1 = w15.iloc[:7]
        part2 = w15.iloc[7:]
        hh = float(part2["high"].max()) > float(part1["high"].max())
        hl = float(part2["low"].min()) > float(part1["low"].min())
        lh = float(part2["high"].max()) < float(part1["high"].max())
        ll = float(part2["low"].min()) < float(part1["low"].min())

        # 3. Nivo Sipò & Rezistans (Espas Lib)
        box = df.iloc[-13:-3]
        res_local = float(box["high"].max())
        sup_local = float(box["low"].min())
        macro_res = float(df.iloc[-25:-1]["high"].max())
        macro_sup = float(df.iloc[-25:-1]["low"].min())
        macro_range = (macro_res - macro_sup) + 1e-9

        # 4. Anatomi Bouji Aktyèl la (a 10s rete)
        curr_high = float(c_curr["high"])
        curr_low = float(c_curr["low"])
        curr_open = float(c_curr["open"])
        curr_range = (curr_high - curr_low) + 1e-9
        curr_body = abs(price - curr_open)
        body_pct = (curr_body / curr_range) * 100.0
        top_wick_pct = ((curr_high - max(curr_open, price)) / curr_range) * 100.0
        bot_wick_pct = ((min(curr_open, price) - curr_low) / curr_range) * 100.0

        prev1_open, prev1_close = float(c_prev1["open"]), float(c_prev1["close"])
        prev1_high, prev1_low = float(c_prev1["high"]), float(c_prev1["low"])
        last5_close_mean = float(last5["close"].mean())

        # --- CALL: SÈLMAN REJÈ PULLBACK HAUSSIER ---
        last5_not_falling = (price > last5_close_mean) and (price > prev1_low)
        is_bullish = (hh and hl) and last5_not_falling

        if is_bullish:
            clean_bull = (price > curr_open) and (body_pct >= 62.0) and (top_wick_pct <= 15.0)
            room_ratio_up = (macro_res - price) / macro_range
            has_room_up = room_ratio_up > 0.15
            pullback_up = (prev1_close < prev1_open) and (price > prev1_high)

            if clean_bull and has_room_up and pullback_up:
                score = round(min(100.0, body_pct * 0.5 + room_ratio_up * 40.0 + payout * 0.1), 2)
                msg = (
                    f"🤖 ROMARIO PRO — PRICE ACTION PULLBACK 💎\n"
                    f"🟢 CALL | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
                    f"⭐ Nòt Siyal: {score:.1f}/100 (Pi Bon Kalite)\n"
                    f"📊 Estrikti 15 Bouji: Haussier (HH + HL + Last5 OK)\n"
                    f"🧱 Nivo Kle: Rezistans {res_local:.5f} | Sipò {sup_local:.5f}\n"
                    f"🕯️ Konfigirasyon: Rejè Pullback & Kontinyasyon\n"
                    f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anwo {top_wick_pct:.0f}%\n"
                    f"🎯 Kot Referans: {price:.5f}\n"
                    f"⏭️ Next Candle: {next_candle_str} (60s | UTC-5)\n"
                    f"⚠️ Analiz teknik Price Action, pa garanti WIN."
                )
                return "CALL", msg, score

        # --- PUT: SÈLMAN REJÈ PULLBACK BAISSIER ---
        last5_not_rising = (price < last5_close_mean) and (price < prev1_high)
        is_bearish = (lh and ll) and last5_not_rising

        if is_bearish:
            clean_bear = (price < curr_open) and (body_pct >= 62.0) and (bot_wick_pct <= 15.0)
            room_ratio_down = (price - macro_sup) / macro_range
            has_room_down = room_ratio_down > 0.15
            pullback_down = (prev1_close > prev1_open) and (price < prev1_low)

            if clean_bear and has_room_down and pullback_down:
                score = round(min(100.0, body_pct * 0.5 + room_ratio_down * 40.0 + payout * 0.1), 2)
                msg = (
                    f"🤖 ROMARIO PRO — PRICE ACTION PULLBACK 💎\n"
                    f"🔴 PUT | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
                    f"⭐ Nòt Siyal: {score:.1f}/100 (Pi Bon Kalite)\n"
                    f"📊 Estrikti 15 Bouji: Baissier (LH + LL + Last5 OK)\n"
                    f"🧱 Nivo Kle: Sipò {sup_local:.5f} | Rezistans {res_local:.5f}\n"
                    f"🕯️ Konfigirasyon: Rejè Pullback & Kontinyasyon\n"
                    f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anba {bot_wick_pct:.0f}%\n"
                    f"🎯 Kot Referans: {price:.5f}\n"
                    f"⏭️ Next Candle: {next_candle_str} (60s | UTC-5)\n"
                    f"⚠️ Analiz teknik Price Action, pa garanti WIN."
                )
                return "PUT", msg, score
    except Exception:
        return None, None, 0.0

    return None, None, 0.0


def score_setup_quality(candles, payout=MIN_PAYOUT):
    if len(candles) < MIN_CANDLES:
        return 0.0
    direction, _, score = evaluate_price_action(candles, "SCORE", payout, "00:00:00")
    if direction:
        return float(score)

    df = _to_dataframe(candles)
    w15 = df.iloc[-16:-1]
    part1, part2 = w15.iloc[:7], w15.iloc[7:]
    trend_bonus = 0.0
    if (part2["high"].max() > part1["high"].max() and part2["low"].min() > part1["low"].min()) or (
        part2["high"].max() < part1["high"].max() and part2["low"].min() < part1["low"].min()
    ):
        trend_bonus = 35.0

    rng = float(w15["high"].max() - w15["low"].min())
    vol_score = float(np.clip(rng * 10000.0, 0.0, 45.0))
    return round(trend_bonus + vol_score, 2)


# =====================================================
# OTCHARTS SYMBOLS & CANDLES (WITH CACHE)
# =====================================================

def get_symbols_cached(force_refresh=False):
    now = time.time()
    with _state_lock:
        if not force_refresh and _symbols_cache["data"] and (now - _symbols_cache["ts"]) < SYMBOLS_CACHE_TTL:
            return _symbols_cache["data"]

    data = api_get("/v1/symbols", params={"venue": VENUE})
    symbols = data.get("symbols", []) if isinstance(data, dict) else []
    with _state_lock:
        _symbols_cache["ts"] = time.time()
        _symbols_cache["data"] = symbols
    return symbols


def get_eligible_symbols():
    raw_symbols = get_symbols_cached(force_refresh=False)
    eligible = []
    seen = set()

    for item in raw_symbols:
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen:
            continue
        if item.get("open") is False:
            continue
        try:
            payout = normalize_payout(item.get("payout", 0.0))
        except (TypeError, ValueError):
            continue
        if payout < MIN_PAYOUT:
            continue
        seen.add(symbol)
        eligible.append({"symbol": symbol, "payout": payout})

    eligible.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return eligible


def get_live_payout(symbol):
    if is_symbol_503_blocked(symbol):
        return None
    try:
        raw_symbols = get_symbols_cached(force_refresh=False)
        for item in raw_symbols:
            if (item.get("symbol") or "").strip() == symbol:
                if item.get("open") is False:
                    return 0.0
                return normalize_payout(item.get("payout", 0.0))
    except StreamRateLimitError:
        return None
    except Exception as exc:
        log(f"{symbol}: live payout check failed: {exc}")
    return None


def get_candles(symbol):
    if is_symbol_503_blocked(symbol):
        return []

    data = api_get(
        "/v1/candles",
        params={"venue": VENUE, "symbol": symbol, "tf": TIMEFRAME, "limit": CANDLE_LIMIT}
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
                "volume": float(c.get("volume", 1.0) or 1.0),
            })
        except (KeyError, TypeError, ValueError):
            continue

    parsed.sort(key=lambda x: x["time"])
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


def download_all_histories(eligible):
    histories = {}
    ranked = []

    log(f"Scanning ALL {len(eligible)} open OTC markets with payout >= {MIN_PAYOUT:.0f}%")

    def fetch(item):
        time.sleep(0.15)
        candles = get_candles(item["symbol"])
        enriched = dict(item)
        enriched["setup_score"] = score_setup_quality(candles, item["payout"]) if candles else 0.0
        return enriched, candles

    with ThreadPoolExecutor(max_workers=HISTORY_WORKERS) as pool:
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

    def fetch(item):
        sym = item["symbol"]
        time.sleep(0.15)
        candles = get_candles(sym)
        if not candles:
            return None
        row = dict(item)
        row["setup_score"] = score_setup_quality(candles, item["payout"])
        return sym, candles, row

    with ThreadPoolExecutor(max_workers=HISTORY_WORKERS) as pool:
        futures = {pool.submit(fetch, item): item for item in eligible}
        for future in as_completed(futures):
            try:
                res = future.result()
                if res:
                    sym, candles, row = res
                    histories[sym] = candles
                    ranked.append(row)
            except Exception as exc:
                log(f"Refresh error {futures[future]['symbol']}: {exc}")

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked or None


def build_live_window(symbol, histories, current_bar):
    hist = histories.get(symbol, [])
    clean = [c for c in hist if c["time"] < current_bar["time"]]
    return clean[-(CANDLE_LIMIT - 1):] + [dict(current_bar)]


def select_best_batch(ranked, limit, rotation_idx):
    """Chwazi 2 pi bon pè yo + wotasyon sou rès mache yo (total <= 5)."""
    limit = min(limit, MAX_STREAM_PAIRS)
    if not ranked:
        return [], rotation_idx

    now = time.time()
    eligible_pool = [
        x for x in ranked
        if now >= pair_cooldown.get(x["symbol"], 0.0)
        and not is_symbol_503_blocked(x["symbol"])
    ]
    pool = eligible_pool if eligible_pool else ranked

    top_count = min(limit, 2)
    top_picks = pool[:top_count]
    picked_syms = {x["symbol"] for x in top_picks}

    rest = [x for x in pool if x["symbol"] not in picked_syms]
    rotating_picks = []
    next_idx = rotation_idx

    if rest and limit > top_count:
        need = limit - top_count
        start = rotation_idx % len(rest)
        rotating_picks = [rest[(start + i) % len(rest)] for i in range(min(need, len(rest)))]
        next_idx = (start + len(rotating_picks)) % len(rest)

    batch = (top_picks + rotating_picks)[:limit]
    return batch, next_idx


# =====================================================
# TRADE RESULT
# =====================================================

def finalize_pending_trade(pending, last_prices):
    sym = pending["symbol"]
    entry = pending.get("entry_price")
    exit_price = pending.get("last_price") or last_prices.get(sym)

    if entry is None or exit_price is None:
        log(f"{sym}: no entry/exit tick; result not reported")
        return

    is_win = (
        (pending["direction"] == "CALL" and exit_price > entry)
        or (pending["direction"] == "PUT" and exit_price < entry)
    )
    handle_trade_result(sym, pending["payout"], is_win, entry, exit_price)
    log(f"{sym}: estimated result {'WIN' if is_win else 'LOSS'}")


# =====================================================
# LIVE STREAM — 10s BEFORE NEXT CANDLE (BEST SIGNAL)
# =====================================================

def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored[:MAX_STREAM_PAIRS] if not is_symbol_503_blocked(x["symbol"])]
    if not symbols:
        return "rescan"

    payout_map = {x["symbol"]: x["payout"] for x in monitored}
    batch_started_at = time.time()
    emitted_bar_times = {}

    response = api_get(
        "/v1/stream",
        params={"venue": VENUE, "symbol": ",".join(symbols)},
        stream=True
    )

    connected_symbols = set()
    last_prices = {}
    signals_sent = 0
    active_trade = None
    event_name = ""

    log(f"Stream monitoring ({len(symbols)}/{MAX_STREAM_PAIRS} markets, {BATCH_SECONDS}s batch, 10s BEST SIGNAL): " + ", ".join(symbols))

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()

            if active_trade and now >= active_trade["expiry_time"] + 3:
                finalize_pending_trade(active_trade, last_prices)
                return "stop"

            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"

            if active_trade is None and (time.time() - batch_started_at) >= BATCH_SECONDS:
                return "rescan"

            if active_trade is None and now >= deadline:
                return "stop"

            if not raw_line:
                event_name = ""
                continue

            line = (
                raw_line.decode("utf-8", errors="replace").strip()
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
                data = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue

            if event_name == "connected":
                connected_symbols = set(data.get("symbols", []))
                log(f"Connected ({len(connected_symbols)}): " + ", ".join(sorted(connected_symbols)))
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
                        "time": bucket,
                        "open": base["open"],
                        "high": max(base["high"], price),
                        "low": min(base["low"], price),
                        "close": price,
                    }
                else:
                    current_bars[symbol] = {
                        "time": bucket,
                        "open": price,
                        "high": price,
                        "low": price,
                        "close": price,
                    }
                continue

            current = current_bars[symbol]

            if bucket > current["time"]:
                closed_bar = dict(current)
                histories.setdefault(symbol, []).append(closed_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]

                current_bars[symbol] = {
                    "time": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                }
                continue

            current["high"] = max(current["high"], price)
            current["low"] = min(current["low"], price)
            current["close"] = price

            seconds_left = (current["time"] + TIMEFRAME) - feed_time
            entry_ts = compute_entry_timestamp(current["time"])
            payout = payout_map.get(symbol, 0.0)

            if (
                0.0 <= seconds_left <= SIGNAL_SECONDS_LEFT
                and emitted_bar_times.get(symbol) != current["time"]
            ):
                if not is_pair_ready(symbol, payout, entry_ts):
                    continue

                live_payout = get_live_payout(symbol)
                if live_payout is None or live_payout < MIN_PAYOUT:
                    continue

                payout_map[symbol] = live_payout
                entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
                window = build_live_window(symbol, histories, current)

                direction, msg, score = evaluate_price_action(window, symbol, live_payout, entry_str)
                if direction and msg:
                    best_other_score = 0.0
                    for other_sym, other_bar in current_bars.items():
                        if other_sym == symbol or other_bar.get("time") != current["time"]:
                            continue
                        other_win = build_live_window(other_sym, histories, other_bar)
                        o_dir, _, o_score = evaluate_price_action(
                            other_win, other_sym, payout_map.get(other_sym, live_payout), entry_str
                        )
                        if o_dir and o_score > best_other_score:
                            best_other_score = o_score

                    if score < best_other_score:
                        continue

                    emitted_bar_times[symbol] = current["time"]
                    if send_telegram_fn(msg):
                        mark_sent(symbol, entry_ts)
                        signals_sent += 1
                        active_trade = {
                            "symbol": symbol,
                            "payout": live_payout,
                            "direction": direction,
                            "entry_time": entry_ts,
                            "expiry_time": entry_ts + EXPIRATION,
                            "entry_price": None,
                            "last_price": price,
                        }
                        log(f"{symbol}: BEST SENT {direction} (score={score:.1f}) at {seconds_left:.1f}s left -> {entry_str}")

    finally:
        if response is not None:
            response.close()

    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


# =====================================================
# SYMBOL RETRY & MAIN
# =====================================================

def fetch_eligible_with_retry(deadline):
    backoff = 15.0
    while True:
        try:
            return get_eligible_symbols()
        except StreamRateLimitError as exc:
            remaining = deadline - datetime.now(USER_TZ).timestamp()
            if remaining <= 3:
                raise
            wait = min(max(float(exc.retry_after), backoff), max(1.0, remaining - 1.0))
            log(f"Symbols rate limited; backing off {wait:.1f}s")
            time.sleep(wait)
            backoff = min(90.0, backoff * 1.5)
        except Exception as exc:
            remaining = deadline - datetime.now(USER_TZ).timestamp()
            if remaining <= 3:
                raise
            wait = min(backoff, max(1.0, remaining - 1.0))
            log(f"Symbols request failed ({exc}); retrying in {wait:.1f}s")
            time.sleep(wait)
            backoff = min(60.0, backoff * 1.5)


def main():
    global last_scan_time

    log(
        f"{VERSION} starting | ALL OPEN OTC MARKETS | stream max {MAX_STREAM_PAIRS} | "
        f"batch {BATCH_SECONDS}s | signal <= {SIGNAL_SECONDS_LEFT:.0f}s | min payout {MIN_PAYOUT:.0f}%"
    )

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
        log(f"No open OTC pairs with payout >= {MIN_PAYOUT:.0f}%")
        sys.exit(0)

    histories, ranked = download_all_histories(eligible)
    if not ranked:
        log("No usable candle history available")
        sys.exit(0)

    rotation_idx = 0
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()

    current_batch, rotation_idx = select_best_batch(ranked, active_limit, rotation_idx)
    log("Top selected (5): " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in current_batch))

    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            status = run_live_stream(current_batch, histories, current_bars, deadline)

            if status == "stop":
                break

            if status == "rescan":
                log("Refreshing ALL markets ranking...")
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    top3_str = ", ".join(f"{x['symbol']}({x['setup_score']})" for x in ranked[:3])
                    log(f"Top 3 markets: {top3_str}")
                active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                current_batch, rotation_idx = select_best_batch(ranked, active_limit, rotation_idx)
                current_bars.clear()
                log("Next best batch (5): " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in current_batch))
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
            active_limit = min(MAX_STREAM_PAIRS, max(1, active_limit - 1))
            current_batch = current_batch[:active_limit]
            time.sleep(1.5)
            if active_limit >= 1 and current_batch:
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
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped by user")
