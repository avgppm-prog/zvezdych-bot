"""Раздача по комментариям: ссылки, без повторений, замена отказавшихся, лимит, остановка, ошибки, перезапуск."""
import asyncio
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from zvezdych import giveaways as gw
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
        c.executescript(SCHEMA)
        super().__init__(c)

    @asynccontextmanager
    async def tx(self):
        yield Tx(self.c)


class FakeGifter:
    def __init__(self):
        self.sent = []
        self.nft = []
        self.fail = {}          # user_id -> [ошибки по очереди]

    async def buy_gift(self, gift_id, user_id, username, text="", hide_name=False, chat=None, msg_id=None,
                       name=None):
        errs = self.fail.get(user_id)
        if errs:
            raise errs.pop(0)
        self.sent.append(user_id)

    async def transfer(self, item, user_id, username, chat=None, msg_id=None, name=None):
        errs = self.fail.get(user_id) or self.fail.get(item["slug"])
        if errs:
            raise errs.pop(0)
        self.sent.append(user_id)
        self.nft.append((user_id, item["slug"]))
        return item.get("fee", 0)


class Notifier:
    def __init__(self):
        self.dms = []

    async def dm(self, uid, text):
        self.dms.append((uid, text))


@pytest.fixture
def env(monkeypatch):
    g = FakeGifter()
    monkeypatch.setattr(gw, "gifter", g)
    sleeps = []

    async def sleep(s):
        sleeps.append(s)

    n = Notifier()
    return SimpleNamespace(g=g, n=n, sleeps=sleeps, ga=gw.Giveaways(FakeDB(), n, sleep=sleep))


def users(*ids):
    return [{"user_id": i, "username": f"u{i}", "name": f"U{i}", "msg_id": 100 + i} for i in ids]


def draft(ids, count, mode="first", key="chan/5"):
    return {"link": "https://t.me/chan/5", "key": key, "title": "Канал", "chat_id": -1009, "users": users(*ids),
            "count": count, "mode": mode, "gift": {"id": "5170233102089322756", "emoji": "🧸", "price": 15},
            "delay": (30, 60)}


async def finish(ga, gid):
    await ga.tasks[gid]
    return await ga.db.one("SELECT * FROM giveaways WHERE id = ?", (gid,))


def run(coro):
    return asyncio.run(coro)


def test_parse_links():
    assert gw.parse_link("https://t.me/zvezdych_chan/123") == {
        "peer": "zvezdych_chan", "post_id": 123, "key": "zvezdych_chan/123", "link": "https://t.me/zvezdych_chan/123"}
    assert gw.parse_link("t.me/Chan_1/77?comment=5")["post_id"] == 77
    assert gw.parse_link("https://t.me/s/chan_x/9")["peer"] == "chan_x"
    c = gw.parse_link("вот https://t.me/c/1234567890/45 пост")
    assert c["peer"] == -1001234567890 and c["key"] == "c/1234567890/45"
    assert gw.parse_link("https://t.me/chan") is None and gw.parse_link("привет") is None


def test_first_n_with_delay_and_report(env):
    async def go():
        gid = await env.ga.create(draft([1, 2, 3, 4, 5], 3), owner_id=42)
        return await finish(env.ga, gid)
    g = run(go())
    assert env.g.sent == [1, 2, 3] and g["status"] == "done"
    assert len(env.sleeps) == 3 and all(30 <= s <= 60 for s in env.sleeps)
    assert env.n.dms[0][0] == 42 and "Выдано: 3 из 3" in env.n.dms[0][1]


def test_refused_is_replaced_by_next(env):
    env.g.fail = {2: [SendError("refused", "Получатель не принимает такие подарки")],
                  3: [SendError("peer", "не найден")]}

    async def go():
        gid = await env.ga.create(draft([1, 2, 3, 4, 5], 3), owner_id=42)
        return await finish(env.ga, gid)
    run(go())
    assert env.g.sent == [1, 4, 5]


def test_flood_wait_retries_same_person(env):
    env.g.fail = {2: [SendError("wait", "подождите", wait=120)]}

    async def go():
        gid = await env.ga.create(draft([1, 2, 3], 2), owner_id=42)
        return await finish(env.ga, gid)
    run(go())
    assert env.g.sent == [1, 2] and 125 in env.sleeps


def test_funds_stops_and_rerun_skips_received(env):
    env.g.fail = {3: [SendError("funds", "Не хватает звёзд на релеере")]}

    async def go():
        gid = await env.ga.create(draft([1, 2, 3, 4], 4), owner_id=42)
        g1 = await finish(env.ga, gid)
        gid2 = await env.ga.create(draft([1, 2, 3, 4], 4), owner_id=42)     # пополнили звёзды - заново
        return g1, await finish(env.ga, gid2)
    g1, g2 = run(go())
    assert g1["status"] == "failed" and "звёзд" in g1["error"]
    assert env.g.sent == [1, 2, 3, 4]          # 1 и 2 не получили второй раз
    assert g2["status"] == "done"


def test_no_duplicates_in_queue_and_random_mode(env):
    import random

    async def go():
        gid = await env.ga.create(draft(list(range(1, 51)), 10, mode="random"), owner_id=42, rng=random.Random(3))
        return await finish(env.ga, gid)
    run(go())
    assert len(env.g.sent) == 10 and len(set(env.g.sent)) == 10 and env.g.sent != list(range(1, 11))


def test_fewer_people_than_needed(env):
    async def go():
        gid = await env.ga.create(draft([1, 2], 10), owner_id=42)
        return await finish(env.ga, gid)
    g = run(go())
    assert env.g.sent == [1, 2] and g["status"] == "done" and "закончились" in g["error"]


def test_everyone_already_received(env):
    async def go():
        await finish(env.ga, await env.ga.create(draft([1, 2], 2), owner_id=42))
        await env.ga.create(draft([1, 2], 2), owner_id=42)
    with pytest.raises(ApiError):
        run(go())


def test_stop(env):
    async def go():
        gid = await env.ga.create(draft([1, 2, 3, 4], 4), owner_id=42)

        async def sleep(s):
            await env.ga.stop(gid)        # остановили во время паузы после первого подарка
        env.ga.sleep = sleep
        return await finish(env.ga, gid)
    g = run(go())
    assert env.g.sent == [1] and g["status"] == "stopped"


def test_unclear_not_retried_and_restart_resumes(env):
    async def go():
        db = env.ga.db
        await db.run("INSERT INTO giveaways(created_at, owner_id, link, post_key, gift_id, label, price, target, mode, "
                     "delay_min, delay_max, status) VALUES (1, 42, 'l', 'k', '5', '🧸 15★', 15, 3, 'first', 0, 0, "
                     "'running')")
        for pos, (uid, st) in enumerate([(1, "sent"), (2, "sending"), (3, "wait"), (4, "wait")]):
            await db.run("INSERT INTO giveaway_users(giveaway_id, pos, user_id, status) VALUES (1, ?, ?, ?)",
                         (pos, uid, st))
        await env.ga.load()
        return await finish(env.ga, 1)
    g = run(go())
    assert env.g.sent == [3] and g["status"] == "done"     # 2 - неясно (не повторяем), 1 + 2 + 3 = 3


def test_duration_text():
    assert gw.duration(1, (30, 60)) == "~3 сек"
    assert gw.duration(50, (30, 60)) == "~39 мин"


def test_has_photo():
    from zvezdych.gifter import has_photo
    doc = lambda mime: SimpleNamespace(mime_type=mime)
    assert has_photo(SimpleNamespace(photo=object(), document=None))
    assert has_photo(SimpleNamespace(photo=None, document=doc("image/png"), sticker=None))
    assert not has_photo(SimpleNamespace(photo=None, document=doc("image/webp"), sticker=object()))   # стикер
    assert not has_photo(SimpleNamespace(photo=None, document=doc("video/mp4"), sticker=None))
    assert not has_photo(SimpleNamespace(photo=None, document=None))


def test_photo_only(env):
    d = draft([1, 2, 3, 4, 5], 2)
    # фото прислали 4 (раньше всех), 2 и 5; у 2 фото - во втором комментарии
    for uid, order in ((4, 0), (2, 1), (5, 2)):
        u = d["users"][uid - 1]
        u.update(photo=True, photo_order=order, photo_msg_id=900 + uid)
    d["photo_only"] = True
    seen = []
    orig = env.g.buy_gift

    async def buy(gift_id, user_id, username, **kw):
        seen.append(kw["msg_id"])
        await orig(gift_id, user_id, username, **kw)
    env.g.buy_gift = buy

    async def go():
        return await finish(env.ga, await env.ga.create(d, owner_id=42))
    run(go())
    assert env.g.sent == [4, 2] and seen == [904, 902]      # первые по фото, через комментарий с фото


def test_photo_only_nobody(env):
    d = draft([1, 2], 2)
    d["photo_only"] = True
    with pytest.raises(ApiError):
        run(env.ga.create(d, owner_id=42))
