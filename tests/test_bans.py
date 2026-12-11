"""Бан: бот, задания, рефералы, розыгрыши (участие и итоги), раздачи, рассылки, фото-проверка, админка."""
import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

import test_raffles as tr
import test_tasks as tt
from test_giveaways import FakeGifter, Notifier
from zvezdych import broadcast as bc
from zvezdych import giveaways as gw
from zvezdych import raffles as rf
from zvezdych import tasks as tk
from zvezdych.checkpage import Telegraph
from zvezdych.errors import ApiError

fake_aiogram = tt.fake_aiogram
admin_mod = tt.admin_mod
user, run, T0 = tt.user, tt.run, tt.T0


@pytest.fixture
def env(monkeypatch):
    g = FakeGifter()
    monkeypatch.setattr(gw, "gifter", g)

    async def nosleep(s):
        pass
    db, bot = tr.SettingsDB(), tt.Bot()
    rbot = tr.Bot()
    ga = gw.Giveaways(db, Notifier(), sleep=nosleep)
    t = tk.Tasks(db, bot, ga, chat_id=lambda: -100777)
    t.owner_ids = lambda: [99]

    async def post(method, params):
        return {"access_token": "x"} if method == "createAccount" else {"url": "https://telegra.ph/p"}
    r = rf.Raffles(db, rbot, ga, Notifier(), Telegraph(db, post=post))
    ga.is_banned = r.is_banned = t.is_banned
    return SimpleNamespace(g=g, db=db, bot=bot, rbot=rbot, ga=ga, t=t, r=r)


async def settle(env):
    for _ in range(4):
        for task in list(env.ga.tasks.values()):
            await task
        await asyncio.sleep(0)


def test_ban_basics(env):
    async def go():
        await env.t.load()
        await env.t.touch(user(5, "spammer"))
        u = await env.t.find_user("@Spammer")
        await env.t.ban(u["user_id"], "накрутка", by=99)
        unknown = await env.t.find_user("123456")              # по id - даже если бота не запускал
        await env.t.ban(unknown["user_id"], None, by=99)
        with pytest.raises(ApiError):
            await env.t.ban(99, None)                          # владельца нельзя
        reloaded = tk.Tasks(env.db, env.bot, env.ga)
        await reloaded.load()
        lst = await env.t.banned_list()
        ok = await env.t.unban(123456)
        return reloaded.banned, lst, ok, env.t.is_banned(123456), env.t.is_banned(5)
    banned, lst, ok, b123, b5 = run(go())
    assert banned == {5, 123456} and {u["user_id"] for u in lst} == {5, 123456}
    assert ok and not b123 and b5
    assert [u["ban_reason"] for u in lst if u["user_id"] == 5] == ["накрутка"]


def test_banned_no_tasks_no_referral(env):
    async def go():
        await env.t.load()
        await env.t.touch(user(1))
        await env.t.touch(user(2), ref=1)
        await env.t.ban(2, None)
        tid = await env.t.add_task("link", "Пост", "https://t.me/zv/5", 5)
        env.t.open(2, tid, now=T0)
        res = await env.t.check(user(2), tid, now=T0 + 9)
        return res, await env.t.balance(2), await env.t.balance(1)
    res, b2, b1 = run(go())
    assert res == "✅ Уже выполнено" and b2 == 0 and b1 == 0


def test_banned_referrer_gets_nothing(env):
    async def go():
        await env.t.load()
        await env.t.touch(user(1))
        await env.t.touch(user(2), ref=1)
        await env.t.ban(1, None)
        tid = await env.t.add_task("link", "Пост", "https://t.me/zv/5", 5)
        env.t.open(2, tid, now=T0)
        await env.t.check(user(2), tid, now=T0 + 9)
        return await env.t.balance(1), await env.db.one("SELECT ref_note FROM users WHERE user_id = 2")
    bal, row = run(go())
    assert bal == 0 and row["ref_note"] == "участник заблокирован"


def test_banned_in_raffles(env):
    async def go():
        await env.t.load()
        r = await env.r.publish(tr.draft(winners=3), 1)
        for i in (1, 2, 3):
            await env.r.join(r["id"], user(i))
        await env.t.ban(2, None)                                # забанили после вступления
        late = await env.r.join(r["id"], user(4))
        await env.t.ban(4, None)
        refused = await env.r.join(r["id"], user(4))
        await env.r.draw(r["id"])
        await settle(env)
        return refused, sorted(env.g.sent)
    refused, sent = run(go())
    assert "не можешь участвовать" in refused and sent == [1, 3]


def test_banned_excluded_from_giveaways_and_broadcasts(env):
    async def go():
        await env.t.load()
        for i in (1, 2, 3):
            await env.t.touch(user(i))
        await env.t.ban(2, None)
        gid = await env.ga.create({"link": "l", "key": "chan/1", "title": "", "chat_id": -1,
                                   "users": [{"user_id": i, "username": None, "name": None, "msg_id": i} for i in (1, 2, 3)],
                                   "count": 3, "mode": "first", "gift": {"id": "1", "emoji": "🧸", "price": 15},
                                   "delay": (0, 0)}, 99)
        await settle(env)
        b = bc.Broadcasts(env.db, env.bot)
        return sorted(env.g.sent), await b.audience("all")
    sent, aud = run(go())
    assert sent == [1, 3] and aud == [1, 3]


def test_proof_ban_button_and_messages(env):
    answers = []

    async def go():
        await env.t.load()
        await env.t.touch(user(5))
        tid = await env.t.add_task("photo", "Отзыв", "", 40, descr="скрин")
        await env.t.submit_proof(user(5), tid, "AgAC1")
        kb = [m for m in env.bot.dms if len(m) == 4][0][3]
        await env.t.ban(5, "фейк")
        st = await env.db.one("SELECT status FROM proofs WHERE id = 1")

        async def answer(text):
            answers.append(text)
        await env.t.tell_banned(5, answer)
        await env.t.tell_banned(5, answer)                     # второй раз в течение часа - молчим
        return kb, st
    kb, st = run(go())
    assert kb["inline_keyboard"][1][0] == {"text": "🚫 Отклонить и забанить", "callback_data": "pr:b:1"}
    assert st["status"] == "rejected" and answers == ["⛔ Доступ к боту для тебя закрыт."]


def test_admin_ban_flow(env, admin_mod):
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [99], None, env.t)
    out = []

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=99)

        async def answer(self, text, **kw):
            out.append(text)

    class CQ_:
        def __init__(self, data):
            self.data, self.from_user, self.message = data, SimpleNamespace(id=99), M("")

        async def answer(self, *a, **k):
            pass

    async def go():
        await env.t.load()
        await env.t.touch(user(7, "cheater"))
        await adm.on_ban_button(CQ_("ban:add"), "ban:add")
        await adm.on_input(M("@nobody_here"))                   # не знаем такого - ошибка, ждём дальше
        await adm.on_input(M("@cheater накрутка рефералов"))
        screen = await adm.screen_bans()
        after = await adm.on_ban_button(CQ_("ban:un:7"), "ban:un:7")
        return screen, after
    screen, after = run(go())
    assert any("Не нашёл" in t for t in out) and "🚫 @cheater забанен." in out
    assert "@cheater" in screen[0] and "накрутка рефералов" in screen[0]
    assert screen[1]["inline_keyboard"][0][0]["callback_data"] == "ban:un:7"
    assert "Забаненных нет" in after[0] and not env.t.is_banned(7)
