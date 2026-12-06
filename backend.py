"""بک‌اند: تنظیمات، دیتابیس، کلیدهای اشتراک و API مینی‌اپ."""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl

from aiohttp import web
from psycopg_pool import AsyncConnectionPool

from jalali import IRAN_TZ, MONTHS, fa, gregorian_to_jalali, month_length

# ======================================================================
# تنظیمات
# ======================================================================
TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)  # شناسهٔ عددی تلگرام صاحب ربات
SUPPORT_CONTACT = os.environ.get("SUPPORT_CONTACT", "")  # مثلاً @my_support (اختیاری)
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
MAX_TASK_LEN = 300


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
        # برای جدول‌های قدیمی که ستون done نداشتند
        await conn.execute("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS done BOOLEAN NOT NULL DEFAULT FALSE")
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


async def close_db() -> None:
    if pool is not None:
        await pool.close()


# ---------- وظایف ----------
async def get_month_tasks(chat_id: int, jy: int, jm: int) -> list[tuple]:
    """فهرست (id, روز، متن، انجام‌شده) برای یک ماه شمسی."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, jd, text, done FROM tasks WHERE chat_id=%s AND jy=%s AND jm=%s ORDER BY jd, id",
            (chat_id, jy, jm),
        )
        return await cur.fetchall()


async def create_task(chat_id: int, jy: int, jm: int, jd: int, text: str) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO tasks (chat_id, jy, jm, jd, text) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (chat_id, jy, jm, jd, text),
        )
        row = await cur.fetchone()
    return row[0]


async def update_task(chat_id: int, task_id: int, text: str | None = None, done: bool | None = None) -> bool:
    """متن و/یا وضعیت انجام‌شدن یک وظیفه را عوض می‌کند. فقط وظیفهٔ خود کاربر قابل تغییر است."""
    sets, params = [], []
    if text is not None:
        sets.append("text=%s")
        params.append(text)
    if done is not None:
        sets.append("done=%s")
        params.append(done)
    if not sets:
        return False
    params += [task_id, chat_id]
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE tasks SET " + ", ".join(sets) + " WHERE id=%s AND chat_id=%s RETURNING id",
            tuple(params),
        )
        return bool(await cur.fetchone())


async def delete_task(chat_id: int, task_id: int) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM tasks WHERE id=%s AND chat_id=%s RETURNING id",
            (task_id, chat_id),
        )
        return bool(await cur.fetchone())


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
    try:
        y, m = int(request.query.get("y", "")), int(request.query.get("m", ""))
    except ValueError:
        return jerr(400, "bad_request")
    if not (1300 <= y <= 1600 and 1 <= m <= 12):
        return jerr(400, "bad_request")
    days: dict[str, list] = {}
    for task_id, jd, text, done in await get_month_tasks(uid, y, m):
        days.setdefault(str(jd), []).append({"id": task_id, "t": text, "done": bool(done)})
    return web.json_response({"days": days})


async def api_create_task(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    data = await read_json(request)
    if data is None:
        return jerr(400, "bad_request")
    y, m, d = as_int(data.get("y")), as_int(data.get("m")), as_int(data.get("d"))
    text = str(data.get("text", "")).strip()[:MAX_TASK_LEN]
    if not valid_day(y, m, d) or not text:
        return jerr(400, "bad_request")
    task_id = await create_task(uid, y, m, d, text)
    return web.json_response({"id": task_id, "t": text, "done": False})


async def api_update_task(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    if not request.match_info["id"].isdigit():
        return jerr(400, "bad_request")
    data = await read_json(request) or {}
    done, text = data.get("done"), data.get("text")
    if done is not None and not isinstance(done, bool):
        return jerr(400, "bad_request")
    if text is not None:
        if not isinstance(text, str) or not text.strip():
            return jerr(400, "bad_request")
        text = text.strip()[:MAX_TASK_LEN]
    if done is None and text is None:
        return jerr(400, "bad_request")
    ok = await update_task(uid, int(request.match_info["id"]), text=text, done=done)
    return web.json_response({"ok": True, "t": text}) if ok else jerr(404, "not_found")


async def api_delete_task(request: web.Request) -> web.Response:
    uid = request["user_id"]
    if not await has_access(uid):
        return jerr(403, "no_access")
    if not request.match_info["id"].isdigit():
        return jerr(400, "bad_request")
    ok = await delete_task(uid, int(request.match_info["id"]))
    return web.json_response({"ok": True}) if ok else jerr(404, "not_found")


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
