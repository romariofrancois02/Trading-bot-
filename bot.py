import os
import sys
import json
import time
import logging
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

# =====================================================
# ROMARIO PRO — SCANNER 20 BOUJI (M1) + WOTASYON 5 PÈ
# - Analiz 20 bouji: Liy Gri (touches) + Rejè (DOWN) / Rebondisman (UP) + Pullback
# - Filtè: flat, small_body, fatig 4 bouji menm koulè, blokaj ping-pong 25%
# - Nòt konfyans (65% - 92%) sou chak siyal valide
# - Wotasyon 5 NOUVO pè chak 60s (pa repete menm yo)
# - Voye siyal final 10s avan pwochen bouji a (pa gen PREPARE / ANILE)
# - Kenbe estimasyon WIN / LOSS + filtè payout >= 92%
# - Manual alerts only — NO AUTOMATIC TRADING
# =====================================================

VERSION = "ROMARIO PRO 20-CANDLE M1 ROTATE (92% PAYOUT)"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
EXPIRATION = 60

MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 60

CANDLE_LIMIT = 150
MIN_CANDLES = 20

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


def get_florida_tz():
    try:
        tz = ZoneInfo("America/New_York")
        datetime.now(tz)
        return tz
    except Exception:
        return timezone(timedelta(hours=-5))


USER_TZ = get_florida_tz()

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
            "User-Agent": "RomarioPro-20Candles-M1/1.0",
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
    tz_label = datetime.now(USER_TZ).tzname() or "EST"
    conf = signal_data.get("confidence")
    conf_text = f" (Konfyans: {conf}%)" if conf is not None else ""

    if "ema_25" in signal_data:
        map_line = (
            f"📏 <b>Kat 25 Bouji:</b> EMA={format_price(signal_data['ema_25'])} | "
            f"Mid={format_price(signal_data['midpoint_25'])} | "
            f"Sup={format_price(signal_data['support_25'])} | "
            f"Res={format_price(signal_data['resistance_25'])}\n"
        )
    else:
        map_line = (
            f"📏 <b>Kat 20 Bouji ({signal_data.get('structure', '-')}):</b> "
            f"Gri={format_price(signal_data['midpoint'])} ({signal_data.get('touches', 0)}x) | "
            f"Sup={format_price(signal_data['support'])} | "
            f"Res={format_price(signal_data['resistance'])}\n"
        )

    return (
        f"🚨 <b>SIYAL SCANNÈ 20 BOUJI (M1)</b> 🚨\n\n"
        f"🤖 {VERSION}\n"
        f"📊 <b>Pè Lajan:</b> {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"🎯 <b>Direksyon:</b> {signal_data['signal']}{conf_text}\n"
        f"⏱ <b>Ekspirasyon:</b> 1 Minit (Antre nan {entry_time_str} {tz_label})\n"
        f"💡 <b>Rezon:</b> {signal_data['reason']}\n"
        f"📈 <b>Pri Aktif:</b> {format_price(quote)}\n"
        f"{map_line}"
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
# SCANNER 20 BOUJI (M1)
# =====================================================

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

    # Bloke fatig 4 bouji menm koulè
    colors = ["G" if c["close"] > c["open"] else "R" for c in c20[-4:]]
    if colors in (["G", "G", "G", "G"], ["R", "R", "R", "R"]):
        return None, "fatigue"

    # Trase Liy Gri a (kote pri a frape plis fwa)
    pts = [c["high"] for c in c20[:-1]] + [c["low"] for c in c20[:-1]]
    grey = max(pts, key=lambda p: sum(1 for x in pts if abs(x - p) <= tol))
    touches = sum(1 for x in pts if abs(x - grey) <= tol)

    # Tandans 20 bouji yo (Bloke sèlman gwo vag ping-pong, kenbe vitès siyal yo)
    up = (
        max(c["high"] for c in c20[10:]) > max(c["high"] for c in c20[:10])
        and min(c["low"] for c in c20[10:]) > sup + (height * 0.25)
    )
    dn = (
        max(c["high"] for c in c20[10:]) < res - (height * 0.25)
        and min(c["low"] for c in c20[10:]) < min(c["low"] for c in c20[:10])
    )
    green, red = b20["close"] > b20["open"], b20["close"] < b20["open"]

    sig, d, rsn = None, None, ""
    # 4A. Tandans DOWN + Rejè Liy Gri -> PUT
    if (
        dn
        and touches >= 2
        and red
        and abs(b20["high"] - grey) <= tol
        and b20["close"] < grey
        and (b20["close"] - sup) > body * 0.7
    ):
        sig, d, rsn = "PUT 🔴", "PUT", f"Tandans DOWN + Rejè Liy Gri ({touches}x)"
    # 4B. Tandans UP + Rebondisman Liy Gri -> CALL
    elif (
        up
        and touches >= 2
        and green
        and abs(b20["low"] - grey) <= tol
        and b20["close"] > grey
        and (res - b20["close"]) > body * 0.7
    ):
        sig, d, rsn = "CALL 🟢", "CALL", f"Tandans UP + Rebondisman Liy Gri ({touches}x)"
    # 4C. Pullback ak Tandans -> CALL / PUT
    elif (
        up
        and green
        and b19["close"] < b19["open"]
        and b20["close"] > grey
        and (res - b20["close"]) > height * 0.18
    ):
        sig, d, rsn = "CALL 🟢", "CALL", "Pullback Tandans Montan"
    elif (
        dn
        and red
        and b19["close"] > b19["open"]
        and b20["close"] < grey
        and (b20["close"] - sup) > height * 0.18
    ):
        sig, d, rsn = "PUT 🔴", "PUT", "Pullback Tandans Desandan"

    if sig:
        # Kalkile pousantaj konfyans (65% - 92%) menm jan ak je nou
        conf = 82 if touches >= 2 else 74
        if (d == "CALL" and b20["close"] > grey) or (d == "PUT" and b20["close"] < grey):
            conf += 5
        conf = min(92, max(65, conf))

        return {
            "signal": sig,
            "direction": d,
            "confidence": conf,
            "reason": rsn,
            "structure": "UP" if up else ("DOWN" if dn else "RANGE"),
            "ref_quote": b20["close"],
            "resistance": res,
            "support": sup,
            "midpoint": grey,
            "touches": touches,
        }, f"VALID_{d}"
    return None, "scan_ok"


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
            f"{sym}: FINAL {signal_data['direction']} conf={signal_data.get('confidence', '-')}% "
            f"payout={payout:.0f}% next candle {entry_str}"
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
                signal_data, diag = analyze_20_candles(symbol, window)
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

    fl_now = datetime.now(USER_TZ).strftime("%I:%M %p %Z")
    log(f"{VERSION} starting | Florida time: {fl_now} | M1 | expiry 60s | min payout {MIN_PAYOUT:.0f}%")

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
    pair_offset = 0  # Wòtasyon pou l pran 5 NOUVO pè chak 60s!
    last_scan_time = time.time()

    log("Selected: " + ", ".join(f"{x['symbol']}({x['setup_score']})" for x in ranked[:active_limit]))

    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            if not ranked:
                log("No ranked pairs left")
                break

            active_limit = min(MAX_STREAM_PAIRS, len(ranked))
            batch = [
                ranked[(pair_offset + i) % len(ranked)]
                for i in range(active_limit)
            ]

            status = run_live_stream(batch, histories, current_bars, deadline)

            if status == "stop":
                break

            if status == "rescan":
                pair_offset = (pair_offset + active_limit) % len(ranked)
                current_bars.clear()
                next_batch = [
                    ranked[(pair_offset + i) % len(ranked)]
                    for i in range(active_limit)
                ]
                refresh_ranked_pairs(next_batch, histories)
                last_scan_time = time.time()
                log(
                    "Rotated to next batch (60s): "
                    + ", ".join(x["symbol"] for x in next_batch)
                )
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
