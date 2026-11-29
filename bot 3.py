r"""
⭐ Telegram Stars Bot — продажа звёзд с автовыдачей через Fragment (один файл).

Оплата: CryptoBot (счета в рублях, клиент платит любой монетой).
Выдача: покупка на Fragment с вашего TON-кошелька сразу после оплаты.
Есть: калькулятор ₽ ↔ ⭐, логи действий в группу, админ-панель (/admin).

ЗАПУСК
    python -m venv venv && source venv/bin/activate      # Windows: venv\Scripts\activate
    pip install -r requirements.txt                        # нужен Python 3.10+
    python bot.py           # токен и админ уже вписаны; без .env бот стартует в ДЕМО-режиме

ДЕМО-РЕЖИМ (проверка без оплаты)
    Если в .env нет CRYPTOPAY_TOKEN, WALLET_MNEMONIC и FRAGMENT_COOKIES, бот сам запускается в демо:
    оплата имитируется кнопкой «Симулировать оплату», выдача — заглушка, реальных денег нет.

БОЕВОЙ РЕЖИМ
    cp .env.example .env и заполните три ключа (CRYPTOPAY_TOKEN, WALLET_MNEMONIC, FRAGMENT_COOKIES) — демо выключится само.

НАСТРОЙКА .env
    BOT_TOKEN        — уже вписан в код; в .env нужен, только чтобы заменить (например, после перевыпуска токена)
    ADMIN_IDS        — уже вписан в код; через запятую, если админов несколько
    CRYPTOPAY_TOKEN  — @CryptoBot → Crypto Pay → Create App → API Token
    PRICE_PER_STAR_RUB — цена звезды в рублях (по умолчанию 1.4; меняется и из админ-панели)
    WALLET_MNEMONIC  — seed-фраза TON-кошелька, подключённого к Fragment (держите только рабочий запас TON!)
    FRAGMENT_COOKIES — fragment.com/stars/buy в браузере с подключённым кошельком → F12 → Application →
                       Cookies: stel_ssid, stel_dt, stel_ton_token, stel_token, одной строкой "name=value; name=value"
    LOG_CHAT_ID / LOG_THREAD_ID — группа для логов: добавьте бота в группу и отправьте там /chatid

ВАЖНО
    * У Fragment нет официального API — используются те же запросы, что и у сайта. Они могут измениться.
    * Cookies Fragment со временем протухают: админ-панель → «Кошелёк» → «Проверить Fragment».
    * Сначала протестируйте на 50 звёздах (и на CRYPTOPAY_URL тестовой сети).
    * Бот помечает заказ выданным после отправки TON-транзакции и не проверяет зачисление звёзд — следите за балансом.
"""
import asyncio
import base64
import html
import json
import logging
import os
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

import aiohttp
import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
from pytoniq import Address, LiteBalancer, WalletV4R2
from pytoniq_core import Cell
from pytoniq_core.crypto.keys import mnemonic_to_private_key

try:
    from pytoniq import WalletV5R1
except ImportError:  # старая версия pytoniq
    WalletV5R1 = None

load_dotenv()
log = logging.getLogger("bot")


# ======================================================================
# 1. КОНФИГУРАЦИЯ
# ======================================================================
# ДЕМО-РЕЖИМ: для проверки меню, калькулятора и админ-панели без оплаты.
# CryptoBot, кошелёк и Fragment не нужны: оплата и выдача имитируются, реальных денег нет.
#   * DEMO_MODE не задан и ключи CRYPTOPAY_TOKEN / WALLET_MNEMONIC / FRAGMENT_COOKIES не заданы → демо включается сам;
#   * заданы все три ключа → боевой режим;
#   * заданы не все → ошибка с указанием, чего не хватает (демо молча не включится);
#   * DEMO_MODE=1 или DEMO_MODE=0 в .env переопределяет автоопределение.
_demo_env = (os.getenv("DEMO_MODE") or "").strip().lower()
if _demo_env:
    DEMO_MODE = _demo_env in ("1", "true", "yes", "on")
else:
    DEMO_MODE = not any(os.getenv(k) for k in ("CRYPTOPAY_TOKEN", "WALLET_MNEMONIC", "FRAGMENT_COOKIES"))


def _req(name: str, optional_in_demo: bool = False) -> str:
    v = os.getenv(name)
    if not v and DEMO_MODE and optional_in_demo:
        return ""
    if not v:
        raise SystemExit(f"Переменная {name} не задана в .env")
    return v


# --- Telegram ---
# ⚠️ Токен и ID админа вписаны прямо в код. Значения из .env (BOT_TOKEN, ADMIN_IDS) имеют приоритет.
# Не выкладывайте этот файл в открытый доступ (GitHub и т. п.): с токеном любой сможет управлять ботом.
BOT_TOKEN = os.getenv("BOT_TOKEN") or "9039604438:AAEbK4nreZg1w9YC7bJRh5XaaDX-80BQXRQ"
ADMIN_IDS = [int(x) for x in (os.getenv("ADMIN_IDS") or "8373485064").replace(" ", "").split(",") if x]
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "your_support").lstrip("@")
BRAND = os.getenv("BRAND_NAME", "Stars Shop")

# --- Логи действий в группу ---
LOG_CHAT_ID = int(os.getenv("LOG_CHAT_ID", "0") or 0)      # ID группы (например -1001234567890)
LOG_THREAD_ID = int(os.getenv("LOG_THREAD_ID", "0") or 0)  # ID темы, если в группе включены топики

# --- Оплата (CryptoBot / Crypto Pay API) ---
CRYPTOPAY_TOKEN = _req("CRYPTOPAY_TOKEN", optional_in_demo=True)
# Тестовая сеть: https://testnet-pay.crypt.bot/api
CRYPTOPAY_URL = os.getenv("CRYPTOPAY_URL", "https://pay.crypt.bot/api")

# --- Цены ---
PRICE_PER_STAR = float(os.getenv("PRICE_PER_STAR_RUB", "1.4"))  # ₽ за 1 звезду
PACKS = [50, 100, 250, 500, 1000, 2500]
MIN_STARS = 50
MAX_STARS = 10000
INVOICE_TTL = 900  # секунд на оплату счёта
POLL_INTERVAL = 7  # как часто проверять оплаты

# --- Fragment / TON ---
FRAGMENT_COOKIES = _req("FRAGMENT_COOKIES", optional_in_demo=True)
WALLET_MNEMONIC = _req("WALLET_MNEMONIC", optional_in_demo=True)
WALLET_VERSION = os.getenv("WALLET_VERSION", "v4r2")  # v4r2 или v5r1
MAX_TON_PER_ORDER = float(os.getenv("MAX_TON_PER_ORDER", "100"))  # защита от аномальной суммы

DB_PATH = os.getenv("DB_PATH", "bot.db")


# ======================================================================
# 2. БАЗА ДАННЫХ (SQLite)
# ======================================================================
_db: aiosqlite.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    username   TEXT,
    first_name TEXT,
    created_at INTEGER,
    banned     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    recipient  TEXT NOT NULL,
    stars      INTEGER NOT NULL,
    amount     REAL NOT NULL,   -- сумма в рублях
    invoice_id INTEGER,
    pay_url    TEXT,
    status     TEXT NOT NULL,   -- pending | delivering | delivered | failed | expired
    error      TEXT,
    created_at INTEGER,
    updated_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
"""


def _now() -> int:
    return int(time.time())


async def db_init() -> None:
    global _db
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.executescript(SCHEMA)
    # миграция со старой версии (колонка была amount_usd)
    cur = await _db.execute("PRAGMA table_info(orders)")
    if "amount_usd" in [r["name"] for r in await cur.fetchall()]:
        await _db.execute("ALTER TABLE orders RENAME COLUMN amount_usd TO amount")
    cur = await _db.execute("PRAGMA table_info(users)")
    if "banned" not in [r["name"] for r in await cur.fetchall()]:
        await _db.execute("ALTER TABLE users ADD COLUMN banned INTEGER NOT NULL DEFAULT 0")
    await _db.commit()


async def db_upsert_user(user) -> bool:
    """Сохраняет пользователя. Возвращает True, если он новый."""
    cur = await _db.execute("SELECT 1 FROM users WHERE id=?", (user.id,))
    is_new = await cur.fetchone() is None
    await _db.execute(
        "INSERT INTO users(id, username, first_name, created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
        (user.id, user.username, user.first_name, _now()),
    )
    await _db.commit()
    return is_new


async def db_get_user(user_id: int):
    cur = await _db.execute("SELECT * FROM users WHERE id=?", (user_id,))
    return await cur.fetchone()


async def db_create_order(user_id: int, recipient: str, stars: int, amount: float) -> int:
    now = _now()
    cur = await _db.execute(
        "INSERT INTO orders(user_id, recipient, stars, amount, status, created_at, updated_at) "
        "VALUES(?,?,?,?,'pending',?,?)",
        (user_id, recipient, stars, amount, now, now),
    )
    await _db.commit()
    return cur.lastrowid


async def db_set_invoice(order_id: int, invoice_id: int, pay_url: str) -> None:
    await _db.execute(
        "UPDATE orders SET invoice_id=?, pay_url=?, updated_at=? WHERE id=?",
        (invoice_id, pay_url, _now(), order_id),
    )
    await _db.commit()


async def db_get_order(order_id: int):
    cur = await _db.execute("SELECT * FROM orders WHERE id=?", (order_id,))
    return await cur.fetchone()


async def db_orders_by_status(status: str):
    cur = await _db.execute("SELECT * FROM orders WHERE status=?", (status,))
    return await cur.fetchall()


async def db_user_orders(user_id: int, limit: int = 8):
    cur = await _db.execute(
        "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
    )
    return await cur.fetchall()


async def db_claim(order_id: int, from_status: str, to_status: str) -> bool:
    """Атомарно переводит заказ из одного статуса в другой.
    Гарантирует, что один заказ не будет выдан дважды."""
    cur = await _db.execute(
        "UPDATE orders SET status=?, updated_at=? WHERE id=? AND status=?",
        (to_status, _now(), order_id, from_status),
    )
    await _db.commit()
    return cur.rowcount == 1


async def db_finish(order_id: int, status: str, error: str | None = None) -> None:
    await _db.execute(
        "UPDATE orders SET status=?, error=?, updated_at=? WHERE id=?",
        (status, error, _now(), order_id),
    )
    await _db.commit()


async def db_user_stats(user_id: int):
    cur = await _db.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(stars),0) AS s FROM orders "
        "WHERE user_id=? AND status='delivered'",
        (user_id,),
    )
    return await cur.fetchone()


async def db_global_stats() -> dict:
    out = {}
    cur = await _db.execute("SELECT COUNT(*) AS c FROM users")
    out["users"] = (await cur.fetchone())["c"]
    cur = await _db.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(stars),0) AS s, COALESCE(SUM(amount),0) AS r "
        "FROM orders WHERE status='delivered'"
    )
    row = await cur.fetchone()
    out.update(orders=row["c"], stars=row["s"], revenue=row["r"])
    for st in ("pending", "failed", "delivering"):
        cur = await _db.execute("SELECT COUNT(*) AS c FROM orders WHERE status=?", (st,))
        out[st] = (await cur.fetchone())["c"]
    return out


async def db_all_user_ids() -> list[int]:
    cur = await _db.execute("SELECT id FROM users WHERE banned=0")
    return [r["id"] for r in await cur.fetchall()]


# ===================== для админ-панели =====================
async def db_get_setting(key: str, default: str | None = None) -> str | None:
    cur = await _db.execute("SELECT value FROM settings WHERE key=?", (key,))
    row = await cur.fetchone()
    return row["value"] if row else default


async def db_set_setting(key: str, value) -> None:
    await _db.execute(
        "INSERT INTO settings(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    await _db.commit()


async def db_set_banned(user_id: int, flag: bool) -> None:
    await _db.execute("UPDATE users SET banned=? WHERE id=?", (1 if flag else 0, user_id))
    await _db.commit()


async def db_banned_ids() -> list[int]:
    cur = await _db.execute("SELECT id FROM users WHERE banned=1")
    return [r["id"] for r in await cur.fetchall()]


async def db_banned_users(limit: int = 20):
    cur = await _db.execute("SELECT * FROM users WHERE banned=1 LIMIT ?", (limit,))
    return await cur.fetchall()


async def db_find_user(query: str):
    """Поиск по ID или @username."""
    q = query.strip().lstrip("@")
    if q.isdigit():
        cur = await _db.execute("SELECT * FROM users WHERE id=?", (int(q),))
    else:
        cur = await _db.execute("SELECT * FROM users WHERE lower(username)=lower(?)", (q,))
    return await cur.fetchone()


async def db_user_summary(user_id: int):
    cur = await _db.execute(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(CASE WHEN status='delivered' THEN 1 ELSE 0 END),0) AS done, "
        "COALESCE(SUM(CASE WHEN status='delivered' THEN stars END),0) AS stars, "
        "COALESCE(SUM(CASE WHEN status='delivered' THEN amount END),0) AS spent "
        "FROM orders WHERE user_id=?",
        (user_id,),
    )
    return await cur.fetchone()


async def db_stats_since(ts: int) -> dict:
    """Статистика за период (ts=0 — за всё время)."""
    cur = await _db.execute("SELECT COUNT(*) AS c FROM users WHERE created_at>=?", (ts,))
    new_users = (await cur.fetchone())["c"]
    cur = await _db.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(stars),0) AS s, COALESCE(SUM(amount),0) AS r "
        "FROM orders WHERE status='delivered' AND updated_at>=?",
        (ts,),
    )
    row = await cur.fetchone()
    return {"new_users": new_users, "orders": row["c"], "stars": row["s"], "revenue": row["r"]}


async def db_count_by_status() -> dict:
    cur = await _db.execute("SELECT status, COUNT(*) AS c FROM orders GROUP BY status")
    return {r["status"]: r["c"] for r in await cur.fetchall()}


async def db_count_orders(status: str | None = None) -> int:
    if status:
        cur = await _db.execute("SELECT COUNT(*) AS c FROM orders WHERE status=?", (status,))
    else:
        cur = await _db.execute("SELECT COUNT(*) AS c FROM orders")
    return (await cur.fetchone())["c"]


async def db_orders_page(status: str | None, limit: int, offset: int):
    if status:
        cur = await _db.execute(
            "SELECT * FROM orders WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?", (status, limit, offset)
        )
    else:
        cur = await _db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
    return await cur.fetchall()


# ======================================================================
# 3. ОПЛАТА: CryptoBot (Crypto Pay API)
# ======================================================================
class CryptoPayError(Exception):
    pass


class CryptoPay:
    """Минимальный клиент Crypto Pay API (@CryptoBot)."""

    async def _call(self, method: str, **params):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.post(
                f"{CRYPTOPAY_URL}/{method}",
                headers={"Crypto-Pay-API-Token": CRYPTOPAY_TOKEN},
                json=params,
            ) as r:
                data = await r.json(content_type=None)
        if not data.get("ok"):
            raise CryptoPayError(f"{method}: {data.get('error')}")
        return data["result"]

    async def create_invoice(self, amount_rub: float, description: str, payload: str, expires_in: int):
        if DEMO_MODE:  # фиктивный счёт, в CryptoBot не ходим
            return {"invoice_id": int(time.time() * 1000) % 1_000_000_000, "bot_invoice_url": None}
        # Счёт выставляется в рублях, клиент сам выбирает монету (USDT, TON, BTC ...)
        return await self._call(
            "createInvoice",
            currency_type="fiat",
            fiat="RUB",
            amount=f"{amount_rub:.2f}",
            description=description[:1000],
            payload=payload,
            expires_in=expires_in,
            allow_comments=False,
        )

    async def get_invoices(self, ids: list[int]) -> list[dict]:
        if not ids or DEMO_MODE:
            return []
        res = await self._call("getInvoices", invoice_ids=",".join(map(str, ids)), count=1000)
        return res["items"] if isinstance(res, dict) else res

    @staticmethod
    def pay_url(invoice: dict) -> str:
        return invoice.get("bot_invoice_url") or invoice.get("pay_url")


# ======================================================================
# 4. АВТОВЫДАЧА: Fragment + TON
# ======================================================================
BASE = "https://fragment.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEVICE = json.dumps(
    {
        "platform": "web",
        "appName": "tonkeeper",
        "appVersion": "3",
        "maxProtocolVersion": 2,
        "features": ["SendTransaction", {"name": "SendTransaction", "maxMessages": 4}],
    }
)
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


def valid_username(u: str) -> bool:
    return bool(USERNAME_RE.match(u))


class FragmentError(Exception):
    pass


class RecipientNotFound(FragmentError):
    pass


class FragmentClient:
    def __init__(self):
        self._cookies = FRAGMENT_COOKIES.replace("\n", "").strip()
        self._mnemonic = WALLET_MNEMONIC.split()
        self._hash: str | None = None
        self._provider: LiteBalancer | None = None
        self._wallet = None
        self._pubkey: bytes | None = None
        self._lock = asyncio.Lock()  # выдачи идут строго по очереди (seqno кошелька)

    # ---------- HTTP ----------
    def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            headers={
                "User-Agent": UA,
                "Cookie": self._cookies,
                "Origin": BASE,
                "Referer": f"{BASE}/stars/buy",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=aiohttp.ClientTimeout(total=30),
        )

    async def _load_hash(self) -> None:
        async with self._session() as s:
            async with s.get(f"{BASE}/stars/buy") as r:
                html = await r.text()
        m = re.search(r"api\?hash=([0-9a-f]+)", html)
        if not m:
            raise FragmentError("Не удалось получить hash Fragment — вероятно, cookies устарели")
        self._hash = m.group(1)

    async def _api(self, method: str, **data) -> dict:
        if not self._hash:
            await self._load_hash()
        payload = {k: str(v) for k, v in data.items()}
        payload["method"] = method
        async with self._session() as s:
            async with s.post(f"{BASE}/api?hash={self._hash}", data=payload) as r:
                if r.status != 200:
                    raise FragmentError(f"{method}: HTTP {r.status}")
                return await r.json(content_type=None)

    @staticmethod
    def _check(res: dict, method: str) -> dict:
        if res.get("error"):
            raise FragmentError(f"{method}: {res['error']}")
        return res

    # ---------- Кошелёк ----------
    async def _ensure_wallet(self) -> None:
        if self._wallet:
            return
        self._provider = LiteBalancer.from_mainnet_config(trust_level=1)
        await self._provider.start_up()
        cls = WalletV5R1 if (WALLET_VERSION.lower() == "v5r1" and WalletV5R1) else WalletV4R2
        self._wallet = await cls.from_mnemonic(self._provider, self._mnemonic)
        self._pubkey = mnemonic_to_private_key(self._mnemonic)[0]

    def _account_json(self) -> str:
        w = self._wallet
        return json.dumps(
            {
                "address": w.address.to_str(is_user_friendly=False),
                "chain": "-239",
                "walletStateInit": base64.b64encode(w.state_init.serialize().to_boc()).decode(),
                "publicKey": self._pubkey.hex(),
            }
        )

    async def wallet_info(self) -> tuple[str, float]:
        """Адрес и баланс TON рабочего кошелька."""
        if DEMO_MODE:
            return ("демо-режим: кошелёк не подключён", 0.0)
        await self._ensure_wallet()
        addr = self._wallet.address.to_str()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(
                "https://toncenter.com/api/v2/getAddressBalance", params={"address": addr}
            ) as r:
                d = await r.json(content_type=None)
        return addr, int(d["result"]) / 1e9

    # ---------- Fragment ----------
    async def search_recipient(self, username: str) -> str:
        if DEMO_MODE:
            return "demo"
        res = await self._api("searchStarsRecipient", query=username.lstrip("@"), quantity="")
        found = res.get("found")
        if found and found.get("recipient"):
            return found["recipient"]
        err = str(res.get("error", ""))
        if not err or "no telegram users" in err.lower():
            raise RecipientNotFound(username)
        raise FragmentError(f"searchStarsRecipient: {err}")

    async def buy_stars(self, username: str, stars: int) -> str:
        """Покупает звёзды на @username. Возвращает id запроса Fragment."""
        if DEMO_MODE:  # имитация выдачи
            await asyncio.sleep(1.5)
            log.info("[ДЕМО] «выдано» %s звёзд → @%s", stars, username)
            return "DEMO"
        async with self._lock:
            await self._ensure_wallet()

            # Шаги 1-3: подготовка запроса (можно безопасно повторять)
            msg = req_id = None
            last_err: Exception | None = None
            for attempt in range(3):
                try:
                    recipient = await self.search_recipient(username)
                    init = self._check(
                        await self._api("initBuyStarsRequest", recipient=recipient, quantity=stars),
                        "initBuyStarsRequest",
                    )
                    req_id = init.get("req_id")
                    if not req_id:
                        raise FragmentError(f"initBuyStarsRequest: нет req_id ({init})")
                    link = self._check(
                        await self._api(
                            "getBuyStarsLink",
                            account=self._account_json(),
                            device=DEVICE,
                            transaction=1,
                            id=req_id,
                            show_sender=0,
                        ),
                        "getBuyStarsLink",
                    )
                    msgs = (link.get("transaction") or {}).get("messages") or []
                    if not msgs:
                        raise FragmentError(f"getBuyStarsLink: нет transaction.messages ({link})")
                    msg = msgs[0]
                    break
                except RecipientNotFound:
                    raise
                except (FragmentError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                    last_err = e
                    log.warning("Fragment: попытка %s не удалась: %s", attempt + 1, e)
                    self._hash = None  # возможно hash устарел
                    await asyncio.sleep(2 * (attempt + 1))
            if msg is None:
                raise FragmentError(f"Fragment недоступен: {last_err}")

            # Шаг 4: оплата TON-транзакцией (НЕ повторяется автоматически)
            ton_amount = int(msg["amount"])
            if ton_amount > MAX_TON_PER_ORDER * 1e9:
                raise FragmentError(f"Сумма {ton_amount / 1e9:.2f} TON превышает лимит заказа")

            raw = msg["payload"]
            raw += "=" * (-len(raw) % 4)
            body = Cell.one_from_boc(base64.b64decode(raw))
            await self._wallet.transfer(
                destination=Address(msg["address"]), amount=ton_amount, body=body
            )
            log.info("Отправлено %s TON за %s звёзд → @%s (req %s)", ton_amount / 1e9, stars, username, req_id)
            return req_id

    async def close(self) -> None:
        if self._provider:
            try:
                await self._provider.close_all()
            except Exception:
                pass


# ======================================================================
# 5. ЛОГИ ДЕЙСТВИЙ В ГРУППУ
# ======================================================================
_tg_queue: asyncio.Queue = asyncio.Queue(maxsize=2000)

CB_LABELS = {
    "menu": "🏠 Главное меню",
    "buy": "⭐ Открыл «Купить звёзды»",
    "custom": "✏️ Выбрал «Своё количество»",
    "calc": "🧮 Открыл калькулятор",
    "calc:rub": "🧮 Калькулятор: режим ₽ → ⭐",
    "calc:stars": "🧮 Калькулятор: режим ⭐ → ₽",
    "profile": "👤 Открыл профиль",
    "orders": "📦 Открыл «Мои заказы»",
    "about": "ℹ️ Открыл «О сервисе»",
    "to:self": "🙋 Получатель: себе",
    "to:other": "👥 Получатель: другому",
    "confirm": "✅ Подтвердил заказ",
}


def who_raw(uid: int, name: str | None, username: str | None) -> str:
    un = f" (@{html.escape(username)})" if username else ""
    return f'👤 <a href="tg://user?id={uid}">{html.escape(name or "—")}</a>{un} · <code>{uid}</code>'


def who(user) -> str:
    return who_raw(user.id, user.first_name, user.username)


def cb_label(data: str) -> str:
    if data in CB_LABELS:
        return CB_LABELS[data]
    if data.startswith("pack:"):
        return f"⭐ Выбрал пакет: {html.escape(data[5:])} ⭐"
    if data.startswith("check:"):
        return f"🔄 Проверил оплату заказа #{html.escape(data[6:])}"
    if data.startswith("retry:"):
        return f"🔁 Админ: повтор выдачи #{html.escape(data[6:])}"
    return f"🖱 {html.escape(data)}"


def tg_emit(text: str) -> None:
    """Поставить запись в очередь. Ничего не делает, если LOG_CHAT_ID не задан."""
    if not LOG_CHAT_ID:
        return
    try:
        _tg_queue.put_nowait(text)
    except asyncio.QueueFull:
        pass


async def _tg_send(text: str) -> None:
    for _ in range(3):
        try:
            await bot.send_message(
                LOG_CHAT_ID,
                text,
                message_thread_id=LOG_THREAD_ID or None,
                disable_notification=True,
            )
            return
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except Exception as e:
            log.warning("Не удалось отправить лог в группу: %s", e)
            return


async def tg_worker() -> None:
    carry = None
    while True:
        first = carry if carry is not None else await _tg_queue.get()
        carry = None
        parts, size = [first], len(first)
        # если накопилась очередь — склеиваем записи в одно сообщение
        while not _tg_queue.empty() and len(parts) < 15:
            nxt = _tg_queue.get_nowait()
            if size + len(nxt) + 2 > 3800:
                carry = nxt
                break
            parts.append(nxt)
            size += len(nxt) + 2
        await _tg_send("\n\n".join(parts))
        await asyncio.sleep(3)  # ~20 сообщений/мин — лимит Telegram для групп


class ActionLogger(BaseMiddleware):
    """Логирует каждое нажатие кнопки и сообщение пользователя в личке с ботом."""

    async def __call__(self, handler, event, data):
        try:
            if isinstance(event, CallbackQuery):
                if event.message and event.message.chat.type == "private":
                    tg_emit(f"{who(event.from_user)}\n🖱 {cb_label(event.data or '')}")
            elif isinstance(event, Message):
                if event.chat.type == "private" and event.from_user:
                    ctype = getattr(event.content_type, "value", event.content_type)
                    text = event.text or event.caption or f"[{ctype}]"
                    tg_emit(f"{who(event.from_user)}\n💬 <code>{html.escape(text[:300])}</code>")
        except Exception:
            log.exception("ActionLogger")
        return await handler(event, data)


# ======================================================================
# 6. ДОСТУП: баны и технический режим
# ======================================================================
ACCESS = {"maintenance": False, "banned": set()}


async def access_load() -> None:
    ACCESS["banned"] = set(await db_banned_ids())
    ACCESS["maintenance"] = (await db_get_setting("maintenance", "0")) == "1"


async def set_ban(uid: int, flag: bool) -> None:
    await db_set_banned(uid, flag)
    if flag:
        ACCESS["banned"].add(uid)
    else:
        ACCESS["banned"].discard(uid)


async def set_maintenance(flag: bool) -> None:
    await db_set_setting("maintenance", "1" if flag else "0")
    ACCESS["maintenance"] = flag


class AccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user and user.id not in ADMIN_IDS:
            text = None
            if user.id in ACCESS["banned"]:
                text = "🚫 Доступ к боту ограничен."
            elif ACCESS["maintenance"]:
                text = "🛠 Технические работы. Скоро вернёмся — попробуйте чуть позже."
            if text:
                try:
                    if isinstance(event, CallbackQuery):
                        await event.answer(text, show_alert=True)
                    elif isinstance(event, Message) and event.chat.type == "private":
                        await event.answer(text)
                except Exception as e:
                    log.warning("AccessMiddleware: %s", e)
                return None
        return await handler(event, data)


# ======================================================================
# 7. БОТ: меню, покупка, калькулятор, автовыдача
# ======================================================================
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
router = Router()
crypto = CryptoPay()
fragment = FragmentClient()
IS_ADMIN = F.from_user.id.in_(ADMIN_IDS)

router.message.outer_middleware(AccessMiddleware())
router.callback_query.outer_middleware(AccessMiddleware())
router.message.outer_middleware(ActionLogger())
router.callback_query.outer_middleware(ActionLogger())

_tasks: set[asyncio.Task] = set()


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


class Buy(StatesGroup):
    custom = State()
    username = State()


class Calc(StatesGroup):
    rub = State()
    stars = State()


# ============================ Цены ============================
RATE = Decimal(str(PRICE_PER_STAR))  # ₽ за 1 звезду (меняется из админ-панели)
NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")


def apply_rate(value: float) -> None:
    global RATE
    RATE = Decimal(str(value))


def price(stars: int) -> float:
    """Стоимость в рублях."""
    return float((RATE * stars).quantize(Decimal("0.01")))


def stars_for_rub(rub: Decimal) -> int:
    """Сколько звёзд можно купить на сумму (с округлением вниз)."""
    return int(rub // RATE)


def money(x) -> str:
    s = f"{Decimal(str(x)):.2f}".rstrip("0").rstrip(".")
    return f"{s} ₽"


def parse_number(text: str) -> Decimal | None:
    m = NUM_RE.search(text.replace(" ", ""))
    return Decimal(m.group().replace(",", ".")) if m else None


# ============================ Тексты ============================
def welcome() -> str:
    text = (
        f"<b>⭐ {html.escape(BRAND)}</b>\n"
        "<i>Telegram Stars — быстро, безопасно, без переплат</i>\n\n"
        "⚡ <b>Автовыдача 24/7</b> — звёзды приходят сразу после оплаты\n"
        "🔒 <b>Безопасно</b> — нужен только @username, без доступа к аккаунту\n"
        f"💎 <b>Выгодный курс</b> — всего {money(RATE)} за звезду\n"
        "💳 <b>Оплата криптовалютой</b> через CryptoBot\n\n"
        "Выберите действие 👇"
    )
    if DEMO_MODE:
        text = "🧪 <b>ДЕМО-РЕЖИМ</b> — оплата и выдача имитируются\n\n" + text
    return text

ABOUT = (
    f"<b>ℹ️ О сервисе {html.escape(BRAND)}</b>\n\n"
    "Мы продаём Telegram Stars с автоматической выдачей через Fragment.\n\n"
    "<b>Как это работает:</b>\n"
    "1️⃣ Выбираете количество звёзд\n"
    "2️⃣ Указываете получателя (@username)\n"
    "3️⃣ Оплачиваете счёт в CryptoBot\n"
    "4️⃣ Бот сам отправляет звёзды — обычно за 1–2 минуты\n\n"
    f"Вопросы? Пишите @{SUPPORT_USERNAME}"
)

STATUS = {
    "pending": "⏳ Ждёт оплаты",
    "delivering": "🚚 Выдаётся",
    "delivered": "✅ Выдан",
    "failed": "🛠 В обработке",
    "expired": "⌛ Истёк",
}


# ============================ Клавиатуры ============================
def kb_main() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⭐ Купить звёзды", callback_data="buy")
    b.button(text="🧮 Калькулятор", callback_data="calc")
    b.button(text="👤 Профиль", callback_data="profile")
    b.button(text="📦 Мои заказы", callback_data="orders")
    b.button(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME}")
    b.button(text="ℹ️ О сервисе", callback_data="about")
    b.adjust(1, 1, 2, 2)
    return b.as_markup()


def kb_back(to: str = "menu") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Назад", callback_data=to)
    return b.as_markup()


def kb_after_order() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⭐ Купить ещё", callback_data="buy")
    b.button(text="🏠 Меню", callback_data="menu")
    b.adjust(2)
    return b.as_markup()


# ============================ Хелперы ============================
async def show(msg: Message, text: str, kb: InlineKeyboardMarkup | None = None, edit: bool = False):
    if edit:
        try:
            await msg.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                raise
    else:
        await msg.answer(text, reply_markup=kb)


async def safe_send(chat_id: int, text: str, **kw) -> None:
    try:
        await bot.send_message(chat_id, text, **kw)
    except Exception as e:
        log.warning("Не удалось отправить сообщение %s: %s", chat_id, e)


async def who_db(uid: int) -> str:
    u = await db_get_user(uid)
    return who_raw(uid, u["first_name"] if u else None, u["username"] if u else None)


async def notify_admins(text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    for a in ADMIN_IDS:
        await safe_send(a, text, reply_markup=kb)


# ============================ Меню ============================
@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    if await db_upsert_user(m.from_user):
        tg_emit(f"🆕 <b>Новый пользователь</b>\n{who(m.from_user)}")
    await m.answer(welcome(), reply_markup=kb_main())


@router.callback_query(F.data == "menu")
async def cb_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c.message, welcome(), kb_main(), edit=True)
    await c.answer()


@router.callback_query(F.data == "about")
async def cb_about(c: CallbackQuery):
    await show(c.message, ABOUT, kb_back(), edit=True)
    await c.answer()


@router.callback_query(F.data == "profile")
async def cb_profile(c: CallbackQuery):
    st = await db_user_stats(c.from_user.id)
    uname = f"@{c.from_user.username}" if c.from_user.username else "не указан"
    text = (
        "<b>👤 Профиль</b>\n\n"
        f"🆔 ID: <code>{c.from_user.id}</code>\n"
        f"🔗 Username: {uname}\n\n"
        f"📦 Выполнено заказов: <b>{st['c']}</b>\n"
        f"⭐ Куплено звёзд: <b>{st['s']}</b>"
    )
    await show(c.message, text, kb_back(), edit=True)
    await c.answer()


@router.callback_query(F.data == "orders")
async def cb_orders(c: CallbackQuery):
    rows = await db_user_orders(c.from_user.id)
    if not rows:
        text = "<b>📦 Мои заказы</b>\n\nПока пусто. Самое время купить звёзды ⭐"
    else:
        lines = [
            f"<b>#{o['id']}</b> · ⭐ {o['stars']} → @{o['recipient']}\n    {STATUS.get(o['status'], o['status'])}"
            for o in rows
        ]
        text = "<b>📦 Мои заказы</b>\n\n" + "\n\n".join(lines)
    await show(c.message, text, kb_back(), edit=True)
    await c.answer()


# ============================ Калькулятор ============================
def kb_calc_result(stars: int | None) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if stars and MIN_STARS <= stars <= MAX_STARS:
        b.button(text=f"⭐ Купить {stars} за {money(price(stars))}", callback_data=f"pack:{stars}")
    b.button(text="🧮 Калькулятор", callback_data="calc")
    b.button(text="🏠 Меню", callback_data="menu")
    b.adjust(1)
    return b.as_markup()


@router.callback_query(F.data == "calc")
async def cb_calc(c: CallbackQuery, state: FSMContext):
    await state.clear()
    b = InlineKeyboardBuilder()
    b.button(text="₽ → ⭐ Сколько звёзд получу", callback_data="calc:rub")
    b.button(text="⭐ → ₽ Сколько это стоит", callback_data="calc:stars")
    b.button(text="⬅️ Назад", callback_data="menu")
    b.adjust(1)
    text = (
        "<b>🧮 Калькулятор звёзд</b>\n\n"
        f"Курс: <b>{money(RATE)}</b> = 1 ⭐\n"
        f"Минимальный заказ: {MIN_STARS} ⭐ ({money(price(MIN_STARS))})\n\n"
        "Что посчитать?"
    )
    await show(c.message, text, b.as_markup(), edit=True)
    await c.answer()


@router.callback_query(F.data.in_({"calc:rub", "calc:stars"}))
async def cb_calc_mode(c: CallbackQuery, state: FSMContext):
    if c.data == "calc:rub":
        await state.set_state(Calc.rub)
        text = "💵 Введите сумму в рублях, например <code>500</code>:"
    else:
        await state.set_state(Calc.stars)
        text = "⭐ Введите количество звёзд, например <code>250</code>:"
    await show(c.message, text, kb_back("calc"), edit=True)
    await c.answer()


@router.message(Calc.rub, F.text, ~F.text.startswith("/"))
async def msg_calc_rub(m: Message):
    rub = parse_number(m.text)
    if rub is None or rub <= 0 or rub > 10_000_000:
        await m.answer("⚠️ Введите сумму в рублях, например <code>500</code>")
        return
    stars = stars_for_rub(rub)
    spent = RATE * stars
    lines = [
        "<b>🧮 Результат</b>\n",
        f"💵 {money(rub)}  →  ⭐ <b>{stars}</b> звёзд",
        f"Курс: {money(RATE)} за звезду",
    ]
    buy = stars
    if stars < MIN_STARS:
        lines.append(
            f"\n⚠️ Минимальный заказ — {MIN_STARS} ⭐ ({money(price(MIN_STARS))}). "
            f"Не хватает {money(price(MIN_STARS) - float(rub))}."
        )
        buy = None
    else:
        if stars > MAX_STARS:
            lines.append(f"\n⚠️ Максимум за один заказ — {MAX_STARS} ⭐.")
            buy = MAX_STARS
        else:
            left = rub - spent
            if left >= Decimal("0.01"):
                lines.append(f"Остаток {money(left)} не используется")
    lines.append("\n<i>Отправьте другое число, чтобы пересчитать 👇</i>")
    await m.answer("\n".join(lines), reply_markup=kb_calc_result(buy))


@router.message(Calc.stars, F.text, ~F.text.startswith("/"))
async def msg_calc_stars(m: Message):
    n = parse_number(m.text)
    if n is None or n < 1 or n > 10_000_000:
        await m.answer("⚠️ Введите количество звёзд, например <code>250</code>")
        return
    stars = int(n)
    lines = [
        "<b>🧮 Результат</b>\n",
        f"⭐ <b>{stars}</b> звёзд  →  💵 <b>{money(price(stars))}</b>",
        f"Курс: {money(RATE)} за звезду",
    ]
    buy = stars
    if stars < MIN_STARS:
        lines.append(f"\n⚠️ Минимальный заказ — {MIN_STARS} ⭐ ({money(price(MIN_STARS))}).")
        buy = None
    elif stars > MAX_STARS:
        lines.append(f"\n⚠️ Максимум за один заказ — {MAX_STARS} ⭐ ({money(price(MAX_STARS))}).")
        buy = MAX_STARS
    lines.append("\n<i>Отправьте другое число, чтобы пересчитать 👇</i>")
    await m.answer("\n".join(lines), reply_markup=kb_calc_result(buy))


# ============================ Покупка ============================
@router.callback_query(F.data == "buy")
async def cb_buy(c: CallbackQuery, state: FSMContext):
    await state.clear()
    b = InlineKeyboardBuilder()
    for s in PACKS:
        b.button(text=f"⭐ {s} · {money(price(s))}", callback_data=f"pack:{s}")
    b.button(text="✏️ Своё количество", callback_data="custom")
    b.button(text="⬅️ Назад", callback_data="menu")
    b.adjust(2, 2, 2, 1, 1)
    text = (
        "<b>⭐ Выберите пакет звёзд</b>\n\n"
        f"Курс: <b>{money(RATE)}</b> за 1 звезду\n"
        f"Минимум {MIN_STARS}, максимум {MAX_STARS}"
    )
    await show(c.message, text, b.as_markup(), edit=True)
    await c.answer()


@router.callback_query(F.data == "custom")
async def cb_custom(c: CallbackQuery, state: FSMContext):
    await state.set_state(Buy.custom)
    await show(c.message, f"✏️ Введите количество звёзд ({MIN_STARS}–{MAX_STARS}):", kb_back("buy"), edit=True)
    await c.answer()


@router.message(Buy.custom)
async def msg_custom(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    if not t.isdigit() or not MIN_STARS <= int(t) <= MAX_STARS:
        await m.answer(f"⚠️ Введите число от {MIN_STARS} до {MAX_STARS}.")
        return
    await ask_recipient(m, state, int(t), m.from_user, edit=False)


@router.callback_query(F.data.startswith("pack:"))
async def cb_pack(c: CallbackQuery, state: FSMContext):
    await ask_recipient(c.message, state, int(c.data.split(":")[1]), c.from_user, edit=True)
    await c.answer()


async def ask_recipient(msg: Message, state: FSMContext, stars: int, user, edit: bool):
    await state.set_state(None)
    await state.update_data(stars=stars, recipient=None)
    b = InlineKeyboardBuilder()
    if user.username:
        b.button(text=f"🙋 Себе (@{user.username})", callback_data="to:self")
    b.button(text="👥 Другому человеку", callback_data="to:other")
    b.button(text="⬅️ Назад", callback_data="buy")
    b.adjust(1)
    text = f"<b>⭐ {stars} звёзд</b> · {money(price(stars))}\n\nКому отправляем звёзды?"
    await show(msg, text, b.as_markup(), edit=edit)


@router.callback_query(F.data == "to:self")
async def cb_to_self(c: CallbackQuery, state: FSMContext):
    if not c.from_user.username:
        await c.answer("Установите @username в настройках Telegram", show_alert=True)
        return
    await show_confirm(c.message, state, c.from_user.username, edit=True)
    await c.answer()


@router.callback_query(F.data == "to:other")
async def cb_to_other(c: CallbackQuery, state: FSMContext):
    await state.set_state(Buy.username)
    await show(c.message, "👤 Отправьте <b>@username</b> получателя:", kb_back("buy"), edit=True)
    await c.answer()


@router.message(Buy.username)
async def msg_username(m: Message, state: FSMContext):
    u = (m.text or "").strip().removeprefix("https://t.me/").lstrip("@")
    if not valid_username(u):
        await m.answer("⚠️ Некорректный username. Пример: <code>@durov</code>")
        return
    await show_confirm(m, state, u, edit=False)


async def show_confirm(msg: Message, state: FSMContext, recipient: str, edit: bool):
    await state.set_state(None)
    await state.update_data(recipient=recipient)
    stars = (await state.get_data()).get("stars")
    b = InlineKeyboardBuilder()
    b.button(text="✅ Подтвердить", callback_data="confirm")
    b.button(text="❌ Отмена", callback_data="menu")
    b.adjust(2)
    text = (
        "<b>🧾 Проверьте заказ</b>\n\n"
        f"⭐ Звёзды: <b>{stars}</b>\n"
        f"👤 Получатель: <b>@{recipient}</b>\n"
        f"💰 К оплате: <b>{money(price(stars))}</b>"
    )
    await show(msg, text, b.as_markup(), edit=edit)


@router.callback_query(F.data == "confirm")
async def cb_confirm(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    stars, rcp = d.get("stars"), d.get("recipient")
    await state.clear()  # защита от двойного нажатия
    if not stars or not rcp:
        await c.answer("Сессия устарела, начните заново", show_alert=True)
        await show(c.message, welcome(), kb_main(), edit=True)
        return
    await c.answer()
    await show(c.message, "🔍 Проверяю получателя…", edit=True)

    try:
        await fragment.search_recipient(rcp)
    except RecipientNotFound:
        tg_emit(f"⚠️ Получатель не найден: @{rcp}\n{who(c.from_user)}")
        await show(c.message, f"❌ Пользователь <b>@{rcp}</b> не найден. Проверьте username.", kb_back("buy"), edit=True)
        return
    except Exception as e:
        log.exception("Fragment недоступен")
        tg_emit(f"🚨 <b>Fragment недоступен</b>\n{who(c.from_user)}\n<code>{html.escape(str(e))[:300]}</code>")
        await notify_admins(f"⚠️ Fragment недоступен (проверьте cookies):\n<code>{html.escape(str(e))[:300]}</code>")
        await show(c.message, f"⚠️ Сервис временно недоступен. Попробуйте позже или напишите @{SUPPORT_USERNAME}", kb_back(), edit=True)
        return

    amount = price(stars)
    order_id = await db_create_order(c.from_user.id, rcp, stars, amount)
    try:
        inv = await crypto.create_invoice(
            amount, f"{stars} Telegram Stars для @{rcp}", str(order_id), INVOICE_TTL
        )
    except Exception as e:
        log.exception("Не удалось создать счёт")
        tg_emit(f"🚨 <b>Не удалось создать счёт</b> (заказ #{order_id})\n{who(c.from_user)}\n<code>{html.escape(str(e))[:300]}</code>")
        await db_finish(order_id, "expired", f"invoice: {e}")
        await show(c.message, "⚠️ Не удалось создать счёт. Попробуйте ещё раз.", kb_back(), edit=True)
        return

    url = crypto.pay_url(inv)
    await db_set_invoice(order_id, inv["invoice_id"], url)
    tg_emit(
        f"🧾 <b>Заказ #{order_id}</b> · счёт выставлен\n{who(c.from_user)}\n"
        f"⭐ {stars} → @{rcp} · {money(amount)}"
    )

    b = InlineKeyboardBuilder()
    if DEMO_MODE:
        b.button(text="🧪 Симулировать оплату", callback_data=f"demopay:{order_id}")
    else:
        b.button(text="💳 Оплатить", url=url)
        b.button(text="🔄 Проверить оплату", callback_data=f"check:{order_id}")
    b.button(text="🏠 Меню", callback_data="menu")
    b.adjust(1)
    text = (
        f"<b>🧾 Заказ #{order_id}</b>\n\n"
        f"⭐ Звёзды: <b>{stars}</b>\n"
        f"👤 Получатель: <b>@{rcp}</b>\n"
        f"💰 К оплате: <b>{money(amount)}</b>\n\n"
        "Нажмите «Оплатить» — звёзды придут <b>автоматически</b> сразу после оплаты.\n"
        f"⏱ Счёт действует {INVOICE_TTL // 60} минут."
    )
    if DEMO_MODE:
        text += "\n\n🧪 <i>Демо-режим: реального счёта нет. Нажмите «Симулировать оплату».</i>"
    await show(c.message, text, b.as_markup(), edit=True)


@router.callback_query(F.data.startswith("demopay:"))
async def cb_demo_pay(c: CallbackQuery):
    """Только для DEMO_MODE: имитирует успешную оплату."""
    if not DEMO_MODE:
        await c.answer()
        return
    order = await db_get_order(int(c.data.split(":")[1]))
    if not order or order["user_id"] != c.from_user.id:
        await c.answer("Заказ не найден", show_alert=True)
        return
    if order["status"] != "pending":
        await c.answer("Заказ уже обработан", show_alert=True)
        return
    await c.answer("🧪 Оплата имитирована")
    spawn(fulfil(order["id"], "pending"))


@router.callback_query(F.data.startswith("check:"))
async def cb_check(c: CallbackQuery):
    order = await db_get_order(int(c.data.split(":")[1]))
    if not order or order["user_id"] != c.from_user.id:
        await c.answer("Заказ не найден", show_alert=True)
        return
    if order["status"] == "delivered":
        await c.answer("Заказ уже выполнен ✅", show_alert=True)
        return
    if order["status"] in ("delivering", "failed"):
        await c.answer("Оплата получена, заказ в работе 🚚", show_alert=True)
        return
    if order["status"] == "expired":
        await c.answer("Счёт истёк. Создайте новый заказ.", show_alert=True)
        return
    await sync_orders([order])
    fresh = await db_get_order(order["id"])
    if fresh["status"] == "pending":
        await c.answer("Оплата ещё не поступила. Подождите минуту и проверьте снова.", show_alert=True)
    else:
        await c.answer("Оплата найдена! 🎉")


# ============================ Автовыдача ============================
async def sync_orders(orders) -> None:
    """Сверяет неоплаченные заказы со статусом счетов CryptoBot."""
    orders = [o for o in orders if o["invoice_id"]]
    if not orders:
        return
    invoices = {i["invoice_id"]: i for i in await crypto.get_invoices([o["invoice_id"] for o in orders])}
    for o in orders:
        inv = invoices.get(o["invoice_id"])
        if not inv:
            continue
        if inv["status"] == "paid":
            spawn(fulfil(o["id"], "pending"))
        elif inv["status"] == "expired" and await db_claim(o["id"], "pending", "expired"):
            tg_emit(f"⌛ <b>Счёт истёк</b> · заказ #{o['id']} · {money(o['amount'])}\n{await who_db(o['user_id'])}")
            await safe_send(
                o["user_id"],
                f"⌛ Счёт по заказу <b>#{o['id']}</b> истёк. Оформите новый заказ.",
                reply_markup=kb_after_order(),
            )


async def fulfil(order_id: int, from_status: str) -> None:
    """Выдаёт звёзды. Атомарный claim гарантирует, что заказ выдастся только один раз."""
    if not await db_claim(order_id, from_status, "delivering"):
        return
    o = await db_get_order(order_id)
    who_s = await who_db(o["user_id"])
    title = "🔁 Повторная выдача" if from_status == "failed" else "💰 Оплачен заказ"
    tg_emit(f"{title} <b>#{order_id}</b>\n{who_s}\n⭐ {o['stars']} → @{o['recipient']} · {money(o['amount'])}")
    await safe_send(o["user_id"], f"✅ Оплата заказа <b>#{order_id}</b> получена!\n🚀 Отправляю звёзды…")
    try:
        await fragment.buy_stars(o["recipient"], o["stars"])
    except Exception as e:
        log.exception("Ошибка выдачи заказа %s", order_id)
        await db_finish(order_id, "failed", str(e)[:500])
        tg_emit(f"🚨 <b>Ошибка выдачи #{order_id}</b>\n{who_s}\n<code>{html.escape(str(e))[:400]}</code>")
        await safe_send(
            o["user_id"],
            f"⚠️ Заказ <b>#{order_id}</b> немного задерживается — мы уже занимаемся им.\n"
            f"Звёзды будут выданы вручную. Поддержка: @{SUPPORT_USERNAME}",
        )
        b = InlineKeyboardBuilder()
        b.button(text=f"🔁 Повторить #{order_id}", callback_data=f"retry:{order_id}")
        await notify_admins(
            f"🚨 <b>Ошибка выдачи #{order_id}</b>\n"
            f"⭐ {o['stars']} → @{o['recipient']} (user {o['user_id']})\n\n"
            f"<code>{html.escape(str(e))[:400]}</code>\n\n"
            "⚠️ Перед повтором проверьте историю кошелька: вдруг транзакция уже ушла.",
            b.as_markup(),
        )
        return

    await db_finish(order_id, "delivered")
    tg_emit(f"✅ <b>Выдан заказ #{order_id}</b>\n{who_s}\n⭐ {o['stars']} → @{o['recipient']}")
    await safe_send(
        o["user_id"],
        "🎉 <b>Готово!</b>\n\n"
        f"⭐ <b>{o['stars']}</b> звёзд отправлено на <b>@{o['recipient']}</b>\n"
        f"Заказ #{order_id} выполнен. Спасибо, что выбрали {html.escape(BRAND)}! 💫",
        reply_markup=kb_after_order(),
    )


async def payments_loop() -> None:
    while True:
        try:
            await sync_orders(await db_orders_by_status("pending"))
        except Exception:
            log.exception("payments_loop")
        await asyncio.sleep(POLL_INTERVAL)


# ============================ Админка ============================
@router.message(Command("chatid"), IS_ADMIN)
async def cmd_chatid(m: Message):
    """Отправьте /chatid в группе (или в нужной теме), чтобы узнать LOG_CHAT_ID / LOG_THREAD_ID."""
    text = f"LOG_CHAT_ID=<code>{m.chat.id}</code>"
    if m.is_topic_message and m.message_thread_id:
        text += f"\nLOG_THREAD_ID=<code>{m.message_thread_id}</code>"
    await m.answer(text)


@router.message(Command("balance"), IS_ADMIN)
async def cmd_balance(m: Message):
    try:
        addr, bal = await fragment.wallet_info()
        await m.answer(f"👛 Кошелёк:\n<code>{addr}</code>\n\n💎 Баланс: <b>{bal:.3f} TON</b>")
    except Exception as e:
        await m.answer(f"Ошибка: <code>{html.escape(str(e))}</code>")


@router.message(Command("retry"), IS_ADMIN)
async def cmd_retry(m: Message, command: CommandObject):
    if not command.args or not command.args.strip().isdigit():
        await m.answer("Использование: /retry &lt;id заказа&gt;")
        return
    spawn(fulfil(int(command.args), "failed"))
    await m.answer("🔁 Повторная выдача запущена.")


@router.callback_query(F.data.startswith("retry:"), IS_ADMIN)
async def cb_retry(c: CallbackQuery):
    spawn(fulfil(int(c.data.split(":")[1]), "failed"))
    await c.answer("🔁 Повторная выдача запущена", show_alert=True)


@router.message(Command("broadcast"), IS_ADMIN)
async def cmd_broadcast(m: Message, command: CommandObject):
    if not command.args:
        await m.answer("Использование: /broadcast &lt;текст&gt;")
        return
    ok = 0
    for uid in await db_all_user_ids():
        try:
            await bot.send_message(uid, command.args)
            ok += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await m.answer(f"📣 Доставлено: {ok}")


# ======================================================================
# 8. АДМИН-ПАНЕЛЬ (/admin)
# ======================================================================
admin_router = Router()
# только админы и только в личке с ботом (панель не должна светиться в группах)
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS), F.chat.type == "private")
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS), F.message.chat.type == "private")

class Adm(StatesGroup):
    order = State()
    user = State()
    price = State()
    broadcast = State()


def not_cmd(m: Message) -> bool:
    """Чтобы команды (/start, /admin ...) не воспринимались как ввод в режиме ожидания."""
    return not (m.text or "").startswith("/")


# ============================ Хелперы ============================
ST = {
    "pending": "⏳ Ждёт оплаты",
    "delivering": "🚚 Выдаётся",
    "delivered": "✅ Выдан",
    "failed": "🚨 Ошибка выдачи",
    "expired": "⌛ Истёк",
}
ST_ICON = {"pending": "⏳", "delivering": "🚚", "delivered": "✅", "failed": "🚨", "expired": "⌛"}
PAGE = 8


def btn(text: str, data: str | None = None, url: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, url=url)


def mk(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


def back(to: str = "adm:home", text: str = "⬅️ Назад") -> list:
    return [btn(text, to)]


def fmt_ts(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M") if ts else "—"


async def ashow(msg: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await msg.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


async def notify_user(uid: int, text: str) -> None:
    try:
        await bot.send_message(uid, text)
    except Exception as e:
        log.warning("Не удалось написать пользователю %s: %s", uid, e)


# ============================ Главная ============================
async def panel_text() -> str:
    s = await db_global_stats()
    mode = "🔴 технические работы" if ACCESS["maintenance"] else "🟢 работает"
    if DEMO_MODE:
        mode += " · 🧪 демо-режим"
    warn = f"\n\n🚨 <b>Есть заказы с ошибкой выдачи: {s['failed']}</b>" if s["failed"] else ""
    return (
        f"<b>🛠 Админ-панель</b> · {html.escape(BRAND)}\n\n"
        f"Режим: {mode}\n"
        f"💰 Курс: <b>{money(RATE)}</b> за ⭐\n\n"
        f"👥 Пользователей: <b>{s['users']}</b>\n"
        f"✅ Выдано: <b>{s['orders']}</b> заказов · ⭐ {s['stars']} · {money(s['revenue'])}\n"
        f"⏳ Ждут оплаты: {s['pending']} · 🚚 Выдаются: {s['delivering']} · 🚨 Ошибки: {s['failed']}"
        f"{warn}"
    )


def kb_panel() -> InlineKeyboardMarkup:
    m = ACCESS["maintenance"]
    return mk(
        [btn("📊 Статистика", "adm:stats:today"), btn("📦 Заказы", "adm:orders")],
        [btn("👥 Пользователи", "adm:users"), btn("📣 Рассылка", "adm:bc")],
        [btn("💰 Курс", "adm:price"), btn("👛 Кошелёк", "adm:wallet")],
        [btn("🟢 Выключить тех. режим" if m else "🛠 Включить тех. режим", "adm:maint")],
        [btn("✖️ Закрыть", "adm:close")],
    )


@admin_router.message(Command("admin"))
async def adm_cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(await panel_text(), reply_markup=kb_panel())


@admin_router.callback_query(F.data == "adm:home")
async def adm_cb_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await ashow(c.message, await panel_text(), kb_panel())
    await c.answer()


@admin_router.callback_query(F.data == "adm:close")
async def adm_cb_close(c: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await c.message.delete()
    except TelegramBadRequest:
        pass
    await c.answer()


@admin_router.callback_query(F.data == "adm:noop")
async def adm_cb_noop(c: CallbackQuery):
    await c.answer()


@admin_router.callback_query(F.data == "adm:maint")
async def adm_cb_maint(c: CallbackQuery):
    new = not ACCESS["maintenance"]
    await set_maintenance(new)
    tg_emit(f"🛠 <b>Тех. режим {'ВКЛЮЧЁН' if new else 'выключен'}</b> · админ <code>{c.from_user.id}</code>")
    await ashow(c.message, await panel_text(), kb_panel())
    await c.answer("Бот закрыт для пользователей" if new else "Бот снова доступен")


# ============================ Статистика ============================
PERIODS = {"today": "Сегодня", "7d": "7 дн.", "30d": "30 дн.", "all": "Всё"}


def since_ts(period: str) -> int:
    now = int(time.time())
    if period == "today":
        return int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    if period == "7d":
        return now - 7 * 86400
    if period == "30d":
        return now - 30 * 86400
    return 0


@admin_router.callback_query(F.data.startswith("adm:stats:"))
async def adm_cb_stats(c: CallbackQuery):
    period = c.data.split(":")[2]
    if period not in PERIODS:
        period = "today"
    s = await db_stats_since(since_ts(period))
    g = await db_global_stats()
    avg = (s["revenue"] / s["orders"]) if s["orders"] else 0
    text = (
        f"<b>📊 Статистика · {PERIODS[period]}</b>\n\n"
        f"🆕 Новых пользователей: <b>{s['new_users']}</b> (всего {g['users']})\n"
        f"✅ Выдано заказов: <b>{s['orders']}</b>\n"
        f"⭐ Продано звёзд: <b>{s['stars']}</b>\n"
        f"💵 Выручка: <b>{money(s['revenue'])}</b>\n"
        f"🧾 Средний чек: {money(round(avg, 2))}\n\n"
        f"Сейчас: ⏳ {g['pending']} · 🚚 {g['delivering']} · 🚨 {g['failed']}"
    )
    row = [btn(("• " if p == period else "") + label, f"adm:stats:{p}") for p, label in PERIODS.items()]
    await ashow(c.message, text, mk(row, back()))
    await c.answer()


# ============================ Заказы ============================
FILTERS = [
    ("pending", "⏳ Ждут оплаты"),
    ("delivering", "🚚 Выдаются"),
    ("failed", "🚨 Ошибки"),
    ("delivered", "✅ Выданные"),
    ("expired", "⌛ Истёкшие"),
]


@admin_router.callback_query(F.data == "adm:orders")
async def adm_cb_orders(c: CallbackQuery):
    cnt = await db_count_by_status()
    rows = [[btn(f"{label} · {cnt.get(st, 0)}", f"adm:ol:{st}:0")] for st, label in FILTERS]
    rows.append([btn(f"📋 Все · {sum(cnt.values())}", "adm:ol:all:0")])
    rows.append([btn("🔎 Найти по номеру", "adm:osearch")])
    rows.append(back())
    await ashow(c.message, "<b>📦 Заказы</b>\n\nВыберите раздел:", mk(*rows))
    await c.answer()


async def show_list(msg: Message, st: str, page: int) -> None:
    status = None if st == "all" else st
    total = await db_count_orders(status)
    pages = max(1, -(-total // PAGE))
    page = min(max(page, 0), pages - 1)
    orders = await db_orders_page(status, PAGE, page * PAGE)
    title = dict(FILTERS).get(st, "📋 Все")
    rows = [
        [btn(f"{ST_ICON.get(o['status'], '•')} #{o['id']} · ⭐{o['stars']} · @{o['recipient']}", f"adm:o:{o['id']}")]
        for o in orders
    ]
    nav = []
    if page > 0:
        nav.append(btn("◀️", f"adm:ol:{st}:{page - 1}"))
    nav.append(btn(f"{page + 1}/{pages}", "adm:noop"))
    if page < pages - 1:
        nav.append(btn("▶️", f"adm:ol:{st}:{page + 1}"))
    rows.append(nav)
    rows.append(back("adm:orders"))
    text = f"<b>{title}</b> · всего {total}" + ("" if orders else "\n\nПусто.")
    await ashow(msg, text, mk(*rows))


@admin_router.callback_query(F.data.startswith("adm:ol:"))
async def adm_cb_order_list(c: CallbackQuery, state: FSMContext):
    _, _, st, page = c.data.split(":")
    await state.update_data(ol_st=st, ol_page=int(page))
    await show_list(c.message, st, int(page))
    await c.answer()


@admin_router.callback_query(F.data == "adm:olast")
async def adm_cb_order_list_last(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await show_list(c.message, d.get("ol_st", "all"), d.get("ol_page", 0))
    await c.answer()


async def order_card(oid: int):
    o = await db_get_order(oid)
    if not o:
        return "Заказ не найден.", mk(back("adm:orders"))
    lines = [
        f"<b>🧾 Заказ #{o['id']}</b>",
        f"Статус: {ST.get(o['status'], o['status'])}",
        "",
        await who_db(o["user_id"]),
        f"⭐ {o['stars']} → <b>@{html.escape(o['recipient'])}</b>",
        f"💰 {money(o['amount'])}",
        f"🕐 Создан {fmt_ts(o['created_at'])} · обновлён {fmt_ts(o['updated_at'])}",
    ]
    if o["invoice_id"]:
        lines.append(f"🧷 Счёт CryptoBot: <code>{o['invoice_id']}</code>")
    if o["error"]:
        lines.append(f"\n⚠️ <code>{html.escape(o['error'][:400])}</code>")
    if o["status"] == "failed":
        lines.append("\n<i>Перед повтором проверьте историю кошелька: вдруг транзакция уже ушла.</i>")
    rows = []
    if o["status"] == "failed":
        rows.append([btn("🔁 Повторить выдачу", f"adm:retry:{oid}")])
    if o["status"] in ("failed", "delivering"):
        rows.append([btn("✅ Выдан вручную", f"adm:done:{oid}")])
    if o["status"] == "delivering":
        rows.append([btn("↩️ Вернуть в ошибки", f"adm:unstick:{oid}")])
    rows.append([btn("💬 Написать", url=f"tg://user?id={o['user_id']}")])
    rows.append(back("adm:olast", "⬅️ К списку"))
    return "\n".join(lines), mk(*rows)


@admin_router.callback_query(F.data.regexp(r"^adm:o:\d+$"))
async def adm_cb_order(c: CallbackQuery):
    text, markup = await order_card(int(c.data.split(":")[2]))
    await ashow(c.message, text, markup)
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:retry:"))
async def adm_cb_retry(c: CallbackQuery):
    oid = int(c.data.split(":")[2])
    o = await db_get_order(oid)
    if not o or o["status"] != "failed":
        await c.answer("Повтор доступен только для заказов с ошибкой", show_alert=True)
        return
    spawn(fulfil(oid, "failed"))
    await c.answer("🔁 Повторная выдача запущена", show_alert=True)
    await asyncio.sleep(1.5)
    text, markup = await order_card(oid)
    await ashow(c.message, text, markup)


@admin_router.callback_query(F.data.startswith("adm:done:"))
async def adm_cb_done(c: CallbackQuery):
    oid = int(c.data.split(":")[2])
    o = await db_get_order(oid)
    if not o or o["status"] not in ("failed", "delivering"):
        await c.answer("Недоступно для этого статуса", show_alert=True)
        return
    await db_finish(oid, "delivered", "выдано вручную админом")
    tg_emit(f"✋ <b>Заказ #{oid} выдан вручную</b> · админ <code>{c.from_user.id}</code>")
    await notify_user(
        o["user_id"],
        f"🎉 <b>Заказ #{oid} выполнен!</b>\n\n⭐ <b>{o['stars']}</b> звёзд отправлено на <b>@{o['recipient']}</b>.",
    )
    text, markup = await order_card(oid)
    await ashow(c.message, text, markup)
    await c.answer("Помечен как выданный, пользователь уведомлён", show_alert=True)


@admin_router.callback_query(F.data.startswith("adm:unstick:"))
async def adm_cb_unstick(c: CallbackQuery):
    oid = int(c.data.split(":")[2])
    if not await db_claim(oid, "delivering", "failed"):
        await c.answer("Статус уже изменился", show_alert=True)
        return
    text, markup = await order_card(oid)
    await ashow(c.message, text, markup)
    await c.answer("Заказ возвращён в «Ошибки» — можно повторить выдачу")


@admin_router.callback_query(F.data == "adm:osearch")
async def adm_cb_order_search(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.order)
    await ashow(c.message, "🔎 Отправьте номер заказа, например <code>12</code>:", mk(back("adm:orders")))
    await c.answer()


@admin_router.message(Adm.order, not_cmd)
async def adm_msg_order_search(m: Message, state: FSMContext):
    t = (m.text or "").strip().lstrip("#")
    if not t.isdigit():
        await m.answer("⚠️ Введите номер заказа цифрами.")
        return
    if not await db_get_order(int(t)):
        await m.answer("Заказ с таким номером не найден.")
        return
    await state.set_state(None)
    text, markup = await order_card(int(t))
    await m.answer(text, reply_markup=markup)


# ============================ Пользователи ============================
@admin_router.callback_query(F.data == "adm:users")
async def adm_cb_users(c: CallbackQuery):
    g = await db_global_stats()
    banned = await db_banned_ids()
    text = f"<b>👥 Пользователи</b>\n\nВсего: <b>{g['users']}</b>\nЗаблокировано: <b>{len(banned)}</b>"
    await ashow(
        c.message,
        text,
        mk([btn("🔎 Найти по ID / @username", "adm:usearch")], [btn(f"🚫 Баны · {len(banned)}", "adm:banlist")], back()),
    )
    await c.answer()


@admin_router.callback_query(F.data == "adm:usearch")
async def adm_cb_user_search(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.user)
    await ashow(c.message, "🔎 Отправьте <b>ID</b> или <b>@username</b> пользователя:", mk(back("adm:users")))
    await c.answer()


async def user_card(uid: int):
    u = await db_get_user(uid)
    if not u:
        return "Пользователь не найден.", mk(back("adm:users"))
    s = await db_user_summary(uid)
    is_banned = bool(u["banned"])
    text = (
        f"<b>👤 Пользователь</b>\n\n{who_raw(uid, u['first_name'], u['username'])}\n"
        f"📅 Первый запуск: {fmt_ts(u['created_at'])}\n"
        f"📦 Заказов: <b>{s['total']}</b> (выдано {s['done']})\n"
        f"⭐ Куплено: <b>{s['stars']}</b> · 💵 {money(s['spent'])}\n"
        f"Статус: {'🚫 заблокирован' if is_banned else '🟢 активен'}"
    )
    rows = []
    if uid not in ADMIN_IDS:
        rows.append([btn("✅ Разблокировать", f"adm:unban:{uid}") if is_banned else btn("🚫 Заблокировать", f"adm:ban:{uid}")])
    rows.append([btn("💬 Написать", url=f"tg://user?id={uid}")])
    rows.append(back("adm:users"))
    return text, mk(*rows)


@admin_router.message(Adm.user, not_cmd)
async def adm_msg_user_search(m: Message, state: FSMContext):
    u = await db_find_user(m.text or "")
    if not u:
        await m.answer("Не найден. Бот знает только тех, кто запускал его через /start.")
        return
    await state.set_state(None)
    text, markup = await user_card(u["id"])
    await m.answer(text, reply_markup=markup)


@admin_router.callback_query(F.data.regexp(r"^adm:(ban|unban):\d+$"))
async def adm_cb_ban(c: CallbackQuery):
    _, action, uid = c.data.split(":")
    uid = int(uid)
    if uid in ADMIN_IDS:
        await c.answer("Администратора заблокировать нельзя", show_alert=True)
        return
    await set_ban(uid, action == "ban")
    tg_emit(f"{'🚫 Блокировка' if action == 'ban' else '✅ Разблокировка'}: {await who_db(uid)}")
    text, markup = await user_card(uid)
    await ashow(c.message, text, markup)
    await c.answer("Готово")


@admin_router.callback_query(F.data == "adm:banlist")
async def adm_cb_banlist(c: CallbackQuery):
    rows_db = await db_banned_users(20)
    if not rows_db:
        await ashow(c.message, "<b>🚫 Баны</b>\n\nСписок пуст.", mk(back("adm:users")))
    else:
        rows = [
            [btn(f"👤 {r['first_name'] or r['id']} · {r['id']}", f"adm:u:{r['id']}")] for r in rows_db
        ]
        rows.append(back("adm:users"))
        await ashow(c.message, "<b>🚫 Заблокированные</b> (до 20):", mk(*rows))
    await c.answer()


@admin_router.callback_query(F.data.regexp(r"^adm:u:\d+$"))
async def adm_cb_user(c: CallbackQuery):
    text, markup = await user_card(int(c.data.split(":")[2]))
    await ashow(c.message, text, markup)
    await c.answer()


# ============================ Курс ============================
@admin_router.callback_query(F.data == "adm:price")
async def adm_cb_price(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.price)
    text = (
        "<b>💰 Курс звезды</b>\n\n"
        f"Сейчас: <b>{money(RATE)}</b> за 1 ⭐\n\n"
        "Отправьте новую цену в рублях, например <code>1.5</code>.\n"
        "<i>Применится сразу ко всем новым заказам. Уже выставленные счета не меняются.</i>"
    )
    await ashow(c.message, text, mk(back()))
    await c.answer()


@admin_router.message(Adm.price, not_cmd)
async def adm_msg_price(m: Message, state: FSMContext):
    mt = re.search(r"\d+(?:[.,]\d+)?", (m.text or "").replace(" ", ""))
    try:
        value = Decimal(mt.group().replace(",", ".")) if mt else None
    except InvalidOperation:
        value = None
    if value is None or not Decimal("0.01") <= value <= Decimal("1000"):
        await m.answer("⚠️ Введите цену в рублях от 0.01 до 1000, например <code>1.5</code>")
        return
    old = RATE
    await db_set_setting("price_per_star", value)
    apply_rate(float(value))
    await state.clear()
    tg_emit(f"💰 <b>Курс изменён</b>: {money(old)} → {money(value)} · админ <code>{m.from_user.id}</code>")
    await m.answer(f"✅ Курс обновлён: <b>{money(value)}</b> за звезду.")
    await m.answer(await panel_text(), reply_markup=kb_panel())


# ============================ Кошелёк ============================
@admin_router.callback_query(F.data == "adm:wallet")
async def adm_cb_wallet(c: CallbackQuery):
    await c.answer()
    if DEMO_MODE:
        await ashow(c.message, "<b>👛 Кошелёк</b>\n\n🧪 Демо-режим: кошелёк и Fragment не подключены.", mk(back()))
        return
    await ashow(c.message, "⏳ Загружаю данные кошелька…")
    try:
        addr, bal = await fragment.wallet_info()
        warn = "\n\n⚠️ <b>Баланс низкий</b> — пополните кошелёк, иначе выдача остановится." if bal < 5 else ""
        text = f"<b>👛 Кошелёк</b>\n\n<code>{addr}</code>\n\n💎 Баланс: <b>{bal:.3f} TON</b>{warn}"
    except Exception as e:
        text = f"<b>👛 Кошелёк</b>\n\n❌ Ошибка: <code>{html.escape(str(e))[:300]}</code>"
    await ashow(c.message, text, mk([btn("🔄 Обновить", "adm:wallet"), btn("🩺 Проверить Fragment", "adm:fcheck")], back()))


@admin_router.callback_query(F.data == "adm:fcheck")
async def adm_cb_fragment_check(c: CallbackQuery):
    await c.answer("Проверяю…")
    if DEMO_MODE:
        await ashow(c.message, "<b>🩺 Проверка Fragment</b>\n\n🧪 Демо-режим: проверка отключена.", mk(back("adm:wallet")))
        return
    try:
        await fragment.search_recipient("durov")
        res = "✅ Fragment отвечает, cookies рабочие."
    except RecipientNotFound:
        res = "⚠️ Fragment ответил, но тестовый поиск ничего не нашёл. Проверьте cookies вручную."
    except Exception as e:
        res = f"❌ Ошибка: <code>{html.escape(str(e))[:300]}</code>\nВозможно, cookies устарели."
    await ashow(c.message, f"<b>🩺 Проверка Fragment</b>\n\n{res}", mk([btn("🔄 Ещё раз", "adm:fcheck")], back("adm:wallet")))


# ============================ Рассылка ============================
@admin_router.callback_query(F.data == "adm:bc")
async def adm_cb_broadcast(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.broadcast)
    g = await db_global_stats()
    text = (
        "<b>📣 Рассылка</b>\n\n"
        f"Получателей: <b>{len(await db_all_user_ids())}</b> из {g['users']} (без заблокированных)\n\n"
        "Отправьте сообщение для рассылки — текст, фото, видео, с форматированием. "
        "Я покажу предпросмотр и спрошу подтверждение."
    )
    await ashow(c.message, text, mk(back()))
    await c.answer()


@admin_router.message(Adm.broadcast, not_cmd)
async def adm_msg_broadcast(m: Message, state: FSMContext):
    await state.update_data(bc_chat=m.chat.id, bc_msg=m.message_id)
    await state.set_state(None)
    await m.answer("👆 <b>Так будет выглядеть рассылка.</b>")
    try:
        await m.copy_to(m.chat.id)
    except Exception as e:
        await m.answer(f"❌ Это сообщение нельзя разослать: <code>{html.escape(str(e))[:200]}</code>")
        return
    n = len(await db_all_user_ids())
    await m.answer(
        f"Отправить <b>{n}</b> пользователям?",
        reply_markup=mk([btn("🚀 Отправить", "adm:bcgo"), btn("❌ Отмена", "adm:home")]),
    )


async def run_broadcast(admin_chat: int, src_chat: int, src_msg: int, users: list[int]) -> None:
    ok = fail = 0
    for uid in users:
        for attempt in range(2):
            try:
                await bot.copy_message(chat_id=uid, from_chat_id=src_chat, message_id=src_msg)
                ok += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except Exception:
                fail += 1  # бот заблокирован пользователем, аккаунт удалён и т. п.
                break
        else:
            fail += 1
        await asyncio.sleep(0.05)  # ~20 сообщений/сек, в пределах лимита Telegram
    tg_emit(f"📣 <b>Рассылка завершена</b>: доставлено {ok}, не доставлено {fail}")
    await bot.send_message(
        admin_chat, f"📣 <b>Рассылка завершена</b>\n\n✅ Доставлено: <b>{ok}</b>\n❌ Не доставлено: <b>{fail}</b>"
    )


@admin_router.callback_query(F.data == "adm:bcgo")
async def adm_cb_broadcast_go(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    if not d.get("bc_msg"):
        await c.answer("Сообщение не найдено, начните заново", show_alert=True)
        return
    users = await db_all_user_ids()
    spawn(run_broadcast(c.message.chat.id, d["bc_chat"], d["bc_msg"], users))
    tg_emit(f"📣 <b>Рассылка запущена</b> · {len(users)} получателей · админ <code>{c.from_user.id}</code>")
    await ashow(c.message, f"🚀 Рассылка запущена: <b>{len(users)}</b> получателей.\nЯ напишу, когда закончу.")
    await c.answer()


# ======================================================================
# 9. ЗАПУСК
# ======================================================================
# ============================ Запуск ============================
async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await db_init()
    saved_rate = await db_get_setting("price_per_star")
    if saved_rate:
        apply_rate(float(saved_rate))
    await access_load()

    stuck = await db_orders_by_status("delivering")
    if stuck:
        ids = ", ".join(f"#{o['id']}" for o in stuck)
        await notify_admins(
            f"⚠️ После перезапуска есть заказы в статусе «выдаётся»: {ids}\n"
            "Проверьте историю кошелька и при необходимости выдайте вручную."
        )

    if DEMO_MODE:
        log.warning("🧪 ДЕМО-РЕЖИМ: оплата и выдача имитируются, реальные деньги не используются")
        tg_emit("🧪 <b>Бот запущен в ДЕМО-режиме</b>")

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)  # раньше основного: админ-события не попадают в логи пользователей
    dp.include_router(router)
    worker = asyncio.create_task(payments_loop())
    log_worker = asyncio.create_task(tg_worker())
    tg_emit("🟢 <b>Бот запущен</b>")
    try:
        await dp.start_polling(bot)
    finally:
        worker.cancel()
        log_worker.cancel()
        await fragment.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
