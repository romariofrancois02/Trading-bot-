import time
import datetime
import requests
import numpy as np
import pandas as pd

# ==============================================================================
# 1. PARAMÈT KONFIGIRASYON (METE TOKEN, CHAT_ID AK URL API OU ISIT LA)
# ==============================================================================
TELEGRAM_TOKEN       = "METE_TELEGRAM_BOT_TOKEN_OU_LA"
CHAT_ID              = "METE_TELEGRAM_CHAT_ID_OU_LA"
OTCHARTS_SYMBOLS_URL = "METE_URL_SYMBOLS_OTCHARTS_OU_LA"
OTCHARTS_CANDLES_URL = "METE_URL_CANDLES_OTCHARTS_OU_LA"
OTCHARTS_HEADERS     = {"User-Agent": "Mozilla/5.0"}

MIN_PAYOUT    = 88
SCAN_INTERVAL = 2.0
BATCH_SIZE    = 6
BATCH_ROTATE  = 120

EXOTIC_BLACKLIST = {"IRRUSD_otc", "GME_otc"}

cached_symbols    = []
last_symbol_fetch = 0
sent_candles      = {}
pair_cooldown     = {}

def send_telegram(text):
    url = f"https://telegram.org{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": CHAT_ID, "text": text}, timeout=10)
    except Exception as e:
        print(f"[TELEGRAM ERROR] {e}")

def get_symbols_safe():
    global cached_symbols, last_symbol_fetch
    now = time.time()
    if cached_symbols and (now - last_symbol_fetch) < 600:
        return cached_symbols
    try:
        resp = requests.get(OTCHARTS_SYMBOLS_URL, headers=OTCHARTS_HEADERS, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        items = data if isinstance(data, list) else data.get("data", data.get("symbols", []))
        result = []
        for item in items:
            pair = item.get("pair") or item.get("symbol") or item.get("name")
            payout = float(item.get("payout") or item.get("profit") or 0)
            if pair and "_otc" in pair:
                result.append({"pair": pair, "payout": payout})
        if result:
            cached_symbols = result
            last_symbol_fetch = now
            print(f"[INFO] Lis pè mete ajou: {len(cached_symbols)} pè disponib.")
            return cached_symbols
    except Exception as e:
        print(f"[WARN] OTCharts rate limit; pòz 45s... ({e})")
        time.sleep(45)
    return cached_symbols

def fetch_candles(pair, count=40):
    params = {"pair": pair, "tf": 60, "count": count}
    resp = requests.get(OTCHARTS_CANDLES_URL, params=params, headers=OTCHARTS_HEADERS, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    candles = data if isinstance(data, list) else data.get("data", data.get("candles", []))
    df = pd.DataFrame(candles)
    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.dropna(subset=["open", "high", "low", "close"]).tail(count).reset_index(drop=True)

def register_loss(pair):
    pair_cooldown[pair] = time.time() + 3600

def analyze_price_action_30(df, pair, payout, next_candle_str):
    if df is None or len(df) < 35:
        return None, None

    last4 = df.iloc[-4:]
    if all(last4['close'] > last4['open']) or all(last4['close'] < last4['open']):
        return None, None

    w30     = df.iloc[-31:-1]
    w15     = df.iloc[-16:-1]
    last5   = df.iloc[-6:-1]
    c_prev1 = df.iloc[-2]
    c_curr  = df.iloc[-1]
    price   = float(c_curr['close'])

    res_30   = float(w30['high'].max())
    sup_30   = float(w30['low'].min())
    range_30 = (res_30 - sup_30) + 1e-9

    sr_local   = df.iloc[-15:-3]
    res_level  = float(sr_local['high'].max())
    sup_level  = float(sr_local['low'].min())
    box_height = (res_level - sup_level) + 1e-9

    first_half  = w15.iloc[:7]
    second_half = w15.iloc[7:]
    hh = second_half['high'].max() > first_half['high'].max()
    hl = second_half['low'].min() > first_half['low'].min()
    lh = second_half['high'].max() < first_half['high'].max()
    ll = second_half['low'].min() < first_half['low'].min()

    curr_range   = (c_curr['high'] - c_curr['low']) + 1e-9
    curr_body    = abs(c_curr['close'] - c_curr['open'])
    body_pct     = (curr_body / curr_range) * 100.0
    top_wick_pct = ((c_curr['high'] - max(c_curr['open'], c_curr['close'])) / curr_range) * 100.0
    bot_wick_pct = ((min(c_curr['open'], c_curr['close']) - c_curr['low']) / curr_range) * 100.0

    last5_not_falling = (price > last5['close'].mean()) and (price > c_prev1['low'])
    if (hh and hl) and last5_not_falling:
        room_up     = (res_30 - price) > (range_30 * 0.12) or (price > res_30)
        clean_bull  = (c_curr['close'] > c_curr['open']) and (body_pct >= 62.0) and (top_wick_pct <= 15.0)
        breakout_up = (price > res_level) and (c_prev1['close'] >= res_level - box_height * 0.25)
        pullback_up = (c_prev1['close'] < c_prev1['open']) and (price > c_prev1['high'])

        if room_up and clean_bull and (breakout_up or pullback_up):
            setup_type = "Kasir Rezistans (Breakout)" if breakout_up else "Rejè Pullback Haussier"
            msg = (
                f"🤖 ROMARIO PRO — PRICE ACTION SCANNER 💎\n"
                f"🟢 CALL | {pair} (Payout: {payout}%)\n"
                f"📊 Estrikti 30 Bouji: Haussier (HH + HL + Last5 OK)\n"
                f"🧱 Nivo 30m: Rezistans {res_30:.5f} | Sipò {sup_30:.5f}\n"
                f"🕯️ Konfigirasyon: {setup_type}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anwo {top_wick_pct:.0f}%\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {next_candle_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "CALL", msg

    last5_not_rising = (price < last5['close'].mean()) and (price < c_prev1['high'])
    if (lh and ll) and last5_not_rising:
        room_down     = (price - sup_30) > (range_30 * 0.12) or (price < sup_30)
        clean_bear    = (c_curr['close'] < c_curr['open']) and (body_pct >= 62.0) and (bot_wick_pct <= 15.0)
        breakout_down = (price < sup_level) and (c_prev1['close'] <= sup_level + box_height * 0.25)
        pullback_down = (c_prev1['close'] > c_prev1['open']) and (price < c_prev1['low'])

        if room_down and clean_bear and (breakout_down or pullback_down):
            setup_type = "Kasir Sipò (Breakout)" if breakout_down else "Rejè Pullback Baissier"
            msg = (
                f"🤖 ROMARIO PRO — PRICE ACTION SCANNER 💎\n"
                f"🔴 PUT | {pair} (Payout: {payout}%)\n"
                f"📊 Estrikti 30 Bouji: Baissier (LH + LL + Last5 OK)\n"
                f"🧱 Nivo 30m: Sipò {sup_30:.5f} | Rezistans {res_30:.5f}\n"
                f"🕯️ Konfigirasyon: {setup_type}\n"
                f"📐 Anatomi Bouji: Kò {body_pct:.0f}% | Mèch Anba {bot_wick_pct:.0f}%\n"
                f"🎯 Kot Referans: {price:.5f}\n"
                f"⏭️ Next Candle: {next_candle_str} (60s | UTC-5)\n"
                f"⚠️ Analiz teknik Price Action, pa garanti WIN."
            )
            return "PUT", msg

    return None, None

def run_scanner():
    print("🚀 ROMARIO PRO PRICE ACTION SCANNER (30 BOUIJI) DEMARE...")
    batch_index  = 0
    last_rotate  = 0
    active_batch = []

    while True:
        try:
            now = time.time()
            all_symbols = get_symbols_safe()
            eligible = [
                s for s in all_symbols
                if s["payout"] >= MIN_PAYOUT
                and s["pair"] not in EXOTIC_BLACKLIST
                and now >= pair_cooldown.get(s["pair"], 0)
            ]

            if not eligible:
                time.sleep(10)
                continue

            if not active_batch or (now - last_rotate) >= BATCH_ROTATE:
                start = (batch_index * BATCH_SIZE) % len(eligible)
                active_batch = eligible[start:start + BATCH_SIZE]
                batch_index += 1
                last_rotate = now
                print(f"[SCAN] Monitoring: {[x['pair'] for x in active_batch]}")

            utc_now        = datetime.datetime.now(datetime.timezone.utc)
            est_now        = utc_now - datetime.timedelta(hours=5)
            seconds_left   = 60 - est_now.second
            next_candle_dt = (est_now + datetime.timedelta(seconds=seconds_left)).replace(second=0, microsecond=0)
            next_candle_str = next_candle_dt.strftime("%I:%M:%S %p")
            candle_key     = next_candle_dt.strftime("%Y-%m-%d %H:%M")

            if 8 <= seconds_left <= 11:
                for item in active_batch:
                    pair   = item["pair"]
                    payout = item["payout"]

                    if sent_candles.get(pair) == candle_key:
                        continue

                    df = fetch_candles(pair, count=40)
                    direction, msg = analyze_price_action_30(df, pair, payout, next_candle_str)

                    if direction and msg:
                        sent_candles[pair] = candle_key
                        send_telegram(msg)
                        print(f"[SIGNAL SENT] {pair} -> {direction} @ {next_candle_str}")

                    time.sleep(0.35)

            time.sleep(SCAN_INTERVAL)

        except Exception as e:
            print(f"[LOOP ERROR] {e}")
            time.sleep(10)

run_scanner()
