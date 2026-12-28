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
# ROMARIO PRO — SCANNER 30 BOUJI + LOJIK 20 BOUJI (M1)
# - Bouji 1 - 25: Kat Jeyografik (EMA25 + Tèt + Baz + Liy Mitan)
# - Bouji 26 - 30: Deklanchè (Rebondisman, S/R Flip, Engulfing, 3 Bouji)
# - Lojik 20 Bouji: Liy Gri (touches) + Rejè/Rebondisman + Pullback + Filtè kò/fatig
# - Voye siyal final 10s avan pwochen bouji a (pa gen PREPARE / ANILE)
# - Kenbe estimasyon WIN / LOSS + filtè payout >= 92%
# - Manual alerts only — NO AUTOMATIC TRADING
# =====================================================

VERSION = "ROMARIO PRO 30+20-CANDLE M1 (92% PAYOUT)"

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

# True = 30-bouji ak 20-bouji dwe dakò sou menm direksyon
# False = aksepte si youn nan de yo valid
REQUIRE_CONFLUENCE = True

# Voye siyal final ~10s avan pwochen bouji a (fenèt 8s - 12s)
SIGNAL_WINDOW_MAX = 12.0
SIGNAL_WINDOW_MIN = 8.0

# Skip dead/broken 503 OTC symbols
SKIP_SYMBOLS = {"LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc"}

# =====================================================
# PAIR FILTERING — TOUT MACHE YO
# =====================================================

LOSS_COOLDOWN_SECONDS = 1800
SERVER_503_COOLDOWN_SECONDS = 1800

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
            "User-Agent": "RomarioPro-30-20Candles-M1/1.0",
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


def is_symbol_503_blocked(symbol):
    s = str(symbol).strip()
    if s in SKIP_SYMBOLS:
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
    return bool(s) and not is_symbol_503_blocked(s)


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
    extra_20 = ""
    if signal_data.get("grey_20") is not None:
        extra_20 = (
            f"🩶 <b>Liy Gri 20 Bouji:</b> {format_price(signal_data['grey_20'])} "
            f"({signal_data.get('touches_20', 0)}x | {signal_data.get('structure_20', '-')})\n"
        )

    return (
        f"🚨 <b>SIYAL SCANNÈ 30+20 BOUJI (M1)</b> 🚨\n\n"
        f"🤖 {VERSION}\n"
        f"📊 <b>Pè Lajan:</b> {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"🎯 <b>Direksyon:</b> {signal_data['signal']}\n"
        f"⏱ <b>Ekspirasyon:</b> 1 Minit (Antre nan {entry_time_str} UTC-5)\n"
        f"💡 <b>Rezon:</b> {signal_data['reason']}\n"
        f"{extra_20}"
        f"📈 <b>Pri Aktif:</b> {format_price(quote)}\n"
        f"📏 <b>Kat 25 Bouji:</b> EMA={format_price(signal_data['ema_25'])} | "
        f"Mid={format_price(signal_data['midpoint_25'])} | "
        f"Sup={format_price(signal_data['support_25'])} | "
        f"Res={format_price(signal_data['resistance_25'])}\n"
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
# SCANNER 30 BOUJI + 20 BOUJI (M1)
# =====================================================

def calculate_ema(prices: list, period: int) -> float:
    """Kalkile EMA san libreri ekstèn."""
    if not prices:
        return 0.0
    if len(prices) < period:
        return sum(prices) / len(prices)
    multiplier = 2.0 / (period + 1)
    ema = sum(prices[:period]) / period
    for price in prices[period:]:
        ema = (price - ema) * multiplier + ema
    return ema


def analyze_20_candles(pair: str, candles: list):
    if not candles or len(candles) < 20:
        return None, "wait_20"

    c20 = candles[-20:]
    b20, b19 = c20[-1], c20[-2]
    res, sup = max(c["high"] for c in c20), min(c["low"] for c in c20)
    height = res - sup
    if height == 0:
        return None, "flat"

    tol = height * 0.08
    body = abs(b20["close"] - b20["open"])
    if body < (sum(abs(c["close"] - c["open"]) for c in c20) / 20.0) * 0.45:
        return None, "small_body"

    # 5. Bloke fatig 4 bouji menm koulè
    colors = ["G" if c["close"] > c["open"] else "R" for c in c20[-4:]]
    if colors in (["G", "G", "G", "G"], ["R", "R", "R", "R"]):
        return None, "fatigue"

    # 2. Trase Liy Gri a (kote pri a frape plis fwa)
    pts = [c["high"] for c in c20[:-1]] + [c["low"] for c in c20[:-1]]
    grey = max(pts, key=lambda p: sum(1 for x in pts if abs(x - p) <= tol))
    touches = sum(1 for x in pts if abs(x - grey) <= tol)

    # 1. Tandans 20 bouji yo
    up = (
        max(c["high"] for c in c20[10:]) > max(c["high"] for c in c20[:10])
        and min(c["low"] for c in c20[10:]) > min(c["low"] for c in c20[:10])
    )
    dn = (
        max(c["high"] for c in c20[10:]) < max(c["high"] for c in c20[:10])
        and min(c["low"] for c in c20[10:]) < min(c["low"] for c in c20[:10])
    )
    green, red = b20["close"] > b20["open"], b20["close"] < b20["open"]

    sig, d, rsn = None, None, ""
    # 4A. Rejè sou Liy Gri -> PUT
    if (
        touches >= 2
        and red
        and abs(b20["high"] - grey) <= tol
        and b20["close"] < grey
        and (b20["close"] - sup) > body * 0.7
    ):
        sig, d, rsn = "PUT 🔴", "PUT", f"Rejè Liy Gri ({touches}x)"
    # 4B. Rebondisman sou Liy Gri -> CALL
    elif (
        touches >= 2
        and green
        and abs(b20["low"] - grey) <= tol
        and b20["close"] > grey
        and (res - b20["close"]) > body * 0.7
    ):
        sig, d, rsn = "CALL 🟢", "CALL", f"Rebondisman Liy Gri ({touches}x)"
    # 4C. Pullback ak Tandans -> CALL / PUT
    elif up and green and b19["close"] < b19["open"] and (res - b20["close"]) > body:
        sig, d, rsn = "CALL 🟢", "CALL", "Pullback Tandans Montan"
    elif dn and red and b19["close"] > b19["open"] and (b20["close"] - sup) > body:
        sig, d, rsn = "PUT 🔴", "PUT", "Pullback Tandans Desandan"

    if sig:
        return {
            "signal": sig,
            "direction": d,
            "reason": rsn,
            "structure": "UP" if up else ("DOWN" if dn else "RANGE"),
            "ref_quote": b20["close"],
            "resistance": res,
            "support": sup,
            "midpoint": grey,
            "touches": touches,
        }, f"VALID_{d}"
    return None, "scan_ok"


def analyze_30_candles(pair: str, candles: list):
    """
    Scannè 30 Bouji M1 + Konfliyans 20 Bouji:
    - Bouji 1 - 25: Kat Jeyografik (Tandans + Tèt + Baz + Liy Mitan / Pivot)
    - Bouji 26 - 30: Deklanchè (Rebondisman, Rejè S/R Flip, Engulfing, & Breakout 3 Bouji)
    - Konfirmasyon adisyonèl: analyze_20_candles
    """
    if not candles or len(candles) < 30:
        return None, "not_enough_30_candles"

    last_30 = candles[-30:]
    context_25 = last_30[:25]   # Bouji 1 - 25 (Kat jeyografik)
    trigger_5 = last_30[25:]    # Bouji 26 - 30 (Deklanchè)

    closes_25 = [c["close"] for c in context_25]
    ema_25 = calculate_ema(closes_25, 25)

    resistance_25 = max(c["high"] for c in context_25)
    support_25 = min(c["low"] for c in context_25)
    midpoint_25 = (resistance_25 + support_25) / 2.0

    range_height = resistance_25 - support_25
    if range_height == 0:
        return None, "flat_range"

    sr_tolerance = range_height * 0.12

    current_candle = trigger_5[-1]  # Bouji 30
    prev_candle = trigger_5[-2]     # Bouji 29

    uptrend = current_candle["close"] > ema_25
    downtrend = current_candle["close"] < ema_25

    colors_5 = [
        "GREEN" if c["close"] > c["open"] else ("RED" if c["close"] < c["open"] else "DOJI")
        for c in trigger_5
    ]

    if colors_5[-4:] == ["GREEN", "GREEN", "GREEN", "GREEN"]:
        return None, "fatigue_4_green"
    if colors_5[-4:] == ["RED", "RED", "RED", "RED"]:
        return None, "fatigue_4_red"

    c_open = current_candle["open"]
    c_close = current_candle["close"]
    c_high = current_candle["high"]
    c_low = current_candle["low"]

    body = abs(c_close - c_open)
    upper_wick = c_high - max(c_open, c_close)
    lower_wick = min(c_open, c_close) - c_low
    total_size = c_high - c_low

    if total_size == 0 or body == 0:
        return None, "doji_or_zero_size"

    is_green = c_close > c_open
    is_red = c_close < c_open

    last_3_green = colors_5[-3:] == ["GREEN", "GREEN", "GREEN"]
    last_3_red = colors_5[-3:] == ["RED", "RED", "RED"]

    near_support = abs(c_low - support_25) <= sr_tolerance
    near_resistance = abs(c_high - resistance_25) <= sr_tolerance
    near_midpoint = abs(c_close - midpoint_25) <= sr_tolerance

    signal_30 = None
    direction_30 = None
    reason_30 = ""

    # A. KONFIGIRASYON CALL (VÈT)
    if uptrend and is_green:
        bullish_engulfing = (
            prev_candle["close"] < prev_candle["open"]
            and c_close > prev_candle["open"]
        )
        strong_lower_wick = lower_wick > (body * 1.2) and upper_wick < body

        if near_support or near_midpoint or bullish_engulfing or strong_lower_wick:
            if (resistance_25 - c_close) > (body * 0.6) or c_close > resistance_25:
                signal_30 = "CALL 🟢"
                direction_30 = "CALL"
                reason_30 = "Tandans Montan + Rebondisman/Engulfing sou Nivo Kle"
        elif last_3_green and upper_wick < (body * 0.4):
            signal_30 = "CALL 🟢"
            direction_30 = "CALL"
            reason_30 = "Kasir Kontinyasyon (3 Bouji Vèt Solid san rejè anlè)"

    # B. KONFIGIRASYON PUT (WOUJ)
    if downtrend and is_red:
        if not last_3_green:
            bearish_engulfing = (
                prev_candle["close"] > prev_candle["open"]
                and c_close < prev_candle["open"]
            )
            strong_upper_wick = upper_wick > (body * 1.2) and lower_wick < body

            if near_resistance or near_midpoint or bearish_engulfing or strong_upper_wick:
                if (c_close - support_25) > (body * 0.6) or c_close < support_25:
                    signal_30 = "PUT 🔴"
                    direction_30 = "PUT"
                    reason_30 = "Tandans Desandan + Rejè/Engulfing sou Nivo Kle"
            elif last_3_red and lower_wick < (body * 0.4):
                signal_30 = "PUT 🔴"
                direction_30 = "PUT"
                reason_30 = "Kasir Kontinyasyon (3 Bouji Wouj Solid san rejè anba)"

    # C. S/R FLIP (PUT)
    if not signal_30 and is_red and not last_3_green:
        if (near_resistance or near_midpoint) and upper_wick > (body * 1.3):
            signal_30 = "PUT 🔴"
            direction_30 = "PUT"
            reason_30 = "Rejè S/R Flip (Long mèch anlè sou Liy Rezistans/Mitan)"

    # D. S/R FLIP (CALL)
    if not signal_30 and is_green and not last_3_red:
        if (near_support or near_midpoint) and lower_wick > (body * 1.3):
            signal_30 = "CALL 🟢"
            direction_30 = "CALL"
            reason_30 = "Rebondisman S/R Flip (Long mèch anba sou Liy Sipò/Mitan)"

    data_20, diag_20 = analyze_20_candles(pair, last_30)

    if REQUIRE_CONFLUENCE:
        if not signal_30 or not data_20:
            return None, f"no_confluence(30:{direction_30 or 'none'},20:{diag_20})"
        if direction_30 != data_20["direction"]:
            return None, f"conflict_30_{direction_30}_vs_20_{data_20['direction']}"
        final_signal = signal_30
        final_dir = direction_30
        final_reason = f"{reason_30} + {data_20['reason']}"
    else:
        if signal_30:
            final_signal = signal_30
            final_dir = direction_30
            final_reason = reason_30 + (f" + {data_20['reason']}" if data_20 else "")
        elif data_20:
            final_signal = data_20["signal"]
            final_dir = data_20["direction"]
            final_reason = data_20["reason"]
        else:
            return None, f"no_30_20_setup({diag_20})"

    return {
        "signal": final_signal,
        "direction": final_dir,
        "reason": final_reason,
        "ref_quote": c_close,
        "ema_25": ema_25,
        "resistance_25": resistance_25,
        "support_25": support_25,
        "midpoint_25": midpoint_25,
        "grey_20": data_20["midpoint"] if data_20 else None,
        "touches_20": data_20["touches"] if data_20 else 0,
        "structure_20": data_20["structure"] if data_20 else "-",
    }, f"VALID_{final_dir}"


def score_setup_quality(candles):
    if not candles or len(candles) < MIN_CANDLES:
        return 0.0

    signal_data, _ = analyze_30_candles("SCORE", candles)
    if signal_data:
        return 100.0

    last_25 = candles[-25:]
    hi = max(c["high"] for c in last_25)
    lo = min(c["low"] for c in last_25)
    spread = (hi - lo) / max(abs(lo), 1e-9)
    return round(min(80.0, spread * 10000.0), 2)


# =====================================================
# OTCHARTS SYMBOLS & LIVE PAYOUT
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
            sym = (item.get("symbol") or "").strip()
            if sym == symbol:
                if item.get("open") is False:
                    return 0.0
                return normalize_payout(item.get("payout", 0.0))
    except Exception as exc:
        log(f"{symbol}: live payout check failed: {exc}")
    return None


# =====================================================
# GET CANDLES
# =====================================================

def get_candles(symbol):
    if is_symbol_503_blocked(symbol):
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


# =====================================================
# DOWNLOAD HISTORIES
# =====================================================

def download_all_histories(eligible):
    histories = {}
    ranked = []
    clean_eligible = [item for item in eligible if is_clean_pair(item["symbol"])]

    log(f"Scanning {len(clean_eligible)} OTC pairs with payout >= {MIN_PAYOUT:.0f}%")

    def fetch(item):
        candles = get_candles(item["symbol"])
        enriched = dict(item)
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

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return histories, ranked


# =====================================================
# REFRESH PAIRS
# =====================================================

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
                row["setup_score"] = score_setup_quality(candles)
                ranked.append(row)
        except Exception as exc:
            log(f"Refresh error {sym}: {exc}")

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked or None


# =====================================================
# BUILD LIVE WINDOW
# =====================================================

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
# LIVE STREAM
# =====================================================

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
        payout = live_payout
        entry_ts = compute_entry_timestamp(bar_time)

        allowed, reason = can_send_signal(sym, entry_ts, commit=False)
        if not allowed:
            log(f"{sym}: signal blocked: {reason}")
            return False

        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        msg = format_signal_message(sym, payout, entry_str, signal_data, quote)

        if not send_telegram_fn(msg, parse_mode="HTML"):
            return False

        can_send_signal(sym, entry_ts, commit=True)
        signals_sent += 1

        active_trade = {
            "symbol": sym,
            "payout": payout,
            "direction": signal_data["direction"],
            "entry_time": entry_ts,
            "expiry_time": entry_ts + EXPIRATION,
            "entry_price": None,
            "last_price": quote,
        }

        log(
            f"{sym}: FINAL {signal_data['direction']} payout={payout:.0f}% "
            f"next candle {entry_str}"
        )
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
                signal_data, diag = analyze_30_candles(symbol, window)
                log(f"{symbol} ({int(seconds_left)}s): {diag}")

                if signal_data:
                    current["signal_sent"] = True
                    emit_final_signal(symbol, current["time"], price, signal_data)

    finally:
        response.close()

    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


# =====================================================
# SYMBOL RETRY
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


# =====================================================
# MAIN
# =====================================================

def main():
    global last_scan_time

    log(f"{VERSION} starting | M1 | expiry 60s | min payout {MIN_PAYOUT:.0f}%")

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

    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars = {}
    reconnects = 0
    last_scan_time = time.time()

    log("Selected: " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in ranked[:active_limit]))

    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            status = run_live_stream(ranked[:active_limit], histories, current_bars, deadline)

            if status == "stop":
                break

            if status == "rescan":
                log("Refreshing pair ranking...")
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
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
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped by user")
