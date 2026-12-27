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
# ROMARIO PRO — PRICE ACTION EXPERT (15 CANDLES)
# NO PREPARE / NO CANCEL — SIGNAL AT 10s LEFT
# BATCH ROTATION (120s) + ANTI-STALL COOLDOWN
# M1 | EXPIRATION 60s | OTC
# Manual alerts only — NO AUTOMATIC TRADING
# =====================================================

VERSION = "ROMARIO PRO — PRICE ACTION EXPERT"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 88.0
SIGNAL_SECONDS_LEFT = 10.0   # Voye siyal la dirèkteman a <= 10s rete (san PREPARE)

BATCH_SECONDS = 120          # Eskane chak gwoup 5 pè pandan 2 minit konplè
RESCAN_INTERVAL = BATCH_SECONDS
BATCH_SKIP_SECONDS = 360     # 6 minit repo si yon pè fè 2 batch san siyal

MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5

CANDLE_LIMIT = 60
MIN_CANDLES = 26

LOSS_COOLDOWN_SECONDS = 3600        # 60 minit apre 1 LOSS sou menm pè a
SERVER_503_COOLDOWN_SECONDS = 1800

EXOTIC_BLACKLIST = {
    "GME_otc", "USDPKR_otc", "USDVND_otc", "IRRUSD_otc", "UAHUSD_otc",
    "USDSGD_otc", "USDARS_otc", "USDCOP_otc", "AEDCNY_otc", "USDIDR_otc",
    "BHDCNY_otc", "SARCNY_otc", "EURRUB_otc", "USDDZD_otc", "USDRUB_otc",
    "CHFNOK_otc", "OMRCNY_otc", "QARCNY_otc", "USDMYR_otc", "USDBRL_otc",
    "LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc", "IRR/USD_otc", "BITB_otc",
    "#MCD_otc", "#BA_otc", "#AXP_otc",
}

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
pair_no_signal_count = {}
pair_skip_until = {}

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
            "User-Agent": "RomarioPro-PriceAction/1.0",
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
    if s in EXOTIC_BLACKLIST:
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
    if pair in EXOTIC_BLACKLIST or payout < MIN_PAYOUT:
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


def penalize_unused_pairs(monitored_symbols, signaled_symbol=None):
    now = time.time()
    with _state_lock:
        for sym in monitored_symbols:
            if sym == signaled_symbol:
                pair_no_signal_count[sym] = 0
                pair_skip_until.pop(sym, None)
                continue
            count = pair_no_signal_count.get(sym, 0) + 1
            pair_no_signal_count[sym] = count
            if count >= 2:
                pair_skip_until[sym] = now + BATCH_SKIP_SECONDS
                pair_no_signal_count[sym] = 0


def select_next_batch(ranked, limit, rotation_idx):
    now = time.time()
    if not ranked:
        return [], rotation_idx

    with _state_lock:
        skipped = [x["symbol"] for x in ranked if now < pair_skip_until.get(x["symbol"], 0.0)]
        available = [
            x for x in ranked
            if now >= pair_skip_until.get(x["symbol"], 0.0)
            and now >= pair_cooldown.get(x["symbol"], 0.0)
        ]

    pool = available if available else ranked
    n = len(pool)
    start = rotation_idx % n
    batch = [pool[(start + i) % n] for i in range(min(limit, n))]
    next_idx = (start + len(batch)) % n

    if skipped:
        log(f"Skipped ({len(skipped)} in cooldown): " + ", ".join(skipped[:8]))

    return batch, next_idx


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
                if status == 503 and is_single_symbol:
                    register_symbol_503(symbol_param)
                    raise RuntimeError(f"503 Server Error for {symbol_param} (cooldown 30m)")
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
# PRICE ACTION EXPERT (15 DÈNYE BOUJI YO)
# =====================================================

def analyze_pro_price_action(candles, pair, payout, next_candle_str):
    if len(candles) < MIN_CANDLES:
        return None, None

    w15 = candles[-16:-1]
    c_prev2 = candles[-3]
    c_prev1 = candles[-2]
    c_curr = candles[-1]

    price = float(c_curr["close"])

    # 1. Estrikti 15 bouji (7 premye vs 8 dènye)
    part1 = w15[:7]
    part2 = w15[7:]

    hh = max(c["high"] for c in part2) > max(c["high"] for c in part1)
    hl = min(c["low"] for c in part2) > min(c["low"] for c in part1)
    lh = max(c["high"] for c in part2) < max(c["high"] for c in part1)
    ll = min(c["low"] for c in part2) < min(c["low"] for c in part1)

    # 2. Nivo Sipò & Rezistans Lokal (12 bouji anvan 2 dènye yo)
    box = candles[-15:-3]
    res_local = max(c["high"] for c in box)
    sup_local = min(c["low"] for c in box)

    # Gran Sipò & Rezistans 25 bouji
    macro_slice = candles[-25:-1]
    macro_res = max(c["high"] for c in macro_slice)
    macro_sup = min(c["low"] for c in macro_slice)
    macro_range = (macro_res - macro_sup) + 1e-9

    # 3. Anatomi bouji aktyèl la
    curr_range = (c_curr["high"] - c_curr["low"]) + 1e-9
    curr_body = abs(c_curr["close"] - c_curr["open"])
    body_pct = (curr_body / curr_range) * 100.0
    top_wick_pct = ((c_curr["high"] - max(c_curr["open"], c_curr["close"])) / curr_range) * 100.0
    bot_wick_pct = ((min(c_curr["open"], c_curr["close"]) - c_curr["low"]) / curr_range) * 100.0

    # --- CALL (HAUSSIER) ---
    is_bullish_structure = (hh and hl) or (c_prev1["close"] > res_local and c_curr["close"] > res_local)
    if is_bullish_structure:
        clean_bull_candle = (
            (c_curr["close"] > c_curr["open"])
            and (body_pct >= 60.0)
            and (top_wick_pct <= 15.0)
        )
        has_room_up = ((macro_res - price) > (macro_range * 0.12)) or (price > macro_res)
        breakout_up = (c_curr["close"] > res_local) and (c_prev1["close"] > c_prev1["open"])
        pullback_up = (
            (c_prev2["close"] < c_prev2["open"])
            and (c_prev1["close"] > c_prev1["open"])
            and (c_curr["close"] > c_prev1["high"])
        )

        if clean_bull_candle and has_room_up and (breakout_up or pullback_up):
            setup_label = "Kasir Rezistans Pwòp (Breakout)" if breakout_up else "Rejè Pullback & Kontinyasyon"
            msg = (
                f"🤖 {VERSION} 💎\n"
                f"🟢 CALL | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
                f"📊 Analiz 15 Bouji: Estrikti Haussier (HH + HL)\n"
                f"🧱 Nivo Kle: Rezistans {res_local:.5f} | Sipò {sup_local:.5f}\n"
                f"🕯️ Konfigirasyon: {setup_label}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anwo {top_wick_pct:.0f}% (Pwòp)\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {next_candle_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "CALL", msg

    # --- PUT (BAISSIER) ---
    is_bearish_structure = (lh and ll) or (c_prev1["close"] < sup_local and c_curr["close"] < sup_local)
    if is_bearish_structure:
        clean_bear_candle = (
            (c_curr["close"] < c_curr["open"])
            and (body_pct >= 60.0)
            and (bot_wick_pct <= 15.0)
        )
        has_room_down = ((price - macro_sup) > (macro_range * 0.12)) or (price < macro_sup)
        breakout_down = (c_curr["close"] < sup_local) and (c_prev1["close"] < c_prev1["open"])
        pullback_down = (
            (c_prev2["close"] > c_prev2["open"])
            and (c_prev1["close"] < c_prev1["open"])
            and (c_curr["close"] < c_prev1["low"])
        )

        if clean_bear_candle and has_room_down and (breakout_down or pullback_down):
            setup_label = "Kasir Sipò Pwòp (Breakout)" if breakout_down else "Rejè Pullback & Kontinyasyon"
            msg = (
                f"🤖 {VERSION} 💎\n"
                f"🔴 PUT | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
                f"📊 Analiz 15 Bouji: Estrikti Baissier (LH + LL)\n"
                f"🧱 Nivo Kle: Sipò {sup_local:.5f} | Rezistans {res_local:.5f}\n"
                f"🕯️ Konfigirasyon: {setup_label}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anba {bot_wick_pct:.0f}% (Pwòp)\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {next_candle_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "PUT", msg

    return None, None


def score_setup_quality(candles, payout=MIN_PAYOUT):
    if len(candles) < MIN_CANDLES:
        return 0.0
    direction, _ = analyze_pro_price_action(candles, "SCORE", payout, "00:00:00")
    if direction:
        return 100.0
    w15 = candles[-15:]
    rng = max(c["high"] for c in w15) - min(c["low"] for c in w15)
    return round(min(90.0, rng * 10000.0), 2)


# =====================================================
# OTCHARTS SYMBOLS & CANDLES
# =====================================================

def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible = []
    seen = set()

    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or not is_clean_pair(symbol):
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
        data = api_get("/v1/symbols", params={"venue": VENUE})
        for item in data.get("symbols", []):
            if (item.get("symbol") or "").strip() == symbol:
                if item.get("open") is False:
                    return 0.0
                return normalize_payout(item.get("payout", 0.0))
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
    clean_eligible = [item for item in eligible if is_clean_pair(item["symbol"])]

    log(f"Scanning {len(clean_eligible)} OTC pairs with payout >= {MIN_PAYOUT:.0f}%")

    def fetch(item):
        candles = get_candles(item["symbol"])
        enriched = dict(item)
        enriched["setup_score"] = score_setup_quality(candles, item["payout"]) if candles else 0.0
        return enriched, candles

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch, item): item for item in clean_eligible}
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
        if not is_clean_pair(sym):
            continue
        try:
            candles = get_candles(sym)
            if candles:
                histories[sym] = candles
                row = dict(item)
                row["setup_score"] = score_setup_quality(candles, item["payout"])
                ranked.append(row)
        except Exception as exc:
            log(f"Refresh error {sym}: {exc}")

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked or None


def build_live_window(symbol, histories, current_bar):
    hist = histories.get(symbol, [])
    clean = [c for c in hist if c["time"] < current_bar["time"]]
    return clean[-(CANDLE_LIMIT - 1):] + [dict(current_bar)]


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
# LIVE STREAM — 10s BEFORE NEXT CANDLE (NO PREPARE)
# =====================================================

def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored if is_clean_pair(x["symbol"])]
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

    log(f"Stream monitoring ({BATCH_SECONDS}s batch, 10s signal, NO PREPARE): " + ", ".join(symbols))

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

                direction, msg = analyze_pro_price_action(window, symbol, live_payout, entry_str)
                if direction and msg:
                    emitted_bar_times[symbol] = current["time"]
                    if send_telegram_fn(msg):
                        mark_sent(symbol, entry_ts)
                        signals_sent += 1
                        penalize_unused_pairs(symbols, signaled_symbol=symbol)
                        active_trade = {
                            "symbol": symbol,
                            "payout": live_payout,
                            "direction": direction,
                            "entry_time": entry_ts,
                            "expiry_time": entry_ts + EXPIRATION,
                            "entry_price": None,
                            "last_price": price,
                        }
                        log(f"{symbol}: SENT {direction} at {seconds_left:.1f}s left -> {entry_str}")

    finally:
        response.close()

    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


# =====================================================
# SYMBOL RETRY & MAIN
# =====================================================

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

    log(
        f"{VERSION} starting | M1 | expiry 60s | batch {BATCH_SECONDS}s | "
        f"signal <= {SIGNAL_SECONDS_LEFT:.0f}s | min payout {MIN_PAYOUT:.0f}%"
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

    batch_rotation_idx = 0
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()

    current_batch, batch_rotation_idx = select_next_batch(ranked, active_limit, batch_rotation_idx)
    log("Selected: " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in current_batch))

    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            monitored_syms = [x["symbol"] for x in current_batch]
            status = run_live_stream(current_batch, histories, current_bars, deadline)

            if status == "stop":
                break

            if status == "rescan":
                penalize_unused_pairs(monitored_syms)
                log("Refreshing pair ranking & rotating batch...")
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                current_batch, batch_rotation_idx = select_next_batch(ranked, active_limit, batch_rotation_idx)
                current_bars.clear()
                log("Next batch: " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in current_batch))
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
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped by user")
