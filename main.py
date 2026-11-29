# -*- coding: utf-8 -*-
"""
OVOZ BATL / KONKURS BOT  (Aiogram 3 + aiosqlite)  —  @ovozbatlcr7_bot

ENV:
  BOT_TOKEN  - bot tokeni
  ADMIN_ID   - bitta ega admin ID si (u botdan boshqa admin qo'sha oladi)
  DB_PATH    - (ixtiyoriy) baza fayli, default: bot.db
  PORT       - (ixtiyoriy) Render health server porti, default: 10000

requirements.txt:
  aiogram>=3.13
  aiosqlite
  aiohttp

Kanalga yozish formati (bot kanalda admin bo'lishi kerak):
  #batl
  Sarlavha (ixtiyoriy)
  yutuq: 50 000 so'm
  vaqt: 24

KONKURS faqat bot ichidagi "KONKURS yaratish" tugmasi orqali yaratiladi.

OVOZ BERISH:
  Kanal postidagi ishtirokchi tugmasi -> t.me/bot?start=vote_<battle>_<ishtirokchi>
  -> bot majburiy kanallarni tekshiradi -> "Siz @username ga ovoz berdingiz".
  Bitta battleda 1 marta ovoz. Kanaldan chiqsa ovoz avtomatik olib tashlanadi.
"""
import asyncio
import html
import json
import logging
import os
import random
import re
import time
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import aiosqlite
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter)
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, ChatMemberUpdated,
                           InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, Message, ReplyKeyboardMarkup)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
_aid = os.getenv("ADMIN_ID", "").replace(" ", "").split(",")[0]
OWNER_ID = int(_aid) if _aid.isdigit() else 0
DB_PATH = os.getenv("DB_PATH", "bot.db")
PORT = int(os.getenv("PORT", "10000"))
TZ = timezone(timedelta(hours=5))  # O'zbekiston vaqti

MAX_PART = 90            # bitta battle/konkursdagi maksimal ishtirokchi
DEFAULT_PRIZE = "Hozircha Sir 🤫"

# Kanaldan chiqib ovozi o'chgan odam qayta obuna bo'lsa, yana ovoz bera oladimi?
ALLOW_REVOTE_AFTER_LEAVE = True
VERIFY_INTERVAL = 600    # soniya: ovoz beruvchilar obunasini davriy tekshirish

bot: Bot = None
BOT_USERNAME = ""
BOT_ID = 0
ADMINS = {OWNER_ID} if OWNER_ID else set()
dirty = set()            # qayta chizilishi kerak postlar
ADMIN_USER_MODE = set()   # admin foydalanuvchi menyusiga o'tgan IDlar
pending_end = {}         # (pid, uid) -> vaqt  (tugatishni tasdiqlash)
_invite_cache = {}       # chat_id -> invite link

esc = html.escape
router = Router()

# ============================================================== DATABASE
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, name TEXT, lang TEXT DEFAULT 'uz',
  balance INTEGER DEFAULT 0, ref_by INTEGER, ref_paid INTEGER DEFAULT 0,
  joined_at INTEGER, banned INTEGER DEFAULT 0, last_bonus INTEGER DEFAULT 0,
  last_quiz TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS channels(
  id INTEGER PRIMARY KEY, title TEXT, username TEXT, added_by INTEGER,
  added_at INTEGER, active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS required_channels(
  chat_id INTEGER PRIMARY KEY, title TEXT, link TEXT
);
CREATE TABLE IF NOT EXISTS battles(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, channel_id INTEGER,
  message_id INTEGER, title TEXT, prize TEXT, winners INTEGER DEFAULT 1,
  creator_id INTEGER, created_at INTEGER, ends_at INTEGER,
  status TEXT DEFAULT 'active',
  button_text TEXT DEFAULT '', button_color TEXT DEFAULT 'green',
  finish_mode TEXT DEFAULT 'time', max_participants INTEGER DEFAULT 0,
  required_channels TEXT DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS entrants(
  poll_id INTEGER, user_id INTEGER, username TEXT, name TEXT, joined_at INTEGER,
  PRIMARY KEY(poll_id, user_id)
);
CREATE TABLE IF NOT EXISTS ballots(
  poll_id INTEGER, voter_id INTEGER, cand_id INTEGER, ts INTEGER,
  valid INTEGER DEFAULT 1,
  PRIMARY KEY(poll_id, voter_id)
);
CREATE TABLE IF NOT EXISTS promos(
  code TEXT PRIMARY KEY, amount INTEGER, max_uses INTEGER, used INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS promo_uses(code TEXT, user_id INTEGER, PRIMARY KEY(code, user_id));
CREATE TABLE IF NOT EXISTS shop_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price INTEGER, descr TEXT
);
CREATE TABLE IF NOT EXISTS purchases(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, item_id INTEGER,
  price INTEGER, ts INTEGER
);
CREATE TABLE IF NOT EXISTS quiz_questions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, q TEXT, opts TEXT, correct INTEGER
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""

DEFAULTS = {"ref_bonus": "10", "bonus_min": "5", "bonus_max": "15", "quiz_reward": "5",
            "winner_bonus": "20"}
SET_NAMES = {
    "ref_bonus": "Referal uchun ball",
    "bonus_min": "Kunlik bonus (min)",
    "bonus_max": "Kunlik bonus (max)",
    "quiz_reward": "Viktorina uchun ball",
    "winner_bonus": "G'olibga beriladigan ball",
}

SEED_QUIZ = [
    ("Python'da ro'yxat (list) qaysi qavs bilan yoziladi?", ["()", "[]", "{}", "<>"], 1),
    ("HTML nima?", ["Dasturlash tili", "Belgilash tili", "Ma'lumotlar bazasi", "Operatsion tizim"], 1),
    ("Java dasturi qaysi metoddan boshlanadi?", ["start()", "run()", "main()", "init()"], 2),
    ("CSS nima uchun ishlatiladi?", ["Sayt dizayni uchun", "Serverda ishlash uchun", "Baza uchun", "Tarmoq uchun"], 0),
    ("SQL'da ma'lumot tanlash buyrug'i qaysi?", ["GET", "SELECT", "PICK", "FETCH"], 1),
    ("Python'da 2 ** 3 nimaga teng?", ["6", "8", "9", "5"], 1),
    ("Git'da o'zgarishlarni saqlash buyrug'i?", ["git save", "git push", "git commit", "git pull"], 2),
    ("C++ yaratuvchisi kim?", ["Guido van Rossum", "Bjarne Stroustrup", "James Gosling", "Linus Torvalds"], 1),
]

_db = None
_lock = asyncio.Lock()


async def db_init():
    global _db
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.executescript(SCHEMA)
    # Eski bazalar uchun ovoz tarixini saqlash ustuni
    ballot_cols = {r[1] for r in await (await _db.execute("PRAGMA table_info(ballots)")).fetchall()}
    if "valid" not in ballot_cols:
        await _db.execute("ALTER TABLE ballots ADD COLUMN valid INTEGER DEFAULT 1")

    cols = {r[1] for r in await (await _db.execute("PRAGMA table_info(battles)")).fetchall()}
    for n, d in [("button_text", "TEXT DEFAULT ''"), ("button_color", "TEXT DEFAULT 'green'"),
                 ("finish_mode", "TEXT DEFAULT 'time'"), ("max_participants", "INTEGER DEFAULT 0"),
                 ("required_channels", "TEXT DEFAULT '[]'")]:
        if n not in cols:
            await _db.execute(f"ALTER TABLE battles ADD COLUMN {n} {d}")
    await _db.commit()
    if await scalar("SELECT COUNT(*) FROM quiz_questions") == 0:
        for q, o, c in SEED_QUIZ:
            await ex("INSERT INTO quiz_questions(q,opts,correct) VALUES(?,?,?)",
                     (q, json.dumps(o, ensure_ascii=False), c))


async def ex(sql, args=()):
    async with _lock:
        cur = await _db.execute(sql, args)
        await _db.commit()
        return cur.lastrowid


async def one(sql, args=()):
    async with _lock:
        cur = await _db.execute(sql, args)
        return await cur.fetchone()


async def many(sql, args=()):
    async with _lock:
        cur = await _db.execute(sql, args)
        return await cur.fetchall()


async def scalar(sql, args=()):
    r = await one(sql, args)
    return r[0] if r and r[0] is not None else 0


async def gset(key):
    r = await one("SELECT value FROM settings WHERE key=?", (key,))
    return int(r["value"]) if r else int(DEFAULTS[key])


async def load_admins():
    for r in await many("SELECT id FROM admins"):
        ADMINS.add(r["id"])


def is_admin(uid):
    return uid in ADMINS


# ============================================================== TEXTS / I18N
LANGS = ("uz", "ru", "en")

T = {
    "m_battle": {"uz": "⚔️ Battle yaratish", "ru": "⚔️ Создать батл", "en": "⚔️ Create battle"},
    "m_contest": {"uz": "🏆 KONKURS yaratish", "ru": "🏆 Создать КОНКУРС", "en": "🏆 Create CONTEST"},
    "m_mybattles": {"uz": "📋 Mening battlelarim", "ru": "📋 Мои батлы", "en": "📋 My battles"},
    "m_mycontests": {"uz": "🗂 Mening konkurslarim", "ru": "🗂 Мои конкурсы", "en": "🗂 My contests"},
    "m_part": {"uz": "🙋 Ishtirokim", "ru": "🙋 Моё участие", "en": "🙋 My entries"},
    "m_top": {"uz": "🏅 Reyting", "ru": "🏅 Рейтинг", "en": "🏅 Leaderboard"},
    "m_quiz": {"uz": "🧠 Kunlik viktorina", "ru": "🧠 Викторина дня", "en": "🧠 Daily quiz"},
    "m_bonus": {"uz": "🎁 Kunlik bonus", "ru": "🎁 Ежедневный бонус", "en": "🎁 Daily bonus"},
    "m_shop": {"uz": "🛍 Ball do'koni", "ru": "🛍 Магазин баллов", "en": "🛍 Points shop"},
    "m_promo": {"uz": "🎟 Promokod", "ru": "🎟 Промокод", "en": "🎟 Promo code"},
    "m_profile": {"uz": "👤 Profil", "ru": "👤 Профиль", "en": "👤 Profile"},
    "m_lang": {"uz": "🌐 Til", "ru": "🌐 Язык", "en": "🌐 Language"},
    "m_support": {"uz": "✉️ Murojaat", "ru": "✉️ Обращение", "en": "✉️ Contact us"},
    "m_guide": {"uz": "📖 Qo'llanma", "ru": "📖 Инструкция", "en": "📖 Guide"},
    "m_share": {"uz": "👥 Do'stlarga ulashib ball olish",
                "ru": "👥 Поделиться и получить баллы",
                "en": "👥 Share & earn points"},
    "m_admin": {"uz": "🛠 Admin panel", "ru": "🛠 Admin panel", "en": "🛠 Admin panel"},
    "welcome": {
        "uz": (
            "🎉 <b>Botimizga xush kelibsiz!</b>\n\n"
            "📌 <b>Ushbu bot orqali siz:</b>\n\n"
            "📣 Kanallaringizda <b>ovozli battle</b> va <b>konkurs</b> o'tkazishingiz mumkin!\n\n"
            "🧑‍✈️ Botni kanalingizga <b>admin</b> qiling (xabar yuborish va o'chirish huquqi bilan), "
            "so'ng kanalga yozing:\n\n"
            "⚔️ <code>#batl</code> — battle\n"
            "<code>#batl\nyutuq: 50 000 so'm\nvaqt: 24</code>\n\n"
            "🏆 <b>Konkurs</b> — botdagi <b>«KONKURS yaratish»</b> tugmasi orqali\n\n"
            "Bot yozuvingizni o'chirib, avtomatik tarzda post joylaydi ⭐\n"
            "Foydalanuvchilar <b>«Qatnashish»</b> tugmasini bosib qo'shiladi, boshqalar ularga ovoz beradi.\n\n"
            "📌 <b>Foydali tomonlar</b>\n"
            "👥 Ovoz beruvchilar kanalingizga obuna bo'lishadi ⭐\n"
            "⚠️ <b>Ogohlantirish:</b> agar ovoz beruvchi kanaldan yoki majburiy kanallardan chiqib ketsa, "
            "ovozi avtomatik olib tashlanadi va hisobga olinmaydi ⛔\n\n"
            "👇 Quyidagi menyudan birini tanlang:"
        ),
        "ru": (
            "🎉 <b>Добро пожаловать!</b>\n\n"
            "Сделайте бота админом канала и напишите в канале:\n"
            "⚔️ <code>#batl</code> — батл\n🏆 Конкурс — через кнопку в боте\n\n"
            "Участники нажимают «Qatnashish», остальные голосуют за них.\n"
            "⚠️ Если проголосовавший покинет канал или обязательные каналы — его голос будет снят автоматически.\n\n"
            "👇 Выберите пункт меню:"
        ),
        "en": (
            "🎉 <b>Welcome!</b>\n\n"
            "Make the bot an admin of your channel and write in the channel:\n"
            "⚔️ <code>#batl</code> — battle\n🏆 Contest — via the button in the bot\n\n"
            "Users press «Qatnashish» to join, others vote for them.\n"
            "⚠️ If a voter leaves the channel or the required channels, their vote is removed automatically.\n\n"
            "👇 Choose from the menu:"
        ),
    },
}

GUIDE = (
    "📖 <b>Qo'llanma</b>\n\n"
    "1️⃣ Botni kanalingizga <b>admin</b> qiling (xabar yozish + xabarni o'chirish huquqi).\n"
    "2️⃣ Battle uchun kanalga quyidagicha yozing:\n\n"
    "⚔️ <b>Battle:</b>\n<code>#batl\nSarlavha (ixtiyoriy)\nyutuq: 50 000 so'm\nvaqt: 24</code>\n\n"
    "🏆 <b>Konkurs:</b> botdagi <b>«KONKURS yaratish»</b> tugmasi orqali (sarlavha, yutuq, vaqt, g'oliblar soni).\n\n"
    "(<b>vaqt</b> — soatda, ixtiyoriy; bo'lmasa o'zingiz «Natijalar» tugmasi bilan tugatasiz)\n\n"
    "3️⃣ Bot yozuvingizni o'chirib, post joylaydi.\n"
    "4️⃣ Odamlar <b>➕ Qatnashish</b> tugmasi orqali qo'shiladi, boshqalar ularning ismi yozilgan tugmani bosib ovoz beradi.\n"
    "5️⃣ <b>🗳 Ovoz berganlar</b> tugmasi — kim kimga ovoz bergani ro'yxati.\n\n"
    "⚠️ Ovoz berish va qatnashish uchun kanalga hamda <b>majburiy kanallarga</b> obuna bo'lish shart. "
    "Kanaldan chiqib ketsa — ovozi avtomatik olib tashlanadi.\n\n"
    "Battleni ham botdagi <b>Battle yaratish</b> tugmasi orqali yaratish mumkin.\n\n"
    "🎁 Ball yig'ing: kunlik bonus, viktorina, promokod, do'st taklif qilish, g'olib bo'lish.\n"
    "🛍 Ballarni <b>Ball do'koni</b>da ishlating."
)

MENU_ROWS = [
    ["m_battle", "m_contest"],
    ["m_mybattles", "m_mycontests"],
    ["m_part", "m_top"],
    ["m_quiz", "m_bonus"],
    ["m_shop", "m_promo"],
    ["m_profile", "m_lang"],
    ["m_support", "m_guide"],
    ["m_share"],
]
MENU = {}
for _k in [k for row in MENU_ROWS for k in row]:
    for _l in LANGS:
        MENU[T[_k][_l]] = _k


def t(lang, key):
    d = T[key]
    return d.get(lang) or d["uz"]


USER_MENU_BUTTON = "👥 Foydalanuvchilar menyusi"
ADMIN_MENU_BUTTON = "🛠 Admin menyusi"


def user_menu_kb(lang):
    rows = [[KeyboardButton(text=t(lang, k)) for k in r] for r in MENU_ROWS]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def admin_reply_kb():
    # Telegram Bot API tugma fon rangini o'zgartirishga ruxsat bermaydi.
    labels = ["📊 Statistika", "📡 Kanallar", "📢 Reklama", "📌 Majburiy kanal",
              "🎟 Promokodlar", "🛍 Do'kon", "❓ Viktorina", "⚙️ Sozlamalar",
              "👥 Foydalanuvchilar", "👑 Adminlar", "🔥 Faol battle/konkurslar",
              USER_MENU_BUTTON]
    rows = [[KeyboardButton(text=labels[i]), KeyboardButton(text=labels[i + 1])]
            for i in range(0, 10, 2)]
    rows.append([KeyboardButton(text=labels[10])])
    rows.append([KeyboardButton(text=labels[11])])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def menu_kb(lang, uid):
    if is_admin(uid) and uid not in ADMIN_USER_MODE:
        return admin_reply_kb()
    if is_admin(uid):
        return ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=ADMIN_MENU_BUTTON)]] + user_menu_kb(lang).keyboard,
            resize_keyboard=True)
    return user_menu_kb(lang)


# ============================================================== HELPERS
def fmt_ts(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")


def period_start(p):
    now = datetime.now(TZ)
    z = dict(hour=0, minute=0, second=0, microsecond=0)
    if p == "d":
        s = now.replace(**z)
    elif p == "w":
        s = (now - timedelta(days=now.weekday())).replace(**z)
    elif p == "m":
        s = now.replace(day=1, **z)
    elif p == "y":
        s = now.replace(month=1, day=1, **z)
    else:
        return 0
    return int(s.timestamp())


def post_link(chat_id, username, msg_id):
    if not msg_id:
        return None
    if username:
        return f"https://t.me/{username}/{msg_id}"
    cid = str(chat_id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{msg_id}"
    return None


def uname(r, plain=False):
    """entrants yoki users qatoridan chiroyli ism."""
    k = r.keys()
    uid = r["user_id"] if "user_id" in k else r["id"]
    n = ("@" + r["username"]) if r["username"] else (r["name"] or str(uid))
    return n if plain else esc(n)


def mention(r):
    k = r.keys()
    uid = r["user_id"] if "user_id" in k else r["id"]
    return f'<a href="tg://user?id={uid}">{uname(r)}</a>'


async def show(cb: CallbackQuery, text, kb=None):
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await cb.message.answer(text, reply_markup=kb)


async def get_user(uid):
    return await one("SELECT * FROM users WHERE id=?", (uid,))


async def ensure_user(u, ref=""):
    row = await get_user(u.id)
    if row:
        await ex("UPDATE users SET username=?, name=? WHERE id=?", (u.username, u.full_name, u.id))
        return await get_user(u.id), False
    ref_by = None
    m = re.match(r"^ref(\d+)$", ref or "")
    if m:
        rid = int(m.group(1))
        if rid != u.id and await get_user(rid):
            ref_by = rid
    await ex("INSERT INTO users(id,username,name,joined_at,ref_by) VALUES(?,?,?,?,?)",
             (u.id, u.username, u.full_name, int(time.time()), ref_by))
    return await get_user(u.id), True


async def add_balance(uid, amount):
    await ex("UPDATE users SET balance=balance+? WHERE id=?", (amount, uid))


async def req_list():
    return await many("SELECT * FROM required_channels")


async def not_subscribed(uid):
    bad = []
    for r in await req_list():
        try:
            mm = await bot.get_chat_member(r["chat_id"], uid)
            if mm.status in ("left", "kicked"):
                bad.append(r)
        except Exception:
            pass
    return bad


async def missing_for_poll(uid, channel_id, poll_id=None):
    """Poll kanali + majburiy kanallar bo'yicha obuna bo'lmagan joylar nomlari."""
    miss = []
    try:
        mm = await bot.get_chat_member(channel_id, uid)
        if mm.status in ("left", "kicked"):
            ch = await one("SELECT title FROM channels WHERE id=?", (channel_id,))
            miss.append(ch["title"] if ch else "kanal")
    except Exception:
        pass
    for r in await not_subscribed(uid):
        miss.append(r["title"])
    if poll_id:
        p = await one("SELECT required_channels FROM battles WHERE id=?", (poll_id,))
        try:
            extras = json.loads(p["required_channels"] or "[]") if p else []
        except Exception:
            extras = []
        for x in extras:
            try:
                cm = await bot.get_chat_member(int(x["id"]), uid)
                if cm.status in ("left", "kicked"):
                    miss.append(x.get("title", "majburiy kanal"))
            except Exception:
                miss.append(x.get("title", "majburiy kanal"))
    return list(dict.fromkeys(miss))


# ============================================================== OVOZ BERISH (yangi)
async def chat_link(chat_id, username=None):
    if username:
        return f"https://t.me/{username}"
    if chat_id in _invite_cache:
        return _invite_cache[chat_id]
    try:
        link = await bot.export_chat_invite_link(chat_id)
    except Exception:
        link = None
    if link:
        _invite_cache[chat_id] = link
    return link


async def poll_requirements(pid):
    """Battle uchun shart bo'lgan barcha kanallar: [{id, title, link}]"""
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b:
        return []
    out = []
    ch = await one("SELECT title, username FROM channels WHERE id=?", (b["channel_id"],))
    out.append({"id": b["channel_id"], "title": ch["title"] if ch else "Kanal",
                "link": await chat_link(b["channel_id"], ch["username"] if ch else None)})
    for r in await req_list():
        out.append({"id": r["chat_id"], "title": r["title"], "link": r["link"]})
    try:
        for x in json.loads(b["required_channels"] or "[]"):
            out.append({"id": int(x["id"]), "title": x.get("title", "Majburiy kanal"),
                        "link": x.get("link")})
    except Exception:
        pass
    seen, uniq = set(), []
    for x in out:
        if x["id"] not in seen:
            seen.add(x["id"])
            uniq.append(x)
    return uniq


async def unsubscribed_chats(uid, reqs):
    bad = []
    for r in reqs:
        try:
            mm = await bot.get_chat_member(r["id"], uid)
            if mm.status in ("left", "kicked"):
                bad.append(r)
        except Exception:
            pass
    return bad


async def cast_vote(pid, uid, cand):
    """Atomik: faqat ovozi yo'q (yoki bekor qilingan) bo'lsa yozadi. True = yozildi."""
    if ALLOW_REVOTE_AFTER_LEAVE:
        sql = ("INSERT INTO ballots(poll_id,voter_id,cand_id,ts,valid) VALUES(?,?,?,?,1) "
               "ON CONFLICT(poll_id,voter_id) DO UPDATE SET cand_id=excluded.cand_id, "
               "ts=excluded.ts, valid=1 WHERE ballots.valid=0")
    else:
        sql = "INSERT OR IGNORE INTO ballots(poll_id,voter_id,cand_id,ts,valid) VALUES(?,?,?,?,1)"
    async with _lock:
        cur = await _db.execute(sql, (pid, uid, cand, int(time.time())))
        await _db.commit()
        return cur.rowcount > 0


async def process_vote(tg_user, pid, cand):
    """Ovoz berish jarayoni. Qaytaradi: (matn, klaviatura yoki None)."""
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b or b["status"] != "active":
        return "🏁 Bu ovoz berish yakunlangan.", None
    if b["ends_at"] and b["ends_at"] <= time.time():
        await finish_poll(pid)
        return "🏁 Ovoz berish vaqti tugagan.", None
    uid = tg_user.id
    c = await one("SELECT * FROM entrants WHERE poll_id=? AND user_id=?", (pid, cand))
    if not c:
        return "❌ Bu ishtirokchi topilmadi yoki ro'yxatdan chiqarilgan.", None
    if cand == uid:
        return "❌ O'zingizga ovoz bera olmaysiz.", None

    async def already():
        prev = await one("SELECT cand_id FROM ballots WHERE poll_id=? AND voter_id=? AND valid=1", (pid, uid))
        if not prev:
            return None
        pc = await one("SELECT * FROM entrants WHERE poll_id=? AND user_id=?", (pid, prev["cand_id"]))
        who = uname(pc) if pc else "boshqa ishtirokchi"
        return (f"ℹ️ Siz bu battleda allaqachon <b>{who}</b> ga ovoz bergansiz.\n"
                "Bitta battleda faqat 1 marta ovoz berish mumkin.")

    msg = await already()
    if msg:
        return msg, None

    bad = await unsubscribed_chats(uid, await poll_requirements(pid))
    if bad:
        rows = [[InlineKeyboardButton(text=f"📢 {r['title']}", url=r["link"])]
                for r in bad if r.get("link")]
        rows.append([InlineKeyboardButton(text="✅ Obuna bo'ldim, tekshirish",
                                          callback_data=f"vchk:{pid}:{cand}")])
        return ("📌 Ovoz berish uchun avval quyidagi kanallarga obuna bo'ling, "
                "so'ng <b>«Tekshirish»</b> tugmasini bosing:",
                InlineKeyboardMarkup(inline_keyboard=rows))

    await ensure_user(tg_user)
    if not await cast_vote(pid, uid, cand):
        return (await already()) or "ℹ️ Siz allaqachon ovoz bergansiz.", None
    dirty.add(pid)
    await pay_ref(uid)
    return (f"✅ Siz <b>{uname(c)}</b> ga ovoz berdingiz!\n\n"
            "⚠️ Kanaldan yoki majburiy kanallardan chiqib ketsangiz, ovozingiz avtomatik olib tashlanadi.\n"
            "Rahmat! 🗳"), None


@router.callback_query(F.data.startswith("vchk:"))
async def cb_vote_check(cb: CallbackQuery):
    _, pid, cand = cb.data.split(":")
    text, kb = await process_vote(cb.from_user, int(pid), int(cand))
    if kb is not None:
        await cb.answer("❌ Hali hamma kanallarga obuna bo'lmadingiz!", show_alert=True)
    else:
        await cb.answer()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


async def pay_ref(uid):
    u = await get_user(uid)
    if u and u["ref_by"] and not u["ref_paid"]:
        await ex("UPDATE users SET ref_paid=1 WHERE id=?", (uid,))
        bonus = await gset("ref_bonus")
        await add_balance(u["ref_by"], bonus)
        try:
            await bot.send_message(u["ref_by"], f"🎉 Do'stingiz botga qo'shildi! +{bonus} ball")
        except Exception:
            pass


async def gate(m: Message) -> bool:
    uid = m.from_user.id
    if is_admin(uid):
        return True
    bad = await not_subscribed(uid)
    if not bad:
        await pay_ref(uid)
        return True
    kb = [[InlineKeyboardButton(text=f"📢 {r['title']}", url=r["link"])] for r in bad]
    kb.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="chk")])
    await m.answer("📌 Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling:",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    return False


async def safe_copy(chat_id, from_chat, mid):
    for _ in range(2):
        try:
            await bot.copy_message(chat_id, from_chat, mid)
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except Exception:
            return False
    return False


async def can_manage(uid, pid):
    if is_admin(uid):
        return True
    r = await one("SELECT b.creator_id, c.added_by FROM battles b "
                  "LEFT JOIN channels c ON c.id=b.channel_id WHERE b.id=?", (pid,))
    return bool(r and uid in (r["creator_id"], r["added_by"]))


# ============================================================== BATTLE / KONKURS ENGINE
MEDALS = ["🥇", "🥈", "🥉"]


async def standings(pid):
    return await many(
        "SELECT e.*, (SELECT COUNT(*) FROM ballots b WHERE b.poll_id=e.poll_id AND b.cand_id=e.user_id AND b.valid=1) votes "
        "FROM entrants e WHERE e.poll_id=? ORDER BY votes DESC, e.joined_at ASC", (pid,))


async def render_post(pid):
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b:
        return None, None
    parts = await standings(pid)
    total = sum(r["votes"] for r in parts)
    is_battle = b["kind"] == "battle"
    active = b["status"] == "active"
    L = []
    L.append("🏆 <b>OVOZ BATL BOSHLANDI</b> 😮" if is_battle else "🏆 <b>OVOZLI KONKURS BOSHLANDI</b> 😮")
    if b["title"]:
        L.append("\n📝 <b>" + esc(b["title"]) + "</b>")
    L.append(f"\n🤖 @{BOT_USERNAME} dan qilindi")
    L.append("\n❗ <b>Konkurs shartlari:</b> shu kanalga obuna bo'lish va do'stlaringiz sizga ovoz "
             "berishini so'rashdan iborat.")
    L.append("\n⚠️ Ovoz beruvchi kanaldan chiqib ketsa, ovozi avtomatik hisobdan olinadi. Ishtirokchilar ro'yxati saqlanadi ⛔")
    if is_battle:
        L.append("\n🎁 <b>Yutuq:</b> " + esc(b["prize"] or DEFAULT_PRIZE))
    if not is_battle:
        L.append(f"🏅 G'oliblar soni: <b>{b['winners']}</b>")
    if active:
        if b["ends_at"]:
            L.append("⏰ Tugash vaqti: <b>" + fmt_ts(b["ends_at"]) + "</b>")
        L.append("\n➕ Konkursga qo'shilish uchun quyidagi tugmani bosing 👇")
        L.append(f"👥 Ishtirokchilar: <b>{len(parts)}</b> · 🗳 Ovozlar: <b>{total}</b>")
    else:
        L.append(f"\n👥 Ishtirokchilar: <b>{len(parts)}</b> · 🗳 Ovozlar: <b>{total}</b>")
        L.append("\n🏁 <b>Yakunlandi!</b>")
        shown = parts[:max(3, b["winners"])]
        if not shown:
            L.append("Ishtirokchi bo'lmadi.")
        for i, r in enumerate(shown):
            mk = MEDALS[i] if i < 3 else f"{i + 1}."
            L.append(f"{mk} {uname(r)} — <b>{r['votes']}</b> ovoz")
    L.append("\n🤖 @" + BOT_USERNAME)
    kb = None
    if active:
        if is_battle:
            join_label = "➕ Qatnashish"
        else:
            mark = {"red": "🟥", "green": "🟩", "blue": "🟦"}.get(b["button_color"] or "green", "🟩")
            join_label = f"{mark} {b['button_text'] or 'Qatnashish'} ({len(parts)})"
        rows = [[InlineKeyboardButton(text=join_label, callback_data=f"j:{pid}")]]
        for r in sorted(parts, key=lambda x: x["joined_at"]):
            # Ism tugmasi botni /start vote_<battle>_<ishtirokchi> bilan ochadi.
            vote_url = f"https://t.me/{BOT_USERNAME}?start=vote_{pid}_{r['user_id']}"
            rows.append([InlineKeyboardButton(
                text=f"🗳 {uname(r, True)[:25]} — {r['votes']} ovoz", url=vote_url)])
        rows.append([InlineKeyboardButton(
            text="🗳 Ovoz berganlar", url=f"https://t.me/{BOT_USERNAME}?start=voters_{pid}")])
        end_label = "battleni tugatish" if is_battle else "konkursni tugatish"
        rows.append([InlineKeyboardButton(text=f"📊 Natijalar ({end_label})", callback_data=f"res:{pid}")])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return "\n".join(L), kb


async def create_battle(kind, channel_id, title, prize, hours, winners, creator_id):
    now = int(time.time())
    ends = now + int(hours * 3600) if hours else None
    pid = await ex(
        "INSERT INTO battles(kind,channel_id,title,prize,winners,creator_id,created_at,ends_at,status) "
        "VALUES(?,?,?,?,?,?,?,?, 'active')",
        (kind, channel_id, title, prize or DEFAULT_PRIZE, winners, creator_id, now, ends))
    text, kb = await render_post(pid)
    try:
        msg = await bot.send_message(channel_id, text, reply_markup=kb)
    except Exception:
        await ex("DELETE FROM battles WHERE id=?", (pid,))
        raise
    await ex("UPDATE battles SET message_id=? WHERE id=?", (msg.message_id, pid))
    return pid


async def refresh_post(pid):
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b or not b["message_id"]:
        return
    text, kb = await render_post(pid)
    try:
        await bot.edit_message_text(text, chat_id=b["channel_id"], message_id=b["message_id"],
                                    reply_markup=kb)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        dirty.add(pid)
    except TelegramBadRequest:
        pass
    except Exception as e:
        log.warning("refresh_post %s: %s", pid, e)


async def remove_from_poll(pid, uid):
    """Kanalni tark etgan foydalanuvchining ovozini bekor qiladi, tarix va qatnashchini saqlaydi."""
    await ex("UPDATE ballots SET valid=0 WHERE poll_id=? AND voter_id=? AND valid=1", (pid, uid))
    # entrants hamda cand_id bo'yicha tarix o'chirilmaydi.
    dirty.add(pid)


async def still_subscribed(uid, chat_ids):
    for cid in chat_ids:
        try:
            mm = await bot.get_chat_member(cid, uid)
            if mm.status in ("left", "kicked"):
                return False
        except Exception:
            continue
    return True


async def verify_all(pid):
    """Yakunlashdan oldin: obunasi qolmagan ovoz beruvchi/ishtirokchilar ovozi olib tashlanadi."""
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    chats = [b["channel_id"]] + [r["chat_id"] for r in await req_list()]
    try:
        chats += [int(x["id"]) for x in json.loads(b["required_channels"] or "[]")]
    except Exception:
        pass
    voters = [r["voter_id"] for r in await many("SELECT DISTINCT voter_id FROM ballots WHERE poll_id=? AND valid=1", (pid,))]
    ents = [r["user_id"] for r in await many("SELECT user_id FROM entrants WHERE poll_id=?", (pid,))]
    users = list(dict.fromkeys(voters + ents))[:5000]
    sem = asyncio.Semaphore(10)

    async def chk(uid):
        async with sem:
            return uid, await still_subscribed(uid, chats)

    res = await asyncio.gather(*[chk(u) for u in users])
    for uid, ok in res:
        if not ok:
            await remove_from_poll(pid, uid)


async def verify_voters(pid):
    """Faol battledagi ovoz beruvchilar hali ham obunami — chiqib ketganlarning ovozi olib tashlanadi."""
    chats = [r["id"] for r in await poll_requirements(pid)]
    voters = [r["voter_id"] for r in await many(
        "SELECT DISTINCT voter_id FROM ballots WHERE poll_id=? AND valid=1", (pid,))]
    sem = asyncio.Semaphore(5)

    async def chk(uid):
        async with sem:
            ok = await still_subscribed(uid, chats)
            await asyncio.sleep(0.15)
            return uid, ok

    res = await asyncio.gather(*[chk(u) for u in voters])
    for uid, ok in res:
        if not ok:
            await remove_from_poll(pid, uid)
            try:
                await bot.send_message(
                    uid, "⚠️ Siz majburiy kanaldan chiqib ketdingiz, shuning uchun bergan ovozingiz "
                         "hisobdan chiqarildi. Qayta obuna bo'lsangiz, yana ovoz bera olasiz.")
            except Exception:
                pass


async def verifier():
    """Har VERIFY_INTERVAL soniyada faol postlarni tekshiradi (chat_member hodisasi kelmay qolsa ham ishlaydi)."""
    while True:
        await asyncio.sleep(VERIFY_INTERVAL)
        try:
            for r in await many("SELECT id FROM battles WHERE status='active'"):
                await verify_voters(r["id"])
                await asyncio.sleep(2)
        except Exception as e:
            log.warning("verifier: %s", e)


async def finish_poll(pid):
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b or b["status"] != "active":
        return
    await ex("UPDATE battles SET status='ended' WHERE id=?", (pid,))   # qayta ishga tushmasligi uchun
    try:
        await verify_all(pid)
    except Exception as e:
        log.warning("verify_all: %s", e)
    await refresh_post(pid)
    parts = await standings(pid)
    winners = [r for r in parts[:b["winners"]] if r["votes"] > 0]
    if winners:
        lines = ["🏁 <b>Yakunlandi!</b>\n"]
        for i, r in enumerate(winners):
            mk = MEDALS[i] if i < 3 else f"{i + 1}."
            lines.append(f"{mk} {mention(r)} — <b>{r['votes']}</b> ovoz")
        lines.append("\n🎁 Yutuq: " + esc(b["prize"] or DEFAULT_PRIZE))
        res = "\n".join(lines)
    else:
        res = "🏁 <b>Yakunlandi!</b>\nOvoz berilmadi."
    try:
        await bot.send_message(b["channel_id"], res, reply_to_message_id=b["message_id"])
    except Exception:
        pass
    wb = await gset("winner_bonus")
    for r in winners:
        await add_balance(r["user_id"], wb)
        try:
            await bot.send_message(r["user_id"], f"🎉 Tabriklaymiz! Siz g'olib bo'ldingiz (#{pid}).\n"
                                                 f"🎁 Yutuq: {esc(b['prize'] or '')}\n💰 Bonus: +{wb} ball")
        except Exception:
            pass
    if b["creator_id"]:
        try:
            await bot.send_message(b["creator_id"], f"🏁 #{pid} yakunlandi.\n\n{res}")
        except Exception:
            pass


async def refresher():
    while True:
        await asyncio.sleep(3)
        if not dirty:
            continue
        ids = list(dirty)
        dirty.clear()
        for pid in ids:
            await refresh_post(pid)
            await asyncio.sleep(0.4)


async def finisher():
    while True:
        await asyncio.sleep(30)
        try:
            rows = await many("SELECT id FROM battles WHERE status='active' AND ends_at IS NOT NULL "
                              "AND ends_at<=?", (int(time.time()),))
            for r in rows:
                await finish_poll(r["id"])
        except Exception as e:
            log.warning("finisher: %s", e)


# ---------------------------------------------------------- hashtag parsing
def parse_hashtag(lines):
    hours, prize = 0, ""
    rest = []
    for ln in lines:
        m = re.match(r"^(yutuq|yutuqlar|sovrin|prize)\s*[:=]\s*(.+)$", ln, flags=re.I)
        if m:
            prize = m.group(2).strip()[:150]
            continue
        m = re.match(r"^(vaqt|soat|time)\s*[:=]\s*(\d+)\s*$", ln, flags=re.I)
        if m:
            hours = min(int(m.group(2)), 24 * 60)
            continue
        rest.append(ln)
    return "\n".join(rest)[:200], prize, hours


async def delete_later(chat_id, mid, delay=15):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id, mid)
    except Exception:
        pass


# ============================================================== MIDDLEWARE / FILTERS
class BanMW(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if u and not is_admin(u.id):
            r = await one("SELECT banned FROM users WHERE id=?", (u.id,))
            if r and r["banned"]:
                if isinstance(event, CallbackQuery):
                    await event.answer("🚫 Siz bloklangansiz", show_alert=True)
                return
        return await handler(event, data)


class IsAdmin(BaseFilter):
    async def __call__(self, event):
        u = getattr(event, "from_user", None)
        return bool(u and is_admin(u.id))


# ============================================================== STATES
class CreateFlow(StatesGroup):
    title = State()
    prize = State()
    hours = State()
    winners = State()


class ContestFlow(StatesGroup):
    body = State()
    button_text = State()
    channel = State()
    required = State()
    finish_value = State()
    confirm = State()


class SupportFlow(StatesGroup):
    text = State()


class PromoFlow(StatesGroup):
    code = State()


class AdminFlow(StatesGroup):
    broadcast = State()
    add_req = State()
    add_admin = State()
    promo_new = State()
    shop_new = State()
    quiz_new = State()
    give_ball = State()
    user_info = State()
    ban = State()
    unban = State()
    set_val = State()
    reply = State()


# ============================================================== COMMON HANDLERS
@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    u = await get_user(m.from_user.id)
    await m.answer("❎ Bekor qilindi.", reply_markup=menu_kb(u["lang"] if u else "uz", m.from_user.id))


async def send_voters(m: Message, pid: int):
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b:
        return await m.answer("❌ Topilmadi.")
    parts = await standings(pid)
    if not parts:
        return await m.answer("Hozircha ishtirokchi yo'q.")
    lines = [f"🗳 <b>Ovoz berganlar</b> (#{pid})"]
    for r in parts:
        voters = await many(
            "SELECT u.id, u.username, u.name FROM ballots v JOIN users u ON u.id=v.voter_id "
            "WHERE v.poll_id=? AND v.cand_id=? AND v.valid=1 ORDER BY v.ts", (pid, r["user_id"]))
        lines.append(f"\n🧊 <b>{uname(r)}</b> — {r['votes']} ovoz")
        for i, v in enumerate(voters, 1):
            lines.append(f"{i}. {uname(v)}")
    chunks, cur = [], ""
    for ln in lines:
        if len(cur) + len(ln) > 3500:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    chunks.append(cur)
    for c in chunks[:8]:
        await m.answer(c)


@router.message(CommandStart(), F.chat.type == "private")
async def cmd_start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    args = command.args or ""
    u, _ = await ensure_user(m.from_user, args)

    # Ovoz berish: kanal postidagi ism tugmasi -> /start vote_<battle>_<ishtirokchi>
    vm = re.fullmatch(r"vote_(\d+)_(\d+)", args)
    if vm:
        pid, cand = map(int, vm.groups())
        text, kb = await process_vote(m.from_user, pid, cand)
        return await m.answer(text, reply_markup=kb)

    if not await gate(m):
        return
    if args.startswith("voters_") and args[7:].isdigit():
        return await send_voters(m, int(args[7:]))
    await m.answer(t(u["lang"], "welcome"), reply_markup=menu_kb(u["lang"], m.from_user.id))


@router.callback_query(F.data == "chk")
async def cb_check(cb: CallbackQuery):
    if is_admin(cb.from_user.id) or not await not_subscribed(cb.from_user.id):
        await pay_ref(cb.from_user.id)
        u = await get_user(cb.from_user.id)
        try:
            await cb.message.delete()
        except Exception:
            pass
        await cb.message.answer(t(u["lang"], "welcome"), reply_markup=menu_kb(u["lang"], cb.from_user.id))
        await cb.answer()
    else:
        await cb.answer("❌ Hali hamma kanallarga obuna bo'lmadingiz!", show_alert=True)


# ============================================================== USER MENU
async def my_admin_channels(uid):
    chans = await many("SELECT * FROM channels WHERE active=1")

    async def chk(c):
        try:
            mm = await bot.get_chat_member(c["id"], uid)
            return c if mm.status in ("administrator", "creator") else None
        except Exception:
            return None

    res = await asyncio.gather(*[chk(c) for c in chans])
    return [c for c in res if c]


async def start_create(m: Message, u, kind):
    chans = await my_admin_channels(m.from_user.id)
    if not chans:
        await m.answer(
            "❗ Sizga tegishli kanal topilmadi.\n\n"
            "1) Botni kanalingizga <b>admin</b> qiling (xabar yozish + o'chirish huquqi bilan)\n"
            "2) Siz ham o'sha kanalda admin bo'lishingiz kerak.\n\n"
            "Battle uchun to'g'ridan-to'g'ri kanalga <code>#batl</code> deb ham yozishingiz mumkin.")
        return
    kb = [[InlineKeyboardButton(text=f"📣 {c['title']}", callback_data=f"pick:{kind}:{c['id']}")]
          for c in chans[:20]]
    await m.answer("📣 Qaysi kanalda o'tkazamiz?", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


async def h_battle(m, u):
    await start_create(m, u, "battle")


async def h_contest(m, u):
    chans = await my_admin_channels(m.from_user.id)
    if not chans:
        return await m.answer("❗ Bot admin bo'lgan kanalingiz topilmadi. Botni kanalingizga admin qiling.")
    await m.answer("🏆 Konkurs yaratish oynasini ochish uchun pastdagi 🏆 KONKURS yaratish tugmasini yana bosing.")


async def my_polls(m: Message, kind):
    uid = m.from_user.id
    rows = await many(
        "SELECT b.*, c.title ctitle, c.username cuser, "
        "(SELECT COUNT(*) FROM entrants e WHERE e.poll_id=b.id) pc, "
        "(SELECT COUNT(*) FROM ballots v WHERE v.poll_id=b.id AND v.valid=1) vc "
        "FROM battles b LEFT JOIN channels c ON c.id=b.channel_id "
        "WHERE b.kind=? AND (b.creator_id=? OR c.added_by=?) ORDER BY b.id DESC LIMIT 10",
        (kind, uid, uid))
    if not rows:
        await m.answer("Hozircha hech narsa yo'q. Botdagi yaratish tugmalaridan foydalaning!")
        return
    lines, kb = [], []
    for r in rows:
        st = "🟢 faol" if r["status"] == "active" else "🔴 yakunlangan"
        link = post_link(r["channel_id"], r["cuser"], r["message_id"])
        line = (f"<b>#{r['id']}</b> {esc(r['title'] or '')}\n📣 {esc(r['ctitle'] or '?')} · "
                f"👥 {r['pc']} · 🗳 {r['vc']} · {st}")
        if link:
            line += f"\n🔗 {link}"
        lines.append(line)
        kb.append([InlineKeyboardButton(text=f"⚙️ #{r['id']} boshqarish", callback_data=f"pl:{r['id']}")])
    await m.answer("\n\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


async def h_mybattles(m, u):
    await my_polls(m, "battle")


async def h_mycontests(m, u):
    await my_polls(m, "contest")


async def h_part(m, u):
    rows = await many(
        "SELECT b.*, c.username cuser FROM entrants e JOIN battles b ON b.id=e.poll_id "
        "LEFT JOIN channels c ON c.id=b.channel_id "
        "WHERE e.user_id=? ORDER BY b.id DESC LIMIT 10", (u["id"],))
    if not rows:
        await m.answer("🙋 Siz hali hech qaysi battle/konkursda qatnashmagansiz.")
        return
    lines = ["🙋 <b>Ishtirokim</b>\n"]
    for b in rows:
        st = await standings(b["id"])
        rank = next((i + 1 for i, r in enumerate(st) if r["user_id"] == u["id"]), "-")
        votes = next((r["votes"] for r in st if r["user_id"] == u["id"]), 0)
        link = post_link(b["channel_id"], b["cuser"], b["message_id"]) or ""
        status = "🟢" if b["status"] == "active" else "🔴"
        lines.append(f"{status} #{b['id']} — o'rningiz: <b>{rank}/{len(st)}</b>, ovoz: <b>{votes}</b> {link}")
    await m.answer("\n".join(lines))


async def h_top(m, u):
    rows = await many("SELECT * FROM users WHERE banned=0 ORDER BY balance DESC LIMIT 10")
    lines = ["🏅 <b>Ball reytingi — Top 10</b>\n"]
    for i, r in enumerate(rows):
        mk = MEDALS[i] if i < 3 else f"{i + 1}."
        lines.append(f"{mk} {uname(r)} — <b>{r['balance']}</b> ball")
    await m.answer("\n".join(lines))


async def h_profile(m, u):
    uid = u["id"]
    refs = await scalar("SELECT COUNT(*) FROM users WHERE ref_by=? AND ref_paid=1", (uid,))
    made = await scalar("SELECT COUNT(*) FROM battles WHERE creator_id=?", (uid,))
    voted = await scalar("SELECT COUNT(*) FROM ballots WHERE voter_id=? AND valid=1", (uid,))
    joined = await scalar("SELECT COUNT(*) FROM entrants WHERE user_id=?", (uid,))
    await m.answer(
        f"👤 <b>Profil</b>\n\n🆔 ID: <code>{uid}</code>\n📛 Ism: {esc(u['name'] or '-')}\n"
        f"💰 Ball: <b>{u['balance']}</b>\n👥 Taklif qilganlar: <b>{refs}</b>\n"
        f"⚔️ Yaratgan battle/konkurslari: <b>{made}</b>\n🙋 Qatnashganlari: <b>{joined}</b>\n"
        f"🗳 Bergan ovozlari: <b>{voted}</b>\n📅 Ro'yxatdan o'tgan: {fmt_ts(u['joined_at'])}")


async def h_lang(m, u):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🇺🇿 O'zbekcha", callback_data="lang:uz"),
        InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang:ru"),
        InlineKeyboardButton(text="🇬🇧 English", callback_data="lang:en"),
    ]])
    await m.answer("🌐 Tilni tanlang / Выберите язык / Choose language:", reply_markup=kb)


@router.callback_query(F.data.startswith("lang:"))
async def cb_lang(cb: CallbackQuery):
    lang = cb.data.split(":")[1]
    if lang not in LANGS:
        return await cb.answer()
    await ex("UPDATE users SET lang=? WHERE id=?", (lang, cb.from_user.id))
    await cb.message.answer("✅", reply_markup=menu_kb(lang, cb.from_user.id))
    await cb.answer()


async def h_guide(m, u):
    await m.answer(GUIDE)


async def h_share(m, u):
    link = f"https://t.me/{BOT_USERNAME}?start=ref{u['id']}"
    bonus = await gset("ref_bonus")
    n = await scalar("SELECT COUNT(*) FROM users WHERE ref_by=? AND ref_paid=1", (u["id"],))
    await m.answer(
        f"👥 <b>Do'stlarni taklif qiling!</b>\n\nHar bir do'st uchun <b>+{bonus} ball</b>.\n\n"
        f"🔗 Sizning havolangiz:\n{link}\n\n👥 Taklif qilinganlar: <b>{n}</b>")


async def h_bonus(m, u):
    now = int(time.time())
    last = u["last_bonus"] or 0
    if now - last < 86400:
        left = 86400 - (now - last)
        await m.answer(f"⏳ Keyingi bonus: <b>{left // 3600} soat {(left % 3600) // 60} daqiqa</b> dan keyin.")
        return
    lo, hi = await gset("bonus_min"), await gset("bonus_max")
    amt = random.randint(min(lo, hi), max(lo, hi))
    await ex("UPDATE users SET balance=balance+?, last_bonus=? WHERE id=?", (amt, now, u["id"]))
    await m.answer(f"🎁 Kunlik bonus: <b>+{amt} ball</b>!\n💰 Balans: <b>{u['balance'] + amt}</b>")


async def h_quiz(m, u):
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    if u["last_quiz"] == today:
        await m.answer("🧠 Bugun viktorinada qatnashgansiz. Ertaga yangi savol!")
        return
    q = await one("SELECT * FROM quiz_questions ORDER BY RANDOM() LIMIT 1")
    if not q:
        await m.answer("Hozircha savollar yo'q.")
        return
    await ex("UPDATE users SET last_quiz=? WHERE id=?", (today, u["id"]))
    opts = json.loads(q["opts"])
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=o, callback_data=f"q:{q['id']}:{i}")] for i, o in enumerate(opts)])
    await m.answer(f"🧠 <b>Kunlik viktorina</b>\n\n{esc(q['q'])}", reply_markup=kb)


@router.callback_query(F.data.startswith("q:"))
async def cb_quiz(cb: CallbackQuery):
    _, qid, idx = cb.data.split(":")
    q = await one("SELECT * FROM quiz_questions WHERE id=?", (int(qid),))
    if not q:
        return await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        return await cb.answer()
    if int(idx) == q["correct"]:
        r = await gset("quiz_reward")
        await add_balance(cb.from_user.id, r)
        await cb.message.answer(f"✅ To'g'ri! <b>+{r} ball</b>")
    else:
        right = json.loads(q["opts"])[q["correct"]]
        await cb.message.answer(f"❌ Noto'g'ri. To'g'ri javob: <b>{esc(right)}</b>")
    await cb.answer()


async def h_shop(m, u):
    items = await many("SELECT * FROM shop_items ORDER BY id")
    if not items:
        await m.answer("🛍 Do'kon hozircha bo'sh.")
        return
    lines = [f"🛍 <b>Ball do'koni</b>\n💰 Balansingiz: <b>{u['balance']}</b>\n"]
    kb = []
    for it in items:
        lines.append(f"<b>{esc(it['name'])}</b> — {it['price']} ball\n{esc(it['descr'] or '')}\n")
        kb.append([InlineKeyboardButton(text=f"🛒 {it['name']} ({it['price']})", callback_data=f"buy:{it['id']}")])
    await m.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(cb: CallbackQuery):
    it = await one("SELECT * FROM shop_items WHERE id=?", (int(cb.data.split(":")[1]),))
    u = await get_user(cb.from_user.id)
    if not it:
        return await cb.answer("Mahsulot topilmadi", show_alert=True)
    if u["balance"] < it["price"]:
        return await cb.answer("❌ Ballingiz yetarli emas!", show_alert=True)
    await add_balance(u["id"], -it["price"])
    await ex("INSERT INTO purchases(user_id,item_id,price,ts) VALUES(?,?,?,?)",
             (u["id"], it["id"], it["price"], int(time.time())))
    await cb.message.answer(f"✅ <b>{esc(it['name'])}</b> sotib olindi! Admin siz bilan bog'lanadi.")
    for a in ADMINS:
        try:
            await bot.send_message(
                a, f"🛒 <b>Yangi xarid</b>\n{esc(it['name'])} — {it['price']} ball\n"
                   f"👤 {esc(u['name'] or '')} (@{u['username'] or '-'}) <code>{u['id']}</code>")
        except Exception:
            pass
    await cb.answer()


HANDLERS = {
    "m_battle": h_battle, "m_contest": h_contest, "m_mybattles": h_mybattles,
    "m_mycontests": h_mycontests, "m_part": h_part, "m_top": h_top,
    "m_quiz": h_quiz, "m_bonus": h_bonus, "m_shop": h_shop, "m_profile": h_profile,
    "m_lang": h_lang, "m_guide": h_guide, "m_share": h_share,
}


ADMIN_ACTIONS = {
    "📊 Statistika": ("stats", "Statistika"),
    "📡 Kanallar": ("chans", "Kanallar"),
    "📢 Reklama": ("bc", "Reklama"),
    "📌 Majburiy kanal": ("req", "Majburiy kanal"),
    "🎟 Promokodlar": ("promo", "Promokodlar"),
    "🛍 Do'kon": ("shop", "Do'kon"),
    "❓ Viktorina": ("quiz", "Viktorina"),
    "⚙️ Sozlamalar": ("set", "Sozlamalar"),
    "👥 Foydalanuvchilar": ("usr", "Foydalanuvchilar"),
    "👑 Adminlar": ("adms", "Adminlar"),
    "🔥 Faol battle/konkurslar": ("act", "Faol battle/konkurslar"),
}


@router.message(F.chat.type == "private", F.text.in_(set(MENU) | set(ADMIN_ACTIONS) | {USER_MENU_BUTTON, ADMIN_MENU_BUTTON}))
async def on_menu(m: Message, state: FSMContext):
    await state.clear()
    if is_admin(m.from_user.id) and m.text == USER_MENU_BUTTON:
        ADMIN_USER_MODE.add(m.from_user.id)
        u, _ = await ensure_user(m.from_user)
        await m.answer("👥 <b>Foydalanuvchilar menyusi</b>", reply_markup=menu_kb(u["lang"], m.from_user.id))
        return
    if is_admin(m.from_user.id) and m.text == ADMIN_MENU_BUTTON:
        ADMIN_USER_MODE.discard(m.from_user.id)
        await m.answer("🛠 <b>Admin funksiyalari</b>", reply_markup=menu_kb("uz", m.from_user.id))
        return
    if is_admin(m.from_user.id) and m.text in ADMIN_ACTIONS:
        action, title = ADMIN_ACTIONS[m.text]

        # Reply-keyboard bosilganda mavjud admin callback funksiyasini shu zahoti ishga tushiramiz.
        async def _send(text, reply_markup=None, **kwargs):
            return await m.answer(text, reply_markup=reply_markup, **kwargs)

        fake_message = SimpleNamespace(answer=_send, edit_text=_send, chat=m.chat)

        async def _cb_answer(*args, **kwargs):
            return None

        fake_cb = SimpleNamespace(
            data=f"adm:{action}", from_user=m.from_user,
            message=fake_message, answer=_cb_answer
        )
        handlers = {
            "stats": adm_stats, "chans": adm_chans, "bc": adm_bc,
            "req": adm_req, "promo": adm_promo, "shop": adm_shop,
            "quiz": adm_quiz, "set": adm_set, "usr": adm_usr,
            "adms": adm_adms, "act": adm_act,
        }
        handler = handlers.get(action)
        if handler:
            await handler(fake_cb)
        else:
            await m.answer(f"❌ {esc(title)} funksiyasi topilmadi.")
        return
    key = MENU[m.text]
    u, _ = await ensure_user(m.from_user)
    if not await gate(m):
        return
    if key == "m_support":
        await state.set_state(SupportFlow.text)
        await m.answer("✉️ Xabaringizni yozing (bekor qilish: /cancel):")
        return
    if key == "m_promo":
        await state.set_state(PromoFlow.code)
        await m.answer("🎟 Promokodni yuboring (bekor qilish: /cancel):")
        return
    if key == "m_contest":
        chans = await my_admin_channels(m.from_user.id)
        if not chans:
            return await m.answer("❗ Bot admin bo'lgan kanalingiz topilmadi. Botni kanalingizga admin qiling.")
        await state.set_state(ContestFlow.body)
        return await m.answer("🏆 <b>KONKURS YARATISH</b>\n\n1. Konkurs matnini yuboring:", reply_markup=CANCEL_KB)
    await HANDLERS[key](m, u)


# ---------------------------------------------------------- support
@router.message(SupportFlow.text)
async def support_send(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Matn yuboring.")
    await state.clear()
    u = m.from_user
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="↩️ Javob berish", callback_data=f"rep:{u.id}")]])
    for a in ADMINS:
        try:
            await bot.send_message(
                a, f"📩 <b>Murojaat</b>\n👤 {esc(u.full_name)} (@{u.username or '-'}) <code>{u.id}</code>\n\n{esc(m.text)}",
                reply_markup=kb)
        except Exception:
            pass
    await m.answer("✅ Murojaatingiz adminlarga yuborildi.")


# ---------------------------------------------------------- promo
@router.message(PromoFlow.code)
async def promo_use(m: Message, state: FSMContext):
    if not m.text:
        return
    code = m.text.strip().upper()
    await state.clear()
    p = await one("SELECT * FROM promos WHERE code=?", (code,))
    if not p:
        return await m.answer("❌ Bunday promokod yo'q.")
    if p["max_uses"] and p["used"] >= p["max_uses"]:
        return await m.answer("❌ Promokod limiti tugagan.")
    if await one("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, m.from_user.id)):
        return await m.answer("❌ Siz bu promokodni ishlatgansiz.")
    await ex("INSERT INTO promo_uses(code,user_id) VALUES(?,?)", (code, m.from_user.id))
    await ex("UPDATE promos SET used=used+1 WHERE code=?", (code,))
    await add_balance(m.from_user.id, p["amount"])
    await m.answer(f"✅ Promokod qabul qilindi! <b>+{p['amount']} ball</b>")


# ---------------------------------------------------------- botdan battle/konkurs yaratish

# =============================== KONKURS YARATISH (alohida sozlamalar)
CANCEL_TEXT = "❌ Bekor qilish"
CANCEL_KB = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=CANCEL_TEXT)]], resize_keyboard=True)
COLOR_LABELS = {"red": "🟥 Qizil", "green": "🟩 Yashil", "blue": "🟦 Ko'k"}


@router.message(F.text == CANCEL_TEXT)
async def cancel_any_flow(m, state: FSMContext):
    await state.clear()
    u = await get_user(m.from_user.id)
    await m.answer("❎ Bekor qilindi.", reply_markup=menu_kb(u["lang"] if u else "uz", m.from_user.id))


@router.message(F.text == "🏆 KONKURS yaratish")
async def contest_start_text(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id) and not await get_user(m.from_user.id):
        return
    chans = await my_admin_channels(m.from_user.id)
    if not chans:
        return await m.answer("❗ Bot admin bo'lgan kanalingiz topilmadi.")
    await state.clear()
    await state.set_state(ContestFlow.body)
    await m.answer("🏆 KONKURS YARATISH\n\n1. Konkurs matnini yuboring:", reply_markup=CANCEL_KB)


@router.message(ContestFlow.body)
async def contest_body(m: Message, state: FSMContext):
    body = (m.text or "").strip()
    if not body:
        return await m.answer("Matn bo'sh bo'lmasin.", reply_markup=CANCEL_KB)
    await state.update_data(c_body=body[:3500])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=COLOR_LABELS[c], callback_data=f"ccolor:{c}")] for c in ("red", "green", "blue")
    ] + [[InlineKeyboardButton(text=CANCEL_TEXT, callback_data="ccancel")]])
    await m.answer("2. Tugma fon rangini tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("ccolor:"))
async def contest_color(cb: CallbackQuery, state: FSMContext):
    color = cb.data.split(":")[1]
    if color not in COLOR_LABELS:
        return await cb.answer("Rang xato", show_alert=True)
    await state.update_data(c_color=color)
    await state.set_state(ContestFlow.button_text)
    await cb.message.answer("3. Tugma matnini yuboring (1–20 ta so'z):", reply_markup=CANCEL_KB)
    await cb.answer()


@router.message(ContestFlow.button_text)
async def contest_btntext(m: Message, state: FSMContext):
    val = (m.text or "").strip()
    if not 1 <= len(val.split()) <= 20 or len(val) > 50:
        return await m.answer("1–20 ta so'z kiriting (tugma matni 50 belgidan oshmasin).", reply_markup=CANCEL_KB)
    chans = await my_admin_channels(m.from_user.id)
    if not chans:
        return await m.answer("Kanal topilmadi. Bot adminligini tekshiring.", reply_markup=CANCEL_KB)
    await state.update_data(c_button=val[:64], c_channels=[{"id": c["id"], "title": c["title"]} for c in chans[:20]])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📣 {c['title']}", callback_data=f"cchannel:{c['id']}")] for c in chans[:20]
    ] + [[InlineKeyboardButton(text=CANCEL_TEXT, callback_data="ccancel")]])
    await state.set_state(ContestFlow.channel)
    await m.answer("4. Qaysi kanalda e'lon qilinsin?", reply_markup=kb)


@router.callback_query(F.data.startswith("cchannel:"))
async def contest_channel(cb: CallbackQuery, state: FSMContext):
    cid = int(cb.data.split(":")[1])
    d = await state.get_data()
    if cid not in [int(x["id"]) for x in d.get("c_channels", [])]:
        return await cb.answer("Kanal tanlovi noto'g'ri", show_alert=True)
    try:
        bm = await bot.get_chat_member(cid, BOT_ID)
        um = await bot.get_chat_member(cid, cb.from_user.id)
        if bm.status not in ("administrator", "creator") or um.status not in ("administrator", "creator"):
            raise ValueError()
        chat = await bot.get_chat(cid)
    except Exception:
        return await cb.answer("Siz va bot kanalda admin bo'lishingiz kerak.", show_alert=True)
    await state.update_data(c_channel=cid, c_channel_title=chat.title)
    await state.set_state(ContestFlow.required)
    await cb.message.answer("5. Majburiy kanallarni yuboring (@kanal yoki t.me havola, vergul bilan). Bo'lmasa - yuboring:",
                            reply_markup=CANCEL_KB)
    await cb.answer()


async def parse_extra_channels(raw):
    if raw.strip() == "-":
        return []
    out = []
    for v in [x.strip() for x in re.split(r"[,;\n]+", raw) if x.strip()][:10]:
        target = v
        if "t.me/" in v:
            target = "@" + v.split("t.me/")[-1].strip("/").split("/")[0]
        elif not v.startswith("@") and not v.lstrip("-").isdigit():
            target = "@" + v
        try:
            chat = await bot.get_chat(target)
            bm = await bot.get_chat_member(chat.id, BOT_ID)
            if bm.status not in ("administrator", "creator"):
                raise ValueError()
            out.append({"id": chat.id, "title": chat.title or target,
                        "link": f"https://t.me/{chat.username}" if chat.username else v})
        except Exception:
            raise ValueError(f"{v} kanalida bot admin emas yoki kanal topilmadi")
    return out


@router.message(ContestFlow.required)
async def contest_required(m: Message, state: FSMContext):
    try:
        req = await parse_extra_channels((m.text or "").strip())
    except ValueError as e:
        return await m.answer("❌ " + str(e) + ". Qayta kiriting.", reply_markup=CANCEL_KB)
    await state.update_data(c_required=req)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👥 Ishtirokchilar soni", callback_data="cmode:count")],
        [InlineKeyboardButton(text="⏰ Vaqt", callback_data="cmode:time")],
        [InlineKeyboardButton(text=CANCEL_TEXT, callback_data="ccancel")]])
    await m.answer("6. Konkurs tugash usulini tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("cmode:"))
async def contest_mode(cb: CallbackQuery, state: FSMContext):
    mode = cb.data.split(":")[1]
    if mode not in ("count", "time"):
        return await cb.answer("Xato", show_alert=True)
    await state.update_data(c_mode=mode)
    await state.set_state(ContestFlow.finish_value)
    prompt = ("Ishtirokchilar sonini kiriting (masalan 100):" if mode == "count"
              else "Tugash vaqtini kiriting: kun.oy.yil soat:minut (masalan 25.12.2026 18:00)")
    await cb.message.answer(prompt, reply_markup=CANCEL_KB)
    await cb.answer()


@router.message(ContestFlow.finish_value)
async def contest_finish_value(m: Message, state: FSMContext):
    d = await state.get_data()
    raw = (m.text or "").strip()
    if d["c_mode"] == "count":
        if not raw.isdigit() or not 1 <= int(raw) <= 90:
            return await m.answer("1 dan 90 gacha son kiriting.", reply_markup=CANCEL_KB)
        end = None
        maximum = int(raw)
    else:
        try:
            dt = datetime.strptime(raw, "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
            end = int(dt.timestamp())
            if end <= int(time.time()):
                raise ValueError()
        except Exception:
            return await m.answer("Sana noto'g'ri yoki o'tgan. Format: kun.oy.yil soat:minut", reply_markup=CANCEL_KB)
        maximum = 0
    await state.update_data(c_end=end, c_max=maximum)
    d = await state.get_data()
    req = "\n".join("• " + esc(x["title"]) for x in d.get("c_required", [])) or "• Yo'q"
    finish = f"{maximum} ishtirokchi" if d["c_mode"] == "count" else fmt_ts(end)
    summary = (f"🧾 <b>KONKURSNI TASDIQLASH</b>\n\n📝 {esc(d['c_body'])}\n\n🎨 {COLOR_LABELS[d['c_color']]}\n"
               f"🔘 {esc(d['c_button'])}\n📣 {esc(d['c_channel_title'])}\n📌 Majburiy kanallar:\n{req}\n"
               f"🏁 Tugash: {finish}\n\nE'lon qilinsinmi?")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Tasdiqlash", callback_data="cconfirm:yes")],
        [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cconfirm:no")]])
    await state.set_state(ContestFlow.confirm)
    await m.answer(summary, reply_markup=kb)


@router.callback_query(F.data.startswith("cconfirm:"))
async def contest_confirm(cb: CallbackQuery, state: FSMContext):
    if cb.data.endswith(":no"):
        await state.clear()
        u = await get_user(cb.from_user.id)
        await cb.message.answer("❎ Konkurs bekor qilindi.", reply_markup=menu_kb(u["lang"] if u else "uz", cb.from_user.id))
        return await cb.answer()
    d = await state.get_data()
    pid = None
    try:
        now = int(time.time())
        pid = await ex(
            "INSERT INTO battles(kind,channel_id,title,prize,winners,creator_id,created_at,ends_at,status,"
            "button_text,button_color,finish_mode,max_participants,required_channels) "
            "VALUES('contest',?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d["c_channel"], d["c_body"], "", 1, cb.from_user.id, now, d.get("c_end"), "active",
             d["c_button"], d["c_color"], d["c_mode"], d["c_max"],
             json.dumps(d.get("c_required", []), ensure_ascii=False)))
        txt, kb = await render_post(pid)
        msg = await bot.send_message(d["c_channel"], txt, reply_markup=kb)
        await ex("UPDATE battles SET message_id=? WHERE id=?", (msg.message_id, pid))
        await state.clear()
        u = await get_user(cb.from_user.id)
        await cb.message.answer("✅ Konkurs kanalda e'lon qilindi!", reply_markup=menu_kb(u["lang"] if u else "uz", cb.from_user.id))
        await cb.answer("Tayyor!")
    except Exception as e:
        log.exception("contest publish: %s", e)
        if pid:
            await ex("DELETE FROM battles WHERE id=?", (pid,))
        await cb.answer("E'lon qilib bo'lmadi. Bot adminligini tekshiring.", show_alert=True)


@router.callback_query(F.data == "ccancel")
async def contest_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    u = await get_user(cb.from_user.id)
    await cb.message.answer("❎ Bekor qilindi.", reply_markup=menu_kb(u["lang"] if u else "uz", cb.from_user.id))
    await cb.answer()


@router.callback_query(F.data.startswith("pick:"))
async def cb_pick(cb: CallbackQuery, state: FSMContext):
    _, kind, cid = cb.data.split(":")
    cid = int(cid)
    try:
        mm = await bot.get_chat_member(cid, cb.from_user.id)
        ok = mm.status in ("administrator", "creator")
    except Exception:
        ok = False
    if not ok:
        return await cb.answer("Siz bu kanalda admin emassiz!", show_alert=True)
    await state.update_data(cid=cid, kind=kind)
    await state.set_state(CreateFlow.title)
    await cb.message.answer("📝 Sarlavha yuboring (ixtiyoriy, o'tkazib yuborish: <code>-</code>):")
    await cb.answer()


@router.message(CreateFlow.title)
async def cr_title(m: Message, state: FSMContext):
    if not m.text:
        return
    await state.update_data(title="" if m.text.strip() == "-" else m.text.strip()[:200])
    await state.set_state(CreateFlow.prize)
    await m.answer("🎁 Yutuq nima? (o'tkazib yuborish: <code>-</code> → «Hozircha Sir»):")


@router.message(CreateFlow.prize)
async def cr_prize(m: Message, state: FSMContext):
    if not m.text:
        return
    await state.update_data(prize="" if m.text.strip() == "-" else m.text.strip()[:150])
    await state.set_state(CreateFlow.hours)
    await m.answer("⏰ Necha soat davom etsin? Raqam yuboring (qo'lda tugatish uchun <code>0</code>):")


async def do_create(m: Message, state: FSMContext, winners):
    d = await state.get_data()
    await state.clear()
    u = await get_user(m.from_user.id)
    try:
        await create_battle(d["kind"], d["cid"], d.get("title", ""), d.get("prize", ""),
                            d.get("hours", 0), winners, m.from_user.id)
        await m.answer("✅ Post kanalga joylandi!", reply_markup=menu_kb(u["lang"], m.from_user.id))
    except Exception as e:
        log.warning("create post: %s", e)
        await m.answer("❌ Kanalga yuborib bo'lmadi. Bot admin ekanini tekshiring.")


@router.message(CreateFlow.hours)
async def cr_hours(m: Message, state: FSMContext):
    if not m.text or not m.text.strip().isdigit():
        return await m.answer("Raqam yuboring.")
    await state.update_data(hours=min(int(m.text), 24 * 60))
    d = await state.get_data()
    if d["kind"] == "contest":
        await state.set_state(CreateFlow.winners)
        await m.answer("🏅 Nechta g'olib bo'lsin? (1–10):")
    else:
        await do_create(m, state, 1)


@router.message(CreateFlow.winners)
async def cr_winners(m: Message, state: FSMContext):
    if not m.text or not m.text.strip().isdigit() or not 1 <= int(m.text) <= 10:
        return await m.answer("1 dan 10 gacha raqam yuboring.")
    await do_create(m, state, int(m.text))


# ---------------------------------------------------------- boshqarish (yaratuvchi)
async def manage_view(cb: CallbackQuery, pid):
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b:
        return await cb.answer("Topilmadi", show_alert=True)
    parts = await standings(pid)
    lines = [f"⚙️ <b>#{pid}</b> — {'faol' if b['status'] == 'active' else 'yakunlangan'}\n"]
    kb = []
    for i, r in enumerate(parts[:MAX_PART], 1):
        lines.append(f"{i}. {uname(r)} — {r['votes']} ovoz")
        if b["status"] == "active":
            kb.append([InlineKeyboardButton(text=f"❌ {uname(r, True)[:25]} ni chiqarish",
                                            callback_data=f"rm:{pid}:{r['user_id']}")])
    if not parts:
        lines.append("Ishtirokchi yo'q.")
    if b["status"] == "active":
        kb.append([InlineKeyboardButton(text="🛑 Yakunlash", callback_data=f"stop:{pid}")])
    await show(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb) if kb else None)


@router.callback_query(F.data.startswith("pl:"))
async def cb_manage(cb: CallbackQuery):
    pid = int(cb.data.split(":")[1])
    if not await can_manage(cb.from_user.id, pid):
        return await cb.answer("Ruxsat yo'q", show_alert=True)
    await manage_view(cb, pid)
    await cb.answer()


@router.callback_query(F.data.startswith("rm:"))
async def cb_remove(cb: CallbackQuery):
    _, pid, uid = cb.data.split(":")
    pid, uid = int(pid), int(uid)
    if not await can_manage(cb.from_user.id, pid):
        return await cb.answer("Ruxsat yo'q", show_alert=True)
    await remove_from_poll(pid, uid)
    await cb.answer("Chiqarildi")
    await manage_view(cb, pid)


@router.callback_query(F.data.startswith("stop:"))
async def cb_stop(cb: CallbackQuery):
    pid = int(cb.data.split(":")[1])
    if not await can_manage(cb.from_user.id, pid):
        return await cb.answer("Ruxsat yo'q", show_alert=True)
    await cb.answer("🏁 Yakunlanmoqda...")
    await finish_poll(pid)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


# ============================================================== KANAL POSTIDAGI TUGMALAR
@router.callback_query(F.data.startswith("j:"))
async def cb_join(cb: CallbackQuery):
    pid = int(cb.data.split(":")[1])
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b or b["status"] != "active":
        return await cb.answer("🏁 Yakunlangan.", show_alert=True)
    if b["ends_at"] and b["ends_at"] <= time.time():
        await finish_poll(pid)
        return await cb.answer("🏁 Vaqt tugagan.", show_alert=True)
    u = cb.from_user
    miss = await missing_for_poll(u.id, b["channel_id"], pid)
    if miss:
        return await cb.answer(("📢 Avval obuna bo'ling: " + ", ".join(miss))[:190], show_alert=True)
    if await one("SELECT 1 FROM entrants WHERE poll_id=? AND user_id=?", (pid, u.id)):
        return await cb.answer("Siz allaqachon qatnashyapsiz ✅", show_alert=True)
    current_count = await scalar("SELECT COUNT(*) FROM entrants WHERE poll_id=?", (pid,))
    if current_count >= MAX_PART:
        return await cb.answer("❌ Ishtirokchilar soni to'lgan.", show_alert=True)
    if b["kind"] == "contest" and b["finish_mode"] == "count" and b["max_participants"] and current_count >= b["max_participants"]:
        return await cb.answer("❌ Konkurs qatnashchilari soni to'lgan.", show_alert=True)
    await ensure_user(u)
    await ex("INSERT INTO entrants(poll_id,user_id,username,name,joined_at) VALUES(?,?,?,?,?)",
             (pid, u.id, u.username, u.full_name, int(time.time())))
    dirty.add(pid)
    new_count = current_count + 1
    await cb.answer("✅ Siz qatnashchisiz! Do'stlaringizdan ovoz so'rang.", show_alert=True)
    if b["kind"] == "contest" and b["finish_mode"] == "count" and b["max_participants"] and new_count >= b["max_participants"]:
        await finish_poll(pid)
    ch = await one("SELECT username FROM channels WHERE id=?", (b["channel_id"],))
    link = post_link(b["channel_id"], ch["username"] if ch else None, b["message_id"])
    try:
        await bot.send_message(
            u.id, "✅ Siz qatnashchisiz!\n\nDo'stlaringizga shu postni yuboring va ovoz so'rang:\n" + (link or "")
                  + "\n\n⚠️ Kanaldan yoki majburiy kanallardan chiqsangiz, bergan ovozingiz hisobdan olinadi. Ishtirokchilar ro'yxati saqlanadi!")
    except Exception:
        pass


@router.callback_query(F.data.startswith("res:"))
async def cb_results(cb: CallbackQuery):
    pid = int(cb.data.split(":")[1])
    b = await one("SELECT * FROM battles WHERE id=?", (pid,))
    if not b or b["status"] != "active":
        return await cb.answer("🏁 Yakunlangan.", show_alert=True)
    uid = cb.from_user.id
    if await can_manage(uid, pid):
        now = time.time()
        if now - pending_end.get((pid, uid), 0) <= 10:
            pending_end.pop((pid, uid), None)
            await cb.answer("🏁 Yakunlanmoqda...", show_alert=True)
            await finish_poll(pid)
            return
        pending_end[(pid, uid)] = now
        return await cb.answer("❗ Tugatish uchun 10 soniya ichida tugmani yana bir marta bosing.", show_alert=True)
    parts = await standings(pid)
    if not parts:
        return await cb.answer("Hozircha ishtirokchi yo'q.", show_alert=True)
    txt = "📊 Hozirgi natijalar:\n" + "\n".join(
        f"{i + 1}. {uname(r, True)[:20]} — {r['votes']}" for i, r in enumerate(parts[:5]))
    await cb.answer(txt[:190], show_alert=True)


# ============================================================== KANAL HODISALARI
@router.my_chat_member()
async def on_bot_status(ev: ChatMemberUpdated):
    if ev.chat.type != "channel":
        return
    st = ev.new_chat_member.status
    if st == "administrator":
        await ex(
            "INSERT INTO channels(id,title,username,added_by,added_at,active) VALUES(?,?,?,?,?,1) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title, username=excluded.username, active=1, "
            "added_by=COALESCE(excluded.added_by, channels.added_by)",
            (ev.chat.id, ev.chat.title, ev.chat.username, ev.from_user.id, int(time.time())))
        try:
            await bot.send_message(
                ev.from_user.id, f"✅ Kanal ulandi: <b>{esc(ev.chat.title or '')}</b>\n"
                                 "Endi kanalga #batl deb yozing yoki botdan battle/konkurs yarating!")
        except Exception:
            pass
        for a in ADMINS:
            try:
                await bot.send_message(a, f"📡 Yangi kanal: <b>{esc(ev.chat.title or '')}</b> "
                                          f"(<code>{ev.chat.id}</code>) — {esc(ev.from_user.full_name)}")
            except Exception:
                pass
    else:
        await ex("UPDATE channels SET active=0 WHERE id=?", (ev.chat.id,))


@router.chat_member()
async def on_member(ev: ChatMemberUpdated):
    """Kanalni tark etgan ovoz beruvchining ovozini bekor qiladi; ishtirokchilar tarixini saqlaydi."""
    if ev.chat.type != "channel":
        return
    old_status = ev.old_chat_member.status
    new_status = ev.new_chat_member.status
    if new_status not in ("left", "kicked") or old_status in ("left", "kicked"):
        return

    uid = ev.new_chat_member.user.id
    cid = ev.chat.id
    global_required = bool(await one("SELECT 1 FROM required_channels WHERE chat_id=?", (cid,)))
    polls = await many("SELECT id, channel_id, required_channels FROM battles WHERE status='active'")
    affected = []
    for p in polls:
        required_here = p["channel_id"] == cid or global_required
        if not required_here:
            try:
                required_here = any(int(x.get("id")) == cid
                                    for x in json.loads(p["required_channels"] or "[]"))
            except Exception:
                required_here = False
        if required_here:
            had_vote = await one(
                "SELECT 1 FROM ballots WHERE poll_id=? AND voter_id=? AND valid=1",
                (p["id"], uid))
            if had_vote:
                await remove_from_poll(p["id"], uid)
                affected.append(p["id"])

    if affected:
        try:
            await bot.send_message(
                uid,
                "⚠️ Siz majburiy kanaldan chiqdingiz. Bergan ovozingiz hisobdan chiqarildi.\n"
                "Ishtirokchilar ro'yxati va oldingi ma'lumotlar saqlanadi.\n"
                "Qayta obuna bo'lsangiz, yana ovoz berishingiz mumkin."
            )
        except Exception:
            pass


@router.channel_post(F.text.regexp(r"^\s*#(batl|battle)\b", flags=re.I))
async def on_hashtag(post: Message):
    await ex(
        "INSERT INTO channels(id,title,username,added_by,added_at,active) VALUES(?,?,?,NULL,?,1) "
        "ON CONFLICT(id) DO UPDATE SET title=excluded.title, username=excluded.username, active=1",
        (post.chat.id, post.chat.title, post.chat.username, int(time.time())))
    ch = await one("SELECT * FROM channels WHERE id=?", (post.chat.id,))
    existing = await one("SELECT id FROM battles WHERE channel_id=? AND kind='battle' AND status='active' LIMIT 1",
                         (post.chat.id,))
    if existing:
        try:
            await bot.delete_message(post.chat.id, post.message_id)
        except Exception:
            pass
        try:
            await bot.send_message(
                post.chat.id,
                f"⚠️ Bu kanalda allaqachon faol battle mavjud (#{existing['id']}). Avval uni yakunlang.")
        except Exception:
            pass
        return
    mm = re.match(r"^\s*#(batl|battle)\b(.*)$", post.text, flags=re.I | re.S)
    lines = [ln.strip() for ln in mm.group(2).split("\n") if ln.strip()]
    title, prize, hours = parse_hashtag(lines)
    try:
        await bot.delete_message(post.chat.id, post.message_id)
    except Exception:
        tmp = await bot.send_message(post.chat.id, "⚠️ Botga «xabarlarni o'chirish» huquqini bering.")
        asyncio.create_task(delete_later(post.chat.id, tmp.message_id, 20))
    try:
        await create_battle("battle", post.chat.id, title, prize, hours, 1, ch["added_by"])
    except Exception as e:
        log.warning("hashtag post: %s", e)


# ============================================================== ADMIN PANEL
def admin_kb():
    items = [("📊 Statistika", "stats"), ("📡 Kanallar", "chans"), ("📢 Reklama", "bc"),
             ("📌 Majburiy kanal", "req"), ("🎟 Promokodlar", "promo"), ("🛍 Do'kon", "shop"),
             ("❓ Viktorina", "quiz"), ("⚙️ Sozlamalar", "set"), ("👤 Foydalanuvchi", "usr"),
             ("👑 Adminlar", "adms"), ("🔥 Faol battle/konkurs", "act")]
    rows = []
    for i in range(0, len(items), 2):
        rows.append([InlineKeyboardButton(text=a, callback_data=f"adm:{b}") for a, b in items[i:i + 2]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


BACK = [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:home")]


@router.message(Command("admin"), IsAdmin())
async def cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    ADMIN_USER_MODE.discard(m.from_user.id)
    await m.answer("🛠 <b>Admin funksiyalari</b>", reply_markup=admin_reply_kb())


@router.callback_query(F.data == "adm:home", IsAdmin())
async def adm_home(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    ADMIN_USER_MODE.discard(cb.from_user.id)
    await cb.message.answer("🛠 <b>Admin funksiyalari</b>", reply_markup=admin_reply_kb())
    await cb.answer()


# ---------------------------------------------------------- statistika
PNAMES = {"d": "Bugun", "w": "Shu hafta", "m": "Shu oy", "y": "Shu yil", "a": "Jami"}


async def stats_text(p=None):
    """Barcha davrlar bo'yicha statistika: har bir ko'rsatkich alohida qatorda."""
    allu = await scalar("SELECT COUNT(*) FROM users")
    chs = await scalar("SELECT COUNT(*) FROM channels WHERE active=1")
    periods = [
        ("d", "📅 1 KUN"), ("w", "🗓 1 HAFTA"),
        ("m", "📆 1 OY"), ("y", "🎯 1 YIL"), ("a", "♾ JAMI"),
    ]
    lines = [
        "📊 <b>BOT STATISTIKASI</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"👤 Umumiy foydalanuvchilar: <b>{allu}</b>",
        f"📡 Faol kanallar: <b>{chs}</b>",
        "",
    ]
    for key, label in periods:
        since = period_start(key)
        if key == "a":
            users = allu
            battles = await scalar("SELECT COUNT(*) FROM battles WHERE kind='battle'")
            contests = await scalar("SELECT COUNT(*) FROM battles WHERE kind='contest'")
            entrants = await scalar("SELECT COUNT(*) FROM entrants")
            votes = await scalar("SELECT COUNT(*) FROM ballots WHERE valid=1")
        else:
            users = await scalar("SELECT COUNT(*) FROM users WHERE joined_at>=?", (since,))
            battles = await scalar("SELECT COUNT(*) FROM battles WHERE kind='battle' AND created_at>=?", (since,))
            contests = await scalar("SELECT COUNT(*) FROM battles WHERE kind='contest' AND created_at>=?", (since,))
            entrants = await scalar("SELECT COUNT(*) FROM entrants WHERE joined_at>=?", (since,))
            votes = await scalar("SELECT COUNT(*) FROM ballots WHERE ts>=? AND valid=1", (since,))
        lines.extend([
            f"<b>{label}</b>",
            f"   👤 Yangi foydalanuvchilar: <b>{users}</b>",
            f"   ⚔️ Battlelar: <b>{battles}</b>",
            f"   🏆 Konkurslar: <b>{contests}</b>",
            f"   🙋 Qatnashuvlar: <b>{entrants}</b>",
            f"   🗳 Ovozlar: <b>{votes}</b>",
            "",
        ])
    top = await many(
        "SELECT p.channel_id cid, COALESCE(c.title,'?') title, "
        "SUM(p.kind='battle') b, SUM(p.kind='contest') k, COUNT(*) t "
        "FROM battles p LEFT JOIN channels c ON c.id=p.channel_id "
        "GROUP BY p.channel_id ORDER BY t DESC LIMIT 5")
    lines.append("🏅 <b>TOP 5 KANAL</b>")
    if not top:
        lines.append("— Hozircha ma'lumot yo'q")
    for i, r in enumerate(top):
        medal = MEDALS[i] if i < 3 else f"{i + 1}."
        lines.append(f"{medal} {esc(r['title'])}")
        lines.append(f"   ⚔️ Battle: <b>{r['b']}</b>")
        lines.append(f"   🏆 Konkurs: <b>{r['k']}</b>")
        lines.append(f"   📌 Jami: <b>{r['t']}</b>")
    return "\n".join(lines)


def stats_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Yangilash", callback_data="st:refresh")],
        BACK,
    ])


@router.callback_query(F.data == "adm:stats", IsAdmin())
async def adm_stats(cb: CallbackQuery):
    await show(cb, await stats_text(), stats_kb())
    await cb.answer()


@router.callback_query(F.data.startswith("st:"), IsAdmin())
async def adm_stats_p(cb: CallbackQuery):
    await show(cb, await stats_text(), stats_kb())
    await cb.answer()


@router.message(Command("stats"), IsAdmin())
async def cmd_stats(m: Message):
    await m.answer(await stats_text(), reply_markup=stats_kb())


# ---------------------------------------------------------- kanallar
@router.callback_query(F.data == "adm:chans", IsAdmin())
async def adm_chans(cb: CallbackQuery):
    rows = await many(
        "SELECT c.*, (SELECT COUNT(*) FROM battles p WHERE p.channel_id=c.id) pc FROM channels c "
        "WHERE active=1 ORDER BY pc DESC LIMIT 40")
    lines = [f"📡 <b>Bot admin bo'lgan kanallar: {len(rows)}</b>\n"]
    for r in rows:
        u = f"@{r['username']}" if r["username"] else "private"
        lines.append(f"• {esc(r['title'] or '?')} ({u}) — {r['pc']} ta")
    await show(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[BACK]))
    await cb.answer()


# ---------------------------------------------------------- reklama
@router.callback_query(F.data == "adm:bc", IsAdmin())
async def adm_bc(cb: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📡 Barcha kanallarga", callback_data="bc:ch")],
        [InlineKeyboardButton(text="👥 Barcha foydalanuvchilarga", callback_data="bc:us")],
        [InlineKeyboardButton(text="📡+👥 Hammasiga", callback_data="bc:all")],
        BACK])
    await show(cb, "📢 <b>Reklama</b>\nKimga yuboramiz? (kanallar = bot admin bo'lgan barcha kanallar)", kb)
    await cb.answer()


@router.callback_query(F.data.startswith("bc:"), IsAdmin())
async def adm_bc_t(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFlow.broadcast)
    await state.update_data(target=cb.data.split(":")[1])
    await cb.message.answer("📨 Reklama xabarini yuboring (matn, rasm, video — premium emoji ham saqlanadi). Bekor: /cancel")
    await cb.answer()


async def do_broadcast(target, from_chat, mid, admin_id):
    ok_c = fail_c = ok_u = fail_u = 0
    if target in ("ch", "all"):
        for c in await many("SELECT id FROM channels WHERE active=1"):
            if await safe_copy(c["id"], from_chat, mid):
                ok_c += 1
            else:
                fail_c += 1
            await asyncio.sleep(0.4)
    if target in ("us", "all"):
        for u in await many("SELECT id FROM users WHERE banned=0"):
            if await safe_copy(u["id"], from_chat, mid):
                ok_u += 1
            else:
                fail_u += 1
            await asyncio.sleep(0.05)
    await bot.send_message(
        admin_id, f"✅ Reklama tugadi.\n📡 Kanallar: {ok_c} ✅ / {fail_c} ❌\n👥 Userlar: {ok_u} ✅ / {fail_u} ❌")


@router.message(AdminFlow.broadcast, IsAdmin())
async def bc_send(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    await m.answer("🚀 Yuborish boshlandi...")
    asyncio.create_task(do_broadcast(d["target"], m.chat.id, m.message_id, m.from_user.id))


# ---------------------------------------------------------- majburiy kanal
@router.callback_query(F.data == "adm:req", IsAdmin())
async def adm_req(cb: CallbackQuery):
    rows = await req_list()
    kb = [[InlineKeyboardButton(text=f"🗑 {r['title']}", callback_data=f"rqd:{r['chat_id']}")] for r in rows]
    kb.append([InlineKeyboardButton(text="➕ Qo'shish", callback_data="adm:req_add")])
    kb.append(BACK)
    await show(cb, f"📌 <b>Majburiy kanallar: {len(rows)}</b>\nO'chirish uchun bosing.\n"
                   "⚠️ Bot bu kanallarda admin bo'lishi shart (ovoz ayirish uchun kerak).",
               InlineKeyboardMarkup(inline_keyboard=kb))
    await cb.answer()


@router.callback_query(F.data == "adm:req_add", IsAdmin())
async def adm_req_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFlow.add_req)
    await cb.message.answer("Kanal @username yoki ID sini yuboring (bot u kanalda admin bo'lishi shart):")
    await cb.answer()


@router.message(AdminFlow.add_req, IsAdmin())
async def req_add(m: Message, state: FSMContext):
    ref = (m.text or "").strip()
    if ref.lstrip("-").isdigit():
        ref = int(ref)
    else:
        ref = "@" + ref.split("/")[-1].lstrip("@")
    try:
        chat = await bot.get_chat(ref)
        me = await bot.get_chat_member(chat.id, BOT_ID)
        if me.status not in ("administrator", "creator"):
            raise ValueError("not admin")
        link = f"https://t.me/{chat.username}" if chat.username else await bot.export_chat_invite_link(chat.id)
    except Exception:
        return await m.answer("❌ Kanal topilmadi yoki bot unda admin emas. Qayta yuboring yoki /cancel")
    await state.clear()
    await ex("INSERT OR REPLACE INTO required_channels(chat_id,title,link) VALUES(?,?,?)",
             (chat.id, chat.title, link))
    await m.answer(f"✅ Majburiy kanal qo'shildi: {esc(chat.title)}", reply_markup=admin_kb())


@router.callback_query(F.data.startswith("rqd:"), IsAdmin())
async def req_del(cb: CallbackQuery):
    await ex("DELETE FROM required_channels WHERE chat_id=?", (int(cb.data.split(":")[1]),))
    await cb.answer("O'chirildi")
    await adm_req(cb)


# ---------------------------------------------------------- adminlar (faqat ega)
@router.callback_query(F.data == "adm:adms", IsAdmin())
async def adm_adms(cb: CallbackQuery):
    if cb.from_user.id != OWNER_ID:
        return await cb.answer("Faqat ega uchun!", show_alert=True)
    kb = []
    lines = ["👑 <b>Adminlar</b>\n"]
    for a in sorted(ADMINS):
        if a == OWNER_ID:
            lines.append(f"👑 <code>{a}</code> (ega)")
        else:
            lines.append(f"🛠 <code>{a}</code>")
            kb.append([InlineKeyboardButton(text=f"🗑 {a}", callback_data=f"add:{a}")])
    kb.append([InlineKeyboardButton(text="➕ Admin qo'shish", callback_data="adm:adm_add")])
    kb.append(BACK)
    await show(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb))
    await cb.answer()


@router.callback_query(F.data == "adm:adm_add", IsAdmin())
async def adm_adm_add(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != OWNER_ID:
        return await cb.answer("Faqat ega uchun!", show_alert=True)
    await state.set_state(AdminFlow.add_admin)
    await cb.message.answer("Yangi admin Telegram ID sini yuboring:")
    await cb.answer()


@router.message(AdminFlow.add_admin, IsAdmin())
async def adm_add_do(m: Message, state: FSMContext):
    if m.from_user.id != OWNER_ID or not (m.text or "").strip().isdigit():
        return await m.answer("ID raqam yuboring yoki /cancel")
    uid = int(m.text.strip())
    await ex("INSERT OR IGNORE INTO admins(id) VALUES(?)", (uid,))
    ADMINS.add(uid)
    await state.clear()
    await m.answer(f"✅ Admin qo'shildi: <code>{uid}</code>", reply_markup=admin_kb())
    try:
        await bot.send_message(uid, "🛠 Siz admin etildingiz! /admin")
    except Exception:
        pass


@router.callback_query(F.data.startswith("add:"), IsAdmin())
async def adm_del(cb: CallbackQuery):
    if cb.from_user.id != OWNER_ID:
        return await cb.answer("Faqat ega uchun!", show_alert=True)
    uid = int(cb.data.split(":")[1])
    if uid == OWNER_ID:
        return await cb.answer()
    await ex("DELETE FROM admins WHERE id=?", (uid,))
    ADMINS.discard(uid)
    await cb.answer("O'chirildi")
    await adm_adms(cb)


# ---------------------------------------------------------- promokod
@router.callback_query(F.data == "adm:promo", IsAdmin())
async def adm_promo(cb: CallbackQuery):
    rows = await many("SELECT * FROM promos ORDER BY rowid DESC LIMIT 30")
    lines = ["🎟 <b>Promokodlar</b>\n"]
    kb = []
    for r in rows:
        lines.append(f"<code>{esc(r['code'])}</code> — {r['amount']} ball ({r['used']}/{r['max_uses'] or '∞'})")
        kb.append([InlineKeyboardButton(text=f"🗑 {r['code']}", callback_data=f"pmd:{r['code']}")])
    kb.append([InlineKeyboardButton(text="➕ Yangi promokod", callback_data="adm:promo_add")])
    kb.append(BACK)
    await show(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb))
    await cb.answer()


@router.callback_query(F.data == "adm:promo_add", IsAdmin())
async def adm_promo_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFlow.promo_new)
    await cb.message.answer("Format: <code>KOD BALL LIMIT</code>\nMasalan: <code>YANGI 50 100</code> (limit 0 = cheksiz)")
    await cb.answer()


@router.message(AdminFlow.promo_new, IsAdmin())
async def promo_new(m: Message, state: FSMContext):
    parts = (m.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return await m.answer("❗ Format: KOD BALL LIMIT")
    await ex("INSERT OR REPLACE INTO promos(code,amount,max_uses,used) VALUES(?,?,?,0)",
             (parts[0].upper(), int(parts[1]), int(parts[2])))
    await state.clear()
    await m.answer("✅ Promokod yaratildi.", reply_markup=admin_kb())


@router.callback_query(F.data.startswith("pmd:"), IsAdmin())
async def promo_del(cb: CallbackQuery):
    await ex("DELETE FROM promos WHERE code=?", (cb.data.split(":", 1)[1],))
    await cb.answer("O'chirildi")
    await adm_promo(cb)


# ---------------------------------------------------------- do'kon
@router.callback_query(F.data == "adm:shop", IsAdmin())
async def adm_shop(cb: CallbackQuery):
    rows = await many("SELECT * FROM shop_items ORDER BY id")
    sold = await scalar("SELECT COUNT(*) FROM purchases")
    lines = [f"🛍 <b>Do'kon</b> (sotilgan: {sold})\n"]
    kb = []
    for r in rows:
        lines.append(f"#{r['id']} {esc(r['name'])} — {r['price']} ball")
        kb.append([InlineKeyboardButton(text=f"🗑 {r['name']}", callback_data=f"shd:{r['id']}")])
    kb.append([InlineKeyboardButton(text="➕ Mahsulot qo'shish", callback_data="adm:shop_add")])
    kb.append(BACK)
    await show(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb))
    await cb.answer()


@router.callback_query(F.data == "adm:shop_add", IsAdmin())
async def adm_shop_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFlow.shop_new)
    await cb.message.answer("Format: <code>Nomi | narx | tavsif</code>\nMasalan: <code>VIP 7 kun | 200 | Reklamasiz</code>")
    await cb.answer()


@router.message(AdminFlow.shop_new, IsAdmin())
async def shop_new(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split("|")]
    if len(parts) < 2 or not parts[1].isdigit():
        return await m.answer("❗ Format: Nomi | narx | tavsif")
    await ex("INSERT INTO shop_items(name,price,descr) VALUES(?,?,?)",
             (parts[0], int(parts[1]), parts[2] if len(parts) > 2 else ""))
    await state.clear()
    await m.answer("✅ Mahsulot qo'shildi.", reply_markup=admin_kb())


@router.callback_query(F.data.startswith("shd:"), IsAdmin())
async def shop_del(cb: CallbackQuery):
    await ex("DELETE FROM shop_items WHERE id=?", (int(cb.data.split(":")[1]),))
    await cb.answer("O'chirildi")
    await adm_shop(cb)


# ---------------------------------------------------------- viktorina
@router.callback_query(F.data == "adm:quiz", IsAdmin())
async def adm_quiz(cb: CallbackQuery):
    n = await scalar("SELECT COUNT(*) FROM quiz_questions")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Savol qo'shish", callback_data="adm:quiz_add")], BACK])
    await show(cb, f"❓ <b>Viktorina</b>\nSavollar soni: <b>{n}</b>", kb)
    await cb.answer()


@router.callback_query(F.data == "adm:quiz_add", IsAdmin())
async def adm_quiz_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFlow.quiz_new)
    await cb.message.answer("Format: <code>Savol | A | B | C | D | to'g'ri javob raqami</code>\n"
                            "Masalan: <code>2+2 nechi? | 3 | 4 | 5 | 6 | 2</code> (2-4 variant)")
    await cb.answer()


@router.message(AdminFlow.quiz_new, IsAdmin())
async def quiz_new(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split("|")]
    if len(parts) < 4 or not parts[-1].isdigit():
        return await m.answer("❗ Format: Savol | A | B | C | D | raqam")
    opts = parts[1:-1]
    c = int(parts[-1]) - 1
    if not 2 <= len(opts) <= 4 or not 0 <= c < len(opts):
        return await m.answer("❗ 2-4 variant va to'g'ri raqam bo'lsin.")
    await ex("INSERT INTO quiz_questions(q,opts,correct) VALUES(?,?,?)",
             (parts[0], json.dumps(opts, ensure_ascii=False), c))
    await state.clear()
    await m.answer("✅ Savol qo'shildi.", reply_markup=admin_kb())


# ---------------------------------------------------------- sozlamalar
@router.callback_query(F.data == "adm:set", IsAdmin())
async def adm_set(cb: CallbackQuery):
    kb = []
    lines = ["⚙️ <b>Sozlamalar</b>\n"]
    for k, name in SET_NAMES.items():
        lines.append(f"{name}: <b>{await gset(k)}</b>")
        kb.append([InlineKeyboardButton(text=f"✏️ {name}", callback_data=f"sv:{k}")])
    kb.append(BACK)
    await show(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb))
    await cb.answer()


@router.callback_query(F.data.startswith("sv:"), IsAdmin())
async def adm_sv(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[1]
    await state.set_state(AdminFlow.set_val)
    await state.update_data(key=key)
    await cb.message.answer(f"«{SET_NAMES[key]}» uchun yangi raqamni yuboring:")
    await cb.answer()


@router.message(AdminFlow.set_val, IsAdmin())
async def sv_do(m: Message, state: FSMContext):
    if not (m.text or "").strip().isdigit():
        return await m.answer("Raqam yuboring.")
    d = await state.get_data()
    await ex("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (d["key"], m.text.strip()))
    await state.clear()
    await m.answer("✅ Saqlandi.", reply_markup=admin_kb())


# ---------------------------------------------------------- foydalanuvchilar
@router.callback_query(F.data == "adm:usr", IsAdmin())
async def adm_usr(cb: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔎 Ma'lumot (ID)", callback_data="usr:info")],
        [InlineKeyboardButton(text="💰 Ball berish/ayirish", callback_data="usr:ball")],
        [InlineKeyboardButton(text="🚫 Bloklash", callback_data="usr:ban"),
         InlineKeyboardButton(text="✅ Blokdan chiqarish", callback_data="usr:unban")],
        BACK])
    total = await scalar("SELECT COUNT(*) FROM users")
    banned = await scalar("SELECT COUNT(*) FROM users WHERE banned=1")
    await show(cb, f"👤 <b>Foydalanuvchilar</b>\nJami: <b>{total}</b> · Bloklangan: <b>{banned}</b>", kb)
    await cb.answer()


@router.callback_query(F.data.startswith("usr:"), IsAdmin())
async def adm_usr_a(cb: CallbackQuery, state: FSMContext):
    act = cb.data.split(":")[1]
    st = {"info": AdminFlow.user_info, "ball": AdminFlow.give_ball,
          "ban": AdminFlow.ban, "unban": AdminFlow.unban}[act]
    await state.set_state(st)
    await cb.message.answer("ID va ball yuboring: <code>123456 50</code> (manfiy ham mumkin)" if act == "ball"
                            else "Foydalanuvchi ID sini yuboring:")
    await cb.answer()


@router.message(AdminFlow.user_info, IsAdmin())
async def usr_info(m: Message, state: FSMContext):
    if not (m.text or "").strip().isdigit():
        return await m.answer("ID yuboring.")
    u = await get_user(int(m.text))
    await state.clear()
    if not u:
        return await m.answer("Topilmadi.")
    await m.answer(f"👤 {esc(u['name'] or '')} @{u['username'] or '-'}\n🆔 <code>{u['id']}</code>\n"
                   f"💰 {u['balance']} ball\n🚫 Bloklangan: {'ha' if u['banned'] else 'yoq'}\n"
                   f"📅 {fmt_ts(u['joined_at'])}")


@router.message(AdminFlow.give_ball, IsAdmin())
async def usr_ball(m: Message, state: FSMContext):
    parts = (m.text or "").split()
    try:
        uid, amt = int(parts[0]), int(parts[1])
    except Exception:
        return await m.answer("Format: ID BALL")
    if not await get_user(uid):
        return await m.answer("Foydalanuvchi topilmadi.")
    await add_balance(uid, amt)
    await state.clear()
    await m.answer("✅ Bajarildi.", reply_markup=admin_kb())
    try:
        await bot.send_message(uid, f"💰 Balansingiz o'zgardi: {amt:+d} ball")
    except Exception:
        pass


@router.message(AdminFlow.ban, IsAdmin())
async def usr_ban(m: Message, state: FSMContext):
    if not (m.text or "").strip().isdigit():
        return await m.answer("ID yuboring.")
    await ex("UPDATE users SET banned=1 WHERE id=?", (int(m.text),))
    await state.clear()
    await m.answer("🚫 Bloklandi.", reply_markup=admin_kb())


@router.message(AdminFlow.unban, IsAdmin())
async def usr_unban(m: Message, state: FSMContext):
    if not (m.text or "").strip().isdigit():
        return await m.answer("ID yuboring.")
    await ex("UPDATE users SET banned=0 WHERE id=?", (int(m.text),))
    await state.clear()
    await m.answer("✅ Blokdan chiqarildi.", reply_markup=admin_kb())


# ---------------------------------------------------------- faol postlar
@router.callback_query(F.data == "adm:act", IsAdmin())
async def adm_act(cb: CallbackQuery):
    rows = await many(
        "SELECT p.*, c.title ctitle, c.username cuser, "
        "(SELECT COUNT(*) FROM entrants e WHERE e.poll_id=p.id) pc, "
        "(SELECT COUNT(*) FROM ballots v WHERE v.poll_id=p.id AND v.valid=1) vc FROM battles p "
        "LEFT JOIN channels c ON c.id=p.channel_id WHERE p.status='active' ORDER BY p.id DESC LIMIT 15")
    lines = [f"🔥 <b>Faol battle/konkurslar: {len(rows)}</b>\n"]
    kb = []
    for r in rows:
        icon = "⚔️" if r["kind"] == "battle" else "🏆"
        link = post_link(r["channel_id"], r["cuser"], r["message_id"]) or ""
        lines.append(f"{icon} #{r['id']} {esc(r['ctitle'] or '?')} — 👥 {r['pc']} · 🗳 {r['vc']} {link}")
        kb.append([InlineKeyboardButton(text=f"⚙️ #{r['id']} boshqarish", callback_data=f"pl:{r['id']}")])
    kb.append(BACK)
    await show(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb))
    await cb.answer()


# ---------------------------------------------------------- murojaatga javob
@router.callback_query(F.data.startswith("rep:"), IsAdmin())
async def adm_reply(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFlow.reply)
    await state.update_data(uid=int(cb.data.split(":")[1]))
    await cb.message.answer("↩️ Javob matnini yuboring (bekor: /cancel):")
    await cb.answer()


@router.message(AdminFlow.reply, IsAdmin())
async def adm_reply_send(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    try:
        await bot.send_message(d["uid"], "📨 <b>Admin javobi:</b>\n\n" + esc(m.text or ""))
        await m.answer("✅ Yuborildi.")
    except Exception:
        await m.answer("❌ Yuborib bo'lmadi.")


# ============================================================== RUN
async def start_web():
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def main():
    global bot, BOT_USERNAME, BOT_ID
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN topilmadi!")
    if not OWNER_ID:
        raise SystemExit("ADMIN_ID topilmadi!")
    await db_init()
    await load_admins()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    me = await bot.get_me()
    BOT_USERNAME, BOT_ID = me.username, me.id
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(BanMW())
    dp.callback_query.outer_middleware(BanMW())
    dp.include_router(router)
    await start_web()
    asyncio.create_task(refresher())
    asyncio.create_task(finisher())
    asyncio.create_task(verifier())      # ovoz beruvchilar obunasini davriy tekshirish
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Bot ishga tushdi: @%s", BOT_USERNAME)
    await dp.start_polling(
        bot, allowed_updates=["message", "callback_query", "channel_post",
                              "my_chat_member", "chat_member"])


if __name__ == "__main__":
    asyncio.run(main())
