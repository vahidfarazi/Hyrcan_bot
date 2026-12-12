"""بک‌اند: تنظیمات، دیتابیس، کلیدهای اشتراک و API مینی‌اپ."""
import calendar
import csv
import io
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from urllib.parse import parse_qsl

from aiohttp import ClientSession, FormData, web
from psycopg_pool import AsyncConnectionPool

from jalali import IRAN_TZ, MONTHS, fa, gregorian_to_jalali, jalali_to_date, month_length

# ======================================================================
# تنظیمات
# ======================================================================
TOKEN = os.environ["BOT_TOKEN"].strip()  # فاصله یا خط جدید از کپی موبایل
# تلگرام: پیش‌فرض. بله: https://tapi.bale.ai/bot
BOT_API_BASE = os.environ.get("BOT_API_BASE", "").strip().rstrip("/")  # بدون / اضافه در انتها
if BOT_API_BASE and not BOT_API_BASE.endswith("/bot"):
    BOT_API_BASE = BOT_API_BASE + "/bot"
# روش امضای مینی‌اپ: telegram (پیش‌فرض) یا bot_id_prefix (در صورت نیاز بله)
WEBAPP_AUTH = os.environ.get("WEBAPP_AUTH", "telegram").strip()
DATABASE_URL = os.environ["DATABASE_URL"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)  # شناسهٔ عددی تلگرام صاحب ربات
SUPPORT_CONTACT = os.environ.get("SUPPORT_CONTACT", "@farazivahid") or "@farazivahid"  # خرید و تمدید اشتراک
_railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
WEBAPP_URL = (
    os.environ.get("WEBAPP_URL") or (f"https://{_railway_domain}" if _railway_domain else "")
).rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # بدون حروف و عددهای شبیه هم
KEY_RE = re.compile(r"HYR-([A-HJ-NP-Z2-9]{5}-){2}[A-HJ-NP-Z2-9]{5}")
MAX_FAILS, FAIL_WINDOW = 5, 600  # ۵ تلاش اشتباه در ۱۰ دقیقه
FAILS: dict[int, list[float]] = {}
TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
MAX_TITLE, MAX_DESC = 200, 1000
MAX_TAGS, MAX_TAG_LEN = 8, 24
MAX_SUBS, MAX_SUB_LEN = 30, 120
BAD = object()  # نشانهٔ «مقدار نامعتبر»


# ======================================================================
# دیتابیس (PostgreSQL)
# ======================================================================
pool: AsyncConnectionPool | None = None


async def init_db() -> None:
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
                done BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )"""
        )
        # ستون‌های جدید (برای جدول‌های قدیمی هم امن است و هیچ داده‌ای را پاک نمی‌کند)
        for ddl in (
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS done BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS priority SMALLINT NOT NULL DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS subtasks JSONB NOT NULL DEFAULT '[]'::jsonb",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'not_started'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS progress INT NOT NULL DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS rating INT NOT NULL DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS remind_at TIMESTAMPTZ",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded BOOLEAN NOT NULL DEFAULT FALSE",
            "CREATE INDEX IF NOT EXISTS tasks_day_idx ON tasks (chat_id, jy, jm, jd)",
            "CREATE INDEX IF NOT EXISTS tasks_tags_idx ON tasks USING GIN (tags)",
            "CREATE INDEX IF NOT EXISTS tasks_remind_idx ON tasks (remind_at) WHERE remind_at IS NOT NULL AND NOT reminded",
        ):
            await conn.execute(ddl)
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS habits (
                id BIGSERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                name TEXT NOT NULL,
                color TEXT NOT NULL DEFAULT 'green',
                icon TEXT NOT NULL DEFAULT '⭐',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )"""
        )
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS habit_logs (
                habit_id BIGINT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
                chat_id BIGINT NOT NULL,
                log_date DATE NOT NULL,
                PRIMARY KEY (habit_id, log_date)
            )"""
        )
        await conn.execute("CREATE INDEX IF NOT EXISTS habits_chat_idx ON habits (chat_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS habit_logs_chat_idx ON habit_logs (chat_id)")
        for ddl in (
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'build'",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS goal INT",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS remind TEXT",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS remind_sent_on DATE",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS htype TEXT NOT NULL DEFAULT 'yesno'",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS target INT NOT NULL DEFAULT 1",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'سایر'",
            "ALTER TABLE habit_logs ADD COLUMN IF NOT EXISTS value INT",
            "ALTER TABLE habits ADD COLUMN IF NOT EXISTS goal_period TEXT NOT NULL DEFAULT 'daily'",
        ):
            await conn.execute(ddl)
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS overdue_digest_sent (
                chat_id BIGINT NOT NULL,
                day DATE NOT NULL,
                PRIMARY KEY (chat_id, day)
            )"""
        )
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS habit_reminder_sent (
                habit_id BIGINT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
                day DATE NOT NULL,
                hhmm TEXT NOT NULL,
                PRIMARY KEY (habit_id, day, hhmm)
            )"""
        )
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS monthly_report_sent (
                ym TEXT NOT NULL,
                chat_id BIGINT NOT NULL,
                PRIMARY KEY (ym, chat_id)
            )"""
        )
        for ddl in (
        ):
            await conn.execute(ddl)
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


async def close_db() -> None:
    if pool is not None:
        await pool.close()


# ---------- وظایف ----------
TASK_COLS = ("id, jy, jm, jd, text, description, priority, tags, subtasks, remind_at, reminded, done, "
             "status, owner, progress, rating")
TASK_STATUSES = {"not_started", "in_progress", "done", "not_done"}  # آغاز نشده، در حال انجام، اتمام یافته، انجام نشده
# ستون‌هایی که اجازهٔ تغییر دارند، همراه با نوع داده در SQL (نام ستون‌ها ثابت است و از ورودی کاربر نمی‌آید)
UPDATABLE = {
    "text": "%s", "description": "%s", "priority": "%s", "done": "%s",
    "tags": "%s::text[]", "subtasks": "%s::jsonb",
    "jy": "%s", "jm": "%s", "jd": "%s", "remind_at": "%s", "reminded": "%s",
    "status": "%s", "owner": "%s", "progress": "%s", "rating": "%s",
}


async def get_month_tasks(chat_id: int, jy: int, jm: int) -> list[tuple]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {TASK_COLS} FROM tasks WHERE chat_id=%s AND jy=%s AND jm=%s ORDER BY jd, id",
            (chat_id, jy, jm),
        )
        return await cur.fetchall()


async def get_tag_tasks(chat_id: int, tag: str) -> list[tuple]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {TASK_COLS} FROM tasks WHERE chat_id=%s AND %s = ANY(tags) "
            "ORDER BY jy, jm, jd, id LIMIT 500",
            (chat_id, tag),
        )
        return await cur.fetchall()


async def get_tags(chat_id: int) -> list[tuple]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT tag, COUNT(*) FROM tasks, unnest(tags) AS tag WHERE chat_id=%s "
            "GROUP BY tag ORDER BY COUNT(*) DESC, tag",
            (chat_id,),
        )
        return await cur.fetchall()


async def get_task(chat_id: int, task_id: int):
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {TASK_COLS} FROM tasks WHERE id=%s AND chat_id=%s", (task_id, chat_id)
        )
        return await cur.fetchone()


async def create_task(chat_id: int, jy: int, jm: int, jd: int, title: str, description: str = "",
                      priority: int = 0, tags: list | None = None, subtasks: list | None = None,
                      remind_at=None, owner: str = "", status: str = "not_started", rating: int = 0,
                      progress: int = 0) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO tasks (chat_id, jy, jm, jd, text, description, priority, tags, subtasks, remind_at, "
            "owner, status, done, rating, progress) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::text[], %s::jsonb, %s, %s, %s, %s, %s, %s) RETURNING id",
            (chat_id, jy, jm, jd, title, description, priority, tags or [], json.dumps(subtasks or []), remind_at,
             owner, status, status == "done", rating, progress),
        )
        row = await cur.fetchone()
    return row[0]


async def update_task(chat_id: int, task_id: int, changes: dict) -> bool:
    """ستون‌های داده‌شده را عوض می‌کند. فقط وظیفهٔ خود کاربر قابل تغییر است."""
    cols = [c for c in changes if c in UPDATABLE]
    if not cols:
        return False
    sets = ", ".join(f"{c}={UPDATABLE[c]}" for c in cols)
    params = [json.dumps(changes[c]) if c == "subtasks" else changes[c] for c in cols]
    params += [task_id, chat_id]
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"UPDATE tasks SET {sets} WHERE id=%s AND chat_id=%s RETURNING id", tuple(params)
        )
        return bool(await cur.fetchone())


async def delete_task(chat_id: int, task_id: int) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM tasks WHERE id=%s AND chat_id=%s RETURNING id",
            (task_id, chat_id),
        )
        return bool(await cur.fetchone())


async def claim_due_reminders(limit: int = 50) -> list[tuple]:
    """یادآورهای رسیده را برمی‌دارد و «ارسال‌شده» علامت می‌زند (امن در برابر دو نمونهٔ هم‌زمان)."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE tasks SET reminded = TRUE WHERE id IN ("
            "SELECT id FROM tasks WHERE remind_at IS NOT NULL AND NOT reminded AND NOT done "
            "AND remind_at <= now() ORDER BY remind_at LIMIT %s FOR UPDATE SKIP LOCKED) "
            "RETURNING id, chat_id, text, description, priority, remind_at",
            (limit,),
        )
        return await cur.fetchall()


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


async def get_key(license_id: int):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, license_key, days, note, used_by, expires_at, revoked FROM licenses WHERE id=%s",
            (license_id,))
        return await cur.fetchone()


async def extend_key(license_id: int, days: int) -> bool:
    """مدت کلید را زیاد می‌کند. اگر کلید استفاده شده باشد، پایان اشتراک هم به همان اندازه جلو می‌رود."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE licenses SET days = days + %s, "
            "expires_at = CASE WHEN expires_at IS NULL THEN NULL "
            "ELSE GREATEST(expires_at, now()) + (%s * INTERVAL '1 day') END "
            "WHERE id=%s AND NOT revoked RETURNING id",
            (days, days, license_id))
        return bool(await cur.fetchone())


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


# ---------- محدودیت تلاش اشتباه ----------
def too_many_fails(chat_id: int) -> bool:
    now = time.time()
    recent = [t for t in FAILS.get(chat_id, []) if now - t < FAIL_WINDOW]
    FAILS[chat_id] = recent
    return len(recent) >= MAX_FAILS


def note_fail(chat_id: int) -> None:
    FAILS.setdefault(chat_id, []).append(time.time())


def date_text(dt: datetime) -> str:
    local = dt.astimezone(IRAN_TZ)
    jy, jm, jd = gregorian_to_jalali(local.year, local.month, local.day)
    return f"{fa(jd)} {MONTHS[jm - 1]} {fa(jy)}"


# ======================================================================
# API مینی‌اپ
# ======================================================================
def verify_init_data(init_data: str, token: str = TOKEN, max_age: int = 86400, now: float | None = None):
    """داده‌ای که تلگرام به مینی‌اپ می‌دهد را با امضا تأیید می‌کند. اگر معتبر نبود None برمی‌گرداند."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash", None)
        if not received:
            return None
        if WEBAPP_AUTH == "bot_id_prefix":
            pairs.pop("signature", None)
            check = f"{token.split(':')[0]}:WebAppData\n" + "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        else:
            check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            return None
        auth_date = int(pairs.get("auth_date", "0"))
        if (now if now is not None else time.time()) - auth_date > max_age:
            return None
        user = json.loads(pairs["user"])
        return user if isinstance(user, dict) and "id" in user else None
    except Exception:
        return None


def jerr(status: int, code: str) -> web.Response:
    return web.json_response({"error": code}, status=status)


def as_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def valid_day(y, m, d) -> bool:
    if None in (y, m, d) or not (1300 <= y <= 1600 and 1 <= m <= 12 and 1 <= d <= 31):
        return False
    return d <= month_length(y, m)


# ---------- پاک‌سازی و اعتبارسنجی ورودی ----------
def clean_title(v):
    if not isinstance(v, str) or not v.strip():
        return BAD
    return v.strip()[:MAX_TITLE]


def clean_desc(v):
    return v.strip()[:MAX_DESC] if isinstance(v, str) else BAD


def clean_prio(v):
    return v if as_int(v) is not None and 0 <= v <= 5 else BAD


def clean_tags(v):
    if not isinstance(v, list):
        return BAD
    out = []
    for item in v:
        if not isinstance(item, str):
            return BAD
        tag = re.sub(r"\s+", " ", item.strip().lstrip("#").strip()).lower()[:MAX_TAG_LEN]
        if tag and tag not in out:
            out.append(tag)
    return out[:MAX_TAGS]


def clean_subs(v):
    if not isinstance(v, list) or len(v) > MAX_SUBS:
        return BAD
    out = []
    for item in v:
        if not isinstance(item, dict) or not isinstance(item.get("t"), str) or not isinstance(item.get("done", False), bool):
            return BAD
        text = item["t"].strip()[:MAX_SUB_LEN]
        if text:
            out.append({"t": text, "done": item.get("done", False)})
    return out


def clean_remind(v):
    """«HH:MM» یا None (حذف یادآور)."""
    if v is None:
        return None
    return v if isinstance(v, str) and TIME_RE.fullmatch(v) else BAD


def remind_at_for(y: int, m: int, d: int, hhmm: str) -> datetime:
    hh, mm = int(hhmm[:2]), int(hhmm[3:])
    return datetime.combine(jalali_to_date(y, m, d), dtime(hh, mm), tzinfo=IRAN_TZ)


def task_pct(status: str, subs: list, progress: int) -> int:
    """درصد پیشرفت: اتمام = ۱۰۰، با زیرکار = درصد زیرکارهای انجام‌شده، وگرنه مقدار دستی."""
    if status == "done":
        return 100
    if subs:
        return round(sum(1 for s in subs if s.get("done")) * 100 / len(subs))
    return progress or 0


def task_json(row) -> dict:
    tid, jy, jm, jd, title, desc, prio, tags, subs, remind_at, reminded, done, status, owner, progress, rating = row
    subs = list(subs or [])
    return {
        "id": tid, "y": jy, "m": jm, "d": jd, "t": title, "desc": desc or "", "prio": prio or 0,
        "tags": list(tags or []), "subs": subs,
        "remind": remind_at.astimezone(IRAN_TZ).strftime("%H:%M") if remind_at else None,
        "sent": bool(remind_at and reminded), "done": bool(done),
        "status": status or "not_started", "owner": owner or "", "rating": rating or 0,
        "pct": task_pct(status or "not_started", subs, progress or 0),
    }


async def read_json(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


@web.middleware
async def security_headers(request: web.Request, handler):
    response = await handler(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    header = request.headers.get("Authorization", "")
    user = verify_init_data(header[4:]) if header.startswith("tma ") else None
    if not user:
        return jerr(401, "unauthorized")
    request["user_id"] = int(user["id"])
    return await handler(request)


async def api_me(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if ADMIN_ID and uid == ADMIN_ID:
        return web.json_response({"access": True, "admin": True, "expires": None, "days_left": None, "support": SUPPORT_CONTACT})
    expiry = await get_expiry(uid)
    now = datetime.now(timezone.utc)
    active = bool(expiry and expiry > now)
    return web.json_response({
        "access": active,
        "admin": False,
        "expires": date_text(expiry) if expiry else None,
        "days_left": max((expiry - now).days, 0) if active else None,
        "support": SUPPORT_CONTACT,
    })


async def api_activate(request: web.Request) -> web.Response:
    uid = request["user_id"]
    data = await read_json(request)
    key = str((data or {}).get("key", "")).strip().upper()
    if too_many_fails(uid):
        return jerr(429, "too_many_attempts")
    if not KEY_RE.fullmatch(key):
        note_fail(uid)
        return jerr(400, "invalid_key")
    expires = await use_key(uid, key)
    if expires is None:
        note_fail(uid)
        return jerr(400, "invalid_key")
    return web.json_response({"ok": True, "expires": date_text(expires)})


async def api_list_tasks(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    tag = request.query.get("tag")
    if tag is not None:  # فیلتر بر اساس برچسب، در همهٔ روزها
        tag = clean_tags([tag])
        if tag is BAD or not tag:
            return jerr(400, "bad_request")
        rows = await get_tag_tasks(uid, tag[0])
        return web.json_response({"tasks": [task_json(r) for r in rows]})
    try:
        y, m = int(request.query.get("y", "")), int(request.query.get("m", ""))
    except ValueError:
        return jerr(400, "bad_request")
    if not (1300 <= y <= 1600 and 1 <= m <= 12):
        return jerr(400, "bad_request")
    days: dict[str, list] = {}
    for row in await get_month_tasks(uid, y, m):
        days.setdefault(str(row[3]), []).append(task_json(row))
    return web.json_response({"days": days})


async def api_list_tags(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    return web.json_response({"tags": [{"tag": t, "n": n} for t, n in await get_tags(uid)]})


def parse_fields(data: dict, partial: bool):
    """فیلدهای وظیفه را اعتبارسنجی می‌کند. خروجی: (fields, کد خطا)."""
    f = {}
    rules = (("title", clean_title), ("desc", clean_desc), ("prio", clean_prio),
             ("tags", clean_tags), ("subs", clean_subs))
    for name, fn in rules:
        if name in data:
            v = fn(data[name])
            if v is BAD:
                return None, "bad_request"
            f[name] = v
    if "done" in data:
        if not isinstance(data["done"], bool):
            return None, "bad_request"
        f["done"] = data["done"]
    if "status" in data:
        if data["status"] not in TASK_STATUSES:
            return None, "bad_request"
        f["status"] = data["status"]
    if "owner" in data:
        if not isinstance(data["owner"], str) or len(data["owner"].strip()) > 60:
            return None, "bad_request"
        f["owner"] = data["owner"].strip()
    if "progress" in data:
        v = data["progress"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100:
            return None, "bad_request"
        f["progress"] = v
    if "rating" in data:
        v = data["rating"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 5:
            return None, "bad_request"
        f["rating"] = v
    if "remind" in data:
        v = clean_remind(data["remind"])
        if v is BAD:
            return None, "bad_request"
        f["remind"] = v
    if any(k in data for k in ("y", "m", "d")):
        y, m, d = as_int(data.get("y")), as_int(data.get("m")), as_int(data.get("d"))
        if not valid_day(y, m, d):
            return None, "bad_request"
        f["date"] = (y, m, d)
    if not partial and "title" not in f:
        return None, "bad_request"
    return f, None


def status_from_subs(subs: list) -> str:
    """وضعیت از روی زیرکارها (فقط وقتی زیرکار هست صدا زده شود)."""
    n = sum(1 for x in subs if x.get("done"))
    return "done" if n == len(subs) else ("in_progress" if n else "not_started")


async def api_create_task(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    data = await read_json(request)
    if data is None:
        return jerr(400, "bad_request")
    f, err = parse_fields(data, partial=False)
    if err or "date" not in f:
        return jerr(400, "bad_request")
    y, m, d = f["date"]
    remind_at = None
    if f.get("remind"):
        remind_at = remind_at_for(y, m, d, f["remind"])
        if remind_at <= datetime.now(timezone.utc):
            return jerr(400, "reminder_past")
    subs_c = f.get("subs", [])
    status = f.get("status") or (status_from_subs(subs_c) if subs_c else "not_started")
    if subs_c and status in ("done", "not_started"):
        subs_c = [{"t": x["t"], "done": status == "done"} for x in subs_c]
    task_id = await create_task(
        uid, y, m, d, f["title"], f.get("desc", ""), f.get("prio", 0),
        f.get("tags", []), subs_c, remind_at,
        owner=f.get("owner", ""), status=status, rating=f.get("rating", 0), progress=f.get("progress", 0),
    )
    return web.json_response(task_json(await get_task(uid, task_id)))


async def api_update_task(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    if not request.match_info["id"].isdigit():
        return jerr(400, "bad_request")
    task_id = int(request.match_info["id"])
    data = await read_json(request)
    if data is None:
        return jerr(400, "bad_request")
    f, err = parse_fields(data, partial=True)
    if err or not f:
        return jerr(400, "bad_request")
    current = await get_task(uid, task_id)
    if current is None:
        return jerr(404, "not_found")
    cur = task_json(current)

    changes = {}
    for name, col in (("title", "text"), ("desc", "description"), ("prio", "priority"),
                      ("tags", "tags"), ("subs", "subtasks"), ("owner", "owner"),
                      ("progress", "progress"), ("rating", "rating")):
        if name in f:
            changes[col] = f[name]
    # وضعیت، زیرکارها و «انجام شد» همیشه همگام‌اند
    subs_now = f["subs"] if "subs" in f else cur["subs"]
    if "status" in f:
        status = f["status"]
        if subs_now and status in ("done", "not_started"):
            subs_now = [{"t": x["t"], "done": status == "done"} for x in subs_now]
            changes["subtasks"] = subs_now
        changes.update(status=status, done=status == "done")
        if status == "done":
            changes["progress"] = 100
    elif "done" in f:
        if subs_now:
            subs_now = [{"t": x["t"], "done": f["done"]} for x in subs_now]
            changes["subtasks"] = subs_now
        changes.update(status="done" if f["done"] else "not_started", done=f["done"],
                       progress=100 if f["done"] else 0)
    elif "subs" in f and f["subs"]:
        status = status_from_subs(f["subs"])
        changes.update(status=status, done=status == "done")
        if status == "done":
            changes["progress"] = 100
    moved = "date" in f
    y, m, d = f["date"] if moved else (cur["y"], cur["m"], cur["d"])
    if moved:
        changes.update(jy=y, jm=m, jd=d)

    # یادآور: اگر خودش تغییر کرده یا کار به روز دیگری رفته، زمان دقیق دوباره حساب می‌شود
    if "remind" in f or moved:
        hhmm = f["remind"] if "remind" in f else cur["remind"]
        if not hhmm:
            if "remind" in f:
                changes.update(remind_at=None, reminded=False)
        else:
            remind_at = remind_at_for(y, m, d, hhmm)
            if remind_at <= datetime.now(timezone.utc):
                if "remind" in f:
                    return jerr(400, "reminder_past")
                changes.update(remind_at=None, reminded=False)  # روز جدید گذشته است؛ یادآور برداشته می‌شود
            else:
                changes.update(remind_at=remind_at, reminded=False)

    if not await update_task(uid, task_id, changes):
        return jerr(404, "not_found")
    return web.json_response(task_json(await get_task(uid, task_id)))


async def api_delete_task(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    if not request.match_info["id"].isdigit():
        return jerr(400, "bad_request")
    ok = await delete_task(uid, int(request.match_info["id"]))
    return web.json_response({"ok": True}) if ok else jerr(404, "not_found")


# ======================================================================
# عادت‌ها
# ======================================================================
HABIT_COLORS = {"red", "orange", "amber", "yellow", "lime", "green", "emerald", "teal", "cyan", "sky",
                "blue", "indigo", "purple", "fuchsia", "pink", "rose", "brown", "slate"}
HABIT_KINDS = {"build", "quit"}
HABIT_TYPES = {"yesno", "step", "value"}   # بله/خیر، قدم‌به‌قدم، مقدار دلخواه
MAX_HABITS, MAX_HABIT_NAME, MAX_ICON, MAX_HDESC, LOG_DAYS = 30, 60, 8, 300, 365
MAX_GOAL, MAX_TARGET, MAX_VALUE, MAX_CAT = 3650, 1000, 100000, 30
DEFAULT_CAT = "سایر"


async def get_habits(chat_id: int) -> list[tuple]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, name, color, icon, description, kind, goal, created_at::date, remind, "
            "htype, target, category, goal_period FROM habits WHERE chat_id=%s ORDER BY id", (chat_id,))
        return await cur.fetchall()


async def get_habit_logs(chat_id: int) -> list[tuple]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT habit_id, log_date, value FROM habit_logs WHERE chat_id=%s", (chat_id,))
        return await cur.fetchall()


async def count_habits(chat_id: int) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM habits WHERE chat_id=%s", (chat_id,))
        return (await cur.fetchone())[0]


async def create_habit(chat_id, name, color, icon, desc, kind, goal, remind, htype, target, category, gperiod) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO habits (chat_id, name, color, icon, description, kind, goal, remind, htype, target, "
            "category, goal_period) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (chat_id, name, color, icon, desc, kind, goal, remind, htype, target, category, gperiod))
        return (await cur.fetchone())[0]


async def update_habit(chat_id: int, habit_id: int, changes: dict) -> bool:
    # نام ستون‌ها ثابت است و از ورودی کاربر ساخته نمی‌شود
    allowed = ("name", "color", "icon", "description", "kind", "goal", "remind", "htype", "target",
               "category", "goal_period")
    cols = [c for c in allowed if c in changes]
    if not cols:
        return False
    sets = ", ".join(f"{c}=%s" for c in cols)
    params = [changes[c] for c in cols] + [habit_id, chat_id]
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"UPDATE habits SET {sets} WHERE id=%s AND chat_id=%s RETURNING id", tuple(params))
        return bool(await cur.fetchone())


async def delete_habit(chat_id: int, habit_id: int) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM habits WHERE id=%s AND chat_id=%s RETURNING id", (habit_id, chat_id))
        return bool(await cur.fetchone())


async def habit_owned(chat_id: int, habit_id: int) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT 1 FROM habits WHERE id=%s AND chat_id=%s", (habit_id, chat_id))
        return bool(await cur.fetchone())


async def set_habit_log(chat_id: int, habit_id: int, day: date, done: bool | None, value: int | None = None) -> None:
    """value (برای قدم‌به‌قدم و مقدار دلخواه): صفر یعنی حذف ثبت روز.
    done (برای بله/خیر): ساختن عادت = انجام شد، ترک عادت = لغزش."""
    async with pool.connection() as conn:
        if value is not None:
            if value <= 0:
                await conn.execute(
                    "DELETE FROM habit_logs WHERE habit_id=%s AND log_date=%s", (habit_id, day))
            else:
                await conn.execute(
                    "INSERT INTO habit_logs (habit_id, chat_id, log_date, value) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (habit_id, log_date) DO UPDATE SET value=EXCLUDED.value",
                    (habit_id, chat_id, day, value))
        elif done:
            await conn.execute(
                "INSERT INTO habit_logs (habit_id, chat_id, log_date) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING", (habit_id, chat_id, day))
        else:
            await conn.execute(
                "DELETE FROM habit_logs WHERE habit_id=%s AND log_date=%s", (habit_id, day))


def streaks(days: set, today: date) -> tuple[int, int]:
    """(زنجیرهٔ جاری، بهترین زنجیره). زنجیرهٔ جاری از امروز، یا از دیروز اگر امروز هنوز انجام نشده."""
    best = run = 0
    prev = None
    for d in sorted(days):
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        best = max(best, run)
        prev = d
    cur = 0
    d = today if today in days else today - timedelta(days=1)
    while d in days:
        cur += 1
        d -= timedelta(days=1)
    return cur, best


def habit_done_days(kind: str, htype: str, target: int, created: date, logs: dict, today: date) -> set:
    """روزهای «انجام‌شده» (۳۶۵ روز اخیر). logs = {تاریخ: مقدار یا None}.
    ترک عادت: همه روزها از ساخت تا امروز، به‌جز لغزش‌ها.
    بله/خیر: روزهای ثبت‌شده. قدم‌به‌قدم/مقدار دلخواه: روزهایی که مقدار به هدف رسیده."""
    window = today - timedelta(days=LOG_DAYS - 1)
    if kind == "quit":
        start = max(created, window)
        n = (today - start).days
        return {start + timedelta(days=i) for i in range(n + 1)} - set(logs)
    if htype == "yesno":
        return {d for d in logs if d >= window}
    return {d for d, v in logs.items() if d >= window and (v or 0) >= target}


def clean_habit_name(v):
    if not isinstance(v, str) or not v.strip():
        return BAD
    return v.strip()[:MAX_HABIT_NAME]


def clean_hcolor(v):
    return v if isinstance(v, str) and v in HABIT_COLORS else BAD


def clean_icon(v):
    if not isinstance(v, str) or not (1 <= len(v.strip()) <= MAX_ICON):
        return BAD
    return v.strip()


def clean_hdesc(v):
    if v is None:
        return ""
    if not isinstance(v, str):
        return BAD
    return v.strip()[:MAX_HDESC]


def clean_kind(v):
    return v if isinstance(v, str) and v in HABIT_KINDS else BAD


def clean_goal(v):
    """هدف روزهای پیاپی. null یا ۰ یعنی بدون هدف."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_GOAL:
        return BAD
    return v or None


def clean_htype(v):
    return v if isinstance(v, str) and v in HABIT_TYPES else BAD


def clean_target(v):
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= MAX_TARGET:
        return BAD
    return v


def clean_cat(v):
    if v is None:
        return DEFAULT_CAT
    if not isinstance(v, str):
        return BAD
    v = v.strip()
    if not v:
        return DEFAULT_CAT
    return v if len(v) <= MAX_CAT else BAD


def today_iran() -> date:
    return datetime.now(IRAN_TZ).date()


async def due_habit_reminders(now: datetime) -> list[tuple]:
    """یادآورهای روزانهٔ رسیده (هر عادت چند ساعت) را برمی‌گرداند.
    هر ساعت فقط یک بار در روز ارسال می‌شود. عادت‌های ساختنی که امروز به هدف رسیده‌اند، یادآور نمی‌گیرند."""
    today, hhmm = now.date(), now.strftime("%H:%M")
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, chat_id, name, icon, kind, htype, target, remind FROM habits "
            "WHERE remind IS NOT NULL ORDER BY id")
        rows = await cur.fetchall()
    out = []
    for hid, chat_id, name, icon, kind, htype, target, remind in rows:
        claimed = []
        for t in [x for x in remind.split(",") if x and x <= hhmm]:
            async with pool.connection() as conn:
                cur = await conn.execute(
                    "INSERT INTO habit_reminder_sent (habit_id, day, hhmm) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING 1", (hid, today, t))
                if await cur.fetchone():
                    claimed.append(t)
        if not claimed:
            continue
        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT value FROM habit_logs WHERE habit_id=%s AND log_date=%s", (hid, today))
            log = await cur.fetchone()
        done = bool(log) and (htype == "yesno" or log[0] is None or log[0] >= target)
        if kind == "build" and done:
            continue
        out.append((chat_id, name, icon, kind))
    return out


def habit_json(row, logs: dict, today: date) -> dict:
    hid, name, color, icon, desc, kind, goal, created, remind, htype, target, category, gperiod = row
    done = habit_done_days(kind, htype, target, created, logs, today)
    cur, best = streaks(done, today)
    window = today - timedelta(days=LOG_DAYS - 1)
    return {"id": hid, "name": name, "color": color, "icon": icon, "description": desc or "",
            "kind": kind, "goal": goal, "goal_period": gperiod,
            "goal_units": goal_units(done, gperiod, goal, today),
            "remind": remind, "reminds": remind.split(",") if remind else [],
            "created": created.isoformat(),
            "htype": htype, "target": target, "category": category,
            "streak": cur, "best": best, "done_today": today in done,
            "today_value": int(logs.get(today) or 0),
            "done": sorted(d.isoformat() for d in done),
            "values": {d.isoformat(): (v or 0) for d, v in logs.items() if d >= window},
            "logs": sorted(d.isoformat() for d in logs)}


async def api_list_habits(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    today = today_iran()
    by: dict[int, dict] = {}
    for hid, day, val in await get_habit_logs(uid):
        by.setdefault(hid, {})[day] = val
    rows = await get_habits(uid)
    return web.json_response({"habits": [habit_json(r, by.get(r[0], {}), today) for r in rows]})


async def api_create_habit(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    data = await read_json(request)
    if data is None:
        return jerr(400, "bad_request")
    vals = (clean_habit_name(data.get("name")), clean_hcolor(data.get("color", "green")),
            clean_icon(data.get("icon", "⭐")), clean_hdesc(data.get("description")),
            clean_kind(data.get("kind", "build")), clean_goal(data.get("goal")),
            clean_reminds(data.get("remind")), clean_htype(data.get("htype", "yesno")),
            clean_target(data.get("target", 1)), clean_cat(data.get("category")),
            clean_period(data.get("goal_period", "none")))
    if any(v is BAD for v in vals):
        return jerr(400, "bad_request")
    if await count_habits(uid) >= MAX_HABITS:
        return jerr(400, "too_many")
    name, color, icon, desc, kind, goal, remind, htype, target, category, gperiod = vals
    if gperiod != "none" and goal is None:
        return jerr(400, "goal_required")
    hid = await create_habit(uid, name, color, icon, desc, kind, goal, remind, htype, target, category, gperiod)
    today = today_iran()
    return web.json_response(habit_json(
        (hid, name, color, icon, desc, kind, goal, today, remind, htype, target, category, gperiod), {}, today))


async def api_update_habit(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    if not request.match_info["id"].isdigit():
        return jerr(400, "bad_request")
    data = await read_json(request)
    if data is None:
        return jerr(400, "bad_request")
    changes = {}
    for key, clean in (("name", clean_habit_name), ("color", clean_hcolor), ("icon", clean_icon),
                       ("description", clean_hdesc), ("kind", clean_kind), ("goal", clean_goal),
                       ("remind", clean_reminds), ("htype", clean_htype), ("target", clean_target),
                       ("category", clean_cat), ("goal_period", clean_period)):
        if key in data:
            v = clean(data[key])
            if v is BAD:
                return jerr(400, "bad_request")
            changes[key] = v
    if not changes:
        return jerr(400, "bad_request")
    if not await update_habit(uid, int(request.match_info["id"]), changes):
        return jerr(404, "not_found")
    return web.json_response({"ok": True})


async def api_delete_habit(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    if not request.match_info["id"].isdigit():
        return jerr(400, "bad_request")
    if not await delete_habit(uid, int(request.match_info["id"])):
        return jerr(404, "not_found")
    return web.json_response({"ok": True})


async def api_log_habit(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    if not request.match_info["id"].isdigit():
        return jerr(400, "bad_request")
    data = await read_json(request)
    if data is None:
        return jerr(400, "bad_request")
    raw = data.get("date")
    if not isinstance(raw, str):
        return jerr(400, "bad_request")
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return jerr(400, "bad_request")
    today = today_iran()
    if day > today or day < today - timedelta(days=LOG_DAYS - 1):
        return jerr(400, "date_out_of_range")
    if "value" in data:
        val = data["value"]
        if isinstance(val, bool) or not isinstance(val, int) or not 0 <= val <= MAX_VALUE:
            return jerr(400, "bad_request")
        done = None
    else:
        val = None
        done = data.get("done")
        if not isinstance(done, bool):
            return jerr(400, "bad_request")
    hid = int(request.match_info["id"])
    if not await habit_owned(uid, hid):
        return jerr(404, "not_found")
    await set_habit_log(uid, hid, day, done, val)
    return web.json_response({"ok": True})


GOAL_PERIODS = {"none", "daily", "week", "month"}
MAX_REMINDS = 5


def clean_period(v):
    return v if isinstance(v, str) and v in GOAL_PERIODS else BAD


def clean_reminds(v):
    """یک یا چند ساعت یادآور (حداکثر ۵). خروجی: رشتهٔ «۰۸:۰۰,۱۳:۰۰» یا None."""
    if v is None or v == "" or v == []:
        return None
    items = [v] if isinstance(v, str) else v
    if not isinstance(items, list) or len(items) > MAX_REMINDS:
        return BAD
    out = []
    for it in items:
        if not isinstance(it, str) or not TIME_RE.fullmatch(it):
            return BAD
        if it not in out:
            out.append(it)
    return ",".join(sorted(out))


def _count(done: set, lo: date, hi: date) -> int:
    return sum(1 for d in done if lo <= d <= hi)


def goal_units(done: set, period: str, goal, today: date) -> int:
    """چند دورهٔ پیاپی هدف را رسیده‌اند.
    daily: روزهای پیاپی؛ week: هفته‌های پیاپی (شنبه تا جمعه) با حداقل goal روز؛
    month: ماه‌های پیاپی با حداقل goal روز. دورهٔ جاری اگر هنوز نرسیده باشد، شمرده نمی‌شود."""
    if not goal or period == "none":
        return 0
    if period == "daily":
        return streaks(done, today)[0]
    if period == "week":
        start = today - timedelta(days=(today.weekday() + 2) % 7)
        if _count(done, start, today) < goal:
            start -= timedelta(days=7)
        units = 0
        while units < 520 and _count(done, start, start + timedelta(days=6)) >= goal:
            units += 1
            start -= timedelta(days=7)
        return units
    first = today.replace(day=1)
    if _count(done, first, today) < goal:
        first = (first - timedelta(days=1)).replace(day=1)
    units = 0
    while units < 240:
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        if _count(done, first, last) < goal:
            break
        units += 1
        first = (first - timedelta(days=1)).replace(day=1)
    return units


async def pending_monthly_reports(ym: str) -> list[int]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT DISTINCT h.chat_id FROM habits h WHERE NOT EXISTS (SELECT 1 FROM monthly_report_sent m "
            "WHERE m.ym=%s AND m.chat_id=h.chat_id) ORDER BY h.chat_id", (ym,))
        return [r[0] for r in await cur.fetchall()]


async def mark_report_sent(ym: str, chat_id: int) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO monthly_report_sent (ym, chat_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (ym, chat_id))


async def build_monthly_report(chat_id: int, jy: int, jm: int) -> str:
    """گزارش یک ماه شمسی برای همهٔ عادت‌های یک کاربر."""
    start = jalali_to_date(jy, jm, 1)
    end = jalali_to_date(jy, jm, month_length(jy, jm))
    today = today_iran()
    by: dict[int, dict] = {}
    for hid, day, val in await get_habit_logs(chat_id):
        by.setdefault(hid, {})[day] = val
    lines, rates = [], []
    for r in await get_habits(chat_id):
        h = habit_json(r, by.get(r[0], {}), today)
        created = date.fromisoformat(h["created"])
        eff_start = max(start, created)
        total = (end - eff_start).days + 1
        if total <= 0:
            continue
        cnt = sum(1 for x in h["done"] if eff_start <= date.fromisoformat(x) <= end)
        pct = round(cnt * 100 / total)
        rates.append(pct)
        lines.append(f"{h['icon']} {h['name']}: {fa(cnt)} از {fa(total)} روز ({fa(pct)}٪)")
    head = f"📊 گزارش ماه {MONTHS[jm - 1]} {fa(jy)}"
    if not lines:
        return head + "\n\nعادتی در این ماه ثبت نشده است."
    avg = round(sum(rates) / len(rates))
    return head + "\n\n" + "\n".join(lines) + f"\n\nمیانگین انجام: {fa(avg)}٪"


async def overdue_tasks_for_digest(jy: int, jm: int, jd: int) -> dict[int, list]:
    """کارهای انجام‌نشده با تاریخ گذشته، برای کاربرانی که اشتراک فعال دارند. {chat_id: [(id, متن, y, m, d)]}"""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT chat_id, id, text, jy, jm, jd FROM tasks WHERE NOT done "
            "AND (jy, jm, jd) < (%s, %s, %s) ORDER BY chat_id, jy, jm, jd, id", (jy, jm, jd))
        rows = await cur.fetchall()
    grouped: dict[int, list] = {}
    for chat_id, tid, text, y, m, d in rows:
        grouped.setdefault(chat_id, []).append((tid, text, y, m, d))
    result = {}
    for chat_id, items in grouped.items():
        if await has_access(chat_id):
            result[chat_id] = items
    return result


async def claim_overdue_digest(chat_id: int, day: date) -> bool:
    """خلاصهٔ کارهای عقب‌افتاده امروز برای این کاربر قبلاً فرستاده شده؟ اگر نه، علامت می‌زند و True می‌دهد."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO overdue_digest_sent (chat_id, day) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING 1",
            (chat_id, day))
        return bool(await cur.fetchone())


# ======================================================================
# خروجی اکسل (CSV با BOM برای باز شدن درست فارسی در اکسل) و ارسال به چت کاربر
# ======================================================================
TASK_STATUS_FA = {"not_started": "آغاز نشده", "in_progress": "در حال انجام", "done": "اتمام یافته", "not_done": "انجام نشده"}
PRIO_FA = ["بدون اولویت", "قرمز", "نارنجی", "زرد", "سبز", "آبی"]


def _csv_bytes(header: list, rows: list) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(r)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


async def send_document(chat_id: int, filename: str, data: bytes, caption: str) -> bool:
    """فایل را از طریق API همان پیام‌رسان (تلگرام یا بله) به چت کاربر می‌فرستد."""
    base = BOT_API_BASE or "https://api.telegram.org/bot"
    url = f"{base}{TOKEN}/sendDocument"
    form = FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("caption", caption[:1000])
    form.add_field("document", data, filename=filename, content_type="text/csv")
    try:
        async with ClientSession() as session:
            async with session.post(url, data=form, timeout=30) as resp:
                body = await resp.json(content_type=None)
                return bool(isinstance(body, dict) and body.get("ok"))
    except Exception as e:
        print("ارسال فایل خروجی ناموفق بود:", e, flush=True)
        return False


async def api_export_tasks(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    cy, cm, _ = gregorian_to_jalali(*today_iran().timetuple()[:3])
    try:
        y = int(request.query.get("y", cy))
        m = int(request.query.get("m", cm))
    except ValueError:
        return jerr(400, "bad_request")
    if not (1300 <= y <= 1600 and 1 <= m <= 12):
        return jerr(400, "bad_request")
    rows = []
    for raw in await get_month_tasks(uid, y, m):
        t = task_json(raw)
        subs = " | ".join(("✓ " if x.get("done") else "✗ ") + x.get("t", "") for x in t["subs"])
        rows.append([
            f"{t['y']:04d}/{t['m']:02d}/{t['d']:02d}", t["t"], t["desc"], PRIO_FA[t["prio"] or 0],
            TASK_STATUS_FA.get(t["status"], t["status"]), t["owner"], t["rating"], t["pct"],
            "، ".join(t["tags"]), subs, t["remind"] or "",
        ])
    header = ["تاریخ", "عنوان", "توضیحات", "اولویت", "وضعیت", "مالک", "امتیاز", "درصد پیشرفت",
              "برچسب‌ها", "زیرکارها", "یادآور"]
    data = _csv_bytes(header, rows)
    ok = await send_document(uid, f"vazaif-{y}-{m:02d}.csv", data,
                             f"📊 خروجی وظایف {MONTHS[m - 1]} {fa(y)} ({fa(len(rows))} کار)")
    return web.json_response({"ok": True}) if ok else jerr(502, "send_failed")


async def api_export_habits(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    today = today_iran()
    by: dict[int, dict] = {}
    for hid, day, val in await get_habit_logs(uid):
        by.setdefault(hid, {})[day] = val
    rows = []
    for r in await get_habits(uid):
        h = habit_json(r, by.get(r[0], {}), today)
        goal = h["goal"] or ""
        rows.append([
            h["name"], h["category"], "ترک عادت" if h["kind"] == "quit" else "ساختن عادت",
            {"yesno": "بله/خیر", "step": "قدم‌به‌قدم", "value": "مقدار دلخواه"}.get(h["htype"], h["htype"]),
            h["target"], goal, h["goal_period"], h["streak"], h["best"], len(h["done"]),
            "بله" if h["done_today"] else "خیر", h["remind"] or "", h["description"],
        ])
    header = ["عادت", "دسته", "نوع", "روش ثبت", "هدف روزانه", "هدف دوره‌ای", "دوره هدف",
              "زنجیره جاری", "بهترین زنجیره", "روزهای انجام (۳۶۵ روز)", "امروز انجام شد", "یادآور", "توضیحات"]
    data = _csv_bytes(header, rows)
    ok = await send_document(uid, f"habits-{today.isoformat()}.csv", data,
                             f"📊 خروجی عادت‌ها ({fa(len(rows))} عادت)")
    return web.json_response({"ok": True}) if ok else jerr(502, "send_failed")


async def index_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(INDEX_PATH, headers={"Cache-Control": "no-cache"})


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def create_web_app() -> web.Application:
    app = web.Application(middlewares=[security_headers, auth_middleware], client_max_size=16 * 1024)
    app.add_routes([
        web.get("/", index_page),
        web.get("/health", health),
        web.get("/api/me", api_me),
        web.post("/api/activate", api_activate),
        web.get("/api/tasks", api_list_tasks),
        web.get("/api/tags", api_list_tags),
        web.post("/api/export/tasks", api_export_tasks),
        web.post("/api/export/habits", api_export_habits),
        web.get("/api/habits", api_list_habits),
        web.post("/api/habits", api_create_habit),
        web.patch("/api/habits/{id}", api_update_habit),
        web.delete("/api/habits/{id}", api_delete_habit),
        web.post("/api/habits/{id}/log", api_log_habit),
        web.post("/api/tasks", api_create_task),
        web.patch("/api/tasks/{id}", api_update_task),
        web.delete("/api/tasks/{id}", api_delete_task),
    ])
    return app


async def start_web():
    """وب‌سرور را روی پورت Railway بالا می‌آورد و runner را برمی‌گرداند."""
    if not os.path.exists(INDEX_PATH):
        print("هشدار: فایل index.html کنار bot.py پیدا نشد؛ صفحهٔ اپ باز نمی‌شود.", flush=True)
    runner = web.AppRunner(create_web_app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"[مینی‌اپ] وب‌سرور روی پورت {PORT} اجرا شد | index.html: {os.path.exists(INDEX_PATH)}", flush=True)
    print(f"[مینی‌اپ] آدرس اپ: {WEBAPP_URL or 'تنظیم نشده'}", flush=True)
    return runner
