# bot.py — aiogram v3 (polling) + APScheduler + SQLite
# Запуск как фоновый worker на Render (не засыпает)

import os
import re
import asyncio
from collections import defaultdict
from datetime import datetime
from typing import List, Tuple

import aiosqlite
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

# ---------- ENV ----------
# Render: укажи переменную API_TOKEN в Settings → Environment
API_TOKEN = (
    os.getenv("API_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")  # на всякий случай поддержим старое имя
)
if not API_TOKEN:
    raise RuntimeError(
        "API_TOKEN (или TELEGRAM_TOKEN) не задан. "
        "Добавь переменную окружения в Render → Environment."
    )

TZ_NAME = os.getenv("TZ_NAME", "Europe/Moscow")

# ---------- CORE ----------
bot = Bot(API_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
scheduler = AsyncIOScheduler(timezone=TZ_NAME)
DB_PATH = os.getenv("DB_PATH", "planner.db")

# ---------- STATES ----------
class AddGoal(StatesGroup):
    waiting_text = State()

class SetReminder(StatesGroup):
    waiting_time = State()

# ---------- DB ----------
async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                text TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS progress (
                user_id INTEGER NOT NULL,
                goal_id INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, goal_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                user_id INTEGER PRIMARY KEY,
                time TEXT NOT NULL -- 'HH:MM'
            )
        """)
        await db.commit()

async def ensure_user(db, user_id: int):
    await db.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))

async def add_goal_db(user_id: int, text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await ensure_user(db, user_id)
        await db.execute("INSERT INTO goals(user_id, text) VALUES (?, ?)", (user_id, text))
        await db.commit()

async def get_goals_db(user_id: int) -> List[Tuple[int, str]]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, text FROM goals WHERE user_id = ? ORDER BY id", (user_id,))
        rows = await cur.fetchall()
        return [(r[0], r[1]) for r in rows]

async def clear_goals_db(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM goals WHERE user_id = ?", (user_id,))
        await db.execute("DELETE FROM progress WHERE user_id = ?", (user_id,))
        await db.commit()

async def mark_done_db(user_id: int, goal_id: int) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT text FROM goals WHERE id = ? AND user_id = ?", (goal_id, user_id))
        row = await cur.fetchone()
        if not row:
            return None
        text = row[0]
        await db.execute("""
            INSERT INTO progress(user_id, goal_id, count) VALUES (?, ?, 1)
            ON CONFLICT(user_id, goal_id) DO UPDATE SET count = count + 1
        """, (user_id, goal_id))
        await db.commit()
        return text

async def get_report_db(user_id: int) -> List[Tuple[str, int]]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            SELECT g.text, COALESCE(p.count, 0) as c
            FROM goals g
            LEFT JOIN progress p ON p.goal_id = g.id AND p.user_id = g.user_id
            WHERE g.user_id = ?
            ORDER BY g.id
        """, (user_id,))
        rows = await cur.fetchall()
        return [(r[0], r[1]) for r in rows]

async def set_user_reminder_time(user_id: int, time_str: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await ensure_user(db, user_id)
        await db.execute("""
            INSERT INTO reminders(user_id, time) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET time = excluded.time
        """, (user_id, time_str))
        await db.commit()

async def get_all_reminders() -> List[Tuple[int, str]]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id, time FROM reminders")
        return await cur.fetchall()

# ---------- UI ----------
def main_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить цель", callback_data="addgoal")],
        [InlineKeyboardButton(text="📋 Список целей", callback_data="goals")],
        [InlineKeyboardButton(text="✅ Отметить выполненную", callback_data="done_menu")],
        [InlineKeyboardButton(text="📊 Отчёт", callback_data="report")],
        [InlineKeyboardButton(text="🧹 Очистить цели", callback_data="clear_goals")],
        [InlineKeyboardButton(text="⏰ Напоминания", callback_data="setreminder")],
    ])

def goals_inline_kb(goals: List[Tuple[int, str]]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"{i+1}. {text}", callback_data="noop")]
            for i, (_, text) in enumerate(goals)]
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def done_inline_kb(goals: List[Tuple[int, str]]) -> InlineKeyboardMarkup:
    rows = []
    for i, (gid, text) in enumerate(goals):
        label = f"{i+1}. {text[:40]}{'…' if len(text)>40 else ''}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"done:{gid}")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# ---------- Handlers ----------
@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "👋 Привет! Я твой планировщик.\nПользуйся кнопками ниже.",
        reply_markup=main_inline_kb()
    )

@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "Доступные команды:\n"
        "/setreminder HH:MM — установить личное ежедневное напоминание (24ч)\n"
        "Остальное — через кнопки."
    )

@dp.callback_query(F.data == "back_main")
async def cb_back_main(cb: CallbackQuery):
    await cb.message.edit_text("Главное меню:", reply_markup=main_inline_kb())
    await cb.answer()

class AddGoal(StatesGroup):
    waiting_text = State()

@dp.callback_query(F.data == "addgoal")
async def cb_addgoal(cb: CallbackQuery, state: FSMContext):
    await cb.message.answer("✍️ Напиши текст цели одним сообщением.")
    await state.set_state(AddGoal.waiting_text)
    await cb.answer()

@dp.message(AddGoal.waiting_text)
async def msg_addgoal(message: Message, state: FSMContext):
    text = message.text.strip()
    if not text:
        await message.answer("Цель не должна быть пустой. Напиши текст цели.")
        return
    await add_goal_db(message.from_user.id, text)
    await message.answer(f"✅ Цель добавлена: {text}", reply_markup=main_inline_kb())
    await state.clear()

@dp.callback_query(F.data == "goals")
async def cb_goals(cb: CallbackQuery):
    goals = await get_goals_db(cb.from_user.id)
    if not goals:
        await cb.message.edit_text("Пока целей нет. Нажми «Добавить цель».", reply_markup=main_inline_kb())
    else:
        await cb.message.edit_text("📋 Твои цели:", reply_markup=goals_inline_kb(goals))
    await cb.answer()

@dp.callback_query(F.data == "done_menu")
async def cb_done_menu(cb: CallbackQuery):
    goals = await get_goals_db(cb.from_user.id)
    if not goals:
        await cb.message.edit_text("Пока целей нет, нечего отмечать ✅", reply_markup=main_inline_kb())
    else:
        await cb.message.edit_text("Выбери цель, которую выполнил:", reply_markup=done_inline_kb(goals))
    await cb.answer()

@dp.callback_query(F.data.startswith("done:"))
async def cb_done(cb: CallbackQuery):
    try:
        goal_id = int(cb.data.split(":")[1])
    except Exception:
        await cb.answer("Ошибка выбора.")
        return
    text = await mark_done_db(cb.from_user.id, goal_id)
    if not text:
        await cb.answer("Цель не найдена.")
        return
    await cb.message.answer(f"🎉 Отлично! Цель «{text}» отмечена как выполненная.")
    await cb.answer()

@dp.callback_query(F.data == "report")
async def cb_report(cb: CallbackQuery):
    rows = await get_report_db(cb.from_user.id)
    if not rows:
        await cb.message.edit_text("Отчёт пуст. Пока нет целей/выполнений.", reply_markup=main_inline_kb())
    else:
        text = "📊 Прогресс:\n" + "\n".join(f"• {g}: {c} раз(а)" for g, c in rows)
        await cb.message.edit_text(text, reply_markup=main_inline_kb())
    await cb.answer()

@dp.callback_query(F.data == "clear_goals")
async def cb_clear_goals(cb: CallbackQuery):
    await clear_goals_db(cb.from_user.id)
    await cb.message.edit_text("🧹 Все цели и прогресс очищены.", reply_markup=main_inline_kb())
    await cb.answer()

@dp.callback_query(F.data == "setreminder")
async def cb_setreminder(cb: CallbackQuery):
    await cb.message.answer(
        "⏰ По умолчанию бот шлёт всем с целями в <b>09:00</b> и <b>20:00</b> ежедневно.\n"
        "Чтобы добавить <i>своё</i> время: отправь <b>/setreminder HH:MM</b> (24ч)."
    )
    await cb.answer()

@dp.message(Command("setreminder"))
async def cmd_setreminder(message: Message, state: FSMContext):
    await message.answer("Введи время в формате HH:MM (24ч), например 08:30")
    await state.set_state(SetReminder.waiting_time)

@dp.message(SetReminder.waiting_time)
async def setreminder_time(message: Message, state: FSMContext):
    t = message.text.strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t):
        await message.answer("⛔ Неверный формат. Пример: 09:00 или 20:45. Попробуй ещё раз.")
        return
    await set_user_reminder_time(message.from_user.id, t)
    schedule_custom_job(message.from_user.id, t)  # перезапланируем персональный job
    await message.answer(f"✅ Персональное напоминание установлено на {t}.", reply_markup=main_inline_kb())
    await state.clear()

# ---------- Reminders (внутренние jobs) ----------
async def send_fixed_reminders():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT DISTINCT user_id FROM goals")
        users = [r[0] for r in await cur.fetchall()]
    for uid in users:
        goals = await get_goals_db(uid)
        if not goals:
            continue
        text = "📌 Не забудь свои цели на сегодня:\n" + "\n".join(f"• {g}" for _, g in goals)
        try:
            await bot.send_message(uid, text)
        except Exception:
            pass

async def send_user_reminder(user_id: int):
    goals = await get_goals_db(user_id)
    if not goals:
        return
    text = "⏰ Твоё персональное напоминание:\n" + "\n".join(f"• {g}" for _, g in goals)
    try:
        await bot.send_message(user_id, text)
    except Exception:
        pass

def schedule_custom_job(user_id: int, time_str: str):
    job_id = f"user_{user_id}"
    try:
        scheduler.remove_job(job_id)
    except Exception:
        pass
    hour, minute = map(int, time_str.split(":"))
    scheduler.add_job(send_user_reminder, CronTrigger(hour=hour, minute=minute),
                      args=[user_id], id=job_id, replace_existing=True)

async def load_custom_jobs_from_db():
    rows = await get_all_reminders()
    for uid, t in rows:
        schedule_custom_job(uid, t)

# ---------- Entrypoint ----------
async def main():
    await db_init()

    # Фиксированные коллективные напоминания
    scheduler.add_job(send_fixed_reminders, CronTrigger(hour=9, minute=0), id="fixed_09", replace_existing=True)
    scheduler.add_job(send_fixed_reminders, CronTrigger(hour=20, minute=0), id="fixed_20", replace_existing=True)

    # Персональные напоминания из БД
    await load_custom_jobs_from_db()

    scheduler.start()
    # Long polling (worker на Render не засыпает)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())

if __name__ == "__main__":
    asyncio.run(main())
