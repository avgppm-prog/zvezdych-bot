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
        self.copies, self.dms, self.fail, self.edits = [], [], None, []
        self.n = 40

    async def copy_message(self, chat_id, from_chat_id, message_id, reply_markup=None):
        if self.fail:
            raise Exception(self.fail)
        self.n += 1
        self.copies.append((chat_id, from_chat_id, message_id, reply_markup))
        return SimpleNamespace(message_id=self.n)

    async def send_message(self, uid, text, **kw):
        self.dms.append((uid, text))

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        if self.fail:
            raise Exception(self.fail)
        self.edits.append(("markup", chat_id, message_id, reply_markup))

    async def edit_message_text(self, text, chat_id=None, message_id=None, reply_markup=None, **kw):
        if self.fail:
            raise Exception(self.fail)
        self.edits.append(("text", chat_id, message_id, text, reply_markup))

    async def edit_message_caption(self, chat_id=None, message_id=None, caption=None, reply_markup=None, **kw):
        self.edits.append(("caption", chat_id, message_id, caption, reply_markup))

    async def edit_message_media(self, chat_id=None, message_id=None, media=None, reply_markup=None):
        self.edits.append(("media", chat_id, message_id, media, reply_markup))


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


class Msg:
    def __init__(self, text=None, html=None, photo=None, video=None, caption=None, mid=900):
        self.text, self.caption, self.html_text = text, caption, html or text or caption
        self.photo = [SimpleNamespace(file_id=photo)] if photo else None
        self.video = SimpleNamespace(file_id=video) if video else None
        self.animation = self.document = None
        self.chat, self.message_id = SimpleNamespace(id=1), mid


@pytest.fixture
def media_types(monkeypatch):
    import sys
    t = sys.modules["aiogram.types"]
    t.InputMediaPhoto = lambda **k: {"type": "photo", **k}
    t.InputMediaVideo = lambda **k: {"type": "video", **k}
    t.InputMediaAnimation = lambda **k: {"type": "animation", **k}


def test_edit_text_post_and_buttons(env):
    async def go():
        p = await env.p.create(draft(kind="text"), owner_id=1)
        what = await env.p.edit_content(p["id"], Msg(text="Новый текст", html="<b>Новый</b> текст"))
        await env.p.edit_buttons(p["id"], ps.parse_buttons("Чат | https://t.me/chat"))
        with pytest.raises(ApiError):                                  # к тексту нельзя добавить фото
            await env.p.edit_content(p["id"], Msg(photo="AgAC", caption="x"))
        return p, what, await env.p.get(p["id"])
    p, what, p2 = run(go())
    kind, chat, mid, text, kb = env.bot.edits[0]
    assert (kind, chat, mid, text, what) == ("text", -1005, p["posted_id"], "<b>Новый</b> текст", "текст")
    assert kb["inline_keyboard"][0][0]["text"] == "🎁 Забрать"                 # кнопки не слетают при правке текста
    assert env.bot.edits[1][0] == "markup" and env.bot.edits[1][3]["inline_keyboard"][0][0]["text"] == "Чат"
    assert '"Чат"' in p2["buttons"]


def test_edit_media_post(env, media_types):
    async def go():
        p = await env.p.create(draft(kind="photo"), owner_id=1)
        a = await env.p.edit_content(p["id"], Msg(text="Новая подпись"))
        b = await env.p.edit_content(p["id"], Msg(video="BAvid", caption="С видео", html="<i>С видео</i>"))
        return a, b
    a, b = run(go())
    assert a == "подпись" and env.bot.edits[0][:4] == ("caption", -1005, 41, "Новая подпись")
    media = env.bot.edits[1][3]
    assert b == "видео и подпись" and media == {"type": "video", "media": "BAvid", "caption": "<i>С видео</i>",
                                                "parse_mode": "HTML"}


def test_edit_errors_and_scheduled(env):
    async def go():
        p = await env.p.create(draft(kind="text"), owner_id=1)
        env.bot.fail = "Bad Request: message is not modified"
        same = await env.p.edit_content(p["id"], Msg(text="тот же"))
        env.bot.fail = "Bad Request: message to edit not found"
        with pytest.raises(ApiError) as e:
            await env.p.edit_buttons(p["id"], [])
        env.bot.fail = None
        s = await env.p.create(draft(publish_at=NOW + 100, kind="text"), owner_id=1)
        what = await env.p.edit_content(s["id"], Msg(photo="AgACnew", caption="фото", mid=777))
        await env.p.edit_buttons(s["id"], [])
        return same, e.value.message, what, await env.p.get(s["id"])
    same, err, what, s2 = run(go())
    assert same.startswith("ничего") and "удалён" in err
    assert what == "пост" and s2["message_id"] == 777 and s2["kind"] == "photo" and s2["buttons"] == "[]"


def test_admin_edit_flow(env, admin_mod):
    adm = admin_mod.Admin(SimpleNamespace(db=env.db), None, lambda: [1], None, None, None, env.p)

    class CQ:
        def __init__(self, data):
            self.data, self.from_user = data, SimpleNamespace(id=1)
            self.message = SimpleNamespace(answer=self.noop)

        async def noop(self, *a, **k):
            pass

        async def answer(self, *a, **k):
            pass

    async def go():
        p = await env.p.create(draft(kind="text"), owner_id=1)
        listing = await adm.screen_pc()
        await adm.on_pc_button(CQ(f"pc:eb:{p['id']}"), f"pc:eb:{p['id']}")
        m = Msg(text="📢 Канал | https://t.me/zvezd")
        m.from_user = SimpleNamespace(id=1)
        m.answer = CQ("x").noop
        screen = await adm.on_pc_input(m, "pc_ebtn")
        await adm.on_pc_button(CQ(f"pc:et:{p['id']}"), f"pc:et:{p['id']}")
        m2 = Msg(text="Обновлённый пост")
        m2.from_user, m2.answer = SimpleNamespace(id=1), CQ("x").noop
        await adm.on_pc_input(m2, "pc_etext")
        return p, listing, screen
    p, listing, screen = run(go())
    assert any(r[0]["callback_data"] == f"pc:e:{p['id']}" for r in listing[1]["inline_keyboard"])
    assert "[📢 Канал]" in screen[0] and [e[0] for e in env.bot.edits] == ["markup", "text"]
