import os

from psycopg_pool import AsyncConnectionPool
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from jalali import MONTHS, WEEKDAYS, fa, first_weekday, month_length, today_jalali

TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
BLANK = "\u2800"  # خانهٔ خالی در تقویم

BTN_PLANNER = "📋 پلنر"
BTN_HABITS = "✅ هبیت ترکر"


# ---------- دیتابیس (PostgreSQL) ----------
pool: AsyncConnectionPool | None = None


async def init_db(app: Application) -> None:
    global pool
    pool = AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=5, open=False)
    await pool.open(wait=True, timeout=30)
    async with pool.connection() as conn:
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS tasks (
                id BIGSERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                jy INT NOT NULL,
                jm INT NOT NULL,
                jd INT NOT NULL,
                text TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )"""
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS tasks_day_idx ON tasks (chat_id, jy, jm, jd)"
        )


async def close_db(app: Application) -> None:
    if pool is not None:
        await pool.close()


async def get_tasks(chat_id: int, jy: int, jm: int, jd: int) -> list[str]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT text FROM tasks WHERE chat_id=%s AND jy=%s AND jm=%s AND jd=%s ORDER BY id",
            (chat_id, jy, jm, jd),
        )
        rows = await cur.fetchall()
    return [r[0] for r in rows]


async def add_task(chat_id: int, jy: int, jm: int, jd: int, text: str) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO tasks (chat_id, jy, jm, jd, text) VALUES (%s, %s, %s, %s, %s)",
            (chat_id, jy, jm, jd, text),
        )


# ---------- دکمه‌ها ----------
def bottom_keyboard():
    """دکمه‌های همیشه‌حاضر پایین بات، کنار علامت پیوست."""
    return ReplyKeyboardMarkup(
        [[BTN_PLANNER, BTN_HABITS]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="از دکمه‌ها استفاده کنید",
    )


def main_menu():
    return InlineKeyboardMarkup([
        [Btn(BTN_PLANNER, callback_data="planner")],
        [Btn(BTN_HABITS, callback_data="habits")],
    ])


def back_button():
    return InlineKeyboardMarkup([[Btn("🔙 بازگشت", callback_data="menu")]])


def calendar_keyboard(jy: int, jm: int):
    """تقویم شمسی؛ شنبه سمت راست است."""
    today = today_jalali()
    prev_y, prev_m = (jy - 1, 12) if jm == 1 else (jy, jm - 1)
    next_y, next_m = (jy + 1, 1) if jm == 12 else (jy, jm + 1)

    rows = [[
        Btn("◀️", callback_data=f"cal:{next_y}:{next_m}"),
        Btn(f"{MONTHS[jm - 1]} {fa(jy)}", callback_data="ignore"),
        Btn("▶️", callback_data=f"cal:{prev_y}:{prev_m}"),
    ]]
    rows.append([Btn(w, callback_data="ignore") for w in reversed(WEEKDAYS)])

    cells = [None] * first_weekday(jy, jm) + list(range(1, month_length(jy, jm) + 1))
    while len(cells) % 7:
        cells.append(None)

    for i in range(0, len(cells), 7):
        row = []
        for d in reversed(cells[i:i + 7]):
            if d is None:
                row.append(Btn(BLANK, callback_data="ignore"))
            else:
                label = fa(d)
                if (jy, jm, d) == today:
                    label = f"•{label}•"
                row.append(Btn(label, callback_data=f"day:{jy}:{jm}:{d}"))
        rows.append(row)

    rows.append([
        Btn("➕ افزودن وظیفه", callback_data="add"),
        Btn("🔙 منو", callback_data="menu"),
    ])
    return InlineKeyboardMarkup(rows)


# ---------- متن وظایف ----------
async def tasks_text(chat_id: int, jy: int, jm: int, jd: int) -> str:
    title = f"📅 {fa(jd)} {MONTHS[jm - 1]} {fa(jy)}"
    tasks = await get_tasks(chat_id, jy, jm, jd)
    if not tasks:
        return f"{title}\n\n📭 برای این روز وظیفه‌ای ثبت نشده."
    lines = [f"{fa(i)}. {t}" for i, t in enumerate(tasks, 1)]
    return f"{title}\n\n" + "\n".join(lines)


# ---------- کمکی ----------
async def delete_quietly(message):
    try:
        await message.delete()
    except Exception:
        pass


async def delete_by_id(context, chat_id: int, message_id: int):
    try:
        await context.bot.delete_message(chat_id, message_id)
    except Exception:
        pass


async def clear_planner(chat_id: int, context):
    """پیام‌های قبلیِ پلنر را پاک می‌کند."""
    for key in ("cal_msg", "tasks_msg", "prompt_msg"):
        msg_id = context.user_data.pop(key, None)
        if msg_id:
            await delete_by_id(context, chat_id, msg_id)
    context.user_data["awaiting"] = False


async def update_tasks_message(chat_id: int, context, jy: int, jm: int, jd: int):
    context.user_data["sel"] = (jy, jm, jd)
    text = await tasks_text(chat_id, jy, jm, jd)
    msg_id = context.user_data.get("tasks_msg")
    if msg_id:
        try:
            await context.bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return  # همان روز دوباره انتخاب شده
    msg = await context.bot.send_message(chat_id, text)
    context.user_data["tasks_msg"] = msg.message_id


async def open_planner(chat_id: int, context):
    await clear_planner(chat_id, context)
    jy, jm, jd = today_jalali()
    context.user_data["sel"] = (jy, jm, jd)
    cal = await context.bot.send_message(
        chat_id, "📋 پلنر", reply_markup=calendar_keyboard(jy, jm)
    )
    tasks = await context.bot.send_message(
        chat_id, await tasks_text(chat_id, jy, jm, jd)
    )
    context.user_data["cal_msg"] = cal.message_id
    context.user_data["tasks_msg"] = tasks.message_id


async def open_habits(chat_id: int, context):
    await clear_planner(chat_id, context)
    await context.bot.send_message(
        chat_id, "✅ بخش هبیت ترکر (به‌زودی)", reply_markup=back_button()
    )


async def show_main_menu(chat_id: int, context):
    await context.bot.send_message(chat_id, "منوی اصلی:", reply_markup=main_menu())


# ---------- دستورها ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await delete_quietly(update.message)
    await context.bot.send_message(
        chat_id,
        "سلام! دکمه‌های پایین صفحه همیشه در دسترس‌اند 👇",
        reply_markup=bottom_keyboard(),
    )
    await show_main_menu(chat_id, context)


# ---------- دکمه‌های پایین صفحه ----------
async def planner_from_bottom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await delete_quietly(update.message)
    await open_planner(update.effective_chat.id, context)


async def habits_from_bottom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await delete_quietly(update.message)
    await open_habits(update.effective_chat.id, context)


# ---------- دکمه‌های شیشه‌ای ----------
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    if data == "planner":
        await delete_quietly(query.message)
        await open_planner(chat_id, context)
    elif data == "habits":
        await delete_quietly(query.message)
        await open_habits(chat_id, context)
    elif data == "menu":
        await clear_planner(chat_id, context)
        await delete_quietly(query.message)
        await show_main_menu(chat_id, context)
    elif data.startswith("cal:"):
        _, y, m = data.split(":")
        await query.edit_message_reply_markup(reply_markup=calendar_keyboard(int(y), int(m)))
    elif data.startswith("day:"):
        _, y, m, d = data.split(":")
        await update_tasks_message(chat_id, context, int(y), int(m), int(d))
    elif data == "add":
        await ask_new_task(chat_id, context)
    elif data == "cancel_add":
        context.user_data["awaiting"] = False
        msg_id = context.user_data.pop("prompt_msg", None)
        if msg_id:
            await delete_by_id(context, chat_id, msg_id)
    # "ignore" (عنوان، روزهای هفته، خانهٔ خالی): فقط query.answer() بالا کافی است


# ---------- افزودن وظیفه ----------
async def ask_new_task(chat_id: int, context):
    jy, jm, jd = context.user_data.get("sel") or today_jalali()
    context.user_data["sel"] = (jy, jm, jd)
    old = context.user_data.pop("prompt_msg", None)
    if old:
        await delete_by_id(context, chat_id, old)
    context.user_data["awaiting"] = True
    msg = await context.bot.send_message(
        chat_id,
        f"✍️ متن وظیفه برای {fa(jd)} {MONTHS[jm - 1]} {fa(jy)} را بنویسید و بفرستید:",
        reply_markup=InlineKeyboardMarkup([[Btn("❌ انصراف", callback_data="cancel_add")]]),
    )
    context.user_data["prompt_msg"] = msg.message_id


async def reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message:
        await delete_quietly(update.message)
        await context.bot.send_message(
            update.effective_chat.id, "لطفا فقط از کلیدها استفاده کنید"
        )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("awaiting"):
        await reject(update, context)
        return

    message = update.message
    chat_id = message.chat_id
    text = message.text.strip()[:300]
    jy, jm, jd = context.user_data.get("sel") or today_jalali()

    await add_task(chat_id, jy, jm, jd, text)
    context.user_data["awaiting"] = False
    await delete_quietly(message)
    msg_id = context.user_data.pop("prompt_msg", None)
    if msg_id:
        await delete_by_id(context, chat_id, msg_id)
    await update_tasks_message(chat_id, context, jy, jm, jd)


# ---------- راه‌اندازی ----------
def main():
    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(init_db)
        .post_shutdown(close_db)
        .build()
    )
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(private & filters.Text([BTN_PLANNER]), planner_from_bottom))
    app.add_handler(MessageHandler(private & filters.Text([BTN_HABITS]), habits_from_bottom))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(private, reject))  # هر چیز دیگر (عکس، استیکر، دستور دیگر)
    app.run_polling()


if __name__ == "__main__":
    main()
