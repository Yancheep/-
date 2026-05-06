import asyncio
import logging
import re
import sys
import platform
import io
import json
import os
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import Optional
from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
import aiohttp
from bs4 import BeautifulSoup
from pybit.unified_trading import HTTP

# Настройка кодировки для Windows
if platform.system() == 'Windows':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("bot.log", encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

# ════════════════════════════════════════════════════════════
# НАСТРОЙКИ
# ════════════════════════════════════════════════════════════
BOT_TOKEN = "8762703992:AAHfA5Zvf9ImSbV3yYwTyBtXGAlwpLO8qLQ"
PROXY_URL = None
STATS_FILE = "user_stats.json"
FAVORITE_CHANNELS_FILE = "favorite_channels.json"

# ════════════════════════════════════════════════════════════
# ХРАНИЛИЩЕ ДАННЫХ
# ════════════════════════════════════════════════════════════
user_settings: dict = {}
monitor_tasks: dict = {}
user_stats: dict = {}  # Статистика пользователей
favorite_channels: dict = {}  # Избранные каналы
user_notifications: dict = {}  # Настройки уведомлений


def get_user(user_id: int) -> dict:
    return user_settings.get(user_id, {})


def set_user(user_id: int, data: dict):
    user_settings[user_id] = data


def update_user(user_id: int, key: str, value):
    if user_id not in user_settings:
        user_settings[user_id] = {}
    user_settings[user_id][key] = value


# Загрузка и сохранение статистики
def load_stats():
    global user_stats
    try:
        if os.path.exists(STATS_FILE):
            with open(STATS_FILE, 'r', encoding='utf-8') as f:
                user_stats = json.load(f)
    except Exception:
        user_stats = {}


def save_stats():
    try:
        with open(STATS_FILE, 'w', encoding='utf-8') as f:
            json.dump(user_stats, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Ошибка сохранения статистики: {e}")


def update_stats(user_id: int, signal_count: int = 0, order_count: int = 0, profit: float = 0):
    uid = str(user_id)
    if uid not in user_stats:
        user_stats[uid] = {
            "signals_received": 0,
            "orders_opened": 0,
            "total_profit": 0.0,
            "last_signal_time": None,
            "start_date": datetime.now().isoformat()
        }

    if signal_count:
        user_stats[uid]["signals_received"] += signal_count
        user_stats[uid]["last_signal_time"] = datetime.now().isoformat()
    if order_count:
        user_stats[uid]["orders_opened"] += order_count
    if profit:
        user_stats[uid]["total_profit"] += profit

    save_stats()


# Загрузка избранных каналов
def load_favorites():
    global favorite_channels
    try:
        if os.path.exists(FAVORITE_CHANNELS_FILE):
            with open(FAVORITE_CHANNELS_FILE, 'r', encoding='utf-8') as f:
                favorite_channels = json.load(f)
    except Exception:
        favorite_channels = {}


def save_favorites():
    try:
        with open(FAVORITE_CHANNELS_FILE, 'w', encoding='utf-8') as f:
            json.dump(favorite_channels, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Ошибка сохранения избранных каналов: {e}")


# ════════════════════════════════════════════════════════════
# ПАРСЕР СИГНАЛОВ
# ════════════════════════════════════════════════════════════
@dataclass
class Signal:
    symbol: str
    side: str
    entry: float
    take_profit: float
    stop_loss: float
    timestamp: datetime = None

    def __post_init__(self):
        if self.timestamp is None:
            self.timestamp = datetime.now()

    @property
    def risk_reward_ratio(self) -> float:
        """Расчет соотношения риск/прибыль"""
        risk = abs(self.entry - self.stop_loss)
        reward = abs(self.take_profit - self.entry)
        return round(reward / risk, 2) if risk > 0 else 0

    @property
    def potential_profit_percent(self) -> float:
        """Потенциальная прибыль в процентах"""
        return round(abs(self.take_profit - self.entry) / self.entry * 100, 2)


def parse_signal(text: str) -> Optional[Signal]:
    """Парсит сообщение с торговым сигналом"""
    try:
        header = re.search(r'([A-Z]{3,10}USDT)\s*\|.*?(Long|Short)', text, re.IGNORECASE)
        if not header:
            return None
        symbol = header.group(1).upper()
        side = "Buy" if header.group(2).lower() == "long" else "Sell"

        entry_m = re.search(r'(?:Вход|Entry)[:\s]+([0-9]+\.?[0-9]*)', text, re.IGNORECASE)
        tp_m = re.search(r'(?:TP|Take.?Profit)[:\s]+([0-9]+\.?[0-9]*)', text, re.IGNORECASE)
        sl_m = re.search(r'(?:SL|Stop.?Loss)[:\s]+([0-9]+\.?[0-9]*)', text, re.IGNORECASE)

        if not (entry_m and tp_m and sl_m):
            return None

        return Signal(
            symbol=symbol,
            side=side,
            entry=float(entry_m.group(1)),
            take_profit=float(tp_m.group(1)),
            stop_loss=float(sl_m.group(1))
        )
    except Exception as e:
        logger.error(f"[Parser] Ошибка: {e}")
        return None


# ════════════════════════════════════════════════════════════
# МОНИТОРИНГ TELEGRAM-КАНАЛА
# ════════════════════════════════════════════════════════════
async def check_channel_exists(username: str) -> tuple[bool, str]:
    """Проверяет существование публичного канала."""
    username = username.lstrip("@").strip()
    url = f"https://t.me/s/{username}"
    try:
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10),
                                   headers={"User-Agent": "Mozilla/5.0"}) as resp:
                if resp.status != 200:
                    return False, f"Канал не найден (код {resp.status})"
                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")
                title_tag = soup.find("div", class_="tgme_channel_info_header_title")
                if not title_tag:
                    return False, "Канал не найден или является приватным"
                return True, title_tag.get_text(strip=True)
    except asyncio.TimeoutError:
        return False, "Таймаут — канал недоступен"
    except Exception as e:
        return False, str(e)


async def get_channel_info(username: str) -> dict:
    """Получает информацию о канале"""
    username = username.lstrip("@").strip()
    info = {
        "username": username,
        "title": "Неизвестно",
        "subscribers": "Неизвестно",
        "description": ""
    }
    try:
        url = f"https://t.me/s/{username}"
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10),
                                   headers={"User-Agent": "Mozilla/5.0"}) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    soup = BeautifulSoup(html, "html.parser")

                    title_tag = soup.find("div", class_="tgme_channel_info_header_title")
                    if title_tag:
                        info["title"] = title_tag.get_text(strip=True)

                    desc_tag = soup.find("div", class_="tgme_channel_info_description")
                    if desc_tag:
                        info["description"] = desc_tag.get_text(strip=True)[:200]

                    subs_tag = soup.find("div", class_="tgme_channel_info_counters")
                    if subs_tag:
                        info["subscribers"] = subs_tag.get_text(strip=True)
    except Exception:
        pass

    return info


async def get_last_post_id(username: str) -> Optional[str]:
    """Возвращает ID последнего поста в канале."""
    username = username.lstrip("@").strip()
    try:
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(f"https://t.me/s/{username}",
                                   timeout=aiohttp.ClientTimeout(total=10),
                                   headers={"User-Agent": "Mozilla/5.0"}) as resp:
                if resp.status != 200:
                    return None
                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")
                posts = soup.find_all("div", class_="tgme_widget_message")
                return posts[-1].get("data-post") if posts else None
    except Exception:
        return None


async def monitor_channel(username: str, callback, stop_event: asyncio.Event, interval: int = 30):
    """Бесконечный цикл мониторинга канала с обработкой ошибок"""
    username = username.lstrip("@").strip()
    logger.info(f"[Monitor] Запущен мониторинг @{username}")
    last_id = await get_last_post_id(username)
    logger.info(f"[Monitor] Стартовый ID: {last_id}")

    retry_count = 0
    max_retries = 5

    while not stop_event.is_set():
        try:
            await asyncio.sleep(interval)

            connector = aiohttp.TCPConnector(ssl=False)
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(f"https://t.me/s/{username}",
                                       timeout=aiohttp.ClientTimeout(total=15),
                                       headers={"User-Agent": "Mozilla/5.0"}) as resp:
                    if resp.status != 200:
                        logger.warning(f"[Monitor] Статус {resp.status} для @{username}")
                        retry_count += 1
                        if retry_count >= max_retries:
                            logger.error(f"[Monitor] Превышено количество попыток для @{username}")
                            break
                        await asyncio.sleep(interval * 2)
                        continue

                    retry_count = 0
                    html = await resp.text()

            soup = BeautifulSoup(html, "html.parser")
            posts = soup.find_all("div", class_="tgme_widget_message")

            if not posts:
                continue

            new_posts = []
            for post in reversed(posts):
                pid = post.get("data-post", "")
                if pid == last_id:
                    break
                new_posts.insert(0, post)

            if not new_posts:
                continue

            last_id = posts[-1].get("data-post", last_id)

            for post in new_posts:
                if stop_event.is_set():
                    break

                text_block = post.find("div", class_="tgme_widget_message_text")
                if not text_block:
                    continue

                text = text_block.get_text(separator="\n", strip=True)
                signal = parse_signal(text)
                if signal:
                    logger.info(f"[Monitor] Найден сигнал: {signal}")
                    try:
                        await callback(signal)
                    except Exception as e:
                        logger.error(f"[Monitor] Ошибка в callback: {e}")

        except asyncio.CancelledError:
            logger.info(f"[Monitor] Задача отменена для @{username}")
            break
        except Exception as e:
            logger.error(f"[Monitor] Ошибка в цикле: {e}")
            retry_count += 1
            if retry_count >= max_retries:
                logger.error(f"[Monitor] Превышено количество попыток для @{username}")
                break
            await asyncio.sleep(interval * 2)

    logger.info(f"[Monitor] Остановлен @{username}")


# ════════════════════════════════════════════════════════════
# ТОРГОВЛЯ НА BYBIT
# ════════════════════════════════════════════════════════════
def _bybit_client(api_key: str, api_secret: str) -> HTTP:
    return HTTP(testnet=False, api_key=api_key, api_secret=api_secret)


def test_connection(api_key: str, api_secret: str) -> tuple[bool, str]:
    """Проверяет подключение и возвращает баланс USDT."""
    try:
        client = _bybit_client(api_key, api_secret)
        result = client.get_wallet_balance(accountType="UNIFIED")
        if result["retCode"] != 0:
            return False, result.get("retMsg", "Неизвестная ошибка")
        coins = result["result"]["list"][0]["coin"]
        balance = next((float(c["walletBalance"]) for c in coins if c["coin"] == "USDT"), 0.0)
        return True, f"Баланс USDT: {balance:.2f}"
    except Exception as e:
        return False, str(e)


def get_account_info(api_key: str, api_secret: str) -> dict:
    """Получает расширенную информацию об аккаунте"""
    info = {
        "balance": 0.0,
        "unrealized_pnl": 0.0,
        "positions": 0,
        "connected": False
    }
    try:
        client = _bybit_client(api_key, api_secret)
        result = client.get_wallet_balance(accountType="UNIFIED")
        if result["retCode"] == 0:
            coins = result["result"]["list"][0]["coin"]
            info["balance"] = next((float(c["walletBalance"]) for c in coins if c["coin"] == "USDT"), 0.0)
            info["unrealized_pnl"] = next((float(c.get("unrealisedPnl", 0)) for c in coins if c["coin"] == "USDT"), 0.0)
            info["connected"] = True

        # Получаем открытые позиции
        positions = client.get_positions(category="linear", settleCoin="USDT")
        if positions["retCode"] == 0:
            info["positions"] = len([p for p in positions["result"]["list"] if float(p.get("size", 0)) > 0])
    except Exception as e:
        logger.error(f"Ошибка получения информации об аккаунте: {e}")

    return info


def _round_step(value: float, step: float) -> float:
    decimals = len(str(step).rstrip("0").split(".")[-1]) if "." in str(step) else 0
    return round(round(value / step) * step, decimals)


def place_order(api_key: str, api_secret: str, signal: Signal,
                risk_type: str, risk_value: float, leverage: int,
                stop_type: str, stop_value: Optional[float]) -> tuple[bool, str]:
    """Открывает лимитный ордер с TP и SL на Bybit."""
    try:
        client = _bybit_client(api_key, api_secret)

        result = client.get_wallet_balance(accountType="UNIFIED")
        coins = result["result"]["list"][0]["coin"]
        balance = next((float(c["walletBalance"]) for c in coins if c["coin"] == "USDT"), 0.0)
        if balance <= 0:
            return False, "❌ Баланс USDT = 0. Пополни субаккаунт."

        info = client.get_instruments_info(category="linear", symbol=signal.symbol)
        if not info["result"]["list"]:
            return False, f"❌ Инструмент {signal.symbol} не найден на Bybit"

        lot = info["result"]["list"][0]["lotSizeFilter"]
        tick = info["result"]["list"][0]["priceFilter"]
        min_qty = float(lot["minOrderQty"])
        qty_step = float(lot["qtyStep"])
        price_tick = float(tick["tickSize"])

        sl = signal.stop_loss
        if stop_type == "fixed" and stop_value:
            pct = stop_value / 100
            sl = signal.entry * (1 - pct) if signal.side == "Buy" else signal.entry * (1 + pct)

        risk_usdt = risk_value if risk_type == "usdt" else balance * (risk_value / 100)
        stop_pct = abs(signal.entry - sl) / signal.entry
        if stop_pct == 0:
            return False, "❌ Стоп-лосс совпадает с ценой входа"

        qty = _round_step(risk_usdt / (signal.entry * stop_pct), qty_step)
        if qty < min_qty:
            return False, (f"❌ Размер ордера {qty} меньше минимального {min_qty}.\n"
                           f"Увеличь риск или пополни депозит.")

        entry_price = _round_step(signal.entry, price_tick)
        tp_price = _round_step(signal.take_profit, price_tick)
        sl_price = _round_step(sl, price_tick)

        client.set_leverage(category="linear", symbol=signal.symbol,
                            buyLeverage=str(leverage), sellLeverage=str(leverage))

        result = client.place_order(
            category="linear",
            symbol=signal.symbol,
            side=signal.side,
            orderType="Limit",
            qty=str(qty),
            price=str(entry_price),
            takeProfit=str(tp_price),
            stopLoss=str(sl_price),
            timeInForce="GTC",
            tpslMode="Full",
            reduceOnly=False
        )

        if result["retCode"] == 0:
            oid = result["result"]["orderId"]
            dir_emoji = "📈 ЛОНГ" if signal.side == "Buy" else "📉 ШОРТ"
            potential_profit = abs(tp_price - entry_price) * qty

            return True, (
                f"<b>✅ ОРДЕР ОТКРЫТ!</b>\n"
                f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
                f"🆔 <b>ID:</b> <code>{oid}</code>\n"
                f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
                f"💎 <b>Символ:</b> {signal.symbol}\n"
                f"🎯 <b>Направление:</b> {dir_emoji}\n"
                f"📊 <b>Вход:</b> {entry_price}\n"
                f"✅ <b>Тейк-профит:</b> {tp_price}\n"
                f"🛑 <b>Стоп-лосс:</b> {sl_price}\n"
                f"📦 <b>Количество:</b> {qty}\n"
                f"⚡ <b>Плечо:</b> x{leverage}\n"
                f"💰 <b>Риск:</b> {risk_usdt:.2f} USDT\n"
                f"💵 <b>Потенц. прибыль:</b> {potential_profit:.2f} USDT\n"
                f"📈 <b>Risk/Reward:</b> 1:{signal.risk_reward_ratio}"
            )
        else:
            return False, f"❌ Ошибка Bybit: {result.get('retMsg', 'Неизвестно')}"
    except Exception as e:
        return False, f"❌ Ошибка при открытии ордера: {str(e)}"


# ════════════════════════════════════════════════════════════
# FSM СОСТОЯНИЯ ДИАЛОГА
# ════════════════════════════════════════════════════════════
class Setup(StatesGroup):
    channel = State()
    api_key = State()
    api_secret = State()
    risk_type = State()
    risk_value = State()
    leverage = State()
    stop_type = State()
    stop_fixed = State()


# ════════════════════════════════════════════════════════════
# КРАСИВЫЕ КЛАВИАТУРЫ
# ════════════════════════════════════════════════════════════

def kb_navigation(back_callback: str = None, menu_callback: str = "goto_menu"):
    """Универсальная навигационная клавиатура"""
    b = InlineKeyboardBuilder()
    if back_callback:
        b.button(text="◀️ Назад", callback_data=back_callback)
    b.button(text="🏠 Главное меню", callback_data=menu_callback)
    if back_callback:
        b.adjust(2)
    else:
        b.adjust(1)
    return b.as_markup()


def kb_risk():
    """Клавиатура выбора типа риска"""
    b = InlineKeyboardBuilder()
    b.button(text="💵 Фиксированная сумма (USDT)", callback_data="risk_usdt")
    b.button(text="📊 Процент от депозита", callback_data="risk_percent")
    b.button(text="◀️ Назад", callback_data="back_to_api_secret")
    b.button(text="🏠 Главное меню", callback_data="goto_menu")
    b.adjust(1, 2)
    return b.as_markup()


def kb_stop():
    """Клавиатура выбора типа стоп-лосса"""
    b = InlineKeyboardBuilder()
    b.button(text="📈 По сигналу из канала", callback_data="stop_signal")
    b.button(text="🔒 Фиксированный процент", callback_data="stop_fixed")
    b.button(text="◀️ Назад", callback_data="back_to_leverage")
    b.button(text="🏠 Главное меню", callback_data="goto_menu")
    b.adjust(1, 2)
    return b.as_markup()


def kb_manage():
    """Клавиатура управления мониторингом"""
    b = InlineKeyboardBuilder()
    b.button(text="📊 Статистика", callback_data="show_stats")
    b.button(text="🛑 Остановить мониторинг", callback_data="stop_monitor")
    b.button(text="🔄 Перенастроить", callback_data="restart")
    b.button(text="🏠 Главное меню", callback_data="goto_menu")
    b.adjust(1, 2, 1)
    return b.as_markup()


def kb_menu():
    """Клавиатура главного меню с иконками"""
    b = InlineKeyboardBuilder()
    b.button(text="🔑 Подключить Bybit аккаунт", callback_data="menu_connect_account")
    b.button(text="📢 Подключить канал", callback_data="menu_connect_channel")
    b.button(text="⭐ Избранные каналы", callback_data="menu_favorites")
    b.button(text="▶️ Запустить мониторинг", callback_data="menu_start_monitor")
    b.button(text="📊 Статистика торговли", callback_data="show_stats")
    b.button(text="ℹ️ Информация об аккаунте", callback_data="account_info")
    b.button(text="🔔 Настройки уведомлений", callback_data="notification_settings")
    b.button(text="🗑 Удалить все данные", callback_data="menu_delete_connections")
    b.adjust(1)
    return b.as_markup()


def kb_notification_settings():
    """Клавиатура настроек уведомлений"""
    b = InlineKeyboardBuilder()
    b.button(text="🔔 Сигналы: ВКЛ" if user_notifications.get("signals", True) else "🔕 Сигналы: ВЫКЛ",
             callback_data="toggle_signals")
    b.button(text="📊 Ордера: ВКЛ" if user_notifications.get("orders", True) else "📊 Ордера: ВЫКЛ",
             callback_data="toggle_orders")
    b.button(text="📈 P&L: ВКЛ" if user_notifications.get("pnl", False) else "📈 P&L: ВЫКЛ",
             callback_data="toggle_pnl")
    b.button(text="🏠 Главное меню", callback_data="goto_menu")
    b.adjust(2, 1)
    return b.as_markup()


def kb_confirm_delete():
    """Клавиатура подтверждения удаления"""
    b = InlineKeyboardBuilder()
    b.button(text="✅ Да, удалить всё", callback_data="confirm_delete")
    b.button(text="❌ Нет, отменить", callback_data="cancel_delete")
    b.adjust(2)
    return b.as_markup()


def kb_favorites():
    """Клавиатура избранных каналов"""
    b = InlineKeyboardBuilder()
    b.button(text="⭐ Добавить текущий канал", callback_data="add_favorite")
    b.button(text="📋 Показать избранные", callback_data="show_favorites")
    b.button(text="🗑 Очистить избранные", callback_data="clear_favorites")
    b.button(text="🏠 Главное меню", callback_data="goto_menu")
    b.adjust(1)
    return b.as_markup()


# ════════════════════════════════════════════════════════════
# ИНИЦИАЛИЗАЦИЯ РОУТЕРА
# ════════════════════════════════════════════════════════════
router = Router()


# ════════════════════════════════════════════════════════════
# ОБРАБОТЧИК НАВИГАЦИИ
# ════════════════════════════════════════════════════════════

@router.callback_query(F.data == "goto_menu")
async def goto_menu(callback: CallbackQuery, state: FSMContext):
    """Универсальный обработчик для возврата в меню"""
    uid = callback.from_user.id

    current_state = await state.get_state()
    if current_state:
        data = await state.get_data()
        if data:
            if "channel_username" in data:
                update_user(uid, "channel_username", data["channel_username"])
            if "api_key" in data:
                update_user(uid, "api_key", data["api_key"])
            if "api_secret" in data:
                update_user(uid, "api_secret", data["api_secret"])
            if "risk_type" in data:
                update_user(uid, "risk_type", data["risk_type"])
            if "risk_value" in data:
                update_user(uid, "risk_value", data["risk_value"])
            if "leverage" in data:
                update_user(uid, "leverage", data["leverage"])
            if "stop_type" in data:
                update_user(uid, "stop_type", data["stop_type"])
            if "stop_value" in data:
                update_user(uid, "stop_value", data["stop_value"])

    await state.clear()
    await show_menu(callback.message, uid)


async def show_menu(message: Message, user_id: int, edit: bool = True):
    """Показывает красивое главное меню"""
    user = get_user(user_id)

    account_status = "✅ Подключен" if user and user.get("api_key") else "❌ Не подключен"
    channel_status = "✅ Подключен" if user and user.get("channel_username") else "❌ Не подключен"
    monitor_status = "🟢 Активен" if user_id in monitor_tasks else "🔴 Остановлен"

    # Получаем статистику
    stats = user_stats.get(str(user_id), {})
    total_signals = stats.get("signals_received", 0)
    total_orders = stats.get("orders_opened", 0)

    text = (
        f"<b>╔══════════════════════╗</b>\n"
        f"<b>║    📋 ГЛАВНОЕ МЕНЮ    ║</b>\n"
        f"<b>╚══════════════════════╝</b>\n\n"
        f"<b>🔑 Аккаунт Bybit:</b> {account_status}\n"
        f"<b>📢 Канал:</b> {channel_status}\n"
        f"<b>📡 Мониторинг:</b> {monitor_status}\n"
        f"<code>─────────────────────</code>\n"
        f"<b>📊 Статистика:</b>\n"
        f"  🔔 Сигналов: {total_signals}\n"
        f"  📝 Ордеров: {total_orders}\n"
        f"<code>─────────────────────</code>\n"
        f"<b>⏰ {datetime.now().strftime('%d.%m.%Y %H:%M')}</b>\n\n"
        f"<b>👇 Выберите действие:</b>"
    )

    if edit:
        try:
            await message.edit_text(text, parse_mode="HTML", reply_markup=kb_menu())
        except Exception:
            await message.answer(text, parse_mode="HTML", reply_markup=kb_menu())
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=kb_menu())


# ════════════════════════════════════════════════════════════
# ОБРАБОТЧИКИ СТАТИСТИКИ И ИНФОРМАЦИИ
# ════════════════════════════════════════════════════════════

@router.callback_query(F.data == "show_stats")
async def show_stats(callback: CallbackQuery):
    """Показывает расширенную статистику"""
    uid = str(callback.from_user.id)
    stats = user_stats.get(uid, {})

    if not stats:
        await callback.answer("📊 Статистика пока пуста. Начните торговлю!")
        return

    signals = stats.get("signals_received", 0)
    orders = stats.get("orders_opened", 0)
    profit = stats.get("total_profit", 0.0)
    last_signal = stats.get("last_signal_time", "Нет данных")
    start_date = stats.get("start_date", "Неизвестно")

    # Процент успешных сделок
    success_rate = (orders / signals * 100) if signals > 0 else 0

    text = (
        f"<b>╔══════════════════════╗</b>\n"
        f"<b>║    📊 СТАТИСТИКА     ║</b>\n"
        f"<b>╚══════════════════════╝</b>\n\n"
        f"📅 <b>С даты:</b> {start_date[:10]}\n"
        f"<code>─────────────────────</code>\n"
        f"🔔 <b>Получено сигналов:</b> {signals}\n"
        f"📝 <b>Открыто ордеров:</b> {orders}\n"
        f"✅ <b>Успешность:</b> {success_rate:.1f}%\n"
        f"💵 <b>Общая прибыль:</b> {profit:.2f} USDT\n"
        f"🕐 <b>Последний сигнал:</b> {last_signal[:19] if last_signal else 'Нет'}\n"
        f"<code>─────────────────────</code>\n"
        f"<b>⏰ {datetime.now().strftime('%d.%m.%Y %H:%M')}</b>"
    )

    await callback.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )


@router.callback_query(F.data == "account_info")
async def show_account_info(callback: CallbackQuery):
    """Показывает информацию об аккаунте Bybit"""
    uid = callback.from_user.id
    user = get_user(uid)

    if not user or not user.get("api_key"):
        await callback.answer("❌ Сначала подключите аккаунт Bybit!")
        return

    msg = await callback.message.edit_text("🔄 Загружаю информацию об аккаунте...")

    loop = asyncio.get_event_loop()
    info = await loop.run_in_executor(None, get_account_info, user["api_key"], user["api_secret"])

    if not info["connected"]:
        await msg.edit_text("❌ Не удалось подключиться к Bybit. Проверьте ключи.")
        return

    text = (
        f"<b>╔══════════════════════╗</b>\n"
        f"<b>║  ℹ️ ИНФО АККАУНТА   ║</b>\n"
        f"<b>╚══════════════════════╝</b>\n\n"
        f"💰 <b>Баланс:</b> {info['balance']:.2f} USDT\n"
        f"📈 <b>Нереализ. P&L:</b> {info['unrealized_pnl']:.2f} USDT\n"
        f"📊 <b>Открытых позиций:</b> {info['positions']}\n"
        f"<code>─────────────────────</code>\n"
        f"🔑 <b>API статус:</b> ✅ Активен\n"
        f"<code>─────────────────────</code>\n"
        f"<b>⏰ {datetime.now().strftime('%d.%m.%Y %H:%M')}</b>"
    )

    await msg.edit_text(text, parse_mode="HTML", reply_markup=kb_navigation(menu_callback="goto_menu"))


@router.callback_query(F.data == "notification_settings")
async def show_notification_settings(callback: CallbackQuery):
    """Показывает настройки уведомлений"""
    uid = callback.from_user.id
    if uid not in user_notifications:
        user_notifications[uid] = {"signals": True, "orders": True, "pnl": False}

    text = (
        f"<b>╔══════════════════════╗</b>\n"
        f"<b>║  🔔 УВЕДОМЛЕНИЯ    ║</b>\n"
        f"<b>╚══════════════════════╝</b>\n\n"
        f"Выберите типы уведомлений:\n\n"
        f"🔔 <b>Сигналы:</b> {'ВКЛ ✅' if user_notifications[uid].get('signals', True) else 'ВЫКЛ ❌'}\n"
        f"📊 <b>Ордера:</b> {'ВКЛ ✅' if user_notifications[uid].get('orders', True) else 'ВЫКЛ ❌'}\n"
        f"📈 <b>P&L отчёты:</b> {'ВКЛ ✅' if user_notifications[uid].get('pnl', False) else 'ВЫКЛ ❌'}\n"
    )

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb_notification_settings())


@router.callback_query(F.data.startswith("toggle_"))
async def toggle_notification(callback: CallbackQuery):
    """Переключает настройки уведомлений"""
    uid = callback.from_user.id
    setting = callback.data.replace("toggle_", "")

    if uid not in user_notifications:
        user_notifications[uid] = {"signals": True, "orders": True, "pnl": False}

    user_notifications[uid][setting] = not user_notifications[uid].get(setting, True)
    await show_notification_settings(callback)


# ════════════════════════════════════════════════════════════
# ОБРАБОТЧИКИ ИЗБРАННЫХ КАНАЛОВ
# ════════════════════════════════════════════════════════════

@router.callback_query(F.data == "menu_favorites")
async def menu_favorites(callback: CallbackQuery):
    """Меню избранных каналов"""
    text = (
        f"<b>╔══════════════════════╗</b>\n"
        f"<b>║  ⭐ ИЗБРАННЫЕ      ║</b>\n"
        f"<b>╚══════════════════════╝</b>\n\n"
        f"Управляйте избранными каналами\n"
        f"для быстрого доступа."
    )

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb_favorites())


@router.callback_query(F.data == "add_favorite")
async def add_favorite(callback: CallbackQuery):
    """Добавляет текущий канал в избранное"""
    uid = str(callback.from_user.id)
    user = get_user(int(uid))

    if not user or not user.get("channel_username"):
        await callback.answer("❌ Сначала подключите канал!")
        return

    channel = user["channel_username"]
    if uid not in favorite_channels:
        favorite_channels[uid] = []

    if channel not in favorite_channels[uid]:
        favorite_channels[uid].append(channel)
        save_favorites()
        await callback.answer(f"⭐ Канал @{channel} добавлен в избранное!")
    else:
        await callback.answer(f"ℹ️ Канал @{channel} уже в избранном!")


@router.callback_query(F.data == "show_favorites")
async def show_favorites(callback: CallbackQuery):
    """Показывает список избранных каналов"""
    uid = str(callback.from_user.id)

    if uid not in favorite_channels or not favorite_channels[uid]:
        await callback.answer("📋 Список избранных каналов пуст")
        return

    channels = favorite_channels[uid]
    text = "⭐ <b>Избранные каналы:</b>\n\n"

    b = InlineKeyboardBuilder()
    for i, channel in enumerate(channels, 1):
        text += f"{i}. @{channel}\n"
        b.button(text=f"📢 {channel}", callback_data=f"use_favorite_{channel}")
    b.button(text="🏠 Главное меню", callback_data="goto_menu")
    b.adjust(1)

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("use_favorite_"))
async def use_favorite_channel(callback: CallbackQuery, state: FSMContext):
    """Использует избранный канал"""
    channel = callback.data.replace("use_favorite_", "")
    await state.update_data(channel_username=channel)

    await callback.message.edit_text(
        f"✅ Выбран канал: <b>@{channel}</b>\n\n"
        f"Теперь подключите аккаунт или запустите мониторинг.",
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )


@router.callback_query(F.data == "clear_favorites")
async def clear_favorites(callback: CallbackQuery):
    """Очищает список избранных каналов"""
    uid = str(callback.from_user.id)
    if uid in favorite_channels:
        favorite_channels[uid] = []
        save_favorites()

    await callback.answer("🗑 Избранные каналы очищены!")


# ════════════════════════════════════════════════════════════
# ХЭНДЛЕРЫ НАСТРОЙКИ
# ════════════════════════════════════════════════════════════

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()

    # Приветственный баннер
    welcome_text = (
        f"<b>╔══════════════════════════════╗</b>\n"
        f"<b>║  🤖 TRADE COPIER BOT v2.0  ║</b>\n"
        f"<b>╚══════════════════════════════╝</b>\n\n"
        f"👋 <b>Привет, трейдер!</b>\n\n"
        f"Я помогу автоматически копировать\n"
        f"торговые сигналы из Telegram каналов\n"
        f"и открывать ордера на Bybit.\n\n"
        f"<code>━━━━━━━━━━━━━━━━━━━━━━</code>\n"
        f"<b>📋 Шаг 1 из 6</b>\n\n"
        f"Отправьте ссылку на канал с сигналами:\n"
        f"• <code>@channel_name</code>\n"
        f"• <code>https://t.me/channel_name</code>\n"
        f"• <code>channel_name</code>\n\n"
        f"<i>Используйте /menu для быстрой навигации</i>"
    )

    await message.answer(
        welcome_text,
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )
    await state.set_state(Setup.channel)


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext):
    """Показывает меню"""
    await state.clear()
    await show_menu(message, message.from_user.id, edit=False)


@router.message(Command("help"))
async def cmd_help(message: Message):
    """Показывает справку"""
    help_text = (
        f"<b>📚 СПРАВКА ПО БОТУ</b>\n\n"
        f"<b>Основные команды:</b>\n"
        f"/start - Начать настройку\n"
        f"/menu - Главное меню\n"
        f"/status - Статус мониторинга\n"
        f"/stop - Остановить мониторинг\n"
        f"/help - Эта справка\n\n"
        f"<b>Возможности:</b>\n"
        f"• ⭐ Избранные каналы\n"
        f"• 📊 Статистика торговли\n"
        f"• 🔔 Настройка уведомлений\n"
        f"• ℹ️ Информация об аккаунте\n"
        f"• 🎨 Красивый интерфейс\n\n"
        f"<i>По всем вопросам: @support</i>"
    )

    await message.answer(help_text, parse_mode="HTML")


# --- ШАГ 1: КАНАЛ ---
@router.message(Setup.channel)
async def step_channel(message: Message, state: FSMContext):
    raw = message.text.strip()
    username = raw.split("t.me/")[-1].split("/")[0].split("?")[0].lstrip("@").strip() if "t.me/" in raw else raw.lstrip(
        "@").strip()

    if not username:
        await message.answer(
            "❌ Не могу распознать канал. Попробуйте ещё раз.",
            reply_markup=kb_navigation(menu_callback="goto_menu")
        )
        return

    msg = await message.answer(
        f"🔍 Проверяю канал <b>@{username}</b>...",
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )

    exists, info = await check_channel_exists(username)
    if not exists:
        await msg.edit_text(
            f"❌ Канал <b>@{username}</b> не найден.\n"
            f"Причина: {info}\n\n"
            f"Убедитесь, что канал <b>публичный</b>.\n"
            f"Попробуйте ещё раз:",
            parse_mode="HTML",
            reply_markup=kb_navigation(menu_callback="goto_menu")
        )
        return

    # Получаем дополнительную информацию о канале
    channel_info = await get_channel_info(username)

    await state.update_data(channel_username=username)
    await msg.edit_text(
        f"✅ <b>Канал найден!</b>\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"📢 <b>Название:</b> {channel_info['title']}\n"
        f"👥 <b>Подписчики:</b> {channel_info['subscribers']}\n"
        f"📝 <b>Описание:</b> {channel_info.get('description', 'Нет описания')[:150]}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n\n"
        f"🔑 <b>Шаг 2 из 6</b> — Отправьте <b>API Key</b> от Bybit.\n\n"
        f"📍 <i>Bybit → Аккаунт → API → Создать ключ</i>\n"
        f"🔐 <i>Права: Торговля фьючерсами</i>",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_channel", menu_callback="goto_menu")
    )
    await state.set_state(Setup.api_key)


@router.callback_query(F.data == "back_to_channel")
async def back_to_channel(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.channel)
    await callback.message.edit_text(
        "<b>📋 Шаг 1 из 6</b>\n\n"
        "Отправьте ссылку на канал с сигналами:\n"
        "• <code>@channel_name</code>\n"
        "• <code>https://t.me/channel_name</code>\n"
        "• <code>channel_name</code>",
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )


# --- ШАГ 2: API KEY ---
@router.message(Setup.api_key)
async def step_api_key(message: Message, state: FSMContext):
    key = message.text.strip()
    if len(key) < 10:
        await message.answer(
            "❌ API Key слишком короткий. Проверьте и отправьте ещё раз.",
            reply_markup=kb_navigation(back_callback="back_to_channel", menu_callback="goto_menu")
        )
        return

    await state.update_data(api_key=key)
    try:
        await message.delete()
    except Exception:
        pass

    await message.answer(
        "✅ API Key получен (сообщение удалено)\n"
        "<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        "🔒 <b>Шаг 3 из 6</b> — Отправьте <b>API Secret</b>.",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_api_key", menu_callback="goto_menu")
    )
    await state.set_state(Setup.api_secret)


@router.callback_query(F.data == "back_to_api_key")
async def back_to_api_key(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.api_key)
    await callback.message.edit_text(
        "🔑 <b>Шаг 2 из 6</b> — Отправьте <b>API Key</b> от Bybit.\n\n"
        "📍 <i>Bybit → Аккаунт → API → Создать ключ</i>",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_channel", menu_callback="goto_menu")
    )


# --- ШАГ 3: API SECRET + ПРОВЕРКА ---
@router.message(Setup.api_secret)
async def step_api_secret(message: Message, state: FSMContext):
    secret = message.text.strip()
    if len(secret) < 10:
        await message.answer(
            "❌ API Secret слишком короткий. Проверьте и отправьте ещё раз.",
            reply_markup=kb_navigation(back_callback="back_to_api_key", menu_callback="goto_menu")
        )
        return

    try:
        await message.delete()
    except Exception:
        pass

    data = await state.get_data()
    msg = await message.answer(
        "🔄 Проверяю подключение к Bybit...",
        reply_markup=kb_navigation(back_callback="back_to_api_key", menu_callback="goto_menu")
    )

    loop = asyncio.get_event_loop()
    success, info = await loop.run_in_executor(None, test_connection, data["api_key"], secret)

    if not success:
        await msg.edit_text(
            f"❌ Не удалось подключиться к Bybit.\n\n"
            f"Ошибка: <code>{info}</code>\n\n"
            f"Проверьте ключи и права доступа.\n"
            f"Отправьте <b>API Key</b> заново:",
            parse_mode="HTML",
            reply_markup=kb_navigation(back_callback="back_to_channel", menu_callback="goto_menu")
        )
        await state.set_state(Setup.api_key)
        return

    await state.update_data(api_secret=secret)
    await msg.edit_text(
        f"✅ <b>Bybit подключён!</b>\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"💰 {info}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n\n"
        f"💵 <b>Шаг 4 из 6</b> — Выберите тип риска:",
        parse_mode="HTML",
        reply_markup=kb_risk()
    )
    await state.set_state(Setup.risk_type)


@router.callback_query(F.data == "back_to_api_secret")
async def back_to_api_secret(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.api_secret)
    await callback.message.edit_text(
        "🔒 <b>Шаг 3 из 6</b> — Отправьте <b>API Secret</b>.",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_api_key", menu_callback="goto_menu")
    )


# --- ШАГ 4: ТИП РИСКА ---
@router.callback_query(Setup.risk_type, F.data.in_(["risk_usdt", "risk_percent"]))
async def step_risk_type(callback: CallbackQuery, state: FSMContext):
    risk_type = "usdt" if callback.data == "risk_usdt" else "percent"
    await state.update_data(risk_type=risk_type)

    if risk_type == "usdt":
        prompt = "Введите сумму в <b>USDT</b> на одну сделку.\nПример: <code>10</code>"
        risk_icon = "💵"
    else:
        prompt = "Введите <b>процент</b> от депозита на сделку.\nПример: <code>1.5</code>"
        risk_icon = "📊"

    await callback.message.edit_text(
        f"{risk_icon} <b>Тип риска:</b> {'Фиксированная сумма' if risk_type == 'usdt' else 'Процент от депозита'}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"{prompt}",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_risk_type", menu_callback="goto_menu")
    )
    await state.set_state(Setup.risk_value)


@router.callback_query(F.data == "back_to_risk_type")
async def back_to_risk_type(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.risk_type)
    await callback.message.edit_text(
        "💵 <b>Шаг 4 из 6</b> — Выберите тип риска на сделку:",
        parse_mode="HTML",
        reply_markup=kb_risk()
    )


# --- ШАГ 4б: РАЗМЕР РИСКА ---
@router.message(Setup.risk_value)
async def step_risk_value(message: Message, state: FSMContext):
    try:
        value = float(message.text.strip().replace(",", "."))
        if value <= 0:
            raise ValueError
    except ValueError:
        await message.answer(
            "❌ Введите положительное число.\nПример: <code>10</code>",
            parse_mode="HTML",
            reply_markup=kb_navigation(back_callback="back_to_risk_type", menu_callback="goto_menu")
        )
        return

    data = await state.get_data()
    if data.get("risk_type") == "percent" and value > 100:
        await message.answer(
            "❌ Процент не может быть больше 100.",
            reply_markup=kb_navigation(back_callback="back_to_risk_type", menu_callback="goto_menu")
        )
        return

    await state.update_data(risk_value=value)
    unit = "USDT" if data.get('risk_type') == 'usdt' else '%'

    await message.answer(
        f"✅ <b>Риск:</b> {value} {unit}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"⚡ <b>Шаг 5 из 6</b> — Введите плечо (leverage).\n\n"
        f"Пример: <code>10</code> → x10\n"
        f"Диапазон: от 1 до 100",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_risk_value", menu_callback="goto_menu")
    )
    await state.set_state(Setup.leverage)


@router.callback_query(F.data == "back_to_risk_value")
async def back_to_risk_value(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    risk_type = data.get("risk_type", "usdt")

    if risk_type == "usdt":
        prompt = "Введите сумму в <b>USDT</b> на одну сделку.\nПример: <code>10</code>"
    else:
        prompt = "Введите <b>процент</b> от депозита на сделку.\nПример: <code>1.5</code>"

    await state.set_state(Setup.risk_value)
    await callback.message.edit_text(
        f"Тип риска: {'💵 Фиксированная сумма' if risk_type == 'usdt' else '📊 Процент от депозита'}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"{prompt}",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_risk_type", menu_callback="goto_menu")
    )


# --- ШАГ 5: ПЛЕЧО ---
@router.message(Setup.leverage)
async def step_leverage(message: Message, state: FSMContext):
    try:
        lev = int(message.text.strip())
        if not (1 <= lev <= 100):
            raise ValueError
    except ValueError:
        await message.answer(
            "❌ Введите целое число от 1 до 100.\nПример: <code>10</code>",
            parse_mode="HTML",
            reply_markup=kb_navigation(back_callback="back_to_risk_value", menu_callback="goto_menu")
        )
        return

    await state.update_data(leverage=lev)
    await message.answer(
        f"✅ <b>Плечо:</b> x{lev}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"🛑 <b>Шаг 6 из 6</b> — Откуда брать стоп-лосс?",
        parse_mode="HTML",
        reply_markup=kb_stop()
    )
    await state.set_state(Setup.stop_type)


@router.callback_query(F.data == "back_to_leverage")
async def back_to_leverage(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.leverage)
    await callback.message.edit_text(
        "⚡ <b>Шаг 5 из 6</b> — Введите плечо (leverage).\n\n"
        "Пример: <code>10</code> → x10\n"
        "Диапазон: от 1 до 100",
        parse_mode="HTML",
        reply_markup=kb_navigation(back_callback="back_to_risk_value", menu_callback="goto_menu")
    )


# --- ШАГ 6: ТИП СТОПА ---
@router.callback_query(Setup.stop_type, F.data.in_(["stop_signal", "stop_fixed"]))
async def step_stop_type(callback: CallbackQuery, state: FSMContext):
    if callback.data == "stop_fixed":
        await state.update_data(stop_type="fixed")
        await callback.message.edit_text(
            "🔒 <b>Фиксированный стоп выбран.</b>\n\n"
            "Введите размер стопа в % от цены входа.\n"
            "Пример: <code>2</code> (= 2% от цены входа)",
            parse_mode="HTML",
            reply_markup=kb_navigation(back_callback="back_to_stop_type", menu_callback="goto_menu")
        )
        await state.set_state(Setup.stop_fixed)
        return

    await state.update_data(stop_type="signal", stop_value=None)
    await finish_setup(callback.message, state, callback.from_user.id)


@router.callback_query(F.data == "back_to_stop_type")
async def back_to_stop_type(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.stop_type)
    await callback.message.edit_text(
        "🛑 <b>Шаг 6 из 6</b> — Откуда брать стоп-лосс?",
        parse_mode="HTML",
        reply_markup=kb_stop()
    )


@router.message(Setup.stop_fixed)
async def step_stop_fixed(message: Message, state: FSMContext):
    try:
        pct = float(message.text.strip().replace(",", "."))
        if not (0 < pct <= 50):
            raise ValueError
    except ValueError:
        await message.answer(
            "❌ Введите число от 0.1 до 50.\nПример: <code>2</code>",
            parse_mode="HTML",
            reply_markup=kb_navigation(back_callback="back_to_stop_type", menu_callback="goto_menu")
        )
        return

    await state.update_data(stop_value=pct)
    await finish_setup(message, state, message.from_user.id)


# ════════════════════════════════════════════════════════════
# ЗАВЕРШЕНИЕ НАСТРОЙКИ И ЗАПУСК МОНИТОРИНГА
# ════════════════════════════════════════════════════════════

async def finish_setup(message: Message, state: FSMContext, user_id: int):
    data = await state.get_data()
    set_user(user_id, {
        "channel_username": data["channel_username"],
        "api_key": data["api_key"],
        "api_secret": data["api_secret"],
        "risk_type": data["risk_type"],
        "risk_value": data["risk_value"],
        "leverage": data["leverage"],
        "stop_type": data["stop_type"],
        "stop_value": data.get("stop_value"),
        "active": True
    })

    await state.clear()

    if user_id in monitor_tasks:
        try:
            monitor_tasks[user_id]["stop_event"].set()
            monitor_tasks[user_id]["task"].cancel()
        except Exception:
            pass

    stop_event = asyncio.Event()

    async def on_signal(signal: Signal):
        user = get_user(user_id)
        if not user.get("active"):
            return

        # Обновляем статистику
        update_stats(user_id, signal_count=1)

        dir_emoji = "📈 ЛОНГ" if signal.side == "Buy" else "📉 ШОРТ"

        if user_notifications.get(user_id, {}).get("signals", True):
            try:
                await message.answer(
                    f"<b>🔔 НОВЫЙ СИГНАЛ!</b>\n"
                    f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
                    f"💎 <b>{signal.symbol}</b> | {dir_emoji}\n"
                    f"📊 Вход: <b>{signal.entry}</b>\n"
                    f"✅ TP: <b>{signal.take_profit}</b>\n"
                    f"🛑 SL: <b>{signal.stop_loss}</b>\n"
                    f"📈 R/R: <b>1:{signal.risk_reward_ratio}</b>\n"
                    f"💵 Потенциал: <b>{signal.potential_profit_percent}%</b>\n"
                    f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
                    f"⏳ <i>Открываю ордер...</i>",
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.error(f"Ошибка отправки уведомления: {e}")

        loop = asyncio.get_event_loop()
        success, result = await loop.run_in_executor(
            None, place_order,
            user["api_key"], user["api_secret"], signal,
            user["risk_type"], user["risk_value"], user["leverage"],
            user["stop_type"], user.get("stop_value")
        )

        if success:
            update_stats(user_id, order_count=1)

        if user_notifications.get(user_id, {}).get("orders", True):
            try:
                await message.answer(
                    result if success else f"❌ <b>ОШИБКА ОРДЕРА</b>\n\n{result}",
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.error(f"Ошибка отправки результата: {e}")

    task = asyncio.create_task(
        monitor_channel(data["channel_username"], on_signal, stop_event, interval=30)
    )
    monitor_tasks[user_id] = {"task": task, "stop_event": stop_event}

    user = get_user(user_id)
    risk_str = f"{user['risk_value']} USDT" if user['risk_type'] == 'usdt' else f"{user['risk_value']}%"
    stop_str = "Из сигнала" if user['stop_type'] == 'signal' else f"Фиксированный {user.get('stop_value')}%"

    await message.answer(
        f"<b>╔══════════════════════╗</b>\n"
        f"<b>║  ✅ БОТ ЗАПУЩЕН!   ║</b>\n"
        f"<b>╚══════════════════════╝</b>\n\n"
        f"📢 <b>Канал:</b> @{user['channel_username']}\n"
        f"⚡ <b>Плечо:</b> x{user['leverage']}\n"
        f"💰 <b>Риск:</b> {risk_str}\n"
        f"🛑 <b>Стоп:</b> {stop_str}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"🔄 Проверка каждые 30 секунд\n"
        f"🤖 Автооткрытие ордеров\n"
        f"📊 Статистика ведётся\n\n"
        f"<i>Бот начал мониторинг канала!</i>",
        parse_mode="HTML",
        reply_markup=kb_manage()
    )


# ════════════════════════════════════════════════════════════
# УПРАВЛЕНИЕ
# ════════════════════════════════════════════════════════════

@router.callback_query(F.data == "stop_monitor")
async def cb_stop(callback: CallbackQuery):
    uid = callback.from_user.id
    if uid in monitor_tasks:
        try:
            monitor_tasks[uid]["stop_event"].set()
            monitor_tasks[uid]["task"].cancel()
        except Exception:
            pass
        del monitor_tasks[uid]
        update_user(uid, "active", False)
        await callback.message.edit_text(
            "🛑 <b>Мониторинг остановлен.</b>\n\n"
            "Используйте /menu для управления.",
            parse_mode="HTML",
            reply_markup=kb_navigation(menu_callback="goto_menu")
        )
    else:
        await callback.answer("ℹ️ Мониторинг уже остановлен.")


@router.callback_query(F.data == "restart")
async def cb_restart(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id
    if uid in monitor_tasks:
        try:
            monitor_tasks[uid]["stop_event"].set()
            monitor_tasks[uid]["task"].cancel()
        except Exception:
            pass
        del monitor_tasks[uid]

    await state.clear()
    await state.set_state(Setup.channel)

    await callback.message.edit_text(
        "🔄 <b>Настройка сброшена.</b>\n\n"
        "<b>Шаг 1 из 6</b> — Отправьте юзернейм канала.",
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )


@router.message(Command("status"))
async def cmd_status(message: Message):
    uid = message.from_user.id
    user = get_user(uid)

    if not user:
        await message.answer(
            "❌ Пользователь не найден. Напишите /start",
            reply_markup=kb_navigation(menu_callback="goto_menu")
        )
        return

    running = uid in monitor_tasks
    risk_str = f"{user['risk_value']} USDT" if user['risk_type'] == 'usdt' else f"{user['risk_value']}%"
    stop_str = "Из сигнала" if user['stop_type'] == 'signal' else f"Фиксированный {user.get('stop_value', 0)}%"

    status_emoji = "🟢" if running else "🔴"
    status_text = "Активен" if running else "Остановлен"

    await message.answer(
        f"<b>📡 СТАТУС МОНИТОРИНГА</b>\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"{status_emoji} <b>Статус:</b> {status_text}\n"
        f"📢 <b>Канал:</b> @{user['channel_username']}\n"
        f"⚡ <b>Плечо:</b> x{user['leverage']}\n"
        f"💰 <b>Риск:</b> {risk_str}\n"
        f"🛑 <b>Стоп:</b> {stop_str}",
        parse_mode="HTML",
        reply_markup=kb_manage() if running else kb_navigation(menu_callback="goto_menu")
    )


@router.message(Command("stop"))
async def cmd_stop(message: Message):
    uid = message.from_user.id
    if uid in monitor_tasks:
        try:
            monitor_tasks[uid]["stop_event"].set()
            monitor_tasks[uid]["task"].cancel()
        except Exception:
            pass
        del monitor_tasks[uid]
        update_user(uid, "active", False)
        await message.answer(
            "❌ Мониторинг остановлен.\n"
            "/start — запустить снова.",
            reply_markup=kb_navigation(menu_callback="goto_menu")
        )
    else:
        await message.answer(
            "⚠️ Мониторинг уже остановлен.",
            reply_markup=kb_navigation(menu_callback="goto_menu")
        )


# ════════════════════════════════════════════════════════════
# ОБРАБОТЧИКИ МЕНЮ
# ════════════════════════════════════════════════════════════

@router.callback_query(F.data == "menu_connect_account")
async def menu_connect_account(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id

    if uid in monitor_tasks:
        try:
            monitor_tasks[uid]["stop_event"].set()
            monitor_tasks[uid]["task"].cancel()
        except Exception:
            pass
        del monitor_tasks[uid]

    user = get_user(uid)
    if user:
        await state.update_data(
            channel_username=user.get("channel_username"),
            risk_type=user.get("risk_type"),
            risk_value=user.get("risk_value"),
            leverage=user.get("leverage"),
            stop_type=user.get("stop_type"),
            stop_value=user.get("stop_value")
        )

    await callback.message.edit_text(
        "🔑 <b>Подключение аккаунта Bybit</b>\n\n"
        "Отправьте <b>API Key</b> от Bybit.\n\n"
        "📍 <i>Bybit → Аккаунт → API → Создать ключ</i>\n"
        "🔐 <i>Права: Торговля фьючерсами</i>",
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )
    await state.set_state(Setup.api_key)


@router.callback_query(F.data == "menu_connect_channel")
async def menu_connect_channel(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id

    if uid in monitor_tasks:
        try:
            monitor_tasks[uid]["stop_event"].set()
            monitor_tasks[uid]["task"].cancel()
        except Exception:
            pass
        del monitor_tasks[uid]

    user = get_user(uid)
    if user:
        await state.update_data(
            api_key=user.get("api_key"),
            api_secret=user.get("api_secret"),
            risk_type=user.get("risk_type"),
            risk_value=user.get("risk_value"),
            leverage=user.get("leverage"),
            stop_type=user.get("stop_type"),
            stop_value=user.get("stop_value")
        )

    await callback.message.edit_text(
        "📢 <b>Подключение канала</b>\n\n"
        "Отправьте ссылку на канал с сигналами:\n\n"
        "• <code>@channel_name</code>\n"
        "• <code>https://t.me/channel_name</code>\n"
        "• <code>channel_name</code>",
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )
    await state.set_state(Setup.channel)


@router.callback_query(F.data == "menu_start_monitor")
async def menu_start_monitor(callback: CallbackQuery):
    uid = callback.from_user.id

    ready, msg_text = await check_all_settings(uid)

    if not ready:
        await callback.message.edit_text(
            f"⚠️ <b>Невозможно запустить мониторинг</b>\n\n"
            f"{msg_text}\n\n"
            f"Используйте меню для настройки.",
            parse_mode="HTML",
            reply_markup=kb_navigation(menu_callback="goto_menu")
        )
        return

    if uid in monitor_tasks:
        await callback.answer("ℹ️ Мониторинг уже запущен!")
        return

    user = get_user(uid)
    user["active"] = True

    stop_event = asyncio.Event()

    async def on_signal(signal: Signal):
        user = get_user(uid)
        if not user.get("active"):
            return

        update_stats(uid, signal_count=1)
        dir_emoji = "📈 ЛОНГ" if signal.side == "Buy" else "📉 ШОРТ"

        try:
            await callback.message.answer(
                f"<b>🔔 НОВЫЙ СИГНАЛ!</b>\n"
                f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
                f"💎 <b>{signal.symbol}</b> | {dir_emoji}\n"
                f"📊 Вход: <b>{signal.entry}</b>\n"
                f"✅ TP: <b>{signal.take_profit}</b>\n"
                f"🛑 SL: <b>{signal.stop_loss}</b>\n"
                f"📈 R/R: <b>1:{signal.risk_reward_ratio}</b>\n"
                f"💵 Потенциал: <b>{signal.potential_profit_percent}%</b>\n"
                f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
                f"⏳ <i>Открываю ордер...</i>",
                parse_mode="HTML"
            )
        except Exception:
            pass

        loop = asyncio.get_event_loop()
        success, result = await loop.run_in_executor(
            None, place_order,
            user["api_key"], user["api_secret"], signal,
            user["risk_type"], user["risk_value"], user["leverage"],
            user["stop_type"], user.get("stop_value")
        )

        if success:
            update_stats(uid, order_count=1)

        try:
            await callback.message.answer(
                result if success else f"❌ <b>ОШИБКА ОРДЕРА</b>\n\n{result}",
                parse_mode="HTML"
            )
        except Exception:
            pass

    task = asyncio.create_task(
        monitor_channel(user["channel_username"], on_signal, stop_event, interval=30)
    )
    monitor_tasks[uid] = {"task": task, "stop_event": stop_event}

    risk_str = f"{user['risk_value']} USDT" if user['risk_type'] == 'usdt' else f"{user['risk_value']}%"
    stop_str = "Из сигнала" if user['stop_type'] == 'signal' else f"Фиксированный {user.get('stop_value')}%"

    await callback.message.edit_text(
        f"<b>╔══════════════════════╗</b>\n"
        f"<b>║  ✅ БОТ ЗАПУЩЕН!   ║</b>\n"
        f"<b>╚══════════════════════╝</b>\n\n"
        f"📢 <b>Канал:</b> @{user['channel_username']}\n"
        f"⚡ <b>Плечо:</b> x{user['leverage']}\n"
        f"💰 <b>Риск:</b> {risk_str}\n"
        f"🛑 <b>Стоп:</b> {stop_str}\n"
        f"<code>━━━━━━━━━━━━━━━━━━━</code>\n"
        f"🔄 Проверка каждые 30 секунд\n"
        f"🤖 Автооткрытие ордеров\n"
        f"📊 Статистика ведётся",
        parse_mode="HTML",
        reply_markup=kb_manage()
    )


@router.callback_query(F.data == "menu_delete_connections")
async def menu_delete_connections(callback: CallbackQuery):
    await callback.message.edit_text(
        "🗑 <b>Удаление всех данных</b>\n\n"
        "⚠️ <b>ВНИМАНИЕ!</b> Это действие:\n"
        "• Удалит все ключи API\n"
        "• Удалит данные о канале\n"
        "• Остановит мониторинг\n"
        "• Сбросит все настройки\n"
        "• Очистит статистику\n\n"
        "<b>Вы уверены?</b>",
        parse_mode="HTML",
        reply_markup=kb_confirm_delete()
    )


@router.callback_query(F.data == "confirm_delete")
async def confirm_delete(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id

    if uid in monitor_tasks:
        try:
            monitor_tasks[uid]["stop_event"].set()
            monitor_tasks[uid]["task"].cancel()
        except Exception:
            pass
        del monitor_tasks[uid]

    if uid in user_settings:
        del user_settings[uid]

    if str(uid) in user_stats:
        del user_stats[str(uid)]
        save_stats()

    if str(uid) in favorite_channels:
        del favorite_channels[str(uid)]
        save_favorites()

    await state.clear()

    await callback.message.edit_text(
        "✅ <b>Все данные удалены!</b>\n\n"
        "• API ключи удалены\n"
        "• Данные канала удалены\n"
        "• Мониторинг остановлен\n"
        "• Статистика очищена\n"
        "• Настройки сброшены\n\n"
        "Используйте /start для новой настройки.",
        parse_mode="HTML",
        reply_markup=kb_navigation(menu_callback="goto_menu")
    )


@router.callback_query(F.data == "cancel_delete")
async def cancel_delete(callback: CallbackQuery):
    await callback.message.edit_text(
        "❌ Удаление отменено.\n\nВозвращаемся в меню...",
        parse_mode="HTML"
    )
    await asyncio.sleep(1)
    await show_menu(callback.message, callback.from_user.id)


# ════════════════════════════════════════════════════════════
# ПРОВЕРКА НАСТРОЕК
# ════════════════════════════════════════════════════════════

async def check_all_settings(user_id: int) -> tuple[bool, str]:
    """Проверяет, все ли настройки заполнены"""
    user = get_user(user_id)
    if not user:
        return False, "Настройки не найдены. Используйте /start или /menu"

    missing = []
    if not user.get("channel_username"):
        missing.append("📢 Канал")
    if not user.get("api_key") or not user.get("api_secret"):
        missing.append("🔑 Аккаунт Bybit")
    if not user.get("risk_type"):
        missing.append("💰 Настройки риска")
    if not user.get("leverage"):
        missing.append("⚡ Плечо")
    if not user.get("stop_type"):
        missing.append("🛑 Стоп-лосс")

    if missing:
        return False, "Не заполнены настройки:\n" + "\n".join(f"• {m}" for m in missing)

    return True, "✅ Все настройки заполнены"


# ════════════════════════════════════════════════════════════
# ЗАПУСК БОТА
# ════════════════════════════════════════════════════════════

async def main():
    """Основная функция запуска бота"""
    # Загружаем сохраненные данные
    load_stats()
    load_favorites()

    if PROXY_URL:
        from aiogram.client.session.aiohttp import AiohttpSession
        session = AiohttpSession(proxy=PROXY_URL)
        bot = Bot(token=BOT_TOKEN, session=session)
    else:
        bot = Bot(token=BOT_TOKEN)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    logger.info("Бот запущен!")
    print("╔══════════════════════════════╗")
    print("║  🤖 TRADE COPIER BOT v2.0  ║")
    print("║     Бот успешно запущен!    ║")
    print("╚══════════════════════════════╝")
    print("Откройте Telegram и напишите /start")
    print("Для остановки нажмите Ctrl+C")

    while True:
        try:
            await dp.start_polling(
                bot,
                polling_timeout=30,
                request_timeout=15
            )
        except (TelegramNetworkError, TelegramServerError) as e:
            logger.error(f"Ошибка сети Telegram: {e}")
            print(f"Ошибка сети. Переподключение через 5 секунд...")
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            logger.info("Бот остановлен")
            break
        except Exception as e:
            logger.error(f"Критическая ошибка: {e}")
            print(f"Ошибка: {e}. Перезапуск через 10 секунд...")
            await asyncio.sleep(10)


def run_bot():
    """Запуск бота"""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nБот остановлен пользователем")
        logger.info("Бот остановлен пользователем")
    except Exception as e:
        print(f"Фатальная ошибка: {e}")
        logger.error(f"Фатальная ошибка: {e}")
    finally:
        save_stats()
        save_favorites()
        print("Данные сохранены. Бот остановлен.")


if __name__ == "__main__":
    if platform.system() == 'Windows':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    run_bot()