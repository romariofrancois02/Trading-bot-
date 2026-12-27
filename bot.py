import time
import datetime
import requests
import numpy as np
import pandas as pd

# ==============================================================================
# 1. PARAMÈT KONFIGIRASYON (RANPLI TOKEN AK CHAT_ID OU)
# ==============================================================================
TELEGRAM_TOKEN = "METE_TELEGRAM_BOT_TOKEN_OU_LA"
CHAT_ID        = "METE_TELEGRAM_CHAT_ID_OU_LA"

MIN_PAYOUT     = 88        # Aksepte tout pè >= 88% payout
SCAN_INTERVAL  = 2.0       # Tcheke bouji yo chak 2 segonn
BATCH_SIZE     = 6         # Eskane 6 pè alafwa
BATCH_ROTATE   = 120       # Chanje gwoup pè chak 2 minit (evite rate-limit)

# Bloke sèlman 2 pè ki pa gen mouvman reyèl (louvri rès pè ekzotik yo pou plis siyal)
EXOTIC_BLACKLIST = {
    "IRRUSD_otc",
    "GME_otc"
}

# ==============================================================================
# 2. MEMWA & PWOTEKSYON RATE-LIMIT (OTCHARTS ANTI-BAN)
# ==============================================================================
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

def get_symbols_safe(raw_fetch_symbols_func):
    """Rale lis pè yo 1 sèl fwa chak 10 minit. Si gen rate-limit, tann 45s."""
    global cached_symbols, last_symbol_fetch
    now = time.time()

    if cached_symbols and (now - last_symbol_fetch) < 600:
        return cached_symbols

    try:
        symbols = raw_fetch_symbols_func()
        if symbols:
            cached_symbols = symbols
            last_symbol_fetch = now
            print(f"[INFO] Lis pè mete ajou: {len(cached_symbols)} pè disponib.")
            return cached_symbols
    except Exception as e:
        print(f"[WARN] OTCharts rate limit sou Symbol list; pòz 45s... ({e})")
        time.sleep(45)

    return cached_symbols

def register_loss(pair):
    """Rele fonksyon sa a si yon trade pèdi pou mete pè a an pòz 60 minit."""
    pair_cooldown[pair] = time.time() + 3600

# ==============================================================================
# 3. MOTÈ ANALIZ PRICE ACTION 30 BOUJI (SÈVO SCANNER LA)
# ==============================================================================
def analyze_price_action_30(df, pair, payout, next_candle_str):
    """
    - 30 Bouji: Trase gran Sipò & Rezistans ekran an
    - 15 Bouji: Li estrikti tandans lan (HH/HL oswa LH/LL)
    - 4 Bouji: Bloke mouvman ki deja fatige (4 bouji menm koulè)
    - Anatomi Bouji: Kò >= 62% & Mèch kont direksyon <= 15%
    """
    if df is None or len(df) < 35:
        return None, None

    # 1. Pwoteksyon kont 4 bouji menm koulè youn apre lòt
    last4 = df.iloc[-4:]
    if all(last4['close'] > last4['open']) or all(last4['close'] < last4['open']):
        return None, None

    w30     = df.iloc[-31:-1]   # 30 bouji pou Sipò & Rezistans reyèl
    w15     = df.iloc[-16:-1]   # 15 bouji pou Estrikti Tandans lan
    last5   = df.iloc[-6:-1]    # 5 dènye bouji (anti-viraj)
    c_prev1 = df.iloc[-2]       # Dènye bouji ki fèmen
    c_curr  = df.iloc[-1]       # Bouji aktyèl la (a 8-11s rete)
    price   = float(c_curr['close'])

    # 2. Gran Sipò & Rezistans sou 30 bouji
    res_30   = float(w30['high'].max())
    sup_30   = float(w30['low'].min())
    range_30 = (res_30 - sup_30) + 1e-9

    # Sipò & Rezistans lokal (12 bouji anvan 2 dènye yo)
    sr_local   = df.iloc[-15:-3]
    res_level  = float(sr_local['high'].max())
    sup_level  = float(sr_local['low'].min())
    box_height = (res_level - sup_level) + 1e-9

    # 3. Estrikti Mache sou 15 bouji (Premye 7 vs Dènye 8)
    first_half  = w15.iloc[:7]
    second_half = w15.iloc[7:]
    hh = second_half['high'].max() > first_half['high'].max()
    hl = second_half['low'].min() > first_half['low'].min()
    lh = second_half['high'].max() < first_half['high'].max()
    ll = second_half['low'].min() < first_half['low'].min()

    # 4. Anatomi Bouji Aktyèl la
    curr_range   = (c_curr['high'] - c_curr['low']) + 1e-9
    curr_body    = abs(c_curr['close'] - c_curr['open'])
    body_pct     = (curr_body / curr_range) * 100.0
    top_wick_pct = ((c_curr['high'] - max(c_curr['open'], c_curr['close'])) / curr_range) * 100.0
    bot_wick_pct = ((min(c_curr['open'], c_curr['close']) - c_curr['low']) / curr_range) * 100.0

    # --- SCENARIO A: STRUCTURE HAUSSIÈRE (CALL) ---
    last5_not_falling = (price > last5['close'].mean()) and (price > c_prev1['low'])
    if (hh and hl) and last5_not_falling:
        room_up = (res_30 - price) > (range_30 * 0.12) or (price > res_30)
        clean_bull = (c_curr['close'] > c_curr['open']) and (body_pct >= 62.0) and (top_wick_pct <= 15.0)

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

    # --- SCENARIO B: STRUCTURE BAISSIÈRE (PUT) ---
    last5_not_rising = (price < last5['close'].mean()) and (price < c_prev1['high'])
    if (lh and ll) and last5_not_rising:
        room_down = (price - sup_30) > (range_30 * 0.12) or (price < sup_30)
        clean_bear = (c_curr['close'] < c_curr['open']) and (body_pct >= 62.0) and (bot_wick_pct <= 15.0)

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

# ==============================================================================
# 4. KONEKSYON OTCHARTS (DEVLOPÈ A KONEKTE 2 FONKSYON API LI YO LA A)
# ==============================================================================
def fetch_otcharts_symbols_from_api():
    # TODO (Devlopè): Mete fonksyon ki rale lis pè OTC + payout ou deja genyen an la a
    raise NotImplementedError("Konekte fonksyon symbol list OTCharts ou a isit la")

def fetch_otcharts_candles_from_api(pair, count=40):
    # TODO (Devlopè): Mete fonksyon ki rale dènye `count` bouji M1 (DataFrame: open, high, low, close)
    raise NotImplementedError("Konekte fonksyon bouji M1 OTCharts ou a isit la")

# ==============================================================================
# 5. BOUK PRENSIPAL SCANNER OTOMATIK LA
# ==============================================================================
def run_scanner():
    print("🚀 ROMARIO PRO PRICE ACTION SCANNER (30 BOUIJI) DEMARE...")
    batch_index = 0
    last_rotate = 0
    active_batch = []

    while True:
        try:
            now = time.time()
            # 1. Rale & filtre pè ki kalifye yo (san rate-limit)
            all_symbols = get_symbols_safe(fetch_otcharts_symbols_from_api)
            eligible = [
                s for s in all_symbols
                if s["payout"] >= MIN_PAYOUT
                and s["pair"] not in EXOTIC_BLACKLIST
                and now >= pair_cooldown.get(s["pair"], 0)
            ]

            if not eligible:
                time.sleep(10)
                continue

            # 2. Wotasyon gwoup pè chak 120 segonn
            if not active_batch or (now - last_rotate) >= BATCH_ROTATE:
                start = (batch_index * BATCH_SIZE) % len(eligible)
                active_batch = eligible[start:start + BATCH_SIZE]
                batch_index += 1
                last_rotate = now
                print(f"[SCAN] Monitoring: {[x['pair'] for x in active_batch]}")

            # 3. Kalkile konbyen segonn ki rete nan bouji M1 aktyèl la
            utc_now = datetime.datetime.now(datetime.timezone.utc)
            est_now = utc_now - datetime.timedelta(hours=5)
            seconds_left = 60 - est_now.second
            next_candle_dt = (est_now + datetime.timedelta(seconds=seconds_left)).replace(second=0, microsecond=0)
            next_candle_str = next_candle_dt.strftime("%I:%M:%S %p")
            candle_key = next_candle_dt.strftime("%Y-%m-%d %H:%M")

            # 4. Voye siyal dirèkteman lè 8s a 11s rete (san PREPARE)
            if 8 <= seconds_left <= 11:
                for item in active_batch:
                    pair = item["pair"]
                    payout = item["payout"]

