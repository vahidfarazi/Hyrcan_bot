"""ربات تلگرام: فقط دروازهٔ ورود به مینی‌اپ (و چند دستور مخصوص صاحب ربات).

همهٔ کارها داخل مینی‌اپ انجام می‌شود. اطلاعات کاربران روی سرور و با شناسهٔ تلگرامشان
ذخیره می‌شود، پس پاک کردن چت یا خروج از ربات هیچ وظیفه‌ای را حذف نمی‌کند.
"""
import asyncio
import html

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, MenuButtonWebApp, ReplyKeyboardRemove, Update, WebAppInfo
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from backend import (
    ADMIN_ID,
    TOKEN,
    WEBAPP_URL,
    claim_due_reminders,
    close_db,
    create_key,
    date_text,
    init_db,
    list_keys,
    revoke_key,
    start_web,
)
from jalali import MONTHS, fa

OPEN_TEXT = "📱 باز کردن اپ"
PRIO_EMOJI = {1: "🔴", 2: "🟠", 3: "🟡", 4: "🟢", 5: "🔵"}
STALE_REMINDER = 6 * 3600  # یادآوری که بیشتر از ۶ ساعت از وقتش گذشته دیگر فرستاده نمی‌شود


def launcher():
    # دکمهٔ شیشه‌ای (inline) و دکمهٔ منو داده‌های ورود را به اپ می‌دهند؛ دکمهٔ کیبورد این کار را نمی‌کند
    return InlineKeyboardMarkup([[Btn(OPEN_TEXT, web_app=WebAppInfo(url=WEBAPP_URL))]])


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(ADMIN_ID and user and user.id == ADMIN_ID)


async def send_launcher(update: Update, text: str):
    message = update.effective_message
    if message is None:
        return
    if not WEBAPP_URL:
        await message.reply_text("اپ هنوز راه‌اندازی نشده است. کمی بعد دوباره امتحان کنید.")
        return
    await message.reply_text(text, reply_markup=launcher())


# ---------- دستورهای همگانی ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # یک پیام بدون چشمک: کیبورد قدیمی را همین‌جا برمی‌دارد و پیام ماندگار است
    message = update.effective_message
    if message is None:
        return
    await message.reply_text("پلنر آماده است ✅", reply_markup=ReplyKeyboardRemove())
    await send_launcher(
        update,
        "برای ورود به پلنر، روی دکمهٔ زیر بزنید.\n\n"
        "هر وقت خواستید، دکمهٔ «پلنر» کنار کادر نوشتن هم اپ را باز می‌کند.",
    )


async def other_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_launcher(update, "برای استفاده از پلنر، اپ را باز کنید 👇")


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        f"شناسهٔ عددی شما:\n<code>{update.effective_user.id}</code>", parse_mode="HTML"
    )


# ---------- دستورهای مخصوص صاحب ربات ----------
def days_keyboard():
    return InlineKeyboardMarkup([
        [Btn("۷ روز", callback_data="nk:7"), Btn("۳۰ روز", callback_data="nk:30"), Btn("۹۰ روز", callback_data="nk:90")],
        [Btn("۱۸۰ روز", callback_data="nk:180"), Btn("۳۶۵ روز", callback_data="nk:365")],
        [Btn("✏️ تعداد روز دلخواه", callback_data="nk:custom")],
    ])


async def issue_key(message, days: int):
    key = await create_key(days, None)
    await message.reply_text(
        f"🔑 کلید {fa(days)} روزه ساخته شد:\n\n<code>{key}</code>\n\nبرای کپی، روی کلید بزنید.",
        parse_mode="HTML")


async def new_key_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await other_messages(update, context)
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text(
            "مدت اشتراک کلید را انتخاب کنید:", reply_markup=days_keyboard())
        return
    if not args[0].isdigit() or not 1 <= int(args[0]) <= 3650:
        await update.message.reply_text(
            "مثال:\n/newkey 30\n/newkey 30 علی رضایی\n(عدد = تعداد روزهای اشتراک؛ اسم خریدار اختیاری است)")
        return
    days = int(args[0])
    note = " ".join(args[1:])[:100] or None
    key = await create_key(days, note)
    await update.message.reply_text(
        f"🔑 کلید {fa(days)} روزه ساخته شد:\n\n<code>{key}</code>\n\nبرای کپی، روی کلید بزنید.",
        parse_mode="HTML")


async def on_license_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update):
        await query.answer()
        return
    await query.answer()
    choice = query.data.split(":", 1)[1]
    if choice == "custom":
        context.user_data["await_days"] = True
        await query.message.reply_text("تعداد روز اشتراک را به عدد بنویسید (۱ تا ۳۶۵۰):")
        return
    await issue_key(query.message, int(choice))


async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.pop("await_days", False) and is_admin(update):
        txt = (update.message.text or "").strip()
        if txt.isdigit() and 1 <= int(txt) <= 3650:
            await issue_key(update.message, int(txt))
        else:
            await update.message.reply_text("عدد معتبر نیست. دوباره /newkey را بزنید.")
        return
    await other_messages(update, context)


async def keys_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await other_messages(update, context)
        return
    rows = await list_keys()
    if not rows:
        await update.message.reply_text("هنوز کلیدی نساخته‌اید. با /newkey 30 شروع کنید.")
        return
    lines = []
    for lid, key, days, note, used_by, expires_at, revoked in rows:
        if revoked:
            status = "🚫 باطل‌شده"
        elif used_by:
            status = f"👤 {used_by} تا {date_text(expires_at)}"
        else:
            status = "🟢 استفاده‌نشده"
        line = f"#{lid} <code>{key}</code> — {days} روز — {status}"
        if note:
            line += f"\n    📝 {html.escape(note)}"
        lines.append(line)
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def revoke_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await other_messages(update, context)
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("مثال: /revoke 12\n(شمارهٔ کلید را از /keys ببینید)")
        return
    ok = await revoke_key(int(context.args[0]))
    await update.message.reply_text("🚫 کلید باطل شد." if ok else "کلیدی با این شماره پیدا نشد.")


# ---------- یادآورها ----------
def reminder_text(title: str, description: str, priority: int) -> str:
    head = f"{PRIO_EMOJI.get(priority, '')} {title}".strip()
    text = f"⏰ یادآوری\n\n{head}"
    if description:
        text += f"\n\n{description[:300]}"
    return text


async def send_due_reminders(app: Application) -> int:
    """یادآورهای رسیده را می‌فرستد. تعداد ارسال‌شده‌ها را برمی‌گرداند."""
    from datetime import datetime, timezone

    sent = 0
    for _id, chat_id, title, description, priority, remind_at in await claim_due_reminders():
        if (datetime.now(timezone.utc) - remind_at).total_seconds() > STALE_REMINDER:
            continue  # سرور مدتی خاموش بوده؛ یادآور کهنه فرستاده نمی‌شود
        try:
            await app.bot.send_message(
                chat_id, reminder_text(title, description, priority),
                reply_markup=launcher() if WEBAPP_URL else None,
            )
            sent += 1
        except Exception as e:  # کاربر ربات را بلاک کرده یا مشکل شبکه
            print(f"ارسال یادآور برای {chat_id} ناموفق بود:", e)
    return sent


async def send_due_habit_reminders(app: Application) -> int:
    """یادآور روزانهٔ عادت‌ها."""
    from datetime import datetime
    from backend import due_habit_reminders
    from jalali import IRAN_TZ

    sent = 0
    for chat_id, name, icon, kind in await due_habit_reminders(datetime.now(IRAN_TZ)):
        text = f"🔔 {icon} {name}\n\n" + (
            "هنوز امروز ثبت نشده. اپ را باز کنید و انجامش را ثبت کنید." if kind == "build"
            else "اگر امروز لغزش داشتید، در اپ ثبت کنید.")
        try:
            await app.bot.send_message(chat_id, text, reply_markup=launcher() if WEBAPP_URL else None)
            sent += 1
        except Exception as e:
            print(f"ارسال یادآور عادت برای {chat_id} ناموفق بود:", e)
    return sent


async def send_monthly_reports(app: Application) -> int:
    """گزارش ماه شمسی قبل را در روز اول ماه، ساعت ۹ به صبح به همهٔ کاربران عادت می‌فرستد. هر ماه یک بار."""
    from datetime import datetime
    from backend import build_monthly_report, mark_report_sent, pending_monthly_reports
    from jalali import IRAN_TZ, gregorian_to_jalali

    now = datetime.now(IRAN_TZ)
    jy, jm, jd = gregorian_to_jalali(now.year, now.month, now.day)
    if jd != 1 or now.hour < 9:
        return 0
    py, pm = (jy - 1, 12) if jm == 1 else (jy, jm - 1)
    ym = f"{py}-{pm:02d}"
    sent = 0
    for chat_id in await pending_monthly_reports(ym):
        try:
            text = await build_monthly_report(chat_id, py, pm)
            await app.bot.send_message(chat_id, text, reply_markup=launcher() if WEBAPP_URL else None)
            sent += 1
        except Exception as e:
            print(f"ارسال گزارش ماهانه برای {chat_id} ناموفق بود:", e)
        await mark_report_sent(ym, chat_id)  # حتی در خطا علامت می‌خورد تا پیام تکراری نرود
    return sent


async def reminder_loop(app: Application) -> None:
    while True:
        try:
            await send_due_reminders(app)
            await send_due_habit_reminders(app)
            await send_monthly_reports(app)
            await send_overdue_digests(app)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("خطا در حلقهٔ یادآور:", e)
        await asyncio.sleep(20)


# ---------- کارهای عقب‌افتاده ----------
def overdue_digest_text(items: list, today_label: str) -> str:
    lines = []
    for _tid, text, y, m, d in items[:10]:
        lines.append(f"• {text}  ({fa(d)} {MONTHS[m - 1]})")
    more = f"\n… و {fa(len(items) - 10)} کار دیگر" if len(items) > 10 else ""
    return f"⏰ {fa(len(items))} کار عقب‌افتاده دارید:\n\n" + "\n".join(lines) + more + "\n\nبرای ثبت انجام، اپ را باز کنید."


async def send_overdue_digests(app: Application) -> int:
    """روزی یک بار، بعد از ساعت ۹ صبح، کارهای انجام‌نشدهٔ گذشته را خلاصه می‌کند."""
    from datetime import datetime
    from backend import claim_overdue_digest, overdue_tasks_for_digest
    from jalali import IRAN_TZ, gregorian_to_jalali

    now = datetime.now(IRAN_TZ)
    if now.hour < 9:
        return 0
    jy, jm, jd = gregorian_to_jalali(now.year, now.month, now.day)
    sent = 0
    for chat_id, items in (await overdue_tasks_for_digest(jy, jm, jd)).items():
        if not await claim_overdue_digest(chat_id, now.date()):
            continue
        try:
            await app.bot.send_message(chat_id, overdue_digest_text(items, ""), reply_markup=launcher() if WEBAPP_URL else None)
            sent += 1
        except Exception as e:
            print(f"ارسال خلاصهٔ کارهای عقب‌افتاده برای {chat_id} ناموفق بود:", e)
    return sent


# ---------- راه‌اندازی ----------
async def set_menu_button(app: Application) -> None:
    """دکمهٔ «پلنر» کنار کادر نوشتن که همیشه در دسترس است و مینی‌اپ را باز می‌کند."""
    if not WEBAPP_URL:
        return
    try:
        await app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="پلنر", web_app=WebAppInfo(url=WEBAPP_URL))
        )
    except Exception as e:  # آدرس اشتباه نباید کل ربات را از کار بیندازد
        print("تنظیم دکمهٔ منو ناموفق بود:", e)


async def on_start(app: Application) -> None:
    app.bot_data["web_runner"] = await start_web()
    await init_db()
    await set_menu_button(app)
    app.bot_data["reminder_task"] = asyncio.create_task(reminder_loop(app))


async def on_stop(app: Application) -> None:
    task = app.bot_data.get("reminder_task")
    if task is not None:
        task.cancel()
    runner = app.bot_data.get("web_runner")
    if runner is not None:
        await runner.cleanup()
    await close_db()


def main():
    app = Application.builder().token(TOKEN).post_init(on_start).post_shutdown(on_stop).build()
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("myid", my_id, filters=private))
    app.add_handler(CommandHandler("newkey", new_key_cmd, filters=private))
    app.add_handler(CommandHandler("keys", keys_cmd, filters=private))
    app.add_handler(CommandHandler("revoke", revoke_cmd, filters=private))
    app.add_handler(CallbackQueryHandler(on_license_button, pattern=r"^nk:"))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, admin_text))
    app.add_handler(MessageHandler(private & filters.UpdateType.MESSAGE, other_messages))
    app.run_polling()


if __name__ == "__main__":
    main()
