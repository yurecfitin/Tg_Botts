import asyncio
import html
import json
import logging
import random
import string
from typing import Any, Optional
import os
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import BaseStorage, StorageKey, StateType
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton
)

# ============ КОНФИГ ============
BOT_TOKEN = os.getenv("TOKEN")
ADMIN_IDS = [690563310, 6113518001]
DB_NAME = "bot.db"
DEFAULT_GREETING = "👋 Привет!\n\nВыберите действие:"

BOT_USERNAME: str | None = None

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)

NO_CAPTION_TYPES = {"text", "video_note", "sticker", "poll", "dice"}
CAPTION_LIMIT = 1024


# ============ ПЕРСИСТЕНТНОЕ FSM-ХРАНИЛИЩЕ (SQLite) ============
class SQLiteFSMStorage(BaseStorage):
    """FSM-хранилище на SQLite — переживает перезапуск бота."""

    def __init__(self, db_path: str = DB_NAME):
        self.db_path = db_path
        self._schema_ready = False

    async def _ensure_schema(self):
        if self._schema_ready:
            return
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("""
                CREATE TABLE IF NOT EXISTS fsm_states (
                    bot_id  INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    destiny TEXT NOT NULL DEFAULT 'default',
                    state   TEXT,
                    data    TEXT,
                    PRIMARY KEY (bot_id, chat_id, user_id, destiny)
                )
            """)
            await db.commit()
        self._schema_ready = True

    @staticmethod
    def _state_to_str(state: StateType) -> Optional[str]:
        if state is None:
            return None
        if isinstance(state, State):
            return state.state
        return str(state)

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        await self._ensure_schema()
        state_str = self._state_to_str(state)
        async with aiosqlite.connect(self.db_path) as db:
            # сохраняем текущие data, меняя только state
            cur = await db.execute(
                "SELECT data FROM fsm_states "
                "WHERE bot_id=? AND chat_id=? AND user_id=? AND destiny=?",
                (key.bot_id, key.chat_id, key.user_id, key.destiny),
            )
            row = await cur.fetchone()
            data_json = row[0] if row and row[0] is not None else "{}"
            await db.execute("""
                INSERT INTO fsm_states (bot_id, chat_id, user_id, destiny, state, data)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, chat_id, user_id, destiny) DO UPDATE SET
                    state = excluded.state,
                    data  = excluded.data
            """, (key.bot_id, key.chat_id, key.user_id, key.destiny, state_str, data_json))
            await db.commit()

    async def get_state(self, key: StorageKey) -> Optional[str]:
        await self._ensure_schema()
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "SELECT state FROM fsm_states "
                "WHERE bot_id=? AND chat_id=? AND user_id=? AND destiny=?",
                (key.bot_id, key.chat_id, key.user_id, key.destiny),
            )
            row = await cur.fetchone()
            return row[0] if row and row[0] else None

    async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
        await self._ensure_schema()
        data_json = json.dumps(data, ensure_ascii=False)
        async with aiosqlite.connect(self.db_path) as db:
            # сохраняем текущий state, меняя только data
            cur = await db.execute(
                "SELECT state FROM fsm_states "
                "WHERE bot_id=? AND chat_id=? AND user_id=? AND destiny=?",
                (key.bot_id, key.chat_id, key.user_id, key.destiny),
            )
            row = await cur.fetchone()
            state_str = row[0] if row else None
            await db.execute("""
                INSERT INTO fsm_states (bot_id, chat_id, user_id, destiny, state, data)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, chat_id, user_id, destiny) DO UPDATE SET
                    state = excluded.state,
                    data  = excluded.data
            """, (key.bot_id, key.chat_id, key.user_id, key.destiny, state_str, data_json))
            await db.commit()

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        await self._ensure_schema()
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "SELECT data FROM fsm_states "
                "WHERE bot_id=? AND chat_id=? AND user_id=? AND destiny=?",
                (key.bot_id, key.chat_id, key.user_id, key.destiny),
            )
            row = await cur.fetchone()
            if not row or not row[0]:
                return {}
            try:
                return json.loads(row[0])
            except json.JSONDecodeError:
                return {}

    async def close(self) -> None:
        pass


dp = Dispatcher(storage=SQLiteFSMStorage(DB_NAME))


class AdminStates(StatesGroup):
    waiting_greeting = State()
    waiting_new_course_title = State()
    waiting_new_course_media = State()
    waiting_new_course_media_caption = State()
    waiting_edit_media = State()
    waiting_broadcast = State()


# ============ БАЗА ============
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY)")

        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='courses'"
        )
        courses_exists = await cur.fetchone()

        if courses_exists:
            cur = await db.execute("PRAGMA table_info(courses)")
            cols = [r[1] for r in await cur.fetchall()]
            if "message_id" in cols and "from_chat_id" in cols:
                await db.execute("ALTER TABLE courses RENAME TO courses_old")
                await db.execute("""
                    CREATE TABLE courses (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code TEXT UNIQUE NOT NULL,
                        title TEXT
                    )
                """)
                await db.execute("""
                    CREATE TABLE course_media (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        course_id INTEGER NOT NULL,
                        from_chat_id INTEGER NOT NULL,
                        message_id INTEGER NOT NULL,
                        position INTEGER NOT NULL DEFAULT 0,
                        content_type TEXT,
                        caption TEXT
                    )
                """)
                await db.execute(
                    "INSERT INTO courses (id, code, title) "
                    "SELECT id, code, title FROM courses_old"
                )
                await db.execute("""
                    INSERT INTO course_media (course_id, from_chat_id, message_id, position, content_type)
                    SELECT id, from_chat_id, message_id, 0, 'video' FROM courses_old
                """)
                await db.execute("DROP TABLE courses_old")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS courses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                title TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_media (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                course_id INTEGER NOT NULL,
                from_chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                content_type TEXT,
                caption TEXT
            )
        """)

        cur = await db.execute("PRAGMA table_info(course_media)")
        cols = [r[1] for r in await cur.fetchall()]
        if "caption" not in cols:
            await db.execute("ALTER TABLE course_media ADD COLUMN caption TEXT")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_courses (
                user_id INTEGER NOT NULL,
                course_id INTEGER NOT NULL,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, course_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        # таблица FSM-состояний (создаётся ещё и в SQLiteFSMStorage)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS fsm_states (
                bot_id  INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                destiny TEXT NOT NULL DEFAULT 'default',
                state   TEXT,
                data    TEXT,
                PRIMARY KEY (bot_id, chat_id, user_id, destiny)
            )
        """)
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('greeting', ?)",
            (DEFAULT_GREETING,)
        )
        await db.commit()


async def register_user(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        await db.commit()


async def get_all_users() -> list[int]:
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT user_id FROM users")
        return [r[0] for r in await cur.fetchall()]


async def get_greeting() -> str:
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT value FROM settings WHERE key='greeting'")
        row = await cur.fetchone()
        return row[0] if row else DEFAULT_GREETING


async def set_greeting(text: str):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('greeting', ?)", (text,)
        )
        await db.commit()


async def add_course_with_media(title: str | None, media: list[dict]) -> str:
    async with aiosqlite.connect(DB_NAME) as db:
        while True:
            code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
            cur = await db.execute("SELECT 1 FROM courses WHERE code=?", (code,))
            if not await cur.fetchone():
                break
        cur = await db.execute(
            "INSERT INTO courses (code, title) VALUES (?, ?)", (code, title)
        )
        course_id = cur.lastrowid
        for pos, m in enumerate(media):
            await db.execute(
                "INSERT INTO course_media "
                "(course_id, from_chat_id, message_id, position, content_type, caption) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    course_id, m["chat_id"], m["message_id"], pos,
                    m.get("content_type"), m.get("caption"),
                ),
            )
        await db.commit()
        return code


async def replace_course_media(code: str, media: list[dict]) -> bool:
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT id FROM courses WHERE code=?", (code,))
        row = await cur.fetchone()
        if not row:
            return False
        course_id = row[0]
        await db.execute("DELETE FROM course_media WHERE course_id=?", (course_id,))
        for pos, m in enumerate(media):
            await db.execute(
                "INSERT INTO course_media "
                "(course_id, from_chat_id, message_id, position, content_type, caption) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    course_id, m["chat_id"], m["message_id"], pos,
                    m.get("content_type"), m.get("caption"),
                ),
            )
        await db.commit()
        return True


async def delete_course(course_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("DELETE FROM user_courses WHERE course_id=?", (course_id,))
        await db.execute("DELETE FROM course_media WHERE course_id=?", (course_id,))
        await db.execute("DELETE FROM courses WHERE id=?", (course_id,))
        await db.commit()


async def get_course_by_code(code: str):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT id, code, title FROM courses WHERE code=?",
            (code.upper(),),
        )
        return await cur.fetchone()


async def get_course_media(course_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT from_chat_id, message_id, content_type, caption "
            "FROM course_media WHERE course_id=? ORDER BY position",
            (course_id,),
        )
        return await cur.fetchall()


async def give_course_to_user(user_id: int, course_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR IGNORE INTO user_courses (user_id, course_id) VALUES (?, ?)",
            (user_id, course_id),
        )
        await db.commit()


async def get_user_courses(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("""
            SELECT c.id, c.code, c.title
            FROM courses c
            JOIN user_courses uc ON uc.course_id = c.id
            WHERE uc.user_id = ?
            ORDER BY uc.added_at
        """, (user_id,))
        return await cur.fetchall()


async def user_has_course(user_id: int, course_id: int) -> bool:
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT 1 FROM user_courses WHERE user_id=? AND course_id=?",
            (user_id, course_id),
        )
        return (await cur.fetchone()) is not None


async def get_all_courses_with_counts():
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("""
            SELECT c.id, c.code, c.title, COUNT(m.id) AS cnt
            FROM courses c
            LEFT JOIN course_media m ON m.course_id = c.id
            GROUP BY c.id
            ORDER BY c.id
        """)
        return await cur.fetchall()


# ============ ХЕЛПЕРЫ ============
def course_link(code: str) -> str:
    return f"https://t.me/{BOT_USERNAME}?start={code}"


def build_course_caption(title: str | None, media_caption: str | None) -> str | None:
    parts = []
    if title:
        parts.append(f"📚 <b>{html.escape(title)}</b>")
    if media_caption:
        parts.append(html.escape(media_caption))
    if not parts:
        return None
    text = "\n\n".join(parts)
    if len(text) > CAPTION_LIMIT:
        text = text[:CAPTION_LIMIT - 3] + "…"
    return text


async def apply_code_to_user(message: Message, code: str):
    course = await get_course_by_code(code)
    if not course:
        await message.answer("❌ Код не найден. Проверьте правильность ввода.")
        return

    course_id = course[0]
    already = await user_has_course(message.from_user.id, course_id)
    await give_course_to_user(message.from_user.id, course_id)

    await message.answer(
        "ℹ️ У вас уже есть этот курс. Открываю..." if already
        else "✅ Курс добавлен! Открываю..."
    )

    await show_course_page(message.chat.id, message.from_user.id, course_id, 0)


def build_course_link_kb(code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 Показать ссылку", callback_data=f"showlink_{code}")]
    ])


# ============ КЛАВИАТУРЫ ============
def user_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📚 Смотреть курсы", callback_data="view_courses")]
    ])


def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить курс", callback_data="ap_add_course")],
        [InlineKeyboardButton(text="✏️ Изменить приветствие", callback_data="ap_edit_greeting")],
        [InlineKeyboardButton(text="🎬 Заменить содержимое курса", callback_data="ap_edit_media")],
        [InlineKeyboardButton(text="🗑 Удалить курс", callback_data="ap_delete_course")],
        [InlineKeyboardButton(text="📚 Список курсов", callback_data="ap_list_courses")],
        [InlineKeyboardButton(text="📤 Рассылка", callback_data="ap_broadcast")],
    ])


def back_to_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")]
    ])


def start_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📚 Смотреть курсы", callback_data="view_courses")]]
    if user_id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ============ СПИСОК КУРСОВ ПОЛЬЗОВАТЕЛЯ ============
async def show_course_list(chat_id: int, user_id: int, delete_msg: Message | None = None):
    if delete_msg:
        try:
            await delete_msg.delete()
        except Exception:
            pass

    courses = await get_user_courses(user_id)
    if not courses:
        await bot.send_message(
            chat_id,
            "📚 У вас пока нет курсов.\n\n"
            "Откройте ссылку от администратора, чтобы получить доступ."
        )
        return

    buttons = []
    for cid, code, title in courses:
        label = title or "Без названия"
        if len(label) > 60:
            label = label[:57] + "…"
        buttons.append([InlineKeyboardButton(text=f"📖 {label}", callback_data=f"oc_{cid}")])

    await bot.send_message(
        chat_id,
        "📚 <b>Ваши курсы</b>\n\nВыберите курс:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


# ============ ПОКАЗ КУРСА ============
async def show_course_page(
    chat_id: int,
    user_id: int,
    course_id: int,
    media_idx: int,
    delete_msg: Message | None = None,
):
    if not await user_has_course(user_id, course_id):
        await bot.send_message(chat_id, "❌ У вас нет доступа к этому курсу.")
        return

    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT code, title FROM courses WHERE id=?", (course_id,)
        )
        row = await cur.fetchone()
    if not row:
        await bot.send_message(chat_id, "❌ Курс не найден.")
        return
    code, title = row

    media = await get_course_media(course_id)
    if not media:
        await bot.send_message(chat_id, "❌ У курса нет содержимого.")
        return

    media_idx = max(0, min(media_idx, len(media) - 1))
    total_media = len(media)
    from_chat_id, message_id, content_type, media_caption = media[media_idx]

    if delete_msg:
        try:
            await delete_msg.delete()
        except Exception:
            pass

    nav = []
    if media_idx > 0:
        nav.append(InlineKeyboardButton(
            text="◀️", callback_data=f"pg_{course_id}_{media_idx-1}"
        ))
    else:
        nav.append(InlineKeyboardButton(text="◀️", callback_data="noop"))

    nav.append(InlineKeyboardButton(
        text=f"{media_idx+1}/{total_media}", callback_data="noop"
    ))

    if media_idx < total_media - 1:
        nav.append(InlineKeyboardButton(
            text="▶️", callback_data=f"pg_{course_id}_{media_idx+1}"
        ))
    else:
        nav.append(InlineKeyboardButton(text="▶️", callback_data="noop"))

    kb = InlineKeyboardMarkup(inline_keyboard=[
        nav,
        [InlineKeyboardButton(text="📚 Все курсы", callback_data="view_courses")],
    ])

    caption = build_course_caption(title, media_caption)
    can_caption = content_type not in NO_CAPTION_TYPES

    if caption and not can_caption:
        try:
            await bot.send_message(chat_id, caption, parse_mode="HTML")
        except Exception as e:
            logging.warning(f"caption send failed: {e}")
        caption = None

    kwargs = {"reply_markup": kb}
    if caption:
        kwargs["caption"] = caption
        kwargs["parse_mode"] = "HTML"

    try:
        await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=from_chat_id,
            message_id=message_id,
            **kwargs,
        )
    except Exception as e:
        logging.error(f"copy_message failed: {e}")
        await bot.send_message(chat_id, "❌ Не удалось отправить файл.", reply_markup=kb)


# ============ ПАНЕЛЬ ============
async def show_admin_panel(chat_id: int, edit_msg: Message | None = None):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT COUNT(*) FROM courses")
        total_courses = (await cur.fetchone())[0]
        cur = await db.execute("SELECT COUNT(*) FROM course_media")
        total_media = (await cur.fetchone())[0]
        cur = await db.execute("SELECT COUNT(*) FROM users")
        total_users = (await cur.fetchone())[0]

    text = (
        "🛠 <b>Админ-панель</b>\n\n"
        f"👥 Пользователей: {total_users}\n"
        f"📚 Курсов: {total_courses}\n"
        f"📎 Файлов: {total_media}\n\n"
        "💡 «➕ Добавить курс» — пошагово: название → файлы с описаниями.\n\n"
        "Выберите действие:"
    )

    if edit_msg:
        try:
            await edit_msg.edit_text(text, parse_mode="HTML", reply_markup=admin_panel_kb())
            return
        except Exception:
            pass

    await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=admin_panel_kb())


# ============ /start, /cancel, /admin ============
@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await register_user(message.from_user.id)

    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        await apply_code_to_user(message, parts[1].strip().upper())
        return

    greeting = await get_greeting()
    await message.answer(greeting, reply_markup=start_kb(message.from_user.id))


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено.")


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    await state.clear()
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Нет прав.")
        return
    await show_admin_panel(message.chat.id)


# ============ CALLBACK'И АДМИН-ПАНЕЛИ ============
@dp.callback_query(F.data == "admin_panel")
async def cb_admin_panel(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.clear()
    await cb.answer()
    await show_admin_panel(cb.message.chat.id, edit_msg=cb.message)


@dp.callback_query(F.data == "ap_add_course")
async def cb_add_course(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_new_course_title)
    await state.update_data(title=None, media=[], pending=None)
    await cb.answer()
    await cb.message.edit_text(
        "➕ <b>Добавление курса — шаг 1 из 2</b>\n\n"
        "Отправьте <b>название курса</b> одним сообщением.\n"
        "Или /skip, чтобы оставить без названия.\n\n"
        "/cancel — отмена",
        parse_mode="HTML",
        reply_markup=back_to_panel_kb(),
    )


@dp.callback_query(F.data == "ap_edit_greeting")
async def cb_edit_greeting(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_greeting)
    await cb.answer()
    await cb.message.edit_text(
        "✏️ Отправьте новый текст приветствия.\n\n/cancel — отмена",
        reply_markup=back_to_panel_kb(),
    )


@dp.callback_query(F.data == "ap_edit_media")
async def cb_edit_media(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.clear()
    await cb.answer()

    courses = await get_all_courses_with_counts()
    if not courses:
        await cb.message.edit_text(
            "📚 Курсов пока нет. Нажмите «➕ Добавить курс», чтобы создать первый.",
            reply_markup=back_to_panel_kb(),
        )
        return

    buttons = []
    for cid, code, title, cnt in courses:
        label = f"{code} · {cnt} 📎 — {(title or 'без названия')[:30]}"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"pickcourse_{cid}")])
    buttons.append([InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")])

    await cb.message.edit_text(
        "🎬 Выберите курс, для которого нужно заменить содержимое "
        "(старые файлы будут удалены, название курса сохранится):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("pickcourse_"))
async def cb_pick_course(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return

    try:
        course_id = int(cb.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await cb.answer("Некорректный курс", show_alert=True)
        return

    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT code FROM courses WHERE id=?", (course_id,))
        row = await cur.fetchone()

    if not row:
        await cb.answer("Курс не найден", show_alert=True)
        return

    code = row[0]
    await state.set_state(AdminStates.waiting_edit_media)
    await state.update_data(code=code, media=[])
    await cb.answer()
    await cb.message.edit_text(
        f"Отправляйте новые файлы для курса <code>{code}</code> по одному.\n"
        f"Когда закончите — /done.\n\n/cancel — отмена",
        parse_mode="HTML",
        reply_markup=back_to_panel_kb(),
    )


# ============ УДАЛЕНИЕ КУРСА ============
@dp.callback_query(F.data == "ap_delete_course")
async def cb_delete_course_menu(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.clear()
    await cb.answer()

    courses = await get_all_courses_with_counts()
    if not courses:
        await cb.message.edit_text(
            "📚 Курсов пока нет.", reply_markup=back_to_panel_kb()
        )
        return

    buttons = []
    for cid, code, title, cnt in courses:
        label = f"🗑 {code} · {cnt} 📎 — {(title or 'без названия')[:30]}"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"delcourse_{cid}")])
    buttons.append([InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")])

    await cb.message.edit_text(
        "🗑 Выберите курс для удаления:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("delcourse_"))
async def cb_delete_course_confirm(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return

    try:
        course_id = int(cb.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await cb.answer("Некорректный курс", show_alert=True)
        return

    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT code, title FROM courses WHERE id=?", (course_id,))
        row = await cur.fetchone()
        cur = await db.execute(
            "SELECT COUNT(*) FROM course_media WHERE course_id=?", (course_id,)
        )
        media_count = (await cur.fetchone())[0]

    if not row:
        await cb.answer("Курс не найден", show_alert=True)
        return

    code, title = row
    await cb.answer()

    await cb.message.edit_text(
        f"⚠️ Удалить курс?\n\n"
        f"Код: <code>{code}</code>\n"
        f"Название: {html.escape(title or '(без названия)')}\n"
        f"Файлов: {media_count}\n\n"
        f"<i>Курс будет удалён у всех пользователей. Действие необратимо.</i>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"delconfirm_{course_id}")],
            [InlineKeyboardButton(text="◀️ Отмена", callback_data="ap_delete_course")],
        ]),
    )


@dp.callback_query(F.data.startswith("delconfirm_"))
async def cb_delete_course_do(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return

    try:
        course_id = int(cb.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await cb.answer("Некорректный курс", show_alert=True)
        return

    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT code FROM courses WHERE id=?", (course_id,))
        row = await cur.fetchone()

    if not row:
        await cb.answer("Курс не найден", show_alert=True)
        return

    code = row[0]
    await delete_course(course_id)
    await cb.answer("Курс удалён")
    await cb.message.edit_text(
        f"✅ Курс <code>{code}</code> удалён.",
        parse_mode="HTML",
        reply_markup=back_to_panel_kb(),
    )


@dp.callback_query(F.data == "ap_list_courses")
async def cb_list_courses(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await cb.answer()

    courses = await get_all_courses_with_counts()
    if not courses:
        await cb.message.edit_text(
            "📚 Курсов пока нет.\n\nНажмите «➕ Добавить курс», чтобы создать первый.",
            reply_markup=back_to_panel_kb(),
        )
        return

    text = "📚 <b>Курсы:</b>\n\n"
    for _cid, code, title, cnt in courses:
        text += (
            f"<code>{code}</code> — {html.escape(title or '(без названия)')}\n"
            f"   📎 файлов: {cnt}\n"
            f"   🔗 {course_link(code)}\n\n"
        )

    await cb.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=back_to_panel_kb(),
        disable_web_page_preview=True,
    )


@dp.callback_query(F.data == "ap_broadcast")
async def cb_broadcast(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await cb.answer()
    await cb.message.edit_text(
        "📤 Отправьте сообщение для рассылки всем пользователям.\n\n/cancel — отмена",
        reply_markup=back_to_panel_kb(),
    )


@dp.callback_query(F.data.startswith("showlink_"))
async def cb_show_link(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    code = cb.data.split("_", 1)[1]
    await cb.answer()
    await cb.message.answer(
        f"🔗 Ссылка на курс <code>{code}</code>:\n\n"
        f"<code>{course_link(code)}</code>",
        parse_mode="HTML",
    )


# ============ FSM: ШАГ 1 — НАЗВАНИЕ ============
@dp.message(AdminStates.waiting_new_course_title)
async def step1_title(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        await message.answer("⛔ Нет прав.")
        return

    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("Действие отменено.")
        return

    if message.text == "/skip":
        title = None
    else:
        if message.content_type != "text":
            await message.answer("⚠️ Отправьте название обычным текстом или /skip.")
            return
        title = message.text.strip() or None

    await state.update_data(title=title, media=[], pending=None)
    await state.set_state(AdminStates.waiting_new_course_media)

    await message.answer(
        "✅ Название сохранено.\n\n"
        "➕ <b>Добавление курса — шаг 2 из 2</b>\n\n"
        "Отправляйте файлы курса по одному. После каждого файла бот спросит "
        "его описание.\n"
        "Когда закончите — /done.\n\n/cancel — отмена",
        parse_mode="HTML",
        reply_markup=back_to_panel_kb(),
    )


# ============ FSM: ШАГ 2 — ФАЙЛЫ ============
@dp.message(AdminStates.waiting_new_course_media)
async def step2_media(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        await message.answer("⛔ Нет прав.")
        return

    if message.text and message.text.startswith("/"):
        if message.text == "/done":
            data = await state.get_data()
            media = data.get("media", [])
            title = data.get("title")
            if not media:
                await message.answer(
                    "⚠️ Вы ещё не отправили ни одного файла. "
                    "Отправьте файл или /cancel."
                )
                return

            code = await add_course_with_media(title, media)
            link = course_link(code)
            await state.clear()

            title_text = html.escape(title) if title else "—"
            await message.answer(
                f"✅ <b>Курс создан!</b>\n\n"
                f"Код: <code>{code}</code>\n"
                f"Название: {title_text}\n"
                f"Файлов: {len(media)}\n"
                f"🔗 Ссылка: {link}\n\n"
                f"<i>Перешлите ссылку пользователю — он сразу получит курс.</i>",
                parse_mode="HTML",
                reply_markup=build_course_link_kb(code),
            )
            await show_admin_panel(message.chat.id)
            return
        await state.clear()
        await message.answer("Действие отменено.")
        return

    pending = {
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "content_type": message.content_type,
    }
    await state.update_data(pending=pending)
    await state.set_state(AdminStates.waiting_new_course_media_caption)

    await message.answer(
        "✏️ Отправьте <b>описание к этому файлу</b> одним сообщением "
        "или /skip, если описание не нужно.",
        parse_mode="HTML",
        reply_markup=back_to_panel_kb(),
    )


# ============ FSM: ОПИСАНИЕ К ФАЙЛУ ============
@dp.message(AdminStates.waiting_new_course_media_caption)
async def step2_media_caption(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        await message.answer("⛔ Нет прав.")
        return

    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("Действие отменено.")
        return

    data = await state.get_data()
    pending = data.get("pending")
    if not pending:
        await state.clear()
        await message.answer("⚠️ Потерян файл. Начните заново: /admin.")
        return

    if message.text == "/skip":
        caption = None
    else:
        if message.content_type != "text":
            await message.answer("⚠️ Отправьте описание обычным текстом или /skip.")
            return
        caption = message.text.strip() or None

    pending["caption"] = caption
    media = data.get("media", [])
    media.append(pending)
    await state.update_data(media=media, pending=None)
    await state.set_state(AdminStates.waiting_new_course_media)

    await message.answer(
        f"✅ Файл добавлен (всего: {len(media)}).\n"
        f"Отправьте следующий файл или /done, чтобы закончить.",
        reply_markup=back_to_panel_kb(),
    )


# ============ FSM: ЗАМЕНА СОДЕРЖИМОГО ============
@dp.message(AdminStates.waiting_edit_media)
async def step_edit_media(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        await message.answer("⛔ Нет прав.")
        return

    data = await state.get_data()
    code = data.get("code")

    if message.text and message.text.startswith("/"):
        if message.text == "/done":
            media = data.get("media", [])
            if not media:
                await message.answer(
                    "⚠️ Вы ещё не отправили ни одного файла. "
                    "Отправьте файл или /cancel."
                )
                return
            if not code:
                await state.clear()
                await message.answer("⚠️ Потерян код курса. Начните заново: /admin.")
                return
            ok = await replace_course_media(code, media)
            await state.clear()
            if not ok:
                await message.answer("❌ Курс не найден. Возможно, он уже удалён.")
                await show_admin_panel(message.chat.id)
                return
            await message.answer(
                f"✅ Содержимое курса <code>{code}</code> обновлено "
                f"(файлов: {len(media)}).\n"
                f"🔗 Ссылка: {course_link(code)}",
                parse_mode="HTML",
                reply_markup=build_course_link_kb(code),
            )
            await show_admin_panel(message.chat.id)
            return
        await state.clear()
        await message.answer("Действие отменено.")
        return

    media = data.get("media", [])
    media.append({
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "content_type": message.content_type,
    })
    await state.update_data(media=media)

    await message.answer(
        f"✅ Добавлено ({len(media)}). Отправьте ещё или /done."
    )


# ============ FSM: ПРИВЕТСТВИЕ И РАССЫЛКА ============
@dp.message(AdminStates.waiting_greeting, F.text)
async def save_greeting(message: Message, state: FSMContext):
    if message.text.startswith("/"):
        await state.clear()
        await message.answer("Действие отменено.")
        return
    await set_greeting(message.text)
    await state.clear()
    await message.answer("✅ Приветствие обновлено.")
    await show_admin_panel(message.chat.id)


@dp.message(AdminStates.waiting_broadcast)
async def do_broadcast(message: Message, state: FSMContext):
    if message.text and message.text.startswith("/") and message.text != "/cancel":
        await message.answer("Отправьте сообщение для рассылки или /cancel.")
        return

    await state.clear()
    users = await get_all_users()
    status = await message.answer(f"📤 Рассылка на {len(users)} пользователей...")
    ok, fail = 0, 0
    for uid in users:
        try:
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            ok += 1
        except Exception as e:
            logging.warning(f"Broadcast to {uid} failed: {e}")
            fail += 1
        await asyncio.sleep(0.05)
    await status.edit_text(f"✅ Рассылка завершена.\nУспешно: {ok}, ошибок: {fail}")
    await show_admin_panel(message.chat.id)


# ============ CALLBACK'И ПОЛЬЗОВАТЕЛЯ ============
@dp.callback_query(F.data == "view_courses")
async def cb_view_courses(cb: CallbackQuery):
    await cb.answer()
    await show_course_list(cb.message.chat.id, cb.from_user.id, delete_msg=cb.message)


@dp.callback_query(F.data.startswith("oc_"))
async def cb_open_course(cb: CallbackQuery):
    try:
        course_id = int(cb.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await cb.answer()
        return

    if not await user_has_course(cb.from_user.id, course_id):
        await cb.answer("⛔ У вас нет доступа к этому курсу", show_alert=True)
        return

    await cb.answer()
    await show_course_page(
        cb.message.chat.id, cb.from_user.id, course_id, 0, delete_msg=cb.message
    )


@dp.callback_query(F.data.startswith("pg_"))
async def cb_page(cb: CallbackQuery):
    try:
        _, ci, mi = cb.data.split("_")
        course_id = int(ci)
        media_idx = int(mi)
    except (ValueError, IndexError):
        await cb.answer()
        return

    if not await user_has_course(cb.from_user.id, course_id):
        await cb.answer("⛔ У вас нет доступа к этому курсу", show_alert=True)
        return

    await cb.answer()
    await show_course_page(
        cb.message.chat.id, cb.from_user.id, course_id, media_idx, delete_msg=cb.message
    )


@dp.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


# ============ ВВОД КОДА ПОЛЬЗОВАТЕЛЕМ ============
@dp.message(F.text, StateFilter(None))
async def handle_code(message: Message, state: FSMContext):
    if message.text.startswith("/"):
        return
    await register_user(message.from_user.id)
    await apply_code_to_user(message, message.text.strip().upper())


# ============ ЗАПУСК ============
async def main():
    global BOT_USERNAME
    await init_db()
    me = await bot.get_me()
    BOT_USERNAME = me.username
    print(f"Бот запущен: @{BOT_USERNAME}")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Бот остановлен")
