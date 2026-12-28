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
# ROMARIO PRO — SCANNER 20 BOUJI "JE NOU 95%" (M1)
# - Vrè Liy Gri (S/R >= 2 touches sou 30 dènye bouji yo)
# - Analize 20 dènye bouji M1 yo (Price Action pi, san EMA)
# - Bloke IRR/USD OTC, SAR/CNY OTC, ak LBPUSD_otc
# - Priyorite gwo pè OTC (major / gwo likidite) san limite lis la
# =====================================================

VERSION = "ROMARIO PRO 20-CANDLE M1 (JE NOU 95%)"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 120

CANDLE_LIMIT = 150
MIN_CANDLES = 30

# Voye siyal final ~10s avan pwochen bouji a (fenèt 8s - 12s)
SIGNAL_WINDOW_MAX = 12.0
SIGNAL_WINDOW_MIN = 8.0

SKIP_SYMBOLS = {
    "LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc", "LBP/USD OTC",
    "IRRUSD_otc", "IRRUSD-OTC", "IRRUSD-otc", "IRR/USD OTC", "IRRUSD",
    "SARCNY_otc", "SARCNY-OTC", "SARCNY-otc", "SAR/CNY OTC", "SARCNY",
}
SKIP_SYMBOLS_LOWER = {s.lower() for s in SKIP_SYMBOLS}

# Priyorite gwo pè OTC (pi gwo pwa an premye)
MAJOR_PAIR_PRIORITY = {
    "EURUSD": 100,
    "GBPUSD": 95,
    "USDJPY": 90,
    "AUDUSD": 85,
    "USDCAD": 80,
    "USDCHF": 75,
    "EURJPY": 70,
    "GBPJPY": 65,
    "EURGBP": 60,
    "AUDJPY": 55,
    "NZDUSD": 50,
}

LOSS_COOLDOWN_SECONDS = 1800
SERVER_503_COOLDOWN_SECONDS = 1800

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
            "User-Agent": "RomarioPro-Eye95-M1/1.0",
            "Accept": "application/json"
        })
    return _thread_local.session


def normalize_payout(raw_value):
    payout = float(raw_value)
    if 0.0 < payout <= 1.0:
        payout *= 100.0
    return payout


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


def major_pair_rank(symbol):
    raw = str(symbol).upper()
    core = raw.replace("_OTC", "").replace("-OTC", "").replace("/", "").replace("#", "")
    if core in MAJOR_PAIR_PRIORITY:
        return MAJOR_PAIR_PRIORITY[core]
    if any(curr in core for curr in ("BTC", "ETH", "SOL", "XRP", "AAPL", "MSFT", "NVDA", "TSLA")):
        return 40
    if len(core) == 6 and core.isalpha():
        return 30
    return 10


def is_symbol_blocked(symbol):
    s = str(symbol).strip()
    if not s:
        return True
    s_low = s.lower()
    compact = s_low.replace("/", "").replace("-", "").replace("_", "").replace(" ", "")
    if s_low in SKIP_SYMBOLS_LOWER or compact in {"lbpusdotc", "irrusdotc", "sarcnyotc"}:
        return True
    with _state_lock:
        until = symbol_503_until.get(s, 0.0)
    return time.time() < until


def is_symbol_503_blocked(symbol):
    return is_symbol_blocked(symbol)


def register_symbol_503(symbol):
    s = str(symbol).strip()
    if not s:
        return
    with _state_lock:
        symbol_503_until[s] = time.time() + SERVER_503_COOLDOWN_SECONDS


def is_clean_pair(symbol):
    return not is_symbol_blocked(symbol)


def compute_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


def can_send_signal(pair, entry_time, commit=False):
    now = time.time()
    with _state_lock:
        if now < pair_cooldown.get(pair, 0):
            return False, "pair_in_30m_cooldown"
        if sent_candles.get(pair) == entry_time:
            return False, "duplicate_candle_blocked"
        if commit:
            sent_candles[pair] = entry_time
    return True, "ok"


def register_loss(pair):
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
                timeout=(
                    API_CONNECT_TIMEOUT,
                    None if stream else API_READ_TIMEOUT
                ),
                stream=stream
            )

            if stream and response.status_code == 400:
                body = response.text[:200]
                response.close()
                raise StreamBadRequestError(f"400 Bad Request: {body}")

            if response.status_code == 429:
                try:
                    wait = max(
                        25,
                        int(float(response.headers.get("Retry-After", 30)))
                    )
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

def send_telegram_fn(message, parse_mode="HTML"):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

    for _ in range(TELEGRAM_ATTEMPTS):
        response = None
        try:
            payload = {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": str(message),
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode

            response = requests.post(
                url,
                json=payload,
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


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    quote = entry_quote if entry_quote is not None else signal_data["ref_quote"]
    return (
        f"🚨 <b>SIYAL JE NOU 95% (M1)</b> 🚨\n\n"
        f"🤖 {VERSION}\n"
        f"📊 <b>Pè Lajan:</b> {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"🎯 <b>Direksyon:</b> {signal_data['signal']}\n"
        f"⏱ <b>Ekspirasyon:</b> 1 Minit (Antre nan {entry_time_str} UTC-5)\n"
        f"💡 <b>Rezon:</b> {signal_data['reason']}\n"
        f"📈 <b>Pri Aktif:</b> {format_price(quote)}\n"
        f"📏 <b>20 Bouji:</b> Tandans={signal_data['structure']} | "
        f"LiyGri={format_price(signal_data['midpoint'])} | "
        f"Sup={format_price(signal_data['support'])} | "
        f"Res={format_price(signal_data['resistance'])}\n"
        f"⚠️ Siyal teknik, pa garanti WIN. Verifye sou demo."
    )


def handle_trade_result(pair, payout, is_win, entry_price, exit_price):
    display = format_display_pair(pair)

    if is_win:
        msg = (
            f"✅ WIN (estimasyon pri) | {display} ({payout:.0f}%) | "
            f"{format_price(entry_price)} → {format_price(exit_price)}"
        )
    else:
        register_loss(pair)
        msg = (
            f"❌ LOSS (estimasyon pri) | {display} ({payout:.0f}%) | "
            f"{format_price(entry_price)} → {format_price(exit_price)} | "
            f"Pè a an poz 30 minit"
        )

    send_telegram_fn(msg, parse_mode=None)


# =====================================================
# SCANNER "JE NOU 95%" — VRÈ LIY GRI + 20 BOUJI
# =====================================================

def find_real_sr_level(candles: list, current_price: float, tolerance: float):
    """
    Imite je nou: chèche yon nivo orizontal (Liy Gri) kote bouji yo
    te frape ak vire omwen 2 fwa nan 30 dènye minit yo.
    """
    pivots = []
    for i in range(1, len(candles) - 1):
        # Pwent anlè (Swing High)
        if candles[i]["high"] >= candles[i - 1]["high"] and candles[i]["high"] >= candles[i + 1]["high"]:
            pivots.append(candles[i]["high"])
        # Pwent anba (Swing Low)
        if candles[i]["low"] <= candles[i - 1]["low"] and candles[i]["low"] <= candles[i + 1]["low"]:
            pivots.append(candles[i]["low"])

    touches = [p for p in pivots if abs(p - current_price) <= tolerance]
    if len(touches) >= 2:
        return sum(touches) / len(touches), len(touches)
    return None, 0


def analyze_20_candles(pair: str, candles: list):
    """
    Vèsyon 'Je Nou 95%':
    1. Chèche VRÈ Liy Gri a (kote pri a te frape >= 2 fwa) olye de yon senp mitan.
    2. Li 20 dènye bouji yo (Tandans, Gwosè Kò, Mèch Rejè, Espas Lib).
    3. Bloke Plafon/Plancher & Overextension.
    """
    if is_symbol_blocked(pair):
        return None, "pair_blocked"

    if not candles or len(candles) < 30:
        return None, "not_enough_candles"

    last_30 = candles[-30:]
    last_20 = candles[-20:]
    first_10 = last_20[:10]
    last_10 = last_20[10:]

    high_1 = max(c["high"] for c in first_10)
    low_1 = min(c["low"] for c in first_10)
    high_2 = max(c["high"] for c in last_10)
    low_2 = min(c["low"] for c in last_10)

    resistance = max(high_1, high_2)
    support = min(low_1, low_2)
    range_height = resistance - support
    if range_height == 0:
        return None, "flat_range"

    sr_tolerance = range_height * 0.10

    c20 = last_20[-1]
    c19 = last_20[-2]
    c_open = c20["open"]
    c_close = c20["close"]
    c_high = c20["high"]
    c_low = c20["low"]

    # Jwenn VRÈ Liy Gri a (kote pri a te rebondi/rejte omwen 2 fwa)
    real_sr, touch_count = find_real_sr_level(last_30[:-1], c_close, sr_tolerance)
    if real_sr is None:
        real_sr, touch_count = find_real_sr_level(
            last_30[:-1], c_low if c_close > c_open else c_high, sr_tolerance
        )

    uptrend = (high_2 > high_1 and low_2 > low_1)
    downtrend = (high_2 < high_1 and low_2 < low_1)

    # Filtre Sekirite Je Nou
    last_6 = last_20[-6:]
    if (max(c["high"] for c in last_6) - min(c["low"] for c in last_6)) < (range_height * 0.25):
        return None, "flat_6_candles"

    colors_5 = [
        "GREEN" if c["close"] > c["open"] else ("RED" if c["close"] < c["open"] else "DOJI")
        for c in last_20[-5:]
    ]
    if colors_5 in (
        ["GREEN", "RED", "GREEN", "RED", "GREEN"],
        ["RED", "GREEN", "RED", "GREEN", "RED"]
    ):
        return None, "ping_pong_chop"

    if colors_5[-4:] == ["GREEN", "GREEN", "GREEN", "GREEN"] or colors_5[-4:] == ["RED", "RED", "RED", "RED"]:
        return None, "exhaustion_4_candles"

    body = abs(c_close - c_open)
    upper_wick = c_high - max(c_open, c_close)
    lower_wick = min(c_open, c_close) - c_low
    if body == 0:
        return None, "doji_candle"

    avg_body = sum(abs(c["close"] - c["open"]) for c in last_20) / 20.0
    if body < (avg_body * 0.60):
        return None, "small_weak_body"

    is_green = c_close > c_open
    is_red = c_close < c_open

    last_3_move = max(c["high"] for c in last_20[-3:]) - min(c["low"] for c in last_20[-3:])
    is_overextended = last_3_move > (range_height * 0.55) or body > (avg_body * 2.2)

    in_top_ceiling = c_close >= (resistance - range_height * 0.15)
    in_bottom_floor = c_close <= (support + range_height * 0.15)

    on_real_grey_line = real_sr is not None and touch_count >= 2

    signal = None
    direction = None
    reason = ""
    structure_label = "UPTREND" if uptrend else ("DOWNTREND" if downtrend else "RANGE")

    # A. CALL (VÈT) — Sèlman si l sou VRÈ Liy Gri a (2+ touche) + espas lib
    if uptrend and is_green and not in_top_ceiling and not is_overextended:
        bullish_engulfing = (c19["close"] < c19["open"] and c_close > c19["open"])
        lower_wick_bounce = (lower_wick > body * 1.1 and upper_wick < body * 0.45)
        has_room = (resistance - c_close) > (body * 1.0)

        if on_real_grey_line and (bullish_engulfing or lower_wick_bounce) and has_room:
            signal = "CALL 🟢"
            direction = "CALL"
            reason = f"Tandans Montan + Rebondisman sou Liy Gri ({touch_count} touche)"

    # B. PUT (WOUJ) — Sèlman si l sou VRÈ Liy Gri a (2+ touche) + espas lib
    if downtrend and is_red and not in_bottom_floor and not is_overextended:
        bearish_engulfing = (c19["close"] > c19["open"] and c_close < c19["open"])
        upper_wick_reject = (upper_wick > body * 1.1 and lower_wick < body * 0.45)
        has_room = (c_close - support) > (body * 1.0)

        if on_real_grey_line and (bearish_engulfing or upper_wick_reject) and has_room:
            signal = "PUT 🔴"
            direction = "PUT"
            reason = f"Tandans Desandan + Rejè sou Liy Gri ({touch_count} touche)"

    # C. REJÈ MÈCH ANLÈ SOU VRÈ LIY GRI A (Shooting Star)
    if not signal and is_red and not uptrend and not in_bottom_floor:
        if on_real_grey_line and upper_wick > (body * 1.4) and lower_wick < (body * 0.35):
            signal = "PUT 🔴"
            direction = "PUT"
            reason = f"Rejè Mèch Anlè sou Liy Gri ({touch_count} touche)"

    if signal:
        return {
            "signal": signal,
            "direction": direction,
            "reason": reason,
            "structure": structure_label,
            "ref_quote": c_close,
            "resistance": resistance,
            "support": support,
            "midpoint": real_sr if real_sr else (resistance + support) / 2.0,
        }, f"VALID_{direction}_{structure_label}"

    return None, f"no_eye_setup_{structure_label}"


def score_setup_quality(candles):
    if not candles or len(candles) < MIN_CANDLES:
        return 0.0
    signal_data, _ = analyze_20_candles("SCORE", candles)
    if signal_data:
        return 100.0
    last_20 = candles[-20:]
    hi = max(c["high"] for c in last_20)
    lo = min(c["low"] for c in last_20)
    spread = (hi - lo) / max(abs(lo), 1e-9)
    return round(min(80.0, spread * 10000.0), 2)


# =====================================================
# OTCHARTS SYMBOLS, CANDLES & STREAM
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
        eligible.append({
            "symbol": symbol,
            "payout": payout,
            "major_rank": major_pair_rank(symbol),
        })

    # Gwo pè an priyorite an premye, apresa payout ki pi wo
    eligible.sort(key=lambda x: (-x["major_rank"], -x["payout"], x["symbol"]))
    return eligible


def get_live_payout(symbol):
    if is_symbol_blocked(symbol):
        return None
    try:
        data = api_get("/v1/symbols", params={"venue": VENUE})
        for item in data.get("symbols", []):
            sym = (item.get("symbol") or "").strip()
            if sym == symbol:
                if item.get("open") is False:
                    return 0.0
                return normalize_payout(item.get("payout", 0.0))
    except Exception as exc:
        log(f"{symbol}: live payout check failed: {exc}")
    return None


def get_candles(symbol):
    if is_symbol_blocked(symbol):
        return []

    data = api_get(
        "/v1/candles",
        params={
            "venue": VENUE,
            "symbol": symbol,
            "tf": TIMEFRAME,
            "limit": CANDLE_LIMIT,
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
                "volume": float(c.get("volume", 1.0) or 1.0),
            })
        except (KeyError, TypeError, ValueError):
            continue

    parsed.sort(key=lambda x: x["time"])
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


def download_all_histories(eligible):
    histories = {}
    ranked = []
    # Pa limite lis la — pran tout pè ki pwòp (san IRR/SAR/LBP)
    clean_eligible = [item for item in eligible if is_clean_pair(item["symbol"])]

    log(f"Scanning all {len(clean_eligible)} OTC pairs (major pairs prioritized) with payout >= {MIN_PAYOUT:.0f}%")

    def fetch(item):
        candles = get_candles(item["symbol"])
        enriched = dict(item)
        enriched["major_rank"] = major_pair_rank(item["symbol"])
        enriched["setup_score"] = score_setup_quality(candles) if candles else 0.0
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

    ranked.sort(key=lambda x: (-x["setup_score"], -x["major_rank"], -x["payout"], x["symbol"]))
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
                row["major_rank"] = major_pair_rank(sym)
                row["setup_score"] = score_setup_quality(candles)
                ranked.append(row)
        except Exception as exc:
            log(f"Refresh error {sym}: {exc}")

    ranked.sort(key=lambda x: (-x["setup_score"], -x["major_rank"], -x["payout"], x["symbol"]))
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

    is_win = (
        (pending["direction"] == "CALL" and exit_price > entry)
        or (pending["direction"] == "PUT" and exit_price < entry)
    )

    handle_trade_result(sym, pending["payout"], is_win, entry, exit_price)
    log(f"{sym}: estimated result {'WIN' if is_win else 'LOSS'}")


def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored if is_clean_pair(x["symbol"])]
    if not symbols:
        return "rescan"

    payout_map = {x["symbol"]: x["payout"] for x in monitored}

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

    def emit_final_signal(sym, bar_time, quote, signal_data):
        nonlocal signals_sent, active_trade

        live_payout = get_live_payout(sym)
        if live_payout is None or live_payout < MIN_PAYOUT:
            log(f"{sym}: SIGNAL BLOCKED — live payout={live_payout}% < {MIN_PAYOUT:.0f}%")
            return False

        payout_map[sym] = live_payout
        entry_ts = compute_entry_timestamp(bar_time)

        allowed, reason = can_send_signal(sym, entry_ts, commit=False)
        if not allowed:
            log(f"{sym}: signal blocked: {reason}")
            return False

        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        msg = format_signal_message(sym, live_payout, entry_str, signal_data, quote)

        if not send_telegram_fn(msg, parse_mode="HTML"):
            return False

        can_send_signal(sym, entry_ts, commit=True)
        signals_sent += 1

        active_trade = {
            "symbol": sym,
            "payout": live_payout,
            "direction": signal_data["direction"],
            "entry_time": entry_ts,
            "expiry_time": entry_ts + EXPIRATION,
            "entry_price": None,
            "last_price": quote,
        }

        log(f"{sym}: FINAL {signal_data['direction']} payout={live_payout:.0f}% next candle {entry_str}")
        return True

    log("Stream monitoring: " + ", ".join(symbols))

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()

            if active_trade and now >= active_trade["expiry_time"] + 3:
                finalize_pending_trade(active_trade, last_prices)
                return "stop"

            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"

            if active_trade is None and time.time() - last_scan_time >= RESCAN_INTERVAL:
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
            if is_symbol_blocked(symbol):
                continue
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

            if (
                not current.get("signal_sent")
                and SIGNAL_WINDOW_MIN <= seconds_left <= SIGNAL_WINDOW_MAX
            ):
                window = build_live_window(symbol, histories, current)
                signal_data, diag = analyze_20_candles(symbol, window)
                log(f"{symbol} ({int(seconds_left)}s): {diag}")

                if signal_data:
                    current["signal_sent"] = True
                    emit_final_signal(symbol, current["time"], price, signal_data)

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


# =====================================================
# MAIN
# =====================================================

def main():
    global last_scan_time

    log(f"{VERSION} starting | M1 | {EXPIRATION}s | Payout >= {MIN_PAYOUT:.0f}%")

    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Erè: OTCHARTS_API_KEY, TELEGRAM_TOKEN oswa TELEGRAM_CHAT_ID manke.")
        sys.exit(1)

    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS

    eligible = fetch_eligible_with_retry(deadline)
    if not eligible:
        log("Pa gen okenn pè OTC ki disponib ak payout >= 92%.")
        return

    histories, ranked = download_all_histories(eligible)
    if not ranked:
        log("Pa gen okenn pè ki gen ase istwa 30 bouji.")
        return

    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()

    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            status = run_live_stream(
                ranked[:active_limit], histories, current_bars, deadline
            )

            if status == "stop":
                break

            if status == "rescan":
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    current_bars.clear()
                last_scan_time = time.time()
                continue

            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                log("Limit rekoneksyon (MAX_RECONNECTS) atenn.")
                break
            time.sleep(2.0)

        except StreamBadRequestError as exc:
            log(f"Stream 400 Bad Request: {exc}")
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
                max(0.0, deadline - datetime.now(USER_TZ).timestamp())
            )
            if wait <= 2:
                break
            log(f"Rate limit API (429); tann {wait:.0f}s")
            time.sleep(wait)

        except Exception as exc:
            reconnects += 1
            log(f"Erè stream: {exc}")
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(3.0)

    log(f"{VERSION} fini.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Bot la kanpe manyèlman.")
