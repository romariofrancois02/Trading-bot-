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
# ROMARIO PRO — 3-STAGE FUNNEL (11 NEW INSTRUCTIONS)
# Stage 1: 6_HMA16 (MANDATORY) + 1_KELTNER (MANDATORY, 2.0*ATR) + M5 HMA16
# Stage 2: Momentum >= 3/5 (AO, CMF, AROON, VORTEX, ELDER)
# Stage 3: DPO + FVG + BODY + Liquidity Sweep + Whipsaw + Wick Guards
# Rule: >= 7/10 votes, 0 contra votes, strongest signal wins, PREPARE ALWAYS FIRST
# M1 | EXPIRATION 60s | OTC (Manual alerts only)
# =====================================================

VERSION = "ROMARIO PRO 3-STAGE (7/10 + 0-CONTRA + KC2.0 + PREPARE-FIRST)"

BASE_URL = "https://otcharts.com"
VENUE = "otc"

TIMEFRAME = 60
M5_TIMEFRAME = 300
EXPIRATION = 60

MIN_PAYOUT = 92.0
MAX_SIGNALS_PER_RUN = 1
MAX_WAIT_SECONDS = 580

MAX_STREAM_PAIRS = 5
MAX_RECONNECTS = 5
RESCAN_INTERVAL = 120

CANDLE_LIMIT = 150
MIN_CANDLES = 85
M5_CANDLE_LIMIT = 80

MIN_NEW_VOTES = 7
TOTAL_NEW_VOTES = 10
MIN_STAGE2_MOMENTUM = 3

KC_MULT = 2.0
REQUIRE_MANDATORY_CMF = False
WHIPSAW_LOOKBACK = 4
EXHAUSTION_WICK_RATIO = 1.6

SKIP_SYMBOLS = {"LBPUSD_otc", "LBPUSD-OTC", "LBPUSD-otc"}

PRE_ALERT_MAX = 20.0
PRE_ALERT_MIN = 10.0

CONFIRM_WINDOW_MAX = 3.0
CONFIRM_WINDOW_MIN = 2.0
MIN_CONFIRM_HITS = 2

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


class StreamRateLimitError(Exception):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


class StreamBadRequestError(Exception):
    pass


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
            "User-Agent": "RomarioPro-3Stage/7.3",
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


def send_pre_signal_pair_alert(symbol, payout, entry_time_str, sec_left, direction, strength_score):
    msg = (
        f"⚡ PREPARE {direction}: {format_display_pair(symbol)} ({payout:.0f}%)\n"
        f"💪 Fòs: {strength_score:.1f} | 3-Stage Funnel ok (pi bon an)\n"
        f"Antre prevwa: {entry_time_str} UTC-5 | {int(max(1, sec_left))}s rete"
    )
    return send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, direction):
    return send_telegram_fn(
        f"❌ ANILE: {format_display_pair(symbol)} ({direction}) — kondisyon 3-Stage pa konfime oswa yon pi bon siyal parèt."
    )


def format_signal_message(pair, payout, entry_time_str, signal_data, entry_quote=None):
    direction = signal_data["direction"]
    emoji = "🟢" if direction == "CALL" else "🔴"
    quote = entry_quote if entry_quote is not None else signal_data["ref_quote"]
    votes = signal_data["votes"]
    vote_text = " | ".join(f"{k}:{v or '-'}" for k, v in votes.items())

    return (
        f"🤖 {VERSION}\n"
        f"{emoji} {direction} | {format_display_pair(pair)} (Payout: {payout:.0f}%)\n"
        f"💪 Fòs siyal: {signal_data['strength_score']:.1f}\n"
        f"🎯 Win rate estimasyon: {signal_data['win_prob']}% ({signal_data['signal_grade']})\n"
        f"📊 Vòt dakò: {signal_data['passed_rules']}/{TOTAL_NEW_VOTES} (0 kontrè)\n"
        f"🧭 {vote_text}\n"
        f"⚡ HMA16 M1: {format_price(signal_data['hma16'])}\n"
        f"📈 M5 HMA16: {format_price(signal_data['m5_hma16']) if signal_data['m5_hma16'] is not None else 'N/A'}\n"
        f"🎯 Kot referans: {format_price(quote)}\n"
        f"⏭️ Next Candle: {entry_time_str} (60s | UTC-5)\n"
        f"⚠️ Siyal teknik, pa garanti WIN. Verifye sou demo."
    )


def handle_trade_result(pair, payout, is_win, entry_price, exit_price):
    display = format_display_pair(pair)
    if is_win:
        msg = f"✅ WIN (estimasyon pri) | {display} | {format_price(entry_price)} → {format_price(exit_price)}"
    else:
        register_loss(pair)
        msg = f"❌ LOSS (estimasyon pri) | {display} | {format_price(entry_price)} → {format_price(exit_price)} | Pè a an poz 30 minit"
    send_telegram_fn(msg)


# =====================================================
# 3-STAGE FUNNEL ENGINE
# =====================================================

def wma(series, period):
    weights = np.arange(1, period + 1, dtype=float)
    w_sum = weights.sum()
    return series.rolling(period).apply(lambda x: np.dot(x, weights) / w_sum, raw=True)


def hma(series, period=16):
    half_len = max(1, int(period / 2))
    sqrt_len = max(1, int(np.sqrt(period)))
    raw_hma = 2.0 * wma(series, half_len) - wma(series, period)
    return wma(raw_hma, sqrt_len)


def compute_true_range(df):
    high, low, close = df["high"], df["low"], df["close"]
    return pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)


def compute_atr(df, period=14):
    return compute_true_range(df).rolling(period).mean()


def candles_to_df(candles):
    if not candles:
        return pd.DataFrame()
    df = pd.DataFrame(candles)
    for col in ("open", "high", "low", "close", "volume"):
        if col not in df.columns:
            df[col] = 1.0 if col == "volume" else 0.0
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return df


def build_m5_df_from_m1(df_m1):
    if df_m1 is None or len(df_m1) < 30 or "time" not in df_m1.columns:
        return None
    temp = df_m1.copy()
    temp["bucket"] = (temp["time"] // M5_TIMEFRAME) * M5_TIMEFRAME
    grouped = temp.groupby("bucket", as_index=False).agg(
        time=("bucket", "first"),
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    return grouped if len(grouped) >= 20 else None


def is_whipsaw_flip(candles, lookback=4):
    if len(candles) < lookback + 1:
        return False
    dirs = [
        "G" if c["close"] > c["open"] else ("R" if c["close"] < c["open"] else "F")
        for c in candles[-lookback:]
    ]
    return all(dirs[i] != dirs[i - 1] and dirs[i] != "F" for i in range(1, len(dirs)))


def has_exhaustion_wick(candle, direction, ratio=1.6):
    body = max(abs(candle["close"] - candle["open"]), 1e-9)
    lower_wick = min(candle["open"], candle["close"]) - candle["low"]
    upper_wick = candle["high"] - max(candle["open"], candle["close"])
    if direction == "PUT" and lower_wick > body * ratio:
        return True
    if direction == "CALL" and upper_wick > body * ratio:
        return True
    return False


def compute_votes(df_m1):
    close = df_m1["close"]
    high = df_m1["high"]
    low = df_m1["low"]
    vol = (
        df_m1["volume"]
        if "volume" in df_m1.columns and df_m1["volume"].sum() > 0
        else pd.Series(1.0, index=df_m1.index)
    )
    price = float(close.iloc[-1])
    votes = {}

    # 1. KELTNER (2.0 * ATR)
    kc_mid = close.ewm(span=20, adjust=False).mean().iloc[-1]
    kc_atr = compute_atr(df_m1, 10).iloc[-1]
    if pd.notna(kc_mid) and pd.notna(kc_atr):
        if kc_mid < price < (kc_mid + KC_MULT * kc_atr):
            votes["1_KELTNER"] = "CALL"
        elif (kc_mid - KC_MULT * kc_atr) < price < kc_mid:
            votes["1_KELTNER"] = "PUT"
        else:
            votes["1_KELTNER"] = None
    else:
        votes["1_KELTNER"] = None

    # 2. AO
    mp = (high + low) / 2.0
    ao = mp.rolling(5).mean() - mp.rolling(34).mean()
    if pd.notna(ao.iloc[-1]) and pd.notna(ao.iloc[-2]):
        if ao.iloc[-1] > 0 and ao.iloc[-1] > ao.iloc[-2]:
            votes["2_AO"] = "CALL"
        elif ao.iloc[-1] < 0 and ao.iloc[-1] < ao.iloc[-2]:
            votes["2_AO"] = "PUT"
        else:
            votes["2_AO"] = None
    else:
        votes["2_AO"] = None

    # 3. CMF
    mf_mult = ((close - low) - (high - close)) / ((high - low) + 1e-9)
    cmf = (mf_mult * vol).rolling(20).sum() / (vol.rolling(20).sum() + 1e-9)
    if pd.notna(cmf.iloc[-1]):
        if cmf.iloc[-1] > 0.05:
            votes["3_CMF"] = "CALL"
        elif cmf.iloc[-1] < -0.05:
            votes["3_CMF"] = "PUT"
        else:
            votes["3_CMF"] = None
    else:
        votes["3_CMF"] = None

    # 4. AROON
    aroon_up = high.rolling(15).apply(lambda x: float(np.argmax(x)) / 14.0 * 100.0, raw=True).iloc[-1]
    aroon_down = low.rolling(15).apply(lambda x: float(np.argmin(x)) / 14.0 * 100.0, raw=True).iloc[-1]
    if pd.notna(aroon_up) and pd.notna(aroon_down):
        if aroon_up > 70 and aroon_down < 30:
            votes["4_AROON"] = "CALL"
        elif aroon_down > 70 and aroon_up < 30:
            votes["4_AROON"] = "PUT"
        else:
            votes["4_AROON"] = None
    else:
        votes["4_AROON"] = None

    # 5. VORTEX
    vm_plus = (high - low.shift(1)).abs().rolling(14).sum()
    vm_minus = (low - high.shift(1)).abs().rolling(14).sum()
    tr_sum = compute_true_range(df_m1).rolling(14).sum() + 1e-9
    vi_plus = (vm_plus / tr_sum).iloc[-1]
    vi_minus = (vm_minus / tr_sum).iloc[-1]
    if pd.notna(vi_plus) and pd.notna(vi_minus):
        if vi_plus > vi_minus and vi_plus > 1.0:
            votes["5_VORTEX"] = "CALL"
        elif vi_minus > vi_plus and vi_minus > 1.0:
            votes["5_VORTEX"] = "PUT"
        else:
            votes["5_VORTEX"] = None
    else:
        votes["5_VORTEX"] = None

    # 6. HMA16
    hma_series = hma(close, 16)
    hma16_val = float(hma_series.iloc[-1]) if pd.notna(hma_series.iloc[-1]) else None
    if hma16_val is not None and pd.notna(hma_series.iloc[-2]):
        if price > hma16_val and hma16_val > hma_series.iloc[-2]:
            votes["6_HMA16"] = "CALL"
        elif price < hma16_val and hma16_val < hma_series.iloc[-2]:
            votes["6_HMA16"] = "PUT"
        else:
            votes["6_HMA16"] = None
    else:
        votes["6_HMA16"] = None

    # 7. ELDER
    ema13 = close.ewm(span=13, adjust=False).mean()
    bull_series = high - ema13
    bear_series = low - ema13
    if pd.notna(bull_series.iloc[-1]) and pd.notna(bull_series.iloc[-2]) and pd.notna(bear_series.iloc[-1]) and pd.notna(bear_series.iloc[-2]):
        if bull_series.iloc[-1] > 0 and bull_series.iloc[-1] > bull_series.iloc[-2]:
            votes["7_ELDER"] = "CALL"
        elif bear_series.iloc[-1] < 0 and bear_series.iloc[-1] < bear_series.iloc[-2]:
            votes["7_ELDER"] = "PUT"
        else:
            votes["7_ELDER"] = None
    else:
        votes["7_ELDER"] = None

    # 8. DPO
    shift_dpo = int(14 / 2) + 1
    dpo_ref = close.rolling(14).mean().shift(shift_dpo).iloc[-1]
    if pd.notna(dpo_ref):
        dpo = price - dpo_ref
        votes["8_DPO"] = "CALL" if dpo > 0 else ("PUT" if dpo < 0 else None)
    else:
        votes["8_DPO"] = None

    # 9. FVG
    c1_high, c1_low = high.iloc[-4], low.iloc[-4]
    c3_high, c3_low = high.iloc[-2], low.iloc[-2]
    if c3_low > c1_high:
        votes["9_FVG"] = "CALL"
    elif c3_high < c1_low:
        votes["9_FVG"] = "PUT"
    else:
        votes["9_FVG"] = None

    # 10. BODY
    c_last = df_m1.iloc[-2]
    full_range = (c_last["high"] - c_last["low"]) + 1e-9
    body = abs(c_last["close"] - c_last["open"])
    if c_last["close"] > c_last["open"] and (body / full_range) >= 0.60:
        votes["10_BODY"] = "CALL"
    elif c_last["close"] < c_last["open"] and (body / full_range) >= 0.60:
        votes["10_BODY"] = "PUT"
    else:
        votes["10_BODY"] = None

    return votes, hma16_val


def check_3_stage_funnel(df_m1, df_m5=None):
    if len(df_m1) < 50:
        return None, "insufficient_candles", {}, None

    votes, hma16_val = compute_votes(df_m1)
    call_count = sum(1 for v in votes.values() if v == "CALL")
    put_count = sum(1 for v in votes.values() if v == "PUT")
    tally = f"{call_count}C/{put_count}P"

    if call_count >= MIN_NEW_VOTES and put_count == 0:
        direction = "CALL"
    elif put_count >= MIN_NEW_VOTES and call_count == 0:
        direction = "PUT"
    else:
        return None, f"VOTES_NOT_READY ({tally})", votes, hma16_val

    # Stage 1: Trend pillars + M5 HMA16
    if votes.get("6_HMA16") != direction:
        return None, f"STAGE1_MISSING_HMA16 ({tally})", votes, hma16_val
    if votes.get("1_KELTNER") != direction:
        return None, f"STAGE1_MISSING_KELTNER ({tally})", votes, hma16_val

    m5_hma_val = None
    if df_m5 is not None and len(df_m5) >= 20:
        m5_hma_series = hma(df_m5["close"], 16)
        m5_hma_val = float(m5_hma_series.iloc[-1]) if pd.notna(m5_hma_series.iloc[-1]) else None
        m5_price = float(df_m5["close"].iloc[-1])
        if m5_hma_val is not None:
            if direction == "CALL" and m5_price <= m5_hma_val:
                return None, f"STAGE1_VETO_M5_CALL ({tally})", votes, hma16_val
            if direction == "PUT" and m5_price >= m5_hma_val:
                return None, f"STAGE1_VETO_M5_PUT ({tally})", votes, hma16_val

    # Stage 2: Momentum funnel (>= 3/5)
    stage2_keys = ("2_AO", "3_CMF", "4_AROON", "5_VORTEX", "7_ELDER")
    stage2_hits = sum(1 for k in stage2_keys if votes.get(k) == direction)
    if stage2_hits < MIN_STAGE2_MOMENTUM:
        return None, f"STAGE2_MOMENTUM_LOW ({stage2_hits}/5 | {tally})", votes, hma16_val
    if REQUIRE_MANDATORY_CMF and votes.get("3_CMF") != direction:
        return None, f"STAGE2_MISSING_CMF ({tally})", votes, hma16_val

    # Stage 3: Liquidity Sweep veto
    price = float(df_m1["close"].iloc[-1])
    c_last = df_m1.iloc[-2]
    recent_10_high = df_m1["high"].iloc[-12:-2].max()
    recent_10_low = df_m1["low"].iloc[-12:-2].min()
    if direction == "CALL" and price >= recent_10_high and c_last["close"] <= recent_10_high:
        return None, f"STAGE3_VETO_HIGH_SWEEP ({tally})", votes, hma16_val
    if direction == "PUT" and price <= recent_10_low and c_last["close"] >= recent_10_low:
        return None, f"STAGE3_VETO_LOW_SWEEP ({tally})", votes, hma16_val

    return direction, f"VALID_{direction} ({max(call_count, put_count)}/{TOTAL_NEW_VOTES} + S2:{stage2_hits}/5)", votes, m5_hma_val


def compute_strength_score(passed, m5_confirmed, confirm_hits, payout, has_cmf):
    score = (passed / float(TOTAL_NEW_VOTES)) * 60.0
    if m5_confirmed:
        score += 15.0
    if has_cmf:
        score += 10.0
    score += min(15.0, confirm_hits * 7.5)
    score += min(5.0, max(0.0, (payout - MIN_PAYOUT) * 0.5))
    return round(score, 2)


def evaluate_candles_pullback(candles, symbol=None, next_candle_time=None, confirm_hits=1, m5_candles=None, payout=MIN_PAYOUT):
    if len(candles) < MIN_CANDLES:
        return None, "not_enough_candles"

    if symbol and next_candle_time is not None:
        allowed, reason = can_send_signal(symbol, next_candle_time, commit=False)
        if not allowed:
            return None, reason

    df_m1 = candles_to_df(candles)
    df_m5 = candles_to_df(m5_candles) if m5_candles else build_m5_df_from_m1(df_m1)

    direction, diag, votes, m5_hma_val = check_3_stage_funnel(df_m1, df_m5)
    if not direction:
        return None, diag

    last = candles[-1]
    if is_whipsaw_flip(candles, lookback=WHIPSAW_LOOKBACK):
        return None, f"STAGE3_WHIPSAW_{direction}"
    if has_exhaustion_wick(last, direction, ratio=EXHAUSTION_WICK_RATIO):
        return None, f"STAGE3_WICK_{direction}"

    passed = sum(1 for v in votes.values() if v == direction)
    hma16_series = hma(df_m1["close"], 16)
    hma16_val = float(hma16_series.iloc[-1]) if pd.notna(hma16_series.iloc[-1]) else last["close"]

    m5_confirmed = m5_hma_val is not None
    has_cmf = votes.get("3_CMF") == direction
    strength_score = compute_strength_score(passed, m5_confirmed, confirm_hits, payout, has_cmf)

    ratio_score = (passed / float(TOTAL_NEW_VOTES)) * 28.0
    m5_bonus = 8.0 if m5_confirmed else 0.0
    cmf_bonus = 4.0 if has_cmf else 0.0
    confirm_bonus = 6.0 if confirm_hits >= MIN_CONFIRM_HITS else 0.0
    prob_int = int(max(72, min(95, round(50.0 + ratio_score + m5_bonus + cmf_bonus + confirm_bonus))))

    grade = "GOOD SIGNAL (A+)" if prob_int >= 85 else ("GOOD SIGNAL (A)" if prob_int >= 78 else "MODERATE (B)")

    return {
        "direction": direction,
        "win_prob": prob_int,
        "signal_grade": grade,
        "strength_score": strength_score,
        "passed_rules": passed,
        "total_rules": TOTAL_NEW_VOTES,
        "votes": votes,
        "ref_quote": last["close"],
        "candle_time": last["time"],
        "hma16": hma16_val,
        "m5_hma16": m5_hma_val,
    }, f"{diag} | score={strength_score:.1f} | win={prob_int}%"


# =====================================================
# SETUP QUALITY, API & STREAM
# =====================================================

def score_setup_quality(candles, m5_candles=None, payout=MIN_PAYOUT):
    if len(candles) < MIN_CANDLES:
        return 0.0
    signal, _ = evaluate_candles_pullback(candles, m5_candles=m5_candles, payout=payout)
    if signal:
        return 100.0 + signal["strength_score"]
    df_m1 = candles_to_df(candles)
    votes, _ = compute_votes(df_m1)
    max_side = max(
        sum(1 for v in votes.values() if v == "CALL"),
        sum(1 for v in votes.values() if v == "PUT"),
    )
    return round((max_side / float(TOTAL_NEW_VOTES)) * 80.0, 2)


def get_eligible_symbols():
    data = api_get("/v1/symbols", params={"venue": VENUE})
    eligible, seen = [], set()
    for item in data.get("symbols", []):
        symbol = (item.get("symbol") or "").strip()
        if not symbol or symbol in seen or not is_clean_pair(symbol) or item.get("open") is False:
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
                return 0.0 if item.get("open") is False else normalize_payout(item.get("payout", 0.0))
    except Exception as exc:
        log(f"{symbol}: live payout check failed: {exc}")
    return None


def get_candles(symbol, tf=TIMEFRAME, limit=CANDLE_LIMIT, min_required=MIN_CANDLES):
    if is_symbol_503_blocked(symbol):
        return []
    data = api_get("/v1/candles", params={"venue": VENUE, "symbol": symbol, "tf": tf, "limit": limit})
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
    return parsed[-limit:] if len(parsed) >= min_required else []


def get_m5_candles(symbol):
    try:
        return get_candles(symbol, tf=M5_TIMEFRAME, limit=M5_CANDLE_LIMIT, min_required=20)
    except Exception:
        return []


def download_all_histories(eligible):
    histories, m5_histories, ranked = {}, {}, []
    clean_eligible = [item for item in eligible if is_clean_pair(item["symbol"])]
    log(f"Scanning {len(clean_eligible)} OTC pairs with payout >= {MIN_PAYOUT:.0f}%")

    def fetch(item):
        sym = item["symbol"]
        candles = get_candles(sym)
        m5_candles = get_m5_candles(sym) if candles else []
        enriched = dict(item)
        enriched["setup_score"] = score_setup_quality(candles, m5_candles, item["payout"]) if candles else 0.0
        return enriched, candles, m5_candles

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch, item): item for item in clean_eligible}
        for future in as_completed(futures):
            try:
                item, candles, m5_candles = future.result()
                if candles:
                    histories[item["symbol"]] = candles
                    if m5_candles:
                        m5_histories[item["symbol"]] = m5_candles
                    ranked.append(item)
            except Exception as exc:
                log(f"History error {futures[future]['symbol']}: {exc}")

    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
    return histories, m5_histories, ranked


def refresh_ranked_pairs(eligible, histories, m5_histories):
    ranked = []
    for item in eligible:
        sym = item["symbol"]
        if not is_clean_pair(sym):
            continue
        try:
            candles = get_candles(sym)
            if candles:
                histories[sym] = candles
                m5_candles = get_m5_candles(sym)
                if m5_candles:
                    m5_histories[sym] = m5_candles
                row = dict(item)
                row["setup_score"] = score_setup_quality(candles, m5_candles, item["payout"])
                ranked.append(row)
        except Exception as exc:
            log(f"Refresh error {sym}: {exc}")
    ranked.sort(key=lambda x: (-x["setup_score"], -x["payout"], x["symbol"]))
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
        return
    is_win = (pending["direction"] == "CALL" and exit_price > entry) or (pending["direction"] == "PUT" and exit_price < entry)
    handle_trade_result(sym, pending["payout"], is_win, entry, exit_price)


def run_live_stream(monitored, histories, m5_histories, current_bars, deadline):
    symbols = [x["symbol"] for x in monitored if is_clean_pair(x["symbol"])]
    if not symbols:
        return "rescan"
    payout_map = {x["symbol"]: x["payout"] for x in monitored}
    response = api_get("/v1/stream", params={"venue": VENUE, "symbol": ",".join(symbols)}, stream=True)
    connected_symbols, last_prices = set(), {}
    signals_sent, locked_order, staged_at, confirm_hits, active_trade = 0, None, {}, {}, None
    prepared_entries = set()
    event_name = ""

    def ensure_prepare_sent(sym, bar_time, payout, sec_left, direction, strength_score):
        entry_ts = compute_entry_timestamp(bar_time)
        key = (sym, entry_ts, direction)
        if key in prepared_entries:
            return True
        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        if send_pre_signal_pair_alert(sym, payout, entry_str, sec_left, direction, strength_score):
            prepared_entries.add(key)
            return True
        return False

    def emit_final_signal(sym, bar_time, quote, sec_left, signal_data):
        nonlocal signals_sent, active_trade, locked_order
        live_payout = get_live_payout(sym)
        if live_payout is None or live_payout < MIN_PAYOUT:
            if locked_order and locked_order["symbol"] == sym:
                send_cancelled_pair_alert(sym, locked_order["direction"])
                locked_order = None
            return False
        payout_map[sym] = live_payout
        entry_ts = compute_entry_timestamp(bar_time)
        allowed, _ = can_send_signal(sym, entry_ts, commit=False)
        if not allowed:
            return False
        # Always send PREPARE before the final signal
        ensure_prepare_sent(
            sym, bar_time, live_payout, sec_left,
            signal_data["direction"], signal_data["strength_score"]
        )
        entry_str = datetime.fromtimestamp(entry_ts, tz=USER_TZ).strftime("%I:%M:%S %p")
        if not send_telegram_fn(format_signal_message(sym, live_payout, entry_str, signal_data, quote)):
            return False
        can_send_signal(sym, entry_ts, commit=True)
        signals_sent += 1
        active_trade = {
            "symbol": sym, "payout": live_payout, "direction": signal_data["direction"],
            "entry_time": entry_ts, "expiry_time": entry_ts + EXPIRATION,
            "entry_price": None, "last_price": quote,
        }
        locked_order = None
        confirm_hits.clear()
        return True

    try:
        for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
            now = datetime.now(USER_TZ).timestamp()
            if active_trade and now >= active_trade["expiry_time"] + 3:
                finalize_pending_trade(active_trade, last_prices)
                return "stop"
            if signals_sent >= MAX_SIGNALS_PER_RUN and active_trade is None:
                return "stop"
            if active_trade is None and locked_order is None and time.time() - last_scan_time >= RESCAN_INTERVAL:
                return "rescan"
            if active_trade is None and locked_order is None and now >= deadline:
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
                continue
            if event_name != "tick":
                continue
            symbol = data.get("symbol")
            if connected_symbols and symbol not in connected_symbols:
                continue
            try:
                price, feed_time = float(data["price"]), normalize_ts(data["time"])
            except (KeyError, TypeError, ValueError):
                continue
            last_prices[symbol] = price
            if active_trade:
                if symbol == active_trade["symbol"]:
                    active_trade["last_price"] = price
                    if active_trade["entry_price"] is None and feed_time >= active_trade["entry_time"]:
                        active_trade["entry_price"] = price
                    if feed_time >= active_trade["expiry_time"]:
                        finalize_pending_trade(active_trade, last_prices)
                        return "stop"
                continue
            bucket = (feed_time // TIMEFRAME) * TIMEFRAME
            if symbol not in current_bars:
                hist = histories.get(symbol, [])
                matching = [c for c in hist if c["time"] == bucket]
                histories[symbol] = [c for c in hist if c["time"] < bucket]
                base = matching[-1] if matching else None
                current_bars[symbol] = {
                    "time": bucket, "open": base["open"] if base else price,
                    "high": max(base["high"], price) if base else price,
                    "low": min(base["low"], price) if base else price, "close": price,
                }
                continue
            current = current_bars[symbol]
            if bucket > current["time"]:
                closed_bar = dict(current)
                histories.setdefault(symbol, []).append(closed_bar)
                histories[symbol] = histories[symbol][-CANDLE_LIMIT:]
                if locked_order and locked_order["symbol"] == symbol and locked_order["bar_time"] == closed_bar["time"]:
                    hits = confirm_hits.get((symbol, closed_bar["time"], locked_order["direction"]), 0)
                    signal, diag = evaluate_candles_pullback(
                        histories[symbol], symbol, compute_entry_timestamp(closed_bar["time"]),
                        confirm_hits=hits, m5_candles=m5_histories.get(symbol),
                        payout=payout_map.get(symbol, MIN_PAYOUT)
                    )
                    if signal and signal["direction"] == locked_order["direction"] and hits >= MIN_CONFIRM_HITS:
                        if emit_final_signal(symbol, closed_bar["time"], price, 1, signal):
                            active_trade["entry_price"] = price
                    else:
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
                        locked_order = None
                current_bars[symbol] = {"time": bucket, "open": price, "high": price, "low": price, "close": price}
                continue
            current["high"] = max(current["high"], price)
            current["low"] = min(current["low"], price)
            current["close"] = price
            seconds_left = (current["time"] + TIMEFRAME) - feed_time

            if PRE_ALERT_MIN <= seconds_left <= PRE_ALERT_MAX and now - staged_at.get(symbol, 0) >= 2:
                staged_at[symbol] = now
                window = build_live_window(symbol, histories, current)
                payout = payout_map.get(symbol, MIN_PAYOUT)
                signal, diag = evaluate_candles_pullback(
                    window, symbol, compute_entry_timestamp(current["time"]),
                    confirm_hits=1, m5_candles=m5_histories.get(symbol), payout=payout
                )
                log(f"{symbol} ({int(seconds_left)}s): {diag}")
                if signal:
                    if locked_order is None or signal["strength_score"] > locked_order.get("strength_score", 0.0):
                        if locked_order and locked_order["symbol"] != symbol:
                            send_cancelled_pair_alert(locked_order["symbol"], locked_order["direction"])
                        locked_order = {
                            "symbol": symbol,
                            "bar_time": current["time"],
                            "direction": signal["direction"],
                            "strength_score": signal["strength_score"],
                        }
                        ensure_prepare_sent(
                            symbol, current["time"], payout, seconds_left,
                            signal["direction"], signal["strength_score"]
                        )

            if locked_order and symbol != locked_order["symbol"]:
                continue

            if CONFIRM_WINDOW_MIN <= seconds_left <= CONFIRM_WINDOW_MAX and not current.get("final_verified"):
                key = (symbol, current["time"], locked_order["direction"] if locked_order else "")
                next_hits = confirm_hits.get(key, 0) + 1
                window = build_live_window(symbol, histories, current)
                signal, diag = evaluate_candles_pullback(
                    window, symbol, compute_entry_timestamp(current["time"]),
                    confirm_hits=next_hits, m5_candles=m5_histories.get(symbol),
                    payout=payout_map.get(symbol, MIN_PAYOUT)
                )
                if signal:
                    if locked_order and locked_order["symbol"] == symbol and signal["direction"] != locked_order["direction"]:
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
                        locked_order = None
                        current["final_verified"] = True
                        continue
                    key = (symbol, current["time"], signal["direction"])
                    confirm_hits[key] = confirm_hits.get(key, 0) + 1
                    if confirm_hits[key] >= MIN_CONFIRM_HITS:
                        current["final_verified"] = True
                        emit_final_signal(symbol, current["time"], price, seconds_left, signal)
                elif seconds_left <= 1.0:
                    current["final_verified"] = True
                    if locked_order and locked_order["symbol"] == symbol:
                        send_cancelled_pair_alert(symbol, locked_order["direction"])
                        locked_order = None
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
            time.sleep(min(4.0, max(1.0, remaining - 1.0)))


def main():
    global last_scan_time
    log(f"{VERSION} starting | M1 | expiry 60s | {MIN_NEW_VOTES}/{TOTAL_NEW_VOTES} (0 contra) | KC {KC_MULT}x | min payout {MIN_PAYOUT:.0f}%")
    if not API_KEY or not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Missing credentials")
        sys.exit(1)
    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS
    eligible = fetch_eligible_with_retry(deadline)
    if not eligible:
        sys.exit(0)
    histories, m5_histories, ranked = download_all_histories(eligible)
    if not ranked:
        sys.exit(0)
    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
    current_bars, reconnects, last_scan_time = {}, 0, time.time()
    while datetime.now(USER_TZ).timestamp() < deadline:
        try:
            status = run_live_stream(ranked[:active_limit], histories, m5_histories, current_bars, deadline)
            if status == "stop":
                break
            if status == "rescan":
                refreshed = refresh_ranked_pairs(eligible, histories, m5_histories)
                if refreshed:
                    ranked = refreshed
                    active_limit = min(MAX_STREAM_PAIRS, len(ranked))
                    current_bars.clear()
                last_scan_time = time.time()
                continue
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                break
            time.sleep(min(7.0, max(2.0, deadline - datetime.now(USER_TZ).timestamp())))
        except StreamBadRequestError:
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
