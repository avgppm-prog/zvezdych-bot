"""Задания и баллы: проверки, без двойных начислений, рефералы от накруток, магазин, возврат баллов."""
import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

from test_giveaways import FakeGifter, Notifier
from test_raffles import SettingsDB
from zvezdych import giveaways as gw
from zvezdych import tasks as tk
from zvezdych.errors import ApiError
from zvezdych.gifter import SendError

T0 = 1_765_000_000


@pytest.fixture(autouse=True)
def fake_aiogram(monkeypatch):
    t = types.ModuleType("aiogram.types")
    t.InlineKeyboardButton = lambda **k: k
    t.InlineKeyboardMarkup = lambda **k: k
    t.InputMediaPhoto = lambda **k: k
    t.ReplyParameters = lambda **k: SimpleNamespace(**k)
    monkeypatch.setitem(sys.modules, "aiogram", types.ModuleType("aiogram"))
    monkeypatch.setitem(sys.modules, "aiogram.types", t)


class Bot:
    def __init__(self):
        self.members, self.dms = {}, []

    async def get_chat_member(self, chat_id, user_id):
        st = self.members.get((chat_id, user_id), "left")
        if st == "error":
            raise RuntimeError("Bad Request: member list is inaccessible")
        return SimpleNamespace(status=st)

    async def send_message(self, uid, text, **kw):
        self.dms.append((uid, text))

    async def send_photo(self, uid, photo, caption=None, reply_markup=None, **kw):
        self.dms.append((uid, caption, photo, reply_markup))

    async def edit_message_caption(self, chat_id, message_id, caption=None, **kw):
        self.dms.append(("edit", chat_id, message_id, caption))

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        self.dms.append(("edit", chat_id, message_id, text))

    async def send_media_group(self, uid, media):
        self.dms.append((uid, "album", [m["media"] for m in media], None, None))
        return [SimpleNamespace(message_id=500 + i) for i in range(len(media))]


@pytest.fixture
def env(monkeypatch):
    g = FakeGifter()
    monkeypatch.setattr(gw, "gifter", g)

    async def nosleep(s):
        pass
    db, bot = SettingsDB(), Bot()
    ga = gw.Giveaways(db, Notifier(), sleep=nosleep)
    t = tk.Tasks(db, bot, ga, chat_id=lambda: -100777)
    t.username = "zvezdych_bot"
    return SimpleNamespace(g=g, db=db, bot=bot, ga=ga, t=t)


def user(i, username=None):
    return SimpleNamespace(id=i, first_name=f"U{i}", last_name=None, username=username)


def run(coro):
    return asyncio.run(coro)


async def settle(env):
    for _ in range(3):
        for task in list(env.ga.tasks.values()):
            await task
        await asyncio.sleep(0)


def test_channel_task(env):
    async def go():
        await env.t.load()
        await env.t.touch(user(1))
        tid = await env.t.add_task("channel", "Подпишись на Звёздыч", "https://t.me/zv", 50, chat_id=-1001)
        a = await env.t.check(user(1), tid)
        env.bot.members[(-1001, 1)] = "member"
        b = await env.t.check(user(1), tid)
        c = await env.t.check(user(1), tid)                    # второй раз не начисляем
        return a, b, c, await env.t.balance(1), await env.t.open_tasks(1)
    a, b, c, bal, left = run(go())
    assert "не подписан" in a and b.startswith("✅") and "+50" in b and "Уже" in c and bal == 50 and left == []


def test_visit_task_needs_time(env):
    async def go():
        await env.t.touch(user(1))
        tid = await env.t.add_task("bot", "Запусти Boinkers", "https://t.me/boinker_bot?start=zv", 30)
        a = await env.t.check(user(1), tid, now=T0)            # не открывал
        env.t.open(1, tid, now=T0)
        b = await env.t.check(user(1), tid, now=T0 + 3)        # слишком быстро
        c = await env.t.check(user(1), tid, now=T0 + 10)
        return a, b, c, await env.t.balance(1)
    a, b, c, bal = run(go())
    assert "Сначала открой" in a and "Сначала открой" in b and c.startswith("✅") and bal == 30


def test_max_done_and_paused(env):
    async def go():
        tid = await env.t.add_task("link", "Пост", "https://t.me/zv/5", 5, max_done=1)
        out = []
        for i in (1, 2):
            await env.t.touch(user(i))
            env.t.open(i, tid, now=T0)
            out.append(await env.t.check(user(i), tid, now=T0 + 9))
        await env.db.run("UPDATE tasks SET active = 0")
        return out, await env.t.open_tasks(3)
    out, left = run(go())
    assert out[0].startswith("✅") and "максимальное" in out[1] and left == []


def test_referral_paid_after_first_task_once(env):
    async def go():
        await env.t.load()
        await env.t.touch(user(1))
        await env.t.touch(user(2), ref=1)
        await env.t.touch(user(2), ref=1)                      # повторный /start по ссылке - ничего
        await env.t.touch(user(3), ref=3)                      # сам себя - нельзя
        await env.t.touch(user(1), ref=2)                      # уже был в боте - нельзя
        before = await env.t.balance(1)
        tid = await env.t.add_task("link", "Пост", "https://t.me/zv/5", 5)
        tid2 = await env.t.add_task("link", "Пост 2", "https://t.me/zv/6", 5)
        for t in (tid, tid2):
            env.t.open(2, t, now=T0)
            await env.t.check(user(2), t, now=T0 + 9)
        return before, await env.t.balance(1), await env.t.ref_stats(1), \
            await env.db.one("SELECT ref_by FROM users WHERE user_id = 3")
    before, after, st, u3 = run(go())
    assert before == 0 and after == 50 and st == {"invited": 1, "paid": 1, "earned": 50} and u3["ref_by"] is None
    assert env.bot.dms[-1][0] == 1 and "+50" in env.bot.dms[-1][1]


def test_shop_buy_and_deliver(env):
    async def go():
        await env.t.touch(user(1, "a"))
        await env.t.adjust(1, 120, "test")
        iid = await env.t.add_item("gift", "🧸 Мишка", 100, gift={"id": "517", "price": 15})
        oid = await env.t.buy(user(1, "a"), iid)
        with pytest.raises(ApiError):
            await env.t.buy(user(1, "a"), iid)                 # осталось 20 - не хватает
        await settle(env)
        return oid, await env.t.balance(1)
    oid, bal = run(go())
    assert bal == 20 and env.g.sent == [1]
    assert run(env.db.one("SELECT status FROM orders WHERE id = ?", (oid,)))["status"] == "sent"
    assert "отправлен" in env.bot.dms[-1][1]


def test_shop_refund_on_failure(env):
    async def go():
        await env.t.touch(user(1))
        await env.t.adjust(1, 100, "test")
        iid = await env.t.add_item("gift", "🧸 Мишка", 100, gift={"id": "517", "price": 15}, stock=1)
        env.g.fail = {1: [SendError("refused", "Получатель не принимает такие подарки")]}
        await env.t.buy(user(1), iid)
        await settle(env)
        return iid, await env.t.balance(1), await env.t.items()
    iid, bal, items = run(go())
    assert bal == 100 and [i["id"] for i in items] == [iid]       # баллы и товар вернулись
    assert "Баллы вернули" in env.bot.dms[-1][1] and "приватности" in env.bot.dms[-1][1]


def test_shop_nft_sold_once(env):
    nft = {"slug": "Pepe-1", "title": "Pepe #1", "msg_id": 7, "fee": 25}

    async def go():
        for i in (1, 2):
            await env.t.touch(user(i))
            await env.t.adjust(i, 1000, "test")
        iid = await env.t.add_item("nft", "💎 Pepe #1", 500, item=nft)
        with pytest.raises(ApiError):
            await env.t.add_item("nft", "💎 Pepe #1", 500, item=nft)    # дважды в магазин - нельзя
        await env.t.buy(user(1), iid)
        with pytest.raises(ApiError):
            await env.t.buy(user(2), iid)
        await settle(env)
        return await env.t.balance(2)
    assert run(go()) == 1000 and env.g.nft == [(1, "Pepe-1")]


def test_adjust_not_below_zero(env):
    async def go():
        await env.t.touch(user(1))
        await env.t.adjust(1, 30, "x")
        return await env.t.adjust(1, -100, "x")
    assert run(go()) == 0
    with pytest.raises(ApiError):
        run(env.t.adjust(99, 5, "x"))


def test_user_screens(env):
    async def go():
        await env.t.load()
        await env.t.touch(user(1))
        await env.t.add_task("link", "Пост", "https://t.me/zv/5", 5)
        await env.t.add_item("gift", "🧸 Мишка", 100, gift={"id": "517", "price": 15})
        return (await env.t.screen_home(user(1)), await env.t.screen_tasks(user(1)), await env.t.screen_shop(user(1)),
                await env.t.screen_ref(user(1)))
    home, tasks, shop, ref = run(go())
    assert "0 ✨" in home[0] and home[1]["inline_keyboard"][0][0]["text"] == "📋 Задания (1)"
    assert tasks[1]["inline_keyboard"][0][0]["text"] == "🔗 Пост · +5 ✨"
    assert [b["text"] for b in shop[1]["inline_keyboard"][0]] == ["✅ 🎁 Обычные подарки (1)", "💎 НФТ (0)"]
    assert shop[1]["inline_keyboard"][1][0]["text"] == "🧸 Мишка — 100 ✨ 🔒"
    assert "https://t.me/zvezdych_bot?start=r1" in ref[0]


@pytest.fixture
def admin_mod(monkeypatch):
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
    return importlib.import_module("zvezdych.admin")


def test_admin_task_wizard(env, monkeypatch):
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
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], None, env.t)
    out = []

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            out.append(text)

    class CQ:
        def __init__(self, data):
            self.data, self.from_user, self.message = data, SimpleNamespace(id=1), M("")

        async def answer(self, *a, **k):
            pass

    async def go():
        await env.t.load()
        await adm.on_tk_button(CQ("tk:add:bot"), "tk:add:bot")
        for text in ("https://t.me/boinker_bot?start=zv", "Запусти Boinkers", "40"):
            await adm.on_input(M(text))
        adm.wait[1] = ("tk_ref",)
        await adm.on_input(M("25"))
        return await env.t.all_tasks()
    tasks = run(go())
    assert [(t["kind"], t["title"], t["reward"]) for t in tasks] == [("bot", "Запусти Boinkers", 40)]
    assert env.t.cfg["ref_reward"] == 25 and "Награда за друга" in out[-1]


def test_shop_tabs(env):
    async def go():
        await env.t.touch(user(1))
        await env.t.add_item("gift", "🧸 Мишка", 100, gift={"id": "517", "price": 15})
        await env.t.add_item("nft", "💎 Pepe #1", 500, item={"slug": "Pepe-1", "title": "Pepe #1", "msg_id": 7})
        return await env.t.screen_shop(user(1), "n"), await env.t.screen_shop(user(1))
    nft, default = run(go())
    kb = nft[1]["inline_keyboard"]
    assert kb[0][1]["text"] == "✅ 💎 НФТ (1)" and kb[1][0]["text"].startswith("💎 Pepe #1") and len(kb) == 3
    assert default[1]["inline_keyboard"][1][0]["text"].startswith("🧸 Мишка")


def test_ref_rules_pure():
    cfg = {"ref_reward": 20, "ref_min": {"nft": 1, "gifts": 0, "rating": None},
           "ref_bonus": [{"kind": "nft", "min": 3, "reward": 100}, {"kind": "rating", "min": 3, "reward": 60}]}
    assert tk.ref_reward_for(cfg, {"nft": 0, "gifts": 9, "rating": 5})[0] == 0           # нет НФТ - не засчитан
    assert tk.ref_reward_for(cfg, {"nft": 1, "gifts": 1, "rating": None}) == (20, "")
    assert tk.ref_reward_for(cfg, {"nft": 1, "gifts": 1, "rating": 4})[0] == 60
    assert tk.ref_reward_for(cfg, {"nft": 5, "gifts": 1, "rating": 4})[0] == 100            # наибольший бонус
    assert tk.ref_reward_for(cfg, None)[0] == 0                                             # профиль не виден
    only_bonus = {"ref_reward": 10, "ref_min": {}, "ref_bonus": [{"kind": "gifts", "min": 5, "reward": 30}]}
    assert tk.ref_reward_for(only_bonus, None)[0] == 10                                     # без условий - база
    rating = {"ref_reward": 10, "ref_min": {"rating": 2}, "ref_bonus": []}
    assert tk.ref_reward_for(rating, {"nft": 0, "gifts": 0, "rating": None})[0] == 0         # скрытый рейтинг
    assert tk.ref_reward_for(rating, {"nft": 0, "gifts": 0, "rating": 2})[0] == 10
    assert any("от 3 НФТ" in x for x in tk.ref_rules_text(cfg))


def test_ref_with_profile_check(env, monkeypatch):
    profiles = {2: {"nft": 3, "gifts": 10, "rating": 1}, 3: {"nft": 0, "gifts": 2, "rating": 5}}
    calls = []

    class Prof:
        async def profile(self, uid, username, name=None, chat=None):
            calls.append((uid, chat))
            if uid == 4:
                raise SendError("wait", "подождите", wait=30)
            return profiles[uid]
    monkeypatch.setattr(tk, "gifter", Prof())

    async def go():
        await env.t.load()
        await env.t.save_cfg(ref_reward=10, ref_min={"nft": 0, "gifts": 1, "rating": None},
                             ref_bonus=[{"kind": "nft", "min": 2, "reward": 100}])
        await env.t.touch(user(1))
        for i in (2, 3, 4):
            await env.t.touch(user(i), ref=1)
        tid = await env.t.add_task("link", "Пост", "https://t.me/zv/5", 5)
        for i in (2, 3, 4):
            env.t.open(i, tid, now=T0)
            await env.t.check(user(i), tid, now=T0 + 9)
        pending = await env.db.one("SELECT ref_paid, ref_tries FROM users WHERE user_id = 4")
        profiles[4] = {"nft": 0, "gifts": 0, "rating": None}
        monkeypatch.setattr(tk, "gifter", SimpleNamespace(profile=lambda *a, **k: _ret(profiles[4])))
        await env.t.settle_ref(4)                                  # фоновая повторная проверка
        return await env.t.balance(1), pending, await env.db.one("SELECT ref_paid, ref_note FROM users WHERE "
                                                                 "user_id = 4"), await env.t.ref_stats(1)

    async def _ret(x):
        return x
    bal, pending, u4, st = run(go())
    assert bal == 100 + 10 and pending["ref_paid"] == 2 and pending["ref_tries"] == 1     # 2 -> бонус, 3 -> база
    assert u4["ref_paid"] == 1 and "подарков" in u4["ref_note"]                              # 4 не подошёл
    assert calls[0] == (2, -100777) and st == {"invited": 3, "paid": 2, "earned": 110}
    assert "не подошёл" in env.bot.dms[-1][1]


def test_share_message(env):
    from urllib.parse import parse_qs, urlparse

    async def go():
        await env.t.load()
        await env.t.touch(user(7))
        return await env.t.screen_ref(user(7))
    text, kb = run(go())
    url = kb["inline_keyboard"][0][0]["url"]
    q = parse_qs(urlparse(url).query)
    assert url.startswith("https://t.me/share/url?") and q["url"] == ["https://t.me/zvezdych_bot?start=r7"]
    assert "БЕСПЛАТНЫЕ подарки" in q["text"][0]
    run(env.t.save_cfg(ref_text=""))
    assert "text=" not in env.t.share_url(7)


class CQ:
    def __init__(self, data, uid):
        self.data, self.from_user = data, user(uid)
        self.answers, self.screens = [], []
        outer = self

        class Msg:
            async def edit_text(self, text, reply_markup=None, **kw):
                outer.screens.append((text, reply_markup))

        self.message = Msg()

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)


def test_gate_blocks_menu_until_subscribed(env):
    gate = [{"id": -1005, "title": "Звёздыч", "username": "zvezd", "url": "https://t.me/zvezd"}]

    async def go():
        await env.t.load()
        await env.t.save_cfg(gate=gate)
        env.t.owner_ids = lambda: [99]
        await env.t.touch(user(1))
        tid = await env.t.add_task("link", "Пост", "https://t.me/zv/5", 5)
        a = CQ(f"u:t:{tid}", 1)
        await env.t.on_button(a)                                     # задания закрыты
        b = CQ("u:g", 1)
        await env.t.on_button(b)                                     # «Я подписался», а подписки нет
        env.bot.members[(-1005, 1)] = "member"
        c = CQ("u:g", 1)
        await env.t.on_button(c)
        env.bot.members[(-1005, 1)] = "left"                         # кэш 10 минут - не дёргаем Telegram
        d = CQ("u:s", 1)
        await env.t.on_button(d)
        owner = await env.t.gate_missing(99, fresh=True)
        env.bot.members[(-1005, 2)] = "error"                        # бот не видит канал - не запираем
        broken = await env.t.gate_missing(2, fresh=True)
        return a, b, c, d, owner, broken
    a, b, c, d, owner, broken = run(go())
    text, kb = a.screens[-1]
    assert "подпишись на канал" in text and kb["inline_keyboard"][0][0]["url"] == "https://t.me/zvezd"
    assert kb["inline_keyboard"][-1][0]["callback_data"] == "u:g"
    assert "не выполнены" in b.answers[-1] and "🔒" in b.screens[-1][0]
    assert "Спасибо" in c.answers[-1] and "Твой баланс" in c.screens[-1][0]
    assert "Магазин" in d.screens[-1][0] and owner == [] and broken == []


def test_gate_on_start_keeps_referral(env):
    sent = []

    class Msg:
        from_user = user(5)

        async def answer(self, text, **kw):
            sent.append(text)

    async def go():
        await env.t.load()
        await env.t.save_cfg(gate=[{"id": -1005, "title": "Звёздыч", "username": "zvezd"}])
        await env.t.touch(user(1))
        await env.t.touch(user(5), ref=1)                            # /start r1
        await env.t.send_home(Msg())
        return await env.db.one("SELECT ref_by FROM users WHERE user_id = 5")
    u = run(go())
    assert u["ref_by"] == 1 and "🔒" in sent[-1]


def test_admin_gate_custom_link(env, admin_mod):
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], None, env.t)
    out = []

    async def resolve(message, need_admin):
        assert need_admin
        return {"id": -1009, "title": "Закрытый", "username": None, "type": "channel", "url": None}
    adm.resolve_chat = resolve

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            out.append(text)

    class CQ_:
        def __init__(self, data):
            self.data, self.from_user, self.message = data, SimpleNamespace(id=1), M("")

        async def answer(self, *a, **k):
            pass

    async def go():
        await env.t.load()
        await adm.on_tk_button(CQ_("tk:gate:add"), "tk:gate:add")
        await adm.on_input(M("@closed"))
        await adm.on_input(M("-"))                          # стандартной ссылки нет - нельзя
        await adm.on_input(M("t.me/+AbCdEf123"))
        first = list(env.t.cfg["gate"])
        await adm.on_tk_button(CQ_("tk:gate:link:0"), "tk:gate:link:0")
        await adm.on_input(M("https://t.me/+NewLink"))
        return first, env.t.cfg["gate"]
    first, after = run(go())
    assert first == [{"id": -1009, "title": "Закрытый", "username": None, "url": "https://t.me/+AbCdEf123"}]
    assert after[0]["url"] == "https://t.me/+NewLink" and len(after) == 1
    assert any("нет стандартной ссылки" in t for t in out)
    assert env.t.gate_screen(after)[1]["inline_keyboard"][0][0]["url"] == "https://t.me/+NewLink"


def test_photo_proof_task(env):
    async def go():
        await env.t.load()
        env.t.owner_ids = lambda: [99, 98]
        await env.t.touch(user(1))
        await env.t.touch(user(2, "two"), ref=1)
        tid = await env.t.add_task("photo", "Отзыв в чате", "", 40, descr="Оставь отзыв и пришли скрин")
        hint = await env.t.check(user(2), tid)
        screen = await env.t.screen_task(user(2), tid)
        a = await env.t.submit_proof(user(2), tid, "AgACproof1")
        b = await env.t.submit_proof(user(2), tid, "AgACproof2")             # пока на проверке - нельзя
        tasks_screen = await env.t.screen_tasks(user(2))
        r1 = await env.t.review(1, approve=False, by=99)
        again = await env.t.screen_task(user(2), tid)
        c = await env.t.submit_proof(user(2), tid, "AgACproof3")
        r2 = await env.t.review(2, approve=True, by=98)
        r3 = await env.t.review(2, approve=True, by=99)                       # второй владелец - уже решено
        d = await env.t.submit_proof(user(2), tid, "AgACproof4")
        return (hint, screen, a, b, tasks_screen, r1, again, c, r2, r3, d, await env.t.balance(2),
                await env.t.balance(1), await env.t.pending_proofs())
    hint, screen, a, b, ts, r1, again, c, r2, r3, d, bal2, bal1, pend = run(go())
    assert "Отправить фото" in hint and "Оставь отзыв и пришли скрин" in screen[0]
    assert screen[1]["inline_keyboard"][0][0]["callback_data"].startswith("u:p:")       # без ссылки - сразу фото
    assert a.startswith("📨") and "на проверке" in b and ts[1]["inline_keyboard"][0][0]["text"].startswith("⏳ 📸")
    photos = [m for m in env.bot.dms if len(m) == 4]
    assert [(m[0], m[2]) for m in photos[:2]] == [(99, "AgACproof1"), (98, "AgACproof1")]
    assert photos[0][3]["inline_keyboard"][0][0]["callback_data"] == "pr:a:1" and "@two" in photos[0][1]
    assert r1 == "❌ Отклонено" and "не приняли" in again[0] and c.startswith("📨")
    assert r2 == "✅ Принято" and r3 == "Уже принято" and "засчитано" in d
    assert bal2 == 40 and bal1 == 50 and pend == []                       # баллы + награда пригласившему
    assert any("принято — тебе +40" in m[1] for m in env.bot.dms if m[0] == 2)


def test_admin_photo_task_wizard(env, admin_mod):
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], None, env.t)

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            pass

    class CQ_:
        def __init__(self, data):
            self.data, self.from_user, self.message = data, SimpleNamespace(id=1), M("")

        async def answer(self, *a, **k):
            pass

    async def go():
        await env.t.load()
        await adm.on_tk_button(CQ_("tk:add:photo"), "tk:add:photo")
        for text in ("Отзыв в чате", "Оставь отзыв и пришли скрин с ником", "-", "40"):
            await adm.on_input(M(text))
        return await env.t.all_tasks()
    t = run(go())[0]
    assert (t["kind"], t["title"], t["url"], t["reward"], t["descr"]) == \
        ("photo", "Отзыв в чате", "", 40, "Оставь отзыв и пришли скрин с ником")


def test_proof_with_several_photos(env, monkeypatch):
    monkeypatch.setattr(tk, "PROOF_SETTLE", 0)
    status = []

    class Msg:
        def __init__(self, fid):
            self.from_user = user(2)
            self.photo = [SimpleNamespace(file_id=fid + "_small"), SimpleNamespace(file_id=fid)]

        async def answer(self, text, reply_markup=None, **kw):
            status.append((text, reply_markup))

    async def go():
        await env.t.load()
        env.t.owner_ids = lambda: [99]
        await env.t.touch(user(2))
        tid = await env.t.add_task("photo", "Отзыв", "", 40, descr="скрины")
        await env.t.on_button(CQ(f"u:p:{tid}", 2))
        for f in ("A", "B", "C"):                                   # альбом: три сообщения подряд
            await env.t.add_proof_photo(Msg(f))
        await asyncio.sleep(0.01)
        cq = CQ("u:ps", 2)
        await env.t.on_button(cq)
        return cq, await env.db.one("SELECT files FROM proofs WHERE id = 1")
    cq, row = run(go())
    assert len(status) == 1 and status[0][0].startswith("📎 Фото: 3")                    # одно сообщение на альбом
    assert status[0][1]["inline_keyboard"][0][0]["callback_data"] == "u:ps"
    assert row["files"] == '["A", "B", "C"]' and cq.answers[-1].startswith("📨")
    album = [m for m in env.bot.dms if m[1] == "album"][0]
    assert album[0] == 99 and album[2] == ["A", "B", "C"]
    text = [m for m in env.bot.dms if m[0] == 99 and m[1] != "album"][-1][1]
    assert "Фото: 3" in text and env.t.wait_proof == {} and env.t.proof_files == {}


def test_stats_and_ref_leaders(env, admin_mod, monkeypatch):
    now = 1_765_000_000
    day = 86400

    async def go():
        await env.t.load()
        db = env.db
        rows = [  # user, created, ref_by, ref_paid, ref_reward, username
            (1, now - 60 * day, None, 0, None, "alpha"), (2, now - 40 * day, None, 0, None, None),
            (3, now - 20 * day, 1, 1, 50, None), (4, now - 5 * day, 1, 1, 100, None), (5, now - 5 * day, 1, 1, 0, None),
            (6, now - 3600, 2, 1, 50, None), (7, now - 3600, 2, 1, 50, None), (8, now - 3600, 2, 2, None, None),
        ]
        for uid, created, ref, paid, reward, un in rows:
            await db.run("INSERT INTO users(user_id, username, name, created_at, ref_by, ref_paid, ref_reward, balance, "
                         "earned) VALUES (?, ?, ?, ?, ?, ?, ?, 10, 20)", (uid, un, f"U{uid}", created, ref, paid, reward))
        await db.run("INSERT INTO task_done(task_id, user_id, at) VALUES (1, 3, ?), (1, 6, ?), (2, 6, ?)",
                     (now - 20 * day, now - 3600, now - 3600))
        await db.run("INSERT INTO raffle_members(raffle_id, user_id, joined_at) VALUES (1, 7, ?), (2, 7, ?)", (now, now))
        st = await env.t.user_stats(now)
        all_time = await env.t.ref_leaders()
        week = await env.t.ref_leaders(now - 7 * day)
        monkeypatch.setattr(admin_mod.time, "time", lambda: now)
        adm = admin_mod.Admin(SimpleNamespace(db=db), None, lambda: [1], None, env.t)
        return st, all_time, week, await adm.screen_stats("7")
    st, all_time, week, screen = run(go())
    assert (st["total"], st["day"], st["week"], st["month"]) == (8, 3, 5, 6)
    assert (st["invited"], st["counted"], st["active"], st["active_week"], st["raffles"]) == (6, 4, 2, 1, 1)
    assert st["balance"] == 80 and st["earned"] == 160
    # за всё время: у 1 и у 2 засчитано по 2; у 1 больше пришедших (3) - он выше
    assert [(r["user_id"], r["counted"], r["invited"], r["earned"]) for r in all_time] == [(1, 2, 3, 150), (2, 2, 3, 100)]
    # за неделю у 1 - только друзья 4 и 5 (засчитан 1), у 2 - 6, 7, 8 (засчитано 2)
    assert [(r["user_id"], r["counted"]) for r in week] == [(2, 2), (1, 1)]
    text, kb = screen
    assert "Всего в боте: <b>8</b>" in text and "за 7 дней" in text and "🥇 U2" in text and "🥈 @alpha" in text
    assert kb["inline_keyboard"][0][1]["text"] == "✅ 7 дней"


def test_gate_bot_with_token_is_verified(env):
    started = {7}
    calls = []

    async def api(token, method, params):
        calls.append((token, method, params))
        if params["chat_id"] in started:
            return {"ok": True, "result": {"id": params["chat_id"]}}
        return {"ok": False, "description": "Bad Request: chat not found"}
    env.t.bot_api = api
    item = {"kind": "bot", "id": "bot:partner_bot", "key": "bot:partner_bot", "title": "@partner_bot",
            "username": "partner_bot", "url": "https://t.me/partner_bot?start=zv", "token": "123:SECRET"}

    async def go():
        await env.t.load()
        await env.t.save_cfg(gate=[item])
        a = await env.t.gate_missing(5, fresh=True)
        b = await env.t.gate_missing(7, fresh=True)
        return a, b
    a, b = run(go())
    assert [x["key"] for x in a] == ["bot:partner_bot"] and b == []
    assert calls[0] == ("123:SECRET", "getChat", {"chat_id": 5})
    text, kb = env.t.gate_screen(a, 5)
    assert "запусти бота" in text and kb["inline_keyboard"][0][0] == {"text": "🤖 @partner_bot",
                                                                      "url": "https://t.me/partner_bot?start=zv"}
    assert "SECRET" not in text


def test_gate_bot_without_token_needs_time(env):
    item = {"kind": "bot", "id": "bot:other_bot", "key": "bot:other_bot", "title": "@other_bot",
            "username": "other_bot", "url": "https://t.me/other_bot", "token": None}

    async def go():
        await env.t.load()
        await env.t.save_cfg(gate=[item])
        env.t.gate_screen(await env.t.gate_missing(5, fresh=True), 5, now=T0)       # показали условия
        await env.t.gate_confirm(5, now=T0 + 2)                                     # сразу «Я выполнил» - рано
        early = await env.t.gate_missing(5, fresh=True)
        await env.t.gate_confirm(5, now=T0 + 10)
        late = await env.t.gate_missing(5, fresh=True)
        await env.t.gate_confirm(6, now=T0 + 10)                                    # 6 условий не видел
        never = await env.t.gate_missing(6, fresh=True)
        return early, late, never
    early, late, never = run(go())
    assert len(early) == 1 and late == [] and len(never) == 1


def test_admin_gate_bot_with_token(env, admin_mod):
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], None, env.t)
    out, deleted = [], []

    async def api(token, method, params):
        assert method == "getMe"
        return {"ok": True, "result": {"username": "Partner_Bot" if token.startswith("111") else "evil_bot"}}
    env.t.bot_api = api

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            out.append(text)

        async def delete(self):
            deleted.append(self.text)

    class CQ_:
        def __init__(self, data):
            self.data, self.from_user, self.message = data, SimpleNamespace(id=1), M("")

        async def answer(self, *a, **k):
            pass

    good = "111111:" + "A" * 35
    bad = "222222:" + "B" * 35

    async def go():
        await env.t.load()
        await adm.on_tk_button(CQ_("tk:gate:bot"), "tk:gate:bot")
        await adm.on_input(M("https://t.me/partner_bot?start=zv"))
        await adm.on_input(M(bad))                              # токен чужого бота
        await adm.on_input(M(good))
        await adm.on_tk_button(CQ_("tk:gate:bot"), "tk:gate:bot")
        await adm.on_input(M("@stranger_bot"))
        await adm.on_input(M("-"))
        screen = await adm.screen_gate_admin()
        return env.t.cfg["gate"], screen
    gate, screen = run(go())
    assert [(g["key"], g["url"], g["token"]) for g in gate] == [
        ("bot:partner_bot", "https://t.me/partner_bot?start=zv", good), ("bot:stranger_bot", "https://t.me/stranger_bot",
                                                                        None)]
    assert deleted == [bad, good] and any("другого бота" in t for t in out)
    assert "🔐 проверка по токену" in screen[0] and "по нажатию" in screen[0] and "AAAA" not in screen[0]


def test_parse_bot_links(admin_mod):
    parse = admin_mod.Admin.parse_bot_link
    cases = {
        "https://t.me/GiftBoostapp_bot?startapp=utm-freecase_zvezda": "https://t.me/GiftBoostapp_bot?startapp=utm-freecase_zvezda",
        "t.me/GiftBoostapp_bot?startapp=utm-freecase_zvezda": "https://t.me/GiftBoostapp_bot?startapp=utm-freecase_zvezda",
        "https://t.me/partner_bot?start=zv": "https://t.me/partner_bot?start=zv",
        "https://t.me/partner_bot/app?startapp=ref_1": "https://t.me/partner_bot/app?startapp=ref_1",
        "https://t.me/partner_bot/": "https://t.me/partner_bot",
        "@partner_bot": "https://t.me/partner_bot",
    }
    for raw, url in cases.items():
        item = parse(raw)
        assert item["url"] == url, raw
    assert parse("https://t.me/GiftBoostapp_bot?startapp=x")["key"] == "bot:giftboostapp_bot"
    for bad in ("https://t.me/somechannel", "привет", "https://example.com/x_bot"):
        with pytest.raises(ApiError):
            parse(bad)


def test_reject_with_reason(env):
    owner_msgs = []

    class OwnerMsg:
        def __init__(self, text=None, caption=None, photo=True):
            self.text, self.caption = text, caption
            self.photo = [object()] if photo else None
            self.chat, self.message_id = SimpleNamespace(id=99), 777
            self.from_user = SimpleNamespace(id=99)

        async def answer(self, text, **kw):
            owner_msgs.append((text, kw.get("reply_markup")))

        async def edit_text(self, text, **kw):
            owner_msgs.append(("edited", text))

        async def edit_caption(self, **kw):
            owner_msgs.append(("edited", kw["caption"]))

    class OCQ:
        def __init__(self, data, message):
            self.data, self.message, self.from_user = data, message, SimpleNamespace(id=99)

        async def answer(self, *a, **k):
            pass

    async def go():
        await env.t.load()
        env.t.owner_ids = lambda: [99]
        for i in (2, 3):
            await env.t.touch(user(i))
        tid = await env.t.add_task("photo", "Отзыв", "", 40, descr="скрин")
        await env.t.submit_proof(user(2), tid, "AgAC1")
        await env.t.submit_proof(user(3), tid, "AgAC2")
        proof_msg = OwnerMsg(caption="📸 Проверка задания #1")
        await env.t.on_review(OCQ("pr:r:1", proof_msg))                   # «Отклонить» - спрашиваем причину
        prompt_kb = owner_msgs[-1][1]
        cancel = OwnerMsg(text="/cancel")
        await env.t.on_reject_text(cancel)                                 # передумал
        still = await env.t.proof_state(2, tid)
        await env.t.on_review(OCQ("pr:r:1", proof_msg))
        await env.t.on_reject_text(OwnerMsg(text="На скрине не видно твоего ника"))
        await env.t.on_review(OCQ("pr:r:2", OwnerMsg(caption="📸 #2")))
        await env.t.on_review(OCQ("pr:rq:2:1", OwnerMsg(text="prompt", photo=False)))    # готовая причина
        rows = await env.db.all("SELECT id, status, reason FROM proofs ORDER BY id")
        return prompt_kb, still, rows
    prompt_kb, still, rows = run(go())
    labels = [r[0]["text"] for r in prompt_kb["inline_keyboard"]]
    assert labels == tk.REJECT_REASONS + ["Без причины"] and still == "pending"
    assert [(r["status"], r["reason"]) for r in rows] == [("rejected", "На скрине не видно твоего ника"),
                                                          ("rejected", "Не по условию задания")]
    user_msgs = {m[0]: m[1] for m in env.bot.dms if len(m) == 2 and m[0] in (2, 3)}
    assert "<b>Причина:</b> На скрине не видно твоего ника" in user_msgs[2]
    assert "<b>Причина:</b> Не по условию задания" in user_msgs[3]
    edits = [m for m in env.bot.dms if m[0] == "edit"]
    assert edits[0][1:3] == (99, 777) and "❌ Отклонено: На скрине не видно твоего ника" in edits[0][3]
    assert any("не отклоняю" in str(m[0]) for m in owner_msgs)
