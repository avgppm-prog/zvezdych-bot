"""Розыгрыши: время итогов, участие и подписка, итоги без повторов, замена, довыдача, отмена, публикация."""
import asyncio
import json
import random
import sys
import types
from types import SimpleNamespace

import pytest

from test_giveaways import FakeDB, FakeGifter, Notifier
from zvezdych import giveaways as gw
from zvezdych import raffles as rf
from zvezdych.errors import ApiError
from zvezdych.gifter import SendError

TEDDY = {"id": "5170233102089322756", "emoji": "🧸", "price": 15}
NOW = 1_765_000_000          # 06.12.2025 08:46 МСК


@pytest.fixture(autouse=True)
def fake_aiogram(monkeypatch):
    t = types.ModuleType("aiogram.types")
    t.InlineKeyboardButton = lambda **k: k
    t.InlineKeyboardMarkup = lambda **k: k
    t.ReplyParameters = lambda **k: SimpleNamespace(**k)
    monkeypatch.setitem(sys.modules, "aiogram", types.ModuleType("aiogram"))
    monkeypatch.setitem(sys.modules, "aiogram.types", t)


class Bot:
    def __init__(self):
        self.sent, self.edits, self.members = [], [], {}      # members: (chat, user) -> status
        self.n = 100

    async def send_message(self, chat_id, text, **kw):
        self.n += 1
        self.sent.append((chat_id, text, kw))
        return SimpleNamespace(message_id=self.n)

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        return await self.send_message(chat_id, caption, photo=photo, **kw)

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)

    async def edit_message_caption(self, **kw):
        self.edits.append(kw["caption"])

    async def edit_message_reply_markup(self, **kw):
        self.edits.append(kw["reply_markup"])

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.members.get((chat_id, user_id), "left"))


@pytest.fixture
def env(monkeypatch):
    g = FakeGifter()
    monkeypatch.setattr(gw, "gifter", g)

    async def nosleep(s):
        pass
    db, n, bot = FakeDB(), Notifier(), Bot()
    ga = gw.Giveaways(db, n, sleep=nosleep)
    return SimpleNamespace(g=g, n=n, bot=bot, db=db, ga=ga, r=rf.Raffles(db, bot, ga, n, rng=random.Random(1)))


def user(i, username=None):
    return SimpleNamespace(id=i, first_name=f"U{i}", last_name=None, username=username, is_bot=False)


def draft(**kw):
    d = {"text": "<b>Розыгрыш</b> мишек!", "photo": None, "chat": {"id": -1001, "title": "Канал", "username": "zv"},
         "winners": 2, "gift": TEDDY, "end_i": rf.DEFAULT_END, "ends_at": None, "required": [],
         "button": "🎉 Участвовать"}
    d.update(kw)
    return d


def run(coro):
    return asyncio.run(coro)


async def settle(env):
    for _ in range(5):
        for t in list(env.ga.tasks.values()):
            await t
        await asyncio.sleep(0)


def test_parse_when():
    assert rf.parse_when("2ч", NOW) == NOW + 7200 and rf.parse_when("через 30м", NOW) == NOW + 1800
    t = rf.parse_when("18:00", NOW)
    assert rf.when_text(t) == "06.12 в 18:00 МСК"
    assert rf.when_text(rf.parse_when("08:00", NOW)) == "07.12 в 08:00 МСК"      # уже прошло - завтра
    assert rf.when_text(rf.parse_when("12.12 20:30", NOW)) == "12.12 в 20:30 МСК"
    for bad in ("вчера", "31.02 10:00", "0м", "200д"):
        with pytest.raises(ApiError):
            rf.parse_when(bad, NOW)


def test_post_link():
    assert rf.post_link(-1001234, "zv", 5) == "https://t.me/zv/5"
    assert rf.post_link(-1001234, None, 5) == "https://t.me/c/1234/5"


def test_publish_join_and_subscription(env):
    async def go():
        env.bot.members[(-1002, 7)] = "member"
        r = await env.r.publish(draft(required=[{"id": -1002, "title": "Спонсор", "username": "sponsor"}]), 1)
        a = await env.r.join(r["id"], user(5))                 # не подписан
        b = await env.r.join(r["id"], user(7))
        c = await env.r.join(r["id"], user(7))                 # повторно
        bot = SimpleNamespace(**{**vars(user(9)), "is_bot": True})
        d = await env.r.join(r["id"], bot)
        await env.r.flush_counts()
        return r, a, b, c, d, await env.r.get(r["id"])
    r, a, b, c, d, r2 = run(go())
    chat, text, kw = env.bot.sent[0]
    assert chat == -1001 and "<b>Розыгрыш</b>" in text and "Победителей: <b>2</b>" in text and "🧸 15★" in text
    kb = kw["reply_markup"]["inline_keyboard"]
    assert kb[0][0]["callback_data"] == f"rj:{r['id']}" and kb[1][0]["url"] == "https://t.me/sponsor"
    assert "@sponsor" in a and b.startswith("🎉") and "уже участвуешь" in c and "Боты" in d
    assert r2["members_n"] == 1 and env.bot.edits[-1]["inline_keyboard"][0][0]["text"] == "🎉 Участвовать (1)"


def test_draw_delivers_and_posts_results(env):
    async def go():
        r = await env.r.publish(draft(winners=3), 1)
        for i in range(1, 11):
            await env.r.join(r["id"], user(i, username=f"u{i}" if i % 2 else None))
        env.g.fail = {}
        await env.r.draw(r["id"])
        await settle(env)
        return r, await env.r.get(r["id"])
    r, r2 = run(go())
    assert len(env.g.sent) == 3 and len(set(env.g.sent)) == 3
    assert r2["status"] == "done"
    results = env.bot.sent[-1]
    assert "Итоги розыгрыша" in results[1] and results[2]["reply_parameters"].message_id == r["message_id"]
    for uid in env.g.sent:
        assert (f"@u{uid}" if uid % 2 else f"tg://user?id={uid}") in results[1]
    assert "Розыгрыш завершён" in env.bot.edits[-1]


def test_refusing_winner_replaced_by_reserve(env):
    async def go():
        r = await env.r.publish(draft(winners=2), 1)
        for i in range(1, 8):
            await env.r.join(r["id"], user(i))
        env.r.rng = SimpleNamespace(shuffle=lambda xs: xs.sort(key=lambda m: m["user_id"]))
        env.g.fail = {1: [SendError("refused", "не принимает")]}
        await env.r.draw(r["id"])
        await settle(env)
    run(go())
    assert env.g.sent == [2, 3] and "tg://user?id=1\"" not in env.bot.sent[-1][1]


def test_unsubscribed_before_draw_drops_out(env):
    async def go():
        req = [{"id": -1002, "title": "Спонсор", "username": "sponsor"}]
        for i in (1, 2, 3):
            env.bot.members[(-1002, i)] = "member"
        r = await env.r.publish(draft(winners=3, required=req), 1)
        for i in (1, 2, 3):
            await env.r.join(r["id"], user(i))
        env.bot.members[(-1002, 2)] = "left"                    # отписался
        await env.r.draw(r["id"])
        await settle(env)
    run(go())
    assert sorted(env.g.sent) == [1, 3]


def test_funds_then_redeliver(env):
    async def go():
        r = await env.r.publish(draft(winners=3), 1)
        for i in range(1, 9):
            await env.r.join(r["id"], user(i))
        env.r.rng = SimpleNamespace(shuffle=lambda xs: xs.sort(key=lambda m: m["user_id"]))
        env.g.fail = {2: [SendError("funds", "Не хватает звёзд на релеере")]}
        await env.r.draw(r["id"])
        await settle(env)
        mid = await env.r.get(r["id"])
        posted_mid = len(env.bot.sent)
        await env.r.redeliver(r["id"])                          # пополнили звёзды
        await settle(env)
        return mid, posted_mid, await env.r.get(r["id"])
    mid, posted_mid, end = run(go())
    assert mid["status"] == "delivering" and posted_mid == 1          # итоги не публиковали, пока не выдано
    assert env.g.sent == [1, 2, 3] and end["status"] == "done"
    assert "1." in env.bot.sent[-1][1] and "3." in env.bot.sent[-1][1]


def test_no_members(env):
    async def go():
        r = await env.r.publish(draft(), 1)
        await env.r.draw(r["id"])
        return await env.r.get(r["id"])
    r = run(go())
    assert r["status"] == "done" and "участников не было" in env.bot.sent[-1][1] and not env.g.sent


def test_cancel_and_join_after(env):
    async def go():
        r = await env.r.publish(draft(), 1)
        await env.r.cancel(r["id"])
        return await env.r.join(r["id"], user(1))
    assert "завершён" in run(go()) and "отменён" in env.bot.edits[-1]


def test_auto_draw_on_time(env, monkeypatch):
    async def go():
        r = await env.r.publish(draft(winners=1, ends_at=NOW + 3600), 1)
        await env.r.join(r["id"], user(1))
        monkeypatch.setattr(rf.time, "time", lambda: NOW + 100)
        await env.r.tick()
        early = (await env.r.get(r["id"]))["status"]
        monkeypatch.setattr(rf.time, "time", lambda: NOW + 3601)
        await env.r.tick()
        await settle(env)
        return early, await env.r.get(r["id"])
    early, r = run(go())
    assert early == "active" and r["status"] == "done" and env.g.sent == [1]


def test_premium_fallback(env):
    class PickyBot(Bot):
        async def send_message(self, chat_id, text, **kw):
            if "<tg-emoji" in text:
                raise Exception("Telegram server says - Bad Request: can't parse entities")
            return await super().send_message(chat_id, text, **kw)
    env.r.bot = PickyBot()

    async def go():
        return await env.r.publish(draft(text='<tg-emoji emoji-id="1">🎁</tg-emoji> Розыгрыш'), 1)
    r = run(go())
    assert "<tg-emoji" not in r["post_html"] and "🎁 Розыгрыш" in r["post_html"]
