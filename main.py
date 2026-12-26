import asyncio
import html
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import httpx


def load_env(path: str = ".env") -> None:
    if not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)


def _resolve_state_file() -> str:
    env_p = os.getenv("STATE_FILE", "").strip()
    if env_p:
        return env_p
    for d in (os.getenv("DATA_DIR", "").strip(), "/app/data", "/data", "/var/data"):
        if d and os.path.isdir(d) and os.access(d, os.W_OK):
            return os.path.join(d, "ton_state.json")
    return ".ton_state.json"


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    logging.error("Не задана переменная BOT_TOKEN — добавьте её в настройки хостинга или в .env")
    sys.exit(1)

CHANNEL_ID = os.getenv("CHANNEL_ID", "@gram_parser").strip()
LINK_URL = os.getenv("LINK_URL", "https://t.me/gram_parser").strip()
INTERVAL_SEC = int(os.getenv("INTERVAL_SEC", "300"))       # 300 сек = 5 минут
ALIGN_TO_CLOCK = os.getenv("ALIGN_TO_CLOCK", "1") == "1"   # 1 = ровно в :00, :05, :10...
MIN_DECIMALS = int(os.getenv("MIN_DECIMALS", "4"))         # минимум знаков после запятой (без округления)
STATE_FILE = _resolve_state_file()


@dataclass
class PriceData:
    source: str
    price: Decimal
    open_5m: Decimal | None = None


def to_dec(val) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val).strip())
    except InvalidOperation:
        return None


def fmt_exact(d: Decimal, min_decimals: int = MIN_DECIMALS) -> str:
    """Точный вывод числа без округлений и без научной записи (1e-5)."""
    s = format(d, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        frac = frac.rstrip("0")
        if len(frac) < min_decimals:
            frac = frac.ljust(min_decimals, "0")
        return f"{whole}.{frac}" if frac else whole
    if min_decimals > 0:
        return f"{s}.{'0' * min_decimals}"
    return s


def fmt_pct_5m(cur: Decimal, prev: Decimal | None) -> str:
    if prev is None or prev == 0:
        return "(0.00%)"
    pct = (cur - prev) / prev * Decimal("100")
    rounded = pct.quantize(Decimal("0.01"))
    if rounded > 0:
        return f"(+{rounded:.2f}%)"
    if rounded < 0:
        return f"({rounded:.2f}%)"
    return "(0.00%)"


def load_prev_price() -> Decimal | None:
    if not os.path.isfile(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data.get("ts", 0))
        if time.time() - ts > max(INTERVAL_SEC * 2, 600):
            return None
        return to_dec(data.get("price"))
    except Exception:
        return None


def save_prev_price(price: Decimal) -> None:
    try:
        parent = os.path.dirname(os.path.abspath(STATE_FILE))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"price": format(price, "f"), "ts": time.time()}, f)
    except Exception:
        logging.warning("Не удалось сохранить %s", STATE_FILE)


# --- Источники цен (цепочка с автопереключением) ---

async def fetch_bybit(client: httpx.AsyncClient, need_5m_open: bool = False) -> PriceData:
    r = await client.get(
        "https://api.bybit.com/v5/market/tickers",
        params={"category": "spot", "symbol": "TONUSDT"},
    )
    r.raise_for_status()
    item = r.json()["result"]["list"][0]
    price = to_dec(item.get("lastPrice"))
    if price is None:
        raise ValueError("Bybit: empty lastPrice")

    open_5m = None
    if need_5m_open:
        try:
            kr = await client.get(
                "https://api.bybit.com/v5/market/kline",
                params={"category": "spot", "symbol": "TONUSDT", "interval": "5", "limit": "2"},
            )
            kr.raise_for_status()
            klist = kr.json()["result"]["list"]
            if len(klist) >= 2:
                open_5m = to_dec(klist[1][1])
            elif klist:
                open_5m = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(source="Bybit", price=price, open_5m=open_5m)


async def fetch_okx(client: httpx.AsyncClient, need_5m_open: bool = False) -> PriceData:
    r = await client.get(
        "https://www.okx.com/api/v5/market/ticker",
        params={"instId": "TON-USDT"},
    )
    r.raise_for_status()
    item = r.json()["data"][0]
    price = to_dec(item.get("last"))
    if price is None:
        raise ValueError("OKX: empty last")

    open_5m = None
    if need_5m_open:
        try:
            kr = await client.get(
                "https://www.okx.com/api/v5/market/candles",
                params={"instId": "TON-USDT", "bar": "5m", "limit": "2"},
            )
            kr.raise_for_status()
            klist = kr.json()["data"]
            if len(klist) >= 2:
                open_5m = to_dec(klist[1][1])
            elif klist:
                open_5m = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(source="OKX", price=price, open_5m=open_5m)


async def fetch_binance(client: httpx.AsyncClient, need_5m_open: bool = False) -> PriceData:
    r = await client.get(
        "https://api.binance.com/api/v3/ticker/price",
        params={"symbol": "TONUSDT"},
    )
    r.raise_for_status()
    price = to_dec(r.json().get("price"))
    if price is None:
        raise ValueError("Binance: empty price")

    open_5m = None
    if need_5m_open:
        try:
            kr = await client.get(
                "https://api.binance.com/api/v3/klines",
                params={"symbol": "TONUSDT", "interval": "5m", "limit": "2"},
            )
            kr.raise_for_status()
            klist = kr.json()
            if klist:
                open_5m = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(source="Binance", price=price, open_5m=open_5m)


async def fetch_mexc(client: httpx.AsyncClient, need_5m_open: bool = False) -> PriceData:
    r = await client.get(
        "https://api.mexc.com/api/v3/ticker/price",
        params={"symbol": "TONUSDT"},
    )
    r.raise_for_status()
    price = to_dec(r.json().get("price"))
    if price is None:
        raise ValueError("MEXC: empty price")

    open_5m = None
    if need_5m_open:
        try:
            kr = await client.get(
                "https://api.mexc.com/api/v3/klines",
                params={"symbol": "TONUSDT", "interval": "5m", "limit": "2"},
            )
            kr.raise_for_status()
            klist = kr.json()
            if klist:
                open_5m = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(source="MEXC", price=price, open_5m=open_5m)


FETCHERS = (fetch_bybit, fetch_okx, fetch_binance, fetch_mexc)


async def get_ton_price(client: httpx.AsyncClient, need_5m_open: bool = False) -> PriceData:
    last_err = None
    for fn in FETCHERS:
        try:
            return await fn(client, need_5m_open=need_5m_open)
        except Exception as e:
            logging.warning("Источник %s не ответил: %r", fn.__name__, e)
            last_err = e
    raise RuntimeError(f"Все биржи недоступны: {last_err!r}")


def build_message(price: Decimal, prev_price: Decimal | None) -> str:
    """Формат:
    $0.7378
    (+0.18%)
    Весь текст — синяя кликабельная ссылка на канал.
    """
    href = html.escape(LINK_URL, quote=True)
    line1 = f"${fmt_exact(price)}"
    line2 = fmt_pct_5m(price, prev_price)
    return f'<a href="{href}">{line1}</a>\n<a href="{href}">{line2}</a>'


async def send_to_channel(client: httpx.AsyncClient, text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHANNEL_ID,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    for _ in range(3):
        r = await client.post(url, json=payload)
        if r.status_code == 429:
            retry_after = r.json().get("parameters", {}).get("retry_after", 5)
            logging.warning("Telegram 429, ждём %s сек", retry_after)
            await asyncio.sleep(retry_after + 1)
            continue
        r.raise_for_status()
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API error: {body}")
        return


def seconds_until_next_tick() -> float:
    if not ALIGN_TO_CLOCK or INTERVAL_SEC <= 0:
        return max(5, INTERVAL_SEC)
    rem = INTERVAL_SEC - (time.time() % INTERVAL_SEC)
    return rem if rem >= 1 else INTERVAL_SEC


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    prev_price: Decimal | None = load_prev_price()
    timeout = httpx.Timeout(12.0, connect=6.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        logging.info(
            "TON парсер запущен -> канал %s, интервал %d сек, state=%s",
            CHANNEL_ID, INTERVAL_SEC, STATE_FILE,
        )
        while not stop_event.is_set():
            try:
                data = await get_ton_price(client, need_5m_open=(prev_price is None))
                base_price = prev_price if prev_price is not None else data.open_5m
                text = build_message(data.price, base_price)
                await send_to_channel(client, text)
                prev_price = data.price
                save_prev_price(prev_price)
                logging.info(
                    "Отправлено: $%s %s (%s)",
                    fmt_exact(data.price),
                    fmt_pct_5m(data.price, base_price),
                    data.source,
                )
            except Exception as e:
                logging.exception("Ошибка цикла: %r", e)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=seconds_until_next_tick())
            except asyncio.TimeoutError:
                pass

    logging.info("TON парсер остановлен корректно")


if __name__ == "__main__":
    asyncio.run(main())
