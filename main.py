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
            return os.path.join(d, "gram_state.json")
    return ".gram_state.json"


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    logging.error("Не задана переменная BOT_TOKEN — добавьте её в настройки хостинга или в .env")
    sys.exit(1)

CHANNEL_ID = os.getenv("CHANNEL_ID", "@gram_parser").strip()
LINK_URL = os.getenv("LINK_URL", "https://t.me/gram_parser").strip()
INTERVAL_SEC = max(10, int(os.getenv("INTERVAL_SEC", "120")))   # 120 = 2 мин (60 = 1 мин, 180 = 3 мин, 300 = 5 мин)
ALIGN_TO_CLOCK = os.getenv("ALIGN_TO_CLOCK", "0") == "1"        # 0 = строго каждые INTERVAL_SEC без кривого 1-го шага
MIN_DECIMALS = int(os.getenv("MIN_DECIMALS", "4"))              # минимум знаков после запятой (без округления)
STATE_FILE = _resolve_state_file()
HEALTH_PORT = int(os.getenv("PORT", "0") or "0")                # HTTP 200 OK на PORT, если хостинг пингует контейнер


@dataclass
class PriceData:
    source: str
    price: Decimal
    open_prev: Decimal | None = None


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


def fmt_interval_label(sec: int) -> str:
    """Склонение периода для подписи: 'за 1 минуту', 'за 2 минуты', 'за 3 минуты', 'за 5 минут'."""
    if sec >= 60 and sec % 60 == 0:
        m = sec // 60
        m10, m100 = m % 10, m % 100
        if m10 == 1 and m100 != 11:
            unit = "минуту"
        elif 2 <= m10 <= 4 and not (12 <= m100 <= 14):
            unit = "минуты"
        else:
            unit = "минут"
        return f"за {m} {unit}"
    return f"за {sec} сек"


def fmt_pct_interval(cur: Decimal, prev: Decimal | None, interval_sec: int = INTERVAL_SEC) -> str:
    lbl = fmt_interval_label(interval_sec)
    if prev is None or prev == 0:
        return f"(0.00% {lbl})"
    pct = (cur - prev) / prev * Decimal("100")
    rounded = pct.quantize(Decimal("0.01"))
    if rounded > 0:
        return f"(+{rounded:.2f}% {lbl})"
    if rounded < 0:
        return f"({rounded:.2f}% {lbl})"
    return f"(0.00% {lbl})"


def load_state() -> tuple[Decimal | None, float]:
    """Возвращает (prev_price, last_sent_ts)."""
    if not os.path.isfile(STATE_FILE):
        return None, 0.0
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data.get("ts", 0))
        price = to_dec(data.get("price"))
        return price, ts
    except Exception:
        return None, 0.0


def save_state(price: Decimal, ts: float | None = None) -> None:
    try:
        parent = os.path.dirname(os.path.abspath(STATE_FILE))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"price": format(price, "f"), "ts": time.time() if ts is None else ts}, f)
    except Exception:
        logging.warning("Не удалось сохранить %s", STATE_FILE)


def _check_fresh(ts_ms_or_s: int | float | str | None, max_age_sec: int = 900) -> None:
    """Отсекает делистнутые/замороженные тикеры, у которых данные старые."""
    if ts_ms_or_s is None or ts_ms_or_s == "":
        return
    v = float(ts_ms_or_s)
    if v > 1e12:
        v /= 1000.0
    if v > 0 and (time.time() - v) > max_age_sec:
        raise ValueError(f"Устаревшие данные биржи (возраст {int(time.time() - v)}с)")


def _candle_mins() -> int:
    return max(1, round(INTERVAL_SEC / 60))


# --- Источники цен GRAM / USDT с проверкой живого рынка ---

async def fetch_okx(client: httpx.AsyncClient, need_open: bool = False) -> PriceData:
    r = await client.get(
        "https://www.okx.com/api/v5/market/ticker",
        params={"instId": "GRAM-USDT"},
    )
    r.raise_for_status()
    data = r.json().get("data") or []
    if not data:
        raise ValueError("OKX: empty data")
    item = data[0]
    price = to_dec(item.get("last"))
    vol = to_dec(item.get("vol24h")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError("OKX: inactive pair GRAM-USDT")
    _check_fresh(item.get("ts"))

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://www.okx.com/api/v5/market/candles",
                params={"instId": "GRAM-USDT", "bar": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json().get("data") or []
            if klist:
                open_prev = to_dec(klist[min(mins, len(klist) - 1)][1])
        except Exception:
            pass
    return PriceData(source="OKX", price=price, open_prev=open_prev)


async def fetch_bybit(client: httpx.AsyncClient, need_open: bool = False) -> PriceData:
    r = await client.get(
        "https://api.bybit.com/v5/market/tickers",
        params={"category": "spot", "symbol": "GRAMUSDT"},
    )
    r.raise_for_status()
    lst = (r.json().get("result") or {}).get("list") or []
    if not lst:
        raise ValueError("Bybit: empty list")
    item = lst[0]
    price = to_dec(item.get("lastPrice"))
    vol = to_dec(item.get("volume24h")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError("Bybit: inactive pair GRAMUSDT")

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.bybit.com/v5/market/kline",
                params={"category": "spot", "symbol": "GRAMUSDT", "interval": "1", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = (kr.json().get("result") or {}).get("list") or []
            if klist:
                open_prev = to_dec(klist[min(mins, len(klist) - 1)][1])
        except Exception:
            pass
    return PriceData(source="Bybit", price=price, open_prev=open_prev)


async def fetch_gate(client: httpx.AsyncClient, need_open: bool = False) -> PriceData:
    r = await client.get(
        "https://api.gateio.ws/api/v4/spot/tickers",
        params={"currency_pair": "GRAM_USDT"},
    )
    r.raise_for_status()
    arr = r.json() or []
    if not arr:
        raise ValueError("Gate: empty list")
    item = arr[0]
    price = to_dec(item.get("last"))
    vol = to_dec(item.get("base_volume")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError("Gate: inactive pair GRAM_USDT")

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.gateio.ws/api/v4/spot/candlesticks",
                params={"currency_pair": "GRAM_USDT", "interval": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json() or []
            # Gate: oldest-first [ts, quote_vol, close, high, low, open, base_vol, closed]
            if klist:
                open_prev = to_dec(klist[0][5])
        except Exception:
            pass
    return PriceData(source="Gate", price=price, open_prev=open_prev)


async def fetch_binance(client: httpx.AsyncClient, need_open: bool = False) -> PriceData:
    r = await client.get(
        "https://api.binance.com/api/v3/ticker/24hr",
        params={"symbol": "GRAMUSDT"},
    )
    r.raise_for_status()
    item = r.json()
    price = to_dec(item.get("lastPrice"))
    vol = to_dec(item.get("volume")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError("Binance: inactive pair GRAMUSDT")
    _check_fresh(item.get("closeTime"))

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.binance.com/api/v3/klines",
                params={"symbol": "GRAMUSDT", "interval": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json() or []
            if klist:
                open_prev = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(source="Binance", price=price, open_prev=open_prev)


async def fetch_mexc(client: httpx.AsyncClient, need_open: bool = False) -> PriceData:
    r = await client.get(
        "https://api.mexc.com/api/v3/ticker/24hr",
        params={"symbol": "GRAMUSDT"},
    )
    r.raise_for_status()
    item = r.json()
    price = to_dec(item.get("lastPrice"))
    vol = to_dec(item.get("volume")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError("MEXC: inactive pair GRAMUSDT")
    _check_fresh(item.get("closeTime"))

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.mexc.com/api/v3/klines",
                params={"symbol": "GRAMUSDT", "interval": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json() or []
            if klist:
                open_prev = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(source="MEXC", price=price, open_prev=open_prev)


FETCHERS = [fetch_okx, fetch_bybit, fetch_gate, fetch_binance, fetch_mexc]
_preferred_idx = 0


async def get_gram_price(client: httpx.AsyncClient, need_open: bool = False) -> PriceData:
    """Сначала опрашивает последнюю рабочую биржу, чтобы не терять секунды на таймаутах."""
    global _preferred_idx
    n = len(FETCHERS)
    last_err = None
    for offset in range(n):
        idx = (_preferred_idx + offset) % n
        fn = FETCHERS[idx]
        try:
            res = await fn(client, need_open=need_open)
            _preferred_idx = idx
            return res
        except Exception as e:
            logging.warning("Источник %s пропущен: %r", fn.__name__, e)
            last_err = e
    raise RuntimeError(f"Все биржи недоступны для GRAM/USDT: {last_err!r}")


def build_message(price: Decimal, prev_price: Decimal | None, interval_sec: int = INTERVAL_SEC) -> str:
    """Формат:
    $0.7378
    (-0.13% за 2 минуты)
    Весь текст — синяя кликабельная ссылка на канал.
    """
    href = html.escape(LINK_URL, quote=True)
    line1 = f"${fmt_exact(price)}"
    line2 = fmt_pct_interval(price, prev_price, interval_sec)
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


def next_aligned_ts(now_ts: float) -> float:
    return ((int(now_ts) // INTERVAL_SEC) + 1) * INTERVAL_SEC


async def start_health_server(port: int):
    """Минимальный HTTP-ответ 200 OK на PORT, чтобы хостинг не перезапускал контейнер по healthcheck."""
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle, host="0.0.0.0", port=port)
    logging.info("HTTP healthcheck слушает порт %d", port)
    return server


async def wait_until(stop_event: asyncio.Event, target_ts: float) -> None:
    delay = target_ts - time.time()
    if delay <= 0:
        return
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
    except asyncio.TimeoutError:
        pass


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    health_srv = None
    if HEALTH_PORT > 0:
        try:
            health_srv = await start_health_server(HEALTH_PORT)
        except Exception as e:
            logging.warning("Не удалось поднять healthcheck на порту %d: %r", HEALTH_PORT, e)

    prev_price, last_ts = load_state()
    now_ts = time.time()
    if last_ts > 0 and (now_ts - last_ts) > max(INTERVAL_SEC * 2, 600):
        prev_price = None

    # Строгий планировщик без сдвига интервала
    if last_ts > 0 and (now_ts - last_ts) < INTERVAL_SEC:
        next_ts = next_aligned_ts(now_ts) if ALIGN_TO_CLOCK else (last_ts + INTERVAL_SEC)
    elif ALIGN_TO_CLOCK:
        next_ts = next_aligned_ts(now_ts)
    else:
        next_ts = now_ts  # первый пост сразу, далее строго каждые INTERVAL_SEC

    # Короткий таймаут (5с), чтобы при сбое одной биржи не сбивать расписание
    timeout = httpx.Timeout(5.0, connect=3.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        logging.info(
            "GRAM/USDT парсер запущен -> канал %s, интервал %d сек (%s), align=%s, state=%s",
            CHANNEL_ID, INTERVAL_SEC, fmt_interval_label(INTERVAL_SEC), ALIGN_TO_CLOCK, STATE_FILE,
        )

        if next_ts > time.time():
            logging.info("Первый пост по расписанию через %.0f сек", next_ts - time.time())
            await wait_until(stop_event, next_ts)

        while not stop_event.is_set():
            tick_start = time.time()
            try:
                data = await get_gram_price(client, need_open=(prev_price is None))
                base_price = prev_price if prev_price is not None else data.open_prev
                text = build_message(data.price, base_price, INTERVAL_SEC)
                await send_to_channel(client, text)
                sent_ts = time.time()
                prev_price = data.price
                save_state(prev_price, sent_ts)
                logging.info(
                    "Отправлено: $%s %s (%s, %.2fs)",
                    fmt_exact(data.price),
                    fmt_pct_interval(data.price, base_price, INTERVAL_SEC),
                    data.source,
                    sent_ts - tick_start,
                )
            except Exception as e:
                logging.exception("Ошибка цикла: %r", e)

            # Вычисляем следующий тик строго по сетке (время запроса вычитается, дрейфа нет)
            now_after = time.time()
            if ALIGN_TO_CLOCK:
                next_ts = next_aligned_ts(now_after)
            else:
                next_ts += INTERVAL_SEC
                # Если вдруг контейнер подвис дольше одного интервала — не шлём пачку подряд
                if next_ts < now_after + 1:
                    next_ts = now_after + INTERVAL_SEC

            await wait_until(stop_event, next_ts)

    if health_srv is not None:
        health_srv.close()
        await health_srv.wait_closed()
    logging.info("GRAM парсер остановлен корректно")


if __name__ == "__main__":
    asyncio.run(main())
