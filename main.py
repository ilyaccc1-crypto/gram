import asyncio
import html
import json
import logging
import os
import re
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


def _resolve_data_file(env_name: str, filename: str) -> str:
    env_p = os.getenv(env_name, "").strip()
    if env_p:
        return env_p
    for d in (os.getenv("DATA_DIR", "").strip(), "/app/data", "/data", "/var/data"):
        if d and os.path.isdir(d) and os.access(d, os.W_OK):
            return os.path.join(d, filename)
    return f".{filename}"


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    logging.error("Не задана переменная BOT_TOKEN — добавьте её в настройки хостинга или в .env")
    sys.exit(1)

CHANNEL_ID = os.getenv("CHANNEL_ID", "@gram_parser").strip()
LINK_URL = os.getenv("LINK_URL", "https://t.me/gram_parser").strip()
INTERVAL_SEC = max(10, int(os.getenv("INTERVAL_SEC", "120")))   # 120 = 2 мин (60 = 1 мин, 180 = 3 мин, 300 = 5 мин)
ALIGN_TO_CLOCK = os.getenv("ALIGN_TO_CLOCK", "0") == "1"        # 0 = строго каждые INTERVAL_SEC
MIN_DECIMALS = int(os.getenv("MIN_DECIMALS", "4"))              # минимум знаков после запятой (без округления)
ALERT_POLL_SEC = max(2, int(os.getenv("ALERT_POLL_SEC", "3")))  # частота проверки лимитов (только если есть активные)
STATE_FILE = _resolve_data_file("STATE_FILE", "gram_state.json")
ALERTS_FILE = _resolve_data_file("ALERTS_FILE", "gram_alerts.json")
HEALTH_PORT = int(os.getenv("PORT", "0") or "0")                # HTTP 200 OK на PORT, если хостинг пингует контейнер

# Опционально: ограничить доступ к личным алертам по TG ID (через запятую). Если пусто — доступно любому в личке.
ALLOWED_USERS = {
    int(x.strip())
    for x in os.getenv("ALLOWED_USERS", "").split(",")
    if x.strip().isdigit()
}


@dataclass
class PriceData:
    source: str
    price: Decimal
    open_prev: Decimal | None = None


def to_dec(val) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val).strip().replace(",", "."))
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
    """Короткая подпись периода: '1min', '2min', '3min', '5min' или '90s'."""
    if sec >= 60 and sec % 60 == 0:
        return f"{sec // 60}min"
    return f"{sec}s"


def fmt_pct_interval(cur: Decimal, prev: Decimal | None, interval_sec: int = INTERVAL_SEC) -> str:
    lbl = fmt_interval_label(interval_sec)
    if prev is None or prev == 0:
        return f"(0.00% | {lbl})"
    pct = (cur - prev) / prev * Decimal("100")
    rounded = pct.quantize(Decimal("0.01"))
    if rounded > 0:
        return f"(+{rounded:.2f}% | {lbl})"
    if rounded < 0:
        return f"({rounded:.2f}% | {lbl})"
    return f"(0.00% | {lbl})"


# --- Хранение состояния канала и личных алертов ---

def load_state() -> tuple[Decimal | None, float]:
    if not os.path.isfile(STATE_FILE):
        return None, 0.0
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return to_dec(data.get("price")), float(data.get("ts", 0))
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


# alerts: list of {"id": int, "chat_id": int, "target": str, "direction": "below"|"above", "created_at": float}
_alerts: list[dict] = []
_alerts_next_id = 1


def load_alerts() -> None:
    global _alerts, _alerts_next_id
    if not os.path.isfile(ALERTS_FILE):
        _alerts = []
        _alerts_next_id = 1
        return
    try:
        with open(ALERTS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, list):
            _alerts = [a for a in raw if isinstance(a, dict) and to_dec(a.get("target")) is not None]
            _alerts_next_id = max((int(a.get("id", 0)) for a in _alerts), default=0) + 1
    except Exception:
        logging.warning("Не удалось загрузить %s", ALERTS_FILE)
        _alerts = []
        _alerts_next_id = 1


def save_alerts() -> None:
    try:
        parent = os.path.dirname(os.path.abspath(ALERTS_FILE))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(ALERTS_FILE, "w", encoding="utf-8") as f:
            json.dump(_alerts, f, ensure_ascii=False)
    except Exception:
        logging.warning("Не удалось сохранить %s", ALERTS_FILE)


def add_alert(chat_id: int, target: Decimal, current_price: Decimal) -> dict:
    global _alerts_next_id
    direction = "below" if target < current_price else "above"
    item = {
        "id": _alerts_next_id,
        "chat_id": chat_id,
        "target": format(target, "f"),
        "direction": direction,
        "created_at": time.time(),
    }
    _alerts_next_id += 1
    _alerts.append(item)
    save_alerts()
    return item


def remove_alert(chat_id: int, alert_id: int) -> bool:
    before = len(_alerts)
    _alerts[:] = [a for a in _alerts if not (a["chat_id"] == chat_id and a["id"] == alert_id)]
    if len(_alerts) != before:
        save_alerts()
        return True
    return False


def clear_user_alerts(chat_id: int) -> int:
    before = len(_alerts)
    _alerts[:] = [a for a in _alerts if a["chat_id"] != chat_id]
    removed = before - len(_alerts)
    if removed:
        save_alerts()
    return removed


def user_alerts(chat_id: int) -> list[dict]:
    return [a for a in _alerts if a["chat_id"] == chat_id]


def pop_triggered_alerts(price: Decimal) -> list[dict]:
    triggered = []
    remaining = []
    for a in _alerts:
        t = to_dec(a.get("target"))
        if t is None:
            continue
        hit = (a["direction"] == "below" and price <= t) or (a["direction"] == "above" and price >= t)
        if hit:
            triggered.append(a)
        else:
            remaining.append(a)
    if triggered:
        _alerts[:] = remaining
        save_alerts()
    return triggered


def _check_fresh(ts_ms_or_s: int | float | str | None, max_age_sec: int = 900) -> None:
    if ts_ms_or_s is None or ts_ms_or_s == "":
        return
    v = float(ts_ms_or_s)
    if v > 1e12:
        v /= 1000.0
    if v > 0 and (time.time() - v) > max_age_sec:
        raise ValueError(f"Устаревшие данные биржи (возраст {int(time.time() - v)}с)")


def _candle_mins() -> int:
    return max(1, round(INTERVAL_SEC / 60))


# --- Источники цен GRAM / USDT ---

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


# --- Telegram API helpers ---

def build_channel_message(price: Decimal, prev_price: Decimal | None, interval_sec: int = INTERVAL_SEC) -> str:
    """Пост в канал:
    $0.7391
    (-0.09% | 3min)
    """
    href = html.escape(LINK_URL, quote=True)
    line1 = f"${fmt_exact(price)}"
    line2 = fmt_pct_interval(price, prev_price, interval_sec)
    return f'<a href="{href}">{line1}</a>\n<a href="{href}">{line2}</a>'


async def tg_call(client: httpx.AsyncClient, method: str, payload: dict, timeout: float = 15.0) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    for _ in range(3):
        r = await client.post(url, json=payload, timeout=timeout)
        if r.status_code == 429:
            retry_after = r.json().get("parameters", {}).get("retry_after", 5)
            logging.warning("Telegram 429 (%s), ждём %s сек", method, retry_after)
            await asyncio.sleep(retry_after + 1)
            continue
        r.raise_for_status()
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API error ({method}): {body}")
        return body
    raise RuntimeError(f"Telegram API failed after retries ({method})")


async def send_message(client: httpx.AsyncClient, chat_id: int | str, text: str, reply_markup: dict | None = None) -> None:
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    await tg_call(client, "sendMessage", payload)


def render_alerts_list(chat_id: int) -> tuple[str, dict | None]:
    items = user_alerts(chat_id)
    if not items:
        return (
            "Активных лимитов нет.\n\n"
            "Чтобы поставить уведомление, просто отправь цену числом (например <code>0.69</code>) или <code>/alert 0.69</code>.",
            None,
        )
    lines = ["<b>Твои активные лимиты (GRAM/USDT):</b>", ""]
    buttons = []
    for a in items:
        t = to_dec(a["target"])
        cond = "≤" if a["direction"] == "below" else "≥"
        lbl = f"{cond} ${fmt_exact(t)}"
        lines.append(f"• #{a['id']} — <code>{lbl}</code>")
        buttons.append([{"text": f"Удалить #{a['id']} ({lbl})", "callback_data": f"del:{a['id']}"}])
    buttons.append([{"text": "Удалить все", "callback_data": "clear"}])
    return "\n".join(lines), {"inline_keyboard": buttons}


async def handle_private_message(client: httpx.AsyncClient, msg: dict) -> None:
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return  # В каналы и группы бот на команды НЕ отвечает

    chat_id = chat["id"]
    user_id = (msg.get("from") or {}).get("id", chat_id)
    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        return

    text = (msg.get("text") or "").strip()
    if not text:
        return

    low = text.lower()

    if low.startswith(("/start", "/help")):
        try:
            data = await get_gram_price(client)
            cur_line = f"Текущий курс GRAM/USDT: <b>${fmt_exact(data.price)}</b> ({data.source})\n\n"
        except Exception:
            cur_line = ""
        await send_message(
            client,
            chat_id,
            f"{cur_line}"
            "<b>Личные уведомления по лимиту</b> (приходят только сюда, в канал ничего не попадает):\n\n"
            "• Просто отправь цену, например <code>0.69</code> — бот сам поймёт, ждать падения или роста\n"
            "• <code>/alert 0.69</code> — то же самое командой\n"
            "• <code>/alerts</code> — список активных лимитов и удаление\n"
            "• <code>/price</code> — текущий курс",
        )
        return

    if low.startswith(("/price", "/p")):
        try:
            data = await get_gram_price(client)
            await send_message(client, chat_id, f"GRAM/USDT: <b>${fmt_exact(data.price)}</b> ({data.source})")
        except Exception as e:
            await send_message(client, chat_id, f"Не удалось получить курс: {html.escape(str(e))}")
        return

    if low.startswith(("/alerts", "/list")):
        body, kb = render_alerts_list(chat_id)
        await send_message(client, chat_id, body, reply_markup=kb)
        return

    if low.startswith("/clear"):
        n = clear_user_alerts(chat_id)
        await send_message(client, chat_id, f"Удалено лимитов: <b>{n}</b>")
        return

    if low.startswith("/del"):
        parts = text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            await send_message(client, chat_id, "Укажи номер лимита, например: <code>/del 1</code>")
            return
        ok = remove_alert(chat_id, int(parts[1]))
        await send_message(client, chat_id, "Лимит удалён." if ok else "Лимит с таким номером не найден.")
        return

    # Установка лимита: `/alert 0.69`, `/a 0.69` или просто число `0.69` / `$0.69`
    raw_num = None
    if low.startswith(("/alert", "/a")):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            await send_message(client, chat_id, "Укажи цену, например: <code>/alert 0.69</code>")
            return
        raw_num = parts[1].strip().lstrip("$")
    elif re.fullmatch(r"\$?\d+([.,]\d+)?", text):
        raw_num = text.lstrip("$")

    if raw_num is not None:
        target = to_dec(raw_num)
        if target is None or target <= 0:
            await send_message(client, chat_id, "Некорректная цена. Пример: <code>0.69</code>")
            return
        try:
            data = await get_gram_price(client)
        except Exception as e:
            await send_message(client, chat_id, f"Не удалось получить текущую цену: {html.escape(str(e))}")
            return

        if target == data.price:
            await send_message(client, chat_id, f"Курс уже равен <b>${fmt_exact(data.price)}</b>.")
            return

        item = add_alert(chat_id, target, data.price)
        cond_txt = "опустится до" if item["direction"] == "below" else "вырастет до"
        sign = "≤" if item["direction"] == "below" else "≥"
        await send_message(
            client,
            chat_id,
            f"Лимит #{item['id']} установлен: <b>{sign} ${fmt_exact(target)}</b>\n"
            f"Сейчас: <code>${fmt_exact(data.price)}</code>\n"
            f"Напишу моментально, как только GRAM {cond_txt} этой цены.",
        )


async def handle_callback(client: httpx.AsyncClient, cb: dict) -> None:
    cb_id = cb["id"]
    msg = cb.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    chat_id = chat["id"]
    user_id = (cb.get("from") or {}).get("id", chat_id)
    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        return

    data = cb.get("data") or ""
    if data.startswith("del:") and data[4:].isdigit():
        remove_alert(chat_id, int(data[4:]))
    elif data == "clear":
        clear_user_alerts(chat_id)

    try:
        await tg_call(client, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Готово"})
    except Exception:
        pass

    body, kb = render_alerts_list(chat_id)
    try:
        payload = {
            "chat_id": chat_id,
            "message_id": msg["message_id"],
            "text": body,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if kb is not None:
            payload["reply_markup"] = kb
        await tg_call(client, "editMessageText", payload)
    except Exception:
        pass


# --- Фоновые задачи ---

def next_aligned_ts(now_ts: float) -> float:
    return ((int(now_ts) // INTERVAL_SEC) + 1) * INTERVAL_SEC


async def wait_until(stop_event: asyncio.Event, target_ts: float) -> None:
    delay = target_ts - time.time()
    if delay <= 0:
        return
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
    except asyncio.TimeoutError:
        pass


async def channel_poster_loop(client: httpx.AsyncClient, stop_event: asyncio.Event) -> None:
    """Публикует ТОЛЬКО регулярный курс GRAM/USDT в канал."""
    prev_price, last_ts = load_state()
    now_ts = time.time()
    if last_ts > 0 and (now_ts - last_ts) > max(INTERVAL_SEC * 2, 600):
        prev_price = None

    if last_ts > 0 and (now_ts - last_ts) < INTERVAL_SEC:
        next_ts = next_aligned_ts(now_ts) if ALIGN_TO_CLOCK else (last_ts + INTERVAL_SEC)
    elif ALIGN_TO_CLOCK:
        next_ts = next_aligned_ts(now_ts)
    else:
        next_ts = now_ts

    logging.info(
        "Постинг в канал %s: интервал %d сек (%s), align=%s",
        CHANNEL_ID, INTERVAL_SEC, fmt_interval_label(INTERVAL_SEC), ALIGN_TO_CLOCK,
    )

    if next_ts > time.time():
        await wait_until(stop_event, next_ts)

    while not stop_event.is_set():
        tick_start = time.time()
        try:
            data = await get_gram_price(client, need_open=(prev_price is None))
            base_price = prev_price if prev_price is not None else data.open_prev
            text = build_channel_message(data.price, base_price, INTERVAL_SEC)
            await send_message(client, CHANNEL_ID, text)
            sent_ts = time.time()
            prev_price = data.price
            save_state(prev_price, sent_ts)
            logging.info(
                "Канал: $%s %s (%s, %.2fs)",
                fmt_exact(data.price),
                fmt_pct_interval(data.price, base_price, INTERVAL_SEC),
                data.source,
                sent_ts - tick_start,
            )
        except Exception as e:
            logging.exception("Ошибка постинга в канал: %r", e)

        now_after = time.time()
        if ALIGN_TO_CLOCK:
            next_ts = next_aligned_ts(now_after)
        else:
            next_ts += INTERVAL_SEC
            if next_ts < now_after + 1:
                next_ts = now_after + INTERVAL_SEC
        await wait_until(stop_event, next_ts)


async def alert_watcher_loop(client: httpx.AsyncClient, stop_event: asyncio.Event) -> None:
    """Проверяет личные лимиты каждые ALERT_POLL_SEC сек. Если алертов нет — молчит и не дергает биржи."""
    while not stop_event.is_set():
        if not _alerts:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            continue

        try:
            data = await get_gram_price(client, need_open=False)
            triggered = pop_triggered_alerts(data.price)
            for a in triggered:
                t = to_dec(a["target"])
                cond = "≤" if a["direction"] == "below" else "≥"
                msg = (
                    f"<b>GRAM/USDT достиг лимита!</b>\n\n"
                    f"Цена: <b>${fmt_exact(data.price)}</b> ({data.source})\n"
                    f"Твой лимит #{a['id']}: <code>{cond} ${fmt_exact(t)}</code>"
                )
                try:
                    await send_message(client, a["chat_id"], msg)
                    logging.info("Алерт #%s сработал для %s: $%s", a["id"], a["chat_id"], fmt_exact(data.price))
                except Exception as e:
                    logging.warning("Не удалось отправить алерт %s: %r", a["chat_id"], e)
        except Exception as e:
            logging.warning("Ошибка проверки алертов: %r", e)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=ALERT_POLL_SEC)
        except asyncio.TimeoutError:
            pass


async def telegram_polling_loop(client: httpx.AsyncClient, stop_event: asyncio.Event) -> None:
    """Слушает команды в личке бота (long polling)."""
    offset = 0
    try:
        await tg_call(
            client,
            "setMyCommands",
            {
                "commands": [
                    {"command": "alert", "description": "Поставить лимит (напр. /alert 0.69)"},
                    {"command": "alerts", "description": "Мои активные лимиты"},
                    {"command": "price", "description": "Текущий курс GRAM/USDT"},
                    {"command": "clear", "description": "Удалить все лимиты"},
                ],
                "scope": {"type": "all_private_chats"},
            },
        )
    except Exception:
        pass

    while not stop_event.is_set():
        try:
            res = await tg_call(
                client,
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=35.0,
            )
            for upd in res.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                if "message" in upd:
                    await handle_private_message(client, upd["message"])
                elif "callback_query" in upd:
                    await handle_callback(client, upd["callback_query"])
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.warning("Polling ошибка: %r", e)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass


async def start_health_server(port: int):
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


async def main() -> None:
    load_alerts()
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

    timeout = httpx.Timeout(5.0, connect=3.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        tasks = [
            asyncio.create_task(channel_poster_loop(client, stop_event)),
            asyncio.create_task(alert_watcher_loop(client, stop_event)),
            asyncio.create_task(telegram_polling_loop(client, stop_event)),
        ]
        await stop_event.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    if health_srv is not None:
        health_srv.close()
        await health_srv.wait_closed()
    logging.info("GRAM парсер остановлен корректно")


if __name__ == "__main__":
    asyncio.run(main())
