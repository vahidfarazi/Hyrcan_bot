import html
import os
import re
import secrets
import time
from datetime import datetime, timezone

from aiohttp import web
from psycopg_pool import AsyncConnectionPool
from telegram import InlineKeyboardButton as Btn
from telegram import (
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from jalali import (
    IRAN_TZ,
    MONTHS,
    WEEKDAYS,
    fa,
    first_weekday,
    gregorian_to_jalali,
    month_length,
    today_jalali,
)

TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)  # شناسهٔ عددی تلگرام صاحب ربات
SUPPORT_CONTACT = os.environ.get("SUPPORT_CONTACT", "")  # مثلاً @my_support (اختیاری)
_railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
WEBAPP_URL = (
    os.environ.get("WEBAPP_URL") or (f"https://{_railway_domain}" if _railway_domain else "")
).rstrip("/")  # اگر خالی باشد از دامنهٔ خودکار Railway استفاده می‌شود
PORT = int(os.environ.get("PORT", "8080"))
INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

BLANK = "\u2800"  # خانهٔ خالی در تقویم
BTN_PLANNER = "📋 پلنر"
BTN_HABITS = "✅ هبیت ترکر"

KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # بدون حروف و عددهای شبیه هم
KEY_RE = re.compile(r"HYR-([A-HJ-NP-Z2-9]{5}-){2}[A-HJ-NP-Z2-9]{5}")
MAX_FAILS, FAIL_WINDOW = 5, 600  # ۵ تلاش اشتباه در ۱۰ دقیقه
FAILS: dict[int, list[float]] = {}


# ======================================================================
# دیتابیس (PostgreSQL)
# ======================================================================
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
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS licenses (
                id BIGSERIAL PRIMARY KEY,
                license_key TEXT UNIQUE NOT NULL,
                days INT NOT NULL,
                note TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                used_by BIGINT,
                used_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                revoked BOOLEAN NOT NULL DEFAULT FALSE
            )"""
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS licenses_user_idx ON licenses (used_by)"
        )


async def close_db(app: Application) -> None:
    if pool is not None:
        await pool.close()


# ---------- وظایف ----------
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


# ---------- کلیدهای اشتراک ----------
def generate_key() -> str:
    parts = ["".join(secrets.choice(KEY_ALPHABET) for _ in range(5)) for _ in range(3)]
    return "HYR-" + "-".join(parts)


async def create_key(days: int, note: str | None) -> str:
    for _ in range(5):
        key = generate_key()
        async with pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO licenses (license_key, days, note) VALUES (%s, %s, %s) "
                "ON CONFLICT (license_key) DO NOTHING RETURNING id",
                (key, days, note),
            )
            if await cur.fetchone():
                return key
    raise RuntimeError("ساخت کلید ناموفق بود")


async def get_expiry(chat_id: int):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT MAX(expires_at) FROM licenses WHERE used_by=%s AND NOT revoked",
            (chat_id,),
        )
        row = await cur.fetchone()
    return row[0] if row else None


async def has_access(chat_id: int) -> bool:
    if ADMIN_ID and chat_id == ADMIN_ID:
        return True
    expiry = await get_expiry(chat_id)
    return bool(expiry and expiry > datetime.now(timezone.utc))


async def use_key(chat_id: int, key: str):
    """کلید را برای کاربر فعال می‌کند. اگر اشتراک فعال داشته باشد، به انتهایش اضافه می‌شود."""
    current = await get_expiry(chat_id)
    now = datetime.now(timezone.utc)
    start = max(now, current) if current else now
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE licenses SET used_by=%s, used_at=now(), "
            "expires_at=%s + days * INTERVAL '1 day' "
            "WHERE license_key=%s AND used_by IS NULL AND NOT revoked "
            "RETURNING expires_at",
            (chat_id, start, key),
        )
        row = await cur.fetchone()
    return row[0] if row else None


async def list_keys(limit: int = 15):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, license_key, days, note, used_by, expires_at, revoked "
            "FROM licenses ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return await cur.fetchall()


async def revoke_key(license_id: int) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE licenses SET revoked = TRUE WHERE id=%s RETURNING id", (license_id,)
        )
        return bool(await cur.fetchone())


# ======================================================================
# کمکی‌ها
# ======================================================================
def date_text(dt: datetime) -> str:
    local = dt.astimezone(IRAN_TZ)
    jy, jm, jd = gregorian_to_jalali(local.year, local.month, local.day)
    return f"{fa(jd)} {MONTHS[jm - 1]} {fa(jy)}"


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(ADMIN_ID and user and user.id == ADMIN_ID)


def too_many_fails(chat_id: int) -> bool:
    now = time.time()
    recent = [t for t in FAILS.get(chat_id, []) if now - t < FAIL_WINDOW]
    FAILS[chat_id] = recent
    return len(recent) >= MAX_FAILS


def note_fail(chat_id: int) -> None:
    FAILS.setdefault(chat_id, []).append(time.time())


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


# ======================================================================
# کیبوردها
# ======================================================================
def bottom_keyboard():
    """دکمه‌های همیشه‌حاضر پایین بات، کنار علامت پیوست."""
    rows = [[BTN_PLANNER, BTN_HABITS]]
    if WEBAPP_URL:
        rows.insert(0, [KeyboardButton("📱 باز کردن اپ", web_app=WebAppInfo(url=WEBAPP_URL))])
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="از دکمه‌ها استفاده کنید",
    )


def main_menu():
    rows = [
        [Btn(BTN_PLANNER, callback_data="planner")],
        [Btn(BTN_HABITS, callback_data="habits")],
        [Btn("🔑 اشتراک من", callback_data="sub")],
    ]
    if WEBAPP_URL:
        rows.insert(0, [Btn("📱 باز کردن اپ", web_app=WebAppInfo(url=WEBAPP_URL))])
    return InlineKeyboardMarkup(rows)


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


async def tasks_text(chat_id: int, jy: int, jm: int, jd: int) -> str:
    title = f"📅 {fa(jd)} {MONTHS[jm - 1]} {fa(jy)}"
    tasks = await get_tasks(chat_id, jy, jm, jd)
    if not tasks:
        return f"{title}\n\n📭 برای این روز وظیفه‌ای ثبت نشده."
    lines = [f"{fa(i)}. {t}" for i, t in enumerate(tasks, 1)]
    return f"{title}\n\n" + "\n".join(lines)


# ======================================================================
# پیام‌های پلنر
# ======================================================================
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


# ======================================================================
# دسترسی و فعال‌سازی کلید
# ======================================================================
async def ask_for_key(chat_id: int, context):
    old = context.user_data.pop("key_prompt", None)
    if old:
        await delete_by_id(context, chat_id, old)
    text = "🔑 برای استفاده از ربات، کلید ورود خود را بفرستید."
    if SUPPORT_CONTACT:
        text += f"\n\nبرای خرید اشتراک: {SUPPORT_CONTACT}"
    msg = await context.bot.send_message(chat_id, text, reply_markup=ReplyKeyboardRemove())
    context.user_data["key_prompt"] = msg.message_id


async def require_access(chat_id: int, context) -> bool:
    if await has_access(chat_id):
        return True
    await clear_planner(chat_id, context)
    await ask_for_key(chat_id, context)
    return False


async def activate_key(update: Update, context: ContextTypes.DEFAULT_TYPE, key: str):
    message = update.message
    chat_id = message.chat_id
    await delete_quietly(message)  # کلید در چت باقی نماند

    if too_many_fails(chat_id):
        await context.bot.send_message(
            chat_id, "⛔️ تلاش‌های ناموفق زیاد بود. چند دقیقهٔ دیگر دوباره امتحان کنید."
        )
        return

    expires = await use_key(chat_id, key)
    if expires is None:
        note_fail(chat_id)
        await context.bot.send_message(chat_id, "❌ کلید نامعتبر است یا قبلاً استفاده شده.")
        return

    old = context.user_data.pop("key_prompt", None)
    if old:
        await delete_by_id(context, chat_id, old)
    await context.bot.send_message(
        chat_id,
        f"✅ اشتراک فعال شد.\nتاریخ پایان: {date_text(expires)}",
        reply_markup=bottom_keyboard(),
    )
    await show_main_menu(chat_id, context)


# ======================================================================
# دستورها
# ======================================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await delete_quietly(update.message)
    if not await has_access(chat_id):
        await ask_for_key(chat_id, context)
        return
    await context.bot.send_message(
        chat_id,
        "سلام! دکمه‌های پایین صفحه همیشه در دسترس‌اند 👇",
        reply_markup=bottom_keyboard(),
    )
    await show_main_menu(chat_id, context)


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"شناسهٔ عددی شما:\n<code>{update.effective_user.id}</code>", parse_mode="HTML"
    )


async def new_key_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await reject(update, context)
        return
    args = context.args
    if not args or not args[0].isdigit() or not 1 <= int(args[0]) <= 3650:
        await update.message.reply_text(
            "مثال:\n/newkey 30\n/newkey 30 علی رضایی\n(عدد = تعداد روزهای اشتراک؛ اسم خریدار اختیاری است)"
        )
        return
    days = int(args[0])
    note = " ".join(args[1:])[:100] or None
    key = await create_key(days, note)
    await update.message.reply_text(
        f"🔑 کلید {fa(days)} روزه ساخته شد:\n\n<code>{key}</code>\n\nبرای کپی، روی کلید بزنید.",
        parse_mode="HTML",
    )


async def keys_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await reject(update, context)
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
        await reject(update, context)
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("مثال: /revoke 12\n(شمارهٔ کلید را از /keys ببینید)")
        return
    ok = await revoke_key(int(context.args[0]))
    await update.message.reply_text("🚫 کلید باطل شد." if ok else "کلیدی با این شماره پیدا نشد.")


# ======================================================================
# دکمه‌ها و پیام‌ها
# ======================================================================
async def planner_from_bottom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await delete_quietly(update.message)
    if await require_access(chat_id, context):
        await open_planner(chat_id, context)


async def habits_from_bottom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await delete_quietly(update.message)
    if await require_access(chat_id, context):
        await open_habits(chat_id, context)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    if not await require_access(chat_id, context):
        await delete_quietly(query.message)
        return

    if data == "planner":
        await delete_quietly(query.message)
        await open_planner(chat_id, context)
    elif data == "habits":
        await delete_quietly(query.message)
        await open_habits(chat_id, context)
    elif data == "sub":
        if ADMIN_ID and chat_id == ADMIN_ID:
            text = "👑 شما ادمین هستید و اشتراک نامحدود دارید."
        else:
            expiry = await get_expiry(chat_id)
            left = max((expiry - datetime.now(timezone.utc)).days, 0)
            text = (
                f"🔑 اشتراک شما تا {date_text(expiry)} فعال است ({fa(left)} روز مانده).\n\n"
                "برای تمدید، کلید جدید را همین‌جا بفرستید."
            )
        await query.edit_message_text(text, reply_markup=back_button())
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


async def reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat_id = update.effective_chat.id
    await delete_quietly(update.message)
    if await has_access(chat_id):
        await context.bot.send_message(chat_id, "لطفا فقط از کلیدها استفاده کنید")
    else:
        await ask_for_key(chat_id, context)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    chat_id = message.chat_id
    text = message.text.strip()

    # کلید اشتراک (برای فعال‌سازی یا تمدید)
    if KEY_RE.fullmatch(text.upper()):
        await activate_key(update, context, text.upper())
        return

    if not await has_access(chat_id) or not context.user_data.get("awaiting"):
        await reject(update, context)
        return

    # متن وظیفهٔ جدید
    text = text[:300]
    jy, jm, jd = context.user_data.get("sel") or today_jalali()
    await add_task(chat_id, jy, jm, jd, text)
    context.user_data["awaiting"] = False
    await delete_quietly(message)
    msg_id = context.user_data.pop("prompt_msg", None)
    if msg_id:
        await delete_by_id(context, chat_id, msg_id)
    await update_tasks_message(chat_id, context, jy, jm, jd)


# ======================================================================
# وب‌سرور مینی‌اپ و راه‌اندازی
# ======================================================================
async def start_web(app: Application) -> None:
    if not os.path.exists(INDEX_PATH):
        print("هشدار: فایل index.html کنار bot.py پیدا نشد؛ صفحهٔ اپ باز نمی‌شود.")

    async def index(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(INDEX_PATH, headers={"Cache-Control": "no-cache"})

    async def health(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    web_app = web.Application()
    web_app.add_routes([web.get("/", index), web.get("/health", health)])
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    app.bot_data["web_runner"] = runner
    print(f"[مینی‌اپ] وب‌سرور روی پورت {PORT} اجرا شد | index.html: {os.path.exists(INDEX_PATH)}", flush=True)
    print(f"[مینی‌اپ] آدرس اپ: {WEBAPP_URL or 'تنظیم نشده'}", flush=True)


async def set_menu_button(app: Application) -> None:
    """دکمهٔ «پلنر» کنار کادر نوشتن که مینی‌اپ را باز می‌کند."""
    if not WEBAPP_URL:
        return
    try:
        await app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="پلنر", web_app=WebAppInfo(url=WEBAPP_URL))
        )
    except Exception as e:  # آدرس اشتباه نباید کل ربات را از کار بیندازد
        print("تنظیم دکمهٔ منو ناموفق بود:", e)


async def on_start(app: Application) -> None:
    await start_web(app)
    await init_db(app)
    await set_menu_button(app)


async def on_stop(app: Application) -> None:
    runner = app.bot_data.get("web_runner")
    if runner is not None:
        await runner.cleanup()
    await close_db(app)


def main():
    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(on_start)
        .post_shutdown(on_stop)
        .build()
    )
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("myid", my_id, filters=private))
    app.add_handler(CommandHandler("newkey", new_key_cmd, filters=private))
    app.add_handler(CommandHandler("keys", keys_cmd, filters=private))
    app.add_handler(CommandHandler("revoke", revoke_cmd, filters=private))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(private & filters.Text([BTN_PLANNER]), planner_from_bottom))
    app.add_handler(MessageHandler(private & filters.Text([BTN_HABITS]), habits_from_bottom))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(private, reject))  # هر چیز دیگر (عکس، استیکر، دستور ناشناخته)
    app.run_polling()


if __name__ == "__main__":
    main()
