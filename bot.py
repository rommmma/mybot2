"""Архиватор личных чатов. pip install -U aiogram ; задайте BOT_TOKEN и запустите."""
import asyncio, html, logging, os, re, sqlite3, time

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BotCommandScopeChat, FSInputFile, BusinessConnection, BusinessMessagesDeleted, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           Message, PreCheckoutQuery)

DAY = 86400
# Значения по умолчанию. Менять их можно прямо в боте: /admin → Настройки
DEFAULTS = {"price": 399, "paid_days": 30, "trial_days": 7, "ref_target": 5, "ref_bonus": 14}
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = "/data" if os.path.isdir("/data") else BASE  # на хостинге база лежит в /data и переживает обновления


def read_setting(env, filename):
    """Берёт значение из переменной окружения или из текстового файла рядом с bot.py."""
    if os.getenv(env):
        return os.environ[env].strip()
    path = os.path.join(BASE, filename)
    return open(path, encoding="utf-8").read().strip() if os.path.exists(path) else ""


SUPPORT_URL = read_setting("SUPPORT_URL", "support.txt") or "https://t.me/targedto"  # можно переопределить файлом support.txt
SUPPORT_HANDLE = "@" + SUPPORT_URL.rstrip("/").rsplit("/", 1)[-1]
# Прокси берётся из файла proxy.txt (например http://127.0.0.1:10809). Слово none = без прокси.
PROXY = read_setting("PROXY", "proxy.txt")  # на сервере прокси не нужен
if PROXY.lower() in ("none", "нет", "off"):
    PROXY = ""

# ID владельца (безлимитный доступ и админ-команды). Узнать свой ID: команда /myid в боте.
_admin = read_setting("ADMIN_ID", "admin.txt")
ADMIN_ID = int(_admin) if _admin.isdigit() else None


def check_proxy():
    """Проверяет, слушает ли прокси свой порт, и подсказывает, если нет."""
    import socket
    from urllib.parse import urlparse
    u = urlparse(PROXY)

    def is_open(port):
        try:
            socket.create_connection((u.hostname, port), timeout=0.5).close()
            return True
        except OSError:
            return False

    if is_open(u.port):
        return True
    print(f"!!! Прокси {PROXY} не отвечает: Happ выключен или порт другой.")
    found = [p for p in (1080, 2080, 7890, 7891, 7897, 8080, 10808, 10809, 10810, 10811, 20171, 20172) if is_open(p)]
    if found:
        print("    Открытые порты на этом компьютере:", ", ".join(map(str, found)))
        print("    Впишите один из них в файл proxy.txt, например: http://127.0.0.1:" + str(found[0]))
    else:
        print("    Ни один типичный порт не открыт. Включите Happ (кнопка питания, «Подключён») и запустите бота снова.")
    return False
# Картинка-баннер для /start: положите рядом с bot.py файл welcome.png (или welcome.jpg)
WELCOME_IMG = next((p for p in (os.path.join(BASE, n) for n in ("welcome.png", "welcome.jpg", "welcome.jpeg", "instruction.jpg"))
                    if os.path.exists(p)), None)
_welcome_file_id = None  # после первой отправки Telegram запоминает картинку, повторно загружать её не нужно
INSTRUCTION_VIDEO = os.path.join(BASE, "instruction.mp4")  # видео-инструкция (необязательно)  # положите картинку рядом с bot.py


def instruction_text(username):
    """Красивая инструкция по подключению. Тег бота нажимается и копируется."""
    return ("🔑 <b>Как подключить бота</b>\n\n"
            "1️⃣ Зайдите в <b>Настройки</b> Telegram\n"
            "2️⃣ В правом верхнем углу нажмите <b>«Изменить»</b>\n"
            "3️⃣ Откройте раздел <b>«Автоматизация чатов»</b>\n"
            f"4️⃣ Вставьте тег нашего бота: <code>@{username}</code>\n"
            "    <i>(нажмите на тег, чтобы скопировать)</i>\n\n"
            "Готово ✅")

db = sqlite3.connect(os.path.join(DATA, "archive.db"))
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL,
  referrer_id INTEGER, referrals INTEGER NOT NULL DEFAULT 0,
  save_enabled INTEGER NOT NULL DEFAULT 1, save_media INTEGER NOT NULL DEFAULT 1,
  ref_counted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS connections(
  id TEXT PRIMARY KEY, owner_id INTEGER, notify_chat_id INTEGER, enabled INTEGER);
CREATE TABLE IF NOT EXISTS messages(
  owner_id INTEGER, chat_id INTEGER, message_id INTEGER,
  chat_name TEXT, sender_id INTEGER, sender_name TEXT,
  kind TEXT, text TEXT, file_id TEXT, date INTEGER, deleted INTEGER DEFAULT 0,
  PRIMARY KEY(owner_id, chat_id, message_id));
CREATE TABLE IF NOT EXISTS payments(
  charge_id TEXT PRIMARY KEY, user_id INTEGER, stars INTEGER, date INTEGER);
CREATE TABLE IF NOT EXISTS promos(
  code TEXT PRIMARY KEY, days INTEGER NOT NULL, max_uses INTEGER NOT NULL,
  used INTEGER NOT NULL DEFAULT 0, created_at INTEGER);
CREATE TABLE IF NOT EXISTS promo_uses(
  code TEXT, user_id INTEGER, date INTEGER, PRIMARY KEY(code, user_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
""")


def ensure_column(table, col, decl):
    if col not in [r[1] for r in db.execute(f"PRAGMA table_info({table})")]:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


for _t, _c, _d in (("users", "banned", "INTEGER NOT NULL DEFAULT 0"),
                   ("users", "created_at", "INTEGER NOT NULL DEFAULT 0"),
                   ("payments", "refunded", "INTEGER NOT NULL DEFAULT 0")):
    ensure_column(_t, _c, _d)
db.commit()


def cfg(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return int(row[0]) if row else DEFAULTS[key]
dp = Dispatcher()


def ensure_user(uid, referrer=None):
    """Создаёт пользователя с триалом. True, если он новый."""
    now = int(time.time())
    with db:
        return db.execute("INSERT OR IGNORE INTO users(id, expires_at, referrer_id, created_at) VALUES(?,?,?,?)",
                          (uid, now + cfg("trial_days") * DAY, referrer, now)).rowcount == 1


def extend(uid, days):
    with db:
        db.execute("UPDATE users SET expires_at = MAX(expires_at, ?) + ? WHERE id=?",
                   (int(time.time()), days * DAY, uid))


def active(uid):
    if ADMIN_ID is not None and uid == ADMIN_ID:
        return True
    row = db.execute("SELECT expires_at, banned FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row) and not row["banned"] and row["expires_at"] > time.time()


def save_connection(c: BusinessConnection):
    ensure_user(c.user.id)
    with db:
        db.execute("INSERT OR REPLACE INTO connections VALUES(?,?,?,?)",
                   (c.id, c.user.id, c.user_chat_id, int(c.is_enabled)))


async def connection(bot: Bot, cid: str):
    query = "SELECT * FROM connections WHERE id=?"
    row = db.execute(query, (cid,)).fetchone()
    if not row:
        save_connection(await bot.get_business_connection(cid))
        row = db.execute(query, (cid,)).fetchone()
    return row if row["enabled"] and active(row["owner_id"]) else None


def settings(uid):
    return db.execute("SELECT save_enabled, save_media FROM users WHERE id=?", (uid,)).fetchone() \
        or {"save_enabled": 1, "save_media": 1}


def extract(m: Message):
    if m.photo:
        return "photo", m.photo[-1].file_id
    for kind in ("voice", "video_note", "video", "animation", "audio", "document", "sticker"):
        if obj := getattr(m, kind):
            return kind, obj.file_id
    return ("text" if m.text else "other"), None


def store(owner, m: Message):
    kind, file_id = extract(m)
    if not settings(owner)["save_media"]:
        file_id = None
    sender = m.from_user
    with db:
        db.execute("INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,0)",
                   (owner, m.chat.id, m.message_id, m.chat.full_name,
                    sender.id if sender else m.chat.id,
                    sender.full_name if sender else m.chat.full_name,
                    kind, m.text or m.caption or "", file_id, int(m.date.timestamp())))


async def send_saved(bot: Bot, to: int, row, header: str):
    body = f"{header}\n{row['sender_name']}: {row['text'] or '[' + row['kind'] + ']'}"
    await bot.send_message(to, body[:4096])
    if row["file_id"]:
        await getattr(bot, f"send_{row['kind']}")(to, row["file_id"])


KIND_NAMES = {"photo": "Фото", "voice": "Голосовое сообщение", "video": "Видео", "video_note": "Видеосообщение",
              "animation": "GIF", "audio": "Аудио", "document": "Файл", "sticker": "Стикер"}
NO_CAPTION = {"video_note", "sticker"}  # у этих типов в Telegram нет подписи


def esc(text):
    return html.escape(text or "")


def person(uid, name):
    return f'<a href="tg://user?id={uid}">{esc(name)}</a> [{uid}]'


def quote(text, limit=1500):
    text = text or ""
    return f"<blockquote>{esc(text[:limit] + ('…' if len(text) > limit else ''))}</blockquote>"


def deleted_text(row, foot, limit=1500, owner_id=None):
    if owner_id is not None and row["sender_id"] == owner_id:  # удалили вы сами
        parts = [f"Вы удалили сообщение в чате «{esc(row['chat_name'])}»", ""]
    else:
        parts = [f"{person(row['sender_id'], row['sender_name'])} удалил(а) сообщение", ""]
    if row["kind"] in KIND_NAMES:
        parts.append(f"📎 {KIND_NAMES[row['kind']]}")
    if row["text"]:
        parts += ["Текст:", quote(row["text"], limit)]
    return "\n".join(parts + ["", foot])


def edited_text(old, new, foot, limit=1500):
    return "\n".join([f"{person(old['sender_id'], old['sender_name'])} изменил(а) сообщение", "",
                      "Было:", quote(old["text"] or "—", limit), "",
                      "Стало:", quote(new or "—", limit), "", foot])


async def notify_deleted(bot: Bot, to: int, row, owner_id=None):
    foot = "@" + (await bot.me()).username
    text = deleted_text(row, foot, owner_id=owner_id)
    if len(text) > 4000:
        text = deleted_text(row, foot, 500, owner_id)
    send = getattr(bot, f"send_{row['kind']}", None) if row["file_id"] else None
    try:
        if send and row["kind"] not in NO_CAPTION and len(text) <= 1024:
            return await send(to, row["file_id"], caption=text, parse_mode="HTML")  # медиа и подпись одним сообщением
        await bot.send_message(to, text, parse_mode="HTML")
        if send:
            await send(to, row["file_id"])
    except TelegramBadRequest:  # запасной вариант без форматирования
        await bot.send_message(to, f"{row['sender_name']} [{row['sender_id']}] удалил(а) сообщение\n\n{row['text'] or ''}"[:4096])


async def notify_edited(bot: Bot, to: int, old, new: str):
    foot = "@" + (await bot.me()).username
    text = edited_text(old, new, foot)
    if len(text) > 4000:
        text = edited_text(old, new, foot, 600)
    try:
        await bot.send_message(to, text, parse_mode="HTML")
    except TelegramBadRequest:
        await bot.send_message(to, f"{old['sender_name']} изменил(а) сообщение\nБыло: {old['text']}\nСтало: {new}"[:4096])


def find(owner, chat_id, message_id):
    return db.execute("SELECT * FROM messages WHERE owner_id=? AND chat_id=? AND message_id=?",
                      (owner, chat_id, message_id)).fetchone()


@dp.business_connection()
async def on_connection(c: BusinessConnection, bot: Bot):
    save_connection(c)
    if not c.is_enabled:
        return
    await bot.send_message(c.user_chat_id, "Бот подключён ✅")
    me = db.execute("SELECT referrer_id, ref_counted FROM users WHERE id=?", (c.user.id,)).fetchone()
    if me and me["referrer_id"] and not me["ref_counted"]:
        with db:
            db.execute("UPDATE users SET ref_counted=1 WHERE id=?", (c.user.id,))
            db.execute("UPDATE users SET referrals = referrals + 1 WHERE id=?", (me["referrer_id"],))
        n = db.execute("SELECT referrals FROM users WHERE id=?", (me["referrer_id"],)).fetchone()["referrals"]
        if n % cfg("ref_target") == 0:
            extend(me["referrer_id"], cfg("ref_bonus"))
            await bot.send_message(me["referrer_id"],
                                   f"🎉 {cfg('ref_target')} друзей подключили бота: +{cfg('ref_bonus')} дней доступа.")


@dp.business_message()
async def on_message(m: Message, bot: Bot):
    conn = await connection(bot, m.business_connection_id)
    if conn and settings(conn["owner_id"])["save_enabled"]:
        store(conn["owner_id"], m)


@dp.edited_business_message()
async def on_edit(m: Message, bot: Bot):
    if not (conn := await connection(bot, m.business_connection_id)):
        return
    old = find(conn["owner_id"], m.chat.id, m.message_id)
    new = m.text or m.caption or ""
    if settings(conn["owner_id"])["save_enabled"]:
        store(conn["owner_id"], m)
    if old and old["text"] != new and old["sender_id"] != conn["owner_id"]:
        await notify_edited(bot, conn["notify_chat_id"], old, new)


@dp.deleted_business_messages()
async def on_delete(e: BusinessMessagesDeleted, bot: Bot):
    if not (conn := await connection(bot, e.business_connection_id)):
        return
    # Telegram присылает только ID: текст берём из своей базы
    rows = [r for i in e.message_ids if (r := find(conn["owner_id"], e.chat.id, i))]
    with db:
        for r in rows:
            db.execute("UPDATE messages SET deleted=1 WHERE owner_id=? AND chat_id=? AND message_id=?",
                       (r["owner_id"], r["chat_id"], r["message_id"]))
    if len(rows) > 5:  # очистка чата: не заваливаем уведомлениями
        foot = "@" + (await bot.me()).username
        await bot.send_message(conn["notify_chat_id"],
                               f"🗑 В чате «{esc(rows[0]['chat_name'])}» удалено сообщений: {len(rows)}\n\n"
                               f"Посмотреть: /history\n\n{foot}", parse_mode="HTML")
        return
    for r in rows:  # и удаления собеседника, и ваши собственные
        await notify_deleted(bot, conn["notify_chat_id"], r, conn["owner_id"])


def menu_kb(uid):
    dot = "🟢" if settings(uid)["save_enabled"] else "🔴"
    rows = [("🔑 Как подключить бота", "how"), ("🥳 Доступ", "access"), ("👥 Мои рефералы", "refs"),
            (f"📥 Сохранять чаты | {dot}", "toggle"), ("⚙️ Настройки", "settings")]
    kb = [[InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows]
    if SUPPORT_URL.startswith("https://"):
        kb.append([InlineKeyboardButton(text="👨‍💻 Поддержка", url=SUPPORT_URL)])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def days_word(n):
    """1 день, 2 дня, 5 дней."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def get_text(key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_text(key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, value))


def del_text(key):
    with db:
        db.execute("DELETE FROM settings WHERE key=?", (key,))


def default_welcome_text():
    """Текст под картинкой в /start. Цена, триал и условия рефералов берутся из настроек (/admin)."""
    return (
        "👋 <b>Добро пожаловать в Архив переписок!</b>\n\n"
        "Бот сохраняет ваши личные чаты и сообщает, когда собеседник что-то удалил или изменил.\n\n"
        "<b>Что умеет:</b>\n"
        "🗑 Присылает удалённые сообщения\n"
        "✏️ Показывает, что было до правки и что стало\n"
        "📸 Сохраняет фото, видео, голосовые и файлы\n"
        "🗂 Хранит архив переписок: команда /history\n\n"
        "<b>Как подключить:</b>\n"
        "Нажмите кнопку «🔑 Как подключить бота» ниже, там короткая инструкция из 4 шагов.\n\n"
        "<b>Доступ:</b>\n"
        + (f"🎁 Бесплатный период: {cfg('trial_days')} {days_word(cfg('trial_days'))}\n" if cfg("trial_days") else "") +
        f"⭐ Подписка: {cfg('price')} Stars за {cfg('paid_days')} {days_word(cfg('paid_days'))}\n"
        "🎟 Есть промокод? Отправьте /promo КОД\n\n"
        f"<blockquote>🎁 <b>Оплата NFT-подарком</b>\nХотите оплатить подписку NFT-подарком? Напишите в поддержку ({SUPPORT_HANDLE}): "
        "обсудим ваш подарок и скажем, сколько дней доступа вы за него получите.</blockquote>\n\n"
        "<b>Рефералы:</b>\n"
        f"👥 Пригласите {cfg('ref_target')} друзей по своей ссылке (кнопка «Мои рефералы»). "
        f"Когда они подключат бота, вы получите +{cfg('ref_bonus')} {days_word(cfg('ref_bonus'))} бесплатно.")


PLACEHOLDERS = "{price} цена, {paid_days} дней за оплату, {trial_days} дней триала, {ref_target} друзей для бонуса, {ref_bonus} дней бонуса, {support} тег поддержки"


def welcome_text():
    """Свой текст из админ-панели (с автоподстановкой цифр) или стандартный."""
    custom = get_text("welcome_text")
    if not custom:
        return default_welcome_text()
    values = {"{price}": cfg("price"), "{paid_days}": cfg("paid_days"), "{trial_days}": cfg("trial_days"),
              "{ref_target}": cfg("ref_target"), "{ref_bonus}": cfg("ref_bonus"), "{support}": SUPPORT_HANDLE}
    for key, value in values.items():
        custom = custom.replace(key, str(value))
    return custom


async def send_welcome(m: Message, uid: int):
    """Приветствие: фото + текст + кнопки меню. Используется в /start и в предпросмотре админки."""
    global _welcome_file_id
    ensure_user(uid)  # на случай предпросмотра у владельца, который ещё не писал /start
    text, kb = welcome_text(), menu_kb(uid)
    custom = get_text("welcome_photo")  # file_id из админки, "-" = без фото, нет записи = файл welcome.png
    if custom == "-":
        photo = None
    elif custom:
        photo = custom
    else:
        photo = _welcome_file_id or (FSInputFile(WELCOME_IMG) if WELCOME_IMG else None)
    if photo:
        try:
            if len(text) <= 1024:  # подпись к фото в Telegram не длиннее 1024 символов
                sent = await m.answer_photo(photo, caption=text, parse_mode="HTML", reply_markup=kb)
            else:  # длинный текст: фото отдельно, текст с кнопками сразу под ним
                sent = await m.answer_photo(photo)
                await m.answer(text, parse_mode="HTML", reply_markup=kb)
            if not custom:
                _welcome_file_id = sent.photo[-1].file_id
            return
        except Exception:  # фото не отправилось: пользователь всё равно получит текст и меню
            logging.exception("Не удалось отправить картинку приветствия")
    try:
        await m.answer(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:  # на случай сломанной разметки в своём тексте
        await m.answer(re.sub(r"<[^>]+>", "", text), reply_markup=kb)


@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    arg = (command.args or "").removeprefix("ref_")
    ref = int(arg) if arg.isdigit() and int(arg) != m.from_user.id else None
    ensure_user(m.from_user.id, ref)
    await send_welcome(m, m.from_user.id)


@dp.callback_query(F.data == "how")
async def cb_how(q: CallbackQuery, bot: Bot):
    await q.answer()
    text = instruction_text((await bot.me()).username)
    if os.path.exists(INSTRUCTION_VIDEO):
        await q.message.answer_video(FSInputFile(INSTRUCTION_VIDEO), caption=text, parse_mode="HTML", reply_markup=back_kb())
    else:
        await q.message.answer(text, parse_mode="HTML", reply_markup=back_kb())


def back_kb(extra=None):
    """Клавиатура с кнопкой «В главное меню» (и дополнительными рядами сверху)."""
    return InlineKeyboardMarkup(inline_keyboard=(extra or []) + [[InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back_main")]])


@dp.callback_query(F.data == "back_main")
async def cb_back_main(q: CallbackQuery):
    await q.answer()
    try:
        await q.message.delete()
    except Exception:  # сообщение старше 48 часов Telegram не даёт удалить
        pass
    await q.message.answer("📋 Главное меню", reply_markup=menu_kb(q.from_user.id))


@dp.callback_query(F.data == "access")
async def cb_access(q: CallbackQuery):
    await q.answer()
    if ADMIN_ID is not None and q.from_user.id == ADMIN_ID:
        return await q.message.answer("♾ Безлимитный доступ (владелец)", reply_markup=back_kb())
    left = db.execute("SELECT expires_at FROM users WHERE id=?", (q.from_user.id,)).fetchone()["expires_at"] - time.time()
    text = f"Осталось дней: {int(left // DAY) + 1}" if left > 0 else "Доступ закончился."
    text += "\n\nЕсть промокод? Отправьте: /promo КОД"
    await q.message.answer(text, reply_markup=back_kb([[InlineKeyboardButton(text=f"⭐ Продлить ({cfg('price')} Stars)", callback_data="buy")]]))


@dp.callback_query(F.data == "buy")
async def cb_buy(q: CallbackQuery):
    await q.answer()
    await send_invoice(q.message, q.from_user.id)


@dp.callback_query(F.data == "refs")
async def cb_refs(q: CallbackQuery, bot: Bot):
    await q.answer()
    n = db.execute("SELECT referrals FROM users WHERE id=?", (q.from_user.id,)).fetchone()["referrals"]
    me = await bot.me()
    await q.message.answer(f"Приглашено (подключили бота): {n}\nДо бонуса +{cfg('ref_bonus')} дней: {cfg('ref_target') - n % cfg('ref_target')}\n"
                           f"Ваша ссылка: https://t.me/{me.username}?start=ref_{q.from_user.id}", reply_markup=back_kb())


async def refresh_menu(q: CallbackQuery):
    try:
        await q.message.edit_reply_markup(reply_markup=menu_kb(q.from_user.id))
    except Exception:  # сообщение могло не измениться
        pass


@dp.callback_query(F.data == "toggle")
async def cb_toggle(q: CallbackQuery):
    with db:
        db.execute("UPDATE users SET save_enabled = 1 - save_enabled WHERE id=?", (q.from_user.id,))
    await q.answer("Сохранение " + ("включено" if settings(q.from_user.id)["save_enabled"] else "выключено"))
    await refresh_menu(q)


def settings_kb(uid):
    mark = "🟢" if settings(uid)["save_media"] else "🔴"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🖼 Сохранять медиа | {mark}", callback_data="toggle_media")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]])


@dp.callback_query(F.data == "settings")
async def cb_settings(q: CallbackQuery):
    await q.answer()
    await q.message.edit_reply_markup(reply_markup=settings_kb(q.from_user.id))


@dp.callback_query(F.data == "toggle_media")
async def cb_toggle_media(q: CallbackQuery):
    with db:
        db.execute("UPDATE users SET save_media = 1 - save_media WHERE id=?", (q.from_user.id,))
    await q.answer()
    await q.message.edit_reply_markup(reply_markup=settings_kb(q.from_user.id))


@dp.callback_query(F.data == "back")
async def cb_back(q: CallbackQuery):
    await q.answer()
    await refresh_menu(q)


PROMO_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих символов (0/O, 1/I)
promo_fails = {}  # защита от подбора кодов: user_id -> число неудач


def make_code():
    import secrets
    return "NX-" + "".join(secrets.choice(PROMO_ALPHABET) for _ in range(6))


def is_admin(m: Message):
    return ADMIN_ID is not None and m.from_user.id == ADMIN_ID


@dp.message(Command("myid"))
async def my_id(m: Message):
    await m.answer(f"Ваш Telegram ID: {m.from_user.id}")


@dp.message(Command("promo"))
async def promo(m: Message, command: CommandObject):
    uid = m.from_user.id
    code = (command.args or "").strip().upper()
    if not code:
        return await m.answer("Отправьте промокод так: /promo ВАШ_КОД")
    if promo_fails.get(uid, 0) >= 10:
        return await m.answer("Слишком много неверных попыток. Попробуйте позже.")
    ensure_user(uid)
    row = db.execute("SELECT * FROM promos WHERE code=?", (code,)).fetchone()
    if not row or row["used"] >= row["max_uses"]:
        promo_fails[uid] = promo_fails.get(uid, 0) + 1
        return await m.answer("❌ Код не найден или уже использован.")
    if db.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, uid)).fetchone():
        return await m.answer("Вы уже активировали этот код.")
    with db:
        db.execute("INSERT INTO promo_uses VALUES(?,?,?)", (code, uid, int(time.time())))
        db.execute("UPDATE promos SET used = used + 1 WHERE code=?", (code,))
    extend(uid, row["days"])
    await m.answer(f"🎁 Промокод активирован: +{row['days']} дн. доступа!")


@dp.message(Command("newpromo"))
async def new_promo(m: Message, command: CommandObject):
    if not is_admin(m):
        return
    parts = (command.args or "").split()
    try:
        days = int(parts[0])
        uses = int(parts[1]) if len(parts) > 1 else 1
        count = int(parts[2]) if len(parts) > 2 else 1
        assert 1 <= days <= 3650 and 1 <= uses <= 100000 and 1 <= count <= 50
    except (ValueError, IndexError, AssertionError):
        return await m.answer("Формат: /newpromo ДНИ [АКТИВАЦИЙ] [СКОЛЬКО КОДОВ]\n"
                              "Примеры:\n/newpromo 10 — один код на 10 дней\n"
                              "/newpromo 30 1 5 — пять одноразовых кодов на 30 дней\n"
                              "/newpromo 20 100 — один код на 20 дней для 100 человек")
    codes = []
    with db:
        while len(codes) < count:
            code = make_code()
            if db.execute("INSERT OR IGNORE INTO promos(code, days, max_uses, used, created_at) VALUES(?,?,?,0,?)",
                          (code, days, uses, int(time.time()))).rowcount:
                codes.append(code)
    await m.answer(f"Коды на {days} дн., активаций на код: {uses}\n\n" + "\n".join(codes))


@dp.message(Command("promos"))
async def list_promos(m: Message):
    if not is_admin(m):
        return
    rows = db.execute("SELECT * FROM promos ORDER BY created_at DESC LIMIT 60").fetchall()
    if not rows:
        return await m.answer("Промокодов пока нет. Создать: /newpromo 10")
    text = "\n".join(f"{r['code']} — {r['days']} дн., {r['used']}/{r['max_uses']}" for r in rows)
    await m.answer(("Код — срок, использовано/лимит\n" + text)[:4096])


@dp.message(Command("delpromo"))
async def del_promo(m: Message, command: CommandObject):
    if not is_admin(m):
        return
    code = (command.args or "").strip().upper()
    with db:
        n = db.execute("DELETE FROM promos WHERE code=?", (code,)).rowcount
    await m.answer("Удалён." if n else "Такого кода нет.")


def history_view(uid):
    if not active(uid):
        return "Доступ закончился. Оплатить: /buy", back_kb()
    chats = db.execute("SELECT chat_id, chat_name, MAX(date) d FROM messages WHERE owner_id=? "
                       "GROUP BY chat_id ORDER BY d DESC LIMIT 20", (uid,)).fetchall()
    if not chats:
        return "Архив пока пуст.", back_kb()
    rows = [[InlineKeyboardButton(text=c["chat_name"], callback_data=f"chat:{c['chat_id']}")] for c in chats]
    return "🗂 Выберите чат:", back_kb(rows)


@dp.message(Command("history"))
async def history(m: Message):
    text, kb = history_view(m.from_user.id)
    await m.answer(text, reply_markup=kb)


@dp.callback_query(F.data == "hist")
async def cb_hist(q: CallbackQuery):
    await q.answer()
    text, kb = history_view(q.from_user.id)
    try:
        await q.message.edit_text(text, reply_markup=kb)
    except Exception:
        await q.message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("chat:"))
async def show_chat(q: CallbackQuery, bot: Bot):
    await q.answer()
    if not active(q.from_user.id):
        return await q.message.answer("Доступ закончился. Оплатить: /buy", reply_markup=back_kb())
    rows = db.execute("SELECT * FROM messages WHERE owner_id=? AND chat_id=? ORDER BY message_id DESC LIMIT 10",
                      (q.from_user.id, int(q.data.split(":")[1]))).fetchall()
    for r in reversed(rows):
        await send_saved(bot, q.from_user.id, r, "🗑 удалено" if r["deleted"] else "💬")
    await bot.send_message(q.from_user.id, "Показаны последние 10 сообщений.",
                           reply_markup=back_kb([[InlineKeyboardButton(text="🗂 К списку чатов", callback_data="hist")]]))


@dp.message(Command("buy"))
async def buy(m: Message):
    await send_invoice(m, m.from_user.id)


async def send_invoice(m: Message, uid: int):
    ensure_user(uid)
    await m.answer_invoice(title="Подписка", description=f"{cfg('paid_days')} дней доступа. Оплата не возвращается.", payload="sub30",
                           currency="XTR", provider_token="",
                           prices=[LabeledPrice(label="Подписка", amount=cfg("price"))])


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    row = db.execute("SELECT banned FROM users WHERE id=?", (q.from_user.id,)).fetchone()
    await q.answer(ok=q.invoice_payload == "sub30" and not (row and row["banned"]))


@dp.message(F.successful_payment)
async def paid(m: Message, bot: Bot):
    p = m.successful_payment
    with db:
        new = db.execute("INSERT OR IGNORE INTO payments(charge_id, user_id, stars, date) VALUES(?,?,?,?)",
                         (p.telegram_payment_charge_id, m.from_user.id, p.total_amount, int(time.time()))).rowcount
    if new:
        extend(m.from_user.id, cfg("paid_days"))
        await m.answer("Оплата получена, спасибо!")
        if ADMIN_ID is not None:
            try:
                await bot.send_message(ADMIN_ID, f"💰 Оплата: {p.total_amount}⭐ от {m.from_user.full_name} (ID {m.from_user.id})")
            except Exception:
                pass


@dp.message(Command("paysupport"))
async def pay_support(m: Message):
    contact = f"\nПоддержка: {SUPPORT_URL}" if SUPPORT_URL.startswith("https://") else ""
    await m.answer("Оплата подписки не возвращается: первые дни бота бесплатны, чтобы вы могли всё проверить. "
                   "Если оплатили, а доступ не появился, или списание прошло по ошибке, напишите в поддержку, разберёмся." + contact)


# ======================================================================
#                           АДМИН-ПАНЕЛЬ  (/admin)
# Видна и доступна только владельцу (ADMIN_ID). Содержимое чужих
# переписок в панели НЕ показывается: только счётчики и управление доступом.
# ======================================================================
class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user) and ADMIN_ID is not None and user.id == ADMIN_ID


class Adm(StatesGroup):
    broadcast = State()
    find_user = State()
    promo_params = State()
    setting = State()
    welcome_photo = State()
    welcome_text = State()


SETTING_NAMES = {"price": "Цена подписки (Stars)", "paid_days": "Дней доступа за оплату",
                 "trial_days": "Дней бесплатного триала", "ref_target": "Друзей для бонуса",
                 "ref_bonus": "Дней бонуса за друзей"}
SETTING_LIMITS = {"price": (1, 100000), "paid_days": (1, 3650), "trial_days": (0, 365),
                  "ref_target": (1, 1000), "ref_bonus": (0, 3650)}
AUDIENCES = {"all": "1=1", "active": "expires_at > {now}", "expired": "expires_at <= {now}"}
broadcast_running = False
bg_tasks = set()


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def kb_of(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_kb():
    return kb_of([[btn("📊 Статистика", "adm:stats"), btn("📢 Рассылка", "adm:bc")],
                  [btn("🎁 Промокоды", "adm:promo"), btn("👤 Пользователи", "adm:users")],
                  [btn("💰 Платежи", "adm:pay"), btn("⚙️ Настройки", "adm:cfg")],
                  [btn("👋 Приветствие", "adm:welcome"), btn("💾 Бэкап базы", "adm:backup")]])


def back_row():
    return [btn("⬅️ В админ-панель", "adm:menu")]


def fmt_date(ts):
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts))


def one(sql, *args):
    return db.execute(sql, args).fetchone()[0]


async def show(q: CallbackQuery, text, kb=None):
    try:
        await q.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            await q.message.answer(text, reply_markup=kb)


def audience_ids(kind):
    cond = AUDIENCES[kind].format(now=int(time.time()))
    return [r[0] for r in db.execute(f"SELECT id FROM users WHERE banned=0 AND {cond}")]


def stats_text():
    now = int(time.time())
    total = one("SELECT COUNT(*) FROM users")
    active_n = one("SELECT COUNT(*) FROM users WHERE banned=0 AND expires_at > ?", now)
    stars = one("SELECT COALESCE(SUM(stars),0) FROM payments WHERE refunded=0")
    return (
        "📊 Статистика\n\n"
        f"👥 Пользователей всего: {total}\n"
        f"✅ С доступом сейчас: {active_n}\n"
        f"⌛ Доступ истёк: {one('SELECT COUNT(*) FROM users WHERE expires_at <= ?', now)}\n"
        f"⛔ Забанено: {one('SELECT COUNT(*) FROM users WHERE banned=1')}\n"
        f"🆕 Новых за 24 ч / 7 дн: {one('SELECT COUNT(*) FROM users WHERE created_at > ?', now - DAY)}"
        f" / {one('SELECT COUNT(*) FROM users WHERE created_at > ?', now - 7 * DAY)}\n"
        f"🔗 Подключили бота: {one('SELECT COUNT(DISTINCT owner_id) FROM connections WHERE enabled=1')}\n"
        f"🤝 Приглашено друзей: {one('SELECT COALESCE(SUM(referrals),0) FROM users')}\n\n"
        f"💬 Сообщений в архивах: {one('SELECT COUNT(*) FROM messages')}\n"
        f"🗑 Из них удалённых собеседниками: {one('SELECT COUNT(*) FROM messages WHERE deleted=1')}\n\n"
        f"💰 Платежей: {one('SELECT COUNT(*) FROM payments WHERE refunded=0')} на {stars}⭐ (≈ ${stars * 0.013:.0f})\n"
        f"🎁 Активаций промокодов: {one('SELECT COUNT(*) FROM promo_uses')}")


def user_card(uid):
    u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        return None
    left = u["expires_at"] - int(time.time())
    if uid == ADMIN_ID:
        access = "♾ владелец"
    elif left > 0:
        access = f"до {fmt_date(u['expires_at'])} (ещё {left // DAY + 1} дн.)"
    else:
        access = "истёк"
    paid_n, paid_sum = db.execute("SELECT COUNT(*), COALESCE(SUM(stars),0) FROM payments "
                                  "WHERE user_id=? AND refunded=0", (uid,)).fetchone()
    text = (f"👤 Пользователь {uid}\n\n"
            f"Регистрация: {fmt_date(u['created_at']) if u['created_at'] else 'неизвестно'}\n"
            f"Доступ: {access}\n"
            f"Статус: {'⛔ забанен' if u['banned'] else '✅ ок'}\n"
            f"Подключений бота: {one('SELECT COUNT(*) FROM connections WHERE owner_id=? AND enabled=1', uid)}\n"
            f"Сообщений в архиве: {one('SELECT COUNT(*) FROM messages WHERE owner_id=?', uid)}\n"
            f"Приглашено друзей: {u['referrals']}; пригласил: {u['referrer_id'] or '—'}\n"
            f"Платежей: {paid_n} на {paid_sum}⭐\n\n"
            "Содержимое переписок в админ-панели недоступно.")
    kb = kb_of([[btn("+7 дн", f"adm:uadd:{uid}:7"), btn("+30 дн", f"adm:uadd:{uid}:30"),
                 btn("+90 дн", f"adm:uadd:{uid}:90")],
                [btn("✅ Разбанить" if u["banned"] else "⛔ Забанить", f"adm:uban:{uid}"),
                 btn("🗑 Обнулить доступ", f"adm:ureset:{uid}")],
                back_row()])
    return text, kb


def parse_promo_args(text):
    """'ДНИ [АКТИВАЦИЙ] [КОЛИЧЕСТВО]' -> (days, uses, count) или None."""
    try:
        parts = text.split()
        days = int(parts[0])
        uses = int(parts[1]) if len(parts) > 1 else 1
        count = int(parts[2]) if len(parts) > 2 else 1
        assert 1 <= days <= 3650 and 1 <= uses <= 100000 and 1 <= count <= 50
        return days, uses, count
    except (ValueError, IndexError, AssertionError):
        return None


def create_promos(days, uses, count):
    codes = []
    with db:
        while len(codes) < count:
            code = make_code()
            if db.execute("INSERT OR IGNORE INTO promos(code, days, max_uses, used, created_at) VALUES(?,?,?,0,?)",
                          (code, days, uses, int(time.time()))).rowcount:
                codes.append(code)
    return codes


async def do_broadcast(bot: Bot, ids, chat_id, msg_id):
    global broadcast_running
    ok = blocked = failed = 0
    try:
        for uid in ids:
            for _ in range(2):  # вторая попытка, если Telegram попросил подождать
                try:
                    await bot.copy_message(uid, chat_id, msg_id)
                    ok += 1
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                    continue
                except TelegramForbiddenError:
                    blocked += 1
                except Exception:
                    failed += 1
                break
            else:
                failed += 1
            await asyncio.sleep(0.05)  # ~20 сообщений/сек, лимит Telegram — 30
    finally:
        broadcast_running = False
    await bot.send_message(ADMIN_ID, f"📢 Рассылка завершена\n✅ Доставлено: {ok}\n"
                                     f"🚫 Заблокировали бота: {blocked}\n⚠️ Ошибок: {failed}")


@dp.message(Command("admin"), IsAdmin())
async def admin_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 Админ-панель", reply_markup=admin_kb())


@dp.message(Command("cancel"), IsAdmin())
async def admin_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=admin_kb())


@dp.message(Command("user"), IsAdmin())
async def user_cmd(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    card = user_card(int(arg)) if arg.isdigit() else None
    if not card:
        return await m.answer("Формат: /user ID — такого пользователя нет в базе.")
    await m.answer(card[0], reply_markup=card[1])


@dp.callback_query(F.data.startswith("adm:"), IsAdmin())
async def adm_cb(q: CallbackQuery, state: FSMContext, bot: Bot):
    global broadcast_running
    await q.answer()
    p = q.data.split(":")
    act = p[1]

    if act == "menu":
        await state.clear()
        return await show(q, "🛠 Админ-панель", admin_kb())
    if act == "stats":
        return await show(q, stats_text(), kb_of([[btn("🔄 Обновить", "adm:stats")], back_row()]))

    # ---------- рассылка ----------
    if act == "bc":
        return await show(q, "📢 Кому отправить рассылку?", kb_of([
            [btn(f"Всем ({len(audience_ids('all'))})", "adm:bcaud:all")],
            [btn(f"С активным доступом ({len(audience_ids('active'))})", "adm:bcaud:active")],
            [btn(f"С истёкшим доступом ({len(audience_ids('expired'))})", "adm:bcaud:expired")],
            back_row()]))
    if act == "bcaud" and p[2] in AUDIENCES:
        await state.set_state(Adm.broadcast)
        await state.update_data(aud=p[2])
        return await show(q, "Пришлите сообщение для рассылки: текст, фото, видео или файл. "
                             "Оно уйдёт в таком же виде, с форматированием.\n/cancel — отмена", kb_of([back_row()]))
    if act == "bcgo":
        data = await state.get_data()
        await state.clear()
        if broadcast_running:
            return await show(q, "Предыдущая рассылка ещё идёт. Дождитесь отчёта.", kb_of([back_row()]))
        if "msg_id" not in data:
            return await show(q, "Сообщение для рассылки не найдено, начните заново.", kb_of([back_row()]))
        ids = audience_ids(data["aud"])
        broadcast_running = True
        task = asyncio.create_task(do_broadcast(bot, ids, data["chat_id"], data["msg_id"]))
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return await show(q, f"🚀 Рассылка запущена: {len(ids)} получателей. Пришлю отчёт, когда закончится.",
                          kb_of([back_row()]))

    # ---------- промокоды ----------
    if act == "promo":
        rows = db.execute("SELECT * FROM promos ORDER BY created_at DESC LIMIT 15").fetchall()
        lines = "\n".join(f"{r['code']} — {r['days']} дн., {r['used']}/{r['max_uses']}" for r in rows) or "Пока нет кодов."
        return await show(q, f"🎁 Промокоды (последние 15)\n\n{lines}\n\nУдалить код: /delpromo КОД",
                          kb_of([[btn("➕ Создать коды", "adm:promonew")], back_row()]))
    if act == "promonew":
        await state.set_state(Adm.promo_params)
        return await show(q, "Отправьте: ДНИ АКТИВАЦИЙ КОЛИЧЕСТВО\n\nПримеры:\n"
                             "10 — один код на 10 дней\n30 1 5 — пять одноразовых кодов на 30 дней\n"
                             "20 100 — один код на 20 дней для 100 человек\n/cancel — отмена", kb_of([back_row()]))

    # ---------- пользователи ----------
    if act == "users":
        await state.set_state(Adm.find_user)
        rows = db.execute("SELECT id, expires_at FROM users ORDER BY created_at DESC, rowid DESC LIMIT 10").fetchall()
        lines = "\n".join(f"{r['id']} — {'доступ есть' if r['expires_at'] > time.time() else 'истёк'}" for r in rows)
        return await show(q, f"👤 Последние пользователи:\n{lines or 'пока никого'}\n\n"
                             "Пришлите ID пользователя, чтобы открыть карточку.\n/cancel — отмена", kb_of([back_row()]))
    if act in ("uadd", "uban", "ureset"):
        uid = int(p[2])
        if act == "uadd":
            extend(uid, int(p[3]))
        elif act == "ureset":
            with db:
                db.execute("UPDATE users SET expires_at=? WHERE id=?", (int(time.time()), uid))
        else:
            with db:
                db.execute("UPDATE users SET banned = 1 - banned WHERE id=?", (uid,))
        card = user_card(uid)
        return await show(q, card[0], card[1]) if card else await show(q, "Пользователь не найден.", kb_of([back_row()]))

    # ---------- платежи и возвраты ----------
    if act == "pay":
        rows = db.execute("SELECT * FROM payments ORDER BY date DESC LIMIT 15").fetchall()
        lines = "\n".join(f"{fmt_date(r['date'])} · {r['user_id']} · {r['stars']}⭐" for r in rows) or "Платежей пока нет."
        return await show(q, f"💰 Последние платежи\n\n{lines}", kb_of([back_row()]))

    # ---------- настройки ----------
    if act == "cfg":
        lines = "\n".join(f"{name}: {cfg(key)}" for key, name in SETTING_NAMES.items())
        buttons = [[btn(f"✏️ {name}", f"adm:cfgset:{key}")] for key, name in SETTING_NAMES.items()]
        return await show(q, f"⚙️ Настройки\n\n{lines}\n\nИзменения действуют сразу, для новых оплат и регистраций.",
                          kb_of(buttons + [back_row()]))
    if act == "cfgset" and p[2] in SETTING_NAMES:
        await state.set_state(Adm.setting)
        await state.update_data(key=p[2])
        lo, hi = SETTING_LIMITS[p[2]]
        return await show(q, f"«{SETTING_NAMES[p[2]]}»: сейчас {cfg(p[2])}.\n"
                             f"Пришлите новое число от {lo} до {hi}.\n/cancel — отмена", kb_of([back_row()]))

    # ---------- приветствие /start ----------
    if act == "welcome":
        await state.clear()
        photo_mode = get_text("welcome_photo")
        photo_state = ("выключено (без фото)" if photo_mode == "-" else "загружено через админ-панель" if photo_mode
                       else f"стандартное ({os.path.basename(WELCOME_IMG)})" if WELCOME_IMG else "нет")
        custom = get_text("welcome_text")
        text_state = f"свой ({len(custom)} символов)" if custom else "стандартный"
        return await show(q, f"👋 Приветствие по команде /start\n\nФото: {photo_state}\nТекст: {text_state}\n\n"
                             "Предпросмотр покажет всё так, как увидит новый пользователь.",
                          kb_of([[btn("🖼 Сменить фото", "adm:wphoto"), btn("🚫 Без фото", "adm:wphoto_off")],
                                 [btn("↩️ Стандартное фото", "adm:wphoto_def")],
                                 [btn("✏️ Сменить текст", "adm:wtext"), btn("↩️ Стандартный текст", "adm:wtext_def")],
                                 [btn("👁 Предпросмотр", "adm:wprev")], back_row()]))
    if act == "wphoto":
        await state.set_state(Adm.welcome_photo)
        return await show(q, "Пришлите картинку для приветствия. Отправьте её как фото, не файлом.\n/cancel — отмена",
                          kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    if act in ("wphoto_off", "wphoto_def", "wtext_def"):
        if act == "wphoto_off":
            set_text("welcome_photo", "-")
        elif act == "wphoto_def":
            del_text("welcome_photo")
        else:
            del_text("welcome_text")
        return await show(q, "✅ Готово.", kb_of([[btn("👁 Предпросмотр", "adm:wprev")], [btn("⬅️ К приветствию", "adm:welcome")]]))
    if act == "wtext":
        await state.set_state(Adm.welcome_text)
        return await show(q, "Пришлите новый текст приветствия. Форматирование Telegram сохранится "
                             "(жирный, курсив, цитата, ссылки).\n\nАвтоподстановки, чтобы цифры менялись сами:\n"
                             f"{PLACEHOLDERS}\n\nДо 1024 символов текст уместится под фото одним сообщением, "
                             "длиннее: фото придёт отдельно, текст сразу под ним.\n/cancel — отмена",
                          kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    if act == "wprev":
        await send_welcome(q.message, q.from_user.id)
        return await q.message.answer("☝️ Так выглядит /start", reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))

    # ---------- бэкап ----------
    if act == "backup":
        path = os.path.join(DATA, "backup_copy.db")
        copy = sqlite3.connect(path)
        db.backup(copy)
        copy.close()
        try:
            if os.path.getsize(path) > 49 * 1024 * 1024:
                return await q.message.answer("База больше 49 МБ, Telegram не примет такой файл. "
                                              "Скопируйте archive.db вручную с компьютера.")
            await bot.send_document(q.message.chat.id, FSInputFile(path, filename=f"archive_{time.strftime('%Y%m%d_%H%M')}.db"),
                                    caption="💾 Копия базы. В ней личные архивы пользователей, храните её в безопасном месте.")
        finally:
            os.remove(path)


@dp.message(Adm.broadcast, IsAdmin())
async def bc_preview(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    n = len(audience_ids(data["aud"]))
    await state.update_data(chat_id=m.chat.id, msg_id=m.message_id)
    await bot.copy_message(m.chat.id, m.chat.id, m.message_id)  # предпросмотр
    await m.answer(f"Выше то, что увидят получатели. Отправить {n} пользователям?",
                   reply_markup=kb_of([[btn(f"✅ Отправить ({n})", "adm:bcgo")], [btn("❌ Отмена", "adm:menu")]]))


@dp.message(Adm.welcome_photo, IsAdmin())
async def set_welcome_photo(m: Message, state: FSMContext):
    if not m.photo:
        return await m.answer("Нужна именно картинка: отправьте её как фото (не файлом). Или /cancel.",
                              reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    set_text("welcome_photo", m.photo[-1].file_id)
    await state.clear()
    await m.answer("✅ Фото приветствия обновлено.",
                   reply_markup=kb_of([[btn("👁 Предпросмотр", "adm:wprev")], [btn("⬅️ К приветствию", "adm:welcome")]]))


@dp.message(Adm.welcome_text, IsAdmin())
async def set_welcome_text(m: Message, state: FSMContext):
    if not (m.text or m.caption):
        return await m.answer("Пришлите текстом. Или /cancel.", reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    text = m.html_text
    if len(text) > 3800:
        return await m.answer("Слишком длинно, сократите до 3800 символов.", reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    set_text("welcome_text", text)
    await state.clear()
    note = "" if len(text) <= 1024 else "\n\nТекст длиннее 1024 символов: фото и текст придут двумя сообщениями."
    await m.answer("✅ Текст приветствия обновлён." + note,
                   reply_markup=kb_of([[btn("👁 Предпросмотр", "adm:wprev")], [btn("⬅️ К приветствию", "adm:welcome")]]))


@dp.message(Adm.find_user, IsAdmin())
async def find_user(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    card = user_card(int(text)) if text.isdigit() else None
    if not card:
        return await m.answer("Не нашёл такого пользователя. Пришлите числовой ID или /cancel.", reply_markup=kb_of([back_row()]))
    await state.clear()
    await m.answer(card[0], reply_markup=card[1])


@dp.message(Adm.promo_params, IsAdmin())
async def promo_params(m: Message, state: FSMContext):
    parsed = parse_promo_args(m.text or "")
    if not parsed:
        return await m.answer("Не понял. Пример: 30 1 5 (дни, активаций, сколько кодов). Или /cancel.", reply_markup=kb_of([back_row()]))
    await state.clear()
    days, uses, count = parsed
    codes = create_promos(days, uses, count)
    await m.answer(f"Коды на {days} дн., активаций на код: {uses}\n\n" + "\n".join(codes),
                   reply_markup=kb_of([[btn("🎁 К промокодам", "adm:promo")], back_row()]))


@dp.message(Adm.setting, IsAdmin())
async def set_value(m: Message, state: FSMContext):
    data = await state.get_data()
    key = data.get("key")
    if key not in SETTING_LIMITS:  # состояние потерялось (например, после перезапуска бота)
        await state.clear()
        return await m.answer("Что-то пошло не так, откройте /admin и повторите.")
    text = (m.text or "").strip()
    lo, hi = SETTING_LIMITS[key]
    if not text.isdigit() or not lo <= int(text) <= hi:
        return await m.answer(f"Нужно целое число от {lo} до {hi}. Или /cancel.", reply_markup=kb_of([back_row()]))
    with db:
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, text))
    await state.clear()
    await m.answer(f"✅ «{SETTING_NAMES[key]}» теперь {text}.", reply_markup=kb_of([[btn("⚙️ К настройкам", "adm:cfg")], back_row()]))


async def setup_commands(bot: Bot):
    """Список команд: появляется кнопкой «Меню» рядом со строкой ввода."""
    user_cmds = [BotCommand(command="start", description="🏠 Главное меню"),
                 BotCommand(command="history", description="🗂 Архив переписок"),
                 BotCommand(command="buy", description="⭐ Оплатить доступ"),
                 BotCommand(command="promo", description="🎁 Ввести промокод"),
                 BotCommand(command="paysupport", description="💬 Вопросы по оплате")]
    await bot.set_my_commands(user_cmds)
    if ADMIN_ID is not None:  # у владельца в меню есть ещё админ-команды
        await bot.set_my_commands(user_cmds + [BotCommand(command="admin", description="🛠 Админ-панель"),
                                               BotCommand(command="myid", description="🆔 Мой Telegram ID")],
                                  scope=BotCommandScopeChat(chat_id=ADMIN_ID))


async def main():
    logging.basicConfig(level=logging.INFO)
    print("1/3 Файл запущен, читаю token.txt...")
    token = read_setting("BOT_TOKEN", "token.txt")
    if not token:
        raise SystemExit("Не найден token.txt рядом с bot.py или он пустой.")
    if ":" not in token or " " in token:
        raise SystemExit("В token.txt должен быть токен от @BotFather (вид 1234567890:AAAbbb...). Сейчас там что-то другое.")
    print(f"2/3 Токен найден. Прокси: {PROXY or 'нет'}. Подключаюсь к Telegram...")
    if PROXY and not check_proxy():
        raise SystemExit(1)
    session = AiohttpSession(proxy=PROXY) if PROXY else AiohttpSession()
    bot = Bot(token, session=session)
    try:
        me = await bot.get_me()
        try:
            await setup_commands(bot)
        except Exception as e:
            print(f"Не удалось обновить меню команд: {e}")
        print(f"3/3 Готово! Бот @{me.username} работает. Не закрывайте это окно.")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except Exception as e:
        print(f"ОШИБКА: {type(e).__name__}: {e}")
        raise
    finally:
        await bot.session.close()
        print("Бот остановлен.")


if __name__ == "__main__":
    asyncio.run(main())
