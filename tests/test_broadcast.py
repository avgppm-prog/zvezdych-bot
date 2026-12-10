"""Рассылка: кому, копия сообщения с кнопкой, «подождите» от Telegram, заблокировавшие, остановка, перезапуск."""
import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

from test_raffles import SettingsDB
from zvezdych import broadcast as bc
from zvezdych.errors import ApiError

NOW = 1_765_000_000


@pytest.fixture(autouse=True)
def fake_aiogram(monkeypatch):
    t = types.ModuleType("aiogram.types")
    t.InlineKeyboardButton = lambda **k: k
    t.InlineKeyboardMarkup = lambda **k: k
    monkeypatch.setitem(sys.modules, "aiogram", types.ModuleType("aiogram"))
    monkeypatch.setitem(sys.modules, "aiogram.types", t)


class RetryAfter(Exception):
    def __init__(self, s):
        super().__init__("Too Many Requests")
        self.retry_after = s


class TelegramForbiddenError(Exception):
    pass


class Bot:
    def __init__(self):
        self.copies, self.status = [], []
        self.fail = {}

    async def copy_message(self, chat_id, from_chat_id, message_id, reply_markup=None):
        errs = self.fail.get(chat_id)
        if errs:
            raise errs.pop(0)
        self.copies.append((chat_id, from_chat_id, message_id, reply_markup))

    async def send_message(self, chat_id, text, **kw):
        bot = self

        class Msg:
            async def edit_text(self, t, **k):
                bot.status.append(t)
        bot.status.append(text)
        return Msg()


@pytest.fixture
def env():
    sleeps = []

    async def sleep(s):
        sleeps.append(s)
    db, bot = SettingsDB(), Bot()
    return SimpleNamespace(db=db, bot=bot, sleeps=sleeps, b=bc.Broadcasts(db, bot, sleep=sleep))


def run(coro):
    return asyncio.run(coro)


async def users(db, spec):
    for uid, created, balance, blocked in spec:
        await db.run("INSERT INTO users(user_id, name, created_at, balance, blocked) VALUES (?, ?, ?, ?, ?)",
                     (uid, f"U{uid}", created, balance, blocked))


def test_audiences(env):
    async def go():
        await users(env.db, [(1, NOW - 90 * 86400, 0, 0), (2, NOW - 90 * 86400, 5, 0), (3, NOW - 86400, 0, 0),
                             (4, NOW - 90 * 86400, 9, 1), (5, NOW - 90 * 86400, 0, 0)])
        await env.db.run("INSERT INTO task_done(task_id, user_id, at) VALUES (1, 1, ?)", (NOW - 3600,))
        await env.db.run("INSERT INTO raffle_members(raffle_id, user_id, joined_at) VALUES (1, 5, ?)", (NOW - 30 * 86400,))
        return [await env.b.audience(k, NOW) for k in ("all", "active", "balance")]
    assert run(go()) == [[1, 2, 3, 5], [1, 3], [2]]               # 4 заблокировал бота


def test_send_with_button_retry_and_blocked(env):
    async def go():
        await users(env.db, [(i, NOW, 0, 0) for i in (1, 2, 3, 4)])
        env.bot.fail = {2: [RetryAfter(7)], 3: [TelegramForbiddenError("Forbidden: bot was blocked by the user")],
                        4: [Exception("Bad Request: chat not found")]}
        bid = await env.b.create({"from_chat": 99, "message_id": 555, "audience": "all", "button_text": "🎁 Забрать",
                                  "button_url": "https://t.me/zv"}, owner_id=99)
        await env.b.task
        return bid, await env.b.progress(bid), await env.db.one("SELECT blocked FROM users WHERE user_id = 3"), \
            await env.db.one("SELECT status FROM broadcasts WHERE id = ?", (bid,))
    bid, p, blocked, row = run(go())
    assert [c[0] for c in env.bot.copies] == [1, 2] and env.bot.copies[0][1:3] == (99, 555)
    assert env.bot.copies[0][3]["inline_keyboard"][0][0] == {"text": "🎁 Забрать", "url": "https://t.me/zv"}
    assert 8 in env.sleeps                                         # ждали сколько сказал Telegram + 1
    assert p == {"sent": 2, "blocked": 1, "failed": 1} and blocked["blocked"] == 1 and row["status"] == "done"
    assert "завершена" in env.bot.status[-1] and "Доставлено: 2" in env.bot.status[-1]
    assert "Заблокировали бота: 1" in env.bot.status[-1]


def test_stop_and_busy(env):
    async def go():
        await users(env.db, [(i, NOW, 0, 0) for i in range(1, 11)])

        async def sleep(s):
            if len(env.bot.copies) == 3:
                await env.b.stop()
        env.b.sleep = sleep
        bid = await env.b.create({"from_chat": 99, "message_id": 1, "audience": "all"}, owner_id=99)
        with pytest.raises(ApiError):
            await env.b.create({"from_chat": 99, "message_id": 2, "audience": "all"}, owner_id=99)
        await env.b.task
        return await env.b.progress(bid)
    p = run(go())
    assert p == {"sent": 3, "wait": 7} and "остановлена" in env.bot.status[-1] and "Не отправлено" in env.bot.status[-1]


def test_resume_after_restart_no_duplicates(env):
    async def go():
        await users(env.db, [(i, NOW, 0, 0) for i in (1, 2, 3)])
        await env.db.run("INSERT INTO broadcasts(created_at, owner_id, from_chat, message_id, audience, status, total) "
                         "VALUES (1, 99, 99, 7, 'all', 'running', 3)")
        for uid, st in ((1, "sent"), (2, "sending"), (3, "wait")):
            await env.db.run("INSERT INTO broadcast_users(broadcast_id, user_id, status) VALUES (1, ?, ?)", (uid, st))
        await env.b.load()
        await env.b.task
        return await env.b.progress(1)
    p = run(go())
    assert [c[0] for c in env.bot.copies] == [3] and p == {"sent": 2, "unclear": 1}


def test_deleted_original_stops(env):
    async def go():
        await users(env.db, [(i, NOW, 0, 0) for i in (1, 2, 3)])
        env.bot.fail = {1: [Exception("Bad Request: message to copy not found")]}
        bid = await env.b.create({"from_chat": 99, "message_id": 1, "audience": "all"}, owner_id=99)
        await env.b.task
        return await env.b.progress(bid)
    assert run(go()) == {"failed": 1, "wait": 2} and not env.bot.copies


def test_admin_broadcast_flow(env, monkeypatch):
    import importlib

    class Any_:
        def __getattr__(self, name):
            return Any_()

        def __call__(self, *a, **k):
            return Any_()

        def __eq__(self, other):
            return Any_()
    ag = types.ModuleType("aiogram")
    ag.F, ag.Router = Any_(), Any_
    flt = types.ModuleType("aiogram.filters")
    flt.Command = flt.CommandStart = Any_
    tp = sys.modules["aiogram.types"]
    tp.CallbackQuery = tp.Message = object
    monkeypatch.setitem(sys.modules, "aiogram", ag)
    monkeypatch.setitem(sys.modules, "aiogram.filters", flt)
    monkeypatch.delitem(sys.modules, "zvezdych.admin", raising=False)
    admin_mod = importlib.import_module("zvezdych.admin")
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], None, None, env.b)

    class M:
        def __init__(self, text, mid=1):
            self.text, self.photo, self.message_id = text, None, mid
            self.from_user, self.chat = SimpleNamespace(id=1), SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            pass

    class CQ:
        def __init__(self, data):
            self.data, self.from_user, self.message = data, SimpleNamespace(id=1), M("")

        async def answer(self, *a, **k):
            pass

    async def go():
        await users(env.db, [(i, NOW, 0, 0) for i in (5, 6)])
        await adm.on_bc_button(CQ("bc:new"), "bc:new")
        await adm.on_input(M("Привет! У нас новый розыгрыш 🎁", mid=321))
        await adm.on_bc_button(CQ("bc:btn"), "bc:btn")
        await adm.on_input(M("🎁 Участвовать | https://t.me/zv/10"))
        confirm = await adm.on_bc_button(CQ("bc:go"), "bc:go")
        await adm.on_bc_button(CQ("bc:go!"), "bc:go!")
        await env.b.task
        return confirm
    confirm = run(go())
    assert "<b>2</b> людям" in confirm[0]
    assert [(c[0], c[2]) for c in env.bot.copies] == [(5, 321), (6, 321)]
    assert env.bot.copies[0][3]["inline_keyboard"][0][0]["url"] == "https://t.me/zv/10"
