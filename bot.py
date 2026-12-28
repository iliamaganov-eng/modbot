import asyncio
import json
import logging
import os
from datetime import timedelta
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import ChatMemberUpdated, ChatPermissions, Message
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
        return "рекламная ссылка"
    if message.forward_origin and message.forward_origin.type == "channel":
        return "пересылка из канала"
    if SPAM_RE.search(text):
        return "спам"
    if has_bad_word(text, exact, prefixes):
        return "оскорбление"
    # Фото из одного альбома и правки не считаем флудом
    if not is_edit and not message.media_group_id:
        user = message.sender_chat or message.from_user
        reason = tracker.check(message.chat.id, user.id, text)
        if reason:
            return reason
    return None


@dp.message(Command("unwarn"))
async def unwarn(message: Message, bot: Bot):
    """Админ отвечает /unwarn на сообщение участника: сброс предупреждений и мута."""
    target = message.reply_to_message
    if not await is_admin(message, bot) or not target or not target.from_user:
        return
    warns.pop(f"{message.chat.id}:{target.from_user.id}", None)
    save_warns()
    chat = await bot.get_chat(message.chat.id)
    await bot.restrict_chat_member(message.chat.id, target.from_user.id, permissions=chat.permissions)
    await message.answer("Предупреждения сняты.")


@dp.message(F.chat.type.in_({"group", "supergroup"}))
@dp.edited_message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message, bot: Bot):
    if await is_admin(message, bot):
        return
    reason = await find_violation(message, is_edit=message.edit_date is not None)
    if not reason:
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
    note = f"{user.full_name}, ваше сообщение было удалено: {reason}. Предупреждение {warns[key]}/{MAX_WARNS}."

    if warns[key] >= MAX_WARNS:
        try:
            await bot.restrict_chat_member(
                message.chat.id, user.id,
                permissions=ChatPermissions(can_send_messages=False), until_date=MUTE_FOR,
            )
            note = f"{user.full_name} был отстранен от общения с внешним миромна на 1 час: {MAX_WARNS} нарушения."
            warns[key] = 0
        except Exception:
            logging.exception("Не удалось выдать мут")
    save_warns()
    await message.answer(note, parse_mode=None)

@dp.chat_member()
async def manual_unblock(event: ChatMemberUpdated, bot: Bot):
    # Свои действия пропускаем: на /unwarn бот уже отвечает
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
    warns.pop(f"{event.chat.id}:{user.id}", None)
    save_warns()
    action = "разблокирован" if unbanned else "снова может писать"
    await bot.send_message(event.chat.id, f"✅ {user.full_name} {action}.")

async def main():
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Создайте файл .env по образцу .env.example")
    await dp.start_polling(Bot(TOKEN))


if __name__ == "__main__":
    asyncio.run(main())
