"""Чат-дроп Звёздыча: шансы, лимиты, антифлуд, отправка через аккаунт для призов, ошибки. База - sqlite в памяти
за тонкой обёрткой с теми же методами, что у app.db.Database; Telegram и аккаунт для призов - заглушки."""
import asyncio
import json
import random
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from zvezdych import drops as cd
from zvezdych.db import SCHEMA
from zvezdych.errors import ApiError
from zvezdych.gifter import SendError


class Tx:
    def __init__(self, c):
        self.c = c

    async def one(self, sql, args=()):
        r = self.c.execute(sql, args).fetchone()
        return dict(r) if r else None

    async def all(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    async def run(self, sql, args=()):
        return self.c.execute(sql, args)


class FakeDB(Tx):
    def __init__(self):
        c = sqlite3.connect(":memory:", isolation_level=None)
        c.row_factory = sqlite3.Row
        # из общей схемы нужна только таблица чат-дропа
        c.executescript(re.search(r"CREATE TABLE IF NOT EXISTS chat_drops.*?;\n(?:CREATE INDEX.*?;\n)*", SCHEMA, re.S).group(0))
        super().__init__(c)
        self.kv = {}

    @asynccontextmanager
    async def tx(self):
        yield Tx(self.c)

    async def get_setting(self, key, default=None):
        return json.loads(self.kv[key]) if key in self.kv else default

    async def set_setting(self, key, value):
        self.kv[key] = json.dumps(value)


class FakeGifter:
    def __init__(self):
        self.sent = []
        self.fail = None

    async def buy_gift(self, gift_id, user_id, username, text="", hide_name=False, chat=None, msg_id=None):
        if self.fail:
            raise self.fail
        self.sent.append((gift_id, user_id))

    async def status(self, fresh=False):
        return {"state": "ready", "username": "relay", "stars": 1000}


class FakeBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **kw):
        self.messages.append(text)

    async def get_available_gifts(self):
        g = lambda i, p, e: SimpleNamespace(id=str(i), star_count=p, sticker=SimpleNamespace(emoji=e),
                                            total_count=None, remaining_count=None)
        return SimpleNamespace(gifts=[g(5170233102089322756, 15, "🧸"), g(5168103777563050263, 25, "🌹")])


class FakeNotifier:
    def __init__(self):
        self.dms = []

    async def dm(self, uid, text):
        self.dms.append((uid, text))


TEDDY = {"gift_id": "5170233102089322756", "label": "🧸 15★", "price": 15}
ROSE = {"gift_id": "5168103777563050263", "label": "🌹 25★", "price": 25}
_ids = iter(range(1, 10**9))


def msg(uid, text, **kw):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=uid, is_bot=False, full_name=f"User {uid}", username=f"u{uid}"),
        text=text, caption=None, forward_origin=kw.get("fwd"), via_bot=None, sender_chat=None,
        date=datetime.now(timezone.utc), chat=SimpleNamespace(id=-100, username="teddychat"), message_id=next(_ids))


@pytest.fixture
def env(monkeypatch):
    gifter = FakeGifter()
    monkeypatch.setattr(cd, "gifter", gifter)
    db, notifier = FakeDB(), FakeNotifier()
    drops = cd.ChatDrops(db, FakeBot(), notifier, owner_ids=lambda: [1])
    return SimpleNamespace(drops=drops, db=db, gifter=gifter, notifier=notifier)


def run(coro):
    return asyncio.run(coro)


def cfg(**kw):
    return {**cd.DEFAULTS, "enabled": True, "count_every": 0, "cooldown": 0, "user_day_limit": 1000,
            "day_limit": 100000, "day_budget": 10_000_000, "announce": False, **kw}


async def drain(drops):
    while not drops.queue.empty():
        item = drops.queue.get_nowait()
        drop_id, chat, m = item if isinstance(item, tuple) else (item, None, None)
        await drops._deliver(drop_id, chat, m)


def test_roll_follows_chances():
    rng = random.Random(1)
    prizes = [{**TEDDY, "chance": 2}, {**ROSE, "chance": 1}]
    hits = [cd.roll(prizes, rng) for _ in range(200_000)]
    teddy = sum(1 for h in hits if h and h["price"] == 15)
    rose = sum(1 for h in hits if h and h["price"] == 25)
    assert 3700 < teddy < 4300 and 1800 < rose < 2200


def test_clean_settings_rejects_over_100_and_duplicates():
    with pytest.raises(ApiError):
        cd.clean_settings(cfg(prizes=[{**TEDDY, "chance": 60}, {**ROSE, "chance": 50}]))
    with pytest.raises(ApiError):
        cd.clean_settings(cfg(prizes=[{**TEDDY, "chance": 1}, {**TEDDY, "chance": 1}]))
    ok = cd.clean_settings(cfg(prizes=[{**TEDDY, "chance": "0.5"}]))
    assert ok["prizes"][0]["chance"] == 0.5


def test_win_is_bought_by_relayer_and_hidden_from_players(env):
    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}], announce=True))
        await env.drops.on_message(msg(7, "всем привет, как дела?"))
        await drain(env.drops)
    run(go())
    assert env.gifter.sent == [(5170233102089322756, 7)]
    row = run(env.db.one("SELECT status, user_id FROM chat_drops"))
    assert row == {"status": "sent", "user_id": 7}
    assert env.notifier.dms == []          # игроку бот ничего не пишет


def test_antispam_short_duplicate_forward_command_flood(env):
    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}], count_every=20))
        for m in [msg(5, "hi"), msg(5, "/start please"), msg(5, "переслано сюда", fwd=object())]:
            await env.drops.on_message(m)
        await env.drops.on_message(msg(5, "нормальное сообщение"))
        await env.drops.on_message(msg(5, "нормальное сообщение"))      # повтор
        await env.drops.on_message(msg(5, "другое сообщение"))          # раньше 20 секунд
        await drain(env.drops)
    run(go())
    assert len(env.gifter.sent) == 1


def test_limits_and_budget(env):
    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}], user_day_limit=1, day_limit=3, day_budget=30))
        for uid in range(1, 6):
            await env.drops.on_message(msg(uid, f"сообщение от {uid}"))
            await env.drops.on_message(msg(uid, f"ещё одно от {uid}"))
        await drain(env.drops)
    run(go())
    assert len(env.gifter.sent) == 2            # бюджет 30 ★ = два мишки, по одному на человека
    assert len({u for _, u in env.gifter.sent}) == 2


def test_cooldown(env):
    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}], cooldown=3600))
        await env.drops.on_message(msg(9, "первое сообщение"))
        await env.drops.on_message(msg(9, "второе сообщение"))
        await drain(env.drops)
    run(go())
    assert len(env.gifter.sent) == 1


def test_disabled_or_no_prizes(env):
    async def go():
        await env.drops.save(cfg(enabled=False, prizes=[{**TEDDY, "chance": 100}]))
        await env.drops.on_message(msg(3, "сообщение"))
        await env.drops.save(cfg(prizes=[]))
        await env.drops.on_message(msg(3, "другое сообщение"))
    run(go())
    assert env.drops.queue.empty() and run(env.db.one("SELECT COUNT(*) n FROM chat_drops"))["n"] == 0


def test_no_funds_fails_frees_budget_and_alerts_owner_once(env):
    env.gifter.fail = SendError("funds", "Не хватает звёзд на аккаунте для призов")

    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}], day_budget=15))
        await env.drops.on_message(msg(1, "сообщение раз"))
        await drain(env.drops)
        await env.drops.on_message(msg(2, "сообщение два"))
        await drain(env.drops)
    run(go())
    rows = run(env.db.all("SELECT status FROM chat_drops"))
    assert [r["status"] for r in rows] == ["failed", "failed"]   # неудача не съела дневной бюджет
    assert len(env.notifier.dms) == 1 and "звёзд" in env.notifier.dms[0][1]


def test_unclear_is_never_retried(env):
    env.gifter.fail = SendError("other", "Telegram не ответил", unclear=True)

    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}]))
        await env.drops.on_message(msg(1, "сообщение раз"))
        await drain(env.drops)
    run(go())
    assert run(env.db.one("SELECT status FROM chat_drops"))["status"] == "unclear"


def test_restart_marks_sending_unclear_and_requeues_pending(env):
    async def go():
        now = int(time.time())
        for st in ("sending", "pending"):
            await env.db.run("INSERT INTO chat_drops(created_at, day, user_id, gift_id, label, price, status) "
                             "VALUES (?, ?, 1, ?, 'x', 15, ?)", (now, cd.today(), TEDDY["gift_id"], st))
        await env.drops.load()
        await drain(env.drops)
    run(go())
    rows = run(env.db.all("SELECT status FROM chat_drops ORDER BY id"))
    assert [r["status"] for r in rows] == ["unclear", "sent"]


def test_summary_for_admin(env):
    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}]))
        await env.drops.on_message(msg(4, "привет всем"))
        await drain(env.drops)
        return await env.drops.summary()
    s = run(go())
    assert s["today"] == {"count": 1, "stars": 15} and s["catalog"][0]["emoji"] == "🧸"
    assert s["account"]["username"] == "relay" and s["recent"][0]["status"] == "sent"


def test_admins_skip_unless_allowed_and_diagnostics(env):
    async def go():
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}]))
        await env.drops.on_message(msg(11, "пишет админ чата"), admin=True)
        await env.drops.save(cfg(prizes=[{**TEDDY, "chance": 100}], admins_play=True))
        await env.drops.on_message(msg(11, "теперь админ участвует"), admin=True)
        await env.drops.on_message(msg(12, "/start"))
        await drain(env.drops)
        return await env.drops.summary()
    s = run(go())
    assert env.gifter.sent == [(5170233102089322756, 11)]
    reasons = {r["key"]: r["n"] for r in s["diag"]["reasons"]}
    assert s["diag"]["seen"] == 3 and reasons == {"admin": 1, "won": 1, "command": 1}


def test_post_text_template(env):
    env.drops.cfg = {**env.drops.cfg, "post_text": "{user} выиграл подарок {gift} за сообщение! <x>"}
    t = env.drops._post_text({"user_id": 5, "username": "DalmapW", "name": "D", "label": "💝 15★"})
    assert t == "@DalmapW выиграл подарок 💝 за сообщение! &lt;x&gt;"
    t = env.drops._post_text({"user_id": 5, "username": None, "name": "Ян <3", "label": "🧸 15★"})
    assert t.startswith('<a href="tg://user?id=5">Ян &lt;3</a>')


def test_post_url_must_be_link():
    with pytest.raises(ApiError):
        cd.clean_settings(cfg(post_url="javascript:alert(1)"))
    assert cd.clean_settings(cfg(post_url="https://t.me/x"))["post_url"] == "https://t.me/x"


def ent(kind, offset, length, **kw):
    return SimpleNamespace(type=kind, offset=offset, length=length, **kw)


def test_premium_emoji_from_bot_message():
    # «🔥 {user} выиграл!» - 🔥 премиум (2 единицы UTF-16), «выиграл» жирным; эмодзи перед текстом тоже в UTF-16
    text = "🔥 {user} выиграл & <ура>"
    ents = [ent("custom_emoji", 0, 2, custom_emoji_id="5368324170671202286"), ent("bold", 10, 7)]
    tpl = cd.entities_to_template(text, ents)
    assert tpl == '<tg-emoji emoji-id="5368324170671202286">🔥</tg-emoji> {user} <b>выиграл</b> & <ура>'
    out = cd.render_html(tpl, {"user": "@Dalma"})
    assert out == '<tg-emoji emoji-id="5368324170671202286">🔥</tg-emoji> @Dalma <b>выиграл</b> &amp; &lt;ура&gt;'
    assert cd.plain_text(tpl) == "🔥 {user} выиграл & <ура>"


def test_set_post_and_button_from_bot(env):
    async def go():
        await env.drops.set_from_bot("post", "😎 {user} забрал {gift}",
                                     [ent("custom_emoji", 0, 2, custom_emoji_id="111")])
        await env.drops.set_from_bot("button", "⭐ Дешёвые звёзды", [ent("custom_emoji", 0, 1, custom_emoji_id="222")])
    run(go())
    c = env.drops.cfg
    assert c["post_text"] == '<tg-emoji emoji-id="111">😎</tg-emoji> {user} забрал {gift}'
    assert c["post_button"] == "Дешёвые звёзды" and c["post_button_emoji"] == "222"
    t = env.drops._post_text({"user_id": 5, "username": "D", "label": "💝 15★"})
    assert t == '<tg-emoji emoji-id="111">😎</tg-emoji> @D забрал 💝'
    assert env.drops._post_text({"user_id": 5, "username": "D", "label": "💝 15★"}, premium=False) == "😎 @D забрал 💝"
    # кнопка без премиум-эмодзи - иконка сбрасывается
    run(env.drops.set_from_bot("button", "Пополнить", []))
    assert env.drops.cfg["post_button_emoji"] == ""


def test_post_text_length_counts_visible_text():
    long = '<tg-emoji emoji-id="1">🔥</tg-emoji>' * 100 + "а" * 700
    assert cd.clean_settings(cfg(post_text=long))["post_text"] == long
    with pytest.raises(ApiError):
        cd.clean_settings(cfg(post_text="а" * 901))


def test_admin_save_keeps_post_text_set_from_bot(env):
    async def go():
        await env.drops.set_from_bot("post", "😎 {user}", [ent("custom_emoji", 0, 2, custom_emoji_id="111")])
        stale = {k: v for k, v in cfg(prizes=[{**TEDDY, "chance": 5}]).items() if k not in cd.POST_FIELDS}
        await env.drops.save(stale)               # вкладка админки, открытая до /droppost, текст не трогали
    run(go())
    assert env.drops.cfg["post_text"] == '<tg-emoji emoji-id="111">😎</tg-emoji> {user}'
    assert env.drops.cfg["prizes"][0]["chance"] == 5


class PostBot:
    def __init__(self, fail_premium=False):
        self.sent, self.pins, self.unpins, self.n = [], [], [], 100
        self.fail_premium = fail_premium

    async def me(self):
        return SimpleNamespace(username="teddybot")

    async def send_message(self, chat_id, text, **kw):
        if self.fail_premium and "tg-emoji" in text:
            raise RuntimeError("Telegram server says - Bad Request: can't use custom emoji")
        self.n += 1
        rp = kw.get("reply_parameters")
        self.sent.append((chat_id, text, rp.message_id if rp else None, kw.get("reply_markup")))
        return SimpleNamespace(message_id=self.n)

    async def pin_chat_message(self, chat_id, message_id, disable_notification=False):
        self.pins.append((chat_id, message_id, disable_notification))

    async def unpin_chat_message(self, chat_id, message_id=None):
        self.unpins.append((chat_id, message_id))


@pytest.fixture
def fake_aiogram(monkeypatch):
    import sys
    import types
    t = types.ModuleType("aiogram.types")
    t.BufferedInputFile = lambda *a, **k: a
    t.InlineKeyboardButton = lambda **k: k
    t.InlineKeyboardMarkup = lambda **k: k
    t.ReplyParameters = lambda **k: SimpleNamespace(**k)
    monkeypatch.setitem(sys.modules, "aiogram", types.ModuleType("aiogram"))
    monkeypatch.setitem(sys.modules, "aiogram.types", t)


def test_post_replies_to_winner_and_pins(env, fake_aiogram, monkeypatch):
    bot = PostBot()
    env.drops.bot = bot
    monkeypatch.setattr(env.drops, "_chat_id", lambda: -100500)
    run(env.drops.set_from_bot("button", "⭐ Звёзды", [ent("custom_emoji", 0, 1, custom_emoji_id="222")]))
    env.drops.cfg = {**env.drops.cfg, "announce": True, "post_url": "https://t.me/zvezdych"}
    row = {"user_id": 5, "username": "D", "label": "💝 15★"}
    run(env.drops._announce(row, 777))
    run(env.drops._announce(row, 778))
    assert [(c, r) for c, _, r, _ in bot.sent] == [(-100500, 777), (-100500, 778)]
    assert bot.sent[0][3]["inline_keyboard"][0][0]["icon_custom_emoji_id"] == "222"
    assert bot.pins == [(-100500, 101, True), (-100500, 102, True)]
    assert bot.unpins == [(-100500, 101)]          # прошлый пост откреплён


def test_post_falls_back_to_plain_emoji(env, fake_aiogram):
    bot = PostBot(fail_premium=True)
    env.drops.bot = bot
    run(env.drops.set_from_bot("post", "😎 {user}", [ent("custom_emoji", 0, 2, custom_emoji_id="111")]))
    msg, premium = run(env.drops._send_post(1, {"user_id": 5, "username": "D", "label": "💝 15★"}, reply_to=9))
    assert premium is False and bot.sent[0][1] == "😎 @D" and bot.sent[0][2] == 9


def test_no_button_without_link(env, fake_aiogram):
    bot = PostBot()
    env.drops.bot = bot
    env.drops.cfg = {**env.drops.cfg, "post_button": "Канал", "post_url": ""}
    run(env.drops._send_post(1, {"user_id": 5, "username": "D", "label": "💝 15★"}))
    assert bot.sent[0][3] is None


def test_photo_post_uses_file_id(env, fake_aiogram):
    sent = []

    class PhotoBot(PostBot):
        async def send_photo(self, chat_id, photo, caption=None, **kw):
            sent.append((chat_id, photo, caption))
            return SimpleNamespace(message_id=1)

    env.drops.bot = PhotoBot()
    run(env.drops.set_image("AgACAgIAAxkBAAI"))
    run(env.drops._send_post(-100, {"user_id": 5, "username": "D", "label": "💝 15★"}))
    assert sent and sent[0][1] == "AgACAgIAAxkBAAI" and "@D" in sent[0][2]
    run(env.drops.clear_image())
    assert env.drops.cfg["post_image"] == ""


def test_bind_chat_survives_restart(env):
    async def go():
        await env.drops.bind_chat(-100777, "Звёздыч чат", "zvezdchat")
        again = cd.ChatDrops(env.db, FakeBot(), env.notifier, owner_ids=lambda: [1])
        await again.load()
        return again
    again = run(go())
    assert again._chat_id() == -100777 and again.chat["title"] == "Звёздыч чат"


def test_test_post_needs_chat(env):
    with pytest.raises(ApiError):
        run(env.drops.test_post({"id": 1, "first_name": "A"}))


@pytest.fixture
def admin_mod(monkeypatch):
    """Модуль админки без настоящего aiogram: нужны только разбор чисел и тексты экранов."""
    import importlib
    import sys
    import types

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
    tp = types.ModuleType("aiogram.types")
    tp.CallbackQuery = tp.Message = object
    tp.InlineKeyboardButton = lambda **k: k
    tp.InlineKeyboardMarkup = lambda **k: k
    for name, mod in (("aiogram", ag), ("aiogram.filters", flt), ("aiogram.types", tp)):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "zvezdych.admin", raising=False)
    return importlib.import_module("zvezdych.admin")


def test_admin_parsing(admin_mod):
    a = admin_mod
    assert a.parse_seconds("30") == 30 and a.parse_seconds("10м") == 600 and a.parse_seconds("2ч") == 7200
    assert a.parse_seconds("1д") == 86400 and a.parse_seconds("1.5h") == 5400
    with pytest.raises(ApiError):
        a.parse_seconds("завтра")
    assert a.parse_chance("0,5%") == 0.5
    assert a.secs(3600) == "1 ч" and a.secs(90) == "90 сек"


def test_admin_screens_and_prize_input(env, admin_mod):
    adm = admin_mod.Admin(env.drops, None, lambda: [1])
    answers = []

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            answers.append(text)

    async def go():
        await env.drops.save(cfg(enabled=False))
        adm.wait[1] = ("chance", TEDDY["gift_id"])
        await adm.on_input(M("2,5"))
        adm.wait[1] = ("num", "cooldown")
        await adm.on_input(M("30м"))
        adm.wait[1] = ("num", "day_budget")
        await adm.on_input(M("много"))           # ошибка - ждём дальше
        return await adm.screen_main()
    text, _ = run(go())
    assert env.drops.cfg["prizes"][0]["chance"] == 2.5 and env.drops.cfg["prizes"][0]["price"] == 15
    assert env.drops.cfg["cooldown"] == 1800
    assert adm.wait[1] == ("num", "day_budget") and "целое" in answers[-1]
    assert "🧸 15★ — 2.5%" in text and "ничего — 97.5%" in text and "не привязан" in text


def test_admin_giveaway_flow(env, admin_mod, monkeypatch):
    created = []

    class G:
        async def received(self, key):
            return {1}

        async def create(self, d, owner_id):
            created.append((d, owner_id))
            return 7

        async def recent(self, n=5):
            return []

    class Gf:
        async def comments(self, peer, post_id):
            assert peer == "zvezd_chan" and post_id == 12
            return {"title": "Звёздыч", "chat_id": -1009, "users": [
                {"user_id": i, "username": None, "name": f"U{i}", "msg_id": i} for i in (1, 2, 3)]}

        async def status(self, fresh=False):
            return {"state": "ready", "stars": 20}

    monkeypatch.setattr(admin_mod, "gifter", Gf())
    adm = admin_mod.Admin(env.drops, G(), lambda: [1])
    out = []

    class Note:
        async def edit_text(self, text, **kw):
            out.append(text)

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=1, first_name="A", username="a")

        async def answer(self, text, **kw):
            out.append(text)
            return Note()

    class CQ:
        def __init__(self, data):
            self.data, self.from_user = data, SimpleNamespace(id=1, first_name="A", username="a")
            self.message = M("")

        async def answer(self, *a, **k):
            pass

    async def go():
        await adm.on_link(M("https://t.me/zvezd_chan/12"))
        await adm.on_input(M("5"))                     # больше, чем есть новых - покажет предупреждение
        await adm.on_ga_button(CQ("ga:mode"), "ga:mode")
        await adm.on_ga_button(CQ("ga:photo"), "ga:photo")
        await adm.on_ga_button(CQ("ga:go"), "ga:go")
    run(go())
    assert "Нашёл <b>3</b>" in out[1] and "из них 1 уже получали" in out[1]
    assert any("получат все они" in t and "не хватает звёзд" in t for t in out)
    d, owner = created[0]
    assert owner == 1 and d["count"] == 5 and d["mode"] == "random" and d["gift"]["emoji"] == "🧸"
    assert d["photo_only"] is True
    assert d["delay"] == (30, 60) and d["chat_id"] == -1009 and 1 not in adm.drafts


def test_admin_raffle_wizard(env, admin_mod, monkeypatch):
    from zvezdych import raffles as rf
    published = []

    class R:
        label = staticmethod(rf.Raffles.label)
        ends_at = staticmethod(rf.Raffles.ends_at)

        async def publish(self, d, owner_id):
            published.append((d, owner_id))
            return {"id": 3}

        async def recent(self, n=6):
            return []

    class Gf:
        async def status(self, fresh=False):
            return {"state": "ready", "stars": 1000}

    monkeypatch.setattr(admin_mod, "gifter", Gf())
    adm = admin_mod.Admin(env.drops, None, lambda: [1], R())
    out = []

    class M:
        def __init__(self, text, entities=None):
            self.text, self.entities, self.photo, self.caption = text, entities or [], None, None
            self.from_user = SimpleNamespace(id=1, first_name="A", username="a")
            self.chat = SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            out.append(text)

    class CQ:
        def __init__(self, data):
            self.data, self.from_user = data, SimpleNamespace(id=1, first_name="A", username="a")
            self.message = M("")

        async def answer(self, *a, **k):
            pass

    async def go():
        await env.drops.bind_chat(-100777, "Звёздыч чат", None)
        await adm.on_rf_button(CQ("rf:new"), "rf:new")
        adm.wait[1] = ("rf_text",)
        await adm.on_input(M("Розыгрыш 3 мишек!", [ent("bold", 0, 8)]))
        adm.wait[1] = ("rf_n",)
        await adm.on_input(M("3"))
        adm.wait[1] = ("rf_end",)
        await adm.on_input(M("через 2ч"))
        adm.wait[1] = ("rf_n",)
        await adm.on_input(M("9999"))                 # ошибка
        screen = await adm.on_rf_button(CQ("rf:end"), "rf:end")
        await adm.on_rf_button(CQ("rf:go"), "rf:go")
        return screen
    screen = run(go())
    d, owner = published[0]
    assert owner == 1 and d["text"].startswith("<b>Розыгрыш</b>") and d["winners"] == 3
    assert d["chat"]["id"] == -100777 and d["gift"]["emoji"] == "🧸" and d["ends_at"] is None
    assert d["end_i"] == (rf.DEFAULT_END + 1) % len(rf.ENDS)
    assert any("Победителей: <b>3</b>" in t and "всего <b>45★</b>" in t for t in out)
    assert any("от 1 до 500" in t for t in out) and "через 3 д" in screen[0]


def test_admin_raffle_nft_picker(env, admin_mod, monkeypatch):
    from zvezdych import raffles as rf
    published = []
    nfts = [{"slug": "A-1", "title": "Pepe #1", "msg_id": 1, "fee": 25, "can_transfer_at": None},
            {"slug": "B-2", "title": "Cap #2", "msg_id": 2, "fee": 0, "can_transfer_at": None},
            {"slug": "C-3", "title": "Bear #3", "msg_id": 3, "fee": 0, "can_transfer_at": 4_000_000_000},
            {"slug": "D-4", "title": "Busy #4", "msg_id": 4, "fee": 0, "can_transfer_at": None}]

    class R:
        label = staticmethod(rf.Raffles.label)
        ends_at = staticmethod(rf.Raffles.ends_at)

        async def reserved(self):
            return {"D-4"}

        async def publish(self, d, owner_id):
            published.append(d)
            return {"id": 1}

        async def recent(self, n=6):
            return []

    class Gf:
        async def status(self, fresh=False):
            return {"state": "ready", "stars": 10}

        async def nfts(self):
            return nfts

    monkeypatch.setattr(admin_mod, "gifter", Gf())
    adm = admin_mod.Admin(env.drops, None, lambda: [1], R())

    class CQ:
        def __init__(self, data):
            self.data, self.from_user = data, SimpleNamespace(id=1)
            self.message = SimpleNamespace(chat=SimpleNamespace(id=1))

        async def answer(self, *a, **k):
            pass

    async def go():
        adm.rdrafts[1] = {"text": "Розыгрыш", "photo": None, "chat": {"id": -1, "title": "Ч"}, "winners": 1,
                          "gift": None, "prize_kind": "gift", "items": [], "end_i": rf.DEFAULT_END, "ends_at": None,
                          "required": [], "button": "🎉 Участвовать"}
        picker = await adm.on_rf_button(CQ("rf:nft:0"), "rf:nft:0")
        await adm.on_rf_button(CQ("rf:nt:1"), "rf:nt:1")       # Cap - 1-е место
        await adm.on_rf_button(CQ("rf:nt:0"), "rf:nt:0")       # Pepe - 2-е
        after = await adm.on_rf_button(CQ("rf:nft:0"), "rf:nft:0")
        screen = await adm.on_rf_button(CQ("rf:d"), "rf:d")
        await adm.on_rf_button(CQ("rf:go"), "rf:go")
        return picker, after, screen
    picker, after, screen = run(go())
    labels = [r[0]["text"] for r in picker[1]["inline_keyboard"] if r]
    assert not any("Busy" in t for t in labels) and any(t.startswith("⏳ Bear #3") for t in labels)
    labels = [r[0]["text"] for r in after[1]["inline_keyboard"] if r]
    assert "🥇 Cap #2" in labels and "🥈 Pepe #1 · 25★" in labels
    assert "Победителей: <b>2</b>" in screen[0] and "<b>25★</b>" in screen[0] and "🥇 Cap #2" in screen[0]
    assert [it["slug"] for it in published[0]["items"]] == ["B-2", "A-1"] and published[0]["prize_kind"] == "nft"


def test_drop_post_with_video(env, fake_aiogram):
    sent = []

    class VideoBot(PostBot):
        async def send_video(self, chat_id, video, caption=None, **kw):
            sent.append((chat_id, video, caption))
            return SimpleNamespace(message_id=1)

    env.drops.bot = VideoBot()
    run(env.drops.set_image("video:BAACvid"))
    run(env.drops._send_post(-100, {"user_id": 5, "username": "D", "label": "💝 15★"}))
    assert sent and sent[0][1] == "BAACvid" and "@D" in sent[0][2]
