"""Запуск Звёздыча: python -m zvezdych.main"""
import asyncio
import logging
import sys
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import BotCommand, BotCommandScopeChat, Message

from . import config
from .admin import Admin
from .db import Database
from .drops import ChatDrops
from .gifter import gifter
from .giveaways import Giveaways
from .broadcast import Broadcasts
from .checkpage import Telegraph
from .posts import Posts
from .raffles import Raffles
from .tasks import Tasks

log = logging.getLogger("zvezdych")


class Notifier:
    """Личные сообщения владельцам (тревоги: кончились звёзды на релеере и т.п.)."""

    def __init__(self, bot: Bot):
        self.bot = bot

    async def dm(self, uid: int, text: str) -> None:
        await self.bot.send_message(uid, text, parse_mode="HTML")


class Admins:
    """Админы чата - кэш на 5 минут (их сообщения не участвуют, если не включено «админы тоже»)."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.ids: set[int] = set()
        self.chat = None
        self.at = 0.0

    async def has(self, chat_id: int, user_id: int) -> bool:
        if self.chat != chat_id or time.time() - self.at > 300:
            try:
                admins = await self.bot.get_chat_administrators(chat_id)
                self.ids = {a.user.id for a in admins}
                self.chat, self.at = chat_id, time.time()
            except Exception as e:  # noqa: BLE001
                log.info("chat admins: %s", type(e).__name__)
        return user_id in self.ids


def group_router(drops: ChatDrops, bot: Bot, is_banned=lambda uid: False) -> Router:
    r = Router(name="group")
    admins = Admins(bot)
    groups = F.chat.type.in_({"group", "supergroup"})

    @r.message(groups, F.text.regexp(r"^/bind(@\w+)?\s*$"))
    async def bind(message: Message) -> None:
        u = message.from_user
        if not u or u.id not in config.OWNER_IDS:
            return
        await drops.bind_chat(message.chat.id, message.chat.title or "", message.chat.username)
        me = await bot.me()
        try:
            member = await bot.get_chat_member(message.chat.id, me.id)
            is_admin = member.status in ("administrator", "creator")
        except Exception:  # noqa: BLE001
            is_admin = False
        text = "⭐ Звёздыч подключён к этому чату."
        if not is_admin:
            text += ("\n⚠️ Сделай меня админом (с правом закреплять сообщения) — иначе я не вижу все сообщения "
                     "и не смогу закреплять посты о выигрыше.")
        text += "\nНастройки — в личке бота: /admin"
        await message.reply(text)

    @r.message(groups, F.migrate_to_chat_id)
    async def migrated(message: Message) -> None:
        # группа стала супергруппой - у неё новый id
        if message.chat.id == drops._chat_id():
            await drops.bind_chat(message.migrate_to_chat_id, drops.chat.get("title") or "", None)

    @r.message(groups)
    async def chat_message(message: Message) -> None:
        if message.chat.id != drops._chat_id():
            return
        u = message.from_user
        if u and is_banned(u.id):                        # забаненный не участвует в чат-дропе
            return
        admin = bool(u) and await admins.has(message.chat.id, u.id)
        await drops.on_message(message, admin=admin)

    return r


async def setup_commands(bot: Bot) -> None:
    try:
        await bot.set_my_commands([BotCommand(command="start", description="Задания, баланс и подарки")])
        for uid in config.OWNER_IDS:
            await bot.set_my_commands([
                BotCommand(command="admin", description="Админка"),
                BotCommand(command="tasks", description="Задания и баланс (как видят участники)"),
                BotCommand(command="droppost", description="Текст поста о выигрыше"),
                BotCommand(command="dropbutton", description="Текст кнопки под постом"),
                BotCommand(command="cancel", description="Отменить ввод"),
            ], scope=BotCommandScopeChat(chat_id=uid))
    except Exception as e:  # noqa: BLE001 - владелец ещё не писал боту
        log.info("bot commands: %s", type(e).__name__)


async def main() -> None:
    logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    if not config.BOT_TOKEN:
        sys.exit("Нет BOT_TOKEN в .env")
    if not config.OWNER_IDS:
        sys.exit("Нет OWNER_IDS в .env - кто будет управлять ботом?")

    db = Database()
    await db.connect()
    bot = Bot(config.BOT_TOKEN)
    drops = ChatDrops(db, bot, Notifier(bot), owner_ids=lambda: config.OWNER_IDS)
    await drops.load()
    giveaways = Giveaways(db, Notifier(bot))
    raffles = Raffles(db, bot, giveaways, Notifier(bot), Telegraph(db))
    bot_username = (await bot.me()).username
    raffles.username = bot_username                     # кнопка «Участвовать» ведёт в бота через /start
    tasks = Tasks(db, bot, giveaways, Notifier(bot), chat_id=drops._chat_id)
    tasks.username = bot_username
    tasks.owner_ids = lambda: config.OWNER_IDS
    await tasks.load()
    giveaways.is_banned = raffles.is_banned = tasks.is_banned

    async def after_join(message: Message, user) -> None:   # после участия в розыгрыше - меню заданий
        await tasks.touch(user)
        await tasks.send_home(message, user)
    raffles.after_join = after_join
    broadcasts = Broadcasts(db, bot)
    posts = Posts(db, bot)
    if config.CHAT and not drops._chat_id():
        try:
            chat = await bot.get_chat(int(config.CHAT) if config.CHAT.lstrip("-").isdigit() else config.CHAT)
            await drops.bind_chat(chat.id, chat.title or "", chat.username)
        except Exception as e:  # noqa: BLE001
            log.warning("CHAT из .env не найден (%s) - привяжите чат командой /bind", type(e).__name__)

    dp = Dispatcher()
    dp.include_router(drops.router())                    # /droppost, /dropbutton
    dp.include_router(raffles.router())                  # /start rf<id> - участие в розыгрыше, для всех
    dp.include_router(tasks.router(lambda uid: uid in config.OWNER_IDS))   # /start, задания, обмен - для всех
    dp.include_router(Admin(drops, giveaways, lambda: config.OWNER_IDS, raffles, tasks, broadcasts, posts).router())
    dp.include_router(group_router(drops, bot, tasks.is_banned))

    sender = asyncio.create_task(drops.run())
    await giveaways.load()                              # незаконченные раздачи продолжаются
    raffle_task = asyncio.create_task(raffles.run())    # итоги по времени, счётчик участников
    ref_task = asyncio.create_task(tasks.run())         # повторная проверка профилей приглашённых
    await broadcasts.load()                             # незаконченная рассылка продолжается
    posts_task = asyncio.create_task(posts.run())       # запланированные посты в канал
    await setup_commands(bot)
    me = await bot.me()
    log.info("Звёздыч запущен: @%s, чат %s", me.username, drops._chat_id() or "не привязан")
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        sender.cancel()
        raffle_task.cancel()
        ref_task.cancel()
        posts_task.cancel()
        await gifter.close()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
