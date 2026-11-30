import os
import sys
import json
import math
import time
import logging
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# =====================================================
# 1. PARAMÈT JENERAL - ROMARIO PRO (5/6 STRICT NO-OPPOSITE, PULLBACK BONUS, VOLATILITY FILTER, 2-3s ENTRY, UTC-5)
# =====================================================
VERSION = "ROMARIO PRO"

BASE_URL = "https://otcharts.com"
VENUE = "otc"
TIMEFRAME = 60            # Graf 1 minit (M1)
EXPIRATION = 60           # Ekspirasyon 60 segonn (1 minit)
MIN_PAYOUT = 85.0         # Chanje a 85.0 oswa 92.0 selon sa w vle aksepte sou OTCharts
CONFIRM_WINDOW_MAX = 3    # Verifikasyon nan dènye 2-3 segonn anvan fèmti bouji a
CONFIRM_WINDOW_MIN = 2    # Omwen 2s anvan fèmti bouji a
MAX_SIGNALS_PER_RUN = 1   # Kanpe otomatikman aprè 1 sèl siyal
MAX_WAIT_SECONDS = 300    # Chèche yon opòtinite nan 5 minit max
MAX_STREAM_PAIRS = 4      # Siveye 4 pè sou /v1/stream

CANCEL_COOLDOWN_SEC = 12  # Poz 12s aprè yon anilasyon pou pa voye lòt siyal rapid

MIN_STRONG_SCORE = 10     # Minimòm fòs pou siyal la solid (sou 12 pwen)
MIN_STRATEGIES_PASS = 5   # 5/6 estrateji pase (san okenn vote kont direksyon an)
MIN_ADX = 17.0            # Filtè tandans
MIN_HIST_SAMPLES = 5      # Minimòm ka istorik pou kalkile istwa reyèl
MIN_REAL_WIN_PCT = 40     # Ranje pousantaj 40% rive 100%

CANDLE_LIMIT = 100
MIN_CANDLES = 55
MAX_RECONNECTS = 5

# Evite mache ki gen spik brital, mache plat lannwit, oswa pè tankou KES / VIX
TOXIC_CURRENCIES = (
    "TRY", "ZAR", "MXN", "BRL", "PLN", "RUB", "INR", "CNH", "THB",
    "HUF", "SEK", "NOK", "MYR", "SYP", "NGN", "IDR", "OMR", "MAD", "YER", "CNY",
    "KES", "VIX"
)

API_CONNECT_TIMEOUT = 4
API_READ_TIMEOUT = 10

TELEGRAM_ATTEMPTS = 3
TELEGRAM_TIMEOUT = (1, 2)

# Lè egzak itilizatè a: UTC-5
USER_TZ = timezone(timedelta(hours=-5))

API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

_thread_local = threading.local()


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
            "User-Agent": "RomarioProM1/7.4",
            "Accept": "application/json"
        })
    return _thread_local.session


def format_price(value):
    return f"{float(value):.8f}".rstrip("0").rstrip(".")


def is_clean_pair(symbol):
    up = symbol.upper()
    return not any(code in up for code in TOXIC_CURRENCIES)


def compute_utc5_entry_timestamp(seconds_left_in_bar):
    """
    Kalkile timestamp pwochen ouvèti bouji 60s la apati lè UTC-5 aktyèl la.
    """
    rem = max(1, min(TIMEFRAME, int(round(seconds_left_in_bar))))
    now_utc5_epoch = datetime.now(USER_TZ).timestamp()
    next_minute_utc5 = ((int(now_utc5_epoch) // TIMEFRAME) + 1) * TIMEFRAME
    if abs(next_minute_utc5 - (now_utc5_epoch + rem)) <= 4:
        return next_minute_utc5
    return int(round(now_utc5_epoch + rem))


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
    for attempt in range(1, TELEGRAM_ATTEMPTS + 1):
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


def send_pre_signal_pair_alert(symbol, sec_left):
    msg = f"⚡ {symbol} | {sec_left}s"
    send_telegram_fn(msg)


def send_cancelled_pair_alert(symbol, reason):
    msg = f"❌ {symbol} anile ({reason})"
    send_telegram_fn(msg)


# =====================================================
# 2. KALKIL ENDIKATÈ YO (RSI 14, MACD, BB, EMA 9
