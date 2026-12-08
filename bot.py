import time

# --- 1. PARAMÈT CONFIG (FIJE POU BON) ---
MIN_PAYOUT = 85
ADX_MIN = 23.5
CALL_RSI_MIN, CALL_RSI_MAX = 42.0, 64.5
PUT_RSI_MIN, PUT_RSI_MAX = 38.5, 58.0
SR_MARGIN = 0.08

# Tout gwo deviz Forex + Tout gwo Aksyon OTC (san pè ekzotik mouri)
ALLOWED_CURRENCIES = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"}
EXOTIC_BLACKLIST = {
    "IRRUSD_otc", "USDIDR_otc", "USDVND_otc", "NGNUSD_otc", "AEDCNY_otc",
    "BHDCNY_otc", "OMRCNY_otc", "ZARUSD_otc", "USDCOP_otc", "SARCNY_otc",
    "EURRUB_otc", "USDDZD_otc", "USDRUB_otc", "CHFNOK_otc", "USDNOK_otc", "USDSEK_otc"
}

sent_candles = {}
pair_cooldown = {}

def is_pair_allowed(pair, payout):
    if payout < MIN_PAYOUT or pair in EXOTIC_BLACKLIST:
        return False
    if pair in pair_cooldown and time.time() < pair_cooldown[pair]:
        return False
    # Aksepte tout aksyon (ex: #AAPL_otc, AMZN_otc, COIN_otc) ak tout pè Forex pwòp
    clean = pair.replace("_otc", "")
    if pair.startswith("#") or len(clean) != 6:
        return True
    return (clean[:3] in ALLOWED_CURRENCIES and clean[3:] in ALLOWED_CURRENCIES)

def can_send_signal(pair, next_candle_time):
    if sent_candles.get(pair) == next_candle_time:
        return False
    sent_candles[pair] = next_candle_time
    return True

def register_loss(pair):
    """Pòz 60 minit apre 1 LOSS sou menm pè a."""
    pair_cooldown[pair] = time.time() + 3600

# --- 2. MOTEUR FINAL: 7W-3L PULLBACK OUBYEN 4 STRATEGIES (2/4) ---
def get_final_signal(df, votes_4, rsi, prev_rsi, adx, ema20, ema50):
    """
    votes_4 = {'AUTO_CHART': 'CALL'/'PUT'/None, 'LEVELS_PLUS': ..., 'POC_30': ..., 'POC_120': ...}
    """
    price = df['close'].iloc[-1]

    # Gadyen Anti-Konsolidasyon & Fòs Mache
    ema_gap = abs(ema20 - ema50) / price
    if adx < ADX_MIN or ema_gap < 0.0003:
        return None, "weak_or_flat_market"

    # Support & Resistance (8%)
    recent_20 = df.iloc[-21:-1]
    highest_20 = recent_20['high'].max()
    lowest_20 = recent_20['low'].min()
    price_range = highest_20 - lowest_20
    resistance_zone = highest_20 - (price_range * SR_MARGIN)
    support_zone = lowest_20 + (price_range * SR_MARGIN)

    # Konte vòt 4 estrateji yo
    call_4 = sum(1 for v in votes_4.values() if v == "CALL")
    put_4 = sum(1 for v in votes_4.values() if v == "PUT")

    # Vrè Pullback 7W-3L
    c_minus_2 = df.iloc[-2]
    c_minus_3 = df.iloc[-3]
    c_minus_4 = df.iloc[-4]

    pullback_call = (
        (c_minus_2['close'] < c_minus_2['open']) and
        (c_minus_3['close'] > c_minus_3['open']) and
        (c_minus_4['close'] > c_minus_4['open']) and
        (rsi > prev_rsi)
    )

    pullback_put = (
        (c_minus_2['close'] > c_minus_2['open']) and
        (c_minus_3['close'] < c_minus_3['open']) and
        (c_minus_4['close'] < c_minus_4['open']) and
        (rsi < prev_rsi)
    )

    # --- CHEMEN CALL (7W-3L Pullback OUBYEN 2/4 Strategies san okenn vòt PUT) ---
    if price > ema20 and price > ema50 and price < resistance_zone and (CALL_RSI_MIN <= rsi <= CALL_RSI_MAX):
        if put_4 == 0 and (pullback_call or (call_4 >= 2 and rsi > prev_rsi)):
            reason = "7W3L_PULLBACK" if pullback_call else f"4STRAT_{call_4}/4"
            return "CALL", f"CALL_OK ({reason})"

    # --- CHEMEN PUT (7W-3L Pullback OUBYEN 2/4 Strategies san okenn vòt CALL) ---
    if price < ema20 and price < ema50 and price > support_zone and (PUT_RSI_MIN <= rsi <= PUT_RSI_MAX):
        if call_4 == 0 and (pullback_put or (put_4 >= 2 and rsi < prev_rsi)):
            reason = "7W3L_PULLBACK" if pullback_put else f"4STRAT_{put_4}/4"
            return "PUT", f"PUT_OK ({reason})"

    return None, "no_setup"
