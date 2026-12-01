import asyncio
import logging
import random
import secrets
import string
import aiosqlite
import os
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart, CommandObject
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

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

_BOT_USERNAME: str | None = None


async def bot_username() -> str:
    global _BOT_USERNAME
    if _BOT_USERNAME is None:
        _BOT_USERNAME = (await bot.get_me()).username
    return _BOT_USERNAME


class AdminStates(StatesGroup):
    waiting_greeting = State()
    waiting_edit_video_code = State()
    waiting_edit_video = State()
    waiting_broadcast = State()


# ============ БАЗА ============
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS courses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                token TEXT UNIQUE,
                title TEXT,
                from_chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL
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
        await db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('greeting', ?)",
            (DEFAULT_GREETING,)
        )
        await db.commit()

        # Миграция: добавить колонку token, если её нет
        try:
            await db.execute("ALTER TABLE courses ADD COLUMN token TEXT")
            await db.commit()
        except Exception:
            pass

        # Заполнить token для старых курсов
        cur = await db.execute("SELECT id FROM courses WHERE token IS NULL")
        for (cid,) in await cur.fetchall():
            await db.execute(
                "UPDATE courses SET token=? WHERE id=?",
                (secrets.token_urlsafe(16), cid)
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


async def add_course(from_chat_id: int, message_id: int, title: str | None):
    """Возвращает (code, token)."""
    async with aiosqlite.connect(DB_NAME) as db:
        while True:
            code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
            cur = await db.execute("SELECT 1 FROM courses WHERE code=?", (code,))
            if not await cur.fetchone():
                break
        token = secrets.token_urlsafe(16)
        await db.execute(
            "INSERT INTO courses (code, token, title, from_chat_id, message_id) VALUES (?, ?, ?, ?, ?)",
            (code, token, title, from_chat_id, message_id)
        )
        await db.commit()
        return code, token


async def get_course_by_code(code: str):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT id, code, title, from_chat_id, message_id FROM courses WHERE code=?",
            (code.upper(),)
        )
        return await cur.fetchone()


async def get_course_by_token(token: str):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT id, code, title, from_chat_id, message_id FROM courses WHERE token=?",
            (token,)
        )
        return await cur.fetchone()


async def get_course_token_by_code(code: str) -> str | None:
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT token FROM courses WHERE code=?", (code.upper(),))
        row = await cur.fetchone()
        return row[0] if row else None


async def update_course_video(code: str, from_chat_id: int, message_id: int, title: str | None):
    async with aiosqlite.connect(DB_NAME) as db:
        if title is not None:
            await db.execute(
                "UPDATE courses SET from_chat_id=?, message_id=?, title=? WHERE code=?",
                (from_chat_id, message_id, title, code)
            )
        else:
            await db.execute(
                "UPDATE courses SET from_chat_id=?, message_id=? WHERE code=?",
                (from_chat_id, message_id, code)
            )
        await db.commit()


async def give_course_to_user(user_id: int, course_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR IGNORE INTO user_courses (user_id, course_id) VALUES (?, ?)",
            (user_id, course_id)
        )
        await db.commit()


async def get_user_courses(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("""
            SELECT c.id, c.code, c.title, c.from_chat_id, c.message_id
            FROM courses c
            JOIN user_courses uc ON uc.course_id = c.id
            WHERE uc.user_id = ?
            ORDER BY uc.added_at
        """, (user_id,))
        return await cur.fetchall()


# ============ ССЫЛКА НА КУРС ============
async def course_deeplink(token: str) -> str:
    return f"https://t.me/{await bot_username()}?start=course_{token}"


def course_link_kb(link: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 Открыть курс", url=link)]
    ])


# ============ КЛАВИАТУРЫ ============
def start_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📚 Смотреть курсы", callback_data="view_courses")]]
    if user_id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Изменить приветствие", callback_data="ap_edit_greeting")],
        [InlineKeyboardButton(text="🎬 Заменить видео курса", callback_data="ap_edit_video")],
        [InlineKeyboardButton(text="📚 Список курсов", callback_data="ap_list_courses")],
        [InlineKeyboardButton(text="📤 Рассылка", callback_data="ap_broadcast")],
    ])


def back_to_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")]
    ])


# ============ ПОКАЗ КУРСА ============
async def show_course(chat_id: int, user_id: int, index: int, delete_msg: Message | None = None):
    courses = await get_user_courses(user_id)
    if not courses:
        await bot.send_message(chat_id, "У вас нет курсов.")
        return

    index = max(0, min(index, len(courses) - 1))
    course = courses[index]
    total = len(courses)

    nav = []
    if index > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"nav_{index-1}"))
    nav.append(InlineKeyboardButton(text=f"{index+1} / {total}", callback_data="noop"))
    if index < total - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"nav_{index+1}"))
    kb = InlineKeyboardMarkup(inline_keyboard=[nav])

    if delete_msg:
        try:
            await delete_msg.delete()
        except Exception:
            pass

    caption = f"📚 Курс {index+1}/{total}"
    if course[2]:
        caption += f"\n\n{course[2]}"

    try:
        await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=course[3],
            message_id=course[4],
            caption=caption,
            reply_markup=kb,
        )
    except Exception as e:
        logging.error(f"copy_message failed: {e}")
        await bot.send_message(chat_id, "❌ Не удалось отправить видео.")


# ============ ПАНЕЛЬ ============
async def show_admin_panel(chat_id: int, edit_msg: Message | None = None):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT COUNT(*) FROM courses")
        total_courses = (await cur.fetchone())[0]
        cur = await db.execute("SELECT COUNT(*) FROM users")
        total_users = (await cur.fetchone())[0]

    text = (
        "🛠 *Админ-панель*\n\n"
        f"👥 Пользователей: {total_users}\n"
        f"📚 Курсов: {total_courses}\n\n"
        "💡 Чтобы создать новый курс — просто отправьте видео боту.\n"
        "В подписи можно указать название курса.\n\n"
        "Выберите действие:"
    )

    if edit_msg:
        try:
            await edit_msg.edit_text(text, parse_mode="Markdown", reply_markup=admin_panel_kb())
            return
        except Exception:
            pass

    await bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=admin_panel_kb())


# ============ /start с deep link ============
@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    await register_user(message.from_user.id)

    args = command.args or ""
    if args.startswith("course_"):
        token = args[len("course_"):]
        course = await get_course_by_token(token)
        if course:
            await give_course_to_user(message.from_user.id, course[0])
            courses = await get_user_courses(message.from_user.id)
            idx = next((i for i, c in enumerate(courses) if c[0] == course[0]), 0)
            await show_course(message.chat.id, message.from_user.id, idx)
            return
        await message.answer(
            "❌ Ссылка недействительна или устарела.\n\n"
            "Отправьте код курса в чат вручную.",
            reply_markup=start_kb(message.from_user.id)
        )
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


@dp.callback_query(F.data == "ap_edit_greeting")
async def cb_edit_greeting(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_greeting)
    await cb.answer()
    await cb.message.edit_text(
        "✏️ Отправьте новый текст приветствия.\n\n/cancel — отмена",
        reply_markup=back_to_panel_kb()
    )


@dp.callback_query(F.data == "ap_edit_video")
async def cb_edit_video(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_edit_video_code)
    await cb.answer()
    await cb.message.edit_text(
        "🎬 Введите код курса, для которого нужно заменить видео.\n\n/cancel — отмена",
        reply_markup=back_to_panel_kb()
    )


@dp.callback_query(F.data == "ap_list_courses")
async def cb_list_courses(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await cb.answer()

    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT code, title FROM courses ORDER BY id")
        courses = await cur.fetchall()

    if not courses:
        text = "📚 Курсов пока нет.\n\nОтправьте видео, чтобы создать первый курс."
    else:
        text = "📚 *Курсы:*\n\n"
        for code, title in courses:
            text += f"`{code}` — {title or '(без названия)'}\n"

    await cb.message.edit_text(text, parse_mode="Markdown", reply_markup=back_to_panel_kb())


@dp.callback_query(F.data == "ap_broadcast")
async def cb_broadcast(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await cb.answer()
    await cb.message.edit_text(
        "📤 Отправьте сообщение для рассылки всем пользователям.\n\n/cancel — отмена",
        reply_markup=back_to_panel_kb()
    )


# ============ FSM-ХЕНДЛЕРЫ ============
@dp.message(AdminStates.waiting_greeting, F.text)
async def save_greeting(message: Message, state: FSMContext):
    if message.text.startswith("/"):
        await state.clear()
        return
    await set_greeting(message.text)
    await state.clear()
    await message.answer("✅ Приветствие обновлено.")
    await show_admin_panel(message.chat.id)


@dp.message(AdminStates.waiting_edit_video_code, F.text)
async def got_edit_code(message: Message, state: FSMContext):
    if message.text.startswith("/"):
        await state.clear()
        return
    code = message.text.strip().upper()
    course = await get_course_by_code(code)
    if not course:
        await message.answer(
            f"❌ Курс с кодом `{code}` не найден. Введите другой код или /cancel.",
            parse_mode="Markdown", reply_markup=back_to_panel_kb()
        )
        return
    await state.set_state(AdminStates.waiting_edit_video)
    await state.update_data(code=code)
    await message.answer(
        f"Отправьте новое видео для курса `{code}` (или /cancel):",
        parse_mode="Markdown", reply_markup=back_to_panel_kb()
    )


@dp.message(AdminStates.waiting_edit_video, F.video)
async def save_edit_video(message: Message, state: FSMContext):
    data = await state.get_data()
    code = data.get("code")
    await update_course_video(code, message.chat.id, message.message_id, message.caption)
    await state.clear()
    await message.answer(f"✅ Видео для курса `{code}` обновлено.", parse_mode="Markdown")
    await show_admin_panel(message.chat.id)


@dp.message(AdminStates.waiting_edit_video)
async def wrong_edit_video(message: Message):
    await message.answer("⚠️ Нужно отправить видео (или /cancel).", reply_markup=back_to_panel_kb())


@dp.message(AdminStates.waiting_broadcast)
async def do_broadcast(message: Message, state: FSMContext):
    await state.clear()
    users = await get_all_users()
    status = await message.answer(f"📤 Рассылка на {len(users)} пользователей...")
    ok, fail = 0, 0
    for uid in users:
        try:
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=message.chat.id,
                message_id=message.message_id
            )
            ok += 1
        except Exception as e:
            logging.warning(f"Broadcast to {uid} failed: {e}")
            fail += 1
        await asyncio.sleep(0.05)
    await status.edit_text(f"✅ Рассылка завершена.\nУспешно: {ok}, ошибок: {fail}")
    await show_admin_panel(message.chat.id)


# ============ СОЗДАНИЕ КУРСА ============
@dp.message(F.video)
async def handle_admin_video(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Отправлять видео может только админ.")
        return

    code, token = await add_course(message.chat.id, message.message_id, message.caption)

    # 1) Сообщение с кодом (для ручного ввода)
    await message.answer(
        f"✅ Курс создан!\n"
        f"Код для ручного ввода: `{code}`\n"
        f"Название: {message.caption or '—'}",
        parse_mode="Markdown"
    )

    # 2) Готовое сообщение с кнопкой-ссылкой — перешлите его пользователю
    link = await course_deeplink(token)
    await message.answer(
        "👇 Перешлите это сообщение пользователю — код он не увидит:",
    )
    await message.answer(
        f"🎬 *{message.caption or 'Ваш курс'}*",
        parse_mode="Markdown",
        reply_markup=course_link_kb(link)
    )

    await show_admin_panel(message.chat.id)


# ============ CALLBACK'И ПОЛЬЗОВАТЕЛЯ ============
@dp.callback_query(F.data == "view_courses")
async def cb_view_courses(cb: CallbackQuery):
    courses = await get_user_courses(cb.from_user.id)
    if not courses:
        await cb.answer(
            "У вас нет курсов. Отправьте код курса в чат, чтобы получить доступ.",
            show_alert=True
        )
        return
    await cb.answer()
    await show_course(cb.from_user.id, cb.from_user.id, 0, delete_msg=cb.message)


@dp.callback_query(F.data.startswith("nav_"))
async def cb_nav(cb: CallbackQuery):
    try:
        index = int(cb.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await cb.answer()
        return
    await cb.answer()
    await show_course(cb.from_user.id, cb.from_user.id, index, delete_msg=cb.message)


@dp.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


# ============ ВВОД КОДА ПОЛЬЗОВАТЕЛЕМ (вручную) ============
@dp.message(F.text)
async def handle_code(message: Message, state: FSMContext):
    if await state.get_state() is not None:
        return
    if message.text.startswith("/"):
        return

    await register_user(message.from_user.id)
    code = message.text.strip()
    course = await get_course_by_code(code)
    if not course:
        await message.answer("❌ Код не найден. Проверьте правильность ввода.")
        return

    course_id = course[0]
    already = any(c[0] == course_id for c in await get_user_courses(message.from_user.id))
    await give_course_to_user(message.from_user.id, course_id)

    await message.answer("ℹ️ У вас уже есть этот курс. Открываю..." if already
                         else "✅ Курс добавлен! Открываю...")

    courses = await get_user_courses(message.from_user.id)
    idx = next((i for i, c in enumerate(courses) if c[0] == course_id), 0)
    await show_course(message.chat.id, message.from_user.id, idx)


# ============ ЗАПУСК ============
async def main():
    await init_db()
    print("Бот запущен...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Бот остановлен")
