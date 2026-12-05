import asyncio
import html
import os
import time
from datetime import datetime
from urllib.parse import quote

import aiohttp
import psycopg2
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

REF_DAYS = 1        # дней VIP за засчитанного друга
REF_MIN_MSGS = 5    # сообщений друга для засчёта реферала
REF_DAILY_CAP = 5   # макс. засчитанных рефералов в сутки
REF_MAX = 50        # макс. засчитанных рефералов всего
AUTOBAN_AT = 5      # автобан после стольких жалоб от разных людей
PAGE = 10           # медиа на страницу
USERS_PER_PAGE = 8  # пользователей на страницу в админ-панели

# Тарифы VIP за Telegram Stars: {дней: цена в звёздах}. Меняй под себя.
VIP_PLANS = {7: 50, 30: 150, 90: 350}

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ---------------- БАЗА (PostgreSQL) ----------------
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise SystemExit(
        "Не задана переменная окружения DATABASE_URL (строка подключения к Postgres)"
    )


class PG:
    """Тонкая обёртка над psycopg2: интерфейс как у sqlite3 (execute/commit),
    плюс автоматическое переподключение, если бесплатная база «уснула»."""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self.conn = None
        self._connect()

    def _connect(self):
        self.conn = psycopg2.connect(self.dsn, connect_timeout=15)
        self.conn.autocommit = True  # каждый запрос сохраняется сразу

    def execute(self, sql: str, params=()):
        sql = sql.replace("?", "%s")
        for attempt in (1, 2):
            try:
                cur = self.conn.cursor()
                cur.execute(sql, params)
                return cur
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                if attempt == 2:
                    raise
                try:
                    self.conn.close()
                except Exception:
                    pass
                self._connect()

    def commit(self):
        pass  # autocommit


db = PG(DATABASE_URL)

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id BIGINT PRIMARY KEY,
        gender TEXT,
        vip_until BIGINT DEFAULT 0,
        referrer BIGINT,
        refs INTEGER DEFAULT 0,
        banned INTEGER DEFAULT 0,
        msgs INTEGER DEFAULT 0,
        ref_paid INTEGER DEFAULT 0,
        username TEXT,
        name TEXT,
        created BIGINT DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS photos (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT,
        file_id TEXT,
        media_type TEXT DEFAULT 'photo',
        ts TIMESTAMP DEFAULT now()
    )""",
    "ALTER TABLE photos ADD COLUMN IF NOT EXISTS media_type TEXT DEFAULT 'photo'",
    """CREATE TABLE IF NOT EXISTS reports (
        id BIGSERIAL PRIMARY KEY,
        reporter BIGINT,
        target BIGINT,
        ts TIMESTAMP DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS payments (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT,
        charge_id TEXT UNIQUE,
        stars INTEGER,
        days INTEGER,
        refunded INTEGER DEFAULT 0,
        ts TIMESTAMP DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS ref_rewards (
        id BIGSERIAL PRIMARY KEY,
        referrer BIGINT,
        invited BIGINT UNIQUE,
        ts TIMESTAMP DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_photos_user ON photos (user_id)",
    "CREATE INDEX IF NOT EXISTS idx_reports_target ON reports (target)",
    "CREATE INDEX IF NOT EXISTS idx_users_referrer ON users (referrer)",
]
for _stmt in SCHEMA:
    try:
        db.execute(_stmt)
    except Exception as _e:  # например, гонка при одновременном старте двух копий
        print("schema warning:", _e)


def esc(s) -> str:
    return html.escape(str(s)) if s is not None else ""


def ensure_user(uid: int) -> bool:
    cur = db.execute(
        "INSERT INTO users (id, created) VALUES (?, ?) ON CONFLICT (id) DO NOTHING",
        (uid, int(time.time())),
    )
    db.commit()
    return cur.rowcount == 1


def touch(u):
    """Обновляет имя и username (только если пользователь уже есть в базе)."""
    db.execute(
        "UPDATE users SET username=?, name=? WHERE id=?",
        (u.username, u.full_name, u.id),
    )
    db.commit()


def user_exists(uid: int) -> bool:
    return db.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is not None


def get_gender(uid: int):
    row = db.execute("SELECT gender FROM users WHERE id=?", (uid,)).fetchone()
    return row[0] if row else None


def is_banned(uid: int) -> bool:
    row = db.execute("SELECT banned FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row and row[0])


def vip_until(uid: int) -> int:
    row = db.execute("SELECT vip_until FROM users WHERE id=?", (uid,)).fetchone()
    return row[0] if row else 0


def is_vip(uid: int) -> bool:
    return vip_until(uid) > time.time()


def add_vip(uid: int, days: int):
    base = max(int(time.time()), vip_until(uid))
    db.execute("UPDATE users SET vip_until=? WHERE id=?", (base + days * 86400, uid))
    db.commit()


# ---------------- СОСТОЯНИЕ ----------------
waiting: dict[int, str | None] = {}  # uid -> желаемый пол (None = любой)
pairs: dict[int, int] = {}
admin_wait: set[int] = set()  # админ ждёт ввода ID

PRIVATE = F.chat.type == "private"
ADMIN = F.from_user.id == ADMIN_ID

# ---------------- ОФОРМЛЕНИЕ ----------------
LINE = "━━━━━━━━━━━━━━"

BTN_SEARCH = "🚀 Найти собеседника"
BTN_NEXT = "⏭ Следующий"
BTN_STOP = "⛔ Стоп"
BTN_SEARCH_M = "👨 Парня 💎"
BTN_SEARCH_F = "👩 Девушку 💎"
BTN_VIP = "💎 VIP"
BTN_REF = "👥 Друзья"
BTN_REPORT = "🚩 Жалоба"
BTN_HELP = "ℹ️ Помощь"
BTN_ADMIN = "🛠 Админ-панель"

# старые подписи кнопок: у пользователей может остаться прежняя клавиатура
T_SEARCH = {BTN_SEARCH, BTN_NEXT, "🔎 Поиск"}
T_SEARCH_M = {BTN_SEARCH_M, "👨 Искать парня 💎"}
T_SEARCH_F = {BTN_SEARCH_F, "👩 Искать девушку 💎"}
T_STOP = {BTN_STOP}
T_VIP = {BTN_VIP}
T_REF = {BTN_REF, "👥 Пригласить друга"}
T_REPORT = {BTN_REPORT, "🚩 Пожаловаться"}
T_HELP = {BTN_HELP}


def kb(*rows) -> InlineKeyboardMarkup:
    """rows: списки (текст, callback_data)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
        ]
    )


def main_kb(uid: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_SEARCH)],
        [KeyboardButton(text=BTN_NEXT), KeyboardButton(text=BTN_STOP)],
        [KeyboardButton(text=BTN_SEARCH_M), KeyboardButton(text=BTN_SEARCH_F)],
        [KeyboardButton(text=BTN_VIP), KeyboardButton(text=BTN_REF)],
        [KeyboardButton(text=BTN_REPORT), KeyboardButton(text=BTN_HELP)],
    ]
    if uid == ADMIN_ID:
        rows.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="Напиши сообщение собеседнику…",
    )


HELP = (
    "<b>🎭 Анонимный чат</b>\n"
    "<i>Знакомься с людьми без имён и профилей</i>\n\n"
    f"{LINE}\n"
    "🚀 <b>Найти собеседника</b> — случайный диалог\n"
    "⏭ <b>Следующий</b> — сменить собеседника\n"
    "💎 <b>VIP</b> — поиск парней и девушек\n"
    "👥 <b>Друзья</b> — приглашай и получай VIP\n"
    f"{LINE}\n\n"
)

MATCH = (
    "✨ <b>Собеседник найден!</b>\n\n"
    "<i>Поздоровайся первым 👋</i>\n\n"
    "<blockquote>/next — другой собеседник\n/stop — завершить диалог</blockquote>"
)


def vip_text(uid: int) -> str:
    until = vip_until(uid)
    if until > time.time():
        left = int((until - time.time()) // 86400) + 1
        status = f"🟢 <b>Активен</b> · осталось ~{left} дн."
    else:
        status = "🔴 <b>Не активен</b>"
    return (
        "<b>💎 VIP</b>\n\n"
        f"Статус: {status}\n\n"
        "<blockquote>👨👩 Поиск по полу: парней или девушек\n"
        "⚡ Ты сам выбираешь, с кем общаться</blockquote>\n\n"
        "Выбери тариф ⭐ или получи VIP бесплатно за друзей: кнопка «👥 Друзья»."
    )


def vip_kb() -> InlineKeyboardMarkup:
    badges = ["", "🔥 ", "👑 "]
    rows = []
    for i, (d, s) in enumerate(VIP_PLANS.items()):
        badge = badges[i] if i < len(badges) else ""
        rows.append([(f"{badge}{d} дней · {s} ⭐", f"buy:{d}")])
    return kb(*rows)


# ---------------- MIDDLEWARE ----------------
@dp.message.outer_middleware()
async def pre(handler, event, data):
    u = event.from_user
    if u:
        if u.id != ADMIN_ID and is_banned(u.id):
            return  # забаненным бот не отвечает
        touch(u)
    return await handler(event, data)


async def leave(uid: int, notify: bool = True):
    waiting.pop(uid, None)
    partner = pairs.pop(uid, None)
    if partner:
        pairs.pop(partner, None)
        if notify:
            await bot.send_message(
                partner,
                "👋 <b>Собеседник вышел</b>\n\n<i>Нажми «🚀 Найти собеседника», чтобы продолжить.</i>",
            )


# ---------------- СТАРТ / ПОЛ ----------------
@dp.message(CommandStart(), PRIVATE)
async def start(m: Message, command: CommandObject):
    uid = m.from_user.id
    is_new = ensure_user(uid)
    touch(m.from_user)

    arg = command.args or ""
    if is_new and arg.startswith("ref_") and arg[4:].isdigit():
        ref_id = int(arg[4:])
        if ref_id != uid and user_exists(ref_id):
            # награда придёт позже, см. count_message()
            db.execute("UPDATE users SET referrer=? WHERE id=?", (ref_id, uid))
            db.commit()

    if not get_gender(uid):
        await m.answer(
            "<b>👋 Добро пожаловать!</b>\n\n"
            "Выбери свой пол — так работает подбор собеседников.",
            reply_markup=kb([("👨 Парень", "g:m"), ("👩 Девушка", "g:f")]),
        )
        return
    await m.answer(HELP, reply_markup=main_kb(uid))


@dp.callback_query(F.data.startswith("g:"))
async def set_gender(c: CallbackQuery):
    uid = c.from_user.id
    if is_banned(uid):
        await c.answer()
        return
    ensure_user(uid)
    touch(c.from_user)
    db.execute("UPDATE users SET gender=? WHERE id=?", (c.data[2], uid))
    db.commit()
    await c.message.edit_text("✅ <b>Пол сохранён</b>")
    await c.message.answer(HELP, reply_markup=main_kb(uid))
    await c.answer()


@dp.message(F.text.in_(T_HELP), PRIVATE)
@dp.message(Command("help"), PRIVATE)
async def help_cmd(m: Message):
    await m.answer(HELP, reply_markup=main_kb(m.from_user.id))


# ---------------- РЕФЕРАЛКА / VIP ----------------
@dp.message(F.text.in_(T_REF), PRIVATE)
@dp.message(Command("ref"), PRIVATE)
async def ref(m: Message):
    me = await bot.me()
    n = db.execute("SELECT refs FROM users WHERE id=?", (m.from_user.id,)).fetchone()
    link = f"https://t.me/{me.username}?start=ref_{m.from_user.id}"
    share = (
        "https://t.me/share/url?url="
        + quote(link)
        + "&text="
        + quote("🎭 Анонимный чат — заходи!")
    )
    await m.answer(
        "<b>👥 Приглашай друзей</b>\n"
        f"Получай <b>+{REF_DAYS} дн. VIP</b> за каждого друга\n\n"
        f"{LINE}\n"
        "🔗 <b>Твоя ссылка</b> (нажми, чтобы скопировать):\n"
        f"<code>{link}</code>\n"
        f"{LINE}\n\n"
        f"<blockquote>Друг должен выбрать пол и отправить {REF_MIN_MSGS} сообщений "
        "в чате с незнакомым собеседником.</blockquote>\n\n"
        f"📊 Засчитано друзей: <b>{n[0] if n else 0}</b>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="📤 Поделиться ссылкой", url=share)]]
        ),
    )


@dp.message(F.text.in_(T_VIP), PRIVATE)
@dp.message(Command("vip"), PRIVATE)
async def vip(m: Message):
    await m.answer(vip_text(m.from_user.id), reply_markup=vip_kb())


# ---------------- ОПЛАТА ЗВЁЗДАМИ ----------------
def parse_plan(payload: str):
    if payload.startswith("vip:") and payload[4:].isdigit():
        days = int(payload[4:])
        if days in VIP_PLANS:
            return days
    return None


@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery):
    uid = c.from_user.id
    days = parse_plan("vip:" + c.data[4:])
    if is_banned(uid) or not days:
        await c.answer()
        return
    await c.answer()
    await bot.send_invoice(
        chat_id=uid,
        title=f"VIP на {days} дн.",
        description="Поиск собеседника по полу в анонимном чате.",
        payload=f"vip:{days}",
        currency="XTR",  # Telegram Stars
        prices=[LabeledPrice(label=f"VIP {days} дн.", amount=VIP_PLANS[days])],
    )


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    days = parse_plan(q.invoice_payload)
    ok = bool(days) and q.total_amount == VIP_PLANS[days] and not is_banned(q.from_user.id)
    await q.answer(
        ok=ok, error_message=None if ok else "Не удалось оформить покупку. Попробуй ещё раз."
    )


@dp.message(F.successful_payment)
async def paid(m: Message):
    sp = m.successful_payment
    days = parse_plan(sp.invoice_payload)
    uid = m.from_user.id
    if not days:
        return
    ensure_user(uid)
    cur = db.execute(
        "INSERT INTO payments (user_id, charge_id, stars, days) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (charge_id) DO NOTHING RETURNING id",
        (uid, sp.telegram_payment_charge_id, sp.total_amount, days),
    )
    pay_row = cur.fetchone()
    if pay_row is None:
        return  # этот платёж уже обработан
    pay_id = pay_row[0]
    add_vip(uid, days)
    await m.answer(
        "🎉 <b>Оплата прошла!</b>\n\n"
        f"💎 VIP на <b>{days} дн.</b> активирован.\n"
        "<i>Теперь доступен поиск по полу.</i>"
    )
    if ADMIN_ID:
        await bot.send_message(
            ADMIN_ID,
            f"💰 <b>Покупка VIP</b>\nuser <code>{uid}</code> · {days} дн. · "
            f"{sp.total_amount} ⭐ · платёж #{pay_id}",
        )


@dp.message(Command("paysupport"), PRIVATE)
async def paysupport(m: Message, command: CommandObject):
    if not command.args:
        await m.answer(
            "<b>💬 Проблема с оплатой?</b>\n\n"
            "Напиши: <code>/paysupport описание проблемы</code>\n"
            "<i>Администратор разберётся и при необходимости вернёт звёзды.</i>"
        )
        return
    if ADMIN_ID:
        await bot.send_message(
            ADMIN_ID,
            f"💬 <b>Вопрос по оплате</b> от <code>{m.from_user.id}</code>:\n{esc(command.args[:500])}",
        )
    await m.answer("✅ Сообщение отправлено администратору.")


@dp.message(Command("refund"), PRIVATE, ADMIN)
async def refund(m: Message, command: CommandObject):
    if not (command.args and command.args.isdigit()):
        await m.answer("Использование: /refund [номер платежа]")
        return
    row = db.execute(
        "SELECT user_id, charge_id, days, refunded FROM payments WHERE id=?",
        (int(command.args),),
    ).fetchone()
    if not row:
        await m.answer("Платёж не найден.")
        return
    uid, charge, days, refunded = row
    if refunded:
        await m.answer("Этот платёж уже возвращён.")
        return
    try:
        await bot.refund_star_payment(user_id=uid, telegram_payment_charge_id=charge)
    except Exception as e:
        await m.answer(f"Не удалось вернуть звёзды: {esc(e)}")
        return
    db.execute("UPDATE payments SET refunded=1 WHERE id=?", (int(command.args),))
    db.execute(
        "UPDATE users SET vip_until=GREATEST(0, vip_until - ?) WHERE id=?", (days * 86400, uid)
    )
    db.commit()
    await m.answer("✅ Звёзды возвращены, VIP снят.")


# ---------------- ПОИСК ----------------
async def find(m: Message, pref):
    uid = m.from_user.id
    ensure_user(uid)
    me = get_gender(uid)
    if not me:
        await m.answer("Сначала выбери пол: /start")
        return
    if pref and not is_vip(uid):
        await m.answer(
            "<b>💎 Только для VIP</b>\n<i>Поиск по полу открывается с VIP.</i>\n\n"
            + vip_text(uid),
            reply_markup=vip_kb(),
        )
        return

    await leave(uid)

    for w, wpref in list(waiting.items()):
        if w == uid:
            continue
        if pref and get_gender(w) != pref:
            continue
        if wpref and me != wpref:
            continue
        del waiting[w]
        pairs[uid], pairs[w] = w, uid
        await m.answer(MATCH)
        await bot.send_message(w, MATCH)
        await notify_admin_panel(uid, w)
        return

    waiting[uid] = pref
    target = {"m": "парня 👨", "f": "девушку 👩"}.get(pref, "собеседника")
    await m.answer(
        f"🔎 <b>Ищу {target}…</b>\n<i>Как только найду, сразу напишу.</i>"
    )


@dp.message(F.text.in_(T_SEARCH), PRIVATE)
@dp.message(Command("search", "next"), PRIVATE)
async def h_search(m: Message):
    await find(m, None)


@dp.message(F.text.in_(T_SEARCH_M), PRIVATE)
@dp.message(Command("search_m"), PRIVATE)
async def h_search_m(m: Message):
    await find(m, "m")


@dp.message(F.text.in_(T_SEARCH_F), PRIVATE)
@dp.message(Command("search_f"), PRIVATE)
async def h_search_f(m: Message):
    await find(m, "f")


@dp.message(F.text.in_(T_STOP), PRIVATE)
@dp.message(Command("stop"), PRIVATE)
async def stop(m: Message):
    await leave(m.from_user.id)
    await m.answer(
        "⛔ <b>Диалог завершён</b>\n\n<i>Нажми «🚀 Найти собеседника», чтобы начать новый.</i>"
    )


# ---------------- ЖАЛОБЫ / БАН ----------------
@dp.message(F.text.in_(T_REPORT), PRIVATE)
@dp.message(Command("report"), PRIVATE)
async def report(m: Message):
    uid = m.from_user.id
    target = pairs.get(uid)
    if not target:
        await m.answer("💤 <b>Ты сейчас не в диалоге</b>")
        return
    db.execute("INSERT INTO reports (reporter, target) VALUES (?, ?)", (uid, target))
    db.commit()
    n = db.execute(
        "SELECT COUNT(DISTINCT reporter) FROM reports WHERE target=?", (target,)
    ).fetchone()[0]
    await leave(uid)
    await m.answer(
        "🚩 <b>Жалоба отправлена</b>\n\n<i>Диалог завершён. Спасибо, мы разберёмся!</i>"
    )
    if ADMIN_ID:
        await bot.send_message(
            ADMIN_ID,
            f"🚩 <b>Жалоба</b> на <code>{target}</code>\nОт разных людей: <b>{n}</b>",
            reply_markup=kb([("👤 Открыть профиль", f"adm:u:{target}")]),
        )
    if n >= AUTOBAN_AT:
        await do_ban(target)


async def do_ban(uid: int):
    ensure_user(uid)
    row = db.execute(
        "SELECT referrer, ref_paid FROM users WHERE id=?", (uid,)
    ).fetchone()
    if row and row[0] and row[1] == 1:
        # награда за забаненного реферала отзывается
        db.execute(
            "UPDATE users SET vip_until=GREATEST(0, vip_until - ?) WHERE id=?",
            (REF_DAYS * 86400, row[0]),
        )
        db.execute("UPDATE users SET ref_paid=3 WHERE id=?", (uid,))
    db.execute("UPDATE users SET banned=1 WHERE id=?", (uid,))
    db.commit()
    await leave(uid)


# ---------------- АДМИН: ВСПОМОГАТЕЛЬНОЕ ----------------
def stats_text() -> str:
    q = lambda s, a=(): db.execute(s, a).fetchone()[0]
    now = int(time.time())
    return (
        "<b>📊 Статистика</b>\n\n"
        f"👥 Пользователей: <b>{q('SELECT COUNT(*) FROM users')}</b>\n"
        f"💎 VIP сейчас: <b>{q('SELECT COUNT(*) FROM users WHERE vip_until>?', (now,))}</b>\n"
        f"🚫 Забанено: <b>{q('SELECT COUNT(*) FROM users WHERE banned=1')}</b>\n"
        f"🎬 Медиа (фото/видео/кружки): <b>{q('SELECT COUNT(*) FROM photos')}</b>\n"
        f"🚩 Жалоб: <b>{q('SELECT COUNT(*) FROM reports')}</b>\n"
        f"💰 Покупок VIP: <b>{q('SELECT COUNT(*) FROM payments WHERE refunded=0')}</b> "
        f"на <b>{q('SELECT COALESCE(SUM(stars), 0) FROM payments WHERE refunded=0')}</b> ⭐\n\n"
        f"💬 В диалогах: <b>{len(pairs)}</b> · 🔎 в поиске: <b>{len(waiting)}</b>"
    )


def refs_text(uid: int) -> str:
    rows = db.execute(
        "SELECT id, msgs, ref_paid, banned FROM users WHERE referrer=?", (uid,)
    ).fetchall()
    if not rows:
        return "Рефералов нет."
    status = {0: "⏳ ожидает", 1: "✅ засчитан", 2: "➖ не засчитан", 3: "↩️ отозван"}
    lines = [
        f"<code>{rid}</code> · сообщений: {msgs} · {status.get(paid, '?')}{' · 🚫' if banned else ''}"
        for rid, msgs, paid, banned in rows[:50]
    ]
    return "<b>👥 Приглашённые</b>\n\n" + "\n".join(lines)


def profile(uid: int):
    """Возвращает (текст, клавиатура) или None, если пользователя нет."""
    row = db.execute(
        "SELECT gender, vip_until, referrer, refs, banned, msgs, username, name, created "
        "FROM users WHERE id=?",
        (uid,),
    ).fetchone()
    if not row:
        return None
    gender, vip_ts, referrer, refs, banned, msgs, username, name, created = row
    q = lambda s: db.execute(s, (uid,)).fetchone()[0]
    reports_on = q("SELECT COUNT(DISTINCT reporter) FROM reports WHERE target=?")
    media_n = q("SELECT COUNT(*) FROM photos WHERE user_id=?")
    invited = q("SELECT COUNT(*) FROM users WHERE referrer=?")
    gl = {"m": "👨 парень", "f": "👩 девушка"}.get(gender, "не выбран")
    vip_text_ = (
        "💎 до " + datetime.fromtimestamp(vip_ts).strftime("%d.%m.%Y")
        if vip_ts > time.time()
        else "нет"
    )
    reg = datetime.fromtimestamp(created).strftime("%d.%m.%Y %H:%M") if created else "—"
    state = (
        "в диалоге" if uid in pairs else "в поиске" if uid in waiting else "не в диалоге"
    )
    text = (
        "<b>👤 Профиль</b>\n"
        f"{LINE}\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"📛 Имя: {esc(name) or '—'}\n"
        f"🔗 Username: {'@' + esc(username) if username else '—'}\n"
        f"⚧ Пол: {gl}\n"
        f"💎 VIP: {vip_text_}\n"
        f"📍 Статус: {'🚫 <b>забанен</b>' if banned else '🟢 активен'} ({state})\n"
        f"{LINE}\n"
        f"📅 Регистрация: {reg}\n"
        f"💬 Сообщений: <b>{msgs}</b>\n"
        f"🎬 Медиа: <b>{media_n}</b>\n"
        f"🚩 Жалоб на него: <b>{reports_on}</b>\n"
        f"👥 Пригласил его: {('<code>' + str(referrer) + '</code>') if referrer else '—'}\n"
        f"🤝 Привёл друзей: <b>{invited}</b> (засчитано: {refs})"
    )
    ban_btn = (
        ("✅ Разбанить", f"adm:unban:{uid}") if banned else ("🚫 Забанить", f"adm:ban:{uid}")
    )
    return text, kb(
        [ban_btn, ("💎 +7 дн.", f"adm:vip:{uid}:7")],
        [("🎬 Медиа", f"adm:uphotos:{uid}"), ("👥 Приглашённые", f"adm:refs:{uid}")],
        [("⬅️ В меню", "adm:menu")],
    )


def adm_menu_kb() -> InlineKeyboardMarkup:
    return kb(
        [("📊 Статистика", "adm:stats"), ("🎬 Все медиа", "adm:photos:1")],
        [("👥 Пользователи", "adm:users:1"), ("🚩 Жалобы", "adm:reports")],
        [("🔍 Найти по ID", "adm:find")],
    )


def back_kb() -> InlineKeyboardMarkup:
    return kb([("⬅️ В меню", "adm:menu")])


def users_page(page: int):
    total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    rows = db.execute(
        "SELECT id, name, gender, banned, vip_until FROM users "
        "ORDER BY created DESC, id DESC LIMIT ? OFFSET ?",
        (USERS_PER_PAGE, (page - 1) * USERS_PER_PAGE),
    ).fetchall()
    now = time.time()
    buttons = []
    for uid, name, g, banned, vip_ts in rows:
        gl = {"m": "👨", "f": "👩"}.get(g, "❔")
        mark = "🚫" if banned else ("💎" if vip_ts > now else "")
        label = f"{gl}{mark} {uid} {name or ''}"[:60]
        buttons.append([(label, f"adm:u:{uid}")])
    nav = []
    if page > 1:
        nav.append(("◀️", f"adm:users:{page - 1}"))
    if page * USERS_PER_PAGE < total:
        nav.append(("▶️", f"adm:users:{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append([("⬅️ В меню", "adm:menu")])
    return f"<b>👥 Пользователи</b>: {total} · стр. {page}", kb(*buttons)


def reports_page():
    rows = db.execute(
        "SELECT target, COUNT(DISTINCT reporter) c FROM reports "
        "GROUP BY target ORDER BY c DESC LIMIT 10"
    ).fetchall()
    buttons = [[(f"{t} — жалоб: {c}", f"adm:u:{t}")] for t, c in rows]
    buttons.append([("⬅️ В меню", "adm:menu")])
    text = "<b>🚩 Больше всего жалоб</b>" if rows else "Жалоб пока нет."
    return text, kb(*buttons)


async def send_photos(chat_id: int, page: int, user_id: int | None = None):
    where = "WHERE user_id=?" if user_id else ""
    args = (user_id,) if user_id else ()
    total = db.execute(f"SELECT COUNT(*) FROM photos {where}", args).fetchone()[0]
    rows = db.execute(
        f"SELECT id, user_id, file_id, COALESCE(media_type, 'photo') FROM photos {where} "
        "ORDER BY id DESC LIMIT ? OFFSET ?",
        args + (PAGE, (page - 1) * PAGE),
    ).fetchall()
    if not rows:
        await bot.send_message(chat_id, f"🎬 Медиа нет. Всего: {total}")
        return

    album = []
    notes = []
    for pid, uid, fid, mtype in rows:
        caption = f"#{pid} | user {uid}"
        if mtype == "video":
            album.append(InputMediaVideo(media=fid, caption=caption))
        elif mtype == "video_note":
            notes.append((pid, uid, fid))
        else:
            album.append(InputMediaPhoto(media=fid, caption=caption))

    # Фото и обычные видео отправляем альбомом
    if album:
        await bot.send_media_group(chat_id, album)

    # Кружки нельзя добавить в альбом — отправляем по одному с подписью
    for pid, uid, fid in notes:
        try:
            await bot.send_video_note(chat_id, video_note=fid)
            await bot.send_message(chat_id, f"⭕️ Кружок #{pid} | user <code>{uid}</code>")
        except Exception:
            pass

    pages = (total + PAGE - 1) // PAGE
    markup = None
    if page < pages:
        cb = f"adm:uphotos:{user_id}:{page + 1}" if user_id else f"adm:photos:{page + 1}"
        markup = kb([("➡️ Дальше", cb)])
    await bot.send_message(
        chat_id, f"🎬 Страница <b>{page}/{pages}</b> · всего: {total}", reply_markup=markup
    )


async def edit(msg: Message, text: str, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup)
    except Exception:
        pass  # например, текст не изменился


async def show_profile(msg: Message, uid: int):
    p = profile(uid)
    if not p:
        await edit(msg, "Пользователь не найден.", back_kb())
    else:
        await edit(msg, p[0], p[1])


# ---------------- АДМИН: ПАНЕЛЬ ВО ВРЕМЯ ДИАЛОГА ----------------
def peer_panel(uid: int):
    """Панель с данными собеседника, которая показывается админу в его диалоге."""
    row = db.execute(
        "SELECT gender, vip_until, msgs, username, name FROM users WHERE id=?", (uid,)
    ).fetchone()
    if not row:
        return None
    gender, vip_ts, msgs, username, name = row
    q = lambda s: db.execute(s, (uid,)).fetchone()[0]
    gl = {"m": "👨 парень", "f": "👩 девушка"}.get(gender, "не выбран")
    text = (
        "<b>🛠 Панель собеседника</b>\n"
        f"{LINE}\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"📛 Имя: {esc(name) or '—'}\n"
        f"🔗 Username: {'@' + esc(username) if username else '—'}\n"
        f"⚧ Пол: {gl}\n"
        f"💎 VIP: {'да' if vip_ts > time.time() else 'нет'}\n"
        f"{LINE}\n"
        f"💬 Сообщений: <b>{msgs}</b>\n"
        f"🎬 Медиа: <b>{q('SELECT COUNT(*) FROM photos WHERE user_id=?')}</b>\n"
        f"🚩 Жалоб: <b>{q('SELECT COUNT(DISTINCT reporter) FROM reports WHERE target=?')}</b>"
    )
    return text, kb(
        [("🚫 Бан и выход", f"adm:pban:{uid}"), ("🎬 Медиа", f"adm:uphotos:{uid}")],
        [("👤 Полный профиль", f"adm:u:{uid}"), ("🔄 Обновить", f"adm:peer:{uid}")],
    )


async def notify_admin_panel(a: int, b: int):
    """Если в новой паре есть админ, отправляет ему панель собеседника."""
    if ADMIN_ID not in (a, b):
        return
    peer = b if a == ADMIN_ID else a
    p = peer_panel(peer)
    if p:
        try:
            await bot.send_message(ADMIN_ID, p[0], reply_markup=p[1])
        except Exception:
            pass


@dp.message(Command("panel"), PRIVATE, ADMIN)
async def panel_cmd(m: Message):
    peer = pairs.get(m.from_user.id)
    if not peer:
        await m.answer("💤 Ты сейчас не в диалоге.")
        return
    p = peer_panel(peer)
    if p:
        await m.answer(p[0], reply_markup=p[1])


# ---------------- АДМИН: ПАНЕЛЬ ----------------
@dp.message(F.text == BTN_ADMIN, PRIVATE, ADMIN)
@dp.message(Command("admin"), PRIVATE, ADMIN)
async def admin_panel(m: Message):
    await m.answer("<b>🛠 Админ-панель</b>", reply_markup=adm_menu_kb())


@dp.callback_query(F.data.startswith("adm:"), F.from_user.id == ADMIN_ID)
async def adm_cb(c: CallbackQuery):
    p = c.data.split(":")
    act, msg = p[1], c.message
    await c.answer()
    if act == "menu":
        await edit(msg, "<b>🛠 Админ-панель</b>", adm_menu_kb())
    elif act == "stats":
        await edit(msg, stats_text(), back_kb())
    elif act == "users":
        text, markup = users_page(int(p[2]))
        await edit(msg, text, markup)
    elif act == "reports":
        text, markup = reports_page()
        await edit(msg, text, markup)
    elif act == "find":
        admin_wait.add(c.from_user.id)
        await edit(msg, "🔍 Пришли числовой ID пользователя.", back_kb())
    elif act == "photos":
        await send_photos(msg.chat.id, int(p[2]))
    elif act == "u":
        await show_profile(msg, int(p[2]))
    elif act == "ban":
        await do_ban(int(p[2]))
        await show_profile(msg, int(p[2]))
    elif act == "unban":
        db.execute("UPDATE users SET banned=0 WHERE id=?", (int(p[2]),))
        db.commit()
        await show_profile(msg, int(p[2]))
    elif act == "vip":
        add_vip(int(p[2]), int(p[3]))
        await show_profile(msg, int(p[2]))
    elif act == "uphotos":
        await send_photos(msg.chat.id, int(p[3]) if len(p) > 3 else 1, user_id=int(p[2]))
    elif act == "peer":
        uid = int(p[2])
        if pairs.get(ADMIN_ID) != uid:
            await edit(
                msg,
                f"Диалог с <code>{uid}</code> уже завершён.",
                kb([("👤 Профиль", f"adm:u:{uid}")]),
            )
        else:
            pp = peer_panel(uid)
            if pp:
                await edit(msg, pp[0], pp[1])
    elif act == "pban":
        await do_ban(int(p[2]))
        await edit(msg, f"🚫 <code>{p[2]}</code> забанен, диалог завершён.", back_kb())
    elif act == "refs":
        await msg.answer(refs_text(int(p[2])))


@dp.message(Command("user"), PRIVATE, ADMIN)
async def user_cmd(m: Message, command: CommandObject):
    if not (command.args and command.args.strip().isdigit()):
        await m.answer("Использование: /user [id]")
        return
    p = profile(int(command.args.strip()))
    if not p:
        await m.answer("Пользователь не найден.")
        return
    await m.answer(p[0], reply_markup=p[1])


@dp.message(PRIVATE, ADMIN, lambda m: m.from_user.id in admin_wait)
async def admin_find(m: Message):
    admin_wait.discard(m.from_user.id)
    if not (m.text and m.text.strip().isdigit()):
        await m.answer("Нужен числовой ID.", reply_markup=adm_menu_kb())
        return
    p = profile(int(m.text.strip()))
    if not p:
        await m.answer("Пользователь не найден.", reply_markup=adm_menu_kb())
        return
    await m.answer(p[0], reply_markup=p[1])


@dp.message(Command("ban"), PRIVATE, ADMIN)
async def ban(m: Message, command: CommandObject):
    if not (command.args and command.args.isdigit()):
        await m.answer("Использование: /ban [id]")
        return
    await do_ban(int(command.args))
    await m.answer("🚫 Забанен.")


@dp.message(Command("unban"), PRIVATE, ADMIN)
async def unban(m: Message, command: CommandObject):
    if not (command.args and command.args.isdigit()):
        await m.answer("Использование: /unban [id]")
        return
    db.execute("UPDATE users SET banned=0 WHERE id=?", (int(command.args),))
    db.commit()
    await m.answer("✅ Разбанен.")


@dp.message(Command("givevip"), PRIVATE, ADMIN)
async def givevip(m: Message, command: CommandObject):
    parts = (command.args or "").split()
    if len(parts) != 2 or not all(x.isdigit() for x in parts):
        await m.answer("Использование: /givevip [id] [дни]")
        return
    ensure_user(int(parts[0]))
    add_vip(int(parts[0]), int(parts[1]))
    await m.answer("💎 VIP выдан.")


@dp.message(Command("stats"), PRIVATE, ADMIN)
async def stats(m: Message):
    await m.answer(stats_text())


@dp.message(Command("photos"), PRIVATE, ADMIN)
async def photos(m: Message, command: CommandObject):
    page = int(command.args) if command.args and command.args.isdigit() else 1
    await send_photos(m.chat.id, page)


@dp.message(Command("refs"), PRIVATE, ADMIN)
async def refs(m: Message, command: CommandObject):
    if not (command.args and command.args.isdigit()):
        await m.answer("Использование: /refs [id пригласившего]")
        return
    await m.answer(refs_text(int(command.args)))


# ---------------- ПЕРЕСЫЛКА ----------------
async def count_message(uid: int, partner: int):
    """Засчитывает реферала, когда друг реально начал общаться."""
    db.execute("UPDATE users SET msgs=msgs+1 WHERE id=?", (uid,))
    db.commit()
    row = db.execute(
        "SELECT referrer, ref_paid, msgs, gender FROM users WHERE id=?", (uid,)
    ).fetchone()
    if not row:
        return
    referrer, paid_, msgs, gender = row
    if not referrer or paid_ or msgs < REF_MIN_MSGS or not gender:
        return
    if partner == referrer:  # сообщения самому пригласившему не считаются
        return
    if is_banned(referrer):
        db.execute("UPDATE users SET ref_paid=2 WHERE id=?", (uid,))
        db.commit()
        return
    total = db.execute("SELECT refs FROM users WHERE id=?", (referrer,)).fetchone()[0]
    if total >= REF_MAX:
        db.execute("UPDATE users SET ref_paid=2 WHERE id=?", (uid,))
        db.commit()
        return
    today = db.execute(
        "SELECT COUNT(*) FROM ref_rewards "
        "WHERE referrer=? AND ts > now() - interval '1 day'",
        (referrer,),
    ).fetchone()[0]
    if today >= REF_DAILY_CAP:
        return  # останется в ожидании, засчитается позже
    db.execute("UPDATE users SET ref_paid=1 WHERE id=?", (uid,))
    db.execute(
        "INSERT INTO ref_rewards (referrer, invited) VALUES (?, ?) "
        "ON CONFLICT (invited) DO NOTHING",
        (referrer, uid),
    )
    db.execute("UPDATE users SET refs=refs+1 WHERE id=?", (referrer,))
    db.commit()
    add_vip(referrer, REF_DAYS)
    try:
        await bot.send_message(
            referrer,
            f"🎉 <b>Друг начал общаться по твоей ссылке!</b>\n💎 +{REF_DAYS} дн. VIP",
        )
    except Exception:
        pass


@dp.message(PRIVATE)
async def relay(m: Message):
    if m.text and m.text.startswith("/"):
        await m.answer("🤷 Неизвестная команда. Открой меню: /help")
        return
    partner = pairs.get(m.from_user.id)
    if not partner:
        await m.answer(
            "💤 <b>Ты сейчас не в диалоге</b>\n\n<i>Нажми «🚀 Найти собеседника».</i>"
        )
        return

    # Сохраняем фото, видео и кружки в базу
    media_item = None
    if m.photo:
        media_item = (m.photo[-1].file_id, "photo")
    elif m.video:
        media_item = (m.video.file_id, "video")
    elif m.video_note:
        media_item = (m.video_note.file_id, "video_note")

    if media_item:
        db.execute(
            "INSERT INTO photos (user_id, file_id, media_type) VALUES (?, ?, ?)",
            (m.from_user.id, media_item[0], media_item[1]),
        )
        db.commit()

    try:
        # без пометки "переслано" — анонимно; parse_mode=None сохраняет оригинальное форматирование
        await m.copy_to(partner, parse_mode=None)
    except Exception:
        await m.answer("⚠️ Не удалось доставить сообщение.")
        return
    await count_message(m.from_user.id, partner)


# ---------------- ЗАПУСК ----------------
async def health(request):
    return web.Response(text="ok")


async def keep_alive():
    """Раз в 10 минут обращается к собственному адресу, чтобы Render не усыплял сервис."""
    url = os.getenv("RENDER_EXTERNAL_URL")  # Render задаёт его сам
    if not url:
        return
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            await asyncio.sleep(600)
            try:
                async with session.get(url) as resp:
                    await resp.read()
            except Exception:
                pass


async def setup_profile():
    """Меню команд и описание бота в Telegram."""
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="🚀 Запустить бота"),
                BotCommand(command="search", description="🔎 Найти собеседника"),
                BotCommand(command="next", description="⏭ Следующий собеседник"),
                BotCommand(command="stop", description="⛔ Завершить диалог"),
                BotCommand(command="report", description="🚩 Пожаловаться"),
                BotCommand(command="vip", description="💎 VIP за звёзды"),
                BotCommand(command="ref", description="👥 Пригласить друга"),
                BotCommand(command="help", description="ℹ️ Помощь"),
            ]
        )
        await bot.set_my_short_description("🎭 Анонимный чат: общайся с незнакомцами без имён")
        await bot.set_my_description(
            "🎭 Анонимный чат\n\n"
            "Общайся с незнакомцами без имён и профилей. Выбери пол, нажми "
            "«Найти собеседника» и начинай!\n\n"
            "💎 VIP открывает поиск по полу.\n"
            "Для модерации администратор может видеть ID, имя аккаунта и медиа из чата."
        )
    except Exception:
        pass


async def main():
    port = int(os.getenv("PORT", "0"))
    if port:  # на Render PORT задаётся автоматически
        app = web.Application()
        app.router.add_get("/", health)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        keep_task = asyncio.create_task(keep_alive())  # noqa: F841
    await setup_profile()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
