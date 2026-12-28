import os
import sys
import json
import time
import logging
import threading
import requests
import numpy as np
import pandas as pd
from pathlib import Path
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
MAX_HISTORY_PAIRS = 12
CANDLE_LIMIT = 50
MIN_CANDLES = 35
SYMBOLS_CACHE_TTL = 14400.0
SYMBOLS_CACHE_FILE = Path("symbols_cache.json")
MAX_RATE_LIMIT_SLEEP = 120
HISTORY_WORKERS = 1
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
        _local.s.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "Accept": "application/json",
        })
    return _local.s


def api_get(path, params=None, stream=False):
    url = BASE_URL + path
    headers = {"Accept": "text/event-stream"} if stream else None
    for attempt in range(1, 3):
        r = None
        try:
            r = get_session().get(
                url,
                params=params,
                headers=headers,
                timeout=(5, None if stream else 10),
                stream=stream,
            )
            if r.status_code == 429:
                retry_hdr = r.headers.get("Retry-After", "40")
                try:
                    w = int(float(retry_hdr))
                except ValueError:
                    w = 40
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
            time.sleep(1.5)


def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram credentials missing")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": str(text)},
            timeout=6,
        )
        if not r.ok:
            log(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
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


def load_disk_symbols():
    if not SYMBOLS_CACHE_FILE.exists():
        return None
    try:
        payload = json.loads(SYMBOLS_CACHE_FILE.read_text(encoding="utf-8"))
        ts = float(payload.get("ts", 0))
        data = payload.get("data", [])
        if data and (time.time() - ts) < SYMBOLS_CACHE_TTL:
            return ts, data
    except Exception:
        pass
    return None


def save_disk_symbols(ts, data):
    try:
        SYMBOLS_CACHE_FILE.write_text(json.dumps({"ts": ts, "data": data}), encoding="utf-8")
    except Exception:
        pass


def get_eligible_symbols():
    now = time.time()
    with _lock:
        if _sym_cache["data"] and (now - _sym_cache["ts"]) < SYMBOLS_CACHE_TTL:
            raw = _sym_cache["data"]
        else:
            raw = None

    if raw is None:
        disk = load_disk_symbols()
        if disk is not None:
            ts, raw = disk
            with _lock:
                _sym_cache["ts"] = ts
                _sym_cache["data"] = raw
        else:
            data = api_get("/v1/symbols", params={"venue": VENUE})
            raw = data.get("symbols", []) if isinstance(data, dict) else []
            ts = time.time()
            save_disk_symbols(ts, raw)
            with _lock:
                _sym_cache["ts"] = ts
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
    data = api_get(
        "/v1/candles",
        params={"venue": VENUE, "symbol": sym, "tf": TIMEFRAME, "limit": CANDLE_LIMIT},
    )
    rows = []
    for c in data.get("candles", []):
        try:
            rows.append({
                "time": norm_ts(c["time"]),
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"]),
            })
        except Exception:
            continue
    rows.sort(key=lambda x: x["time"])
    return rows[-CANDLE_LIMIT:] if len(rows) >= MIN_CANDLES else []


def evaluate_price_action(candles, pair, payout, entry_str):
    """
    Motè Scanner Price Action Ekilibre (Vèsyon lejè san pandas DataFrame):
    1. Gade 30 bouji pou Sipò/Rezistans
    2. Gade 15 bouji pou Tandans (HH/HL oswa LH/LL)
    3. Bloke sèlman 4 bouji menm koulè (fatige) & Doji (< 50% kò)
    4. Aksepte: Rejè Pullback, Breakout Pwòp, oswa Kontinyasyon 2yèm/3yèm bouji
    """
    n = len(candles)
    if n < 31:
        return None, None, 0.0

    # 1. Bloke sèlman si deja gen 4 bouji menm koulè youn apre lòt (mouvman fatige)
    last4 = candles[-4:]
    if all(c["close"] > c["open"] for c in last4) or all(c["close"] < c["open"] for c in last4):
        return None, None, 0.0

    w30 = candles[-31:-1]
    w15 = candles[-16:-1]
    box = candles[-14:-2]
    last5 = candles[-6:-1]

    c_prev2 = candles[-3]
    c_prev1 = candles[-2]
    c_curr = candles[-1]
    price = float(c_curr["close"])

    # Nivo 30 bouji & Lokal 12 bouji
    res_30 = max(c["high"] for c in w30)
    sup_30 = min(c["low"] for c in w30)
    rng_30 = (res_30 - sup_30) + 1e-9

    res_loc = max(c["high"] for c in box)
    sup_loc = min(c["low"] for c in box)

    # Estrikti 15 bouji (Premye 7 vs Dènye 8)
    p1, p2 = w15[:7], w15[7:]
    hh = max(c["high"] for c in p2) > max(c["high"] for c in p1)
    hl = min(c["low"] for c in p2) > min(c["low"] for c in p1)
    lh = max(c["high"] for c in p2) < max(c["high"] for c in p1)
    ll = min(c["low"] for c in p2) < min(c["low"] for c in p1)

    # Anatomi bouji aktyèl la (alèje a Kò >= 50% ak Mèch <= 22%)
    c_hi, c_lo, c_op = float(c_curr["high"]), float(c_curr["low"]), float(c_curr["open"])
    c_rng = (c_hi - c_lo) + 1e-9
    body_pct = (abs(price - c_op) / c_rng) * 100.0
    top_w = ((c_hi - max(c_op, price)) / c_rng) * 100.0
    bot_w = ((min(c_op, price) - c_lo) / c_rng) * 100.0

    p1_op, p1_cl = float(c_prev1["open"]), float(c_prev1["close"])
    p2_op, p2_cl = float(c_prev2["open"]), float(c_prev2["close"])
    l5_mean = sum(c["close"] for c in last5) / len(last5)

    # --- CALL (HAUSSIER) ---
    if (hh or hl) and price > l5_mean:
        room = (res_30 - price) / rng_30
        clean = (price > c_op) and (body_pct >= 50.0) and (top_w <= 22.0)

        pullback_up = (p1_cl < p1_op) and (price > p1_op)
        breakout_up = price > res_loc
        cont_up = (p1_cl > p1_op) and (p2_cl < p2_op)

        if clean and (room > 0.06 or price > res_30) and (pullback_up or breakout_up or cont_up):
            lbl = "Kasir Rezistans" if breakout_up else ("Rejè Pullback" if pullback_up else "Kontinyasyon Vag")
            sc = round(min(100.0, body_pct * 0.5 + max(0.0, room) * 35.0 + payout * 0.15), 1)
            msg = (
                f"🤖 ROMARIO PRO — PRICE ACTION SCANNER 💎\n"
                f"🟢 CALL | {display_pair(pair)} (Payout: {payout:.0f}%)\n"
                f"⭐ Nòt Siyal: {sc}/100\n"
                f"📊 Estrikti 30 Bouji: Haussier (Tandans Monte)\n"
                f"🧱 Nivo 30m: Rezistans {res_30:.5f} | Sipò {sup_30:.5f}\n"
                f"🕯️ Konfigirasyon: {lbl}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anwo {top_w:.0f}%\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {entry_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "CALL", msg, sc

    # --- PUT (BAISSIER) ---
    if (lh or ll) and price < l5_mean:
        room = (price - sup_30) / rng_30
        clean = (price < c_op) and (body_pct >= 50.0) and (bot_w <= 22.0)

        pullback_dn = (p1_cl > p1_op) and (price < p1_op)
        breakout_dn = price < sup_loc
        cont_dn = (p1_cl < p1_op) and (p2_cl > p2_op)

        if clean and (room > 0.06 or price < sup_30) and (pullback_dn or breakout_dn or cont_dn):
            lbl = "Kasir Sipò" if breakout_dn else ("Rejè Pullback" if pullback_dn else "Kontinyasyon Vag")
            sc = round(min(100.0, body_pct * 0.5 + max(0.0, room) * 35.0 + payout * 0.15), 1)
            msg = (
                f"🤖 ROMARIO PRO — PRICE ACTION SCANNER 💎\n"
                f"🔴 PUT | {display_pair(pair)} (Payout: {payout:.0f}%)\n"
                f"⭐ Nòt Siyal: {sc}/100\n"
                f"📊 Estrikti 30 Bouji: Baissier (Tandans Desann)\n"
                f"🧱 Nivo 30m: Sipò {sup_30:.5f} | Rezistans {res_30:.5f}\n"
                f"🕯️ Konfigirasyon: {lbl}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anba {bot_w:.0f}%\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {entry_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "PUT", msg, sc

    return None, None, 0.0


def upsert_tick(series, sym, ts, price):
    bucket = (ts // TIMEFRAME) * TIMEFRAME
    arr = series.setdefault(sym, [])
    if not arr or arr[-1]["time"] < bucket:
        arr.append({
            "time": bucket,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
        })
        if len(arr) > CANDLE_LIMIT:
            del arr[:-CANDLE_LIMIT]
    elif arr[-1]["time"] == bucket:
        c = arr[-1]
        c["high"] = max(c["high"], price)
        c["low"] = min(c["low"], price)
        c["close"] = price
    return bucket


def _consume_stream(resp, pmap, series, batch_end):
    for raw_line in resp.iter_lines(decode_unicode=True):
        now_ts = time.time()
        if now_ts >= batch_end:
            break
        if not raw_line or not raw_line.startswith("data:"):
            continue
        payload = raw_line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except Exception:
            continue

        sym = (ev.get("symbol") or "").strip()
        if sym not in pmap:
            continue
        raw_price = ev.get("price", ev.get("close"))
        if raw_price is None:
            continue
        price = float(raw_price)
        ts = norm_ts(ev.get("time") or now_ts)

        bucket = upsert_tick(series, sym, ts, price)
        secs_left = (bucket + TIMEFRAME) - now_ts
        if 0 < secs_left <= SIGNAL_SECONDS_LEFT:
            if sent_candles.get(sym) == bucket:
                continue
            candles = series.get(sym, [])
            if len(candles) < MIN_CANDLES:
                continue
            next_dt = datetime.fromtimestamp(bucket + TIMEFRAME, tz=USER_TZ)
            entry_str = next_dt.strftime("%H:%M:%S")
            sig, msg, sc = evaluate_price_action(candles, sym, pmap[sym], entry_str)
            if sig:
                sent_candles[sym] = bucket
                log(f"Signal {sig} {sym} score={sc}")
                send_telegram(msg)


def stream_batch(syms, pmap, series, batch_end):
    params = {"venue": VENUE, "symbol": ",".join(syms), "tf": TIMEFRAME}
    resp = None
    try:
        resp = api_get("/v1/stream", params=params, stream=True)
        _consume_stream(resp, pmap, series, batch_end)
    except RateLimitError:
        raise
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        body = ""
        if e.response is not None:
            try:
                body = e.response.text[:200]
            except Exception:
                pass
        log(f"Stream HTTP {code} (batch): {body}")
        # Fallback 1-pa-1 pou premye pè si pakèt la refize (pa egzanp senbòl #)
        if len(syms) > 1:
            one_resp = None
            try:
                one_resp = api_get(
                    "/v1/stream",
                    params={"venue": VENUE, "symbol": syms[0], "tf": TIMEFRAME},
                    stream=True,
                )
                _consume_stream(one_resp, pmap, series, batch_end)
            except RateLimitError:
                raise
            except Exception as fe:
                log(f"Stream fallback error ({syms[0]}): {fe}")
            finally:
                if one_resp is not None:
                    one_resp.close()
    except Exception as e:
        log(f"Stream error: {e}")
    finally:
        if resp is not None:
            resp.close()


def main():
    if not API_KEY:
        log("OTCHARTS_API_KEY missing")
        sys.exit(1)

    log(f"{VERSION} starting | M1 | {EXPIRATION}s | {SIGNAL_SECONDS_LEFT}s alert")
    deadline = time.time() + MAX_WAIT_SECONDS

    while True:
        try:
            eligible = get_eligible_symbols()
            break
        except RateLimitError as e:
            if e.wait > MAX_RATE_LIMIT_SLEEP:
                log(f"Rate limit active ({e.wait}s); exiting cleanly until reset")
                sys.exit(0)
            log(f"Rate limit; waiting {e.wait}s")
            time.sleep(e.wait)

    targets = eligible[:MAX_HISTORY_PAIRS]
    histories = {}
    with ThreadPoolExecutor(max_workers=HISTORY_WORKERS) as pool:
        futs = {pool.submit(get_candles, x["symbol"]): x for x in targets}
        for f in as_completed(futs):
            try:
                c = f.result()
                if c:
                    histories[futs[f]["symbol"]] = c
            except RateLimitError as e:
                log(f"History rate limit ({e.wait}s); stopping history fetch")
                break
            except Exception:
                pass

    ranked = [x for x in targets if x["symbol"] in histories]
    log(f"Loaded {len(ranked)} active OTC markets")
    if not ranked:
        return

    rot = 0
    bars = {k: list(v) for k, v in histories.items()}

    while time.time() < deadline:
        now = time.time()
        avail = [x for x in ranked if now >= pair_cooldown.get(x["symbol"], 0)]
        if not avail:
            time.sleep(5)
            continue

        batch = [avail[(rot + i) % len(avail)] for i in range(min(MAX_STREAM_PAIRS, len(avail)))]
        rot = (rot + len(batch)) % len(avail)
        syms = [x["symbol"] for x in batch]
        pmap = {x["symbol"]: x["payout"] for x in batch}
        batch_end = min(deadline, time.time() + BATCH_SECONDS)

        try:
            stream_batch(syms, pmap, bars, batch_end)
        except RateLimitError as e:
            if e.wait > MAX_RATE_LIMIT_SLEEP:
                log(f"Stream rate limit ({e.wait}s); exiting cleanly")
                return
            log(f"Stream rate limit; sleeping {e.wait}s")
            time.sleep(e.wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped by user")
