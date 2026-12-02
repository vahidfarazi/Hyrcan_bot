import os

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, Update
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
BLANK = "\u2800"  # خانهٔ خالی در تقویم


# ---------- منوها ----------
def main_menu():
    return InlineKeyboardMarkup([
        [Btn("📋 پلنر", callback_data="planner")],
        [Btn("✅ هبیت ترکر", callback_data="habits")],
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

    rows.append([Btn("🔙 بازگشت به منو", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


# ---------- وظایف ----------
def get_tasks(chat_id: int, jy: int, jm: int, jd: int) -> list[str]:
    """وظایف ثبت‌شدهٔ یک روز. ثبت وظیفه را در قدم بعد اضافه می‌کنیم."""
    return []


def tasks_text(chat_id: int, jy: int, jm: int, jd: int) -> str:
    title = f"📅 {fa(jd)} {MONTHS[jm - 1]} {fa(jy)}"
    tasks = get_tasks(chat_id, jy, jm, jd)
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


# ---------- دستورها و دکمه‌ها ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await delete_quietly(update.message)
    await context.bot.send_message(
        update.effective_chat.id, "منوی اصلی:", reply_markup=main_menu()
    )


async def open_planner(query, context):
    jy, jm, jd = today_jalali()
    chat_id = query.message.chat_id
    # پیام بالا: تقویم
    await query.edit_message_text("📋 پلنر", reply_markup=calendar_keyboard(jy, jm))
    # پیام پایین: وظایف امروز
    msg = await context.bot.send_message(chat_id, tasks_text(chat_id, jy, jm, jd))
    context.user_data["tasks_msg"] = msg.message_id


async def show_day(query, context, jy, jm, jd):
    chat_id = query.message.chat_id
    text = tasks_text(chat_id, jy, jm, jd)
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


async def back_to_menu(query, context):
    msg_id = context.user_data.pop("tasks_msg", None)
    if msg_id:
        try:
            await context.bot.delete_message(query.message.chat_id, msg_id)
        except Exception:
            pass
    await query.edit_message_text("منوی اصلی:", reply_markup=main_menu())


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "planner":
        await open_planner(query, context)
    elif data == "habits":
        await query.edit_message_text("✅ بخش هبیت ترکر (به‌زودی)", reply_markup=back_button())
    elif data == "menu":
        await back_to_menu(query, context)
    elif data.startswith("cal:"):
        _, y, m = data.split(":")
        await query.edit_message_reply_markup(reply_markup=calendar_keyboard(int(y), int(m)))
    elif data.startswith("day:"):
        _, y, m, d = data.split(":")
        await show_day(query, context, int(y), int(m), int(d))
    # "ignore" (عنوان، روزهای هفته، خانهٔ خالی): فقط query.answer() بالا کافی است


async def ignore_other(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message:
        await delete_quietly(update.message)
        await context.bot.send_message(
            update.effective_chat.id, "لطفا فقط از کلیدها استفاده کنید"
        )


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, ignore_other))
    app.run_polling()


if __name__ == "__main__":
    main()
