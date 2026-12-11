"""Посты в канал: кнопки, сразу и по времени, отмена, ошибки, недавние каналы, админка."""
import asyncio
from types import SimpleNamespace

import pytest

import test_tasks as tt
from test_raffles import SettingsDB
from zvezdych import posts as ps
from zvezdych.errors import ApiError

fake_aiogram = tt.fake_aiogram
admin_mod = tt.admin_mod
run = tt.run
NOW = 1_765_000_000
CH = {"id": -1005, "title": "Звёздыч", "username": "zvezd"}


class Bot:
    def __init__(self):
        self.copies, self.dms, self.fail = [], [], None
        self.n = 40

    async def copy_message(self, chat_id, from_chat_id, message_id, reply_markup=None):
        if self.fail:
            raise Exception(self.fail)
        self.n += 1
        self.copies.append((chat_id, from_chat_id, message_id, reply_markup))
        return SimpleNamespace(message_id=self.n)

    async def send_message(self, uid, text, **kw):
        self.dms.append((uid, text))


@pytest.fixture
def env():
    db, bot = SettingsDB(), Bot()
    return SimpleNamespace(db=db, bot=bot, p=ps.Posts(db, bot))


def draft(**kw):
    d = {"from_chat": 1, "message_id": 10, "chat": CH,
         "buttons": [[{"text": "🎁 Забрать", "url": "https://t.me/zv_bot?start=go"}]], "publish_at": None}
    d.update(kw)
    return d


def test_parse_buttons():
    rows = ps.parse_buttons("🎁 Забрать подарок | https://t.me/zvezdych_bot?start=go\n"
                            "📢 Канал | https://t.me/zvezd && 💬 Чат | https://t.me/zvezd_chat\n")
    assert rows == [[{"text": "🎁 Забрать подарок", "url": "https://t.me/zvezdych_bot?start=go"}],
                    [{"text": "📢 Канал", "url": "https://t.me/zvezd"}, {"text": "💬 Чат", "url": "https://t.me/zvezd_chat"}]]
    assert ps.parse_buttons("-") == []
    for bad in ("Без ссылки", "Текст | не ссылка", " | https://t.me/x"):
        with pytest.raises(ApiError):
            ps.parse_buttons(bad)
    with pytest.raises(ApiError):
        ps.parse_buttons(" && ".join(["a | https://t.me/x"] * 5))


def test_publish_now(env):
    p = run(env.p.create(draft(), owner_id=1))
    assert p["status"] == "posted" and env.p.link(p) == "https://t.me/zvezd/41"
    chat, src, mid, kb = env.bot.copies[0]
    assert (chat, src, mid) == (-1005, 1, 10)
    assert kb["inline_keyboard"] == [[{"text": "🎁 Забрать", "url": "https://t.me/zv_bot?start=go"}]]
    assert run(env.p.channels()) == [CH]


def test_scheduled_publish_and_cancel(env):
    async def go():
        a = await env.p.create(draft(publish_at=NOW + 3600), owner_id=1)
        b = await env.p.create(draft(publish_at=NOW + 7200, message_id=11), owner_id=1)
        await env.p.tick(NOW + 100)
        early = len(env.bot.copies)
        assert await env.p.cancel(b["id"])
        await env.p.tick(NOW + 8000)
        return a, early, await env.p.get(a["id"]), await env.p.get(b["id"])
    a, early, a2, b2 = run(go())
    assert a["status"] == "scheduled" and early == 0
    assert a2["status"] == "posted" and b2["status"] == "cancelled" and len(env.bot.copies) == 1
    assert "опубликован" in env.bot.dms[-1][1] and "https://t.me/zvezd/" in env.bot.dms[-1][1]


def test_failed_post(env):
    env.bot.fail = "Bad Request: message to copy not found"

    async def go():
        with pytest.raises(ApiError):
            await env.p.create(draft(), owner_id=1)
        s = await env.p.create(draft(publish_at=NOW + 10), owner_id=1)
        await env.p.tick(NOW + 20)
        return await env.p.get(1), await env.p.get(s["id"])
    now_p, sched = run(go())
    assert now_p["status"] == "failed" and "удалено" in now_p["error"]
    assert sched["status"] == "failed" and "не опубликован" in env.bot.dms[-1][1]


def test_private_channel_link(env):
    assert ps.Posts.link({"chat_id": -1001234, "chat_username": None, "posted_id": 7}) == "https://t.me/c/1234/7"


def test_admin_post_flow(env, admin_mod, monkeypatch):
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], None, None, None, env.p)

    async def resolve(message, need_admin):
        return {"id": -1007, "title": "Новости", "username": "news", "type": "channel"}
    adm.resolve_chat = resolve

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

    monkeypatch.setattr(admin_mod.rf.time, "time", lambda: NOW)

    async def go():
        await adm.on_pc_button(CQ("pc:new"), "pc:new")
        await adm.on_input(M("🔥 Новый розыгрыш!", mid=555))
        await adm.on_pc_button(CQ("pc:where"), "pc:where")
        await adm.on_input(M("@news"))
        await adm.on_pc_button(CQ("pc:btn"), "pc:btn")
        await adm.on_input(M("Участвовать | https://t.me/zv/1 && Правила | https://t.me/zv/2"))
        await adm.on_pc_button(CQ("pc:when"), "pc:when")
        await adm.on_input(M("через 2ч"))
        screen = await adm.screen_pc_draft(1)
        await adm.on_pc_button(CQ("pc:go"), "pc:go")
        p = await env.p.get(1)
        await env.p.tick(NOW + 7300)
        return screen, p, await env.p.get(1)
    screen, p, after = run(go())
    assert "Новости" in screen[0] and "[Участвовать] · [Правила]" in screen[0]
    assert screen[1]["inline_keyboard"][-1][0]["text"] == "⏰ Запланировать"
    assert p["status"] == "scheduled" and p["publish_at"] == NOW + 7200 and p["message_id"] == 555
    assert after["status"] == "posted" and env.bot.copies[0][0] == -1007
    assert len(env.bot.copies[0][3]["inline_keyboard"][0]) == 2
