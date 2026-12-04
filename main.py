import asyncio
import html
import logging
import random
import string
import aiosqlite
import os
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, StateFilter
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

# ============ КОНФИГ ============
BOT_TOKEN = os.getenv("TOKEN")
ADMIN_IDS = [690563310, 6113518001]
DB_NAME = "bot.db"
DEFAULT_GREETING = "👋 Привет!\n\nВыберите действие:"

BOT_USERNAME: str | None = None

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# content_type, у которых Telegram не поддерживает caption
NO_CAPTION_TYPES = {"text", "video_note", "sticker", "poll", "dice"}


class AdminStates(StatesGroup):
    waiting_greeting = State()
    waiting_new_course_media = State()   # шаг 1: набор файлов
    waiting_new_course_title = State()   # шаг 2: название
    waiting_edit_media = State()         # замена набора
    waiting_broadcast = State()


# ============ БАЗА ============
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY)")

        # --- миграция старой схемы courses(id, code, title, from_chat_id, message_id) ---
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='courses'"
        )
        courses_exists = await cur.fetchone()

        if courses_exists:
            cur = await db.execute("PRAGMA table_info(courses)")
            cols = [r[1] for r in await cur.fetchall()]
            if "message_id" in cols and "from_chat_id" in cols:
                # старая схема — пересоздаём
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
                        content_type TEXT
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
                content_type TEXT
            )
        """)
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
                "(course_id, from_chat_id, message_id, position, content_type) "
                "VALUES (?, ?, ?, ?, ?)",
                (course_id, m["chat_id"], m["message_id"], pos, m.get("content_type")),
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
                "(course_id, from_chat_id, message_id, position, content_type) "
                "VALUES (?, ?, ?, ?, ?)",
                (course_id, m["chat_id"], m["message_id"], pos, m.get("content_type")),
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
            "SELECT id, code, title FROM courses WHERE code=?", (code.upper(),)
        )
        return await cur.fetchone()


async def get_course_media(course_id: int) -> list[tuple[int, int, str | None]]:
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT from_chat_id, message_id, content_type "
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


async def apply_code_to_user(message: Message, code: str):
    course = await get_course_by_code(code)
    if not course:
        await message.answer("❌ Код не найден. Проверьте правильность ввода.")
        return

    course_id = course[0]
    already = any(c[0] == course_id for c in await get_user_courses(message.from_user.id))
    await give_course_to_user(message.from_user.id, course_id)

    await message.answer(
        "ℹ️ У вас уже есть этот курс. Открываю..." if already
        else "✅ Курс добавлен! Открываю..."
    )

    courses = await get_user_courses(message.from_user.id)
    idx = next((i for i, c in enumerate(courses) if c[0] == course_id), 0)
    await show_course(message.chat.id, message.from_user.id, idx)


def build_course_link_kb(code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 Показать ссылку", callback_data=f"showlink_{code}")]
    ])


def build_nav_kb(index: int, total: int) -> InlineKeyboardMarkup:
    nav = []
    if index > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"nav_{index-1}"))
    nav.append(InlineKeyboardButton(text=f"{index+1} / {total}", callback_data="noop"))
    if index < total - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"nav_{index+1}"))
    return InlineKeyboardMarkup(inline_keyboard=[nav])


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


# ============ ПОКАЗ КУРСА (все файлы) ============
async def show_course(chat_id: int, user_id: int, index: int, delete_msg: Message | None = None):
    courses = await get_user_courses(user_id)
    if not courses:
        await bot.send_message(chat_id, "У вас нет курсов.")
        return

    index = max(0, min(index, len(courses) - 1))
    course_id, code, title = courses[index]
    total = len(courses)

    media = await get_course_media(course_id)
    if not media:
        await bot.send_message(chat_id, "❌ У курса нет содержимого.")
        return

    kb = build_nav_kb(index, total)

    if delete_msg:
        try:
            await delete_msg.delete()
        except Exception:
            pass

    header = f"📚 Курс {index+1}/{total} · файлов: {len(media)}"
    if title:
        max_title_len = max(0, 1024 - len(header) - 2)
        header += "\n\n" + title[:max_title_len]

    total_media = len(media)
    for i, (from_chat_id, message_id, content_type) in enumerate(media):
        is_first = (i == 0)
        is_last = (i == total_media - 1)

        # если первый элемент не поддерживает caption — отправляем заголовок отдельно
        if is_first and content_type in NO_CAPTION_TYPES:
            await bot.send_message(
                chat_id, header,
                reply_markup=kb if is_last else None,
            )
            try:
                await bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    reply_markup=kb if is_last else None,
                )
            except Exception as e:
                logging.error(f"copy_message failed: {e}")
            continue

        kwargs = {}
        if is_first:
            kwargs["caption"] = header
        if is_last:
            kwargs["reply_markup"] = kb

        try:
            await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=from_chat_id,
                message_id=message_id,
                **kwargs,
            )
        except Exception as e:
            logging.error(f"copy_message failed: {e}")
            # не блокируем остальные файлы — просто сообщаем об одной ошибке
            if is_last:
                await bot.send_message(
                    chat_id, "⚠️ Часть файлов не удалось отправить.",
                    reply_markup=kb,
                )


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
        "💡 Нажмите «➕ Добавить курс» — бот пошагово попросит "
        "файлы (можно несколько) и название.\n\n"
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
    await state.set_state(AdminStates.waiting_new_course_media)
    await state.update_data(media=[])
    await cb.answer()
    await cb.message.edit_text(
        "➕ <b>Добавление курса — шаг 1 из 2</b>\n\n"
        "Отправляйте файлы курса по одному (можно много):\n"
        "• 🎬 видео\n"
        "• 📄 документ\n"
        "• 🎧 аудио\n"
        "• 🖼 фото\n\n"
        "Когда закончите — отправьте /done.\n"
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
        "(старые файлы будут удалены):",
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


# ============ FSM: ДОБАВЛЕНИЕ КУРСА — ШАГ 1 (набор файлов) ============
@dp.message(AdminStates.waiting_new_course_media)
async def step1_receive_media(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        await message.answer("⛔ Нет прав.")
        return

    if message.text and message.text.startswith("/"):
        if message.text == "/done":
            data = await state.get_data()
            media = data.get("media", [])
            if not media:
                await message.answer(
                    "⚠️ Вы ещё не отправили ни одного файла. "
                    "Отправьте файл или /cancel."
                )
                return
            await state.set_state(AdminStates.waiting_new_course_title)
            await message.answer(
                f"✅ Принято файлов: {len(media)}.\n\n"
                f"➕ <b>Добавление курса — шаг 2 из 2</b>\n\n"
                f"Отправьте <b>название курса</b> одним сообщением "
                f"или /skip, чтобы оставить без названия.",
                parse_mode="HTML",
                reply_markup=back_to_panel_kb(),
            )
            return
        # /cancel и любые другие команды
        await state.clear()
        await message.answer("Действие отменено.")
        return

    data = await state.get_data()
    media = data.get("media", [])
    media.append({
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "content_type": message.content_type,
    })
    await state.update_data(media=media)

    await message.answer(
        f"✅ Добавлено ({len(media)}). "
        f"Отправьте ещё файл или /done, чтобы закончить."
    )


# ============ FSM: ДОБАВЛЕНИЕ КУРСА — ШАГ 2 (название) ============
@dp.message(AdminStates.waiting_new_course_title)
async def step2_receive_title(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        await message.answer("⛔ Нет прав.")
        return

    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("Действие отменено.")
        return

    data = await state.get_data()
    media = data.get("media", [])

    if not media:
        await state.clear()
        await message.answer("⚠️ Потеряны данные шага 1. Начните заново: /admin.")
        return

    if message.text == "/skip":
        title = None
    else:
        if message.content_type != "text":
            await message.answer("⚠️ Отправьте название обычным текстом или /skip.")
            return
        title = message.text.strip() or None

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


# ============ FSM: ЗАМЕНА СОДЕРЖИМОГО КУРСА ============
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
        f"✅ Добавлено ({len(media)}). "
        f"Отправьте ещё или /done."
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
    courses = await get_user_courses(cb.from_user.id)
    if not courses:
        await cb.answer(
            "У вас нет курсов. Откройте ссылку от админа, чтобы получить доступ.",
            show_alert=True,
        )
        return
    await cb.answer()
    await show_course(cb.message.chat.id, cb.from_user.id, 0, delete_msg=cb.message)


@dp.callback_query(F.data.startswith("nav_"))
async def cb_nav(cb: CallbackQuery):
    try:
        index = int(cb.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await cb.answer()
        return
    await cb.answer()
    await show_course(cb.message.chat.id, cb.from_user.id, index, delete_msg=cb.message)


@dp.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


# ============ ВВОД КОДА ПОЛЬЗОВАТЕЛЕМ (fallback) ============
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
