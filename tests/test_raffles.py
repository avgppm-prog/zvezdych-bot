"""Розыгрыши: время итогов, участие и подписка, проверяемая жеребьёвка, итоги внизу поста (кнопка и счётчик
остаются), замена, довыдача, НФТ-призы, страница проверки, отмена."""
import asyncio
import json
import sys
import types
from types import SimpleNamespace

import pytest

from test_giveaways import FakeDB, FakeGifter, Notifier
from zvezdych import giveaways as gw
from zvezdych import raffles as rf
from zvezdych.checkpage import Telegraph
from zvezdych.errors import ApiError
from zvezdych.gifter import SendError

TEDDY = {"id": "5170233102089322756", "emoji": "🧸", "price": 15}
NOW = 1_765_000_000          # 06.12.2025 08:46 МСК
NFTS = [{"slug": "PlushPepe-12", "title": "Plush Pepe #12", "msg_id": 501, "fee": 25, "can_transfer_at": None},
        {"slug": "DurovsCap-7", "title": "Durov's Cap #7", "msg_id": 502, "fee": 0, "can_transfer_at": None}]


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
        self.sent, self.edits, self.markups, self.members = [], [], [], {}
        self.n = 100

    async def send_message(self, chat_id, text, **kw):
        self.n += 1
        self.sent.append((chat_id, text, kw))
        return SimpleNamespace(message_id=self.n)

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        return await self.send_message(chat_id, caption, photo=photo, **kw)

    async def send_video(self, chat_id, video, caption=None, **kw):
        return await self.send_message(chat_id, caption, video=video, **kw)

    async def send_animation(self, chat_id, animation, caption=None, **kw):
        return await self.send_message(chat_id, caption, animation=animation, **kw)

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)
        self.markups.append(kw.get("reply_markup"))

    async def edit_message_caption(self, **kw):
        self.edits.append(kw["caption"])
        self.markups.append(kw.get("reply_markup"))

    async def edit_message_reply_markup(self, **kw):
        self.markups.append(kw["reply_markup"])

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.members.get((chat_id, user_id), "left"))


class SettingsDB(FakeDB):
    async def get_setting(self, key, default=None):
        r = self.c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    async def set_setting(self, key, value):
        self.c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, json.dumps(value)))


@pytest.fixture
def env(monkeypatch):
    g = FakeGifter()
    monkeypatch.setattr(gw, "gifter", g)

    async def nosleep(s):
        pass
    pages = []

    async def post(method, params):
        if method == "createAccount":
            return {"access_token": "tok"}
        pages.append((params["title"], json.loads(params["content"])))
        return {"url": f"https://telegra.ph/page-{len(pages)}"}
    db, n, bot = SettingsDB(), Notifier(), Bot()
    ga = gw.Giveaways(db, n, sleep=nosleep)
    return SimpleNamespace(g=g, n=n, bot=bot, db=db, ga=ga, pages=pages,
                           r=rf.Raffles(db, bot, ga, n, Telegraph(db, post=post)))


def user(i, username=None):
    return SimpleNamespace(id=i, first_name=f"U{i}", last_name=None, username=username, is_bot=False)


def draft(**kw):
    d = {"text": "<b>Розыгрыш</b> мишек!", "photo": None, "chat": {"id": -1001, "title": "Канал", "username": "zv"},
         "winners": 2, "gift": TEDDY, "end_i": rf.DEFAULT_END, "ends_at": None, "required": [],
         "button": "🎉 Участвовать", "prize_kind": "gift", "items": []}
    d.update(kw)
    return d


def run(coro):
    return asyncio.run(coro)


async def settle(env):
    for _ in range(5):
        for t in list(env.ga.tasks.values()):
            await t
        await asyncio.sleep(0)


def expected_order(seed, ids):
    """Независимый пересчёт жеребьёвки - как написано на странице проверки."""
    import hashlib
    h = lambda s: hashlib.sha256(s.encode()).hexdigest()  # noqa: E731
    L = h("\n".join(map(str, ids)))
    left, out = list(range(len(ids))), []
    for k in range(len(ids)):
        out.append(ids[left.pop(int(h(f"{seed}:{L}:{k}"), 16) % len(left))])
    return out


async def joined(env, n_members, **kw):
    r = await env.r.publish(draft(**kw), 1)
    for i in range(1, n_members + 1):
        await env.r.join(r["id"], user(i, username=f"u{i}" if i % 2 else None))
    return await env.r.get(r["id"])


def test_parse_when():
    assert rf.parse_when("2ч", NOW) == NOW + 7200 and rf.parse_when("через 30м", NOW) == NOW + 1800
    assert rf.when_text(rf.parse_when("18:00", NOW)) == "06.12 в 18:00 МСК"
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
        d = await env.r.join(r["id"], SimpleNamespace(**{**vars(user(9)), "is_bot": True}))
        await env.r.flush_counts()
        return r, a, b, c, d, await env.r.get(r["id"])
    r, a, b, c, d, r2 = run(go())
    chat, text, kw = env.bot.sent[0]
    assert chat == -1001 and text == "<b>Розыгрыш</b> мишек!"           # только текст владельца
    assert rf.sha(r["seed"]) == r["commit_hash"]
    kb = kw["reply_markup"]["inline_keyboard"]
    assert kb == [[{"text": "🎉 Участвовать (0)", "callback_data": f"rj:{r['id']}"}]]       # одна кнопка
    assert "@sponsor" in a and b.startswith("🎉") and "уже участвуешь" in c and "Боты" in d
    assert r2["members_n"] == 1 and env.bot.markups[-1]["inline_keyboard"][0][0]["text"] == "🎉 Участвовать (1)"


def test_draw_is_verifiable_and_results_appended(env):
    async def go():
        r = await joined(env, 10, winners=3)
        await env.r.draw(r["id"])
        await settle(env)
        return r, await env.r.get(r["id"])
    r, r2 = run(go())
    assert env.g.sent == expected_order(r["seed"], list(range(1, 11)))[:3]      # жеребьёвку можно пересчитать
    assert r2["status"] == "done" and r2["check_url"] == "https://telegra.ph/page-1"
    final = env.bot.edits[-1]
    assert final.startswith(r["post_html"])                 # исходный пост не тронут, итоги - внизу
    assert "🏁 <b>Итоги</b> · участников: 10" in final and "🥇" in final and "🥉" in final
    assert len(env.bot.sent) == 1                           # отдельных сообщений нет
    assert final.endswith(f'\n\n<i><a href="{r2["check_url"]}">Проверить результаты</a></i>')
    kb = env.bot.markups[-1]["inline_keyboard"]
    assert kb == [[{"text": "🎉 Участвовать (10)", "callback_data": f"rj:{r['id']}"}]]
    title, content = env.pages[0]
    page = json.dumps(content, ensure_ascii=False)
    assert r["seed"] in page and r["commit_hash"] in page and rf.list_hash(list(range(1, 11))) in page
    assert "шаг 0" in page and "id 10" in page
    assert "завершён" in run(env.r.join(r["id"], user(50)))      # после итогов не вступить


def test_refusing_winner_replaced_by_reserve(env):
    async def go():
        r = await joined(env, 7, winners=2)
        order = expected_order(r["seed"], list(range(1, 8)))
        env.g.fail = {order[0]: [SendError("refused", "не принимает")]}
        await env.r.draw(r["id"])
        await settle(env)
        return order
    order = run(go())
    assert env.g.sent == order[1:3]
    assert "пропущен: не принимает" in json.dumps(env.pages[0][1], ensure_ascii=False)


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
    assert sorted(env.g.sent) == [1, 3] and "выбыл" in json.dumps(env.pages[0][1], ensure_ascii=False)


def test_funds_then_redeliver(env):
    async def go():
        r = await joined(env, 8, winners=3)
        order = expected_order(r["seed"], list(range(1, 9)))
        env.g.fail = {order[1]: [SendError("funds", "Не хватает звёзд на релеере")]}
        await env.r.draw(r["id"])
        await settle(env)
        mid = await env.r.get(r["id"])
        edits_mid = list(env.bot.edits)
        await env.r.redeliver(r["id"])                          # пополнили звёзды
        await settle(env)
        return order, mid, edits_mid, await env.r.get(r["id"])
    order, mid, edits_mid, end = run(go())
    assert mid["status"] == "delivering" and "Итоги</b>" not in edits_mid[-1]     # пока не выдано - итогов нет
    assert env.g.sent == order[:3] and end["status"] == "done" and "🥉" in env.bot.edits[-1]


def test_nft_prizes_by_place(env):
    async def go():
        r = await joined(env, 5, prize_kind="nft", items=NFTS, winners=99)
        assert r["winners"] == 2 and r["post_html"] == "<b>Розыгрыш</b> мишек!"
        with pytest.raises(ApiError):                                   # тот же НФТ во второй розыгрыш - нельзя
            await env.r.publish(draft(prize_kind="nft", items=NFTS[:1]), 1)
        order = expected_order(r["seed"], list(range(1, 6)))
        env.g.fail = {order[0]: [SendError("refused", "не принимает")]}
        await env.r.draw(r["id"])
        await settle(env)
        return order, await env.r.reserved()
    order, reserved = run(go())
    assert env.g.nft == [(order[1], "PlushPepe-12"), (order[2], "DurovsCap-7")]   # 1-е место - первый НФТ
    final = env.bot.edits[-1]
    assert final.index("Plush Pepe #12</a>", final.index("Итоги")) < final.index("Durov&#x27;s Cap #7</a>",
                                                                                 final.index("Итоги"))
    assert reserved == set()                                            # всё передано - НФТ снова свободны


def test_nft_error_then_redeliver_rest(env):
    async def go():
        r = await joined(env, 5, prize_kind="nft", items=NFTS)
        env.g.fail = {"DurovsCap-7": [SendError("nft", "Этот НФТ пока нельзя передать")]}
        await env.r.draw(r["id"])
        await settle(env)
        mid = await env.r.get(r["id"])
        busy = await env.r.reserved()
        await env.r.redeliver(r["id"])
        await settle(env)
        return mid, busy, await env.r.get(r["id"])
    mid, busy, end = run(go())
    assert mid["status"] == "delivering" and busy == {"DurovsCap-7"}
    assert [s for _, s in env.g.nft] == ["PlushPepe-12", "DurovsCap-7"] and end["status"] == "done"
    assert len({u for u, _ in env.g.nft}) == 2


def test_long_results_cut_to_fit_photo_caption(env):
    async def go():
        r = await joined(env, 120, winners=60, photo="AgACphoto", text="Розыгрыш! " + "x" * 600)
        await env.r.draw(r["id"])
        await settle(env)
        return r
    run(go())
    final = env.bot.edits[-1]
    assert rf.tg_len(final) <= 1024 and "…и ещё" in final and "Проверить результаты" in final


def test_no_members(env):
    async def go():
        r = await env.r.publish(draft(), 1)
        await env.r.draw(r["id"])
        return await env.r.get(r["id"])
    r = run(go())
    assert r["status"] == "done" and "участников не было" in env.bot.edits[-1] and not env.g.sent


def test_cancel_keeps_button(env):
    async def go():
        r = await joined(env, 2)
        await env.r.cancel(r["id"])
        return await env.r.join(r["id"], user(9))
    assert "завершён" in run(go()) and "отменён" in env.bot.edits[-1]
    assert env.bot.markups[-1]["inline_keyboard"][0][0]["text"] == "🎉 Участвовать (2)"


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


def test_check_page_splits_big_lists(env):
    async def go():
        r = await joined(env, 1300, winners=1)
        await env.r.draw(r["id"])
        await settle(env)
    run(go())
    titles = [t for t, _ in env.pages]
    assert len(titles) == 4 and "участники 1–600" in titles[0] and titles[-1].startswith("Итоги розыгрыша")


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


def test_custom_prize_same_for_all(env):
    async def go():
        r = await joined(env, 6, prize_kind="custom", items=["100 ⭐ на баланс"], winners=2)
        await env.r.draw(r["id"])
        await settle(env)
        return r, await env.r.get(r["id"])
    r, r2 = run(go())
    assert r["post_html"] == "<b>Розыгрыш</b> мишек!" and r["winners"] == 2
    assert not env.g.sent and not env.ga.tasks                       # бот ничего не выдаёт сам
    order = expected_order(r["seed"], list(range(1, 7)))[:2]
    final = env.bot.edits[-1]
    assert r2["status"] == "done" and "Организатор свяжется" in final and final.count("100 ⭐ на баланс") == 2
    dm = env.n.dms[-1][1]
    assert "Приз выдаёшь сам" in dm and all(f"<code>{u}</code>" in dm for u in order)
    assert "🏆 победитель" in json.dumps(env.pages[0][1], ensure_ascii=False)


def test_custom_prize_by_place(env):
    async def go():
        r = await joined(env, 4, prize_kind="custom", items=["1000 ⭐", "500 ⭐", "Промокод"], winners=1)
        await env.r.draw(r["id"])
        await settle(env)
        return r
    r = run(go())
    assert r["winners"] == 3
    order = expected_order(r["seed"], list(range(1, 5)))
    final = env.bot.edits[-1][len(r["post_html"]):]
    lines = [x for x in final.split("\n") if x.startswith(("🥇", "🥈", "🥉"))]
    assert len(lines) == 3 and lines[0].endswith("— 1000 ⭐") and lines[2].endswith("— Промокод")
    assert (f"@u{order[0]}" if order[0] % 2 else f"tg://user?id={order[0]}") in lines[0]


def test_media_helpers():
    from zvezdych import media
    ns = SimpleNamespace
    assert media.from_message(ns(photo=[ns(file_id="s"), ns(file_id="big")])) == "big"
    assert media.from_message(ns(photo=None, animation=ns(file_id="g"), video=None, document=ns(mime_type="video/mp4",
                                                                                            file_id="g"))) == "animation:g"
    assert media.from_message(ns(photo=None, animation=None, video=ns(file_id="v"))) == "video:v"
    assert media.from_message(ns(photo=None, animation=None, video=None,
                                 document=ns(mime_type="video/quicktime", file_id="f"))) == "video:f"
    assert media.from_message(ns(photo=None, animation=None, video=None, document=ns(mime_type="application/pdf",
                                                                                   file_id="p"))) is None
    assert media.split("AgAC") == ("photo", "AgAC") and media.split("video:BA") == ("video", "BA")
    assert media.name("animation:x") == "GIF" and media.name(None) == "нет"


def test_video_post_and_results_in_caption(env):
    async def go():
        r = await joined(env, 3, winners=1, photo="video:BAACvid")
        await env.r.draw(r["id"])
        await settle(env)
        return r
    r = run(go())
    chat, text, kw = env.bot.sent[0]
    assert kw["video"] == "BAACvid" and kw["supports_streaming"] is True and "photo" not in kw
    assert env.bot.edits[-1].startswith(r["post_html"]) and "🏁 <b>Итоги</b>" in env.bot.edits[-1]


def test_button_opens_bot_and_join_in_dm(env):
    env.r.username = "zvezdych_bot"

    async def go():
        r = await env.r.publish(draft(), 1)
        a = (await env.r.join_text(r["id"], user(3)))[0]
        b = (await env.r.join_text(r["id"], user(3)))[0]
        await env.r.flush_counts()
        return r, a, b
    r, a, b = run(go())
    kb = env.bot.sent[0][2]["reply_markup"]["inline_keyboard"]
    assert kb == [[{"text": "🎉 Участвовать (0)", "url": f"https://t.me/zvezdych_bot?start=rf{r['id']}"}]]
    assert "Ты участвуешь в розыгрыше" in a and "https://t.me/zv/" in a and "уже участвуешь" in b
    assert env.bot.markups[-1]["inline_keyboard"][0][0]["text"] == "🎉 Участвовать (1)"


def test_raffle_bot_conditions(env):
    started = {2}

    async def api(token, method, params):
        if params["chat_id"] in started:
            return {"ok": True, "result": {}}
        return {"ok": False, "description": "Bad Request: chat not found"}
    env.r.bot_api = api
    mine = {"kind": "bot", "id": "bot:my_bot", "key": "bot:my_bot", "title": "@my_bot", "username": "my_bot",
            "url": "https://t.me/my_bot?start=rf", "token": "1:TOKEN"}
    other = {"kind": "bot", "id": "bot:other_bot", "key": "bot:other_bot", "title": "@other_bot",
             "username": "other_bot", "url": "https://t.me/other_bot", "token": None}
    chan = {"id": -1002, "title": "Спонсор", "username": "sponsor"}

    async def go():
        env.bot.members[(-1002, 1)] = env.bot.members[(-1002, 2)] = "member"
        r = await env.r.publish(draft(required=[chan, mine, other]), 1)
        rid = r["id"]
        text1, kb1 = await env.r.join_text(rid, user(1))              # не запускал ни одного бота
        env.r.seen[(rid, 2)] = NOW
        await env.r.confirm(rid, 2, now=NOW + 3)                      # слишком быстро
        early = await env.r.join_text(rid, user(2))
        await env.r.confirm(rid, 2, now=NOW + 9)
        ok = await env.r.join_text(rid, user(2))
        return rid, text1, kb1, early, ok, await env.r.get(rid)
    rid, text1, kb1, early, ok, r2 = run(go())
    assert "Запусти бота @my_bot" in text1 and "Запусти бота @other_bot" in text1 and "Спонсор" not in text1
    rows = kb1["inline_keyboard"]
    assert rows[0][0] == {"text": "🤖 @my_bot", "url": "https://t.me/my_bot?start=rf"}
    assert rows[-1][0] == {"text": "✅ Я выполнил", "callback_data": f"rc:{rid}"}
    assert early[1] is not None and "@other_bot" in early[0] and "@my_bot" not in early[0]   # свой бот уже запущен
    assert ok[1] is None and "Ты участвуешь" in ok[0] and r2["members_n"] == 1
    assert "TOKEN" not in text1


def test_raffle_bot_recheck_at_draw(env):
    started = {1, 2}

    async def api(token, method, params):
        return {"ok": params["chat_id"] in started, "description": "Forbidden: bot was blocked by the user"}
    env.r.bot_api = api
    mine = {"kind": "bot", "id": "bot:my_bot", "key": "bot:my_bot", "title": "@my_bot", "username": "my_bot",
            "url": "https://t.me/my_bot", "token": "1:T"}

    async def go():
        r = await env.r.publish(draft(winners=2, required=[mine]), 1)
        for i in (1, 2):
            await env.r.join(r["id"], user(i))
        started.discard(2)                                           # заблокировал бота партнёра до итогов
        await env.r.draw(r["id"])
        await settle(env)
    run(go())
    assert env.g.sent == [1]


def test_admin_raffle_bot_condition(env, monkeypatch):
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

    async def api(token, method, params):
        return {"ok": True, "result": {"username": "my_bot"}}
    env.r.bot_api = api
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], env.r, None)
    deleted = []

    class M:
        def __init__(self, text):
            self.text, self.photo = text, None
            self.from_user = SimpleNamespace(id=1)

        async def answer(self, text, **kw):
            pass

        async def delete(self):
            deleted.append(self.text)

    class CQ_:
        def __init__(self, data):
            self.data, self.from_user, self.message = data, SimpleNamespace(id=1), M("")

        async def answer(self, *a, **k):
            pass

    token = "123456:" + "Z" * 35

    async def go():
        adm.rdrafts[1] = draft()
        await adm.on_rf_button(CQ_("rf:subbot"), "rf:subbot")
        await adm.on_input(M("https://t.me/my_bot?start=raffle"))
        await adm.on_input(M(token))
        await adm.on_rf_button(CQ_("rf:subbot"), "rf:subbot")
        await adm.on_input(M("@other_bot"))
        await adm.on_input(M("-"))
        return adm.rdrafts[1]["required"], await adm.screen_rsubs(1)
    req, screen = run(go())
    assert [(c["key"], c["url"], c["token"]) for c in req] == [
        ("bot:my_bot", "https://t.me/my_bot?start=raffle", token), ("bot:other_bot", "https://t.me/other_bot", None)]
    assert deleted == [token] and "🔐 проверка по токену" in screen[0] and "ZZZZ" not in screen[0]
