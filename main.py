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
# Глушим INFO-логи httpx/httpcore, чтобы не спамить в консоль и не светить BOT_TOKEN
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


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
INTERVAL_SEC = max(10, int(os.getenv("INTERVAL_SEC", "120")))   # 120 = 2 мин, 180 = 3 мин, 300 = 5 мин
ALIGN_TO_CLOCK = os.getenv("ALIGN_TO_CLOCK", "0") == "1"        # 0 = строго каждые INTERVAL_SEC
MIN_DECIMALS = int(os.getenv("MIN_DECIMALS", "4"))              # минимум знаков для GRAM (без округления)
ALERT_POLL_SEC = max(2, int(os.getenv("ALERT_POLL_SEC", "3")))  # частота проверки лимитов
GROUP_COOLDOWN_SEC = max(1, int(os.getenv("GROUP_COOLDOWN_SEC", "3")))
STATE_FILE = _resolve_data_file("STATE_FILE", "gram_state.json")
ALERTS_FILE = _resolve_data_file("ALERTS_FILE", "gram_alerts.json")
HEALTH_PORT = int(os.getenv("PORT", "0") or "0")

ALLOWED_USERS = {
    int(x.strip())
    for x in os.getenv("ALLOWED_USERS", "").split(",")
    if x.strip().isdigit()
}

# Монеты в меню бота (канал всегда остаётся строго под GRAM)
SUPPORTED_COINS = ("GRAM", "NOT", "BTC", "ETH", "SOL", "DOGE")
COIN_ALIASES = {"TON": "GRAM", "TONCOIN": "GRAM"}
DEFAULT_COIN = "GRAM"
COIN_MIN_DECIMALS = {
    "GRAM": MIN_DECIMALS,
    "NOT": 6,
    "BTC": 2,
    "ETH": 2,
    "SOL": 2,
    "DOGE": 4,
}

_bot_username = ""
_group_last_reply: dict[int, float] = {}


@dataclass
class PriceData:
    coin: str
    source: str
    price: Decimal
    open_prev: Decimal | None = None


def norm_coin(raw: str | None) -> str | None:
    if not raw:
        return None
    s = re.sub(r"[^A-Za-z0-9]", "", raw.strip()).upper()
    if s.endswith("USDT") and len(s) > 4:
        s = s[:-4]
    s = COIN_ALIASES.get(s, s)
    if 2 <= len(s) <= 10:
        return s
    return None


def to_dec(val) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val).strip().replace(",", "."))
    except InvalidOperation:
        return None


def fmt_exact(d: Decimal, coin: str = DEFAULT_COIN) -> str:
    """Точный вывод числа без округлений и без научной записи (1e-5)."""
    min_dec = COIN_MIN_DECIMALS.get(coin, 4)
    s = format(d, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        frac = frac.rstrip("0")
        if len(frac) < min_dec:
            frac = frac.ljust(min_dec, "0")
        return f"{whole}.{frac}" if frac else whole
    if min_dec > 0:
        return f"{s}.{'0' * min_dec}"
    return s


def fmt_usd(d: Decimal) -> str:
    """Форматирование суммы в долларах для конвертера."""
    if d >= Decimal("1"):
        s = format(d.quantize(Decimal("0.01")), "f")
        whole, frac = s.split(".")
        whole_fmt = f"{int(whole):,}".replace(",", " ")
        return f"${whole_fmt}.{frac}"
    return f"${fmt_exact(d, 'GRAM')}"


def fmt_qty(d: Decimal) -> str:
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def fmt_interval_label(sec: int) -> str:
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


# --- Хранение состояния канала, активной монеты юзера и алертов ---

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


_alerts: list[dict] = []
_user_coins: dict[int, str] = {}
_alerts_next_id = 1


def load_alerts() -> None:
    global _alerts, _user_coins, _alerts_next_id
    if not os.path.isfile(ALERTS_FILE):
        _alerts = []
        _user_coins = {}
        _alerts_next_id = 1
        return
    try:
        with open(ALERTS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, list):
            items = raw
            coins_map = {}
        elif isinstance(raw, dict):
            items = raw.get("alerts") or []
            coins_map = raw.get("user_coins") or {}
        else:
            items, coins_map = [], {}

        _alerts = []
        for a in items:
            if not isinstance(a, dict) or to_dec(a.get("target")) is None:
                continue
            a = dict(a)
            a["coin"] = norm_coin(a.get("coin")) or DEFAULT_COIN
            _alerts.append(a)
        _user_coins = {
            int(k): (norm_coin(v) or DEFAULT_COIN)
            for k, v in coins_map.items()
            if str(k).lstrip("-").isdigit()
        }
        _alerts_next_id = max((int(a.get("id", 0)) for a in _alerts), default=0) + 1
    except Exception:
        logging.warning("Не удалось загрузить %s", ALERTS_FILE)
        _alerts = []
        _user_coins = {}
        _alerts_next_id = 1


def save_alerts() -> None:
    try:
        parent = os.path.dirname(os.path.abspath(ALERTS_FILE))
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            "alerts": _alerts,
            "user_coins": {str(k): v for k, v in _user_coins.items()},
        }
        with open(ALERTS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception:
        logging.warning("Не удалось сохранить %s", ALERTS_FILE)


def get_user_coin(chat_id: int) -> str:
    return _user_coins.get(chat_id, DEFAULT_COIN)


def set_user_coin(chat_id: int, coin: str) -> None:
    _user_coins[chat_id] = coin
    save_alerts()


def add_alert(chat_id: int, coin: str, target: Decimal, current_price: Decimal) -> dict:
    global _alerts_next_id
    direction = "below" if target < current_price else "above"
    item = {
        "id": _alerts_next_id,
        "chat_id": chat_id,
        "coin": coin,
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


def active_alert_coins() -> list[str]:
    seen = []
    for a in _alerts:
        c = a.get("coin") or DEFAULT_COIN
        if c not in seen:
            seen.append(c)
    return seen


def pop_triggered_alerts(coin: str, price: Decimal) -> list[dict]:
    triggered = []
    remaining = []
    for a in _alerts:
        if (a.get("coin") or DEFAULT_COIN) != coin:
            remaining.append(a)
            continue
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


# --- Мультивалютные источники цен ({COIN}/USDT) ---

async def fetch_okx(client: httpx.AsyncClient, coin: str, need_open: bool = False) -> PriceData:
    inst = f"{coin}-USDT"
    r = await client.get("https://www.okx.com/api/v5/market/ticker", params={"instId": inst})
    r.raise_for_status()
    data = r.json().get("data") or []
    if not data:
        raise ValueError(f"OKX: empty {inst}")
    item = data[0]
    price = to_dec(item.get("last"))
    vol = to_dec(item.get("vol24h")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError(f"OKX: inactive {inst}")
    _check_fresh(item.get("ts"))

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://www.okx.com/api/v5/market/candles",
                params={"instId": inst, "bar": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json().get("data") or []
            if klist:
                open_prev = to_dec(klist[min(mins, len(klist) - 1)][1])
        except Exception:
            pass
    return PriceData(coin=coin, source="OKX", price=price, open_prev=open_prev)


async def fetch_bybit(client: httpx.AsyncClient, coin: str, need_open: bool = False) -> PriceData:
    sym = f"{coin}USDT"
    r = await client.get(
        "https://api.bybit.com/v5/market/tickers",
        params={"category": "spot", "symbol": sym},
    )
    r.raise_for_status()
    lst = (r.json().get("result") or {}).get("list") or []
    if not lst:
        raise ValueError(f"Bybit: empty {sym}")
    item = lst[0]
    price = to_dec(item.get("lastPrice"))
    vol = to_dec(item.get("volume24h")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError(f"Bybit: inactive {sym}")

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.bybit.com/v5/market/kline",
                params={"category": "spot", "symbol": sym, "interval": "1", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = (kr.json().get("result") or {}).get("list") or []
            if klist:
                open_prev = to_dec(klist[min(mins, len(klist) - 1)][1])
        except Exception:
            pass
    return PriceData(coin=coin, source="Bybit", price=price, open_prev=open_prev)


async def fetch_gate(client: httpx.AsyncClient, coin: str, need_open: bool = False) -> PriceData:
    pair = f"{coin}_USDT"
    r = await client.get("https://api.gateio.ws/api/v4/spot/tickers", params={"currency_pair": pair})
    r.raise_for_status()
    arr = r.json() or []
    if not arr:
        raise ValueError(f"Gate: empty {pair}")
    item = arr[0]
    price = to_dec(item.get("last"))
    vol = to_dec(item.get("base_volume")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError(f"Gate: inactive {pair}")

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.gateio.ws/api/v4/spot/candlesticks",
                params={"currency_pair": pair, "interval": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json() or []
            if klist:
                open_prev = to_dec(klist[0][5])
        except Exception:
            pass
    return PriceData(coin=coin, source="Gate", price=price, open_prev=open_prev)


async def fetch_binance(client: httpx.AsyncClient, coin: str, need_open: bool = False) -> PriceData:
    sym = f"{coin}USDT"
    r = await client.get("https://api.binance.com/api/v3/ticker/24hr", params={"symbol": sym})
    r.raise_for_status()
    item = r.json()
    price = to_dec(item.get("lastPrice"))
    vol = to_dec(item.get("volume")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError(f"Binance: inactive {sym}")
    _check_fresh(item.get("closeTime"))

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.binance.com/api/v3/klines",
                params={"symbol": sym, "interval": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json() or []
            if klist:
                open_prev = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(coin=coin, source="Binance", price=price, open_prev=open_prev)


async def fetch_mexc(client: httpx.AsyncClient, coin: str, need_open: bool = False) -> PriceData:
    sym = f"{coin}USDT"
    r = await client.get("https://api.mexc.com/api/v3/ticker/24hr", params={"symbol": sym})
    r.raise_for_status()
    item = r.json()
    price = to_dec(item.get("lastPrice"))
    vol = to_dec(item.get("volume")) or Decimal("0")
    if price is None or price <= 0 or vol <= 0:
        raise ValueError(f"MEXC: inactive {sym}")
    _check_fresh(item.get("closeTime"))

    open_prev = None
    if need_open:
        try:
            mins = _candle_mins()
            kr = await client.get(
                "https://api.mexc.com/api/v3/klines",
                params={"symbol": sym, "interval": "1m", "limit": str(min(mins + 1, 100))},
            )
            kr.raise_for_status()
            klist = kr.json() or []
            if klist:
                open_prev = to_dec(klist[0][1])
        except Exception:
            pass
    return PriceData(coin=coin, source="MEXC", price=price, open_prev=open_prev)


FETCHERS = [fetch_okx, fetch_bybit, fetch_gate, fetch_binance, fetch_mexc]
_preferred_by_coin: dict[str, int] = {}


async def get_coin_price(client: httpx.AsyncClient, coin: str, need_open: bool = False) -> PriceData:
    coin = norm_coin(coin) or DEFAULT_COIN
    n = len(FETCHERS)
    start_idx = _preferred_by_coin.get(coin, 0)
    last_err = None
    for offset in range(n):
        idx = (start_idx + offset) % n
        fn = FETCHERS[idx]
        try:
            res = await fn(client, coin, need_open=need_open)
            _preferred_by_coin[coin] = idx
            return res
        except Exception as e:
            logging.warning("Источник %s (%s) пропущен: %r", fn.__name__, coin, e)
            last_err = e
    raise RuntimeError(f"Пара {coin}/USDT недоступна на биржах ({last_err!r})")


# --- Telegram API и экраны ---

def build_channel_message(price: Decimal, prev_price: Decimal | None, interval_sec: int = INTERVAL_SEC) -> str:
    """Пост в канал (строго GRAM):
    $0.7391
    (-0.09% | 3min)
    """
    href = html.escape(LINK_URL, quote=True)
    line1 = f"${fmt_exact(price, 'GRAM')}"
    line2 = fmt_pct_interval(price, prev_price, interval_sec)
    return f'<a href="{href}">{line1}</a>\n<a href="{href}">{line2}</a>'


def build_group_footer_kb() -> dict:
    row = [{"text": "Канал GRAM", "url": LINK_URL}]
    if _bot_username:
        row.insert(0, {"text": "Лимиты в ЛС", "url": f"https://t.me/{_bot_username}"})
    return {"inline_keyboard": [row]}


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


async def send_message(
    client: httpx.AsyncClient,
    chat_id: int | str,
    text: str,
    reply_markup: dict | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if reply_to_message_id is not None:
        payload["reply_parameters"] = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
    await tg_call(client, "sendMessage", payload)


def build_coins_keyboard(active_coin: str) -> dict:
    rows = []
    row = []
    for c in SUPPORTED_COINS:
        label = f"• {c}" if c == active_coin else c
        row.append({"text": label, "callback_data": f"coin:{c}"})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Мои лимиты (/list)", "callback_data": "show_list"}])
    if _bot_username:
        rows.append([{"text": "Добавить бота в чат", "url": f"https://t.me/{_bot_username}?startgroup=true"}])
    return {"inline_keyboard": rows}


def render_alerts_list(chat_id: int) -> tuple[str, dict]:
    items = user_alerts(chat_id)
    active_coin = get_user_coin(chat_id)
    if not items:
        return (
            f"Активных лимитов нет.\n\n"
            f"Выбранная монета: <b>{active_coin}</b>\n"
            f"Просто отправь цену числом (например <code>0.69</code>) или быструю команду: <code>/alert sol 65</code>.",
            {"inline_keyboard": [[{"text": "Выбрать монету", "callback_data": "show_coins"}]]},
        )
    lines = ["<b>Твои активные лимиты:</b>", ""]
    buttons = []
    for a in items:
        c = a.get("coin") or DEFAULT_COIN
        t = to_dec(a["target"])
        cond = "≤" if a["direction"] == "below" else "≥"
        lbl = f"{c} {cond} ${fmt_exact(t, c)}"
        lines.append(f"• #{a['id']} — <b>{c}</b> <code>{cond} ${fmt_exact(t, c)}</code>")
        buttons.append([{"text": f"Удалить #{a['id']} ({lbl})", "callback_data": f"del:{a['id']}"}])
    buttons.append([
        {"text": "Выбрать монету", "callback_data": "show_coins"},
        {"text": "Удалить все", "callback_data": "clear"},
    ])
    return "\n".join(lines), {"inline_keyboard": buttons}


async def render_coin_menu(client: httpx.AsyncClient, chat_id: int, header_prefix: str = "") -> tuple[str, dict]:
    coin = get_user_coin(chat_id)
    try:
        data = await get_coin_price(client, coin)
        price_line = f"Текущий курс <b>{coin}/USDT</b>: <code>${fmt_exact(data.price, coin)}</code> ({data.source})"
    except Exception:
        price_line = f"Активная монета: <b>{coin}/USDT</b>"

    inline_hint = f"\n• <code>@{_bot_username} 100 gram</code> — курс и конвертер в любом чате" if _bot_username else ""
    text = (
        f"{header_prefix}"
        f"{price_line}\n\n"
        f"Выбери монету кнопкой ниже и просто отправь цену числом (например <code>0.735</code>), чтобы поставить уведомление.\n\n"
        f"<b>Быстрые команды:</b>\n"
        f"• <code>/price sol</code> — курс любой монеты\n"
        f"• <code>/alert sol 65</code> — лимит в одно сообщение\n"
        f"• <code>/list</code> — твои активные лимиты"
        f"{inline_hint}"
    )
    return text, build_coins_keyboard(coin)


# --- Обработка групп (быстрые цены и конвертер без спама) ---

def _parse_group_query(text: str) -> tuple[str | None, Decimal | None]:
    """Разбирает запросы в группе:
    /p gram, /price btc, .gram, .btc, 100 gram, 0.5 sol.
    Возвращает (coin, qty_or_None).
    """
    t = text.strip()
    if not t:
        return None, None

    # /p [coin] или /price [coin] (с возможным @botname)
    m = re.match(r"^/(?:p|price)(?:@[A-Za-z0-9_]+)?(?:\s+(\S+)(?:\s+(\S+))?)?$", t, re.I)
    if m:
        arg1, arg2 = m.group(1), m.group(2)
        if not arg1:
            return DEFAULT_COIN, None
        q = to_dec(arg1)
        if q is not None and q > 0 and arg2:
            return norm_coin(arg2), q
        return norm_coin(arg1), None

    # Короткий вызов точкой: .gram, .btc, .sol
    m = re.fullmatch(r"\.([A-Za-z0-9]{2,10})", t)
    if m:
        return norm_coin(m.group(1)), None

    # Конвертер в чате: `100 gram`, `0.5 sol`, `2500 not`
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s+([A-Za-z]{2,10})", t)
    if m:
        coin = norm_coin(m.group(2))
        qty = to_dec(m.group(1))
        # В группах реагируем на короткую форму без слэша только для известных монет, чтобы не мешать обычной болтовне
        if coin in SUPPORTED_COINS and qty is not None and qty > 0:
            return coin, qty

    return None, None


async def handle_group_message(client: httpx.AsyncClient, msg: dict) -> None:
    chat = msg.get("chat") or {}
    chat_id = chat["id"]
    text = (msg.get("text") or "").strip()
    if not text:
        return

    coin, qty = _parse_group_query(text)
    if not coin:
        return

    now_ts = time.time()
    if now_ts - _group_last_reply.get(chat_id, 0) < GROUP_COOLDOWN_SEC:
        return
    _group_last_reply[chat_id] = now_ts

    try:
        data = await get_coin_price(client, coin)
    except Exception:
        return

    if qty is not None:
        total = data.price * qty
        reply = (
            f"<b>{fmt_qty(qty)} {coin}</b> = <b>{fmt_usd(total)}</b>\n"
            f"Курс: <code>${fmt_exact(data.price, coin)}</code> ({data.source})"
        )
    else:
        reply = f"<b>{coin}/USDT:</b> <code>${fmt_exact(data.price, coin)}</code> ({data.source})"

    await send_message(
        client,
        chat_id,
        reply,
        reply_markup=build_group_footer_kb(),
        reply_to_message_id=msg.get("message_id"),
    )


# --- Обработка Inline-запросов (@bot gram / @bot 100 gram) ---

async def handle_inline_query(client: httpx.AsyncClient, iq: dict) -> None:
    qid = iq["id"]
    raw_q = (iq.get("query") or "").strip()
    results = []
    kb = build_group_footer_kb()

    try:
        qty: Decimal | None = None
        coins_to_show: list[str] = []

        if not raw_q:
            coins_to_show = list(SUPPORTED_COINS[:4])  # GRAM, NOT, BTC, ETH
        else:
            m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s+([A-Za-z0-9]{2,10})", raw_q)
            if m:
                qty = to_dec(m.group(1))
                c = norm_coin(m.group(2))
                if c:
                    coins_to_show = [c]
            else:
                m2 = re.fullmatch(r"([A-Za-z0-9]{2,10})\s+(\d+(?:[.,]\d+)?)", raw_q)
                if m2:
                    c = norm_coin(m2.group(1))
                    qty = to_dec(m2.group(2))
                    if c:
                        coins_to_show = [c]
                else:
                    c = norm_coin(raw_q)
                    if c:
                        coins_to_show = [c]

        fetched = await asyncio.gather(
            *(get_coin_price(client, c) for c in coins_to_show),
            return_exceptions=True,
        )

        for item in fetched:
            if isinstance(item, Exception):
                continue
            coin = item.coin
            price_str = f"${fmt_exact(item.price, coin)}"
            if qty is not None and qty > 0:
                total_str = fmt_usd(item.price * qty)
                title = f"{fmt_qty(qty)} {coin} = {total_str}"
                desc = f"Курс {coin}/USDT: {price_str} ({item.source})"
                msg_text = (
                    f"<b>{fmt_qty(qty)} {coin}</b> = <b>{total_str}</b>\n"
                    f"Курс: <code>{price_str}</code> ({item.source})"
                )
            else:
                title = f"{coin}/USDT — {price_str}"
                desc = f"Актуальный курс ({item.source}) · нажми, чтобы отправить"
                msg_text = f"<b>{coin}/USDT:</b> <code>{price_str}</code> ({item.source})"

            results.append({
                "type": "article",
                "id": f"{coin}_{int(time.time() * 1000)}",
                "title": title,
                "description": desc,
                "input_message_content": {
                    "message_text": msg_text,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                },
                "reply_markup": kb,
            })
    except Exception as e:
        logging.warning("Inline query error: %r", e)

    try:
        await tg_call(
            client,
            "answerInlineQuery",
            {
                "inline_query_id": qid,
                "results": results,
                "cache_time": 5,
                "is_personal": False,
            },
        )
    except Exception as e:
        logging.warning("answerInlineQuery failed: %r", e)


# --- Обработка лички ---

async def handle_private_message(client: httpx.AsyncClient, msg: dict) -> None:
    chat = msg.get("chat") or {}
    chat_id = chat["id"]
    user_id = (msg.get("from") or {}).get("id", chat_id)
    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        return

    text = (msg.get("text") or "").strip()
    if not text:
        return

    low = text.lower()

    if low.startswith(("/start", "/help", "/coins")):
        body, kb = await render_coin_menu(client, chat_id)
        await send_message(client, chat_id, body, reply_markup=kb)
        return

    if low.startswith(("/price", "/p")):
        parts = text.split()
        coin = norm_coin(parts[1]) if len(parts) >= 2 else get_user_coin(chat_id)
        if not coin:
            await send_message(client, chat_id, "Укажи тикер монеты, например: <code>/price sol</code>")
            return
        try:
            data = await get_coin_price(client, coin)
            await send_message(client, chat_id, f"<b>{coin}/USDT:</b> <code>${fmt_exact(data.price, coin)}</code> ({data.source})")
        except Exception as e:
            await send_message(client, chat_id, f"Не удалось получить курс {html.escape(coin)}: {html.escape(str(e))}")
        return

    if low.startswith(("/list", "/alerts")):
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

    # Парсинг лимита: `/alert sol 65`, `/alert 0.69`, `sol 65` или просто число `0.69`
    target_coin: str | None = None
    raw_num: str | None = None

    if low.startswith(("/alert", "/a")):
        parts = text.split()
        if len(parts) == 2:
            target_coin = get_user_coin(chat_id)
            raw_num = parts[1].lstrip("$")
        elif len(parts) >= 3:
            target_coin = norm_coin(parts[1])
            raw_num = parts[2].lstrip("$")
        else:
            await send_message(client, chat_id, "Пример: <code>/alert 0.69</code> или <code>/alert sol 65</code>")
            return
    elif re.fullmatch(r"\$?\d+([.,]\d+)?", text):
        target_coin = get_user_coin(chat_id)
        raw_num = text.lstrip("$")
    else:
        m = re.fullmatch(r"([A-Za-z0-9]{2,10})\s+\$?(\d+(?:[.,]\d+)?)", text)
        if m:
            target_coin = norm_coin(m.group(1))
            raw_num = m.group(2)

    if raw_num is not None:
        if not target_coin:
            await send_message(client, chat_id, "Некорректный тикер монеты. Пример: <code>/alert sol 65</code>")
            return
        target = to_dec(raw_num)
        if target is None or target <= 0:
            await send_message(client, chat_id, "Некорректная цена. Пример: <code>0.69</code>")
            return
        try:
            data = await get_coin_price(client, target_coin)
        except Exception as e:
            await send_message(client, chat_id, f"Не удалось получить курс {html.escape(target_coin)}: {html.escape(str(e))}")
            return

        if target == data.price:
            await send_message(client, chat_id, f"Курс <b>{target_coin}/USDT</b> уже равен <b>${fmt_exact(data.price, target_coin)}</b>.")
            return

        item = add_alert(chat_id, target_coin, target, data.price)
        cond_txt = "опустится до" if item["direction"] == "below" else "вырастет до"
        sign = "≤" if item["direction"] == "below" else "≥"
        await send_message(
            client,
            chat_id,
            f"Лимит #{item['id']} установлен: <b>{target_coin} {sign} ${fmt_exact(target, target_coin)}</b>\n"
            f"Сейчас: <code>${fmt_exact(data.price, target_coin)}</code> ({data.source})\n"
            f"Напишу моментально, как только {target_coin} {cond_txt} этой цены.",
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
    note = "Готово"
    body: str | None = None
    kb: dict | None = None

    if data.startswith("coin:"):
        c = norm_coin(data[5:])
        if c:
            set_user_coin(chat_id, c)
            note = f"Выбрана монета {c}"
            body, kb = await render_coin_menu(client, chat_id, header_prefix=f"Активная монета изменена на <b>{c}</b>.\n\n")
    elif data == "show_coins":
        body, kb = await render_coin_menu(client, chat_id)
    elif data == "show_list":
        body, kb = render_alerts_list(chat_id)
    elif data.startswith("del:") and data[4:].isdigit():
        remove_alert(chat_id, int(data[4:]))
        note = "Лимит удалён"
        body, kb = render_alerts_list(chat_id)
    elif data == "clear":
        clear_user_alerts(chat_id)
        note = "Все лимиты удалены"
        body, kb = render_alerts_list(chat_id)

    try:
        await tg_call(client, "answerCallbackQuery", {"callback_query_id": cb_id, "text": note})
    except Exception:
        pass

    if body is not None:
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
    """Публикует в канал СТРОГО GRAM/USDT. При обрыве сети повторяет через 10 сек, не пропуская слот."""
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
        "Постинг в канал %s (строго GRAM): интервал %d сек (%s), align=%s",
        CHANNEL_ID, INTERVAL_SEC, fmt_interval_label(INTERVAL_SEC), ALIGN_TO_CLOCK,
    )

    if next_ts > time.time():
        await wait_until(stop_event, next_ts)

    while not stop_event.is_set():
        tick_start = time.time()
        ok = False
        try:
            data = await get_coin_price(client, "GRAM", need_open=(prev_price is None))
            base_price = prev_price if prev_price is not None else data.open_prev
            text = build_channel_message(data.price, base_price, INTERVAL_SEC)
            await send_message(client, CHANNEL_ID, text)
            sent_ts = time.time()
            prev_price = data.price
            save_state(prev_price, sent_ts)
            ok = True
            logging.info(
                "Канал GRAM: $%s %s (%s, %.2fs)",
                fmt_exact(data.price, "GRAM"),
                fmt_pct_interval(data.price, base_price, INTERVAL_SEC),
                data.source,
                sent_ts - tick_start,
            )
        except Exception as e:
            logging.warning("Ошибка постинга в канал (повтор через 10с): %r", e)

        if not ok:
            await wait_until(stop_event, time.time() + 10)
            continue

        now_after = time.time()
        if ALIGN_TO_CLOCK:
            next_ts = next_aligned_ts(now_after)
        else:
            next_ts += INTERVAL_SEC
            if next_ts < now_after + 1:
                next_ts = now_after + INTERVAL_SEC
        await wait_until(stop_event, next_ts)


async def alert_watcher_loop(client: httpx.AsyncClient, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        coins = active_alert_coins()
        if not coins:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            continue

        for coin in coins:
            if stop_event.is_set():
                break
            try:
                data = await get_coin_price(client, coin, need_open=False)
                triggered = pop_triggered_alerts(coin, data.price)
                for a in triggered:
                    t = to_dec(a["target"])
                    cond = "≤" if a["direction"] == "below" else "≥"
                    msg = (
                        f"<b>{coin}/USDT достиг лимита!</b>\n\n"
                        f"Цена: <b>${fmt_exact(data.price, coin)}</b> ({data.source})\n"
                        f"Твой лимит #{a['id']}: <code>{coin} {cond} ${fmt_exact(t, coin)}</code>"
                    )
                    try:
                        await send_message(client, a["chat_id"], msg)
                        logging.info("Алерт #%s (%s) сработал для %s: $%s", a["id"], coin, a["chat_id"], fmt_exact(data.price, coin))
                    except Exception as e:
                        logging.warning("Не удалось отправить алерт %s: %r", a["chat_id"], e)
            except Exception as e:
                logging.warning("Ошибка проверки алертов (%s): %r", coin, e)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=ALERT_POLL_SEC)
        except asyncio.TimeoutError:
            pass


async def telegram_polling_loop(client: httpx.AsyncClient, stop_event: asyncio.Event) -> None:
    global _bot_username
    offset = 0
    try:
        me = await tg_call(client, "getMe", {})
        _bot_username = (me.get("result") or {}).get("username") or ""
        if _bot_username:
            logging.info("Бот авторизован: @%s", _bot_username)
    except Exception as e:
        logging.warning("getMe failed: %r", e)

    try:
        await tg_call(
            client,
            "setMyCommands",
            {
                "commands": [
                    {"command": "coins", "description": "Выбрать монету (GRAM, NOT, BTC, ETH, SOL, DOGE)"},
                    {"command": "list", "description": "Мои активные лимиты"},
                    {"command": "price", "description": "Курс монеты (напр. /price sol)"},
                    {"command": "alert", "description": "Поставить лимит (напр. /alert sol 65)"},
                    {"command": "clear", "description": "Удалить все лимиты"},
                ],
                "scope": {"type": "all_private_chats"},
            },
        )
        await tg_call(
            client,
            "setMyCommands",
            {
                "commands": [
                    {"command": "p", "description": "Курс монеты (напр. /p gram или /p 100 gram)"},
                ],
                "scope": {"type": "all_group_chats"},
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
                    "allowed_updates": ["message", "callback_query", "inline_query"],
                },
                timeout=35.0,
            )
            for upd in res.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                if "message" in upd:
                    m = upd["message"]
                    ctype = (m.get("chat") or {}).get("type")
                    if ctype == "private":
                        await handle_private_message(client, m)
                    elif ctype in ("group", "supergroup"):
                        await handle_group_message(client, m)
                elif "callback_query" in upd:
                    await handle_callback(client, upd["callback_query"])
                elif "inline_query" in upd:
                    await handle_inline_query(client, upd["inline_query"])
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
