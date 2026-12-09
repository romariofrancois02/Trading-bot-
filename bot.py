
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
# 1. PARAMÈT CONFIG - ROMARIO PRO
# =====================================================
VERSION = "ROMARIO PRO"

BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60
EXPIRATION = 60
MIN_PAYOUT = 90.0
MIN_CONFIDENCE = 86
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

# Yon sèl PREPARE pou pi bon pè a pou chak bouji.
prepare_sent_candles = set()


class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=25):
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
            "User-Agent": "RomarioPro/15.0",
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

    if (
        len(clean_core) == 6
        and clean_core.isalpha()
        and "/" not in core
        and not core.startswith("#")
    ):
        return f"{clean_core[:3].upper()}/{clean_core[3:].upper()}{suffix}"

    return up


def is_pair_allowed(pair, payout=MIN_PAYOUT):
    if payout < MIN_PAYOUT:
        return False

    if pair in pair_cooldown and time.time() < pair_cooldown[pair]:
        return False

    return True


def compute_utc5_entry_timestamp(bar_time):
    return int(bar_time) + TIMEFRAME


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


def can_send_signal(pair, next_candle_time, commit=False):
    now = time.time()

    if pair in pair_cooldown and now < pair_cooldown[pair]:
        return False, "pair_in_cooldown"

    if sent_candles.get(pair) == next_candle_time:
        return False, "duplicate_candle_blocked"

    if commit:
        sent_candles[pair] = next_candle_time

    return True, "ok"


def register_loss(pair):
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
                retry_hdr = response.headers.get("Retry-After", "25")

                try:
                    retry_after = max(20, int(float(retry_hdr)))
                except (TypeError, ValueError):
                    retry_after = 25

                response.close()
                raise StreamRateLimitError("Rate limit", retry_after)

            if response.status_code in (502, 503, 504):
                status_code = response.status_code
                response.close()

                if attempt < attempts:
                    delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                    time.sleep(delay)
                    continue

                raise requests.HTTPError(
                    f"{status_code} Server Error for url: {url}"
                )

            if response.status_code in (401, 402, 403, 500):
                status_code = response.status_code
                response.close()

                if attempt < 2:
                    time.sleep(0.4)
                    continue

                raise requests.HTTPError(
                    f"{status_code} Server Error for url: {url}"
                )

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
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": clean_msg
                },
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
# MESAJ TELEGRAM
# =====================================================
def send_pre_signal_pair_alert(
    symbol,
    payout,
    entry_time_str,
    sec_left,
    direction,
    rsi_val
):
    display_pair = format_display_pair(symbol)

    msg = (
        f"⚡ PREPARE ({direction} | RSI: {rsi_val:.1f}): "
        f"{display_pair} ({payout:.0f}%)\n"
        f"⏳ Siyal final nan ~{sec_left}s "
        f"({entry_time_str} UTC-5)"
    )

    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    display_pair = format_display_pair(symbol)

    msg = (
        f"❌ ANILE: {display_pair} ({direction}) "
        f"— Pa konfime nan dènye segonn"
    )

    return send_telegram_fn(msg)


def format_signal_message(
    pair,
    payout,
    entry_time_str,
    signal_data,
    entry_quote=None
):
    display_pair = format_display_pair(pair)

    emoji = "🟢" if signal_data["direction"] == "CALL" else "🔴"

    quote_str = (
        format_price(entry_quote)
        if entry_quote is not None
        else format_price(signal_data["ref_quote"])
    )

    trend_label = (
        "Haussier"
        if signal_data["direction"] == "CALL"
        else "Baissier"
    )

    return (
        f"🤖 {VERSION} — SIGNAL\n"
        f"{emoji} {signal_data['direction']} | "
        f"{display_pair} (Payout: {payout:.0f}%)\n"
        f"📊 Konfyans: {signal_data['win_prob']}% | "
        f"{signal_data['passed_rules']}/"
        f"{signal_data['total_rules']} estrateji "
        f"({signal_data['reason']})\n"
        f"📈 Tandans: {trend_label} "
        f"(ADX: {signal_data['adx']:.1f}) | "
        f"RSI: {signal_data['rsi']:.1f}\n"
        f"🎯 Kot: {quote_str}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)"
    )


def handle_otcharts_60s_result(
    pair,
    payout,
    is_win,
    entry_quote,
    exit_quote,
    send_fn
):
    display_pair = format_display_pair(pair)

    if is_win:
        msg = (
            f"✅ WIN | {display_pair} (+{payout:.0f}%) | "
            f"{format_price(entry_quote)} → "
            f"{format_price(exit_quote)}"
        )
    else:
        register_loss(pair)

        msg = (
            f"❌ LOSS (Pòz 30m) | {display_pair} | "
            f"{format_price(entry_quote)} → "
            f"{format_price(exit_quote)}"
        )

    send_fn(msg)


# =====================================================
# KALKIL ENDIKATÈ (EMA, RSI, ADX)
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
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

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

        plus_dm = (
            up_move
            if (up_move > down_move and up_move > 0.0)
            else 0.0
        )

        minus_dm = (
            down_move
            if (down_move > up_move and down_move > 0.0)
            else 0.0
        )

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

        return (
            0.0
            if di_sum <= 1e-12
            else 100.0 * abs(p_di - m_di) / di_sum
        )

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
        adx_val = (
            (adx_val * (period - 1)) + dx_vals[pos]
        ) / period

        out[dx_indices[pos]] = adx_val

    return out


# =====================================================
# 4 ESTRATEJI YO (MINIMÒM 3/4)
# =====================================================
def compute_four_strategy_votes(
    window,
    rsi,
    prev_rsi,
    adx,
    ema20,
    ema50
):
    c_curr = window[-1]
    c_prev = window[-2]
    price = c_curr["close"]

    auto_chart = None

    if (
        price > ema20 > ema50
        and c_curr["close"] > c_curr["open"]
        and rsi >= 48.0
    ):
        auto_chart = "CALL"

    elif (
        price < ema20 < ema50
        and c_curr["close"] < c_curr["open"]
        and rsi <= 52.0
    ):
        auto_chart = "PUT"

    levels_plus = None

    recent_10 = (
        window[-12:-2]
        if len(window) >= 12
        else window[:-2]
    )

    if recent_10:
        swing_high = max(c["high"] for c in recent_10)
        swing_low = min(c["low"] for c in recent_10)

        broke_up_prev = c_prev["close"] > swing_high
        broke_down_prev = c_prev["close"] < swing_low

        if (
            broke_up_prev
            and c_curr["close"] > c_curr["open"]
            and c_curr["close"] >= c_prev["close"]
            and price > ema50
        ):
            levels_plus = "CALL"

        elif (
            broke_down_prev
            and c_curr["close"] < c_curr["open"]
            and c_curr["close"] <= c_prev["close"]
            and price < ema50
        ):
            levels_plus = "PUT"

        elif (
            c_curr["low"] <= swing_low
            and c_curr["close"] > c_curr["open"]
            and price > ema50
        ):
            levels_plus = "CALL"

        elif (
            c_curr["high"] >= swing_high
            and c_curr["close"] < c_curr["open"]
            and price < ema50
        ):
            levels_plus = "PUT"

    poc_30 = None

    win_30 = (
        window[-31:-1]
        if len(window) >= 31
        else window[:-1]
    )

    if win_30:
        mid_30 = (
            max(c["high"] for c in win_30)
            + min(c["low"] for c in win_30)
        ) / 2.0

        if (
            price >= mid_30
            and rsi > prev_rsi
            and price > ema20
        ):
            poc_30 = "CALL"

        elif (
            price <= mid_30
            and rsi < prev_rsi
            and price < ema20
        ):
            poc_30 = "PUT"

    poc_120 = None

    win_120 = (
        window[-121:-1]
        if len(window) >= 121
        else window[:-1]
    )

    if win_120 and adx >= ADX_MIN:
        mid_120 = (
            max(c["high"] for c in win_120)
            + min(c["low"] for c in win_120)
        ) / 2.0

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


def calc_real_confidence(adx, rsi, direction, votes_count):
    adx_bonus = min(
        4.0,
        max(0.0, (adx - ADX_MIN) * 0.35)
    )

    if direction == "CALL":
        rsi_bonus = (
            max(0.0, 12.0 - abs(rsi - 55.0)) * 0.2
        )
    else:
        rsi_bonus = (
            max(0.0, 12.0 - abs(rsi - 45.0)) * 0.2
        )

    multi_bonus = {
        3: 3.5,
        4: 6.0
    }.get(votes_count, 0.0)

    score = 86.0 + adx_bonus + rsi_bonus + multi_bonus

    return min(
        97,
        max(MIN_CONFIDENCE, int(round(score)))
    )


def evaluate_four_strategies(
    window,
    votes_4,
    rsi,
    prev_rsi,
    adx,
    ema20,
    ema50,
    symbol=None,
    next_candle_time=None
):
    if len(window) < MIN_CANDLES:
        return None, "not_enough_candles"

    if symbol is not None and next_candle_time is not None:
        allowed, reason = can_send_signal(
            symbol,
            next_candle_time,
            commit=False
        )

        if not allowed:
            return None, reason

    if None in (rsi, prev_rsi, adx, ema20, ema50):
        return None, "indicators_unavailable"

    c_curr = window[-1]
    c_prev = window[-2]
    price = c_curr["close"]

    if price <= 1e-12:
        return None, "invalid_price"

    ema_gap = abs(ema20 - ema50) / price

    if adx < ADX_MIN or ema_gap < EMA_GAP_MIN:
        return None, (
            f"weak_market (adx={adx:.1f}, "
            f"gap={ema_gap:.6f})"
        )

    recent_sr = (
        window[-(SR_LOOKBACK + 2):-2]
        if len(window) >= SR_LOOKBACK + 2
        else window[:-2]
    )

    if recent_sr:
        prev_high = max(c["high"] for c in recent_sr)
        prev_low = min(c["low"] for c in recent_sr)

        if (
            c_prev["close"] > prev_high
            and not (
                c_curr["close"] > c_curr["open"]
                and c_curr["close"] >= c_prev["close"]
            )
        ):
            return None, "waiting_bullish_breakout_confirmation"

        if (
            c_prev["close"] < prev_low
            and not (
                c_curr["close"] < c_curr["open"]
                and c_curr["close"] <= c_prev["close"]
            )
        ):
            return None, "waiting_bearish_breakout_confirmation"

    call_votes = sum(
        1 for v in votes_4.values() if v == "CALL"
    )

    put_votes = sum(
        1 for v in votes_4.values() if v == "PUT"
    )

    diag = (
        f"P={price:.6f} EMA20={ema20:.6f} "
        f"EMA50={ema50:.6f} RSI={rsi:.1f} "
        f"ADX={adx:.1f} V4=({call_votes}C/{put_votes}P)"
    )

    if (
        call_votes > put_votes
        and call_votes >= MIN_STRATEGY_VOTES
        and CALL_RSI_MIN <= rsi <= CALL_RSI_MAX
    ):
        conf = calc_real_confidence(
            adx,
            rsi,
            "CALL",
            call_votes
        )

        if conf < MIN_CONFIDENCE:
            return None, (
                f"{diag} conf_below_{MIN_CONFIDENCE} ({conf}%)"
            )

        active_names = [
            k for k, v in votes_4.items()
            if v == "CALL"
        ]

        return {
            "direction": "CALL",
            "reason": "+".join(active_names),
            "ema20": ema20,
            "ema50": ema50,
            "rsi": rsi,
            "adx": adx,
            "votes_4": votes_4,
            "win_prob": conf,
            "passed_rules": call_votes,
            "total_rules": 4,
            "ref_quote": price,
            "candle_time": c_curr["time"]
        }, f"{diag} CALL_OK ({conf}%)"

    if (
        put_votes > call_votes
        and put_votes >= MIN_STRATEGY_VOTES
        and PUT_RSI_MIN <= rsi <= PUT_RSI_MAX
    ):
        conf = calc_real_confidence(
            adx,
            rsi,
            "PUT",
            put_votes
        )

        if conf < MIN_CONFIDENCE:
            return None, (
                f"{diag} conf_below_{MIN_CONFIDENCE} ({conf}%)"
            )

        active_names = [
            k for k, v in votes_4.items()
            if v == "PUT"
        ]

        return {
            "direction": "PUT",
            "reason": "+".join(active_names),
            "ema20": ema20,
            "ema50": ema50,
            "rsi": rsi,
            "adx": adx,
            "votes_4": votes_4,
            "win_prob": conf,
            "passed_rules": put_votes,
            "total_rules": 4,
            "ref_quote": price,
            "candle_time": c_curr["time"]
        }, f"{diag} PUT_OK ({conf}%)"

    return None, f"{diag} no_setup"


def evaluate_candles(
    candles,
    symbol=None,
    next_candle_time=None
):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    window = candles[-100:] if len(candles) >= 100 else candles
    closes = [c["close"] for c in window]

    ema20_vals = calc_ema_aligned(
        closes,
        EMA_FAST_PERIOD
    )

    ema50_vals = calc_ema_aligned(
        closes,
        EMA_PERIOD
    )

    rsi_vals = calc_rsi_aligned(
        closes,
        RSI_PERIOD
    )

    adx_series = calc_adx_series(
        window,
        ADX_PERIOD
    )

    rsi_val = rsi_vals[-1]
    prev_rsi_val = (
        rsi_vals[-2]
        if len(rsi_vals) >= 2
        else None
    )

    adx_val = adx_series[-1]
    ema20_val = ema20_vals[-1]
    ema50_val = ema50_vals[-1]

    if None in (
        rsi_val,
        prev_rsi_val,
        adx_val,
        ema20_val,
        ema50_val
    ):
        return None, "indicators_unavailable"

    votes_4 = compute_four_strategy_votes(
        window,
        rsi_val,
        prev_rsi_val,
        adx_val,
        ema20_val,
        ema50_val
    )

    return evaluate_four_strategies(
        window,
        votes_4=votes_4,
        rsi=rsi_val,
        prev_rsi=prev_rsi_val,
        adx=adx_val,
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

    clean_hist = [
        c for c in hist
        if c["time"] < current_bar["time"]
    ]

    return clean_hist[-(CANDLE_LIMIT - 1):] + [live_bar]


def score_setup_quality(candles):
    if not candles or len(candles) < MIN_CANDLES:
        return 0.0

    sig, _ = evaluate_candles(candles)

    score = 10.0

    if sig is not None:
        score += (
            40.0
            + (sig["passed_rules"] * 12.0)
            + (sig["win_prob"] - MIN_CONFIDENCE)
        )

    window = candles[-80:] if len(candles) >= 80 else candles

    adx_series = calc_adx_series(
        window,
        ADX_PERIOD
    )

    adx_val = adx_series[-1]

    if adx_val is not None and adx_val >= ADX_MIN:
        score += min(15.0, adx_val - ADX_MIN)

    return round(score, 2)


# =====================================================
# DATA & STREAMING OTCHARTS
# =====================================================
def get_eligible_symbols():
    data = api_get(
        "/v1/symbols",
        params={"venue": VENUE}
    )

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

        eligible.append({
            "symbol": symbol,
            "payout": payout
        })

    eligible.sort(
        key=lambda x: (-x["payout"], x["symbol"])
    )

    return eligible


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

    return (
        parsed[-CANDLE_LIMIT:]
        if len(parsed) >= MIN_CANDLES
        else []
    )


def download_all_histories(eligible):
    histories = {}
    ranked = []

    log(
        f"Scanning {len(eligible)} OTC pairs "
        f"(payout >= {MIN_PAYOUT:.0f}%, "
        f"votes >= {MIN_STRATEGY_VOTES}/4, "
        f"conf >= {MIN_CONFIDENCE}%)..."
    )

    def fetch_and_score(item):
        candles = get_candles(item["symbol"])

        setup_score = (
            score_setup_quality(candles)
            if candles
            else 0.0
        )

        enriched = dict(item)
        enriched["setup_score"] = setup_score

        return enriched, candles

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {
            executor.submit(fetch_and_score, item): item
            for item in eligible
        }

        for future in as_completed(futures):
            try:
                enriched, candles = future.result()

                if candles:
                    histories[enriched["symbol"]] = candles
                    ranked.append(enriched)

            except Exception:
                pass

    ranked.sort(
        key=lambda x: (
            -x["setup_score"],
            -x["payout"],
            x["symbol"]
        )
    )

    return histories, ranked


def refresh_ranked_pairs(eligible, histories):
    ranked = []

    for item in eligible:
        sym = item["symbol"]

        if not is_pair_allowed(
            sym,
            payout=item["payout"]
        ):
            continue

        candles = get_candles(sym) or histories.get(sym)

        if candles:
            histories[sym] = candles

            enriched = dict(item)
            enriched["setup_score"] = score_setup_quality(candles)

            ranked.append(enriched)

    ranked.sort(
        key=lambda x: (
            -x["setup_score"],
            -x["payout"],
            x["symbol"]
        )
    )

    return ranked if ranked else None


def finalize_pending_trade(pending, last_prices):
    sym = pending["symbol"]
    entry_price = pending["entry_price"]

    exit_price = (
        pending["last_price"]
        if pending["last_price"] is not None
        else last_prices.get(sym)
    )

    if entry_price is not None and exit_price is not None:
        is_win = (
            (
                pending["direction"] == "CALL"
                and exit_price > entry_price
            )
            or (
                pending["direction"] == "PUT"
                and exit_price < entry_price
            )
        )

        handle_otcharts_60s_result(
            sym,
            pending["payout"],
            is_win,
            entry_price,
            exit_price,
            send_telegram_fn
        )

        log(
            f"{sym}: 60s result -> "
            f"{'WIN' if is_win else 'LOSS'}. Stopping bot."
        )

    else:
        log(f"{sym}: Missing entry/exit tick. Stopping bot.")


# =====================================================
# SELEKSYON PI BON KANDIDA A
# =====================================================
def candidate_rank(candidate):
    """
    Pi bon kandida a klase dapre:
    1. Kantite estrateji ki dakò (4 pi bon pase 3).
    2. Konfyans.
    3. ADX.
    4. Payout.
    5. Setup score istorik.
    """
    sig = candidate["signal_data"]

    return (
        sig["passed_rules"],
        sig["win_prob"],
        sig["adx"],
        candidate["payout"],
        candidate.get("setup_score", 0.0)
    )


def run_live_stream(
    monitored,
    histories,
    current_bars,
    deadline
):
    symbols = [
        item["symbol"]
        for item in monitored
    ]

    payout_map = {
        item["symbol"]: item["payout"]
        for item in monitored
    }

    setup_score_map = {
        item["symbol"]: item.get("setup_score", 0.0)
        for item in monitored
    }

    params = {
        "venue": VENUE,
        "symbol": ",".join(symbols)
    }

    log(
        f"Streaming {len(symbols)} pairs: "
        f"{', '.join(symbols)}"
    )

    response = api_get(
        "/v1/stream",
        params=params,
        stream=True
    )

    connected_symbols = set()
    last_prices = {}
    signals_sent = 0

    # Kandida yo klase pa bouji.
    prepare_candidates = {}

    # Lis pè ki deja pase nan evalyasyon pou bouji a.
    prepare_evaluated = {}

    # Anpeche plis pase yon PREPARE pou menm bouji a.
    prepared_bars = set()

    # Sèl kandida ki gen dwa rive nan verifikasyon final.
    candidate_alert = None

    last_eval_by_sym = {}
    active_trade = None
    event_name = ""

    def cancel_selected_candidate(reason):
        nonlocal candidate_alert

        if candidate_alert is None:
            return

        sym = candidate_alert["symbol"]
        direction = candidate_alert["direction"]

        log(
            f"{sym}: Candidate cancelled ({reason})."
        )

        if candidate_alert.get("pre_sent"):
            send_cancelled_pair_alert(sym, direction)

        candidate_alert = None

    def select_best_candidate(bar_time, sec_left):
        nonlocal candidate_alert

        if candidate_alert is not None:
            return

        if bar_time in prepared_bars:
            return

        candidates = prepare_candidates.get(bar_time, {})

        if not candidates:
            prepared_bars.add(bar_time)
            log(
                f"No valid PREPARE candidate for candle {bar_time}."
            )
            return

        best = max(
            candidates.values(),
            key=candidate_rank
        )

        sym = best["symbol"]
        payout = best["payout"]
        signal_data = best["signal_data"]

        entry_ts = compute_utc5_entry_timestamp(bar_time)

        entry_time_str = datetime.fromtimestamp(
            entry_ts,
            tz=USER_TZ
        ).strftime("%I:%M:%S %p")

        prepared_bars.add(bar_time)

        candidate_alert = {
            "symbol": sym,
            "bar_time": bar_time,
            "direction": signal_data["direction"],
            "signal_data": signal_data,
            "payout": payout,
            "ts": time.time(),
            "pre_sent": False,
            "final_verified": False
        }

        log(
            f"BEST CANDIDATE: {sym} "
            f"{signal_data['direction']} | "
            f"votes={signal_data['passed_rules']}/4 | "
            f"confidence={signal_data['win_prob']}% | "
            f"ADX={signal_data['adx']:.1f} | "
            f"payout={payout:.0f}%"
        )

        pre_ok = send_pre_signal_pair_alert(
            sym,
            payout,
            entry_time_str,
            max(1, int(round(sec_left))),
            signal_data["direction"],
            signal_data["rsi"]
        )

        if pre_ok:
            candidate_alert["pre_sent"] = True
            prepare_sent_candles.add(("BEST", bar_time))
            log(f"{sym}: SINGLE PREPARE sent.")
        else:
            log(
                f"{sym}: PREPARE delivery failed. "
                f"Only this selected pair can be retried."
            )

    def emit_final_signal(
        sym,
        bar_time,
        quote_price,
        sec_left,
        signal_data
    ):
        nonlocal signals_sent
        nonlocal active_trade
        nonlocal candidate_alert

        # Pa gen okenn lòt pè ki gen dwa voye SIGNAL.
        if candidate_alert is None:
            return False

        if (
            candidate_alert["symbol"] != sym
            or candidate_alert["bar_time"] != bar_time
        ):
            return False

        if signal_data["direction"] != candidate_alert["direction"]:
            return False

        payout = payout_map.get(sym, MIN_PAYOUT)

        if (
            payout < MIN_PAYOUT
            or signal_data["win_prob"] < MIN_CONFIDENCE
            or signal_data["passed_rules"] < MIN_STRATEGY_VOTES
        ):
            return False

        entry_ts = compute_utc5_entry_timestamp(bar_time)

        entry_time_str = datetime.fromtimestamp(
            entry_ts,
            tz=USER_TZ
        ).strftime("%I:%M:%S %p")

        allowed, reason = can_send_signal(
            sym,
            entry_ts,
            commit=False
        )

        if not allowed:
            log(
                f"{sym}: Blocked ({reason}) "
                f"for {entry_time_str}."
            )
            return False

        # Si PREPARE pa t rive, eseye voye li pou menm pè a.
        if not candidate_alert.get("pre_sent"):
            pre_ok = send_pre_signal_pair_alert(
                sym,
                payout,
                entry_time_str,
                max(1, int(round(sec_left))),
                signal_data["direction"],
                signal_data["rsi"]
            )

            if pre_ok:
                candidate_alert["pre_sent"] = True

            time.sleep(0.2)

        msg = format_signal_message(
            sym,
            payout,
            entry_time_str,
            signal_data,
            entry_quote=quote_price
        )

        if send_telegram_fn(msg):
            # Make commit only after Telegram accepts the SIGNAL.
            allowed, reason = can_send_signal(
                sym,
                entry_ts,
                commit=True
            )

            if not allowed:
                log(
                    f"{sym}: Signal commit blocked ({reason})."
                )
                return False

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

            log(
                f"{sym}: SENT FINAL {signal_data['direction']} "
                f"({signal_data['reason']}, "
                f"conf={signal_data['win_prob']}%) "
                f"-> {entry_time_str}"
            )

            candidate_alert = None
            return True

        return False

    try:
        for raw_line in response.iter_lines(
            decode_unicode=True,
            chunk_size=1
        ):
            now = datetime.now(USER_TZ).timestamp()

            if active_trade is not None:
                if (
                    active_trade["entry_price"] is None
                    and now >= active_trade["entry_time"] + 2.0
                    and active_trade["last_price"] is not None
                ):
                    active_trade["entry_price"] = (
                        active_trade["last_price"]
                    )

                if now >= active_trade["expiry_time"] + 2.0:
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
                and should_rescan_pairs(has_recent_signal=False)
            ):
                log("Refreshing pairs dynamically...")
                return "rescan"

            if active_trade is None and now >= deadline:
                log("Scan window ended with no signal.")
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

                log(
                    "Connected: "
                    + ", ".join(sorted(connected_symbols))
                )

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

                    if (
                        active_trade["entry_price"] is None
                        and feed_time >= active_trade["entry_time"]
                    ):
                        active_trade["entry_price"] = price

                if (
                    feed_time >= active_trade["expiry_time"]
                    or now >= active_trade["expiry_time"] + 2.0
                ):
                    finalize_pending_trade(
                        active_trade,
                        last_prices
                    )
                    return "stop"

                continue

            bucket = (
                feed_time // TIMEFRAME
            ) * TIMEFRAME

            if symbol not in current_bars:
                hist = histories.get(symbol, [])

                matching = [
                    c for c in hist
                    if c["time"] == bucket
                ]

                histories[symbol] = [
                    c for c in hist
                    if c["time"] < bucket
                ]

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
                        "time": bucket,
                        "open": price,
                        "high": price,
                        "low": price,
                        "close": price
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

                # Si kandida chwazi a rive nan fèmti bouji a,
                # verifye menm pè sa a sèlman.
                if (
                    candidate_alert is not None
                    and candidate_alert["symbol"] == symbol
                    and candidate_alert["bar_time"] == clean_bar["time"]
                ):
                    if not candidate_alert.get("final_verified"):
                        closed_window = histories[symbol][-CANDLE_LIMIT:]

                        next_candle_ts = compute_utc5_entry_timestamp(
                            clean_bar["time"]
                        )

                        sig_closed, diag_closed = evaluate_candles(
                            closed_window,
                            symbol=symbol,
                            next_candle_time=next_candle_ts
                        )

                        if (
                            sig_closed
                            and sig_closed["direction"]
                            == candidate_alert["direction"]
                        ):
                            candidate_alert["final_verified"] = True

                            if emit_final_signal(
                                symbol,
                                clean_bar["time"],
                                clean_bar["close"],
                                1,
                                sig_closed
                            ):
                                active_trade["entry_price"] = price

                        else:
                            log(
                                f"{symbol}: Not confirmed at close "
                                f"({diag_closed})."
                            )

                            cancel_selected_candidate(
                                "not_confirmed_at_close"
                            )

                # Netwaye done evalyasyon ansyen bouji a.
                prepare_candidates.pop(clean_bar["time"], None)
                prepare_evaluated.pop(clean_bar["time"], None)

                current_bars[symbol] = {
                    "time": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price
                }

                continue

            else:
                current["high"] = max(current["high"], price)
                current["low"] = min(current["low"], price)
                current["close"] = price

            seconds_left_in_bar = (
                current["time"] + TIMEFRAME
            ) - feed_time

            # =================================================
            # PREPARE SCANNER — RANMASE KANDIDA YO
            # =================================================
            if (
                0.0 < seconds_left_in_bar <= PRE_ALERT_MAX
                and candidate_alert is None
                and current["time"] not in prepared_bars
            ):
                if now - last_eval_by_sym.get(symbol, 0.0) >= 2.0:
                    last_eval_by_sym[symbol] = now

                    window = build_live_window(
                        symbol,
                        histories,
                        current
                    )

                    if len(window) >= MIN_CANDLES:
                        entry_ts = compute_utc5_entry_timestamp(
                            current["time"]
                        )

                        signal_data, diag = evaluate_candles(
                            window,
                            symbol=symbol,
                            next_candle_time=entry_ts
                        )

                        # Evalyasyon kandida pou pè sa a.
                        if signal_data:
                            payout = payout_map.get(
                                symbol,
                                MIN_PAYOUT
                            )

                            if (
                                payout >= MIN_PAYOUT
                                and signal_data["win_prob"] >= MIN_CONFIDENCE
                                and signal_data["passed_rules"]
                                >= MIN_STRATEGY_VOTES
                            ):
                                prepare_candidates.setdefault(
                                    current["time"],
                                    {}
                                )[symbol] = {
                                    "symbol": symbol,
                                    "bar_time": current["time"],
                                    "direction": signal_data["direction"],
                                    "signal_data": signal_data,
                                    "payout": payout,
                                    "setup_score": setup_score_map.get(
                                        symbol,
                                        0.0
                                    )
                                }

                                log(
                                    f"{symbol}: Candidate "
                                    f"{signal_data['direction']} | "
                                    f"{signal_data['passed_rules']}/4 | "
                                    f"{signal_data['win_prob']}% | "
                                    f"ADX={signal_data['adx']:.1f}"
                                )

                        else:
                            # Si setup la disparèt, retire ansyen kandida pè sa a.
                            prepare_candidates.setdefault(
                                current["time"],
                                {}
                            ).pop(symbol, None)

                        # Make note that this pair was evaluated
                        # during the final PREPARE selection window.
                        if seconds_left_in_bar <= PRE_ALERT_MIN:
                            prepare_evaluated.setdefault(
                                current["time"],
                                set()
                            ).add(symbol)

            # =================================================
            # CHWAZI YON SÈL PI BON PÈ
            # Nou tann tout pè yo evalye si sa posib.
            # Si tan an rive 3 segonn, nou chwazi pi bon
            # kandida ki disponib la.
            # =================================================
            if (
                candidate_alert is None
                and current["time"] not in prepared_bars
                and 0.0 < seconds_left_in_bar <= PRE_ALERT_MIN
            ):
                evaluated = prepare_evaluated.get(
                    current["time"],
                    set()
                )

                all_pairs_checked = all(
                    sym in evaluated
                    for sym in symbols
                )

                selection_deadline_reached = (
                    seconds_left_in_bar <= CONFIRM_WINDOW_MAX
                )

                if all_pairs_checked or selection_deadline_reached:
                    select_best_candidate(
                        current["time"],
                        seconds_left_in_bar
                    )

            # =================================================
            # RETRY PREPARE — MENM PÈ CHWAZI A SÈLMAN
            # =================================================
            if (
                candidate_alert is not None
                and candidate_alert["symbol"] == symbol
                and candidate_alert["bar_time"] == current["time"]
                and not candidate_alert.get("pre_sent")
                and seconds_left_in_bar > CONFIRM_WINDOW_MAX
            ):
                if now - candidate_alert["ts"] >= 1.5:
                    entry_ts = compute_utc5_entry_timestamp(
                        current["time"]
                    )

                    entry_time_str = datetime.fromtimestamp(
                        entry_ts,
                        tz=USER_TZ
                    ).strftime("%I:%M:%S %p")

                    retry_ok = send_pre_signal_pair_alert(
                        symbol,
                        candidate_alert["payout"],
                        entry_time_str,
                        max(1, int(round(seconds_left_in_bar))),
                        candidate_alert["direction"],
                        candidate_alert["signal_data"]["rsi"]
                    )

                    candidate_alert["ts"] = now

                    if retry_ok:
                        candidate_alert["pre_sent"] = True
                        prepare_sent_candles.add(
                            ("BEST", current["time"])
                        )

            # =================================================
            # FINAL CONFIRMATION — PÈ CHWAZI A SÈLMAN
            # =================================================
            is_selected_pair = (
                candidate_alert is not None
                and candidate_alert["symbol"] == symbol
                and candidate_alert["bar_time"] == current["time"]
            )

            if (
                is_selected_pair
                and CONFIRM_WINDOW_MIN <= seconds_left_in_bar
                <= CONFIRM_WINDOW_MAX
                and not candidate_alert.get("final_verified")
            ):
                window = build_live_window(
                    symbol,
                    histories,
                    current
                )

                if len(window) >= MIN_CANDLES:
                    entry_ts = compute_utc5_entry_timestamp(
                        current["time"]
                    )

                    signal_data, diag = evaluate_candles(
                        window,
                        symbol=symbol,
                        next_candle_time=entry_ts
                    )

                    # Direksyon an dwe rete menm jan ak PREPARE la.
                    if (
                        signal_data
                        and signal_data["direction"]
                        == candidate_alert["direction"]
                        and signal_data["passed_rules"]
                        >= MIN_STRATEGY_VOTES
                        and signal_data["win_prob"]
                        >= MIN_CONFIDENCE
                    ):
                        candidate_alert["final_verified"] = True

                        log(
                            f"{symbol}: FINAL CONFIRMED "
                            f"{signal_data['direction']} "
                            f"({signal_data['passed_rules']}/4, "
                            f"{signal_data['win_prob']}%)."
                        )

                        emit_final_signal(
                            symbol,
                            current["time"],
                            price,
                            seconds_left_in_bar,
                            signal_data
                        )

                    elif seconds_left_in_bar <= 1.0:
                        candidate_alert["final_verified"] = True

                        log(
                            f"{symbol}: FINAL REJECTED "
                            f"({diag})."
                        )

                        cancel_selected_candidate(
                            "final_confirmation_failed"
                        )

    finally:
        response.close()

    return (
        "stop"
        if signals_sent >= MAX_SIGNALS_PER_RUN
        else "reconnect"
    )


def fetch_eligible_with_retry(deadline):
    while True:
        try:
            return get_eligible_symbols()

        except Exception as e:
            remaining = (
                deadline
                - datetime.now(USER_TZ).timestamp()
            )

            if remaining <= 3.0:
                raise

            wait_sec = min(
                4.0,
                max(1.0, remaining - 1.0)
            )

            log(
                f"Symbols fetch failed ({e}). "
                f"Retrying in {wait_sec:.1f}s..."
            )

            time.sleep(wait_sec)


def main():
    log(f"{VERSION} starting...")

    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Credentials missing!")
        sys.exit(1)

    deadline = (
        datetime.now(USER_TZ).timestamp()
        + MAX_WAIT_SECONDS
    )

    try:
        eligible = fetch_eligible_with_retry(deadline)

    except Exception as e:
        log(f"Unable to load eligible symbols: {e}")
        sys.exit(0)

    if not eligible:
        log(
            f"No pairs >= {MIN_PAYOUT:.0f}% "
            f"payout open right now."
        )
        sys.exit(0)

    histories, ranked = download_all_histories(eligible)

    if not ranked:
        log("No candle history available.")
        sys.exit(0)

    active_limit = min(
        MAX_STREAM_PAIRS,
        len(ranked)
    )

    current_bars = {}
    reconnects = 0

    while datetime.now(USER_TZ).timestamp() < deadline:
        stream_subset = ranked[:active_limit]

        try:
            status = run_live_stream(
                stream_subset,
                histories,
                current_bars,
                deadline
            )

            if status in ("done", "stop"):
                log(f"{VERSION} finished.")
                sys.stdout.flush()
                os._exit(0)

            if status == "rescan":
                refreshed = refresh_ranked_pairs(
                    eligible,
                    histories
                )

                if refreshed:
                    ranked = refreshed
                    current_bars.clear()

                    active_limit = min(
                        MAX_STREAM_PAIRS,
                        len(ranked)
                    )

                continue

            reconnects += 1

            if reconnects > MAX_RECONNECTS:
                break

            rem = (
                deadline
                - datetime.now(USER_TZ).timestamp()
            )

            time.sleep(
                min(5.0, max(1.5, rem))
            )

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

            rem = (
                deadline
                - datetime.now(USER_TZ).timestamp()
            )

            wait_sec = min(
                e.retry_after,
                max(0.0, rem)
            )

            if wait_sec <= 2:
                break

            time.sleep(wait_sec)

        except Exception as e:
            log(f"Stream error: {e}")

            reconnects += 1

            if reconnects > MAX_RECONNECTS:
                break

            rem = (
                deadline
                - datetime.now(USER_TZ).timestamp()
            )

            wait_sec = min(
                5.0,
                max(1.5, rem)
            )

            if wait_sec <= 1:
                break

            time.sleep(wait_sec)

    log(f"{VERSION} finished.")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
