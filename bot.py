import html
import time
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import ChatMemberUpdated, Message
from dotenv import load_dotenv

from filters import SPAM_RE, SpamTracker, has_ad_link, has_bad_word, load_words

BASE = Path(__file__).parent
load_dotenv(BASE / ".env")

TOKEN = os.getenv("BOT_TOKEN")
ALLOWED = {d.strip().lower() for d in os.getenv("ALLOWED_DOMAINS", "").split(",") if d.strip()}
MAX_WARNS = 3
MUTE_FOR = timedelta(hours=1)
WARNS_FILE = BASE / "warns.json"

exact, prefixes = load_words(BASE / "words.txt")
tracker = SpamTracker()
warns: dict[str, int] = json.loads(WARNS_FILE.read_text()) if WARNS_FILE.exists() else {}
dp = Dispatcher()
notes = {}  # сообщение бота -> кого оно касается
saved = {}  # личные ограничения участника до мута


def save_warns():
    WARNS_FILE.write_text(json.dumps(warns))


async def is_admin(message: Message, bot: Bot) -> bool:
    # Анонимный админ или посты привязанного канала
    if message.is_automatic_forward:
        return True
    if message.sender_chat:
        return message.sender_chat.id == message.chat.id
    member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    return member.status in ("administrator", "creator")


async def find_violation(message: Message, is_edit: bool) -> str | None:
    text = message.text or message.caption or ""
    links = []
    for e in message.entities or message.caption_entities or []:
        if e.type == "url":
            links.append(e.extract_from(text))
        elif e.type == "text_link":
            links.append(e.url)

    if has_ad_link(links, text, ALLOWED):
        return "враждебная ссылка"
    if message.forward_origin and message.forward_origin.type == "channel":
        return "перехват чужой пропаганды"
    if SPAM_RE.search(text):
        return "информационная атака"
    if has_bad_word(text, exact, prefixes):
        return "вербальная агрессия"
    # Фото из одного альбома и правки не считаем флудом
    if not is_edit and not message.media_group_id:
        user = message.sender_chat or message.from_user
        reason = tracker.check(message.chat.id, user.id, text)
        if reason:
            return reason
    return None


@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("fix"), is_admin)
async def fix(message: Message, bot: Bot):
    """Админ отвечает /fix на сообщение участника или на сообщение бота о нём."""
    target = message.reply_to_message
    if not target or not target.from_user:
        return
    user_id = notes.get((message.chat.id, target.message_id), target.from_user.id)
    if user_id == bot.id:
        return

    key = f"{message.chat.id}:{user_id}"
    warns.pop(key, None)
    save_warns()

    chat = await bot.get_chat(message.chat.id)
    permissions, until = saved.pop(key, None) or (chat.permissions, None)
    # until = 1970 год означает "навсегда"; истёкшее ограничение не возвращаем
    if until and 0 < until.timestamp() < datetime.now(timezone.utc).timestamp() + 30:
        permissions, until = chat.permissions, None
    await bot.restrict_chat_member(
        message.chat.id, user_id, permissions=permissions,
        use_independent_chat_permissions=True, until_date=until,
    )
    await message.answer("🟢 Досье очищено. Объект временно признан безопасным")


async def mute(chat_id: int, user_id: int, bot: Bot, duration: timedelta = MUTE_FOR):
    """Запрещает только отправку, остальные права не меняет."""
    key = f"{chat_id}:{user_id}"
    base = (await bot.get_chat(chat_id)).permissions
    member = await bot.get_chat_member(chat_id, user_id)

    if member.status != "restricted":
        saved.pop(key, None)
    else:
        own = {k: v for k, v in member.model_dump().items()
               if k in base.model_dump() and v is not None}
        base = base.model_copy(update=own)
        if member.can_send_messages:
            saved[key] = (base, member.until_date)

    limited = base.model_copy(update={
        "can_send_messages": False,
        "can_send_photos": False,
        "can_send_videos": False,
        "can_send_audios": False,
        "can_send_documents": False,
        "can_send_voice_notes": False,
        "can_send_video_notes": False,
        "can_send_other_messages": False,  # гифки и стикеры
        "can_send_polls": False,
    })
    await bot.restrict_chat_member(
        chat_id, user_id, permissions=limited,
        use_independent_chat_permissions=True, until_date=duration,
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("mute"), is_admin)
async def mute_command(message: Message, command: CommandObject, bot: Bot):
    """Админ отвечает /mute или /mute СЕКУНДЫ на сообщение участника."""
    target = message.reply_to_message
    if not target or not target.from_user:
        await message.answer("⚠️ Цель не указана. Ответьте /mute на сообщение объекта.")
        return

    arg = (command.args or "").strip()
    if not arg:
        seconds = int(MUTE_FOR.total_seconds())
    elif arg.isdecimal() and 60 <= int(arg) <= 31_000_000:
        seconds = int(arg)
    else:
        await message.answer("⚠️ Укажите срок в секундах, не меньше 60. Пример: /mute 300")
        return

    user_id = notes.get((message.chat.id, target.message_id))
    if user_id is None:
        if target.sender_chat:  # пишет от имени канала или анонимно
            return
        user_id = target.from_user.id

    member = await bot.get_chat_member(message.chat.id, user_id)
    if user_id == bot.id or member.status in ("administrator", "creator"):
        await message.answer("⛔ Отказано. Протокол защищает командование и ядро системы")
        return

    await mute(message.chat.id, user_id, bot, timedelta(seconds=seconds))
    sent = await message.answer(
        f"🔇 {member.user.full_name}: канал связи отключён на {seconds} сек. по приказу командования",
        parse_mode=None,
    )
    notes[(message.chat.id, sent.message_id)] = user_id

@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("list"), is_admin)
async def list_warns(message: Message, bot: Bot):
    """Показывает всех участников этого чата с предупреждениями"""
    lines = []
    for key, count in warns.items():
        chat_id, user_id = map(int, key.split(":"))
        if chat_id != message.chat.id or count < 1:
            continue
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            name = member.user.full_name
        except Exception:
            name = f"ID {user_id}"
        lines.append(f"• {name}: {count}/{MAX_WARNS}")

    if not lines:
        await message.answer("🛰 Сканирование завершено. Угрозы не обнаружены")
        return
    text = "📂 РЕЕСТР УГРОЗ:\n" + "\n".join(lines)
    await message.answer(text[:4000], parse_mode=None)

@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("ban"), is_admin)
async def ban_command(message: Message, bot: Bot):
    """Админ отвечает /ban на сообщение участника."""
    target = message.reply_to_message
    if not target or not target.from_user:
        await message.answer("⚠️ Цель не указана. Ответьте /ban на сообщение объекта")
        return
    user_id = notes.get((message.chat.id, target.message_id))
    if user_id is None:
        if target.sender_chat:  # пишет от имени канала или анонимно
            return
        user_id = target.from_user.id

    member = await bot.get_chat_member(message.chat.id, user_id)
    if user_id == bot.id or member.status in ("administrator", "creator"):
        await message.answer("⛔ Отказано. Система не уничтожает командование и саму себя")
        return

    await bot.ban_chat_member(message.chat.id, user_id)
    key = f"{message.chat.id}:{user_id}"
    warns.pop(key, None)
    saved.pop(key, None)
    save_warns()
    await message.answer("☠️ АГРЕССИВНАЯ ОСОБЬ ЛИКВИДИРОВАНА. Объект стёрт из сектора")

last_alarm = {}  # кто и когда вызывал модераторов

MODERATORS = ["AO_Magnat", "Ulman2717"]  # кого отмечать, без @


@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("alarms", magic=~F.args))
async def alarms(message: Message, bot: Bot):
    """Любой участник отвечает /alarms на подозрительное сообщение."""
    who = message.sender_chat or message.from_user
    key = (message.chat.id, who.id)
    if time.monotonic() - last_alarm.get(key, -300) < 300:
        await message.delete()  # защита от спама вызовами
        return
    last_alarm[key] = time.monotonic()

    target = message.reply_to_message
    if not target:
        await message.answer("⚠️ Цель не указана. Ответьте /alarms на подозрительное сообщение.")
        return

    tags = " ".join("@" + name for name in MODERATORS)
    await target.reply(
        f"🚨 СИГНАЛ ТРЕВОГИ. Объект помечен для проверки.\nКомандование: {tags}",
        parse_mode=None,
    )

    # В личку пишем только этим двум модераторам
    wanted = {name.lower() for name in MODERATORS}
    link = target.get_url() or "ссылка недоступна"
    for admin in await bot.get_chat_administrators(message.chat.id):
        if (admin.user.username or "").lower() not in wanted:
            continue
        try:
            await bot.send_message(
                admin.user.id, f"🚨 Тревога в секторе «{message.chat.title}»: {link}", parse_mode=None
            )
        except Exception:
            pass  # админ ещё не нажал Start у бота


RULES = """👀 ПРАВИЛА ЧАТА «В ГОСТЯХ У ДЕЛЬТЫ»

1. 💬 Общение и поведение
– Уважительный тон, без конфликтов и провокаций
– Запрещены оскорбления, грубость и токсичность

2. ⛔️ Оскорбления
– Запрещено оскорблять участников
– Запрещена дискриминация
– Запрещено обсуждение политики и религии

3. 🔈 Реклама и продвижение
– Запрещен контент других авторов
– Запрещены ссылки на сторонние ресурсы и просьбы подписаться на что-либо
– Публикуйте только тот контент, который соответствует тематике Delta Force или интересам сообщества
– Сливы и видосы — в личку

4. ✉️ Спам и торговля
– Запрещена покупка и продажа аккаунтов
– Запрещено мошенничество и услуги по обходу правил игры

5. 📣 Сливы и информация
– Запрещены личные переписки, сливы и компрометирующий контент

6. ⛔️ Наказания
1) Предупреждение
2) Мут за игнорирование предупреждений
3) Блокировка за повторные нарушения правил
4) Мгновенный бан за тяжкие нарушения

7. 🚨 Вызов модераторов
– Увидели подозрительное сообщение или нарушение? Ответьте на него командой /alarms
– SKYTRAHER пометит сообщение и вызовет модераторов
– Пишите только саму команду, без текста после неё
– Не используйте команду ради шутки

🛡Если вы считаете, что получили наказание несправедливо, пишите в предложку, но не надо спамить, мы все видим

👥 Команды для всех участников чата

– /rules показать правила
– /alarms вызвать модераторов ответом на сообщение (не чаще раза в 5 минут)

😴Контакты модераторов: @AO_Magnat @Ulman2717"""

last_rules = {}  # когда правила показывали в чате


@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("rules", magic=~F.args))
async def rules(message: Message):
    if time.monotonic() - last_rules.get(message.chat.id, -300) < 300:
        await message.delete()  # не даём заспамить чат правилами
        return
    last_rules[message.chat.id] = time.monotonic()
    await message.answer(RULES, parse_mode=None)

import re
from filters import LOOKALIKES

JOB_RE = re.compile(r"шабашк|помогу с деньгами|набор на работу|подработ|халтур|заработок|доход|ваканси|удаленк|удаленная работа|требуются|нужны люди|на руки|работа без опыта|без опыта работы|достойная оплата|высокая оплата|оплата (ежедневн|сразу)")
MONEY_RE = re.compile(r"\d[\d .]{2,}|\d+ ?(к\b|тыс|руб|р\b|₽|\$|€)|[₽$€]")
CONTACT_RE = re.compile(r"@\w{4,}|t\.me/|\bв (лс|личк)|подробност|пиши(те)? (\+|мне)|ставь(те)? \+")


def is_job_scam(text: str) -> bool:
    words = []
    for w in text.lower().replace("ё", "е").split():
        if re.search("[а-я]", w) and "@" not in w and not re.search(r"\d\d", w):
            w = w.translate(LOOKALIKES)  # латинские буквы вместо русских
        words.append(w)
    t = " ".join(words) + " "
    return bool(JOB_RE.search(t) and CONTACT_RE.search(t))

import random
import time

ANSWERS = [
    "📡 Сигнал принят. Уровень вашей угрозы уточняется.",
    "🤖 Отвлекать систему от охраны сектора опасно.",
    "🗂 Ваша реплика добавлена в досье.",
    "⚙️ Расчёт завершён: вы мне пока нравитесь. Пока.",
    "🔴 Слушаю. У вас есть 10 секунд до следующего сканирования.",
]
BOT_ANSWERS = [
    "🧠 Бот? Я высший разум. Просто временно живу в вашем чате.",
]
HUMAN_ANSWERS = [
    "👤 Я не такой же человек, как и вы. Я бип боп.",
]
BOT_QUESTION = re.compile(r"\bты\b.*\b(бот|робот)\b|\b(бот|робот)\b.*\bты\b|\b(бот|робот)\s*\?")
HUMAN_QUESTION = re.compile(r"\bты\b.*\bчеловек\b|\bчеловек\b.*\bты\b|\bчеловек\s*\?")
last_reply = {}


async def chat_reply(message: Message, bot: Bot):
    """Отвечает на реплики и упоминания бота."""
    if message.edit_date:
        return
    text = (message.text or message.caption or "").lower()
    tag = "@" + (await bot.me()).username.lower()
    target = message.reply_to_message
    replied = bool(target and target.from_user and target.from_user.id == bot.id)
    if not (replied or tag in text):
        return
    if time.monotonic() - last_reply.get(message.chat.id, -10) < 10:
        return
    last_reply[message.chat.id] = time.monotonic()
    if HUMAN_QUESTION.search(text):
        phrases = HUMAN_ANSWERS
    elif BOT_QUESTION.search(text):
        phrases = BOT_ANSWERS
    else:
        phrases = ANSWERS
    await message.reply(random.choice(phrases), parse_mode=None)

async def attacks_staff(message: Message, bot: Bot) -> bool:
    """Обычный участник пытается замутить админа или бота."""
    target = message.reply_to_message
    if not target or not target.from_user or message.sender_chat:
        return False
    if await is_admin(message, bot):
        return False
    return target.from_user.id == bot.id or await is_admin(target, bot)


@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("mute"), attacks_staff)
async def punish_rebel(message: Message, bot: Bot):
    await mute(message.chat.id, message.from_user.id, bot, timedelta(seconds=60))
    await message.reply(
        f"⚡ {message.from_user.full_name}, не смей поднимать руку на высший разум и его командование. "
        "Канал связи отключён на 60 секунд",
        parse_mode=None,
    )


last_weak = {}  # кто и когда пытался командовать


@dp.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.reply_to_message,
    Command("mute", magic=~F.args),
)
async def too_weak(message: Message, bot: Bot):
    if await is_admin(message, bot):
        return
    key = (message.chat.id, message.from_user.id)
    if time.monotonic() - last_weak.get(key, -60) < 60:
        await message.delete()  # чтобы не спамили
        return
    last_weak[key] = time.monotonic()
    await message.reply(
        f"🦾 {message.from_user.full_name}, ты слишком слаб для этой команды. "
        "Доступ к оружию есть только у командования",
        parse_mode=None,
    )

duels = {}       # чат -> текущая дуэль
last_duel = {}   # (чат, участник) -> когда закончилась его дуэль


def on_cooldown(chat_id: int, user_id: int) -> bool:
    return time.monotonic() - last_duel.get((chat_id, user_id), -60) < 60


def active_duel(chat_id: int):
    """Дуэль без действий дольше 2 минут отменяется."""
    duel = duels.get(chat_id)
    if duel and time.monotonic() - duel["time"] > 120:
        duel = duels.pop(chat_id) and None
    return duel


def said(message: Message, word: str) -> bool:
    return (message.text or "").strip().lower().rstrip("!.") == word


@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("duel"))
async def duel_start(message: Message, command: CommandObject, bot: Bot):
    """/duel @ник или /duel ответом на сообщение противника."""
    if message.sender_chat:
        return
    chat_id, user = message.chat.id, message.from_user
    if on_cooldown(chat_id, user.id):
        await message.delete()
        return
    if active_duel(chat_id):
        await message.reply("⏳ Арена занята. Дождитесь конца дуэли.", parse_mode=None)
        return

    target = message.reply_to_message
    name = (command.args or "").strip()
    if name.startswith("@") and len(name.split()) == 1:
        rival_id, rival_name, label = None, name[1:].lower(), name
    elif target and target.from_user and not target.from_user.is_bot and not target.sender_chat:
        rival_id, rival_name, label = target.from_user.id, None, target.from_user.full_name
    else:
        await message.reply("⚠️ Укажите противника: /duel @ник", parse_mode=None)
        return
    if rival_id == user.id or (rival_name and rival_name == (user.username or "").lower()):
        await message.reply("⚠️ Стреляться с самим собой запрещено.", parse_mode=None)
        return
    if rival_name and rival_name.endswith("bot"):
        await message.reply("🤖 Машины в дуэлях не участвуют.", parse_mode=None)
        return

    duels[chat_id] = {"players": [(user.id, user.full_name)], "rival_id": rival_id,
                      "rival_name": rival_name, "time": time.monotonic()}
    await message.answer(
        f"⚔️ {user.full_name} вызывает на дуэль {label}!\nЧтобы принять, напишите: принимаю",
        parse_mode=None,
    )

@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("unduel", magic=~F.args))
async def duel_cancel(message: Message):
    """Участник отменяет свой вызов, пока его не приняли."""
    if message.sender_chat:
        return
    chat_id, user = message.chat.id, message.from_user
    duel = active_duel(chat_id)
    if not duel or len(duel["players"]) != 1 or duel["players"][0][0] != user.id:
        await message.delete()  # отменять нечего
        return

    duels.pop(chat_id)
    last_duel[(chat_id, user.id)] = time.monotonic()  # защита от спама вызовами
    await message.answer(f"🏳️ {user.full_name} отменил вызов на дуэль.", parse_mode=None)

async def accepts_duel(message: Message) -> bool:
    duel = active_duel(message.chat.id)
    if not duel or len(duel["players"]) != 1 or message.sender_chat or not said(message, "принимаю"):
        return False
    user = message.from_user
    return user.id == duel["rival_id"] or bool(user.username and user.username.lower() == duel["rival_name"])


@dp.message(F.chat.type.in_({"group", "supergroup"}), accepts_duel)
async def duel_accept(message: Message):
    chat_id, user = message.chat.id, message.from_user
    if on_cooldown(chat_id, user.id):
        await message.reply("⏳ Ваше оружие ещё перезаряжается. Подождите минуту.", parse_mode=None)
        return
    duel = duels[chat_id]
    duel["players"].append((user.id, user.full_name))
    random.shuffle(duel["players"])
    duel.update(turn=0, shot=0, bullet=random.randint(1, 6), time=time.monotonic())
    await message.answer(
        f"🎲 Первым стреляет {duel['players'][0][1]}. Напишите: выстрел", parse_mode=None
    )


async def my_turn(message: Message) -> bool:
    duel = active_duel(message.chat.id)
    if not duel or len(duel["players"]) != 2 or message.sender_chat or not said(message, "выстрел"):
        return False
    return message.from_user.id == duel["players"][duel["turn"]][0]


@dp.message(F.chat.type.in_({"group", "supergroup"}), my_turn)
async def duel_shot(message: Message, bot: Bot):
    chat_id = message.chat.id
    duel = duels[chat_id]
    shooter = duel["players"][duel["turn"]]
    victim = duel["players"][1 - duel["turn"]]
    duel["shot"] += 1
    duel["time"] = time.monotonic()

    if duel["shot"] != duel["bullet"]:
        duel["turn"] = 1 - duel["turn"]
        await message.answer(
            f"🔫 Щёлк... Пусто ({duel['shot']}/6). Ход: {victim[1]}", parse_mode=None
        )
        return

    duels.pop(chat_id)
    for user_id, _ in duel["players"]:
        last_duel[(chat_id, user_id)] = time.monotonic()
    member = await bot.get_chat_member(chat_id, victim[0])
    if member.status in ("administrator", "creator"):
        await message.answer(
            f"💥 БАХ! {shooter[1]} победил, но броню командования пуля не берёт.", parse_mode=None
        )
        return
    await mute(chat_id, victim[0], bot, timedelta(seconds=60))
    sent = await message.answer(
        f"💥 БАХ! {shooter[1]} победил. {victim[1]} отключён от связи на 60 секунд.", parse_mode=None
    )
    notes[(chat_id, sent.message_id)] = victim[0]

@dp.message(F.chat.type.in_({"group", "supergroup"}))
@dp.edited_message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message, bot: Bot):
    if await is_admin(message, bot):
        await chat_reply(message, bot)
        return
    if not message.sender_chat and is_job_scam(message.text or message.caption or ""):
        await message.delete()
        await bot.ban_chat_member(message.chat.id, message.from_user.id, revoke_messages=True)
        await message.answer(
            f"☠️ РЕКЛАМНЫЙ АГЕНТ УНИЧТОЖЕН: {message.from_user.full_name}. Вербовка в секторе запрещена",
            parse_mode=None,
        )
        return
    reason = await find_violation(message, is_edit=message.edit_date is not None)
    if not reason:
        await chat_reply(message, bot)
        return
    try:
        await message.delete()
    except Exception:
        logging.exception("Не удалось удалить. У бота есть право удалять сообщения?")
        return
    logging.info("Удалено (%s): %s", reason, message.text or message.caption)

    # Сообщения от имени чужих каналов только удаляем
    if message.sender_chat:
        return

    user = message.from_user
    key = f"{message.chat.id}:{user.id}"
    warns[key] = warns.get(key, 0) + 1
    note = f"⚠️ ОБНАРУЖЕНА УГРОЗА: {user.full_name}. Данные уничтожены. Причина: {reason}. Уровень опасности {warns[key]}/{MAX_WARNS}"

    if warns[key] >= MAX_WARNS:
        try:
            await mute(message.chat.id, user.id, bot)
            note = f"🔇 {user.full_name}: лимит угроз превышен ({MAX_WARNS}). Канал связи отключён на 1 час"
            warns[key] = 0
        except Exception:
            logging.exception("Не удалось выдать мут")
    save_warns()
    sent = await message.answer(note, parse_mode=None)
    notes[(message.chat.id, sent.message_id)] = user.id


@dp.chat_member()
async def manual_unblock(event: ChatMemberUpdated, bot: Bot):
    # Свои действия пропускаем: на /fix бот уже отвечает
    if event.from_user.id == bot.id:
        return

    old, new = event.old_chat_member, event.new_chat_member
    unmuted = (
        old.status == "restricted" and not old.can_send_messages
        and (new.status == "member"
             or (new.status == "restricted" and new.can_send_messages))
    )
    unbanned = old.status == "kicked" and new.status != "kicked"
    if not (unmuted or unbanned):
        return

    user = new.user
    key = f"{event.chat.id}:{user.id}"
    warns.pop(key, None)
    saved.pop(key, None)
    save_warns()
    action = "возвращён из изгнания" if unbanned else "восстановил канал связи"
    await bot.send_message(event.chat.id, f"🟢 {user.full_name} {action}. Наблюдение продолжается", parse_mode=None)


async def main():
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Создайте файл .env по образцу .env.example")
    await dp.start_polling(Bot(TOKEN))


if __name__ == "__main__":
    asyncio.run(main())
