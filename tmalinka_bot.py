import asyncio
import os
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.exceptions import TelegramBadRequest
from aiogram.exceptions import TelegramForbiddenError

# ================== настройки ==================
BOT_TOKEN = os.getenv("BOT_TOKEN")

ADMINS = [8216444065]

MAX_CHARACTERS = 3

DEFAULT_COOLDOWN_SEC = 3600  # 1 час
WARN_5_MIN_SEC = 300         # за 5 минут
FORGOT_AFTER_SEC = 600       # через 10 минут после готовности

CHECK_INTERVAL_SEC = 20      # как часто проверять таймеры
ANTI_SPAM_SEC = 1.0          # защита от частых нажатий
# ==============================================

# ================== путь ==================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "data.db")
# ==========================================================

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

db_lock = asyncio.Lock()
_last_action: Dict[int, float] = {}

CHAR_RE = re.compile(r"^[A-Za-zА-Яа-я0-9]{1,16}_[A-Za-zА-Яа-я0-9]{1,16}$")

# ================== утилиты ==================
def now() -> datetime:
    return datetime.now()

def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")

def from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)

def fmt_td(td: timedelta) -> str:
    sec = int(td.total_seconds())
    if sec < 0:
        sec = 0
    h, sec = divmod(sec, 3600)
    m, sec = divmod(sec, 60)
    return f"{h} ч {m} мин {sec} сек"

def is_admin(uid: int) -> bool:
    return uid in ADMINS

def user_title(uid: int, username: Optional[str], first_name: Optional[str]) -> str:
    if username:
        return f"@{username}"
    if first_name:
        return first_name
    return str(uid)

def allow_action(uid: int) -> bool:
    t = asyncio.get_event_loop().time()
    last = _last_action.get(uid, 0.0)
    if t - last < ANTI_SPAM_SEC:
        return False
    _last_action[uid] = t
    return True

async def safe_edit(message, text: str, reply_markup=None) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as e:
        # самое частое: "message is not modified"
        if "message is not modified" in str(e).lower():
            return
        # если другая ошибка редактирования — тоже не валим бота
        return
    except Exception:
        return

# ================== sqlite ==================
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c

async def db_init() -> None:
    async with db_lock:
        c = conn()
        cur = c.cursor()

        cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            notify_5m INTEGER NOT NULL DEFAULT 1,
            notify_ready INTEGER NOT NULL DEFAULT 1,
            notify_forgot INTEGER NOT NULL DEFAULT 1
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS characters (
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            last_buy TEXT,
            warn5_sent_for TEXT,
            ready_sent_for TEXT,
            forgot_sent_for TEXT,
            PRIMARY KEY (user_id, name)
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS purchases (
            user_id INTEGER NOT NULL,
            char_name TEXT NOT NULL,
            at TEXT NOT NULL
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS admin_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            admin_id INTEGER NOT NULL,
            action TEXT NOT NULL
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """)

        cur.execute("SELECT value FROM settings WHERE key='cooldown_sec'")
        if not cur.fetchone():
            cur.execute("INSERT INTO settings(key, value) VALUES('cooldown_sec', ?)", (str(DEFAULT_COOLDOWN_SEC),))

        c.commit()
        c.close()

async def ensure_user(user_id: int, username: Optional[str], first_name: Optional[str]) -> None:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT user_id FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        if not row:
            cur.execute(
                "INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)",
                (user_id, username, first_name)
            )
        else:
            cur.execute(
                "UPDATE users SET username=?, first_name=? WHERE user_id=?",
                (username, first_name, user_id)
            )
        c.commit()
        c.close()

async def get_settings(user_id: int) -> Dict[str, bool]:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT notify_5m, notify_ready, notify_forgot FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        c.close()
        if not row:
            return {"notify_5m": True, "notify_ready": True, "notify_forgot": True}
        return {
            "notify_5m": bool(row["notify_5m"]),
            "notify_ready": bool(row["notify_ready"]),
            "notify_forgot": bool(row["notify_forgot"]),
        }

async def toggle_setting(user_id: int, key: str) -> None:
    if key not in ("notify_5m", "notify_ready", "notify_forgot"):
        return
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute(f"SELECT {key} FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        if not row:
            c.close()
            return
        new_val = 0 if int(row[key]) == 1 else 1
        cur.execute(f"UPDATE users SET {key}=? WHERE user_id=?", (new_val, user_id))
        c.commit()
        c.close()

async def get_cooldown_sec() -> int:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT value FROM settings WHERE key='cooldown_sec'")
        row = cur.fetchone()
        c.close()
        try:
            return int(row["value"])
        except Exception:
            return DEFAULT_COOLDOWN_SEC

async def set_cooldown_sec(admin_id: int, sec: int) -> None:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("UPDATE settings SET value=? WHERE key='cooldown_sec'", (str(sec),))
        cur.execute(
            "INSERT INTO admin_log(at, admin_id, action) VALUES(?,?,?)",
            (iso(now()), admin_id, f"set cooldown {sec}s")
        )
        c.commit()
        c.close()

async def add_admin_log(admin_id: int, action: str) -> None:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("INSERT INTO admin_log(at, admin_id, action) VALUES(?,?,?)", (iso(now()), admin_id, action))
        c.commit()
        c.close()

async def list_characters(user_id: int) -> List[str]:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT name FROM characters WHERE user_id=? ORDER BY name", (user_id,))
        rows = cur.fetchall()
        c.close()
        return [r["name"] for r in rows]

async def add_character(user_id: int, name: str) -> Tuple[bool, str]:
    name = name.strip()
    if len(name) < 3 or len(name) > 40:
        return False, "Имя слишком короткое или слишком длинное."
    if not CHAR_RE.match(name):
        return False, "Неверный формат. Используйте Имя_Фамилия (буквы/цифры). Пример: John_Smith."
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS c FROM characters WHERE user_id=?", (user_id,))
        cnt = int(cur.fetchone()["c"])
        if cnt >= MAX_CHARACTERS:
            c.close()
            return False, "Лимит персонажей: 3."
        cur.execute("SELECT 1 FROM characters WHERE user_id=? AND name=?", (user_id, name))
        if cur.fetchone():
            c.close()
            return False, "Такой персонаж уже существует."
        cur.execute(
            "INSERT INTO characters(user_id, name, last_buy, warn5_sent_for, ready_sent_for, forgot_sent_for) VALUES(?,?,?,?,?,?)",
            (user_id, name, None, None, None, None)
        )
        c.commit()
        c.close()
        return True, "Готово."

async def delete_character(user_id: int, name: str) -> bool:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("DELETE FROM characters WHERE user_id=? AND name=?", (user_id, name))
        ok = cur.rowcount > 0
        c.commit()
        c.close()
        return ok

async def get_char_row(user_id: int, name: str) -> Optional[sqlite3.Row]:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT * FROM characters WHERE user_id=? AND name=?", (user_id, name))
        row = cur.fetchone()
        c.close()
        return row

async def set_buy(user_id: int, name: str, at_iso: str) -> None:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute(
            "UPDATE characters SET last_buy=?, warn5_sent_for=NULL, ready_sent_for=NULL, forgot_sent_for=NULL WHERE user_id=? AND name=?",
            (at_iso, user_id, name)
        )
        cur.execute("INSERT INTO purchases(user_id, char_name, at) VALUES(?,?,?)", (user_id, name, at_iso))
        c.commit()
        c.close()

async def get_last_purchases(user_id: int, name: str, limit: int = 5) -> List[str]:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute(
            "SELECT at FROM purchases WHERE user_id=? AND char_name=? ORDER BY at DESC LIMIT ?",
            (user_id, name, limit)
        )
        rows = cur.fetchall()
        c.close()
        return [r["at"] for r in rows]

async def admin_stats() -> Dict[str, int]:
    cd = await get_cooldown_sec()
    t = now()

    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS c FROM users")
        users = int(cur.fetchone()["c"])
        cur.execute("SELECT COUNT(*) AS c FROM characters")
        chars = int(cur.fetchone()["c"])
        cur.execute("SELECT last_buy FROM characters WHERE last_buy IS NOT NULL")
        rows = cur.fetchall()
        c.close()

    active_cd = 0
    ready_now = 0
    for r in rows:
        last = from_iso(r["last_buy"])
        if t < last + timedelta(seconds=cd):
            active_cd += 1
        else:
            ready_now += 1

    return {
        "users": users,
        "chars": chars,
        "active_cd": active_cd,
        "ready_now": ready_now,
        "cooldown_min": cd // 60,
    }

async def admin_list_users() -> List[Dict[str, Any]]:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT user_id, username, first_name FROM users ORDER BY user_id DESC")
        rows = cur.fetchall()
        c.close()
        return [{"user_id": int(r["user_id"]), "username": r["username"], "first_name": r["first_name"]} for r in rows]

async def admin_reset_timer(admin_id: int, user_id: int, char_name: str) -> bool:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT 1 FROM characters WHERE user_id=? AND name=?", (user_id, char_name))
        if not cur.fetchone():
            c.close()
            return False
        cur.execute(
            "UPDATE characters SET last_buy=NULL, warn5_sent_for=NULL, ready_sent_for=NULL, forgot_sent_for=NULL WHERE user_id=? AND name=?",
            (user_id, char_name)
        )
        cur.execute(
            "INSERT INTO admin_log(at, admin_id, action) VALUES(?,?,?)",
            (iso(now()), admin_id, f"reset timer user={user_id} char={char_name}")
        )
        c.commit()
        c.close()
        return True

async def admin_last_logs(limit: int = 10) -> List[Dict[str, Any]]:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT at, admin_id, action FROM admin_log ORDER BY id DESC LIMIT ?", (limit,))
        rows = cur.fetchall()
        c.close()
        return [{"at": r["at"], "admin_id": int(r["admin_id"]), "action": r["action"]} for r in rows]

async def scheduler_fetch_rows() -> List[sqlite3.Row]:
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute("""
        SELECT
            u.user_id, u.username, u.first_name,
            u.notify_5m, u.notify_ready, u.notify_forgot,
            c.name AS char_name, c.last_buy,
            c.warn5_sent_for, c.ready_sent_for, c.forgot_sent_for
        FROM characters c
        JOIN users u ON u.user_id = c.user_id
        WHERE c.last_buy IS NOT NULL
        """)
        rows = cur.fetchall()
        c.close()
        return rows

async def scheduler_mark(user_id: int, char_name: str, field: str, last_buy: str) -> None:
    if field not in ("warn5_sent_for", "ready_sent_for", "forgot_sent_for"):
        return
    async with db_lock:
        c = conn()
        cur = c.cursor()
        cur.execute(f"UPDATE characters SET {field}=? WHERE user_id=? AND name=?", (last_buy, user_id, char_name))
        c.commit()
        c.close()

# ================== клавиатуры ==================
def kb_main(uid: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="🛒 Купить карточки", callback_data="m:buy")
    kb.button(text="⏳ Время", callback_data="m:time")
    kb.button(text="👤 Персонажи", callback_data="m:chars")
    kb.button(text="⚙️ Настройки", callback_data="m:settings")
    kb.button(text="📜 История", callback_data="m:history")
    if is_admin(uid):
        kb.button(text="👑 Админка", callback_data="a:panel")
    kb.adjust(2)
    return kb.as_markup()

def kb_back(cb: str = "m:home"):
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Назад", callback_data=cb)
    return kb.as_markup()

def kb_chars_menu(can_add: bool, has_any: bool):
    kb = InlineKeyboardBuilder()
    if can_add:
        kb.button(text="➕ Добавить", callback_data="c:add")
    if has_any:
        kb.button(text="🗑 Удалить", callback_data="c:del_menu")
    kb.button(text="⬅️ Назад", callback_data="m:home")
    kb.adjust(2)
    return kb.as_markup()

def kb_choose_char(prefix: str, chars: List[str], back_cb: str):
    kb = InlineKeyboardBuilder()
    for ch in chars:
        kb.button(text=ch, callback_data=f"{prefix}:{ch}")
    kb.button(text="⬅️ Назад", callback_data=back_cb)
    kb.adjust(2)
    return kb.as_markup()

def kb_settings(s: Dict[str, bool]):
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🔔 За 5 минут: {'Вкл' if s['notify_5m'] else 'Выкл'}", callback_data="s:toggle:notify_5m")
    kb.button(text=f"⏰ Готово: {'Вкл' if s['notify_ready'] else 'Выкл'}", callback_data="s:toggle:notify_ready")
    kb.button(text=f"⚠️ Забыл: {'Вкл' if s['notify_forgot'] else 'Выкл'}", callback_data="s:toggle:notify_forgot")
    kb.button(text="⬅️ Назад", callback_data="m:home")
    kb.adjust(1)
    return kb.as_markup()

def kb_admin_panel():
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Статистика", callback_data="a:stats")
    kb.button(text="♻️ Сброс таймера", callback_data="a:reset_users:0")
    kb.button(text="⏱ Смена КД", callback_data="a:cd_menu")
    kb.button(text="📢 Рассылка", callback_data="a:broadcast")
    kb.button(text="🧾 Логи", callback_data="a:logs")
    kb.button(text="⬅️ Назад", callback_data="m:home")
    kb.adjust(2)
    return kb.as_markup()

def kb_admin_cd_menu(cur_sec: int):
    kb = InlineKeyboardBuilder()
    opts = [("30 минут", 1800), ("60 минут", 3600), ("120 минут", 7200)]
    for label, sec in opts:
        mark = " ✅" if sec == cur_sec else ""
        kb.button(text=f"{label}{mark}", callback_data=f"a:set_cd:{sec}")
    kb.button(text="⬅️ Назад", callback_data="a:panel")
    kb.adjust(1)
    return kb.as_markup()

def kb_admin_users_page(users: List[Dict[str, Any]], page: int, page_size: int = 5):
    kb = InlineKeyboardBuilder()
    total_pages = max(1, (len(users) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))

    start = page * page_size
    chunk = users[start:start + page_size]

    for u in chunk:
        uid = u["user_id"]
        label = user_title(uid, u.get("username"), u.get("first_name"))
        kb.button(text=f"👤 {label} | {uid}", callback_data=f"a:reset_pick_user:{uid}")

    kb.adjust(1)

    nav = InlineKeyboardBuilder()
    if page > 0:
        nav.button(text="⬅️", callback_data=f"a:reset_users:{page - 1}")
    nav.button(text=f"{page + 1} / {total_pages}", callback_data="noop")
    if page < total_pages - 1:
        nav.button(text="➡️", callback_data=f"a:reset_users:{page + 1}")
    nav.adjust(3)

    for row in nav.export():
        kb.row(*row)

    kb.row(*[InlineKeyboardBuilder().button(text="⬅️ Назад", callback_data="a:panel").export()[0][0]])
    return kb.as_markup()

def kb_confirm_reset(uid: int, ch: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить сброс", callback_data=f"a:reset_do:{uid}:{ch}")
    kb.button(text="❌ Отмена", callback_data="a:panel")
    kb.adjust(1)
    return kb.as_markup()

def kb_broadcast_cancel():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Отмена", callback_data="a:panel")
    return kb.as_markup()

# ================== fsm ==================
class AddChar(StatesGroup):
    waiting_name = State()

class Broadcast(StatesGroup):
    waiting_text = State()

# ================== noop ==================
@dp.callback_query(F.data == "noop")
async def noop(call: CallbackQuery):
    await call.answer()

# ================== команды ==================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    await ensure_user(
        message.from_user.id,
        message.from_user.username,
        message.from_user.first_name
    )

    try:
        await message.answer(
            "🎮 <b>Малиновка РП — Карточки</b>\n\n"
            "Бот успешно запущен и готов к работе.\n"
            "Добавьте персонажей и отмечайте покупки.",
            reply_markup=kb_main(message.from_user.id)
        )
    except TelegramForbiddenError:
        return

@dp.message(Command("help"))
async def cmd_help(message: Message):
    await ensure_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    name = user_title(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await message.answer(
        f"{name}, добро пожаловать в меню поддержки!\n\n"
        "Функционал бота:\n"
        "• /time — Показать КД по всем персонажам и время до следующей покупки.\n"
        "• /buy — Зафиксировать покупку карточек.\n"
        "• /start — Открыть главное меню.\n\n"
        "Кнопки:\n"
        "• «Купить карточки» — Выбор персонажа и фиксация покупки.\n"
        "• «Время» — Статус КД.\n"
        "• «Персонажи» — Добавить/удалить (до 3).\n"
        "• «Настройки» — Включить/выключить уведомления.\n"
        "• «История» — Последние покупки по персонажам.",
        reply_markup=kb_main(message.from_user.id)
    )

@dp.message(Command("time"))
async def cmd_time(message: Message):
    await ensure_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await show_time(message.from_user.id, message)

@dp.message(Command("buy"))
async def cmd_buy(message: Message):
    await ensure_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await open_buy_menu(message.from_user.id, message)

# ================== главное меню ==================
@dp.callback_query(F.data == "m:home")
async def m_home(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)
    await safe_edit(call.message, "Главное меню.", kb_main(call.from_user.id))
    await call.answer()

# ================== персонажи ==================
@dp.callback_query(F.data == "m:chars")
async def m_chars(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    chars = await list_characters(call.from_user.id)
    text = "👤 <b>Ваши персонажи</b>\n\n"
    if not chars:
        text += "Персонажей нет. Нажмите «Добавить»."
    else:
        text += f"Количество: {len(chars)}/{MAX_CHARACTERS}\n\n"
        for ch in chars:
            text += f"• {ch}\n"

    await safe_edit(call.message, text, kb_chars_menu(len(chars) < MAX_CHARACTERS, len(chars) > 0))
    await call.answer()

@dp.callback_query(F.data == "c:add")
async def c_add(call: CallbackQuery, state: FSMContext):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    chars = await list_characters(call.from_user.id)
    if len(chars) >= MAX_CHARACTERS:
        await call.answer("Лимит персонажей: 3.", show_alert=True)
        return

    await state.set_state(AddChar.waiting_name)
    await safe_edit(
        call.message,
        "Введите имя персонажа в формате <b>Имя_Фамилия</b>.\nПример: <code>John_Smith</code>.",
        kb_back("m:chars")
    )
    await call.answer()

@dp.message(AddChar.waiting_name)
async def add_char_name(message: Message, state: FSMContext):
    await ensure_user(message.from_user.id, message.from_user.username, message.from_user.first_name)

    name = (message.text or "").strip()
    ok, msg = await add_character(message.from_user.id, name)
    if not ok:
        await message.answer(f"❌ {msg}\nПопробуйте ещё раз.")
        return

    await state.clear()
    await message.answer(f"✅ Персонаж <b>{name}</b> добавлен.", reply_markup=kb_main(message.from_user.id))

@dp.callback_query(F.data == "c:del_menu")
async def c_del_menu(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    chars = await list_characters(call.from_user.id)
    if not chars:
        await call.answer("Удалять нечего.", show_alert=True)
        return

    await safe_edit(call.message, "Выберите персонажа для удаления.", kb_choose_char("c:del", chars, "m:chars"))
    await call.answer()

@dp.callback_query(F.data.startswith("c:del:"))
async def c_del_do(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    ch = call.data.split("c:del:", 1)[1]
    ok = await delete_character(call.from_user.id, ch)
    if ok:
        await safe_edit(call.message, f"🗑 Персонаж <b>{ch}</b> удалён.", kb_back("m:chars"))
    else:
        await call.answer("Персонаж не найден.", show_alert=True)

# ================== покупка ==================
async def open_buy_menu(user_id: int, target: Message | CallbackQuery):
    chars = await list_characters(user_id)
    if not chars:
        if isinstance(target, Message):
            await target.answer("Сначала добавьте персонажа в разделе «Персонажи».", reply_markup=kb_main(user_id))
        else:
            await target.answer("Сначала добавьте персонажа.", show_alert=True)
        return

    markup = kb_choose_char("b", chars, "m:home")
    if isinstance(target, Message):
        await target.answer("Выберите персонажа для фиксации покупки.", reply_markup=markup)
    else:
        await safe_edit(target.message, "Выберите персонажа для фиксации покупки.", markup)

@dp.callback_query(F.data == "m:buy")
async def m_buy(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)
    await open_buy_menu(call.from_user.id, call)
    await call.answer()

@dp.callback_query(F.data.startswith("b:"))
async def buy_on_char(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    ch = call.data.split("b:", 1)[1]
    row = await get_char_row(call.from_user.id, ch)
    if not row:
        await call.answer("Персонаж не найден.", show_alert=True)
        return

    cd = await get_cooldown_sec()
    t = now()

    last_raw = row["last_buy"]
    if last_raw:
        last_dt = from_iso(last_raw)
        ready_dt = last_dt + timedelta(seconds=cd)
        if t < ready_dt:
            await call.answer(f"КД ещё не прошло: {fmt_td(ready_dt - t)}.", show_alert=True)
            return

    at_iso = iso(t)
    await set_buy(call.from_user.id, ch, at_iso)

    await safe_edit(
        call.message,
        "✅ <b>Покупка зафиксирована</b>\n\n"
        f"Персонаж: <b>{ch}</b>\n"
        f"Дата: {t.strftime('%Y-%m-%d %H:%M:%S')}.",
        kb_main(call.from_user.id)
    )
    await call.answer()

# ================== время ==================
async def show_time(user_id: int, target: Message | CallbackQuery):
    cd = await get_cooldown_sec()
    t = now()
    chars = await list_characters(user_id)

    if not chars:
        text = "У вас нет персонажей. Добавьте их в разделе «Персонажи»."
        if isinstance(target, Message):
            await target.answer(text, reply_markup=kb_main(user_id))
        else:
            await safe_edit(target.message, text, kb_main(user_id))
        return

    text = "⏳ <b>Статус покупок</b>\n\n"
    for ch in chars:
        row = await get_char_row(user_id, ch)
        last_raw = row["last_buy"] if row else None

        if not last_raw:
            text += f"• <b>{ch}</b> — ❌ Покупок не было.\n"
            continue

        last_dt = from_iso(last_raw)
        ready_dt = last_dt + timedelta(seconds=cd)
        text += f"• <b>{ch}</b>\n"
        text += f"  Покупка: {last_dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
        if t >= ready_dt:
            text += "  Повторная покупка доступна: ✅ Уже можно.\n"
        else:
            text += f"  Повторная покупка доступна через: ⏳ {fmt_td(ready_dt - t)}.\n"

    if isinstance(target, Message):
        await target.answer(text, reply_markup=kb_main(user_id))
    else:
        await safe_edit(target.message, text, kb_main(user_id))

@dp.callback_query(F.data == "m:time")
async def m_time(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)
    await show_time(call.from_user.id, call)
    await call.answer()

# ================== история ==================
@dp.callback_query(F.data == "m:history")
async def m_history(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    chars = await list_characters(call.from_user.id)
    if not chars:
        await safe_edit(call.message, "История пуста: у вас нет персонажей.", kb_main(call.from_user.id))
        await call.answer()
        return

    text = "📜 <b>История покупок</b>\n\n"
    for ch in chars:
        hist = await get_last_purchases(call.from_user.id, ch, limit=5)
        text += f"<b>{ch}</b>:\n"
        if not hist:
            text += "• Нет записей.\n\n"
            continue
        for s in hist:
            dt = from_iso(s)
            text += f"• {dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
        text += "\n"

    await safe_edit(call.message, text, kb_main(call.from_user.id))
    await call.answer()

# ================== настройки ==================
@dp.callback_query(F.data == "m:settings")
async def m_settings(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    s = await get_settings(call.from_user.id)
    await safe_edit(
        call.message,
        "⚙️ <b>Настройки</b>\n\nВключайте или выключайте уведомления.",
        kb_settings(s)
    )
    await call.answer()

@dp.callback_query(F.data.startswith("s:toggle:"))
async def s_toggle(call: CallbackQuery):
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await ensure_user(call.from_user.id, call.from_user.username, call.from_user.first_name)

    key = call.data.split("s:toggle:", 1)[1]
    await toggle_setting(call.from_user.id, key)

    s = await get_settings(call.from_user.id)
    await safe_edit(
        call.message,
        "⚙️ <b>Настройки</b>\n\nВключайте или выключайте уведомления.",
        kb_settings(s)
    )
    await call.answer("Готово.", show_alert=False)

# ================== админка ==================
@dp.callback_query(F.data == "a:panel")
async def a_panel(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    await safe_edit(call.message, "👑 <b>Админ-панель</b>", kb_admin_panel())
    await call.answer()

@dp.callback_query(F.data == "a:stats")
async def a_stats(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    st = await admin_stats()
    await safe_edit(
        call.message,
        "📊 <b>Статистика</b>\n\n"
        f"Пользователей: {st['users']}\n"
        f"Персонажей: {st['chars']}\n"
        f"Активных КД: {st['active_cd']}\n"
        f"Уже доступно: {st['ready_now']}\n"
        f"КД сейчас: {st['cooldown_min']} минут.",
        kb_admin_panel()
    )
    await call.answer()

@dp.callback_query(F.data == "a:cd_menu")
async def a_cd_menu(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return
    cur = await get_cooldown_sec()
    await safe_edit(
        call.message,
        "⏱ <b>Смена КД</b>\n\nВыберите новое значение.",
        kb_admin_cd_menu(cur)
    )
    await call.answer()

@dp.callback_query(F.data.startswith("a:set_cd:"))
async def a_set_cd(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    sec = int(call.data.split("a:set_cd:", 1)[1])
    await set_cooldown_sec(call.from_user.id, sec)
    cur = await get_cooldown_sec()

    await safe_edit(
        call.message,
        "⏱ <b>Смена КД</b>\n\nВыберите новое значение.",
        kb_admin_cd_menu(cur)
    )
    await call.answer("КД изменён.", show_alert=True)

@dp.callback_query(F.data.startswith("a:reset_users:"))
async def a_reset_users(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    page = int(call.data.split("a:reset_users:", 1)[1])
    users = await admin_list_users()
    if not users:
        await safe_edit(call.message, "Пользователей нет.", kb_admin_panel())
        await call.answer()
        return

    await safe_edit(
        call.message,
        "♻️ <b>Сброс таймера</b>\n\nВыберите пользователя.",
        kb_admin_users_page(users, page, page_size=5)
    )
    await call.answer()

@dp.callback_query(F.data.startswith("a:reset_pick_user:"))
async def a_reset_pick_user(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    uid = int(call.data.split("a:reset_pick_user:", 1)[1])
    chars = await list_characters(uid)
    if not chars:
        await safe_edit(call.message, f"У пользователя {uid} нет персонажей.", kb_admin_panel())
        await call.answer()
        return

    await safe_edit(
        call.message,
        f"Выберите персонажа для сброса.\nПользователь: <b>{uid}</b>.",
        kb_choose_char(f"a:reset_pick_char:{uid}", chars, "a:panel")
    )
    await call.answer()

@dp.callback_query(F.data.startswith("a:reset_pick_char:"))
async def a_reset_pick_char(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    rest = call.data.split("a:reset_pick_char:", 1)[1]
    uid_str, ch = rest.split(":", 1)
    uid = int(uid_str)

    await safe_edit(
        call.message,
        f"Подтвердите сброс таймера.\n\nПользователь: <b>{uid}</b>\nПерсонаж: <b>{ch}</b>.",
        kb_confirm_reset(uid, ch)
    )
    await call.answer()

# фикс reset_do (не падает на split/int)
@dp.callback_query(F.data.startswith("a:reset_do:"))
async def a_reset_do(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    payload = call.data.replace("a:reset_do:", "")
    uid_str, ch = payload.split(":", 1)

    try:
        uid = int(uid_str)
    except ValueError:
        await call.answer("Ошибка идентификатора пользователя.", show_alert=True)
        return

    ok = await admin_reset_timer(call.from_user.id, uid, ch)
    if ok:
        await safe_edit(
            call.message,
            f"✅ Сброс выполнен.\n\nПользователь: <b>{uid}</b>\nПерсонаж: <b>{ch}</b>.",
            kb_admin_panel()
        )
        await call.answer("Готово.", show_alert=True)
    else:
        await call.answer("Цель не найдена.", show_alert=True)

@dp.callback_query(F.data == "a:logs")
async def a_logs(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    logs = await admin_last_logs(limit=10)
    if not logs:
        text = "🧾 Логи пустые."
    else:
        text = "🧾 <b>Последние действия администратора</b>\n\n"
        for e in logs:
            text += f"• {e['at']} — {e['action']}\n"

    await safe_edit(call.message, text, kb_admin_panel())
    await call.answer()

@dp.callback_query(F.data == "a:broadcast")
async def a_broadcast(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    if not allow_action(call.from_user.id):
        await call.answer("Слишком быстро.", show_alert=False)
        return

    await state.set_state(Broadcast.waiting_text)
    await safe_edit(
        call.message,
        "📢 <b>Рассылка</b>\n\nОтправьте текст одним сообщением.",
        kb_broadcast_cancel()
    )
    await call.answer()

@dp.message(Broadcast.waiting_text)
async def broadcast_send(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Текст пустой. Отправьте сообщение для рассылки.")
        return

    users = await admin_list_users()
    ok = 0
    bad = 0

    for u in users:
        uid = int(u["user_id"])
        try:
            await bot.send_message(uid, f"📢 <b>Сообщение от администратора</b>\n\n{text}")
            ok += 1
            await asyncio.sleep(0.03)
        except Exception:
            bad += 1

    await add_admin_log(message.from_user.id, f"broadcast ok={ok} bad={bad}")
    await state.clear()
    await message.answer(f"Готово. Доставлено: {ok}. Ошибок: {bad}.", reply_markup=kb_main(message.from_user.id))

# ================== уведомления (scheduler) ==================
async def scheduler_loop():
    while True:
        try:
            cd = await get_cooldown_sec()
            rows = await scheduler_fetch_rows()
            t = now()

            for r in rows:
                uid = int(r["user_id"])
                ch = r["char_name"]
                last_buy = r["last_buy"]

                last_dt = from_iso(last_buy)
                ready_dt = last_dt + timedelta(seconds=cd)
                warn_dt = ready_dt - timedelta(seconds=WARN_5_MIN_SEC)
                forgot_dt = ready_dt + timedelta(seconds=FORGOT_AFTER_SEC)

                notify_5m = bool(r["notify_5m"])
                notify_ready = bool(r["notify_ready"])
                notify_forgot = bool(r["notify_forgot"])

                warn_sent_for = r["warn5_sent_for"]
                ready_sent_for = r["ready_sent_for"]
                forgot_sent_for = r["forgot_sent_for"]

                # за 5 минут
                if notify_5m and warn_dt <= t < ready_dt and warn_sent_for != last_buy:
                    try:
                        await bot.send_message(
                            uid,
                            "🔔 <b>Напоминание</b>\n\n"
                            f"Персонаж: <b>{ch}</b>\n"
                            "До покупки осталось 5 минут."
                        )
                        await scheduler_mark(uid, ch, "warn5_sent_for", last_buy)
                    except Exception:
                        pass

                # готово
                if notify_ready and t >= ready_dt and ready_sent_for != last_buy:
                    try:
                        await bot.send_message(
                            uid,
                            "⏰ <b>Готово</b>\n\n"
                            f"Персонаж: <b>{ch}</b>\n"
                            "Вы уже можете купить карточки."
                        )
                        await scheduler_mark(uid, ch, "ready_sent_for", last_buy)
                    except Exception:
                        pass

                # забыл
                if notify_forgot and t >= forgot_dt and forgot_sent_for != last_buy:
                    try:
                        await bot.send_message(
                            uid,
                            "⚠️ <b>Напоминание</b>\n\n"
                            f"Персонаж: <b>{ch}</b>\n"
                            "Похоже, вы забыли купить карточки."
                        )
                        await scheduler_mark(uid, ch, "forgot_sent_for", last_buy)
                    except Exception:
                        pass

        except Exception:
            pass

        await asyncio.sleep(CHECK_INTERVAL_SEC)

# ================== запуск ==================
async def main():
    await db_init()
    print("Бот успешно запущен и готов к работе.")
    asyncio.create_task(scheduler_loop())

    while True:
        try:
            await dp.start_polling(bot)
        except Exception as e:
            print("ошибка сети, повтор через 10 секунд.")
            print(e)
            await asyncio.sleep(10)

if __name__ == "__main__":
    asyncio.run(main())


