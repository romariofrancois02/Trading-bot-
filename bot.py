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

VERSION = "ROMARIO PRO — PRICE ACTION SCANNER 30"
BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60
EXPIRATION = 60
MIN_PAYOUT = 88.0
BATCH_SECONDS = 120
SIGNAL_SECONDS_LEFT = 10.0
MAX_WAIT_SECONDS = 580
MAX_STREAM_PAIRS = 5
CANDLE_LIMIT = 50
MIN_CANDLES = 35
SYMBOLS_CACHE_TTL = 240.0
HISTORY_WORKERS = 2
LOSS_COOLDOWN = 3600
BLACKLIST = {"IRRUSD_otc", "GME_otc"}
USER_TZ = timezone(timedelta(hours=-5))

API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
_local = threading.local()
_lock = threading.Lock()
sent_candles = {}
pair_cooldown = {}
_sym_cache = {"ts": 0.0, "data": []}


class RateLimitError(Exception):
    def __init__(self, wait=40):
        super().__init__("OTCharts rate limit")
        self.wait = wait


def log(msg):
    logging.info(msg)


def norm_ts(ts):
    t = int(float(ts))
    return t // 1000 if t > 10_000_000_000 else t


def get_session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers.update({"Authorization": f"Bearer {API_KEY}", "Accept": "application/json"})
    return _local.s


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    for attempt in range(1, 3):
        r = None
        try:
            r = get_session().get(url, params=params, timeout=(5, None if stream else 10), stream=stream)
            if r.status_code == 429:
                w = max(40, int(float(r.headers.get("Retry-After", 40))))
                r.close()
                raise RateLimitError(w)
            r.raise_for_status()
            return r if stream else r.json()
        except RateLimitError:
            raise
        except Exception:
            if r is not None:
                r.close()
            if attempt == 2:
                raise
            time.sleep(2.0)


def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing")
        return False
    url = f"https://telegram.org{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": str(text)}, timeout=6)
        return r.ok
    except Exception as e:
        log(f"Telegram error: {e}")
        return False


def display_pair(sym):
    s = str(sym).strip()
    suf = "_otc" if s.lower().endswith("_otc") else ""
    core = s[:-4] if suf else s
    clean = core.replace("/", "").replace("#", "")
    if len(clean) == 6 and clean.isalpha() and not core.startswith("#"):
        return f"{clean[:3].upper()}/{clean[3:].upper()}{suf}"
    return s


def get_eligible_symbols():
    now = time.time()
    with _lock:
        if _sym_cache["data"] and (now - _sym_cache["ts"]) < SYMBOLS_CACHE_TTL:
            raw = _sym_cache["data"]
        else:
            raw = None
    if raw is None:
        data = api_get("/v1/symbols", params={"venue": VENUE})
        raw = data.get("symbols", []) if isinstance(data, dict) else []
        with _lock:
            _sym_cache["ts"] = time.time()
            _sym_cache["data"] = raw

    out = []
    for item in raw:
        sym = (item.get("symbol") or "").strip()
        if not sym or sym in BLACKLIST or item.get("open") is False:
            continue
        p = float(item.get("payout", 0) or 0)
        if 0 < p <= 1:
            p *= 100.0
        if p >= MIN_PAYOUT:
            out.append({"symbol": sym, "payout": p})
    out.sort(key=lambda x: (-x["payout"], x["symbol"]))
    return out


def get_candles(sym):
    data = api_get("/v1/candles", params={"venue": VENUE, "symbol": sym, "tf": TIMEFRAME, "limit": CANDLE_LIMIT})
    rows = []
    for c in data.get("candles", []):
        try:
            rows.append({
                "time": norm_ts(c["time"]),
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"])
            })
        except Exception:
            continue
    rows.sort(key=lambda x: x["time"])
    return rows[-CANDLE_LIMIT:] if len(rows) >= MIN_CANDLES else []


def evaluate_price_action(candles, pair, payout, entry_str):
    df = pd.DataFrame(candles).reset_index(drop=True)
    if len(df) < MIN_CANDLES:
        return None, None, 0.0

    last4 = df.iloc[-4:]
    if (last4["close"] > last4["open"]).all() or (last4["close"] < last4["open"]).all():
        return None, None, 0.0

    w30 = df.iloc[-31:-1]
    w15 = df.iloc[-16:-1]
    last5 = df.iloc[-6:-1]
    c_prev = df.iloc[-2]
    c_curr = df.iloc[-1]
    price = float(c_curr["close"])

    res_30 = float(w30["high"].max())
    sup_30 = float(w30["low"].min())
    rng_30 = (res_30 - sup_30) + 1e-9

    box = df.iloc[-15:-3]
    res_loc = float(box["high"].max())
    sup_loc = float(box["low"].min())
    box_h = (res_loc - sup_loc) + 1e-9

    p1, p2 = w15.iloc[:7], w15.iloc[7:]
    hh = float(p2["high"].max()) > float(p1["high"].max())
    hl = float(p2["low"].min()) > float(p1["low"].min())
    lh = float(p2["high"].max()) < float(p1["high"].max())
    ll = float(p2["low"].min()) < float(p1["low"].min())

    c_hi, c_lo, c_op = float(c_curr["high"]), float(c_curr["low"]), float(c_curr["open"])
    c_rng = (c_hi - c_lo) + 1e-9
    body_pct = (abs(price - c_op) / c_rng) * 100.0
    top_w = ((c_hi - max(c_op, price)) / c_rng) * 100.0
    bot_w = ((min(c_op, price) - c_lo) / c_rng) * 100.0

    p_op, p_cl = float(c_prev["open"]), float(c_prev["close"])
    p_hi, p_lo = float(c_prev["high"]), float(c_prev["low"])
    l5_mean = float(last5["close"].mean())

    if hh and hl and price > l5_mean and price > p_lo:
        room = (res_30 - price) / rng_30
        clean = price > c_op and body_pct >= 62.0 and top_w <= 15.0
        brk = price > res_loc and p_cl >= res_loc - box_h * 0.25
        pbk = p_cl < p_op and price > p_hi
        if clean and (room > 0.12 or price > res_30) and (brk or pbk):
            lbl = "Kasir Rezistans (Breakout)" if brk else "Rejè Pullback Haussier"
            sc = round(min(100.0, body_pct * 0.5 + max(0.0, room) * 40.0 + payout * 0.1), 1)
            msg = (
                f"🤖 ROMARIO PRO — PRICE ACTION SCANNER 💎\n"
                f"🟢 CALL | {display_pair(pair)} (Payout: {payout:.0f}%)\n"
                f"⭐ Nòt Siyal: {sc}/100\n"
                f"📊 Estrikti 30 Bouji: Haussier (HH + HL + Last5 OK)\n"
                f"🧱 Nivo 30m: Rezistans {res_30:.5f} | Sipò {sup_30:.5f}\n"
                f"🕯️ Konfigirasyon: {lbl}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anwo {top_w:.0f}%\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {entry_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "CALL", msg, sc

    if lh and ll and price < l5_mean and price < p_hi:
        room = (price - sup_30) / rng_30
        clean = price < c_op and body_pct >= 62.0 and bot_w <= 15.0
        brk = price < sup_loc and p_cl <= sup_loc + box_h * 0.25
        pbk = p_cl > p_op and price < p_lo
        if clean and (room > 0.12 or price < sup_30) and (brk or pbk):
            lbl = "Kasir Sipò (Breakout)" if brk else "Rejè Pullback Baissier"
            sc = round(min(100.0, body_pct * 0.5 + max(0.0, room) * 40.0 + payout * 0.1), 1)
            msg = (
                f"🤖 ROMARIO PRO — PRICE ACTION SCANNER 💎\n"
                f"🔴 PUT | {display_pair(pair)} (Payout: {payout:.0f}%)\n"
                f"⭐ Nòt Siyal: {sc}/100\n"
                f"📊 Estrikti 30 Bouji: Baissier (LH + LL + Last5 OK)\n"
                f"🧱 Nivo 30m: Sipò {sup_30:.5f} | Rezistans {res_30:.5f}\n"
                f"🕯️ Konfigirasyon: {lbl}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anba {bot_w:.0f}%\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {entry_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "PUT", msg, sc

    return None, None, 0.0


def main():
    if not API_KEY:
        log("OTCHARTS_API_KEY missing")
        sys.exit(1)

    log(f"{VERSION} starting | M1 | 60s | 10s alert")
    deadline = datetime.now(USER_TZ).timestamp() + MAX_WAIT_SECONDS

    while True:
        try:
            eligible = get_eligible_symbols()
            break
        except RateLimitError as e:
            log(f"Rate limit; waiting {e.wait}s")
            time.sleep(e.wait)

    histories = {}
    with ThreadPoolExecutor(max_workers=HISTORY_WORKERS) as pool:
        futs = {pool.submit(get_candles, x["symbol"]): x for x in eligible}
        for f in as_completed(futs):
            try:
                c = f.result()
                if c:
                    histories[futs[f]["symbol"]] = c
            except Exception:
                pass

    ranked = [x for x in eligible if x["symbol"] in histories]
    log(f"Loaded {len(ranked)} active OTC markets")
    if not ranked:
        return

    rot = 0
    bars = {}
    while datetime.now(USER_TZ).timestamp() < deadline:
        now = time.time()
        avail = [x for x in ranked if now >= pair_cooldown.get(x["symbol"], 0)]
        if not avail:
            time.sleep(5)
            continue

        batch = [avail[(rot + i) % len(avail)] for i in range(min(MAX_STREAM_PAIRS, len(avail)))]
        rot = (rot + len(batch)) % len(avail)
        syms = [x["symbol"] for x in batch]
        pmap = {x["symbol"]: x["payout"] for x in batch}
        batch_end = time.time() + BATCH_SECONDS
        emitted = {}
