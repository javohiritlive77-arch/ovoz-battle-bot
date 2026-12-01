import asyncio
import html
import logging
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from urllib.parse import quote
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus as S, ParseMode
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, ChatMemberUpdated, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup)
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO)

# ============================================================ SOZLAMALAR
BOT_TOKEN = os.getenv("BOT_TOKEN") or "BU_YERGA_TOKEN_YOZING"
ADMIN_ID = int(os.getenv("ADMIN_ID", "7676544759"))
# Doimiy saqlash: Render kabi hostingda /data diskini ulab DB_PATH=/data/battle.db qiling.
# /data mavjud bo'lsa shu joy tanlanadi; eski lokal battle.db bo'lsa birinchi ishga tushishda ko'chiriladi.
_default_db = "/data/battle.db" if os.path.isdir("/data") else "battle.db"
DB_PATH = os.getenv("DB_PATH", _default_db)
_db_parent = os.path.dirname(os.path.abspath(DB_PATH))
os.makedirs(_db_parent, exist_ok=True)

# Agar eski versiya battle.db faylida ishlagan bo'lsa, yangi joyga xavfsiz ko'chiramiz.
# SQLite backup API WAL jurnalidagi oxirgi yozuvlarni ham hisobga oladi.
_legacy_db = os.path.abspath("battle.db")
_target_db = os.path.abspath(DB_PATH)
if _target_db != _legacy_db and not os.path.exists(_target_db) and os.path.isfile(_legacy_db):
    try:
        with sqlite3.connect(_legacy_db) as _old_conn, sqlite3.connect(_target_db) as _new_conn:
            _old_conn.backup(_new_conn)
        logging.info("Eski baza yangi joyga ko'chirildi: %s", _target_db)
    except Exception:
        logging.exception("Eski bazani ko'chirishda xato")
        raise
DAILY_BONUS = 5
REF_BONUS = 15
MAX_PART = 90                                     # bitta battledagi maksimal ishtirokchi (Telegram: 100 tugma)
VERIFY_INTERVAL = 600                             # soniya: ovoz beruvchilar obunasini davriy tekshirish
TZ = timezone(timedelta(hours=5))                 # Toshkent vaqti

base = Router()
admin = Router()
router = Router()
admin.message.filter(F.from_user.id == ADMIN_ID)
admin.callback_query.filter(F.from_user.id == ADMIN_ID)

UNAME = ""
LINKS: dict[int, str] = {}
TASKS: set = set()
PENDING: dict[int, int] = {}              # obuna bo'lgach davom ettiriladigan battle qatnashuvi
PENDING_VOTE: dict[int, tuple] = {}       # obuna bo'lgach davom ettiriladigan ovoz: uid -> (battle_id, participant_id)
DIRTY: set = set()                        # qayta chizilishi kerak battle postlari
FINISHING: set = set()                    # hozir tugatilayotgan battlelar

# ============================================================ MATNLAR (uz / ru)
TX = {
    "uz": {
        "welcome": (
            "🎉 <b>Botimizga xush kelibsiz!</b>\n\n"
            "📌 <b>Ushbu Bot Orqali Siz:</b>\n\n"
            "📢 Kanallaringizda Ovozli Konkurslar Qilishingiz Mumkin!\n\n"
            "🤝 Botni Kanalga Admin Qiling\n"
            "🎖 Kanalga #batl deb yozib yuboring tayyor ⭐️\n\n"
            "📌 <b>Foydali Taraflar</b>\n\n"
            "👥 Ovoz Beruvchilar Kanalingizga Obuna Bo'lishadi ⭐️\n\n"
            "❗️ Agar Ovoz beruvchi kanaldan chiqib ketsa, ovozi avtomatik real vaqtda ayriladi ⭐️\n\n"
            "👇 Quyidagi menyudan birini tanlang:"),
        "b_battle": "🥊 Battle yaratish", "b_my": "📅 Mening battlelarim",
        "b_profile": "👤 Profil", "b_support": "✉️ Murojaat",
        "b_guide": "📖 Qo'llanma", "b_lang": "🌐 Til", "b_menu": "📋 Menyu",
        "b_bonus": "🎁 Kunlik bonus", "b_shop": "🛍 Ball do'koni",
        "b_invite": "👥 Do'stlarga ulashib ball olish", "b_back": "⬅️ Orqaga",
        "b_cancel": "❌ Bekor qilish",
        "add_ch": "➕ Botni kanalga qo'shish", "share_btn": "📤 Do'stlarga ulashish",
        "battle_info": (
            "🥊 <b>Battle yaratish</b>\n\n"
            "1️⃣ Pastdagi tugma orqali botni kanalingizga <b>admin</b> qiling "
            "(post yozish va o'chirish huquqi bilan).\n"
            "2️⃣ Kanalda <code>#batl</code> deb yozib yuboring.\n"
            "3️⃣ Bot yozuvingizni o'chirib, battle postini chiqaradi ✅"),
        "guide": (
            "📖 <b>Qo'llanma</b>\n\n"
            "1️⃣ «🥊 Battle yaratish» orqali botni kanalingizga <b>admin</b> qiling.\n"
            "2️⃣ Kanalda <code>#batl</code> deb yozing — bot uni o'chirib, battle postini chiqaradi.\n"
            "3️⃣ Ishtirokchilar postdagi «➕ Qatnashish» tugmasini bosib botga o'tadi va "
            "kanalga obuna bo'lsa ro'yxatga qo'shiladi.\n"
            "4️⃣ Do'stlar ishtirokchi tugmasini bosib ovoz beradi (kanalga obuna bo'lish shart, bitta ovoz).\n"
            "5️⃣ Ovoz bergan odam kanaldan chiqsa, ovozi avtomatik o'chadi.\n"
            "6️⃣ Kanal admini «🗳 Ovoz berganlar» orqali kim kimga ovoz berganini ko'radi.\n"
            "7️⃣ «📊 Natijalar» ni bosib battleni tugatadi — g'olib e'lon qilinadi.\n\n"
            "💰 <b>Ball tizimi:</b>\n"
            "• Kunlik bonus: <b>+5 ball</b>\n"
            "• Do'st taklif qilish: <b>+15 ball</b> (do'stingiz majburiy kanallarga obuna bo'lsa)\n"
            "• Ballarga «🛍 Ball do'koni»dan sovg'a olasiz."),
        "profile": ("👤 <b>Profil</b>\n\n🆔 ID: <code>{id}</code>\n👤 Ism: {name}\n"
                    "💰 Ball: <b>{b}</b>\n👥 Taklif qilganlar: <b>{n}</b>\n🌐 Til: {l}"),
        "support_ask": "✉️ Murojaatingizni yozing (matn, rasm yoki video).",
        "support_sent": "✅ Murojaatingiz adminga yuborildi. Javob shu yerga keladi.",
        "cancelled": "❌ Bekor qilindi.",
        "bonus_ok": "✅ Hisobingizga <b>+{x} ball</b> qo'shildi!\n💰 Jami: <b>{b}</b>",
        "bonus_no": "⏳ Bugungi bonusni olgansiz. Ertaga qaytib keling!",
        "shop_head": "🛍 <b>Ball do'koni</b>\n\n💰 Ballingiz: <b>{b}</b>\nSovg'ani tanlang 👇",
        "shop_empty": "🛍 <b>Ball do'koni</b>\n\n💰 Ballingiz: <b>{b}</b>\n\nHozircha sovg'alar yo'q.",
        "bought": "✅ Siz «{g}» sovg'asini oldingiz! Admin siz bilan bog'lanadi.",
        "no_balls": "❌ Ballingiz yetmaydi. Sizda {b} ball bor.",
        "sold_out": "😔 Bu sovg'a tugagan.",
        "invite": ("👥 <b>Do'stlarga ulashib ball oling</b>\n\n"
                   "Har bir taklif uchun <b>+{r} ball</b>! Do'stingiz majburiy kanallarga "
                   "obuna bo'lgach ball beriladi.\n\n🔗 Sizning havolangiz:\n<code>{link}</code>\n\n"
                   "👥 Taklif qilganlar: <b>{n}</b>"),
        "share_text": "Ovozli konkurs botiga qo'shiling! 🏆",
        "lang_pick": "🌐 Tilni tanlang / Выберите язык:", "lang_set": "✅ Til o'zgartirildi.",
        "menu2": "📋 <b>Menyu</b>\n\nQuyidagilardan birini tanlang 👇",
        "sub_need": "📢 Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling:",
        "sub_btn": "✅ Tekshirish", "sub_fail": "❌ Hali hamma kanalga obuna bo'lmadingiz!",
        "sub_ok": "✅ Rahmat! Endi botdan foydalanishingiz mumkin.",
        "banned": "🚫 Siz botdan bloklangansiz.",
        "my_none": "📅 Sizda hali battle yo'q. «🥊 Battle yaratish» ni bosing.",
        "my_head": "📅 <b>Mening battlelarim</b>\n\n",
        "added": "✅ Bot «{t}» kanaliga admin bo'ldi. Endi kanalda <code>#batl</code> deb yozing!",
        "ref_ok": "🎉 Do'stingiz obuna bo'ldi! Hisobingizga <b>+{n} ball</b> qo'shildi.",
        "vote_removed": ("⚠️ Siz majburiy kanaldan chiqib ketdingiz, shuning uchun bergan ovozingiz "
                         "olib tashlandi.\nQayta obuna bo'lsangiz, yana ovoz bera olasiz."),
    },
    "ru": {
        "welcome": (
            "🎉 <b>Добро пожаловать!</b>\n\n"
            "📌 <b>С помощью этого бота вы можете:</b>\n\n"
            "📢 Проводить конкурсы с голосованием в своих каналах!\n\n"
            "🤝 Сделайте бота админом канала\n"
            "🎖 Напишите в канале #batl — и всё готово ⭐️\n\n"
            "📌 <b>Преимущества</b>\n\n"
            "👥 Голосующие подписываются на ваш канал ⭐️\n\n"
            "❗️ Если голосующий выйдет из канала, его голос автоматически снимается в реальном времени ⭐️\n\n"
            "👇 Выберите пункт меню:"),
        "b_battle": "🥊 Создать батл", "b_my": "📅 Мои батлы",
        "b_profile": "👤 Профиль", "b_support": "✉️ Обращение",
        "b_guide": "📖 Инструкция", "b_lang": "🌐 Язык", "b_menu": "📋 Меню",
        "b_bonus": "🎁 Ежедневный бонус", "b_shop": "🛍 Магазин баллов",
        "b_invite": "👥 Пригласить друзей и получить баллы", "b_back": "⬅️ Назад",
        "b_cancel": "❌ Отмена",
        "add_ch": "➕ Добавить бота в канал", "share_btn": "📤 Поделиться с друзьями",
        "battle_info": (
            "🥊 <b>Создать батл</b>\n\n"
            "1️⃣ Кнопкой ниже сделайте бота <b>админом</b> канала "
            "(с правом публиковать и удалять сообщения).\n"
            "2️⃣ Напишите в канале <code>#batl</code>.\n"
            "3️⃣ Бот удалит ваше сообщение и опубликует пост батла ✅"),
        "guide": (
            "📖 <b>Инструкция</b>\n\n"
            "1️⃣ Через «🥊 Создать батл» сделайте бота <b>админом</b> канала.\n"
            "2️⃣ Напишите в канале <code>#batl</code> — бот удалит его и опубликует пост батла.\n"
            "3️⃣ Участники жмут «➕ Qatnashish» под постом, переходят в бота и, если подписаны на канал, добавляются в список.\n"
            "4️⃣ Друзья голосуют, нажимая на кнопку участника (нужна подписка на канал, один голос).\n"
            "5️⃣ Если проголосовавший выйдет из канала, его голос удаляется автоматически.\n"
            "6️⃣ Админ канала через «🗳 Ovoz berganlar» видит, кто за кого голосовал.\n"
            "7️⃣ Кнопка «📊 Natijalar» завершает батл — объявляется победитель.\n\n"
            "💰 <b>Баллы:</b>\n"
            "• Ежедневный бонус: <b>+5 баллов</b>\n"
            "• Приглашение друга: <b>+15 баллов</b> (если друг подписался на обязательные каналы)\n"
            "• Баллы можно обменять на подарки в «🛍 Магазин баллов»."),
        "profile": ("👤 <b>Профиль</b>\n\n🆔 ID: <code>{id}</code>\n👤 Имя: {name}\n"
                    "💰 Баллы: <b>{b}</b>\n👥 Приглашено: <b>{n}</b>\n🌐 Язык: {l}"),
        "support_ask": "✉️ Напишите ваше обращение (текст, фото или видео).",
        "support_sent": "✅ Обращение отправлено админу. Ответ придёт сюда.",
        "cancelled": "❌ Отменено.",
        "bonus_ok": "✅ На ваш счёт зачислено <b>+{x} баллов</b>!\n💰 Всего: <b>{b}</b>",
        "bonus_no": "⏳ Сегодняшний бонус уже получен. Приходите завтра!",
        "shop_head": "🛍 <b>Магазин баллов</b>\n\n💰 Ваши баллы: <b>{b}</b>\nВыберите подарок 👇",
        "shop_empty": "🛍 <b>Магазин баллов</b>\n\n💰 Ваши баллы: <b>{b}</b>\n\nПодарков пока нет.",
        "bought": "✅ Вы получили подарок «{g}»! Админ свяжется с вами.",
        "no_balls": "❌ Не хватает баллов. У вас {b}.",
        "sold_out": "😔 Этот подарок закончился.",
        "invite": ("👥 <b>Приглашайте друзей — получайте баллы</b>\n\n"
                   "За каждого друга <b>+{r} баллов</b>! Баллы начисляются после подписки друга "
                   "на обязательные каналы.\n\n🔗 Ваша ссылка:\n<code>{link}</code>\n\n"
                   "👥 Приглашено: <b>{n}</b>"),
        "share_text": "Присоединяйся к боту конкурсов с голосованием! 🏆",
        "lang_pick": "🌐 Tilni tanlang / Выберите язык:", "lang_set": "✅ Язык изменён.",
        "menu2": "📋 <b>Меню</b>\n\nВыберите 👇",
        "sub_need": "📢 Чтобы пользоваться ботом, подпишитесь на каналы:",
        "sub_btn": "✅ Проверить", "sub_fail": "❌ Вы подписались не на все каналы!",
        "sub_ok": "✅ Спасибо! Теперь можно пользоваться ботом.",
        "banned": "🚫 Вы заблокированы в боте.",
        "my_none": "📅 У вас пока нет батлов. Нажмите «🥊 Создать батл».",
        "my_head": "📅 <b>Мои батлы</b>\n\n",
        "added": "✅ Бот стал админом канала «{t}». Теперь напишите в канале <code>#batl</code>!",
        "ref_ok": "🎉 Ваш друг подписался! Вам начислено <b>+{n} баллов</b>.",
        "vote_removed": ("⚠️ Вы вышли из обязательного канала, поэтому ваш голос был снят.\n"
                         "Если подпишетесь снова, сможете проголосовать ещё раз."),
    },
}


def lang(uid) -> str:
    r = q("SELECT lang FROM users WHERE id=?", uid)
    return r[0]["lang"] if r else "uz"


def T(uid, key, **kw):
    s = TX[lang(uid)].get(key) or TX["uz"][key]
    return s.format(**kw) if kw else s


def ALL(key):
    return [TX["uz"][key], TX["ru"][key]]


# ============================================================ BATTLE MATNLARI (uz / ru / en)
BT = {
    "uz": {
        "head": "🏆 <b>OVOZ BATL BOSHLANDI</b> 🥱",
        "by": "@{u} dan qilindi",
        "rules": "❗️ <b>Konkurs shartlari:</b> shu kanalga obuna bo'lish va do'stlaringiz sizga ovoz berishini so'rashdan iborat.",
        "leave": "⚠️ Agar ovoz beruvchi kanaldan chiqib ketsa, ovozi avtomatik olib tashlanadi ⛔️",
        "prize": "🎁 <b>Konkursga qo'yilgan yutuqlar:</b> {p}",
        "no_prize": "Hozircha Sir 🤫",
        "end_time": "⏱ <b>Tugash vaqti:</b> {t}",
        "end_votes": "🎯 <b>Birinchi bo'lib {n} ovoz yig'gan g'olib bo'ladi</b>",
        "extra": "📢 <b>Majburiy kanallar:</b> {c}",
        "hint": "➕ Konkursga qo'shilish uchun quyidagi tugmani bosing 👇",
        "fin": "🏁 <b>OVOZ BATL TUGADI</b>",
        "winner": "🏆 <b>G'olib:</b> {w}",
        "nopart": "Ishtirokchilar bo'lmadi.",
        "b_join": "➕ Qatnashish", "b_end": "📊 Natijalar (battleni tugatish)",
        "b_done": "🏁 Battle tugagan", "b_who": "🗳 Ovoz berganlar",
        "a_ended": "Battle tugagan 🏁",
        "a_nopart": "Ishtirokchi topilmadi",
        "a_need": "Ovoz berish uchun obuna bo'ling: {c}",
        "a_voted": "Siz allaqachon ovoz bergansiz ✅",
        "a_ok": "✅ Ovozingiz qabul qilindi!",
        "a_self": "❌ O'zingizga ovoz bera olmaysiz.",
        "a_voted_for": ("ℹ️ Siz bu battleda allaqachon <b>{n}</b> ga ovoz bergansiz.\n"
                        "Bitta battleda faqat 1 marta ovoz berish mumkin."),
        "a_ok_for": ("✅ Siz <b>{n}</b> ga ovoz berdingiz!\n\n"
                     "⚠️ Kanaldan chiqib ketsangiz, ovozingiz avtomatik olib tashlanadi."),
        "a_end_admin": "Faqat kanal admini tugata oladi",
        "a_end_done": "Battle allaqachon tugagan 🏁",
        "a_end_ok": "🏁 Battle tugadi!",
        "a_who_admin": "Bu tugma faqat kanal admini/egasi uchun 🔒",
        "a_who_ok": "Ro'yxat shaxsiy xabarga yuborildi ✉️",
        "a_who_fail": "Avval botga o'tib /start bosing, so'ng qayta urining",
        "who_title": "🗳 <b>Ovoz berganlar</b>", "who_empty": "Hali ishtirokchi yo'q",
        "j_ended": "Bu battle tugagan yoki topilmadi.",
        "j_need": "Davom etish uchun avval quyidagi kanallarga obuna bo'ling 👇",
        "j_check": "✅ Tekshirish",
        "j_ok": "✅ Siz battlega qo'shildingiz! Do'stlaringizdan ovoz so'rang 🔥",
        "j_full": "❌ Ishtirokchilar soni to'lgan.",
    },
    "ru": {
        "head": "🏆 <b>ГОЛОСОВАНИЕ-БАТЛ НАЧАЛОСЬ</b> 🥱",
        "by": "Сделано в @{u}",
        "rules": "❗️ <b>Условия конкурса:</b> подписаться на этот канал и попросить друзей проголосовать за вас.",
        "leave": "⚠️ Если проголосовавший выйдет из канала, его голос будет автоматически снят ⛔️",
        "prize": "🎁 <b>Призы конкурса:</b> {p}",
        "no_prize": "Пока секрет 🤫",
        "end_time": "⏱ <b>Окончание:</b> {t}",
        "end_votes": "🎯 <b>Побеждает тот, кто первым наберёт {n} голосов</b>",
        "extra": "📢 <b>Обязательные каналы:</b> {c}",
        "hint": "➕ Чтобы участвовать, нажмите кнопку ниже 👇",
        "fin": "🏁 <b>БАТЛ ЗАВЕРШЁН</b>",
        "winner": "🏆 <b>Победитель:</b> {w}",
        "nopart": "Участников не было.",
        "b_join": "➕ Участвовать", "b_end": "📊 Результаты (завершить батл)",
        "b_done": "🏁 Батл завершён", "b_who": "🗳 Кто проголосовал",
        "a_ended": "Батл завершён 🏁",
        "a_nopart": "Участник не найден",
        "a_need": "Чтобы голосовать, подпишитесь: {c}",
        "a_voted": "Вы уже проголосовали ✅",
        "a_ok": "✅ Ваш голос принят!",
        "a_self": "❌ Нельзя голосовать за себя.",
        "a_voted_for": ("ℹ️ Вы уже проголосовали в этом батле за <b>{n}</b>.\n"
                        "В одном батле можно голосовать только один раз."),
        "a_ok_for": ("✅ Вы проголосовали за <b>{n}</b>!\n\n"
                     "⚠️ Если выйдете из канала, ваш голос будет автоматически снят."),
        "a_end_admin": "Завершить может только админ канала",
        "a_end_done": "Батл уже завершён 🏁",
        "a_end_ok": "🏁 Батл завершён!",
        "a_who_admin": "Эта кнопка только для админа/владельца канала 🔒",
        "a_who_ok": "Список отправлен в личные сообщения ✉️",
        "a_who_fail": "Сначала откройте бота и нажмите /start, затем повторите",
        "who_title": "🗳 <b>Кто проголосовал</b>", "who_empty": "Участников пока нет",
        "j_ended": "Этот батл завершён или не найден.",
        "j_need": "Чтобы продолжить, сначала подпишитесь на каналы 👇",
        "j_check": "✅ Проверить",
        "j_ok": "✅ Вы участвуете в батле! Попросите друзей проголосовать 🔥",
        "j_full": "❌ Набрано максимальное число участников.",
    },
    "en": {
        "head": "🏆 <b>VOTE BATTLE HAS STARTED</b> 🥱",
        "by": "Made with @{u}",
        "rules": "❗️ <b>Contest rules:</b> subscribe to this channel and ask your friends to vote for you.",
        "leave": "⚠️ If a voter leaves the channel, their vote is removed automatically ⛔️",
        "prize": "🎁 <b>Contest prizes:</b> {p}",
        "no_prize": "A secret for now 🤫",
        "end_time": "⏱ <b>Ends at:</b> {t}",
        "end_votes": "🎯 <b>The first to collect {n} votes wins</b>",
        "extra": "📢 <b>Required channels:</b> {c}",
        "hint": "➕ Tap the button below to join the contest 👇",
        "fin": "🏁 <b>VOTE BATTLE IS OVER</b>",
        "winner": "🏆 <b>Winner:</b> {w}",
        "nopart": "There were no participants.",
        "b_join": "➕ Join", "b_end": "📊 Results (end battle)",
        "b_done": "🏁 Battle is over", "b_who": "🗳 Who voted",
        "a_ended": "The battle is over 🏁",
        "a_nopart": "Participant not found",
        "a_need": "Subscribe to vote: {c}",
        "a_voted": "You have already voted ✅",
        "a_ok": "✅ Your vote is counted!",
        "a_self": "❌ You can't vote for yourself.",
        "a_voted_for": ("ℹ️ You have already voted for <b>{n}</b> in this battle.\n"
                        "Only one vote per battle is allowed."),
        "a_ok_for": ("✅ You voted for <b>{n}</b>!\n\n"
                     "⚠️ If you leave the channel, your vote is removed automatically."),
        "a_end_admin": "Only a channel admin can end the battle",
        "a_end_done": "The battle is already over 🏁",
        "a_end_ok": "🏁 The battle is over!",
        "a_who_admin": "This button is for channel admins/owner only 🔒",
        "a_who_ok": "The list was sent to your private chat ✉️",
        "a_who_fail": "Open the bot and press /start first, then try again",
        "who_title": "🗳 <b>Who voted</b>", "who_empty": "No participants yet",
        "j_ended": "This battle is over or not found.",
        "j_need": "To continue, first subscribe to the channels below 👇",
        "j_check": "✅ Check",
        "j_ok": "✅ You joined the battle! Ask your friends to vote 🔥",
        "j_full": "❌ The maximum number of participants has been reached.",
    },
}


def B(x, key, **kw):
    """x - battle qatori yoki til kodi ('uz'/'ru'/'en')."""
    L = x if isinstance(x, str) else (x["lang"] or "uz")
    s = BT.get(L, BT["uz"])[key]
    return s.format(**kw) if kw else s


# ============================================================ DB
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=FULL")
db.execute("PRAGMA foreign_keys=ON")


def backup_database(tag="auto"):
    """SQLite snapshotini alohida faylga yozadi; asosiy bazaga tegmaydi."""
    backup_dir = DB_PATH + ".backups"
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
    final_path = os.path.join(backup_dir, f"battle_{tag}_{stamp}.db")
    temp_path = final_path + ".tmp"
    try:
        with sqlite3.connect(temp_path) as target:
            db.backup(target)
        os.replace(temp_path, final_path)
        # Oxirgi 30 ta nusxani saqlaymiz.
        files = sorted(Path(backup_dir).glob("battle_*.db"), key=lambda x: x.stat().st_mtime)
        for old in files[:-30]:
            old.unlink(missing_ok=True)
        logging.info("Database backup created: %s", final_path)
        return final_path
    except Exception:
        logging.exception("Database backup failed")
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        return None


db.executescript("""
CREATE TABLE IF NOT EXISTS battles(
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, message_id INTEGER DEFAULT 0,
  finished INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS participants(
  battle_id INTEGER, user_id INTEGER, name TEXT, PRIMARY KEY(battle_id, user_id));
CREATE TABLE IF NOT EXISTS votes(
  battle_id INTEGER, voter_id INTEGER, voter_name TEXT, participant_id INTEGER,
  PRIMARY KEY(battle_id, voter_id));
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, name TEXT, username TEXT, lang TEXT DEFAULT 'uz',
  balls INTEGER DEFAULT 0, ref_by INTEGER DEFAULT 0, rewarded INTEGER DEFAULT 0,
  joined TEXT, banned INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0, bonus_date TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS req_channels(chat_id INTEGER PRIMARY KEY, title TEXT, link TEXT);
CREATE TABLE IF NOT EXISTS chats(chat_id INTEGER PRIMARY KEY, title TEXT, username TEXT, owner_id INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS gifts(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price INTEGER, qty INTEGER);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, gift_id INTEGER,
  gift_name TEXT, price INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS support(msg_id INTEGER PRIMARY KEY, user_id INTEGER);
CREATE TABLE IF NOT EXISTS battle_channels(battle_id INTEGER, chat_id INTEGER, title TEXT, link TEXT,
  PRIMARY KEY(battle_id, chat_id));
""")
for _col in ("name TEXT DEFAULT ''", "prize TEXT DEFAULT ''", "lang TEXT DEFAULT 'uz'",
             "end_type TEXT DEFAULT ''", "end_ts INTEGER DEFAULT 0", "end_votes INTEGER DEFAULT 0",
             "result_message_id INTEGER DEFAULT 0"):
    try:
        db.execute(f"ALTER TABLE battles ADD COLUMN {_col}")
        db.commit()
    except sqlite3.OperationalError:
        pass

# Schema yangilangandan keyin bazaning zaxira nusxasini olamiz.
backup_database("startup")


def ex(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def q(sql, *args):
    return ex(sql, *args).fetchall()


def today() -> str:
    return datetime.now(TZ).date().isoformat()


def battle(bid):
    r = q("SELECT * FROM battles WHERE id=?", bid)
    return r[0] if r else None


def standings(bid):
    return q("""SELECT p.user_id, p.name,
                (SELECT COUNT(*) FROM votes v WHERE v.battle_id=p.battle_id
                 AND v.participant_id=p.user_id) AS c
                FROM participants p WHERE p.battle_id=? ORDER BY c DESC, p.rowid""", bid)


def reg_user(user, ref=0):
    if q("SELECT 1 FROM users WHERE id=?", user.id):
        ex("UPDATE users SET name=?, username=? WHERE id=?", user.full_name, user.username or "", user.id)
        return
    if ref == user.id or not q("SELECT 1 FROM users WHERE id=?", ref):
        ref = 0
    ex("INSERT INTO users(id,name,username,joined,ref_by) VALUES(?,?,?,?,?)",
       user.id, user.full_name, user.username or "", today(), ref)


def mention(uid, name, username="") -> str:
    if username:
        return f"@{username}"
    return f'<a href="tg://user?id={uid}">{html.escape(name or str(uid))}</a>'


# ============================================================ UMUMIY YORDAMCHILAR
async def is_member(bot: Bot, chat_id, uid, default=False) -> bool:
    try:
        m = await bot.get_chat_member(chat_id, uid)
    except (TelegramBadRequest, TelegramForbiddenError):
        return default
    if m.status in (S.CREATOR, S.ADMINISTRATOR, S.MEMBER):
        return True
    return m.status == S.RESTRICTED and getattr(m, "is_member", False)


async def can_view_battle_votes(bot: Bot, chat_id, uid) -> bool:
    """Ovozlar ro'yxatini faqat bot egasi, kanal egasi yoki kanal adminiga ochadi."""
    if uid == ADMIN_ID:
        return True

    # Battle yaratilganda saqlangan kanal egasi ham huquqqa ega.
    row = q("SELECT owner_id FROM chats WHERE chat_id=?", chat_id)
    if row and row[0]["owner_id"] and int(row[0]["owner_id"]) == uid:
        return True

    # Eng ishonchli tekshiruv — Telegram'dagi hozirgi kanal admin/egasi holati.
    try:
        member = await bot.get_chat_member(chat_id, uid)
    except (TelegramBadRequest, TelegramForbiddenError):
        return False
    return member.status in (S.CREATOR, S.ADMINISTRATOR)


async def is_chan_admin(bot: Bot, chat_id, uid) -> bool:
    """Battle boshqaruvi uchun kanal admini yoki bot egasini tekshiradi."""
    return await can_view_battle_votes(bot, chat_id, uid)


async def chat_link(bot: Bot, chat_id) -> str:
    if chat_id in LINKS:
        return LINKS[chat_id]
    chat = await bot.get_chat(chat_id)
    link = f"https://t.me/{chat.username}" if chat.username else \
        (await bot.create_chat_invite_link(chat_id)).invite_link
    LINKS[chat_id] = link
    return link


def msg_link(chat_id, username, mid):
    if username:
        return f"https://t.me/{username}/{mid}"
    return f"https://t.me/c/{str(chat_id)[4:]}/{mid}"


def ib(text, data=None, url=None):
    return InlineKeyboardButton(text=text, callback_data=data, url=url)


def main_kb(uid) -> ReplyKeyboardMarkup:
    L = TX[lang(uid)]
    rows = [[KeyboardButton(text=L["b_battle"])],
            [KeyboardButton(text=L["b_my"]), KeyboardButton(text=L["b_profile"])],
            [KeyboardButton(text=L["b_guide"]), KeyboardButton(text=L["b_lang"])],
            [KeyboardButton(text=L["b_support"])]]
    if uid == ADMIN_ID:
        rows.append([KeyboardButton(text="🛠 Admin panel")])
    rows.append([KeyboardButton(text=L["b_menu"])])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def menu2_kb(uid) -> ReplyKeyboardMarkup:
    L = TX[lang(uid)]
    return ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
        [KeyboardButton(text=L["b_bonus"]), KeyboardButton(text=L["b_shop"])],
        [KeyboardButton(text=L["b_invite"])],
        [KeyboardButton(text=L["b_back"])]])


def cancel_kb(uid) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(resize_keyboard=True,
                               keyboard=[[KeyboardButton(text=T(uid, "b_cancel"))]])


# ============================================================ MAJBURIY OBUNA + REFERAL
async def missing_channels(bot: Bot, uid):
    out = []
    for r in q("SELECT * FROM req_channels"):
        if not await is_member(bot, r["chat_id"], uid):
            out.append(r)
    return out


async def send_sub_prompt(bot: Bot, chat_id, uid, miss):
    kb = InlineKeyboardBuilder()
    for r in miss:
        kb.row(ib(f"📢 {r['title']}", url=r["link"]))
    kb.row(ib(T(uid, "sub_btn"), "subchk"))
    await bot.send_message(chat_id, T(uid, "sub_need"), reply_markup=kb.as_markup())


async def maybe_reward(bot: Bot, uid):
    u = q("SELECT ref_by, rewarded FROM users WHERE id=?", uid)
    if not u or not u[0]["ref_by"] or u[0]["rewarded"]:
        return
    ex("UPDATE users SET rewarded=1 WHERE id=?", uid)
    ref = u[0]["ref_by"]
    ex("UPDATE users SET balls=balls+? WHERE id=?", REF_BONUS, ref)
    try:
        await bot.send_message(ref, T(ref, "ref_ok", n=REF_BONUS))
    except Exception:
        pass


class Gate(BaseMiddleware):
    async def __call__(self, handler, event, data):
        bot: Bot = data["bot"]
        user = event.from_user
        msg = event if isinstance(event, Message) else event.message
        if not user or not msg or msg.chat.type != "private":
            return await handler(event, data)
        ref = 0
        if isinstance(event, Message):
            mm = re.match(r"^/start r(\d+)", event.text or "")
            if mm:
                ref = int(mm.group(1))
        reg_user(user, ref)
        ex("UPDATE users SET blocked=0 WHERE id=? AND blocked=1", user.id)
        if user.id == ADMIN_ID:
            return await handler(event, data)
        if q("SELECT banned FROM users WHERE id=?", user.id)[0]["banned"]:
            await bot.send_message(msg.chat.id, T(user.id, "banned"))
            if isinstance(event, CallbackQuery):
                await event.answer()
            return
        if isinstance(event, CallbackQuery) and (event.data == "subchk" or (event.data or "").startswith("chk:")):
            return await handler(event, data)
        miss = await missing_channels(bot, user.id)
        if miss:
            # Obuna bo'lgach davom ettirish uchun: qatnashish yoki ovoz berish niyatini eslab qolamiz.
            if isinstance(event, Message):
                mb = re.match(r"^/start b(\d+)", event.text or "")
                if mb:
                    PENDING[user.id] = int(mb.group(1))
                mv = re.match(r"^/start v(\d+)_(\d+)", event.text or "")
                if mv:
                    PENDING_VOTE[user.id] = (int(mv.group(1)), int(mv.group(2)))
            elif (event.data or "").startswith("votechk:"):
                try:
                    _, b_, p_ = event.data.split(":")
                    PENDING_VOTE[user.id] = (int(b_), int(p_))
                except ValueError:
                    pass
            await send_sub_prompt(bot, msg.chat.id, user.id, miss)
            if isinstance(event, CallbackQuery):
                await event.answer()
            return
        await maybe_reward(bot, user.id)
        return await handler(event, data)


# ============================================================ BATTLE POSTI
def fmt_time(ts) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")


def extras(bid):
    return q("SELECT * FROM battle_channels WHERE battle_id=?", bid)


def post_text(b) -> str:
    L = b["lang"] or "uz"
    if not b["finished"]:
        prize = html.escape(b["prize"]) if b["prize"] else B(L, "no_prize")
        lines = [B(L, "head"), ""]
        if b["name"]:
            lines.append(f"📝 <b>{html.escape(b['name'])}</b>")
        lines += [B(L, "by", u=UNAME), B(L, "rules"), "", B(L, "leave"), "",
                  B(L, "prize", p=prize)]
        if b["end_type"] == "time" and b["end_ts"]:
            lines.append(B(L, "end_time", t=fmt_time(b["end_ts"])))
        elif b["end_type"] == "votes" and b["end_votes"]:
            lines.append(B(L, "end_votes", n=b["end_votes"]))
        ex_ = extras(b["id"])
        if ex_:
            lines.append(B(L, "extra", c=", ".join(
                f'<a href="{e["link"]}">{html.escape(e["title"])}</a>' for e in ex_)))
        lines += ["", B(L, "hint")]
        return "\n".join(lines)
    rows = standings(b["id"])
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i] if i < 3 else str(i + 1) + '.'} {html.escape(r['name'])} — <b>{r['c']}</b>"
             for i, r in enumerate(rows)]
    out = [B(L, "fin")]
    if b["name"]:
        out.append(f"📝 <b>{html.escape(b['name'])}</b>")
    out += ["", "\n".join(lines) or B(L, "nopart")]
    if rows and rows[0]["c"]:
        out += ["", B(L, "winner", w=html.escape(rows[0]["name"]))]
    out += ["", B(L, "by", u=UNAME)]
    return "\n".join(out)


def keyboard(b) -> InlineKeyboardMarkup:
    bid = b["id"]
    L = b["lang"] or "uz"
    kb = InlineKeyboardBuilder()
    if not b["finished"]:
        kb.row(ib(B(L, "b_join"), url=f"https://t.me/{UNAME}?start=b{bid}"))
    # Ovoz berish tugmasi botning shaxsiy chatiga /start deep-link orqali olib boradi:
    # t.me/<bot>?start=v<battle>_<ishtirokchi>. Bot obunani tekshirib, ovozni yozadi.
    for r in standings(bid):
        vote_link = f"https://t.me/{UNAME}?start=v{bid}_{r['user_id']}"
        kb.row(ib(f"🗳 {r['name'][:26]} — {r['c']}", url=vote_link))
    # Kanal admini ovoz berganlar ro'yxatini ko'rishi mumkin.
    kb.row(ib(B(L, "b_who"), f"who:{bid}"))
    if b["finished"]:
        kb.row(ib(B(L, "b_done"), f"done:{bid}"))
    else:
        kb.row(ib(B(L, "b_end"), f"end:{bid}"))
    return kb.as_markup()


async def refresh(bot: Bot, bid: int):
    b = battle(bid)
    if not b or not b["message_id"]:
        return
    for _ in range(2):
        try:
            if b["finished"]:
                await bot.edit_message_text(post_text(b), chat_id=b["chat_id"],
                                            message_id=b["message_id"], reply_markup=keyboard(b))
            else:
                await bot.edit_message_reply_markup(chat_id=b["chat_id"], message_id=b["message_id"],
                                                    reply_markup=keyboard(b))
            return
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(e.retry_after, 30) + 1)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                logging.warning("refresh: %s", e)
            return


def mark(bid: int):
    """Postni qayta chizish uchun navbatga qo'yadi (ketma-ket ko'p ovozda Telegram limitiga tushmaslik uchun)."""
    DIRTY.add(bid)


async def refresher(bot: Bot):
    while True:
        await asyncio.sleep(2)
        if not DIRTY:
            continue
        ids = list(DIRTY)
        DIRTY.clear()
        for bid in ids:
            try:
                await refresh(bot, bid)
            except Exception:
                logging.exception("refresher: %s", bid)
            await asyncio.sleep(0.5)


async def publish_final_result(bot: Bot, bid: int):
    """Natijani kanalga alohida post qilib chiqaradi; qayta chaqirilsa dublikat qilmaydi."""
    b = battle(bid)
    if not b or not b["finished"]:
        return

    # Eski bazalarda bu ustun yangi qo'shilgan bo'lishi mumkin.
    if b["result_message_id"]:
        return

    text = post_text(b)
    try:
        sent = await bot.send_message(
            chat_id=b["chat_id"],
            text=text,
            disable_web_page_preview=True,
        )
        ex("UPDATE battles SET result_message_id=? WHERE id=?", sent.message_id, bid)
        logging.info("Final result published: battle=%s message=%s", bid, sent.message_id)
    except Exception:
        # Asosiy battle va ovozlar o'chmaydi. Keyingi finish urinishida qayta uriniladi.
        logging.exception("Final result could not be published: battle=%s", bid)


# ------------------------------------------------------------ OBUNANI TEKSHIRISH (ovoz ayirish)
def battle_chats(b):
    """Ovoz beruvchi a'zo bo'lishi shart bo'lgan barcha kanallar: asosiy + qo'shimcha + global majburiy."""
    ids = [b["chat_id"]] + [e["chat_id"] for e in extras(b["id"])] + \
          [r["chat_id"] for r in q("SELECT chat_id FROM req_channels")]
    return list(dict.fromkeys(ids))


async def notify_removed(bot: Bot, uid):
    try:
        await bot.send_message(uid, T(uid, "vote_removed"))
    except Exception:
        pass


async def verify_battle(bot: Bot, bid: int, pause: float = 0.0) -> int:
    """Battledagi har bir ovoz beruvchi hali ham obunami — chiqib ketganlarning ovozi olib tashlanadi."""
    b = battle(bid)
    if not b:
        return 0
    chs = battle_chats(b)
    voters = [r["voter_id"] for r in q("SELECT voter_id FROM votes WHERE battle_id=?", bid)]
    sem = asyncio.Semaphore(5)

    async def check(uid):
        async with sem:
            bad = False
            try:
                for ch in chs:
                    if not await is_member(bot, ch, uid, default=True):
                        bad = True
                        break
            except Exception:
                bad = False          # tekshirib bo'lmasa, ovozni saqlab qolamiz
            if pause:
                await asyncio.sleep(pause)
            return uid if bad else None

    res = await asyncio.gather(*[check(v) for v in voters])
    removed = [u for u in res if u]
    for uid in removed:
        if ex("DELETE FROM votes WHERE battle_id=? AND voter_id=?", bid, uid).rowcount:
            await notify_removed(bot, uid)
    if removed:
        mark(bid)
    return len(removed)


async def finish(bot: Bot, bid: int):
    # Faqat status yangilanadi; users/participants/votes/battles o'chirilmaydi.
    if bid in FINISHING:
        return
    FINISHING.add(bid)
    try:
        b = battle(bid)
        if not b or b["finished"]:
            return
        try:
            await verify_battle(bot, bid)        # yakuniy natijadan oldin kanaldan chiqqanlarni ayiramiz
        except Exception:
            logging.exception("verify before finish: %s", bid)
        if ex("UPDATE battles SET finished=1 WHERE id=? AND finished=0", bid).rowcount == 0:
            return
        DIRTY.discard(bid)
        await refresh(bot, bid)  # eski kanal postini ham yakuniy holatga yangilash
        await publish_final_result(bot, bid)  # kanalga alohida natija posti
    finally:
        FINISHING.discard(bid)


async def create_battle(bot: Bot, chat, owner=0, name="", prize="", lang="uz",
                        end_type="", end_ts=0, end_votes=0, ext=()):
    """Battle yaratadi va kanalga post yuboradi. Xato bo'lsa battleni o'chirib, xatoni qaytaradi."""
    ex("""INSERT INTO chats(chat_id,title,username) VALUES(?,?,?)
          ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, username=excluded.username""",
       chat.id, chat.title or "", chat.username or "")
    if owner:
        ex("UPDATE chats SET owner_id=? WHERE chat_id=?", owner, chat.id)
    bid = ex("""INSERT INTO battles(chat_id,name,prize,lang,end_type,end_ts,end_votes)
                VALUES(?,?,?,?,?,?,?)""", chat.id, name, prize, lang, end_type, end_ts, end_votes).lastrowid
    for e in ext:
        ex("INSERT OR REPLACE INTO battle_channels VALUES(?,?,?,?)", bid, e["chat_id"], e["title"], e["link"])
    b = battle(bid)
    try:
        sent = await bot.send_message(chat.id, post_text(b), reply_markup=keyboard(b))
    except Exception:
        ex("DELETE FROM battles WHERE id=?", bid)
        ex("DELETE FROM battle_channels WHERE battle_id=?", bid)
        raise
    ex("UPDATE battles SET message_id=? WHERE id=?", sent.message_id, bid)
    return bid, sent.message_id


@router.channel_post()
async def on_channel_post(m: Message, bot: Bot):
    txt = m.text or m.caption or ""
    if not re.match(r"(?i)^\s*#batl\b", txt):
        return
    try:
        await m.delete()
    except TelegramBadRequest:
        pass
    await create_battle(bot, m.chat)


async def chan_info(bot: Bot, chat_id):
    try:
        title = (await bot.get_chat(chat_id)).title or str(chat_id)
    except Exception:
        title = str(chat_id)
    try:
        link = await chat_link(bot, chat_id)
    except Exception:
        link = None
    return {"title": title, "link": link}


async def missing_for(bot: Bot, b, uid):
    """Foydalanuvchi obuna bo'lmagan kanallar (asosiy + qo'shimcha)."""
    out = []
    if not await is_member(bot, b["chat_id"], uid):
        out.append(await chan_info(bot, b["chat_id"]))
    for e in extras(b["id"]):
        if not await is_member(bot, e["chat_id"], uid):
            out.append({"title": e["title"], "link": e["link"]})
    return out


def sub_kb(b, miss, check_data):
    kb = InlineKeyboardBuilder()
    for i in miss:
        if i["link"]:
            kb.row(ib(f"📢 {i['title']}", url=i["link"]))
    kb.row(ib(B(b, "j_check"), check_data))
    return kb.as_markup()


async def try_join(bot: Bot, user, bid: int):
    b = battle(bid)
    if not b or b["finished"]:
        return B(b or "uz", "j_ended"), None
    miss = await missing_for(bot, b, user.id)
    if miss:
        return B(b, "j_need"), sub_kb(b, miss, f"chk:{bid}")
    already = q("SELECT 1 FROM participants WHERE battle_id=? AND user_id=?", bid, user.id)
    if not already and q("SELECT COUNT(*) n FROM participants WHERE battle_id=?", bid)[0]["n"] >= MAX_PART:
        return B(b, "j_full"), None
    name = f"@{user.username}" if user.username else user.full_name
    ex("INSERT OR REPLACE INTO participants(battle_id,user_id,name) VALUES(?,?,?)", bid, user.id, name)
    mark(bid)
    return B(b, "j_ok"), None


@router.callback_query(F.data.startswith("chk:"))
async def check(c: CallbackQuery, bot: Bot):
    text, kb = await try_join(bot, c.from_user, int(c.data.split(":")[1]))
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await c.answer()


# ------------------------------------------------------------ OVOZ BERISH
async def vote_flow(bot: Bot, user, bid: int, pid: int):
    """Ovoz berishning yagona yo'li. Qaytaradi: (matn, inline klaviatura yoki None).
    Klaviatura bo'lsa — foydalanuvchi hali obuna bo'lmagan kanallar ro'yxati."""
    b = battle(bid)
    if not b or b["finished"]:
        return B(b or "uz", "a_ended"), None
    cand = q("SELECT name FROM participants WHERE battle_id=? AND user_id=?", bid, pid)
    if not cand:
        return B(b, "a_nopart"), None
    if pid == user.id:
        return B(b, "a_self"), None

    prev = q("SELECT participant_id FROM votes WHERE battle_id=? AND voter_id=?", bid, user.id)
    if prev:
        p = q("SELECT name FROM participants WHERE battle_id=? AND user_id=?", bid, prev[0]["participant_id"])
        who = html.escape(p[0]["name"]) if p else "?"
        return B(b, "a_voted_for", n=who), None

    miss = await missing_for(bot, b, user.id)
    if miss:
        return B(b, "j_need"), sub_kb(b, miss, f"votechk:{bid}:{pid}")

    # Atomik yozuv: bir vaqtda ikki marta bosilsa ham faqat bitta ovoz yoziladi.
    cur = ex("INSERT OR IGNORE INTO votes(battle_id,voter_id,voter_name,participant_id) VALUES(?,?,?,?)",
             bid, user.id, user.full_name, pid)
    if cur.rowcount == 0:
        return B(b, "a_voted"), None

    top = standings(bid)
    if b["end_type"] == "votes" and b["end_votes"] and top and top[0]["c"] >= b["end_votes"]:
        await finish(bot, bid)          # kim birinchi yetsa, avtomatik tugaydi
    else:
        mark(bid)
    return B(b, "a_ok_for", n=html.escape(cand[0]["name"])), None


@router.callback_query(F.data.startswith("votechk:"))
async def vote_check(c: CallbackQuery, bot: Bot):
    _, bid, pid = c.data.split(":")
    text, kb = await vote_flow(bot, c.from_user, int(bid), int(pid))
    if kb is not None:
        await c.answer(T(c.from_user.id, "sub_fail"), show_alert=True)
    else:
        await c.answer()
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("v:"))
async def vote(c: CallbackQuery):
    # Eski postlardagi callback tugmalar uchun: foydalanuvchini botdagi ovoz berish sahifasiga yo'naltiradi.
    _, bid, pid = c.data.split(":")
    await c.answer(url=f"https://t.me/{UNAME}?start=v{int(bid)}_{int(pid)}")


@router.callback_query(F.data.startswith("done:"))
async def done(c: CallbackQuery):
    b = battle(int(c.data.split(":")[1]))
    await c.answer(B(b or "uz", "a_ended"), show_alert=True)


@router.callback_query(F.data.startswith("end:"))
async def end(c: CallbackQuery, bot: Bot):
    bid = int(c.data.split(":")[1])
    b = battle(bid)
    if not b:
        return await c.answer()
    if not await is_chan_admin(bot, b["chat_id"], c.from_user.id):
        return await c.answer(B(b, "a_end_admin"), show_alert=True)
    if b["finished"]:
        # Avvalgi urinishda kanalga natija yuborilmay qolgan bo'lsa, qayta urinadi.
        await publish_final_result(bot, bid)
        return await c.answer(B(b, "a_end_done"), show_alert=True)
    await c.answer(B(b, "a_end_ok"))      # avval javob beramiz: tekshiruv uzoq cho'zilishi mumkin
    await finish(bot, bid)


@router.callback_query(F.data.startswith("who:"))
async def who(c: CallbackQuery, bot: Bot):
    bid = int(c.data.split(":")[1])
    b = battle(bid)
    if not b:
        return await c.answer()
    # Faqat shu kanalning egasi yoki amaldagi admini ovozlar ro'yxatini ko'ra oladi.
    if not await can_view_battle_votes(bot, b["chat_id"], c.from_user.id):
        return await c.answer("⛔ Bu ro'yxat faqat battle joylangan kanal egasi yoki admini uchun.", show_alert=True)
    out = []
    for p in standings(bid):
        voters = q("SELECT voter_id, voter_name FROM votes WHERE battle_id=? AND participant_id=?",
                   bid, p["user_id"])
        names = ", ".join(f'<a href="tg://user?id={v["voter_id"]}">{html.escape(v["voter_name"])}</a>'
                          for v in voters) or "—"
        out.append(f"<b>{html.escape(p['name'])}</b> ({p['c']}):\n{names}")
    text = B(b, "who_title") + "\n\n" + ("\n\n".join(out) or B(b, "who_empty"))
    try:
        for i in range(0, len(text), 3800):
            await bot.send_message(c.from_user.id, text[i:i + 3800])
        await c.answer(B(b, "a_who_ok"))
    except Exception:
        await c.answer(B(b, "a_who_fail"), show_alert=True)


@router.chat_member()
async def on_member(u: ChatMemberUpdated, bot: Bot):
    """Kanalni tark etgan ovoz beruvchining ovozi darrov olib tashlanadi (faqat tugamagan battlelarda)."""
    if u.new_chat_member.status not in (S.LEFT, S.KICKED):
        return
    uid = u.new_chat_member.user.id
    is_req = 1 if q("SELECT 1 FROM req_channels WHERE chat_id=?", u.chat.id) else 0
    rows = q("""SELECT v.battle_id FROM votes v JOIN battles b ON b.id=v.battle_id
                WHERE v.voter_id=? AND b.finished=0 AND (?=1 OR b.chat_id=? OR EXISTS(
                  SELECT 1 FROM battle_channels bc WHERE bc.battle_id=b.id AND bc.chat_id=?))""",
             uid, is_req, u.chat.id, u.chat.id)
    removed = False
    for r in rows:
        if ex("DELETE FROM votes WHERE battle_id=? AND voter_id=?", r["battle_id"], uid).rowcount:
            removed = True
            mark(r["battle_id"])
    if removed:
        await notify_removed(bot, uid)


@router.my_chat_member()
async def on_my_member(u: ChatMemberUpdated, bot: Bot):
    st = u.new_chat_member.status
    if u.chat.type == "private":
        ex("UPDATE users SET blocked=? WHERE id=?", 1 if st == S.KICKED else 0, u.from_user.id)
        return
    if u.chat.type == "channel" and st == S.ADMINISTRATOR:
        ex("""INSERT INTO chats(chat_id,title,username,owner_id) VALUES(?,?,?,?)
              ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,
              username=excluded.username, owner_id=excluded.owner_id""",
           u.chat.id, u.chat.title or "", u.chat.username or "", u.from_user.id)
        try:
            await bot.send_message(u.from_user.id, T(u.from_user.id, "added", t=html.escape(u.chat.title or "")))
        except Exception:
            pass


async def sweeper(bot: Bot):
    """Zaxira: Telegram chat_member hodisasini yubormay qolsa ham, har VERIFY_INTERVAL soniyada
    tugamagan battlelardagi ovoz beruvchilar obunasini tekshiradi."""
    while True:
        await asyncio.sleep(VERIFY_INTERVAL)
        try:
            for b in q("SELECT id FROM battles WHERE finished=0"):
                await verify_battle(bot, b["id"], pause=0.15)
                await asyncio.sleep(1)
        except Exception:
            logging.exception("sweeper")


async def ender(bot: Bot):
    """Vaqt bilan tugaydigan battlelarni avtomatik tugatadi."""
    while True:
        await asyncio.sleep(20)
        try:
            for r in q("""SELECT id FROM battles WHERE finished=0 AND end_type='time'
                          AND end_ts>0 AND end_ts<=?""", int(time.time())):
                await finish(bot, r["id"])
        except Exception as e:
            logging.warning("ender: %s", e)


async def keepalive():
    """Render bepul tarifida uxlab qolmasligi uchun o'zini chaqirib turadi."""
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return
    async with aiohttp.ClientSession() as s:
        while True:
            await asyncio.sleep(600)
            try:
                await s.get(url)
            except Exception:
                pass


# ============================================================ /cancel (hamma uchun)
class Sup(StatesGroup):
    msg = State()


class Req(StatesGroup):
    ch = State()


class Bc(StatesGroup):
    msg = State()


class Gift(StatesGroup):
    name = State()
    price = State()
    qty = State()


class AdminUserSearch(StatesGroup):
    query = State()


class Wiz(StatesGroup):
    name = State()
    prize = State()
    end = State()
    end_time = State()
    end_votes = State()
    lang = State()
    extra = State()
    channel = State()


@base.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(T(m.from_user.id, "cancelled"), reply_markup=main_kb(m.from_user.id))


# ============================================================ ADMIN PANEL
def admin_kb():
    kb = InlineKeyboardBuilder()
    kb.row(ib("📊 Statistika", "adm:stats"), ib("🏆 Ovoz battlelar", "adm:battles"))
    kb.row(ib("🔎 Foydalanuvchi qidirish", "adm:usersearch"))
    kb.row(ib("➕ Kanal qo'shish", "adm:chans"), ib("📢 Reklama tarqatish", "adm:bc"))
    kb.row(ib("🛍 Ball do'koni", "adm:shop"))
    return kb.as_markup()


ADMIN_TEXT = ("🛠 <b>Admin panel</b>\n\n"
              "Buyruqlar:\n<code>/ban ID</code> · <code>/unban ID</code> · <code>/ball ID soni</code> · <code>/backup</code>\n"
              "♻️ Bazani tiklash: eski <b>.db</b> zaxira faylini shu chatga yuboring.\n"
              "Murojaatga javob: xabarga <b>reply</b> qiling.")


async def show(c: CallbackQuery, text, kb=None):
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@admin.message(Command("admin"))
@admin.message(F.text == "🛠 Admin panel")
async def admin_panel(m: Message):
    await m.answer(ADMIN_TEXT, reply_markup=admin_kb())


# ---- state handlers (avval!) ----
@admin.message(Req.ch)
async def req_add(m: Message, state: FSMContext, bot: Bot):
    x = (m.text or "").strip()
    if m.forward_origin and getattr(m.forward_origin, "chat", None):
        x = m.forward_origin.chat.id
    else:
        x = re.sub(r"^https?://t\.me/", "", x).lstrip("@")
        x = int(x) if x.lstrip("-").isdigit() else "@" + x
    try:
        chat = await bot.get_chat(x)
        me = await bot.get_chat_member(chat.id, bot.id)
        if me.status != S.ADMINISTRATOR:
            return await m.answer("❌ Bot bu kanalda admin emas. Avval admin qiling, so'ng qayta yuboring.")
        link = f"https://t.me/{chat.username}" if chat.username else \
            (await bot.create_chat_invite_link(chat.id)).invite_link
    except Exception as e:
        return await m.answer(f"❌ Kanal topilmadi yoki bot admin emas.\n<code>{html.escape(str(e))}</code>")
    ex("INSERT OR REPLACE INTO req_channels VALUES(?,?,?)", chat.id, chat.title, link)
    await state.clear()
    await m.answer(f"✅ «{html.escape(chat.title)}» majburiy obunaga qo'shildi.", reply_markup=main_kb(m.from_user.id))
    text, kb = chans_view()
    await m.answer(text, reply_markup=kb)


@admin.message(Bc.msg)
async def bc_run(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    t = asyncio.create_task(broadcast(bot, m))
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)


@admin.message(Gift.name)
async def gift_name(m: Message, state: FSMContext):
    await state.update_data(name=(m.text or "").strip()[:60])
    await state.set_state(Gift.price)
    await m.answer("💰 Necha ball? (masalan: 200)")


@admin.message(Gift.price)
async def gift_price(m: Message, state: FSMContext):
    n = re.search(r"\d+", m.text or "")
    if not n:
        return await m.answer("Raqam yozing, masalan: 200")
    await state.update_data(price=int(n.group()))
    await state.set_state(Gift.qty)
    await m.answer("📦 Nechta bor? (masalan: 5)")


@admin.message(Gift.qty)
async def gift_qty(m: Message, state: FSMContext):
    n = re.search(r"\d+", m.text or "")
    if not n:
        return await m.answer("Raqam yozing, masalan: 5")
    d = await state.get_data()
    await state.clear()
    ex("INSERT INTO gifts(name,price,qty) VALUES(?,?,?)", d["name"], d["price"], int(n.group()))
    await m.answer(f"✅ Qo'shildi: 🎁 {html.escape(d['name'])} — {d['price']} ball ({n.group()} ta)\n"
                   "Endi barcha foydalanuvchilar do'konda ko'radi.")


@admin.message(AdminUserSearch.query)
async def admin_user_search(m: Message, state: FSMContext):
    raw = (m.text or "").strip()
    if raw.startswith("/cancel"):
        await state.clear()
        return await m.answer("❌ Qidiruv bekor qilindi.", reply_markup=main_kb(m.from_user.id))
    query = raw.lstrip("@")
    if not query:
        return await m.answer("Username yoki ID yuboring.")
    if query.isdigit():
        rows = q("SELECT * FROM users WHERE id=?", int(query))
    else:
        rows = q("SELECT * FROM users WHERE lower(username)=lower(?) ORDER BY id DESC LIMIT 2", query)
    if not rows:
        return await m.answer("❌ Foydalanuvchi topilmadi. ID yoki username ni tekshirib qayta yuboring; /cancel — bekor qilish.")
    if len(rows) > 1:
        return await m.answer("Bir nechta mos yozuv chiqdi. Aniq Telegram ID orqali qidiring.")
    u = rows[0]
    uid = int(u["id"])
    referrals = q("SELECT COUNT(*) n FROM users WHERE ref_by=?", uid)[0]["n"]
    rewarded_refs = q("SELECT COUNT(*) n FROM users WHERE ref_by=? AND rewarded=1", uid)[0]["n"]
    joined_battles = q("SELECT COUNT(*) n FROM participants WHERE user_id=?", uid)[0]["n"]
    votes_cast = q("SELECT COUNT(*) n FROM votes WHERE voter_id=?", uid)[0]["n"]
    votes_received = q("SELECT COUNT(*) n FROM votes WHERE participant_id=?", uid)[0]["n"]
    created_battles = q("SELECT COUNT(*) n FROM battles b JOIN chats c ON c.chat_id=b.chat_id WHERE c.owner_id=?", uid)[0]["n"]
    purchases = q("SELECT COUNT(*) n FROM orders WHERE user_id=?", uid)[0]["n"]
    display_name = html.escape(u["name"] or "—")
    username = ("@" + html.escape(u["username"])) if u["username"] else "yo'q"
    joined = html.escape(str(u["joined"] or "Ma'lumot saqlanmagan"))
    ref_by = str(u["ref_by"] or 0)
    ref_link = f'<a href="tg://user?id={ref_by}">{ref_by}</a>' if ref_by else "Yo'q"
    ban_label = "Ha" if u["banned"] else "Yo'q"
    blocked_label = "Ha" if u["blocked"] else "Yo'q"
    result = (
        "🔎 <b>Foydalanuvchi ma'lumotlari</b>\n\n"
        f"👤 Ism: <b>{display_name}</b>\n"
        f"🔗 Username: <b>{username}</b>\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"📅 Qo'shilgan sana: <b>{joined}</b> (bazada vaqt emas, sana saqlangan)\n"
        f"💰 Ball: <b>{u['balls']}</b>\n"
        f"🌐 Til: <b>{html.escape(str(u['lang'] or 'uz'))}</b>\n"
        f"🎁 Bonus oxirgi sana: <b>{html.escape(str(u['bonus_date'] or 'Olmagan'))}</b>\n"
        f"👥 Taklif qilgan: {ref_link}\n"
        f"👥 Takliflari: <b>{referrals}</b> (bonus olgan: {rewarded_refs})\n"
        f"🥊 Qatnashgan battle: <b>{joined_battles}</b>\n"
        f"🏆 O'zi yaratgan battle: <b>{created_battles}</b>\n"
        f"🗳 Berilgan ovoz: <b>{votes_cast}</b>\n"
        f"📥 Olgan ovozlari: <b>{votes_received}</b>\n"
        f"🛍 Xaridlari: <b>{purchases}</b>\n"
        f"🚫 Ban: <b>{ban_label}</b>\n"
        f"⛔ Botni bloklagan: <b>{blocked_label}</b>"
    )
    await state.clear()
    await m.answer(result, reply_markup=admin_kb())


# ---- buyruqlar ----
@admin.message(Command("ban", "unban"))
async def ban(m: Message, command: CommandObject):
    if not (command.args or "").strip().isdigit():
        return await m.answer("Foydalanish: /ban ID")
    ex("UPDATE users SET banned=? WHERE id=?", 1 if command.command == "ban" else 0, int(command.args))
    await m.answer("✅ Bajarildi.")


@admin.message(Command("ball"))
async def give_ball(m: Message, command: CommandObject):
    a = (command.args or "").split()
    if len(a) != 2 or not re.fullmatch(r"\d+", a[0]) or not re.fullmatch(r"-?\d+", a[1]):
        return await m.answer("Foydalanish: /ball ID soni")
    ex("UPDATE users SET balls=MAX(0,balls+?) WHERE id=?", int(a[1]), int(a[0]))
    await m.answer("✅ Bajarildi.")


# ---- inline panel ----
def chans_view():
    rows = q("SELECT * FROM req_channels")
    kb = InlineKeyboardBuilder()
    text = "➕ <b>Majburiy obuna kanallari</b>\n\n"
    text += "\n".join(f"• {html.escape(r['title'])}" for r in rows) or "Hozircha yo'q."
    for r in rows:
        kb.row(ib(f"🗑 {r['title'][:30]}", f"adm:cdel:{r['chat_id']}"))
    kb.row(ib("➕ Kanal qo'shish", "adm:cadd"))
    kb.row(ib("⬅️ Orqaga", "adm:home"))
    return text, kb.as_markup()


def shop_admin_view():
    rows = q("SELECT * FROM gifts ORDER BY id")
    kb = InlineKeyboardBuilder()
    text = "🛍 <b>Ball do'koni</b>\n\n"
    text += "\n".join(f"🎁 {html.escape(g['name'])} — {g['price']} ball ({g['qty']} ta)" for g in rows) \
        or "Hozircha sovg'a yo'q."
    for g in rows:
        kb.row(ib(f"🗑 {g['name'][:30]}", f"adm:gdel:{g['id']}"))
    kb.row(ib("➕ Gift qo'shish", "adm:gadd"))
    kb.row(ib("⬅️ Orqaga", "adm:home"))
    return text, kb.as_markup()


@admin.callback_query(F.data.startswith("adm:"))
async def adm_cb(c: CallbackQuery, state: FSMContext):
    act = c.data[4:]
    await c.answer()
    back = InlineKeyboardMarkup(inline_keyboard=[[ib("⬅️ Orqaga", "adm:home")]])
    if act == "home":
        await state.clear()
        await show(c, ADMIN_TEXT, admin_kb())
    elif act == "stats":
        def n(sql, *a):
            return q(sql, *a)[0]["n"]
        await show(c, (
            "📊 <b>Statistika</b>\n\n"
            f"👥 Jami foydalanuvchi: <b>{n('SELECT COUNT(*) n FROM users')}</b>\n"
            f"🆕 Bugun qo'shilgan: <b>{n('SELECT COUNT(*) n FROM users WHERE joined=?', today())}</b>\n"
            f"🚫 Banlangan: <b>{n('SELECT COUNT(*) n FROM users WHERE banned=1')}</b>\n"
            f"⛔️ Botni bloklaganlar: <b>{n('SELECT COUNT(*) n FROM users WHERE blocked=1')}</b>"), back)
    elif act == "usersearch":
        await state.set_state(AdminUserSearch.query)
        await c.message.answer("🔎 Foydalanuvchi username (@username) yoki Telegram ID sini yuboring.\nBekor qilish: /cancel")
    elif act == "battles":
        # Barcha battlelar: hozir davom etayotganlari ham, tugaganlari ham hisoblanadi.
        rows = q("""SELECT b.chat_id, COUNT(*) bn,
                    SUM(CASE WHEN b.finished=0 THEN 1 ELSE 0 END) active_bn,
                    SUM(CASE WHEN b.finished=1 THEN 1 ELSE 0 END) finished_bn,
                    (SELECT COUNT(*) FROM votes v JOIN battles b2 ON b2.id=v.battle_id
                     WHERE b2.chat_id=b.chat_id) vn
                    FROM battles b
                    GROUP BY b.chat_id ORDER BY vn DESC, bn DESC LIMIT 3""")
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, r in enumerate(rows):
            ch = q("SELECT title, username FROM chats WHERE chat_id=?", r["chat_id"])
            if ch and ch[0]["username"]:
                name = "@" + ch[0]["username"]
            elif ch and ch[0]["title"]:
                name = html.escape(ch[0]["title"])
            else:
                name = str(r["chat_id"])
            lines.append(f"{medals[i]} <b>Kanal:</b> {name}\n"
                         f"   🥊 Jami battle: <b>{r['bn']}</b> ta\n"
                         f"   🟢 Davom etmoqda: <b>{r['active_bn']}</b> ta\n"
                         f"   🏁 Tugagan: <b>{r['finished_bn']}</b> ta\n"
                         f"   🗳 Ovozlar: <b>{r['vn']}</b> ta")
        tb = q("SELECT COUNT(*) n FROM battles")[0]["n"]
        active_tb = q("SELECT COUNT(*) n FROM battles WHERE finished=0")[0]["n"]
        finished_tb = q("SELECT COUNT(*) n FROM battles WHERE finished=1")[0]["n"]
        tv = q("SELECT COUNT(*) n FROM votes")[0]["n"]
        await show(c, "🏆 <b>Ovoz battlelar</b>\n\n"
                      f"🥊 Jami ovoz battle: <b>{tb}</b> ta\n"
                      f"🟢 Hozir bo'layotgan: <b>{active_tb}</b> ta\n"
                      f"🏁 Tugagan: <b>{finished_tb}</b> ta\n"
                      f"🗳 Jami saqlangan ovoz: <b>{tv}</b> ta\n\n"
                      "🔝 <b>Top 3 kanal (barcha battlelar):</b>\n\n" +
                   ("\n\n".join(lines) or "Hali ovoz battle yo'q."), back)
    elif act == "chans":
        text, kb = chans_view()
        await show(c, text, kb)
    elif act == "cadd":
        await state.set_state(Req.ch)
        await c.message.answer("📢 Kanal <b>@username</b> yoki ID sini yuboring (yoki kanaldan post forward qiling).\n"
                               "Bot o'sha kanalda <b>admin</b> bo'lishi shart. Bekor qilish: /cancel")
    elif act.startswith("cdel:"):
        ex("DELETE FROM req_channels WHERE chat_id=?", int(act[5:]))
        text, kb = chans_view()
        await show(c, text, kb)
    elif act == "bc":
        await state.set_state(Bc.msg)
        await c.message.answer("📢 Yuboriladigan xabarni yuboring (matn, rasm, video...). "
                               "Hamma foydalanuvchiga boradi.\nBekor qilish: /cancel")
    elif act == "shop":
        text, kb = shop_admin_view()
        await show(c, text, kb)
    elif act == "gadd":
        await state.set_state(Gift.name)
        await c.message.answer("🎁 Gift nomi? (masalan: Gift)\nBekor qilish: /cancel")
    elif act.startswith("gdel:"):
        ex("DELETE FROM gifts WHERE id=?", int(act[5:]))
        text, kb = shop_admin_view()
        await show(c, text, kb)


async def broadcast(bot: Bot, m: Message):
    ids = [r["id"] for r in q("SELECT id FROM users WHERE banned=0")]
    ok = fail = 0
    status = await m.answer(f"📤 Yuborilmoqda... 0/{len(ids)}")
    for i, uid in enumerate(ids, 1):
        try:
            await bot.copy_message(uid, m.chat.id, m.message_id)
            ok += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await bot.copy_message(uid, m.chat.id, m.message_id)
                ok += 1
            except Exception:
                fail += 1
        except TelegramForbiddenError:
            ex("UPDATE users SET blocked=1 WHERE id=?", uid)
            fail += 1
        except Exception:
            fail += 1
        if i % 50 == 0:
            try:
                await status.edit_text(f"📤 Yuborilmoqda... {i}/{len(ids)}")
            except TelegramBadRequest:
                pass
        await asyncio.sleep(0.05)
    await status.edit_text(f"✅ <b>Reklama tugadi</b>\n\n👥 Jami: {len(ids)}\n"
                           f"✅ Yuborildi: <b>{ok}</b>\n❌ Yuborilmadi: <b>{fail}</b>")


# ---- BAZANI TIKLASH ----
def merge_old_db(path: str) -> dict:
    """Eski SQLite zaxirasini joriy bazaga QO'SHADI. Hech narsa o'chirilmaydi, mavjud yozuvlar ustiga yozilmaydi.
    Foydalanuvchilar, majburiy kanallar, kanallar, sovg'alar, buyurtmalar va (ID si band bo'lmagan)
    battlelar ishtirokchilari/ovozlari bilan qaytariladi."""
    chk = sqlite3.connect(path)
    try:
        ok = chk.execute("PRAGMA quick_check").fetchone()[0]
        names = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        chk.close()
    if ok != "ok" or "users" not in names:
        raise ValueError("Bu bot zaxira bazasi emas yoki buzilgan.")

    stats = {"users_added": 0, "battles_added": 0}
    db.execute("ATTACH DATABASE ? AS old", (path,))
    try:
        def common(t):
            old_cols = [r[1] for r in db.execute(f"PRAGMA old.table_info({t})")]
            return [r[1] for r in db.execute(f"PRAGMA main.table_info({t})") if r[1] in old_cols]

        db.execute("DROP TABLE IF EXISTS temp.new_bids")
        if "battles" in names:
            db.execute("CREATE TEMP TABLE new_bids AS SELECT id FROM old.battles "
                       "WHERE id NOT IN (SELECT id FROM main.battles)")

        for t in ("users", "req_channels", "chats", "gifts", "orders", "support"):
            if t not in names:
                continue
            cs = common(t)
            if not cs:
                continue
            cl = ",".join(cs)
            cur = db.execute(f"INSERT OR IGNORE INTO main.{t}({cl}) SELECT {cl} FROM old.{t}")
            if t == "users":
                stats["users_added"] = cur.rowcount
                if "balls" in cs:
                    # ikkala bazada ham bor foydalanuvchida ko'p ball saqlanadi
                    db.execute("UPDATE main.users SET balls=MAX(balls, COALESCE("
                               "(SELECT o.balls FROM old.users o WHERE o.id=main.users.id),0)) "
                               "WHERE id IN (SELECT id FROM old.users)")

        if "battles" in names:
            for t, key in (("battles", "id"), ("participants", "battle_id"),
                           ("votes", "battle_id"), ("battle_channels", "battle_id")):
                if t not in names:
                    continue
                cs = common(t)
                if not cs:
                    continue
                cl = ",".join(cs)
                cur = db.execute(f"INSERT OR IGNORE INTO main.{t}({cl}) SELECT {cl} FROM old.{t} "
                                 f"WHERE {key} IN (SELECT id FROM temp.new_bids)")
                if t == "battles":
                    stats["battles_added"] = cur.rowcount
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        try:
            db.execute("DROP TABLE IF EXISTS temp.new_bids")
            db.commit()
            db.execute("DETACH DATABASE old")
        except Exception:
            logging.exception("detach old db")
    return stats


@admin.message(Command("backup"))
async def cmd_backup(m: Message):
    path = await asyncio.to_thread(backup_database, "manual")
    if not path:
        return await m.answer("❌ Zaxira yaratib bo'lmadi.")
    await m.answer_document(FSInputFile(path), caption="💾 Baza zaxirasi.\n"
                            "Tiklash uchun shu faylni menga qayta yuboring.")


@router.message(F.document)
async def restore_db(m: Message, bot: Bot):
    if not m.from_user or m.from_user.id != ADMIN_ID:
        return await m.answer("⛔️ Baza tiklash faqat bot adminiga ruxsat etilgan.")
    d = m.document
    name = (d.file_name or "").lower()
    logging.info("Admin restore file received: %r, size=%s", name, d.file_size)
    if not name.endswith((".db", ".sqlite", ".sqlite3", ".bak", ".backup")):
        return await m.answer("❌ Baza fayli bo‘lishi kerak (.db, .sqlite, .sqlite3, .bak yoki .backup).")
    if d.file_size and d.file_size > 20 * 1024 * 1024:
        return await m.answer("❌ Fayl 20 MB dan katta — Telegram bot uni yuklab ololmaydi.")
    status = await m.answer("⏳ Baza tekshirilmoqda...")
    path = os.path.join(tempfile.gettempdir(), f"restore_{m.chat.id}_{m.message_id}.db")
    try:
        await bot.download(d, destination=path)
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            raise ValueError("Fayl yuklab olinmadi yoki bo‘sh.")
        backup_database("before_restore")          # joriy bazaning nusxasi
        s = merge_old_db(path)
    except Exception as e:
        logging.exception("restore failed")
        return await status.edit_text(f"❌ Tiklab bo'lmadi.\n<code>{html.escape(str(e))[:300]}</code>")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    total = q("SELECT COUNT(*) n FROM users")[0]["n"]
    for r in q("SELECT id FROM battles WHERE finished=0"):
        mark(r["id"])
    await status.edit_text(
        "✅ <b>Baza tiklandi!</b>\n\n"
        f"👥 Qo'shilgan foydalanuvchilar: <b>{s['users_added']}</b>\n"
        f"👥 Jami foydalanuvchilar: <b>{total}</b>\n"
        f"🥊 Qaytarilgan battlelar: <b>{s['battles_added']}</b>")


# murojaatga admin javobi (eng oxirida)
@admin.message(F.reply_to_message)
async def admin_reply(m: Message, bot: Bot):
    r = q("SELECT user_id FROM support WHERE msg_id=?", m.reply_to_message.message_id)
    if not r:
        return
    try:
        await bot.copy_message(r[0]["user_id"], m.chat.id, m.message_id)
        await m.answer("✅ Javob yuborildi.")
    except Exception:
        await m.answer("❌ Yuborib bo'lmadi (foydalanuvchi botni bloklagan bo'lishi mumkin).")


# ============================================================ FOYDALANUVCHI
@router.message(Sup.msg)
async def sup_msg(m: Message, state: FSMContext, bot: Bot):
    uid = m.from_user.id
    await state.clear()
    if m.text in ALL("b_cancel"):
        return await m.answer(T(uid, "cancelled"), reply_markup=main_kb(uid))
    head = await bot.send_message(
        ADMIN_ID, f"✉️ <b>Yangi murojaat</b>\n👤 {mention(uid, m.from_user.full_name, m.from_user.username or '')}\n"
                  f"🆔 <code>{uid}</code>\n\n↩️ Javob berish uchun shu xabarga <b>reply</b> qiling.")
    cp = await bot.copy_message(ADMIN_ID, m.chat.id, m.message_id)
    for mid in (head.message_id, cp.message_id):
        ex("INSERT OR REPLACE INTO support VALUES(?,?)", mid, uid)
    await m.answer(T(uid, "support_sent"), reply_markup=main_kb(uid))


@router.message(CommandStart())
async def start(m: Message, command: CommandObject, bot: Bot, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    arg = command.args or ""
    if re.fullmatch(r"b\d+", arg):
        text, kb = await try_join(bot, m.from_user, int(arg[1:]))
        return await m.answer(text, reply_markup=kb)

    # Kanal postidagi ishtirokchi tugmasi shu deep-link orqali botga olib keladi:
    # /start v<battle>_<ishtirokchi>. Majburiy kanallarga obuna bo'lgach ovoz yoziladi
    # va "Siz @username ga ovoz berdingiz" deb javob beriladi.
    vm = re.fullmatch(r"v(\d+)_(\d+)", arg)
    if vm:
        text, kb = await vote_flow(bot, m.from_user, int(vm.group(1)), int(vm.group(2)))
        return await m.answer(text, reply_markup=kb or main_kb(uid))

    await m.answer(T(uid, "welcome"), reply_markup=main_kb(uid))


@router.callback_query(F.data == "subchk")
async def subchk(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if await missing_channels(bot, uid):
        return await c.answer(T(uid, "sub_fail"), show_alert=True)
    await maybe_reward(bot, uid)
    try:
        await c.message.delete()
    except TelegramBadRequest:
        pass
    await c.message.answer(T(uid, "sub_ok"), reply_markup=main_kb(uid))
    bid = PENDING.pop(uid, None)
    if bid:
        text, kb = await try_join(bot, c.from_user, bid)
        await c.message.answer(text, reply_markup=kb)
    pv = PENDING_VOTE.pop(uid, None)
    if pv:
        text, kb = await vote_flow(bot, c.from_user, pv[0], pv[1])
        await c.message.answer(text, reply_markup=kb)
    await c.answer()


# ---------------------------------------------------------------- BATTLE YARATISH (wizard)
WZ = {
    "uz": {
        "name": "🏆 <b>Battle yaratish</b>\n\n📝 Battle nomini kiriting\n\nMisol:\n• Yozgi batl 🔥",
        "prize": ("🎁 Sovrin matnini kiriting\n\nMisol:\n• 🥇 Top 1 ga gift\n\n"
                  "Agar sovrin bo'lmasa \"-\" deb yuboring."),
        "end": "🏁 Batl qanday tugasin?",
        "b_time": "⏱ Vaqt bilan", "b_votes": "🎯 Ovoz soni bilan",
        "time": ("⏱ Batl qachon tugasin? (Toshkent vaqti)\n\nMisol:\n"
                 "• <code>20:30</code> — bugun (o'tib ketgan bo'lsa ertaga)\n"
                 "• <code>25.11 20:30</code>\n• <code>25.11.2026 20:30</code>"),
        "time_bad": "❌ Vaqt noto'g'ri yoki o'tib ketgan. Masalan: <code>25.11 20:30</code>",
        "votes": ("🎯 Necha ovozga yetganda batl tugasin?\n\nKim birinchi shuncha ovoz yig'sa, "
                  "batl avtomatik tugaydi.\nMisol: <code>5</code>"),
        "votes_bad": "❌ Butun son yozing (1 dan katta yoki teng). Masalan: <code>5</code>",
        "lang": "🌐 Kanaldagi batl posti qaysi tilda bo'lsin?\n\nTugmalar ham shu tilda chiqadi.",
        "extra": ("📢 Ovoz berish va qatnashish uchun obuna bo'lish kerak bo'lgan majburiy kanallarni qo'shing.\n"
                  "Batl o'tkaziladigan kanalga obuna bo'lish majburiy va sukut bo'yicha yoqilgan.\n\n"
                  "Kanal qo'shish uchun:\n"
                  "1. Botni (@{u}) kanalingizga administrator sifatida qo'shing (bot obunani tekshirishi uchun shart).\n"
                  "2. Botga kanalni @kanalnomi ko'rinishida yuboring (yoki kanaldan xabarni forward qiling).\n\n"
                  "Qo'shimcha kanal kerak bo'lmasa, quyidagi tugmani bosing 👇"),
        "skip": "➡️ Qo'shimcha kanalsiz davom etish", "cont": "➡️ Davom etish",
        "extra_ok": "✅ «{t}» qo'shildi.\n\nYana kanal yuboring yoki davom eting 👇",
        "extra_dup": "ℹ️ Bu kanal allaqachon qo'shilgan.",
        "extra_max": "❌ Ko'pi bilan 5 ta qo'shimcha kanal qo'shish mumkin.",
        "not_admin": "❌ Bot «{t}» kanalida admin emas. Botni administrator qiling va kanalni qayta yuboring.",
        "bad_chan": "❌ Kanal topilmadi. @kanalnomi ko'rinishida yuboring yoki kanaldan xabar forward qiling.",
        "channel": ("📢 Kanal username kiriting:\n\nMisol: <code>@mystarchannel</code>\n\n"
                    "Bot shu kanalda admin bo'lishi kerak, aks holda batl yuborilmaydi."),
        "not_owner": "❌ Siz bu kanalning admini emassiz.",
        "send_fail": "❌ Batlni yuborib bo'lmadi. Botga kanalda post yozish huquqini bering.\n<code>{e}</code>",
        "done": "✅ <b>Battle yuborildi!</b>\n\n📢 Kanal: {t}\n🔗 {link}",
    },
    "ru": {
        "name": "🏆 <b>Создать батл</b>\n\n📝 Введите название батла\n\nПример:\n• Летний батл 🔥",
        "prize": ("🎁 Введите текст приза\n\nПример:\n• 🥇 Подарок за 1 место\n\n"
                  "Если приза нет, отправьте \"-\"."),
        "end": "🏁 Как завершится батл?",
        "b_time": "⏱ По времени", "b_votes": "🎯 По числу голосов",
        "time": ("⏱ Когда завершить батл? (время Ташкента)\n\nПример:\n"
                 "• <code>20:30</code> — сегодня (если прошло, то завтра)\n"
                 "• <code>25.11 20:30</code>\n• <code>25.11.2026 20:30</code>"),
        "time_bad": "❌ Неверное время или оно уже прошло. Например: <code>25.11 20:30</code>",
        "votes": ("🎯 При скольких голосах завершить батл?\n\nКто первым наберёт столько голосов, "
                  "тот победит, батл завершится автоматически.\nПример: <code>5</code>"),
        "votes_bad": "❌ Введите целое число (от 1). Например: <code>5</code>",
        "lang": "🌐 На каком языке сделать пост батла в канале?\n\nКнопки тоже будут на этом языке.",
        "extra": ("📢 Добавьте обязательные каналы, на которые нужно подписаться, чтобы голосовать и участвовать.\n"
                  "Подписка на канал, где проходит батл, обязательна и включена по умолчанию.\n\n"
                  "Чтобы добавить канал:\n"
                  "1. Добавьте бота (@{u}) в канал как администратора (нужно для проверки подписки).\n"
                  "2. Отправьте боту канал в виде @название (или перешлите сообщение из канала).\n\n"
                  "Если дополнительные каналы не нужны, нажмите кнопку ниже 👇"),
        "skip": "➡️ Продолжить без доп. каналов", "cont": "➡️ Продолжить",
        "extra_ok": "✅ «{t}» добавлен.\n\nОтправьте ещё канал или продолжайте 👇",
        "extra_dup": "ℹ️ Этот канал уже добавлен.",
        "extra_max": "❌ Можно добавить не более 5 дополнительных каналов.",
        "not_admin": "❌ Бот не админ в канале «{t}». Сделайте бота администратором и отправьте канал снова.",
        "bad_chan": "❌ Канал не найден. Отправьте @название или перешлите сообщение из канала.",
        "channel": ("📢 Введите username канала:\n\nПример: <code>@mystarchannel</code>\n\n"
                    "Бот должен быть админом этого канала, иначе батл не отправится."),
        "not_owner": "❌ Вы не админ этого канала.",
        "send_fail": "❌ Не удалось отправить батл. Дайте боту право публиковать в канале.\n<code>{e}</code>",
        "done": "✅ <b>Батл отправлен!</b>\n\n📢 Канал: {t}\n🔗 {link}",
    },
}


def W(uid, key, **kw):
    s = WZ[lang(uid)][key]
    return s.format(**kw) if kw else s


def parse_when(s: str):
    """'20:30' | '25.11 20:30' | '25.11.2026 20:30' (Toshkent vaqti) -> timestamp yoki None."""
    m = re.fullmatch(r"(?:(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+)?(\d{1,2}):(\d{2})", s.strip())
    if not m:
        return None
    d, mo, y, h, mi = m.groups()
    now = datetime.now(TZ)
    try:
        if d:
            dt = datetime(int(y) if y else now.year, int(mo), int(d), int(h), int(mi), tzinfo=TZ)
            if not y and dt <= now:
                dt = dt.replace(year=now.year + 1)
        else:
            dt = now.replace(hour=int(h), minute=int(mi), second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
    except ValueError:
        return None
    return int(dt.timestamp()) if dt > now else None


async def resolve_chat(bot: Bot, m: Message):
    x = (m.text or "").strip()
    if m.forward_origin and getattr(m.forward_origin, "chat", None):
        x = m.forward_origin.chat.id
    else:
        x = re.sub(r"^https?://t\.me/", "", x).lstrip("@").split("/")[0]
        if not x or re.search(r"\s", x):
            return None
        x = int(x) if x.lstrip("-").isdigit() else "@" + x
    try:
        return await bot.get_chat(x)
    except Exception:
        return None


async def bot_is_admin(bot: Bot, chat_id) -> bool:
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
    except Exception:
        return False
    return me.status == S.ADMINISTRATOR


async def wiz_cancel(m: Message, state: FSMContext) -> bool:
    if m.text in ALL("b_cancel"):
        await state.clear()
        await m.answer(T(m.from_user.id, "cancelled"), reply_markup=main_kb(m.from_user.id))
        return True
    return False


@router.message(F.text.in_(ALL("b_battle")))
async def b_battle(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Wiz.name)
    await m.answer(W(m.from_user.id, "name"), reply_markup=cancel_kb(m.from_user.id))


@router.message(Wiz.name)
async def wz_name(m: Message, state: FSMContext):
    uid = m.from_user.id
    if await wiz_cancel(m, state):
        return
    if not m.text:
        return await m.answer(W(uid, "name"))
    await state.update_data(name=m.text.strip()[:80])
    await state.set_state(Wiz.prize)
    await m.answer(W(uid, "prize"))


@router.message(Wiz.prize)
async def wz_prize(m: Message, state: FSMContext):
    uid = m.from_user.id
    if await wiz_cancel(m, state):
        return
    if not m.text:
        return await m.answer(W(uid, "prize"))
    p = m.text.strip()
    await state.update_data(prize="" if p == "-" else p[:200])
    await state.set_state(Wiz.end)
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib(W(uid, "b_time"), "wz:end:time")],
                                               [ib(W(uid, "b_votes"), "wz:end:votes")]])
    await m.answer(W(uid, "end"), reply_markup=kb)


@router.callback_query(Wiz.end, F.data.startswith("wz:end:"))
async def wz_end(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    kind = c.data.split(":")[2]
    await c.answer()
    await state.update_data(end_type=kind)
    await state.set_state(Wiz.end_time if kind == "time" else Wiz.end_votes)
    await c.message.answer(W(uid, "time" if kind == "time" else "votes"))


async def ask_lang(msg: Message, uid, state: FSMContext):
    await state.set_state(Wiz.lang)
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib("🇺🇿 O'zbekcha", "wz:lang:uz"),
                                               ib("🇷🇺 Русский", "wz:lang:ru"),
                                               ib("🇬🇧 English", "wz:lang:en")]])
    await msg.answer(W(uid, "lang"), reply_markup=kb)


@router.message(Wiz.end_time)
async def wz_time(m: Message, state: FSMContext):
    uid = m.from_user.id
    if await wiz_cancel(m, state):
        return
    ts = parse_when(m.text or "")
    if not ts:
        return await m.answer(W(uid, "time_bad"))
    await state.update_data(end_ts=ts)
    await ask_lang(m, uid, state)


@router.message(Wiz.end_votes)
async def wz_votes(m: Message, state: FSMContext):
    uid = m.from_user.id
    if await wiz_cancel(m, state):
        return
    t = (m.text or "").strip()
    if not t.isdigit() or not (1 <= int(t) <= 1000000):
        return await m.answer(W(uid, "votes_bad"))
    await state.update_data(end_votes=int(t))
    await ask_lang(m, uid, state)


@router.callback_query(Wiz.lang, F.data.startswith("wz:lang:"))
async def wz_lang(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    await c.answer()
    await state.update_data(lang=c.data.split(":")[2], extras=[])
    await state.set_state(Wiz.extra)
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib(W(uid, "skip"), "wz:skip")]])
    await c.message.answer(W(uid, "extra", u=UNAME), reply_markup=kb)


@router.message(Wiz.extra)
async def wz_extra(m: Message, state: FSMContext, bot: Bot):
    uid = m.from_user.id
    if await wiz_cancel(m, state):
        return
    chat = await resolve_chat(bot, m)
    if not chat or chat.type not in ("channel", "supergroup"):
        return await m.answer(W(uid, "bad_chan"))
    if not await bot_is_admin(bot, chat.id):
        return await m.answer(W(uid, "not_admin", t=html.escape(chat.title or "")))
    d = await state.get_data()
    lst = d.get("extras", [])
    if any(e["chat_id"] == chat.id for e in lst):
        return await m.answer(W(uid, "extra_dup"))
    if len(lst) >= 5:
        return await m.answer(W(uid, "extra_max"))
    try:
        link = await chat_link(bot, chat.id)
    except Exception:
        return await m.answer(W(uid, "not_admin", t=html.escape(chat.title or "")))
    lst.append({"chat_id": chat.id, "title": chat.title or str(chat.id), "link": link})
    await state.update_data(extras=lst)
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib(W(uid, "cont"), "wz:skip")]])
    await m.answer(W(uid, "extra_ok", t=html.escape(chat.title or "")), reply_markup=kb)


@router.callback_query(Wiz.extra, F.data == "wz:skip")
async def wz_skip(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    await c.answer()
    await state.set_state(Wiz.channel)
    url = (f"https://t.me/{UNAME}?startchannel&admin=post_messages+edit_messages"
           "+delete_messages+invite_users")
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib(T(uid, "add_ch"), url=url)]])
    await c.message.answer(W(uid, "channel"), reply_markup=kb)


@router.message(Wiz.channel)
async def wz_channel(m: Message, state: FSMContext, bot: Bot):
    uid = m.from_user.id
    if await wiz_cancel(m, state):
        return
    chat = await resolve_chat(bot, m)
    if not chat or chat.type != "channel":
        return await m.answer(W(uid, "bad_chan"))
    if not await bot_is_admin(bot, chat.id):
        return await m.answer(W(uid, "not_admin", t=html.escape(chat.title or "")))
    if not await is_chan_admin(bot, chat.id, uid):
        return await m.answer(W(uid, "not_owner"))
    d = await state.get_data()
    try:
        _, mid = await create_battle(
            bot, chat, owner=uid, name=d.get("name", ""), prize=d.get("prize", ""),
            lang=d.get("lang", "uz"), end_type=d.get("end_type", ""), end_ts=d.get("end_ts", 0),
            end_votes=d.get("end_votes", 0), ext=d.get("extras", []))
    except Exception as e:
        return await m.answer(W(uid, "send_fail", e=html.escape(str(e))[:200]))
    await state.clear()
    await m.answer(W(uid, "done", t=html.escape(chat.title or ""),
                     link=msg_link(chat.id, chat.username, mid)), reply_markup=main_kb(uid))


@router.message(F.text.in_(ALL("b_my")))
async def b_my(m: Message):
    uid = m.from_user.id
    rows = q("""SELECT b.id,b.chat_id,b.message_id,b.finished,b.name,c.title,c.username,
                (SELECT COUNT(*) FROM participants p WHERE p.battle_id=b.id) pn,
                (SELECT COUNT(*) FROM votes v WHERE v.battle_id=b.id) vn
                FROM battles b JOIN chats c ON c.chat_id=b.chat_id
                WHERE (c.owner_id=? OR ?=1) ORDER BY b.id DESC LIMIT 10""",
            uid, 1 if uid == ADMIN_ID else 0)
    if not rows:
        return await m.answer(T(uid, "my_none"))
    kb = InlineKeyboardBuilder()
    text = T(uid, "my_head")
    for r in rows:
        text += (f"{'🏁' if r['finished'] else '🟢'} <b>#{r['id']}</b> — {html.escape(r['name'] or r['title'] or '')}\n"
                 f"👥 {r['pn']} · 🗳 {r['vn']}\n\n")
        row = []
        if r["message_id"]:
            row.append(ib(f"#{r['id']} → {(r['title'] or '')[:18]}",
                          url=msg_link(r["chat_id"], r["username"], r["message_id"])))
        row.append(ib(f"🗳 #{r['id']}", f"who:{r['id']}"))
        kb.row(*row)
    await m.answer(text, reply_markup=kb.as_markup())


@router.message(F.text.in_(ALL("b_profile")))
async def b_profile(m: Message):
    uid = m.from_user.id
    u = q("SELECT balls FROM users WHERE id=?", uid)[0]
    n = q("SELECT COUNT(*) n FROM users WHERE ref_by=? AND rewarded=1", uid)[0]["n"]
    await m.answer(T(uid, "profile", id=uid, name=html.escape(m.from_user.full_name),
                     b=u["balls"], n=n, l="🇺🇿 O'zbekcha" if lang(uid) == "uz" else "🇷🇺 Русский"))


@router.message(F.text.in_(ALL("b_guide")))
async def b_guide(m: Message):
    await m.answer(T(m.from_user.id, "guide"))


@router.message(F.text.in_(ALL("b_lang")))
async def b_lang(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib("🇺🇿 O'zbekcha", "lang:uz"), ib("🇷🇺 Русский", "lang:ru")]])
    await m.answer(T(m.from_user.id, "lang_pick"), reply_markup=kb)


@router.callback_query(F.data.startswith("lang:"))
async def set_lang(c: CallbackQuery):
    uid = c.from_user.id
    ex("UPDATE users SET lang=? WHERE id=?", c.data[5:], uid)
    await c.answer()
    await c.message.answer(T(uid, "lang_set"), reply_markup=main_kb(uid))


@router.message(F.text.in_(ALL("b_support")))
async def b_support(m: Message, state: FSMContext):
    await state.set_state(Sup.msg)
    await m.answer(T(m.from_user.id, "support_ask"), reply_markup=cancel_kb(m.from_user.id))


@router.message(F.text.in_(ALL("b_menu")))
async def b_menu(m: Message):
    await m.answer(T(m.from_user.id, "menu2"), reply_markup=menu2_kb(m.from_user.id))


@router.message(F.text.in_(ALL("b_back")))
async def b_back(m: Message):
    await m.answer(T(m.from_user.id, "welcome"), reply_markup=main_kb(m.from_user.id))


@router.message(F.text.in_(ALL("b_bonus")))
async def b_bonus(m: Message):
    uid = m.from_user.id
    u = q("SELECT bonus_date FROM users WHERE id=?", uid)[0]
    if u["bonus_date"] == today():
        return await m.answer(T(uid, "bonus_no"))
    ex("UPDATE users SET balls=balls+?, bonus_date=? WHERE id=?", DAILY_BONUS, today(), uid)
    b = q("SELECT balls FROM users WHERE id=?", uid)[0]["balls"]
    await m.answer(T(uid, "bonus_ok", x=DAILY_BONUS, b=b))


def shop_view(uid):
    bal = q("SELECT balls FROM users WHERE id=?", uid)[0]["balls"]
    gifts = q("SELECT * FROM gifts WHERE qty>0 ORDER BY id")
    if not gifts:
        return T(uid, "shop_empty", b=bal), None
    kb = InlineKeyboardBuilder()
    for g in gifts:
        kb.row(ib(f"🎁 {g['name']} — {g['price']} 💰 ({g['qty']})", f"buy:{g['id']}"))
    return T(uid, "shop_head", b=bal), kb.as_markup()


@router.message(F.text.in_(ALL("b_shop")))
async def b_shop(m: Message):
    text, kb = shop_view(m.from_user.id)
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    g = q("SELECT * FROM gifts WHERE id=?", int(c.data[4:]))
    if not g or g[0]["qty"] <= 0:
        await c.answer(T(uid, "sold_out"), show_alert=True)
    else:
        g = g[0]
        if ex("UPDATE users SET balls=balls-? WHERE id=? AND balls>=?", g["price"], uid, g["price"]).rowcount == 0:
            b = q("SELECT balls FROM users WHERE id=?", uid)[0]["balls"]
            return await c.answer(T(uid, "no_balls", b=b), show_alert=True)
        if ex("UPDATE gifts SET qty=qty-1 WHERE id=? AND qty>0", g["id"]).rowcount == 0:
            ex("UPDATE users SET balls=balls+? WHERE id=?", g["price"], uid)
            await c.answer(T(uid, "sold_out"), show_alert=True)
        else:
            ex("INSERT INTO orders(user_id,gift_id,gift_name,price,ts) VALUES(?,?,?,?,?)",
               uid, g["id"], g["name"], g["price"], datetime.now(TZ).strftime("%Y-%m-%d %H:%M"))
            await c.answer(T(uid, "bought", g=g["name"]), show_alert=True)
            await bot.send_message(
                ADMIN_ID, f"🛍 <b>Yangi buyurtma</b>\n\n🎁 Sovg'a: <b>{html.escape(g['name'])}</b>\n"
                          f"💰 Narx: {g['price']} ball\n👤 Kim: {mention(uid, c.from_user.full_name, c.from_user.username or '')}\n"
                          f"🆔 <code>{uid}</code>\n"
                          f"🔗 <a href=\"tg://user?id={uid}\">Profilni ochish</a>")
    text, kb = shop_view(uid)
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.message(F.text.in_(ALL("b_invite")))
async def b_invite(m: Message):
    uid = m.from_user.id
    link = f"https://t.me/{UNAME}?start=r{uid}"
    n = q("SELECT COUNT(*) n FROM users WHERE ref_by=? AND rewarded=1", uid)[0]["n"]
    share = ("https://t.me/share/url?url=" + quote(link, safe="") +
             "&text=" + quote(T(uid, 'share_text'), safe=""))
    await m.answer(T(uid, "invite", r=REF_BONUS, link=link, n=n),
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ib(T(uid, "share_btn"), url=share)]]))


# ============================================================ MAIN
async def backup_loop(bot: Bot):
    """Har 6 soatda zaxira oladi va adminning Telegramiga yuboradi (server diski o'chib ketsa ham saqlansin)."""
    while True:
        await asyncio.sleep(6 * 60 * 60)
        path = await asyncio.to_thread(backup_database, "periodic")
        if path:
            try:
                await bot.send_document(ADMIN_ID, FSInputFile(path),
                                        caption="💾 Avtomatik baza zaxirasi. Tiklash uchun shu faylni botga yuboring.")
            except Exception:
                logging.warning("backup send failed")


async def main():
    global UNAME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML,
                                                      link_preview_is_disabled=True))
    UNAME = (await bot.get_me()).username
    dp = Dispatcher()
    dp.message.outer_middleware(Gate())
    dp.callback_query.outer_middleware(Gate())
    dp.include_routers(base, admin, router)

    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()

    asyncio.create_task(refresher(bot))
    asyncio.create_task(sweeper(bot))
    asyncio.create_task(ender(bot))
    asyncio.create_task(keepalive())
    asyncio.create_task(backup_loop(bot))
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
