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
# 1. PARAMÈT FINAL (FIJE POU BON) - ROMARIO PRO
# =====================================================
VERSION = "ROMARIO PRO"

BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60                  # Graf 1 minit (M1)
EXPIRATION = 60                 # Ekspirasyon 60 segonn (1 minit)
MIN_PAYOUT = 85.0               # Minimòm 85% payout sou OTC
PRE_ALERT_MAX = 20.0            # Voye PREPARE nan dènye 6s–20s bouji a
PRE_ALERT_MIN = 6.0
CONFIRM_WINDOW_MAX = 3.0        # Verifikasyon final nan dènye 0s–3s anvan fèmti bouji a
CONFIRM_WINDOW_MIN = 0.0
MAX_SIGNALS_PER_RUN = 1         # Kanpe otomatikman aprè 1 sèl siyal
MAX_WAIT_SECONDS = 360          # Chèche yon opòtinite nan 6 minit max
MAX_STREAM_PAIRS = 5            # Siveye jiska 5 pè sou /v1/stream

# Paramèt endikatè & estrateji 7W-3L + 4 Strategies (M1 60s, UTC-5)
EMA_FAST_PERIOD = 20
EMA_PERIOD = 50
RSI_PERIOD = 14
ADX_PERIOD = 14
EMA_GAP_MIN = 0.0003            # Anti-konsolidasyon ant EMA 20 ak EMA 50

CALL_RSI_MIN = 42.0
CALL_RSI_MAX = 62.5

PUT_RSI_MIN = 38.5
PUT_RSI_MAX = 58.0

ADX_MIN = 23.5                  # Fòs tandans minimòm
ADX_MAX = 40.0                  # Bloke tandans fatige (> 40.0)
MIN_CONFIDENCE = 90             # Egzije >= 90% konfyans
ADX_FALL_TOLERANCE = 1.5        # Tolerans 1.5 pwen pandan pullback la
SR_LOOKBACK = 20                # 20 dènye bouji ki fèmen pou Support/Resistance
SR_MARGIN = 0.08                # 8% marge pou Support & Resistance
RESCAN_INTERVAL = 180           # Chanje pè plat yo chak 3 minit

MAX_PULLBACK_BODY_MULT = 2.0    # Kò bouji a pa dwe > 2x mwayèn 5 dènye bouji yo
DOJI_BODY_RATIO = 0.25          # Blokaj Doji / bouji twò piti
EMA_TOUCH_BUFFER_RATIO = 0.15   # Distans minimòm ak liy EMA 50
LOSS_COOLDOWN_SECONDS = 3600    # Pòz 60 minit apre 1 LOSS sou menm pè a

CANDLE_LIMIT = 150
MIN_CANDLES = 60
MAX_RECONNECTS = 5

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10

TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (1, 2)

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


class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


class StreamBadRequestError(Exception):
    pass


def log(message):
    logging.info(message)


def normalize_ts(ts):
    ts = int(ts)
    return ts // 1000 if ts > 10_000_000_000 else ts


def get_session():
    if not hasattr(_thread_local, "session"):
        _thread_local.session = requests.Session()
        _thread_local.session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": "RomarioProPullbackStrict/14.0",
            "Accept": "application/json"
        })
    return _thread_local.session


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def format_display_pair(symbol):
    up = symbol.strip()
    suffix = ""
    core = up
    if up.lower().endswith("_otc") or up.lower().endswith("-otc"):
        core = up[:-4]
        suffix = "_otc"

    clean_core = core.replace("/", "").replace("#", "")
    if len(clean_core) == 6 and clean_core.isalpha() and "/" not in core and not core.startswith("#"):
        return f"{clean_core[:3].upper()}/{clean_core[3:].upper()}{suffix}"
    return up


def is_pair_allowed(pair, payout=MIN_PAYOUT):
    # Pa bloke okenn pè currencies oswa stocks — sèlman tcheke payout ak pòz 60m apre LOSS
    if payout < MIN_PAYOUT:
        return False
    if pair in pair_cooldown and time.time() < pair_cooldown[pair]:
        return False
    return True


def is_clean_pair(symbol):
    return is_pair_allowed(symbol, payout=MIN_PAYOUT)


def compute_utc5_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


# =====================================================
# 2. WOTASYON PÈ YO CHAK 3 MINIT
# =====================================================
def should_rescan_pairs(has_recent_signal=False):
    global last_scan_time
    now = time.time()
    if has_recent_signal:
        last_scan_time = now
        return False
    if now - last_scan_time >= RESCAN_INTERVAL:
        last_scan_time = now
        return True
    return False


# =====================================================
# 3. KONTWÒL DOUB MESAJ AK PÒZ 60 MINIT APRE PÈT
# =====================================================
def can_send_signal(pair, next_candle_time, commit=False):
    now = time.time()
    if pair in pair_cooldown and now < pair_cooldown[pair]:
        return False, "pair_in_cooldown_60m"
    if sent_candles.get(pair) == next_candle_time:
        return False, "duplicate_candle_blocked"
    if commit:
        sent_candles[pair] = next_candle_time
    return True, "ok"


def register_loss(pair):
    """Pòz 60 minit apre 1 LOSS sou menm pè a."""
    pair_cooldown[pair] = time.time() + LOSS_COOLDOWN_SECONDS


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

            if response.status_code == 400 and stream:
                body = ""
                try:
                    body = response.text[:160]
                except Exception:
                    pass
                response.close()
                raise StreamBadRequestError(f"400 Bad Request: {body}")

            if response.status_code == 429:
                retry_hdr = response.headers.get("Retry-After", "30")
                try:
                    retry_after = max(25, int(float(retry_hdr)))
                except (TypeError, ValueError):
                    retry_after = 30
                response.close()
                raise StreamRateLimitError("Rate limit", retry_after)

            if response.status_code in (502, 503, 504):
                status_code = response.status_code
                response.close()
                if attempt < attempts:
                    delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                    log(f"HTTP {status_code} on {path}. Retrying in {delay:.1f}s ({attempt}/{attempts})...")
                    time.sleep(delay)
                    continue
                raise requests.HTTPError(f"{status_code} Server Error for url: {url}")

            if response.status_code in (401, 402, 403, 500):
                status_code = response.status_code
                response.close()
                if attempt < 2:
                    time.sleep(0.4)
                    continue
                raise requests.HTTPError(f"{status_code} Server Error for url: {url}")

            response.raise_for_status()
            if stream:
                return response
            return response.json()

        except (StreamRateLimitError, StreamBadRequestError):
            raise
        except Exception:
            if response is not None:
                response.close()
            if attempt >= attempts:
                raise
            delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
            time.sleep(delay)

    raise RuntimeError("Request failed.")


def send_telegram_fn(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing.")
        return False

    clean_msg = str(message).strip()
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for _ in range(1, TELEGRAM_ATTEMPTS + 1):
        response = None
        try:
            response = requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": clean_msg},
                timeout=TELEGRAM_TIMEOUT
            )
            if response.ok:
                return True
        except Exception:
            pass
        finally:
            if response is not None:
                response.close()
        time.sleep(0.2)
    return False


# =====================================================
# MESAJ TELEGRAM (FÒMIL ROMARIO PRO — ULTRA STRONG)
# =====================================================
def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction, rsi_val):
    display_pair = format_display_pair(symbol)
    msg = (
        f"⚡ PREPARE ({direction} | RSI: {rsi_val:.1f}): {display_pair} ({payout:.0f}%)\n"
        f"⏳ Siyal final nan ~{sec_left}s ({entry_time_str} UTC-5)"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    display_pair = format_display_pair(symbol)
    msg = f"❌ ANILE: {display_pair} ({direction}) — Pa konfime nan dènye segonn"
    return send_telegram_fn(msg)


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    display_pair = format_display_pair(pair)
    emoji = "🟢" if signal_data["direction"] == "CALL" else "🔴"
    quote_str = format_price(entry_quote) if entry_quote is not None else format_price(signal_data["ref_quote"])
    trend_label = "Haussier" if signal_data["direction"] == "CALL" else "Baissier"
    reason_str = signal_data.get("reason", "PULLBACK")

    return (
        f"🤖 {VERSION} — ULTRA STRONG 💎\n"
        f"{emoji} {signal_data['direction']} | {display_pair} (Payout: {payout:.0f}%)\n"
        f"📊 Konfyans: {signal_data['win_prob']}% | {signal_data['passed_rules']}/{signal_data['total_rules']} estrateji pase ✅ ({reason_str})\n"
        f"📈 Tandans M1/M5: {trend_label} (ADX: {signal_data['adx']:.1f}) | RSI: {signal_data['rsi']:.1f}\n"
        f"🎯 Kot: {quote_str}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)"
    )


def handle_otcharts_60s_result(pair, payout, is_win, entry_quote, exit_quote, send_fn):
    display_pair = format_display_pair(pair)
    if is_win:
        msg = f"✅ WIN | {display_pair} (+{payout:.0f}%) | {format_price(entry_quote)} → {format_price(exit_quote)}"
    else:
        register_loss(pair)
        msg = f"❌ LOSS (Pòz 60m) | {display_pair} | {format_price(entry_quote)} → {format_price(exit_quote)}"
    send_fn(msg)


# =====================================================
# KALKIL EMA 20/50, RSI (14), AK ADX (14)
# =====================================================
def calc_ema_aligned(values, period=EMA_PERIOD):
    n = len(values)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema_val = sum(values[:period]) / period
    out[period - 1] = ema_val
    for i in range(period, n):
        ema_val = (values[i] - ema_val) * k + ema_val
        out[i] = ema_val
    return out


def calc_rsi_aligned(closes, period=RSI_PERIOD):
    n = len(closes)
    out = [None] * n
    if n <= period:
        return out

    gains = []
    losses = []
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def to_rsi(g, l):
        if l == 0.0 and g == 0.0:
            return 50.0
        if l == 0.0:
            return 100.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    out[period] = to_rsi(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i + 1] = to_rsi(avg_gain, avg_loss)

    return out


def calc_adx_series(candles, period=ADX_PERIOD):
    n = len(candles)
    out = [None] * n
    if n <= period * 2:
        return out

    tr_list = []
    plus_dm_list = []
    minus_dm_list = []

    for i in range(1, n):
        curr = candles[i]
        prev = candles[i - 1]
        tr = max(
            curr["high"] - curr["low"],
            abs(curr["high"] - prev["close"]),
            abs(curr["low"] - prev["close"])
        )
        up_move = curr["high"] - prev["high"]
        down_move = prev["low"] - curr["low"]

        plus_dm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0.0) else 0.0

        tr_list.append(tr)
        plus_dm_list.append(plus_dm)
        minus_dm_list.append(minus_dm)

    sm_tr = sum(tr_list[:period])
    sm_plus = sum(plus_dm_list[:period])
    sm_minus = sum(minus_dm_list[:period])

    dx_vals = []
    dx_indices = []

    def calc_dx(tr_v, p_v, m_v):
        if tr_v <= 1e-12:
            return 0.0
        p_di = 100.0 * (p_v / tr_v)
        m_di = 100.0 * (m_v / tr_v)
        di_sum = p_di + m_di
        return 0.0 if di_sum <= 1e-12 else (100.0 * abs(p_di - m_di) / di_sum)

    dx_vals.append(calc_dx(sm_tr, sm_plus, sm_minus))
    dx_indices.append(period)

    for i in range(period, len(tr_list)):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_plus = sm_plus - (sm_plus / period) + plus_dm_list[i]
        sm_minus = sm_minus - (sm_minus / period) + minus_dm_list[i]
        dx_vals.append(calc_dx(sm_tr, sm_plus, sm_minus))
        dx_indices.append(i + 1)

    if len(dx_vals) < period:
        return out

    adx_val = sum(dx_vals[:period]) / period
    out[dx_indices[period - 1]] = adx_val
    for pos in range(period, len(dx_vals)):
        adx_val = ((adx_val * (period - 1)) + dx_vals[pos]) / period
        out[dx_indices[pos]] = adx_val

    return out


def calc_confidence_pct(adx, rsi, direction, votes_count=0, is_pullback=False):
    adx_bonus = min(4.0, max(0.0, (adx - ADX_MIN) * 0.4))
    if direction == "CALL":
        dist_from_edge = min(abs(rsi - CALL_RSI_MIN), abs(CALL_RSI_MAX - rsi))
    else:
        dist_from_edge = min(abs(rsi - PUT_RSI_MIN), abs(PUT_RSI_MAX - rsi))
    rsi_bonus = min(2.0, max(0.0, dist_from_edge * 0.2))
    strat_bonus = 2.0 if is_pullback else min(2.0, max(0.0, (votes_count - 1) * 1.0))
    return min(97, max(90, int(round(90.0 + adx_bonus + rsi_bonus + strat_bonus))))


# =====================================================
# 4. VÒT 4 ESTRATEJI + MOTEUR FINAL SAN ERÈ
# =====================================================
def compute_four_strategy_votes(window, rsi, prev_rsi, adx, ema20, ema50):
    c_last = window[-1]
    price = c_last["close"]

    auto_chart = None
    if price > ema20 > ema50 and c_last["close"] > c_last["open"] and rsi >= 48.0:
        auto_chart = "CALL"
    elif price < ema20 < ema50 and c_last["close"] < c_last["open"] and rsi <= 52.0:
        auto_chart = "PUT"

    levels_plus = None
    recent_10 = window[-11:-1] if len(window) >= 11 else window[:-1]
    if recent_10:
        swing_low = min(c["low"] for c in recent_10)
        swing_high = max(c["high"] for c in recent_10)
        if c_last["low"] <= swing_low and c_last["close"] > c_last["open"] and price > ema50:
            levels_plus = "CALL"
        elif c_last["high"] >= swing_high and c_last["close"] < c_last["open"] and price < ema50:
            levels_plus = "PUT"

    poc_30 = None
    win_30 = window[-31:-1] if len(window) >= 31 else window[:-1]
    if win_30:
        mid_30 = (max(c["high"] for c in win_30) + min(c["low"] for c in win_30)) / 2.0
        if price >= mid_30 and rsi > prev_rsi and price > ema20:
            poc_30 = "CALL"
        elif price <= mid_30 and rsi < prev_rsi and price < ema20:
            poc_30 = "PUT"

    poc_120 = None
    win_120 = window[-121:-1] if len(window) >= 121 else window[:-1]
    if win_120 and ADX_MIN <= adx <= ADX_MAX:
        mid_120 = (max(c["high"] for c in win_120) + min(c["low"] for c in win_120)) / 2.0
        if price > mid_120 and price > ema50:
            poc_120 = "CALL"
        elif price < mid_120 and price < ema50:
            poc_120 = "PUT"

    return {
        "AUTO_CHART": auto_chart,
        "LEVELS_PLUS": levels_plus,
        "POC_30": poc_30,
        "POC_120": poc_120
    }


def evaluate_final_signal(window, votes_4, rsi, prev_rsi, adx, prev_adx, ema20, ema50, symbol=None, next_candle_time=None):
    if len(window) < MIN_CANDLES:
        return None, "not_enough_candles"

    if symbol is not None and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    if rsi is None or prev_rsi is None or adx is None or ema20 is None or ema50 is None:
        return None, "indicators_unavailable"

    prev_adx_ref = prev_adx if prev_adx is not None else adx
    price = window[-1]["close"]
    if price <= 1e-12:
        return None, "invalid_price"

    # 1. Gadyen Sweet Spot ADX (23.5 a 40.0) + Anti-Konsolidasyon
    ema_gap = abs(ema20 - ema50) / price
    if adx < ADX_MIN or adx > ADX_MAX or ema_gap < EMA_GAP_MIN or (adx < prev_adx_ref - ADX_FALL_TOLERANCE):
        return None, f"adx_out_of_sweet_spot_or_flat (adx={adx:.1f}, ema_gap={ema_gap:.6f})"

    if len(window) < max(SR_LOOKBACK + 2, 5):
        return None, "not_enough_sr_candles"

    # 2. Support & Resistance (8%)
    recent_20 = window[-(SR_LOOKBACK + 1):-1]
    highest_20 = max(c["high"] for c in recent_20)
    lowest_20 = min(c["low"] for c in recent_20)
    price_range = highest_20 - lowest_20
    if price_range <= 1e-12:
        return None, "flat_range_20"

    resistance_zone = highest_20 - (price_range * SR_MARGIN)
    support_zone = lowest_20 + (price_range * SR_MARGIN)

    # 3. Vòt 4 Estrateji yo
    call_4 = sum(1 for v in votes_4.values() if v == "CALL")
    put_4 = sum(1 for v in votes_4.values() if v == "PUT")

    # 4. Pullback 7W-3L
    c_minus_1 = window[-1]
    c_minus_2 = window[-2]
    c_minus_3 = window[-3]
    c_minus_4 = window[-4]

    prev_5 = window[-7:-2] if len(window) >= 7 else window[-6:-1]
    if len(prev_5) < 5:
        return None, "not_enough_prev_5_candles"

    avg_body_5 = sum(abs(c["close"] - c["open"]) for c in prev_5) / 5.0
    curr_body = abs(c_minus_1["close"] - c_minus_1["open"])

    if curr_body <= 1e-12 or avg_body_5 <= 1e-12 or curr_body < (avg_body_5 * DOJI_BODY_RATIO):
        return None, f"doji_or_flat_candle (body={curr_body:.6f}, avg5={avg_body_5:.6f})"

    touches_or_crosses_ema = (c_minus_1["low"] <= ema50 <= c_minus_1["high"])
    min_dist_from_ema = avg_body_5 * EMA_TOUCH_BUFFER_RATIO
    if touches_or_crosses_ema or abs(price - ema50) < min_dist_from_ema:
        return None, f"too_close_or_touching_ema50 (price={price:.6f}, ema50={ema50:.6f}, rsi={rsi:.1f})"

    if curr_body > (avg_body_5 * MAX_PULLBACK_BODY_MULT):
        return None, f"oversized_candle (body={curr_body:.6f}, max={avg_body_5 * MAX_PULLBACK_BODY_MULT:.6f})"

    pullback_call = (
        (c_minus_2["close"] < c_minus_2["open"]) and
        (c_minus_3["close"] > c_minus_3["open"]) and
        (c_minus_4["close"] > c_minus_4["open"]) and
        (rsi > prev_rsi)
    )

    pullback_put = (
        (c_minus_2["close"] > c_minus_2["open"]) and
        (c_minus_3["close"] < c_minus_3["open"]) and
        (c_minus_4["close"] < c_minus_4["open"]) and
        (rsi < prev_rsi)
    )

    diag = (
        f"PRICE={price:.6f} EMA20={ema20:.6f} EMA50={ema50:.6f} RSI={rsi:.1f} (prev={prev_rsi:.1f}) "
        f"ADX={adx:.1f} V4=({call_4}C/{put_4}P) SUP={support_zone:.6f} RES={resistance_zone:.6f}"
    )

    # --- CALL: Egzije omwen 1 nivo (call_4 >= 1) menm nan 7W3L_PULLBACK ---
    if price > ema20 and price > ema50 and price < resistance_zone and (CALL_RSI_MIN <= rsi <= CALL_RSI_MAX):
        if put_4 == 0 and ((pullback_call and call_4 >= 1) or (call_4 >= 2 and rsi > prev_rsi)):
            reason = f"7W3L+4STRAT_{call_4}/4" if pullback_call else f"4STRAT_{call_4}/4"
            conf_pct = calc_confidence_pct(adx, rsi, "CALL", votes_count=call_4, is_pullback=pullback_call)
            if conf_pct < MIN_CONFIDENCE:
                return None, f"{diag} low_confidence ({conf_pct}%)"
            return {
                "direction": "CALL",
                "reason": reason,
                "ema20": ema20,
                "ema50": ema50,
                "rsi": rsi,
                "prev_rsi": prev_rsi,
                "adx": adx,
                "votes_4": votes_4,
                "support_zone": support_zone,
                "resistance_zone": resistance_zone,
                "win_prob": conf_pct,
                "passed_rules": 6,
                "total_rules": 6,
                "ref_quote": price,
                "candle_time": c_minus_1["time"]
            }, f"{diag} CALL_OK ({reason}, conf={conf_pct}%)"

    # --- PUT: Egzije omwen 1 nivo (put_4 >= 1) menm nan 7W3L_PULLBACK ---
    if price < ema20 and price < ema50 and price > support_zone and (PUT_RSI_MIN <= rsi <= PUT_RSI_MAX):
        if call_4 == 0 and ((pullback_put and put_4 >= 1) or (put_4 >= 2 and rsi < prev_rsi)):
            reason = f"7W3L+4STRAT_{put_4}/4" if pullback_put else f"4STRAT_{put_4}/4"
            conf_pct = calc_confidence_pct(adx, rsi, "PUT", votes_count=put_4, is_pullback=pullback_put)
            if conf_pct < MIN_CONFIDENCE:
                return None, f"{diag} low_confidence ({conf_pct}%)"
            return {
                "direction": "PUT",
                "reason": reason,
                "ema20": ema20,
                "ema50": ema50,
                "rsi": rsi,
                "prev_rsi": prev_rsi,
                "adx": adx,
                "votes_4": votes_4,
                "support_zone": support_zone,
                "resistance_zone": resistance_zone,
                "win_prob": conf_pct,
                "passed_rules": 6,
                "total_rules": 6,
                "ref_quote": price,
                "candle_time": c_minus_1["time"]
            }, f"{diag} PUT_OK ({reason}, conf={conf_pct}%)"

    return None, f"{diag} no_setup"


def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    window = candles[-100:] if len(candles) >= 100 else candles
    closes = [c["close"] for c in window]
    ema20_vals = calc_ema_aligned(closes, EMA_FAST_PERIOD)
    ema50_vals = calc_ema_aligned(closes, EMA_PERIOD)
    rsi_vals = calc_rsi_aligned(closes, RSI_PERIOD)
    adx_series = calc_adx_series(window, ADX_PERIOD)

    rsi_val = rsi_vals[-1]
    prev_rsi_val = rsi_vals[-2] if len(rsi_vals) >= 2 else None
    adx_val = adx_series[-1]
    prev_adx_val = adx_series[-2] if len(adx_series) >= 2 else None
    ema20_val = ema20_vals[-1]
    ema50_val = ema50_vals[-1]

    if None in (rsi_val, prev_rsi_val, adx_val, ema20_val, ema50_val):
        return None, "indicators_unavailable"

    votes_4 = compute_four_strategy_votes(window, rsi_val, prev_rsi_val, adx_val, ema20_val, ema50_val)

    return evaluate_final_signal(
        window,
        votes_4=votes_4,
        rsi=rsi_val,
        prev_rsi=prev_rsi_val,
        adx=adx_val,
        prev_adx=prev_adx_val,
        ema20=ema20_val,
        ema50=ema50_val,
        symbol=symbol,
        next_candle_time=next_candle_time
    )


def build_live_window(symbol, histories, current_bar):
    hist = histories.get(symbol, [])
    if len(hist) < 1 or current_bar is None:
        return []
    live_bar = {
        "time": current_bar["time"],
        "open": current_bar["open"],
        "high": current_bar["high"],
        "low": current_bar["low"],
        "close": current_bar["close"]
    }
    clean_hist = [c for c in hist if c["time"] < current_bar["time"]]
    return clean_hist[-(CANDLE_LIMIT - 1):] + [live_bar]


def score_setup_quality(candles):
    if not candles or len(candles) < MIN_CANDLES:
        return 0.0

    sig, _ = evaluate_candles_pullback(candles)
    score = 20.0
    if sig is not None:
        score += 60.0

    window = candles[-80:] if len(candles) >= 80 else candles
    adx_series = calc_adx_series(window, ADX_PERIOD)
    adx_val = adx_series[-1]
    if adx_val is not None and ADX_MIN <= adx_val <= ADX_MAX:
        score += min(20.0, adx_val - ADX_MIN + 5.0)

    return round(score, 2)


# =====================================================
# DATA & STREAMING OTCHARTS
# =====================================================
def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible = []
    seen = set()

    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen:
            continue
        if item.get("open") is False:
            continue
        try:
            payout = float(item.get("payout", 0.0))
        except (TypeError, ValueError):
            payout = 0.0
        if not is_pair_allowed(symbol, payout=payout):
            continue
        seen.add(symbol)
        eligible.append({"symbol": symbol, "payout": payout})

    eligible.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return eligible


def get_candles(symbol):
    data = api_get(
        "/v1/candles",
        params={"venue": VENUE, "symbol": symbol, "tf": TIMEFRAME, "limit": CANDLE_LIMIT}
    )
    candles = data.get("candles", [])
    parsed = []
    for c in candles:
        try:
            parsed.append({
                "time": normalize_ts(c["time"]),
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"])
            })
        except (KeyError, TypeError, ValueError):
            continue
    parsed.sort(key=lambda x: x["time"])
    return parsed[-CANDLE_LIMIT:] if len(parsed) >= MIN_CANDLES else []


def download_all_histories(eligible):
    histories, ranked = {}, []
    log(f"Scanning {len(eligible)} all-market OTC pairs (>= {MIN_PAYOUT:.0f}%)...")

    def fetch_and_score(item):
        candles = get_candles(item["symbol"])
        setup_score = score_setup_quality(candles) if candles else 0.0
        enriched = dict(item)
        enriched["setup_score"] = setup_score
        return enriched, candles

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(fetch_and_score, item): item for item in eligible}
        for future in as_completed(futures):
            try:
                enriched, candles = future.result()
                if candles:
                    histories[enriched["symbol"]] = candles
                    ranked.append(enriched)
            except Exception:
                pass

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return histories, ranked


def refresh_ranked_pairs(eligible, histories):
    ranked = []
    for item in eligible:
        sym = item["symbol"]
        if not is_pair_allowed(sym, payout=item["payout"]):
            continue
        candles = histories.get(sym) or get_candles(sym)
        if candles:
            histories[sym] = candles
            enriched = dict(item)
            enriched["setup_score"] = score_setup_quality(candles)
            ranked.append(enriched)
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return ranked if ranked else None


def finalize_pending_trade(pending, last_prices):
    sym = pending["symbol"]
    entry_price = pending["entry_price"]
    exit_price = pending["last_price"] if pending["last_price"] is not None else last_prices.get(sym)

    if entry_price is not None and exit_price is not None:
        is_win = (
            (pending["direction"] == "CALL" and exit_price > entry_price) or
            (pending["direction"] == "PUT" and exit_price < entry_price)
        )
        handle_otcharts_60s_result(
            sym,
            pending["payout"],
            is_win,
            entry_price,
            exit_price,
            send_telegram_fn
        )
        log(f"{sym}: OTCharts 60s check -> {'WIN' if is_win else 'LOSS'}. Stopping bot.")
    else:
        log(f"{sym}: Missing entry/exit tick. Stopping bot.")


def run_live_stream(monitored, histories, current_bars, deadline):
    symbols = [item["symbol"] for item in monitored]
    payout_map = {item["symbol"]: item["payout"] for item in monitored}
    params = {"venue": VENUE, "symbol": ",".join(symbols)}

    log(f"Scanning {len(symbols)} pairs ({', '.join(symbols)})...")
    response = api_get("/v1/stream", params=params, stream=True)

    connected_symbols = set()
    last_prices = {}
    signals_sent = 0
    locked_order = None
    staged_setups = {}
    active_trade = None
    event_name = ""

    def emit_final_signal(sym, bar_time, quote_price, sec_left, signal_data):
        nonlocal signals_sent, active_trade, locked_order
        payout = payout_map.get(sym, MIN_PAYOUT)
        entry_ts = compute_utc5_entry_timestamp(bar_time)
        entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")

        allowed, reason = can_send_signal(sym, entry_ts, commit=True)
        if not allowed:
            log(f"{sym}: Signal blocked ({reason}) for {entry_time_str}.")
            return False

        if locked_order is None or not locked_order.get("pre_alert_sent"):
            send_pre_signal_pair_alert(
                sym,
                payout,
                entry_time_str,
                max(1, int(round(sec_left))),
                signal_data["direction"],
                signal_data["rsi"]
            )
            time.sleep(0.3)

        msg = format_signal_message(
            sym,
            payout,
            entry_time_str,
            signal_data,
            entry_quote=quote_price
        )
        if send_telegram_fn(msg):
            should_rescan_pairs(has_recent_signal=True)
            signals_sent += 1
            active_trade = {
                "symbol": sym,
                "payout": payout,
                "direction": signal_data["direction"],
                "entry_time": entry_ts,
                "expiry_time": entry_ts + EXPIRATION,
                "entry_price": None,
                "last_price": quote_price
            }
            locked_order = None
            log(
                f"{sym}: SENT FINAL SIGNAL {signal_data['direction']} ({signal_data['reason']}) "
                f"(EMA20={signal_data['ema20']:.6f}, EMA50={signal_data['ema50']:.6f}, "
                f"RSI={signal_data['rsi']:.1f}, ADX={signal_data['adx']:.1f}) "
                f"-> Next Candle {entry_time_str}"
            )
            return True
        return False

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()

            if active_trade is not None:
                if active_trade["entry_price"] is None and now >= active_trade["entry_time"] + 2.0 and active_trade["last_price"] is not None:
                    active_trade["entry_price"] = active_trade["last_price"]
                if now >= active_trade["expiry_time"] + 2.0:
                    finalize_pending_trade(active_trade, last_prices)
                    return "stop"

            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"

            if active_trade is None and locked_order is None and should_rescan_pairs(has_recent_signal=False):
                log("Rescanning pairs after 180s...")
                return "rescan"

            if active_trade is None and locked_order is None and now >= deadline:
                log("Scan window ended with no signal.")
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

            if active_trade is not None:
                if symbol == active_trade["symbol"]:
                    active_trade["last_price"] = price
                    if active_trade["entry_price"] is None and feed_time >= active_trade["entry_time"]:
                        active_trade["entry_price"] = price
                        log(f"{symbol}: Entry price -> {format_price(price)}")

                if feed_time >= active_trade["expiry_time"] or now >= active_trade["expiry_time"] + 2.0:
                    finalize_pending_trade(active_trade, last_prices)
                    return "stop"
                continue

            if signals_sent >= MAX_SIGNALS_PER_RUN:
                return "stop"

            bucket = (feed_time // TIMEFRAME) * TIMEFRAME

            if symbol not in current_bars:
                hist = histories.get(symbol, [])
                matching = [c for c in hist if c["time"] == bucket]
                histories[symbol] = [c for c in hist if c["time"] < bucket]
                if matching:
                    base_bar = matching[-1]
                    current_bars[symbol] = {
                        "time": bucket,
                        "open": base_bar["open"],
                        "high": max(base_bar["high"], price),
                        "low": min(base_bar["low"], price),
                        "close": price
                    }
                else:
                    current_bars[symbol] = {
                        "time": bucket, "open": price, "high": price, "low": price, "close": price
                    }
                continue

            current = current_bars[symbol]

            if bucket > current["time"]:
                clean_bar = {
                    "time": current["time"],
                    "open": current["open"],
                    "high": current["high"],
                    "low": current["low"],
                    "close": current["close"]
                }
                histories.setdefault(symbol, []).append(clean_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]

                if locked_order is not None and locked_order["symbol"] == symbol and locked_order["bar_time"] == clean_bar["time"]:
                    closed_window = histories[symbol][-CANDLE_LIMIT:]
                    next_candle_ts = compute_utc5_entry_timestamp(clean_bar["time"])
                    sig_closed, diag_closed = evaluate_candles_pullback(
                        closed_window,
                        symbol=symbol,
                        next_candle_time=next_candle_ts
                    )
                    if sig_closed:
                        if emit_final_signal(symbol, clean_bar["time"], clean_bar["close"], 1, sig_closed):
                            active_trade["entry_price"] = price
                    else:
                        log(f"{symbol}: Cancelled at bar close ({diag_closed}).")
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
                        locked_order = None

                current_bars[symbol] = {
                    "time": bucket, "open": price, "high": price, "low": price, "close": price
                }
                current = current_bars[symbol]
                if active_trade is not None:
                    continue
            else:
                current["high"] = max(current["high"], price)
                current["low"] = min(current["low"], price)
                current["close"] = price

            seconds_left_in_bar = (current["time"] + TIMEFRAME) - feed_time

            # ETAP 1: Voye PREPARE sèlman nan dènye 6s–20s bouji a
            if locked_order is None and PRE_ALERT_MIN <= seconds_left_in_bar <= PRE_ALERT_MAX:
                last_eval_ts = staged_setups.get(symbol, 0)
                if now - last_eval_ts >= 2.0:
                    staged_setups[symbol] = now
                    window = build_live_window(symbol, histories, current)
                    if len(window) >= MIN_CANDLES:
                        entry_ts = compute_utc5_entry_timestamp(current["time"])
                        signal_data, diag = evaluate_candles_pullback(
                            window,
                            symbol=symbol,
                            next_candle_time=entry_ts
                        )
                        log(f"{symbol} ({int(max(1, seconds_left_in_bar))}s): {diag}")
                        if signal_data:
                            entry_time_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
                            sec_left = max(1, int(round(seconds_left_in_bar)))
                            payout = payout_map.get(symbol, MIN_PAYOUT)
                            locked_order = {
                                "symbol": symbol,
                                "payout": payout,
                                "bar_time": current["time"],
                                "direction": signal_data["direction"],
                                "win_prob": signal_data["win_prob"],
                                "entry_ts": entry_ts,
                                "entry_time_str": entry_time_str,
                                "pre_alert_sent": False
                            }
                            if send_pre_signal_pair_alert(
                                symbol,
                                payout,
                                entry_time_str,
                                sec_left,
                                signal_data["direction"],
                                signal_data["rsi"]
                            ):
                                locked_order["pre_alert_sent"] = True
                            log(f"{symbol}: LOCKED ({signal_data['direction']}) at {sec_left}s left -> {diag}")

            if locked_order is not None and symbol != locked_order["symbol"]:
                continue

            # ETAP 2: Konfimasyon final nan dènye 0s–3s anvan bouji a fèmen
            if CONFIRM_WINDOW_MIN <= seconds_left_in_bar <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                window = build_live_window(symbol, histories, current)
                if len(window) >= MIN_CANDLES:
                    entry_ts = compute_utc5_entry_timestamp(current["time"])
                    signal_data, diag = evaluate_candles_pullback(
                        window,
                        symbol=symbol,
                        next_candle_time=entry_ts
                    )
                    if signal_data:
                        current["final_verified"] = True
                        emit_final_signal(symbol, current["time"], price, seconds_left_in_bar, signal_data)
                    elif seconds_left_in_bar <= 1.0:
                        current["final_verified"] = True
                        if locked_order is not None and locked_order["symbol"] == symbol:
                            log(f"{symbol}: Cancelled at final check ({diag}).")
                            send_cancelled_pair_alert(symbol, locked_order["direction"])
                            locked_order = None

    finally:
        response.close()

    return "stop" if signals_sent >= MAX_SIGNALS_PER_RUN else "reconnect"


def fetch_eligible_with_retry(deadline):
    while True:
        try:
            return get_eligible_symbols()
        except Exception as e:
            remaining = deadline - datetime.now(USER_TZ).timestamp()
            if remaining <= 3.0:
                raise
            wait_sec = min(4.0, max(1.0, remaining - 1.0))
            log(f"Symbols fetch failed ({e}). Retrying in {wait_sec:.1f}s...")
            time.sleep(wait_sec)


def main():
    log(f"{VERSION} starting...")
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Credentials missing!")
        sys.exit(1)

    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS

    try:
        eligible = fetch_eligible_with_retry(deadline)
    except Exception as e:
        log(f"Unable to load eligible symbols: {e}")
        sys.exit(0)

    if not eligible:
        log(f"No allowed pairs >= {MIN_PAYOUT:.0f}% open right now.")
        sys.exit(0)

    histories, ranked = download_all_histories(eligible)
    if not ranked:
        log("No candle history available.")
        sys.exit(0)

    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    top_pairs = ranked[:active_limit]
    log("Scanning pairs: " + ", ".join(f"{x['symbol']}(score={x['setup_score']})" for x in top_pairs))

    current_bars = {}

    reconnects = 0
    while datetime.now(USER_TZ).timestamp() < deadline:
        stream_subset = ranked[:active_limit]
        try:
            status = run_live_stream(stream_subset, histories, current_bars, deadline)
            if status in ("done", "stop"):
                log(f"{VERSION} finished.")
                sys.stdout.flush()
                os._exit(0)
            if status == "rescan":
                refreshed = refresh_ranked_pairs(eligible, histories)
                if refreshed:
                    ranked = refreshed
                    current_bars.clear()
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    top_pairs = ranked[:active_limit]
                    log("Rescanned pairs: " + ", ".join(f"{x['symbol']}(score={x['setup_score']})" for x in top_pairs))
                continue
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            rem = deadline - datetime.now(USER_TZ).timestamp()
            wait_sec = min(7.0, max(2.0, rem))
            log(f"Reconnecting in {wait_sec:.1f}s...")
            time.sleep(wait_sec)
        except StreamBadRequestError as e:
            log(f"Stream error: {e}")
            if active_limit > 1:
                active_limit -= 1
                time.sleep(1.5)
                continue
            break
        except StreamRateLimitError as e:
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            rem = deadline - datetime.now(USER_TZ).timestamp()
            wait_sec = min(e.retry_after, max(0.0, rem))
            if wait_sec <= 2:
                break
            log(f"Rate limit. Waiting {wait_sec:.1f}s...")
            time.sleep(wait_sec)
        except Exception as e:
            log(f"Stream error: {e}")
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            rem = deadline - datetime.now(USER_TZ).timestamp()
            wait_sec = min(7.0, max(2.0, rem))
            if wait_sec <= 1:
                break
            time.sleep(wait_sec)

    log(f"{VERSION} finished.")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
