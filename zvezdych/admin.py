"""Админка Звёздыча в личке бота: кнопки для владельцев (OWNER_IDS).

/admin - главный экран: вкл/выкл, призы и шансы, лимиты, пост в чат, история, диагностика, тестовый пост.
Числа и тексты бот спрашивает сообщением; /cancel - отменить ввод.
"""
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import drops as dr
from . import giveaways as gw
from . import botcheck
from . import broadcast as bc
from . import media
from . import posts as ps
from . import tasks as tk
from . import raffles as rf
from .errors import ApiError
from .gifter import gifter

log = logging.getLogger(__name__)
MSK = timezone(timedelta(hours=3))

NUMS = {
    "min_len": "Мин. длина сообщения",
    "count_every": "Засчитывать не чаще",
    "cooldown": "Пауза после выигрыша",
    "user_day_limit": "Подарков одному в сутки",
    "day_limit": "Подарков на всех в сутки",
    "day_budget": "Бюджет звёзд в сутки",
}
SECONDS = ("count_every", "cooldown")
HINTS = {
    "min_len": "Сколько символов минимум, чтобы сообщение участвовало (0-500).",
    "count_every": "Как часто засчитывать сообщения одного человека. Число в секундах или с единицей: 20, 1м, 2ч.",
    "cooldown": "Сколько ждать после выигрыша. Например: 3600, 30м, 6ч, 1д.",
    "user_day_limit": "Сколько подарков один человек может выиграть за сутки (по UTC).",
    "day_limit": "Сколько подарков всего за сутки (0 - ни одного).",
    "day_budget": "Сколько звёзд релеер может потратить за сутки.",
    "gift_text": "Текст, который придёт вместе с подарком (до 128 символов). «-» - без текста.",
    "post_url": "Ссылка для кнопки под постом: https://t.me/... «-» - убрать кнопку.",
}
FLAGS_LIMITS = {"admins_play": "Админы чата тоже участвуют", "hide_name": "Скрыть отправителя подарка"}
FLAGS_POST = {"announce": "Пост в чат о выигрыше", "post_reply": "Ответом на сообщение победителя",
              "post_pin": "Закреплять пост", "post_unpin_old": "Откреплять прошлый пост"}
STATUS = {"pending": "⏳", "sending": "📤", "sent": "✅", "failed": "❌", "unclear": "❓"}
PAGE = 24


def b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def secs(n: int) -> str:
    for size, unit in ((86400, "д"), (3600, "ч"), (60, "мин")):
        if n >= size and n % size == 0:
            return f"{n // size} {unit}"
    return f"{n} сек"


def val(key: str, v) -> str:
    return secs(int(v)) if key in SECONDS else str(v)


def parse_seconds(text: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([a-zа-я]*)\s*", text.lower())
    if not m:
        raise ApiError("invalid", "Нужно число, например 30, 10м, 2ч или 1д")
    n = float(m.group(1).replace(",", "."))
    unit = m.group(2)
    mult = 1
    if unit.startswith(("м", "m")):
        mult = 60
    elif unit.startswith(("ч", "h")):
        mult = 3600
    elif unit.startswith(("д", "d")):
        mult = 86400
    elif unit and not unit.startswith(("с", "s")):
        raise ApiError("invalid", "Не понял единицу: с, м, ч или д")
    return int(n * mult)


def parse_chance(text: str) -> float:
    try:
        return float(text.replace("%", "").replace(",", ".").strip())
    except ValueError:
        raise ApiError("invalid", "Нужно число в процентах, например 1 или 0.5")


def when(ts) -> str:
    return datetime.fromtimestamp(int(ts), MSK).strftime("%d.%m %H:%M") if ts else "—"


def who(row: dict) -> str:
    if row.get("username"):
        return "@" + esc(row["username"])
    return f'<a href="tg://user?id={row["user_id"]}">{esc(row.get("name") or row["user_id"])}</a>'


class Admin:
    def __init__(self, drops: dr.ChatDrops, giveaways: gw.Giveaways, owner_ids, raffles: "rf.Raffles" = None,
                 tasks: "tk.Tasks" = None, broadcasts: "bc.Broadcasts" = None, posts: "ps.Posts" = None):
        self.d = drops
        self.ps = posts
        self.pdrafts: dict[int, dict] = {}      # черновик поста в канал
        self.bc = broadcasts
        self.bdrafts: dict[int, dict] = {}      # черновик рассылки
        self.t = tasks
        self.tdrafts: dict[int, dict] = {}      # черновик задания / товара
        self.g = giveaways
        self.r = raffles
        self.rdrafts: dict[int, dict] = {}      # черновик розыгрыша владельца до «Опубликовать»
        self.owner_ids = owner_ids
        # user_id -> чего ждём: ("num", key) / ("chance", gift_id) / ("photo",) / ("ga_link",) / ("ga_count",)
        self.wait: dict[int, tuple] = {}
        self.drafts: dict[int, dict] = {}       # черновик раздачи владельца до «Начать»

    def owner(self, uid: int | None) -> bool:
        return uid is not None and uid in set(self.owner_ids())

    async def save(self, **changes) -> None:
        await self.d.save({**self.d.cfg, **changes})

    # ---------- экраны ----------

    async def screen_main(self):
        s = await self.d.summary()
        c, acc = s["settings"], s["account"]
        lines = ["⭐ <b>Звёздыч — чат-дроп</b>", ""]
        lines.append("Статус: " + ("🟢 включён" if c["enabled"] else "🔴 выключен"))
        if s["chat"]["ready"]:
            lines.append(f"Чат: <b>{esc(s['chat']['title'] or self.d._chat_id())}</b>")
        else:
            lines.append("Чат: ⚠️ не привязан — добавь бота в чат админом и напиши там /bind")
        st = acc.get("state")
        if st == "ready":
            name = "@" + esc(acc["username"]) if acc.get("username") else esc(acc.get("name"))
            stars = f" · {acc['stars']}★" if acc.get("stars") is not None else ""
            lines.append(f"Релеер: {name}{stars}")
        elif st == "error":
            lines.append(f"Релеер: ⚠️ {esc(acc.get('error'))}")
        else:
            lines.append("Релеер: ⚠️ не подключён — на сервере запусти scripts/login.py")
        lines.append(f"Сегодня: {s['today']['count']} 🎁 · {s['today']['stars']}★ из {c['day_budget']}★")
        lines.append(f"Всего выдано: {s['total']['count']} 🎁 · {s['total']['stars']}★")
        if s["queue"]:
            lines.append(f"В очереди на отправку: {s['queue']}")
        lines += ["", "<b>Призы</b> (шанс за каждое засчитанное сообщение):"]
        total = 0.0
        for p in c["prizes"]:
            total += p["chance"]
            lines.append(f"{esc(p['label'])} — {p['chance']:g}%")
        if not c["prizes"]:
            lines.append("пока нет — добавь в «🎁 Призы»")
        else:
            lines.append(f"ничего — {max(0.0, 100 - total):g}%")
        rows = [
            [b("🔴 Выключить" if c["enabled"] else "🟢 Включить", "t:enabled:m")],
            [b("🎲 Розыгрыши", "rf"), b("📋 Задания и баллы", "tk")],
            [b("📈 Пользователи и рефералы", "st"), b("📣 Рассылка", "bc")],
            [b("📰 Пост в канал", "pc"), b("🚫 Баны", "ban")],
            [b("🎉 Раздача по комментариям", "ga")],
            [b("🎁 Призы", "pz"), b("⚙️ Лимиты", "lim")],
            [b("📝 Пост в чат", "post"), b("🧾 История", "hist")],
            [b("🧪 Тестовый пост", "test"), b("📊 Диагностика", "diag")],
            [b("🔄 Обновить", "r")],
        ]
        return "\n".join(lines), kb(rows)

    async def screen_prizes(self):
        c = self.d.cfg
        total = sum(p["chance"] for p in c["prizes"])
        text = ("🎁 <b>Призы</b>\n\nНа каждое засчитанное сообщение бросается кубик: шансы призов складываются, "
                f"остаток — ничего.\nСумма шансов: <b>{total:g}%</b> (максимум 100%).\n\nНажми на приз, чтобы "
                "изменить шанс или удалить.")
        rows = [[b(f"{p['label']} — {p['chance']:g}%", f"pz:v:{i}")] for i, p in enumerate(c["prizes"])]
        if len(c["prizes"]) < dr.MAX_PRIZES:
            rows.append([b("➕ Добавить приз", "pz:add:0")])
        rows.append([b("← Назад", "m")])
        return text, kb(rows)

    async def screen_prize(self, i: int):
        prizes = self.d.cfg["prizes"]
        if not 0 <= i < len(prizes):
            return await self.screen_prizes()
        p = prizes[i]
        text = (f"🎁 <b>{esc(p['label'])}</b>\n\nЦена: {p['price']}★ (списывается с релеера)\n"
                f"Шанс: <b>{p['chance']:g}%</b> за сообщение")
        return text, kb([[b("✏️ Изменить шанс", f"pz:ch:{i}"), b("🗑 Удалить", f"pz:del:{i}")],
                         [b("← Назад", "pz")]])

    async def screen_catalog(self, page: int, pick: str = "pz:new", nav_to: str = "pz:add", back: str = "pz",
                             exclude: set | None = None):
        have = exclude if exclude is not None else {p["gift_id"] for p in self.d.cfg["prizes"]}
        items = [g for g in await self.d.catalog() if g["id"] not in have and g.get("remaining") != 0]
        if not items:
            return ("Не получилось загрузить подарки Telegram (или все уже добавлены). Попробуй позже.",
                    kb([[b("← Назад", back)]]))
        pages = (len(items) + PAGE - 1) // PAGE
        page = max(0, min(page, pages - 1))
        chunk = items[page * PAGE:(page + 1) * PAGE]
        rows, row = [], []
        for g in chunk:
            mark = "🔸" if g.get("limited") else ""
            row.append(b(f"{g['emoji']} {g['price']}★{mark}", f"{pick}:{g['id']}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        rows.append(row)
        nav = []
        if page > 0:
            nav.append(b("◀️", f"{nav_to}:{page - 1}"))
        if page < pages - 1:
            nav.append(b("▶️", f"{nav_to}:{page + 1}"))
        rows.append(nav)
        rows.append([b("← Назад", back)])
        text = (f"➕ <b>Выбери подарок</b> (стр. {page + 1}/{pages})\n\nЦена — сколько звёзд потратит релеер. "
                "🔸 — лимитированный, может закончиться.")
        return text, kb(rows)

    async def screen_limits(self):
        c = self.d.cfg
        text = ("⚙️ <b>Лимиты и антиспам</b>\n\nКороткие сообщения, команды, пересылки и повторы не участвуют. "
                "Флуд не повышает шанс: от одного человека засчитывается не чаще заданного.\n\n"
                f"Текст к подарку: <i>{esc(c['gift_text']) or '—'}</i>")
        rows = [[b(f"{label}: {val(k, c[k])}", f"n:{k}")] for k, label in NUMS.items()]
        rows += [[b(("✅ " if c[k] else "▫️ ") + label, f"t:{k}:lim")] for k, label in FLAGS_LIMITS.items()]
        rows += [[b("✏️ Текст к подарку", "n:gift_text")], [b("← Назад", "m")]]
        return text, kb(rows)

    async def screen_post(self):
        c = self.d.cfg
        btn = (f"{esc(c['post_button'])} → {esc(c['post_url'])}" if c["post_button"] and c["post_url"]
               else "нет (нужны и текст, и ссылка)")
        text = ("📝 <b>Пост в чат о выигрыше</b>\n\n"
                f"<blockquote>{esc(dr.plain_text(c['post_text']))}</blockquote>\n"
                f"Кнопка: {btn}\nМедиа: {media.name(c['post_image'])}\n\n"
                "Поменять текст: <code>/droppost текст</code> — {user} победитель, {gift} подарок, "
                "{prize} подарок с ценой. Премиум-эмодзи и жирный сохранятся.\n"
                "Текст кнопки: <code>/dropbutton текст</code>")
        rows = [[b(("✅ " if c[k] else "▫️ ") + label, f"t:{k}:post")] for k, label in FLAGS_POST.items()]
        rows += [[b("👁 Показать пост", "post:prev")],
                 [b("🔗 Ссылка кнопки", "n:post_url"), b("🖼 Фото / видео", "post:img")]]
        if c["post_image"]:
            rows.append([b(f"🗑 Убрать {media.name(c['post_image'])}", "post:noimg")])
        rows.append([b("← Назад", "m")])
        return text, kb(rows)

    async def screen_history(self):
        s = await self.d.summary()
        lines = ["🧾 <b>Последние выигрыши</b>", ""]
        for r in s["recent"][:15]:
            line = f"{STATUS.get(r['status'], r['status'])} {when(r['created_at'])} {who(r)} — {esc(r['label'])}"
            if r["status"] in ("failed", "unclear") and r.get("error"):
                line += f"\n    <i>{esc(r['error'])}</i>"
            lines.append(line)
        if not s["recent"]:
            lines.append("пока пусто")
        if s["top"]:
            lines += ["", "🏆 <b>Больше всех выиграли</b>"]
            lines += [f"{who(t)} — {t['n']} 🎁 · {t['s']}★" for t in s["top"][:5]]
        lines += ["", "✅ выдан · ❌ не вышло (лимиты не занимает) · ❓ неясно, дошёл ли — проверь на релеере"]
        return "\n".join(lines), kb([[b("🔄 Обновить", "hist")], [b("← Назад", "m")]])

    async def screen_diag(self):
        s = await self.d.summary()
        d = s["diag"]
        lines = ["📊 <b>Диагностика</b> (с последнего перезапуска)", "",
                 f"Сообщений из чата: {d['seen']}", f"Последнее: {when(d['last_seen'])}"]
        if d["last_reason"]:
            lines.append(f"С последним: {esc(d['last_reason'])}")
        if d["reasons"]:
            lines += ["", "Что с ними было:"] + [f"• {esc(r['label'])} — {r['n']}" for r in d["reasons"]]
        if not d["seen"]:
            lines += ["", "Сообщения не приходят? Бот должен быть админом чата (или выключи privacy mode в "
                          "@BotFather), а чат — привязан командой /bind."]
        return "\n".join(lines), kb([[b("🔄 Обновить", "diag")], [b("← Назад", "m")]])

    # ---------- раздача по комментариям ----------

    async def screen_giveaways(self):
        lines = ["🎉 <b>Раздача по комментариям</b>", "",
                 "Пришли мне ссылку на пост канала (например <code>https://t.me/channel/123</code>) — релеер "
                 "соберёт тех, кто писал в комментариях, и подарит подарки нужному числу людей: каждому не больше "
                 "одного, с паузами между подарками.", ""]
        rows = []
        items = await self.g.recent(5)
        icons = {"running": "▶️", "done": "✅", "stopped": "⛔", "failed": "⚠️"}
        for r in items:
            p = r["progress"]
            line = (f"{icons.get(r['status'], '')} #{r['id']} {when(r['created_at'])} · {p.get('sent', 0)}/{r['target']} "
                    f"{esc(r['label'])} · <a href=\"{esc(r['link'])}\">пост</a>")
            if r["status"] == "running":
                left = sum(v for k, v in p.items() if k == "wait")
                line += f" · в очереди {left}"
                rows.append([b(f"⛔ Остановить #{r['id']}", f"ga:stop:{r['id']}")])
            if r.get("error"):
                line += f"\n    <i>{esc(r['error'])}</i>"
            lines.append(line)
        if not items:
            lines.append("Раздач ещё не было.")
        rows += [[b("➕ Новая раздача", "ga:new")], [b("🔄 Обновить", "ga"), b("← Назад", "m")]]
        return "\n".join(lines), kb(rows)

    async def default_gift(self) -> dict | None:
        cat = [g for g in await self.d.catalog() if g.get("remaining") != 0]
        teddy = [g for g in cat if g["emoji"] == "🧸"]
        pool = teddy or cat
        return min(pool, key=lambda g: g["price"]) if pool else None

    async def screen_draft(self, uid: int):
        d = self.drafts.get(uid)
        if not d:
            return await self.screen_giveaways()
        delay = gw.DELAYS[d["delay_i"]]
        g = d["gift"]
        cost = d["count"] * g["price"] if g else 0
        acc = await gifter.status()
        stars = acc.get("stars")
        with_photo = sum(1 for u in d["users"] if u.get("photo"))
        lines = ["🎉 <b>Новая раздача</b>", "",
                 f"Пост: <a href=\"{esc(d['link'])}\">{esc(d['title'] or d['link'])}</a>",
                 f"Людей в комментариях: <b>{len(d['users'])}</b>, из них с фото: <b>{with_photo}</b>"
                 + (f" (уже получали за этот пост: {d['done']})" if d["done"] else ""),
                 "Кто участвует: " + ("📷 только приславшие фото" if d.get("photo_only") else "все комментаторы"),
                 f"Наградить: <b>{d['count']}</b> — " + ("первых по комментариям" if d["mode"] == "first"
                                                          else "случайных"),
                 f"Подарок: {esc(g['emoji'] + ' ' + str(g['price']) + '★') if g else '—'}",
                 f"Пауза между подарками: {delay[0]}–{delay[1]} сек",
                 f"Итого: <b>{cost}★</b>" + (f", на релеере {stars}★" if stars is not None else "")
                 + f", займёт {gw.duration(d['count'], delay)}"]
        free = sum(1 for u in d["users"] if u["user_id"] not in d["got"]
                   and (u.get("photo") or not d.get("photo_only")))
        if d["count"] > free:
            lines.append(f"⚠️ Подходящих людей только {free} — получат все они.")
        if stars is not None and cost > stars:
            lines.append("⚠️ На релеере не хватает звёзд — раздача остановится, когда они кончатся.")
        if acc.get("state") != "ready":
            lines.append("⚠️ Релеер не подключён — запусти scripts/login.py на сервере.")
        rows = [[b(f"👥 Сколько: {d['count']}", "ga:count"),
                 b("🎯 Первые" if d["mode"] == "first" else "🎲 Случайные", "ga:mode")],
                [b(("✅" if d.get("photo_only") else "▫️") + " 📷 Только с фото", "ga:photo")],
                [b("🎁 Сменить подарок", "ga:gifts:0"), b(f"⏱ {delay[0]}–{delay[1]} сек", "ga:delay")],
                [b("✅ Начать", "ga:go"), b("✖️ Отмена", "ga:cancel")]]
        return "\n".join(lines), kb(rows)

    async def on_link(self, message: Message) -> None:
        """Владелец прислал ссылку на пост - собираем комментаторов и показываем черновик раздачи."""
        uid = message.from_user.id
        link = gw.parse_link(message.text or "")
        if not link:
            await message.answer("Это не похоже на ссылку на пост. Нужна вида https://t.me/channel/123")
            return
        self.wait.pop(uid, None)
        note = await message.answer("⏳ Собираю комментарии к посту…")
        try:
            got = await gifter.comments(link["peer"], link["post_id"])
        except ApiError as e:
            await note.edit_text(f"⚠️ {e.message}")
            return
        if not got["users"]:
            await note.edit_text("В комментариях к этому посту пока никого нет (боты и каналы не считаются).")
            return
        got_ids = await self.g.received(link["key"]) & {u["user_id"] for u in got["users"]}
        done = len(got_ids)
        self.drafts[uid] = {"link": link["link"], "key": link["key"], "title": got["title"], "chat_id": got["chat_id"],
                            "users": got["users"], "done": done, "got": got_ids, "photo_only": False,
                            "count": len(got["users"]) - done, "mode": "first",
                            "delay_i": gw.DEFAULT_DELAY, "gift": await self.default_gift()}
        self.wait[uid] = ("ga_count",)
        photo_n = sum(1 for u in got["users"] if u.get("photo"))
        await note.edit_text(f"Нашёл <b>{len(got['users'])}</b> человек в комментариях (с фото — {photo_n})"
                             + (f", из них {done} уже получали за этот пост" if done else "")
                             + ".\n\nСколько человек наградить? Напиши число — или настрой ниже.", parse_mode="HTML")
        text, markup = await self.screen_draft(uid)
        await message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)

    async def on_ga_button(self, cq: CallbackQuery, data: str):
        """Кнопки раздачи. Возвращает экран или None (уже ответили)."""
        uid = cq.from_user.id
        d = self.drafts.get(uid)
        if data == "ga":
            return await self.screen_giveaways()
        if data == "ga:new":
            self.wait[uid] = ("ga_link",)
            await cq.message.answer("Пришли ссылку на пост канала, к комментариям которого делаем раздачу. "
                                    "/cancel — отмена.")
            return None
        if data.startswith("ga:stop:"):
            ok = await self.g.stop(int(data[8:]))
            await cq.answer("Останавливаю — текущий подарок дойдёт, следующих не будет" if ok else "Уже не идёт",
                            show_alert=True)
            return await self.screen_giveaways()
        if d is None:
            await cq.answer("Черновик раздачи устарел — пришли ссылку на пост заново", show_alert=True)
            return await self.screen_giveaways()
        if data == "ga:d":
            return await self.screen_draft(uid)
        if data == "ga:photo":
            d["photo_only"] = not d.get("photo_only")
        elif data == "ga:mode":
            d["mode"] = "random" if d["mode"] == "first" else "first"
        elif data == "ga:delay":
            d["delay_i"] = (d["delay_i"] + 1) % len(gw.DELAYS)
        elif data == "ga:count":
            self.wait[uid] = ("ga_count",)
            await cq.message.answer(f"Сколько человек наградить? (в комментариях {len(d['users'])})")
            return None
        elif data.startswith("ga:gifts:"):
            return await self.screen_catalog(int(data[9:]), pick="ga:gift", nav_to="ga:gifts", back="ga:d",
                                             exclude=set())
        elif data.startswith("ga:gift:"):
            gid = data[8:]
            g = next((x for x in await self.d.catalog() if x["id"] == gid), None)
            if g:
                d["gift"] = g
        elif data == "ga:cancel":
            self.drafts.pop(uid, None)
            self.wait.pop(uid, None)
            return await self.screen_giveaways()
        elif data == "ga:go":
            if not d.get("gift"):
                await cq.answer("Выбери подарок", show_alert=True)
                return None
            if (await gifter.status()).get("state") != "ready":
                await cq.answer("Релеер не подключён — запусти scripts/login.py на сервере", show_alert=True)
                return None
            gid = await self.g.create({**d, "delay": gw.DELAYS[d["delay_i"]]}, uid)
            self.drafts.pop(uid, None)
            self.wait.pop(uid, None)
            await cq.answer(f"🎉 Раздача #{gid} началась! Отчёт пришлю, когда закончится.", show_alert=True)
            return await self.screen_giveaways()
        return await self.screen_draft(uid)

    # ---------- розыгрыши ----------

    async def screen_raffles(self):
        lines = ["🎲 <b>Розыгрыши</b>", "",
                 "Пост с кнопкой «Участвовать» в канале или чате. В назначенное время бот случайно выберет "
                 "победителей, релеер подарит им подарки, а итоги появятся ответом на пост.", ""]
        icons = {"active": "🟢", "delivering": "📤", "done": "✅", "cancelled": "❌"}
        rows = []
        items = await self.r.recent()
        for r in items:
            link = rf.post_link(r["chat_id"], r["chat_username"], r["message_id"])
            line = (f"{icons.get(r['status'], '')} #{r['id']} · 👥 {r['members_n']} · 🏆 {r['winners']} × "
                    f"{esc(r['label'])}")
            if r["status"] == "active":
                line += f" · итоги {esc(rf.when_text(r['ends_at']))}"
                rows.append([b(f"🏁 Итоги сейчас #{r['id']}", f"rf:draw:{r['id']}"),
                             b(f"✖️ Отменить #{r['id']}", f"rf:cancel:{r['id']}")])
            elif r["status"] == "delivering":
                line += " · выдаются подарки"
                rows.append([b(f"🔁 Довыдать #{r['id']}", f"rf:redo:{r['id']}")])
            if link:
                line += f' · <a href="{esc(link)}">пост</a>'
            lines.append(line)
        if not items:
            lines.append("Розыгрышей ещё не было.")
        rows += [[b("➕ Новый розыгрыш", "rf:new")], [b("🔄 Обновить", "rf"), b("← Назад", "m")]]
        return "\n".join(lines), kb(rows)

    async def screen_rdraft(self, uid: int):
        d = self.rdrafts.get(uid)
        if not d:
            return await self.screen_raffles()
        acc = await gifter.status()
        stars = acc.get("stars")
        nft = d.get("prize_kind") == "nft"
        if d.get("prize_kind") == "custom":
            cost, items = 0, d["items"]
            if len(items) > 1:
                prize = "Свой приз по местам:\n" + "\n".join(f"  {rf.place(i)} {esc(t)}" for i, t in enumerate(items, 1))
                winners = len(items)
            else:
                prize = f"Свой приз каждому: {esc(items[0])}"
                winners = d["winners"]
            prize += "\n✍️ Выдаёшь сам — после итогов пришлю список победителей"
        elif nft:
            cost = sum(int(it.get("fee") or 0) for it in d["items"])
            prize = "Призы — НФТ по местам:\n" + "\n".join(f"  {rf.place(i)} {esc(it['title'])}"
                                                         for i, it in enumerate(d["items"], 1))
            prize += f"\nКомиссия Telegram за передачу: <b>{cost}★</b>" + (f" (на релеере {stars}★)"
                                                                           if stars is not None else "")
            winners = len(d["items"])
        else:
            cost = d["winners"] * d["gift"]["price"] if d["gift"] else 0
            prize = (f"Приз каждому: {esc(self.r.label(d))} · всего <b>{cost}★</b>"
                     + (f" (на релеере {stars}★)" if stars is not None else ""))
            winners = d["winners"]
        text = dr.plain_text(d["text"])
        subs = ", ".join(("@" + c["username"]) if c.get("username") else esc(c.get("title")) for c in d["required"])
        lines = ["🎲 <b>Новый розыгрыш</b>", "",
                 f"<blockquote>{esc(text[:400] + ('…' if len(text) > 400 else ''))}</blockquote>",
                 f"Медиа: {media.name(d.get('photo'))}",
                 "Где: " + (f"<b>{esc(d['chat']['title'] or d['chat']['id'])}</b>" if d["chat"]
                            else "⚠️ не выбрано"),
                 f"Победителей: <b>{winners}</b>",
                 prize,
                 "Итоги: <b>" + esc(rf.when_text(self.r.ends_at(d))) + "</b>"
                 + ("" if d.get("ends_at") else f" ({rf.end_preset_text(rf.ENDS[d['end_i']])})"),
                 "Подписка: " + (subs or "не нужна"),
                 f"Кнопка: {esc(d['button'])}"]
        if stars is not None and cost > stars:
            lines.append("⚠️ На релеере пока не хватает звёзд на все призы — пополни до итогов.")
        if acc.get("state") != "ready" and d.get("prize_kind") != "custom":
            lines.append("⚠️ Релеер не подключён — подарки выдавать будет некому.")
        rows = [[b("📍 Где публиковать", "rf:where"), b(f"🏆 Победителей: {winners}", "rf:n")],
                [b("🎁 Приз", "rf:prize"),
                 b("⏰ " + (rf.end_preset_text(rf.ENDS[d["end_i"]]) if not d.get("ends_at") else "своё время"),
                   "rf:end")],
                [b("🕒 Точное время", "rf:endset"), b(f"📢 Подписка ({len(d['required'])})", "rf:subs")],
                [b("🖼 Фото / видео", "rf:media")] + ([b("🗑 Убрать медиа", "rf:nomedia")] if d.get("photo") else []),
                [b("🔘 Текст кнопки", "rf:btn"), b("👁 Предпросмотр", "rf:prev")],
                [b("✅ Опубликовать", "rf:go"), b("✖️ Отмена", "rf:x")]]
        return "\n".join(lines), kb(rows)

    async def screen_rprize(self, uid: int):
        d = self.rdrafts.get(uid)
        if not d:
            return await self.screen_raffles()
        text = ("🎁 <b>Приз</b>\n\n🧸 <b>Обычный подарок</b> — релеер покупает его за звёзды, каждому победителю "
                "одинаковый.\n💎 <b>НФТ</b> — релеер передаёт свои коллекционные подарки: выбери их по порядку, "
                "1-й выбранный — за 1-е место и так далее. Победителей столько же, сколько НФТ.\n"
                "✍️ <b>Свой</b> — что угодно текстом (звёзды, TON, промокод…). Бот проведёт жеребьёвку и опубликует "
                "итоги, а приз выдаёшь ты сам — список победителей придёт в личку.")
        return text, kb([[b("🧸 Обычный подарок", "rf:gifts:0")], [b("💎 НФТ с релеера", "rf:nft:0")],
                         [b("✍️ Свой", "rf:custom")], [b("← Назад", "rf:d")]])

    async def screen_rnft(self, uid: int, page: int, refresh: bool = False):
        d = self.rdrafts.get(uid)
        if not d:
            return await self.screen_raffles()
        if refresh or "_nfts" not in d:
            busy = await self.r.reserved()
            d["_nfts"] = [it for it in await gifter.nfts() if it["slug"] not in busy]
        nfts = d["_nfts"]
        if not nfts:
            return ("💎 На релеере нет свободных НФТ. Перешли НФТ на аккаунт релеера и нажми «Обновить».",
                    kb([[b("🔄 Обновить", "rf:nft:r")], [b("← Назад", "rf:prize")]]))
        chosen = [it["slug"] for it in d.get("items") or []] if d.get("prize_kind") == "nft" else []
        deadline = self.r.ends_at(d) or int(time.time())
        per = 8
        pages = (len(nfts) + per - 1) // per
        page = max(0, min(page, pages - 1))
        rows = []
        for i in range(page * per, min(len(nfts), (page + 1) * per)):
            it = nfts[i]
            fee = f" · {it['fee']}★" if it.get("fee") else ""
            if it["slug"] in chosen:
                rows.append([b(f"{rf.place(chosen.index(it['slug']) + 1)} {it['title']}{fee}", f"rf:nt:{i}")])
            elif it.get("can_transfer_at") and it["can_transfer_at"] > deadline:
                rows.append([b(f"⏳ {it['title']} · до {when(it['can_transfer_at'])}", "rf:nftx")])
            else:
                rows.append([b(f"▫️ {it['title']}{fee}", f"rf:nt:{i}")])
        nav = []
        if page > 0:
            nav.append(b("◀️", f"rf:nft:{page - 1}"))
        if page < pages - 1:
            nav.append(b("▶️", f"rf:nft:{page + 1}"))
        rows += [nav, [b("🔄 Обновить", "rf:nft:r"), b(f"✅ Готово ({len(chosen)})", "rf:d")]]
        text = (f"💎 <b>НФТ релеера</b> (стр. {page + 1}/{pages})\n\nНажимай по порядку мест: первый — 🥇, "
                "второй — 🥈… Повторное нажатие убирает. ⏳ — Telegram ещё не даёт передать этот НФТ к итогам. "
                "Цена в ★ — комиссия Telegram за передачу.\n\nВыбрано: " + (str(len(chosen)) if chosen else "ничего"))
        d["_nft_page"] = page
        return text, kb(rows)

    async def screen_rsubs(self, uid: int):
        d = self.rdrafts.get(uid)
        if not d:
            return await self.screen_raffles()
        lines = ["📢 <b>Условия участия</b>", "",
                 "📢 Канал — участвовать смогут только подписчики (проверяется при нажатии и ещё раз при итогах). "
                 "Бот должен быть админом в каждом канале — иначе он не видит подписчиков.",
                 "🤖 Бот — нужно запустить бота. С токеном твоего бота проверка настоящая, без токена — по кнопке "
                 "«Я выполнил» (не раньше чем через 8 секунд).", ""]

        def line(c):
            if c.get("kind") == "bot":
                return f"• 🤖 {esc(c['title'])} · " + ("🔐 проверка по токену" if c.get("token") else "по нажатию")
            return f"• 📢 {esc(c.get('title'))}" + (f" (@{esc(c['username'])})" if c.get("username") else "")
        lines += [line(c) for c in d["required"]] or ["пока никаких"]
        rows = [[b(("🗑 🤖 " if c.get("kind") == "bot" else "🗑 ") + (c.get("title") or c.get("username")),
                   f"rf:subdel:{i}")] for i, c in enumerate(d["required"])]
        if d["chat"] and d["chat"].get("type") == "channel" and all(c["id"] != d["chat"]["id"] for c in d["required"]):
            rows.append([b("➕ Канал публикации", "rf:subself")])
        if len(d["required"]) < 10:
            rows.append([b("➕ Канал", "rf:subadd"), b("➕ Бот", "rf:subbot")])
        rows.append([b("← Назад", "rf:d")])
        return "\n".join(lines), kb(rows)

    @staticmethod
    def parse_bot_link(raw: str) -> dict:
        """Ссылка на бота (можно с ?start=…) или @имя_bot -> условие «запустить бота» (без токена)."""
        m = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})"
                         r"((?:/[A-Za-z0-9_]{1,64})?/?(?:\?\S*)?)|@([A-Za-z][A-Za-z0-9_]{3,31})", raw.strip())
        name = (m.group(1) or m.group(3)) if m else None
        if not name or not name.lower().endswith("bot"):
            raise ApiError("invalid", "Нужна ссылка на бота: https://t.me/имя_bot?start=… (или ?startapp=…, "
                                      "t.me/имя_bot/app) или @имя_bot")
        url = f"https://t.me/{name}" + ((m.group(2) or "").rstrip("/") if m.group(1) else "")
        key = f"bot:{name.lower()}"
        return {"kind": "bot", "id": key, "key": key, "title": "@" + name, "username": name, "url": url, "token": None}

    async def bot_token(self, message: Message, raw: str, username: str) -> str | None:
        """Токен бота-партнёра для настоящей проверки: «-» - без токена. Сообщение с токеном удаляем."""
        if raw in ("-", "—"):
            return None
        try:
            await message.delete()          # токен не оставляем в переписке
        except Exception:  # noqa: BLE001
            pass
        if not re.fullmatch(r"\d{5,15}:[\w-]{30,60}", raw):
            raise ApiError("invalid", "Это не похоже на токен бота (вида 123456:AAH…). Пришли токен или «-»")
        api = (self.t.bot_api if self.t else None) or (self.r.bot_api if self.r else None)
        try:
            me = await botcheck.call(raw, "getMe", {}, api)
        except Exception:  # noqa: BLE001
            me = {}
        if not me.get("ok"):
            raise ApiError("invalid", "Telegram не принял этот токен — проверь его у @BotFather")
        if str(me["result"].get("username", "")).lower() != username.lower():
            raise ApiError("invalid", f"Это токен другого бота (@{me['result'].get('username')}), а нужен @{username}")
        return raw

    TOKEN_PROMPT = ("Если это <b>твой</b> бот — пришли его токен от @BotFather: тогда я буду проверять, что человек его "
                    "действительно запустил (сообщение с токеном сразу удалю). Если бот чужой — пришли «-», засчитаю по "
                    "кнопке «Я выполнил» (не раньше чем через 8 секунд).\n/cancel — отмена.")

    async def resolve_chat(self, message: Message, need_admin: bool) -> dict:
        """Канал/чат из пересланного сообщения, @username, ссылки t.me/... или id -> {id, title, username, type, url}."""
        bot = self.r.bot
        src = getattr(message, "forward_from_chat", None) or getattr(getattr(message, "forward_origin", None),
                                                                      "chat", None)
        ref = src.id if src else None
        if ref is None:
            t = (message.text or "").strip()
            m = re.search(r"(?:t\.me/|@)([A-Za-z][A-Za-z0-9_]{3,31})", t)
            if m:
                ref = "@" + m.group(1)
            elif re.fullmatch(r"-?\d{5,20}", t):
                ref = int(t)
            else:
                raise ApiError("invalid", "Пришли @username, ссылку t.me/... или перешли сообщение из канала")
        try:
            chat = await bot.get_chat(ref)
        except Exception:  # noqa: BLE001
            raise ApiError("invalid", "Бот не видит этот канал/чат — добавь его туда админом")
        me = await bot.me()
        try:
            member = await bot.get_chat_member(chat.id, me.id)
            status = getattr(member.status, "value", member.status)
        except Exception:  # noqa: BLE001
            status = "left"
        ctype = getattr(chat.type, "value", chat.type)
        if need_admin and status not in ("administrator", "creator"):
            raise ApiError("not_admin", f"Сделай бота админом в «{chat.title}» — иначе он не проверит подписку")
        if ctype == "channel" and (status not in ("administrator", "creator")
                                   or (status == "administrator" and not getattr(member, "can_post_messages", True))):
            if not need_admin:
                raise ApiError("not_admin", f"Сделай бота админом в «{chat.title}» с правом публиковать сообщения")
        if not need_admin and status in ("left", "kicked"):
            raise ApiError("not_member", f"Добавь бота в «{chat.title}»")
        return {"id": chat.id, "title": chat.title or chat.username or str(chat.id), "username": chat.username,
                "type": ctype, "url": getattr(chat, "invite_link", None) if not chat.username else None}

    async def on_rf_button(self, cq: CallbackQuery, data: str):
        uid = cq.from_user.id
        d = self.rdrafts.get(uid)
        if data == "rf":
            return await self.screen_raffles()
        if data == "rf:new":
            self.wait[uid] = ("rf_text",)
            await cq.message.answer("Пришли текст поста розыгрыша — можно фото, видео или GIF с подписью, жирный, "
                                    "ссылки и "
                                    "премиум-эмодзи. В посте будет только то, что ты пришлёшь, плюс кнопка «Участвовать (N)» — приз и время "
                                    "итогов напиши в тексте сам. "
                                    "/cancel — отмена.")
            return None
        for act in ("draw", "cancel"):
            if data.startswith(f"rf:{act}:"):
                rid = int(data.split(":")[2])
                q = "Подвести итоги прямо сейчас?" if act == "draw" else "Отменить розыгрыш? Пост останется с "                                                                          "пометкой «отменён», призы не выдаются."
                return (f"#{rid}: {q}", kb([[b("Да", f"rf:{act}!:{rid}"), b("Нет", "rf")]]))
        if data.startswith("rf:draw!:"):
            await self.r.draw(int(data[9:]))
            await cq.answer("🏁 Победители выбраны, подарки отправляются. Итоги появятся под постом.", show_alert=True)
            return await self.screen_raffles()
        if data.startswith("rf:cancel!:"):
            await self.r.cancel(int(data[11:]))
            return await self.screen_raffles()
        if data.startswith("rf:redo:"):
            await self.r.redeliver(int(data[8:]))
            await cq.answer("🔁 Довыдача запущена", show_alert=True)
            return await self.screen_raffles()
        if d is None:
            await cq.answer("Черновик розыгрыша устарел — начни заново", show_alert=True)
            return await self.screen_raffles()
        if data == "rf:d":
            return await self.screen_rdraft(uid)
        if data == "rf:where":
            self.wait[uid] = ("rf_chat",)
            markup = None
            if self.d._chat_id():
                markup = kb([[b(f"📍 {self.d.chat.get('title') or 'Привязанный чат'}", "rf:where:bound")]])
            await cq.message.answer("Где публикуем? Пришли @username канала или чата, ссылку t.me/... или перешли "
                                    "сюда сообщение из канала. Бот должен быть там админом (в канале — с правом "
                                    "публикации). /cancel — отмена.", reply_markup=markup)
            return None
        if data == "rf:where:bound":
            c = self.d.chat
            d["chat"] = {"id": c["id"], "title": c.get("title"), "username": c.get("username"), "type": "supergroup"}
            self.wait.pop(uid, None)
            await cq.message.answer("📍 Публикуем в привязанном чате.")
            text, markup = await self.screen_rdraft(uid)
            await cq.message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)
            return None
        if data == "rf:subbot":
            self.wait[uid] = ("rf_subbot",)
            await cq.message.answer("Пришли ссылку на бота, которого нужно запустить для участия — можно с "
                                    "реф-параметром, например <code>https://t.me/partner_bot?start=zv</code> (или "
                                    "@partner_bot). /cancel — отмена.", parse_mode="HTML", disable_web_page_preview=True)
            return None
        if data == "rf:n" and (d.get("prize_kind") == "nft" or (d.get("prize_kind") == "custom"
                                                                 and len(d.get("items") or []) > 1)):
            await cq.answer("Победителей столько же, сколько призов по местам — меняй в «🎁 Приз»", show_alert=True)
            return None
        if data == "rf:custom":
            self.wait[uid] = ("rf_custom",)
            await cq.message.answer("✍️ Напиши свой приз.\n\nОдной строкой — одинаковый приз каждому победителю "
                                    "(например «100 ⭐»).\nНесколько строк — призы по местам: 1-я строка за 🥇, "
                                    "2-я за 🥈… (победителей будет столько же, сколько строк).\n/cancel — отмена.")
            return None
        if data == "rf:media":
            self.wait[uid] = ("rf_media",)
            await cq.message.answer("Пришли фото, видео или GIF для поста розыгрыша (видео можно и файлом). "
                                    "/cancel — отмена.")
            return None
        if data == "rf:nomedia":
            d["photo"] = None
            return await self.screen_rdraft(uid)
        if data in ("rf:n", "rf:endset", "rf:btn", "rf:subadd"):
            kind, prompt = {
                "rf:n": ("rf_n", f"Сколько победителей? (1–{rf.MAX_WINNERS})"),
                "rf:endset": ("rf_end", "Когда подвести итоги (МСК)? Например: 18:00, 12.12 18:00, 2ч, 1д"),
                "rf:btn": ("rf_btn", "Текст кнопки участия (до 40 символов), например «🎉 Участвовать»"),
                "rf:subadd": ("rf_sub", "Пришли @username канала, ссылку t.me/... или перешли сообщение из него. "
                                        "Бот должен быть там админом."),
            }[data]
            self.wait[uid] = (kind,)
            await cq.message.answer(prompt + " /cancel — отмена.")
            return None
        if data == "rf:end":
            d["ends_at"] = None
            d["end_i"] = (d["end_i"] + 1) % len(rf.ENDS)
        elif data.startswith("rf:gifts:"):
            return await self.screen_catalog(int(data[9:]), pick="rf:gift", nav_to="rf:gifts", back="rf:d",
                                             exclude=set())
        elif data.startswith("rf:gift:"):
            g = next((x for x in await self.d.catalog() if x["id"] == data[8:]), None)
            if g:
                d["gift"] = g
                d["prize_kind"], d["items"] = "gift", []
        elif data == "rf:prize":
            return await self.screen_rprize(uid)
        elif data == "rf:nft:r":
            return await self.screen_rnft(uid, d.get("_nft_page", 0), refresh=True)
        elif data.startswith("rf:nft:"):
            return await self.screen_rnft(uid, int(data[7:]))
        elif data == "rf:nftx":
            await cq.answer("Этот НФТ Telegram разрешит передать позже, чем подводятся итоги", show_alert=True)
            return None
        elif data.startswith("rf:nt:"):
            i = int(data[6:])
            nfts = d.get("_nfts") or []
            if 0 <= i < len(nfts):
                items = list(d.get("items") or []) if d.get("prize_kind") == "nft" else []
                slug = nfts[i]["slug"]
                if any(it["slug"] == slug for it in items):
                    items = [it for it in items if it["slug"] != slug]
                elif len(items) < rf.MAX_NFT:
                    items.append(dict(nfts[i]))
                d["items"] = items
                d["prize_kind"] = "nft" if items else "gift"
                if not items and not d.get("gift"):
                    d["gift"] = await self.default_gift()
            return await self.screen_rnft(uid, d.get("_nft_page", 0))
        elif data == "rf:subs":
            return await self.screen_rsubs(uid)
        elif data.startswith("rf:subdel:"):
            i = int(data[10:])
            if 0 <= i < len(d["required"]):
                d["required"].pop(i)
            return await self.screen_rsubs(uid)
        elif data == "rf:subself":
            c = d["chat"]
            d["required"].append({"id": c["id"], "title": c.get("title"), "username": c.get("username"),
                                  "url": c.get("url")})
            return await self.screen_rsubs(uid)
        elif data == "rf:prev":
            try:
                await self.r.preview(cq.message.chat.id, d)
            except Exception as e:  # noqa: BLE001
                await cq.message.answer(f"Не получилось показать: {esc(e)}")
            return None
        elif data == "rf:x":
            self.rdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            return await self.screen_raffles()
        elif data == "rf:go":
            r = await self.r.publish(d, uid)
            self.rdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            await cq.answer(f"🎲 Розыгрыш #{r['id']} опубликован!", show_alert=True)
            return await self.screen_raffles()
        return await self.screen_rdraft(uid)

    async def on_rf_input(self, message: Message, kind: str):
        """Ввод для розыгрыша. Возвращает экран для ответа."""
        uid = message.from_user.id
        raw = (message.text or "").strip()
        if kind == "rf_text":
            text = message.text if message.text is not None else (message.caption or "")
            ents = (message.entities if message.text is not None else message.caption_entities) or []
            tpl = dr.entities_to_template(text, ents).strip()
            if not dr.plain_text(tpl).strip():
                raise ApiError("invalid", "Нужен текст поста (можно фото, видео или GIF с подписью)")
            m = media.from_message(message)
            if len(dr.plain_text(tpl)) > (900 if m else 3500):
                raise ApiError("invalid", "Слишком длинный текст" + (" для подписи к фото/видео (до 900 символов)"
                                                                     if m else ""))
            chat = None
            if self.d._chat_id():
                c = self.d.chat
                chat = {"id": c["id"], "title": c.get("title"), "username": c.get("username"), "type": "supergroup"}
            self.rdrafts[uid] = {"text": tpl, "photo": m,
                                 "chat": chat, "winners": 1, "gift": await self.default_gift(),
                                 "prize_kind": "gift", "items": [],
                                 "end_i": rf.DEFAULT_END, "ends_at": None, "required": [], "button": "🎉 Участвовать"}
        else:
            d = self.rdrafts.get(uid)
            if d is None:
                return await self.screen_raffles()
            if kind == "rf_n":
                if not raw.isdigit() or not 1 <= int(raw) <= rf.MAX_WINNERS:
                    raise ApiError("invalid", f"Нужно число от 1 до {rf.MAX_WINNERS}")
                d["winners"] = int(raw)
            elif kind == "rf_end":
                d["ends_at"] = rf.parse_when(raw)
            elif kind == "rf_media":
                m = media.from_message(message)
                if not m:
                    raise ApiError("invalid", "Пришли фото, видео или GIF")
                if len(dr.plain_text(d["text"])) > 900:
                    raise ApiError("invalid", "Текст поста длиннее 900 символов — с фото/видео Telegram его не "
                                              "пропустит. Сократи текст (новый розыгрыш) или оставь без медиа")
                d["photo"] = m
            elif kind == "rf_custom":
                items = [t.strip()[:100] for t in raw.splitlines() if t.strip()]
                if not items:
                    raise ApiError("invalid", "Напиши приз текстом")
                if len(items) > rf.MAX_NFT:
                    raise ApiError("invalid", f"Не больше {rf.MAX_NFT} мест")
                d["prize_kind"], d["items"] = "custom", items
            elif kind == "rf_btn":
                if not raw or len(raw) > 40:
                    raise ApiError("invalid", "От 1 до 40 символов")
                d["button"] = raw
            elif kind == "rf_chat":
                d["chat"] = await self.resolve_chat(message, need_admin=False)
            elif kind == "rf_subbot":
                item = self.parse_bot_link(raw)
                d["_bot"] = item
                self.wait[uid] = ("rf_subtoken",)
                await message.answer(f"Бот: {esc(item['title'])}.\n\n" + self.TOKEN_PROMPT, parse_mode="HTML")
                return None
            elif kind == "rf_subtoken":
                item = d.pop("_bot", None)
                if item is None:
                    self.wait.pop(uid, None)
                    return await self.screen_rsubs(uid)
                try:
                    item["token"] = await self.bot_token(message, raw, item["username"])
                except ApiError:
                    d["_bot"] = item
                    raise
                d["required"] = [x for x in d["required"] if x.get("id") != item["id"]] + [item]
                self.wait.pop(uid, None)
                return await self.screen_rsubs(uid)
            elif kind == "rf_sub":
                c = await self.resolve_chat(message, need_admin=True)
                if all(x["id"] != c["id"] for x in d["required"]):
                    d["required"].append({k: c.get(k) for k in ("id", "title", "username", "url")})
                self.wait.pop(uid, None)
                return await self.screen_rsubs(uid)
        self.wait.pop(uid, None)
        return await self.screen_rdraft(uid)

    # ---------- задания и баллы ----------

    async def screen_tasks_admin(self):
        st = await self.t.stats()
        tasks = await self.t.all_tasks()
        lines = ["📋 <b>Задания и баллы</b>", "",
                 f"Участников в боте: <b>{st['users']}</b> · на балансах: {st['balance']} ✨ · "
                 f"заработано всего: {st['earned']} ✨ · обменов: {st['orders']}",
                 "", "Люди видят задания в личке бота (/start). За задания — баллы ✨, баллы меняют на подарки в "
                     "магазине.", ""]
        rows = []
        for t in tasks[:20]:
            icon = "🟢" if t["active"] else "⏸"
            lim = f"/{t['max_done']}" if t["max_done"] else ""
            rows.append([b(f"{icon} {tk.KINDS.get(t['kind'], '')} {t['title']} · +{t['reward']} · {t['done']}{lim}",
                           f"tk:v:{t['id']}")])
        if not tasks:
            lines.append("Заданий пока нет.")
        ref = int(self.t.cfg.get("ref_reward") or 0)
        extra = " + условия" if tk.needs_profile(self.t.cfg) else ""
        gate = self.t.cfg.get("gate") or []
        pending = len(await self.t.pending_proofs())
        if pending:
            rows.append([b(f"📸 Фото на проверке: {pending}", "tk:proofs")])
        rows += [[b("➕ Новое задание", "tk:add")],
                 [b(f"🔒 Обязательные условия ({len(gate)})" if gate else "🔒 Обязательные условия: выкл", "tk:gate")],
                 [b("🛒 Магазин", "tk:shop"), b((f"👥 За друга: {ref} ✨" if ref else "👥 За друга") + extra, "tk:ref")],
                 [b("💰 Начислить / списать", "tk:adj"), b("← Назад", "m")]]
        return "\n".join(lines), kb(rows)

    async def screen_gate_admin(self):
        gate = self.t.cfg.get("gate") or []
        lines = ["🔒 <b>Обязательные условия</b>", "",
                 "Пока человек не подписан на все каналы и не запустил всех ботов из списка, бот не пустит его в меню, "
                 "задания, магазин и приглашения — покажет условия и кнопку «✅ Я выполнил». На участие в розыгрышах "
                 "не действует (там своя подписка в настройках розыгрыша). Владельцев не проверяет.", "",
                 "📢 Канал — бот проверяет подписку сам (он должен быть админом канала).",
                 "🤖 Бот — с токеном бота проверка настоящая (запускал или нет); без токена засчитывается по "
                 "«Я выполнил», но не раньше чем через несколько секунд после показа условий.", ""]

        def line(c):
            if c.get("kind") == "bot":
                mode = "🔐 проверка по токену" if c.get("token") else "по нажатию"
                return f"• 🤖 {esc(c['title'])} → {esc(c.get('url'))} · {mode}"
            return f"• 📢 {esc(c['title'])} → {esc(c.get('url') or 'без кнопки')}"
        lines += [line(c) for c in gate] or ["Условий нет — бот пускает всех."]
        rows = [[b(("🤖 " if c.get("kind") == "bot" else "🔗 ") + c["title"], f"tk:gate:link:{i}"),
                 b("🗑", f"tk:gate:del:{i}")] for i, c in enumerate(gate)]
        rows += [[b("➕ Канал", "tk:gate:add"), b("➕ Бот", "tk:gate:bot")], [b("← Назад", "tk")]]
        return "\n".join(lines), kb(rows)

    async def screen_ref_admin(self):
        c = self.t.cfg
        m = c.get("ref_min") or {}
        rules = tk.ref_rules_text(c)
        lines = ["👥 <b>Награда за друга</b>", "",
                 "Друг засчитывается, когда впервые пришёл по ссылке и выполнил первое задание. Если есть условия, "
                 "релеер смотрит его профиль: НФТ и подарки, которые выставлены в профиле, и рейтинг Telegram.", "",
                 f"Базовая награда: <b>{int(c.get('ref_reward') or 0)} ✨</b>"]
        lines += ["", "<b>Условия и бонусы</b> (даётся наибольшая подходящая награда):"]
        lines += ["• " + esc(x) for x in rules] or ["• нет — засчитывается любой новый человек"]
        lines += ["", "Чтобы проверить профиль, релеер должен найти друга: у того должен быть username, или он "
                      "должен быть в чате проекта."]
        lines += ["", "<b>Текст приглашения</b> (подставляется при «📤 Отправить другу», ссылка добавится сама):",
                  f"<blockquote>{esc(c.get('ref_text') or '—')}</blockquote>"]
        rating = m.get("rating")
        rows = [[b("✏️ Базовая награда", "tk:ref:base"), b("💬 Текст приглашения", "tk:ref:text")],
                [b(f"🔍 Мин. НФТ: {m.get('nft') or 0}", "tk:ref:min:nft"),
                 b(f"🔍 Мин. подарков: {m.get('gifts') or 0}", "tk:ref:min:gifts")],
                [b(f"🔍 Мин. рейтинг: {'—' if rating is None else rating}", "tk:ref:min:rating")],
                [b("➕ Бонус за профиль", "tk:ref:add")]]
        for i, bn in enumerate(c.get("ref_bonus") or []):
            rows.append([b(f"🗑 {tk.cond_text(bn['kind'], bn['min'])} → {bn['reward']} ✨", f"tk:ref:del:{i}")])
        rows.append([b("← Назад", "tk")])
        return "\n".join(lines), kb(rows)

    async def screen_task_admin(self, tid: int):
        t = await self.d.db.one("SELECT * FROM tasks WHERE id = ?", (tid,))
        if not t:
            return await self.screen_tasks_admin()
        text = (f"{tk.KINDS.get(t['kind'], '')} <b>{esc(t['title'])}</b>\n\n"
                + (f"Условие: {esc(t['descr'])}\n" if t.get("descr") else "")
                + f"Ссылка: {esc(t['url'] or '—')}\n"
                f"Награда: {t['reward']} ✨\nВыполнили: {t['done']}"
                + (f" из {t['max_done']}" if t["max_done"] else "") + f"\nСтатус: {'идёт' if t['active'] else 'на паузе'}")
        return text, kb([[b("⏸ Пауза" if t["active"] else "▶️ Включить", f"tk:tg:{tid}"),
                          b("🗑 Удалить", f"tk:del:{tid}")], [b("← Назад", "tk")]])

    async def screen_shop_admin(self):
        items = await self.t.items(only_active=False)
        lines = ["🛒 <b>Магазин</b>", "", "Что можно купить за баллы. Подарки выдаёт релеер — следи за звёздами на нём.", ""]
        rows = []
        for it in items:
            if not it["active"]:
                continue
            stock = "∞" if it["stock"] < 0 else f"{max(0, it['stock'] - it['sold'])}"
            rows.append([b(f"🗑 {it['title']} — {it['price']} ✨ · продано {it['sold']} · осталось {stock}",
                           f"tk:sdel:{it['id']}")])
        if not rows:
            lines.append("Пока пусто.")
        else:
            lines.append("Нажми на товар, чтобы убрать его из магазина.")
        rows += [[b("➕ Подарок Telegram", "tk:sg:0"), b("💎 НФТ релеера", "tk:sn")], [b("← Назад", "tk")]]
        return "\n".join(lines), kb(rows)

    async def screen_shop_nft(self, uid: int):
        busy = await self.r.reserved() if self.r else set()
        in_shop = {json.loads(it["item"])["slug"] for it in await self.t.items() if it["kind"] == "nft"}
        nfts = [it for it in await gifter.nfts() if it["slug"] not in busy | in_shop]
        self.tdrafts[uid] = {"nfts": nfts}
        if not nfts:
            return "💎 Свободных НФТ на релеере нет.", kb([[b("← Назад", "tk:shop")]])
        rows = [[b(f"{it['title']}" + (f" · {it['fee']}★" if it.get("fee") else ""), f"tk:snp:{i}")]
                for i, it in enumerate(nfts[:40])]
        rows.append([b("← Назад", "tk:shop")])
        return "💎 Выбери НФТ для магазина (★ — комиссия Telegram за передачу):", kb(rows)

    async def on_tk_button(self, cq: CallbackQuery, data: str):
        uid = cq.from_user.id
        db = self.d.db
        if data == "tk":
            return await self.screen_tasks_admin()
        if data.startswith("tk:v:"):
            return await self.screen_task_admin(int(data[5:]))
        if data.startswith("tk:tg:"):
            tid = int(data[6:])
            await db.run("UPDATE tasks SET active = 1 - active WHERE id = ?", (tid,))
            return await self.screen_task_admin(tid)
        if data.startswith("tk:del:"):
            tid = int(data[7:])
            return "Удалить задание? Баллы, которые за него уже начислили, останутся.", \
                kb([[b("Да, удалить", f"tk:del!:{tid}"), b("Нет", f"tk:v:{tid}")]])
        if data.startswith("tk:del!:"):
            await db.run("DELETE FROM tasks WHERE id = ?", (int(data[8:]),))
            return await self.screen_tasks_admin()
        if data == "tk:add":
            return "Какое задание?", kb([[b("📢 Подписка на канал", "tk:add:channel")],
                                         [b("🤖 Запустить бота", "tk:add:bot")],
                                         [b("🔗 Перейти по ссылке", "tk:add:link")],
                                         [b("📸 С фото-доказательством", "tk:add:photo")], [b("← Назад", "tk")]])
        if data.startswith("tk:add:"):
            kind = data[7:]
            self.tdrafts[uid] = {"kind": kind}
            if kind == "photo":
                self.wait[uid] = ("tk_title",)
                await cq.message.answer("Задание с фото-доказательством: человек выполняет его и присылает фото, ты "
                                        "принимаешь или отклоняешь кнопками.\n\nКак назвать задание? Например «Отзыв "
                                        "в нашем чате» (до 60 символов). /cancel — отмена.")
                return None
            if kind == "channel":
                self.wait[uid] = ("tk_chan",)
                await cq.message.answer("Пришли @username канала, ссылку t.me/... или перешли сообщение из него. "
                                        "Бот должен быть админом канала — иначе он не проверит подписку. /cancel — отмена.")
            else:
                self.wait[uid] = ("tk_url",)
                await cq.message.answer(("Ссылка на бота-партнёра (можно с реф-параметром), например "
                                         "https://t.me/partner_bot?start=zv" if kind == "bot" else
                                         "Пришли ссылку (https://...)") + " /cancel — отмена.")
            return None
        if data == "tk:ref":
            return await self.screen_ref_admin()
        if data == "tk:proofs":
            ids = [p["id"] for p in await self.t.pending_proofs()][:10]
            for pid in ids:
                await self.t.send_proof(pid, to=[uid])
            await cq.answer(f"Прислал {len(ids)} фото на проверку" if ids else "Проверять нечего")
            return None
        if data == "tk:gate":
            return await self.screen_gate_admin()
        if data == "tk:gate:add":
            self.wait[uid] = ("tk_gate",)
            await cq.message.answer("Пришли @username канала, ссылку t.me/... или перешли сообщение из него. Бот "
                                    "должен быть админом канала — иначе он не проверит подписку. /cancel — отмена.")
            return None
        if data == "tk:gate:bot":
            self.wait[uid] = ("tk_gatebot",)
            await cq.message.answer("Пришли ссылку на бота, которого нужно запустить — можно с реф-параметром, "
                                    "например <code>https://t.me/partner_bot?start=zv</code> (или просто @partner_bot). "
                                    "/cancel — отмена.", parse_mode="HTML", disable_web_page_preview=True)
            return None
        if data.startswith("tk:gate:link:"):
            gate = self.t.cfg.get("gate") or []
            i = int(data[13:])
            if not 0 <= i < len(gate):
                return await self.screen_gate_admin()
            self.tdrafts[uid] = {"gate": dict(gate[i])}
            self.wait[uid] = ("tk_gatelink",)
            await cq.message.answer(f"Новая ссылка для кнопки «{esc(gate[i]['title'])}» (сейчас: "
                                    f"{esc(gate[i].get('url') or '—')}). Пришли ссылку или «-» — оставить как есть. "
                                    "/cancel — отмена.", parse_mode="HTML", disable_web_page_preview=True)
            return None
        if data.startswith("tk:gate:del:"):
            gate = list(self.t.cfg.get("gate") or [])
            i = int(data[12:])
            if 0 <= i < len(gate):
                gate.pop(i)
                await self.t.save_cfg(gate=gate)
                self.t.gate_ok.clear()
            return await self.screen_gate_admin()
        if data == "tk:ref:base":
            self.wait[uid] = ("tk_ref",)
            await cq.message.answer("Базовая награда за друга в ✨ (засчитывается, когда друг выполнил первое "
                                    "задание). 0 — без базовой награды (только бонусы). /cancel — отмена.")
            return None
        if data == "tk:ref:text":
            self.wait[uid] = ("tk_reftext",)
            await cq.message.answer("Пришли текст приглашения — его увидит друг вместе со ссылкой (до 500 символов, "
                                    "эмодзи можно). «-» — только ссылка. /cancel — отмена.")
            return None
        if data.startswith("tk:ref:min:"):
            kind = data[11:]
            self.wait[uid] = ("tk_refmin", kind)
            await cq.message.answer({"nft": "Сколько НФТ минимум должно быть в профиле друга? 0 — не важно.",
                                     "gifts": "Сколько подарков (любых) минимум в профиле друга? 0 — не важно.",
                                     "rating": "Минимальный рейтинг Telegram у друга (уровень, например 2)? "
                                               "«-» — не важно. Скрытый рейтинг не проходит условие."}[kind]
                                    + " /cancel — отмена.")
            return None
        if data == "tk:ref:add":
            self.wait[uid] = ("tk_refbonus",)
            await cq.message.answer("Бонус за профиль друга: что, от скольки и сколько ✨. Например:\n"
                                    "<code>нфт 2 100</code> — от 2 НФТ в профиле → 100 ✨\n"
                                    "<code>подарки 10 70</code> — от 10 подарков → 70 ✨\n"
                                    "<code>рейтинг 3 80</code> — рейтинг от 3 → 80 ✨\n/cancel — отмена.",
                                    parse_mode="HTML")
            return None
        if data.startswith("tk:ref:del:"):
            bonus = list(self.t.cfg.get("ref_bonus") or [])
            i = int(data[11:])
            if 0 <= i < len(bonus):
                bonus.pop(i)
                await self.t.save_cfg(ref_bonus=bonus)
            return await self.screen_ref_admin()
        if data == "tk:adj":
            self.wait[uid] = ("tk_adj",)
            await cq.message.answer("Напиши id человека и сколько начислить, например <code>123456789 100</code> "
                                    "(со знаком минус — списать). /cancel — отмена.", parse_mode="HTML")
            return None
        if data == "tk:shop":
            return await self.screen_shop_admin()
        if data.startswith("tk:sdel:"):
            await db.run("UPDATE shop SET active = 0 WHERE id = ?", (int(data[8:]),))
            return await self.screen_shop_admin()
        if data.startswith("tk:sg:"):
            return await self.screen_catalog(int(data[6:]), pick="tk:sgp", nav_to="tk:sg", back="tk:shop", exclude=set())
        if data.startswith("tk:sgp:"):
            g = next((x for x in await self.d.catalog() if x["id"] == data[7:]), None)
            if not g:
                return await self.screen_shop_admin()
            self.tdrafts[uid] = {"kind": "gift", "gift": g, "title": f"{g['emoji']} Подарок {g['price']}★"}
            self.wait[uid] = ("tk_price",)
            await cq.message.answer(f"Сколько ✨ стоит {g['emoji']} (релееру он обойдётся в {g['price']}★)? /cancel — "
                                    "отмена.")
            return None
        if data == "tk:sn":
            return await self.screen_shop_nft(uid)
        if data.startswith("tk:snp:"):
            nfts = (self.tdrafts.get(uid) or {}).get("nfts") or []
            i = int(data[7:])
            if not 0 <= i < len(nfts):
                return await self.screen_shop_admin()
            self.tdrafts[uid] = {"kind": "nft", "item": nfts[i], "title": f"💎 {nfts[i]['title']}"}
            self.wait[uid] = ("tk_price",)
            await cq.message.answer(f"Сколько ✨ стоит {esc(nfts[i]['title'])}? /cancel — отмена.", parse_mode="HTML")
            return None
        return await self.screen_tasks_admin()

    async def on_tk_input(self, message: Message, kind: str):
        uid = message.from_user.id
        raw = (message.text or "").strip()
        d = self.tdrafts.get(uid) or {}

        def number(lo: int = 0) -> int:
            if not re.fullmatch(r"\d{1,9}", raw) or int(raw) < lo:
                raise ApiError("invalid", "Нужно целое число" + (f" от {lo}" if lo else ""))
            return int(raw)

        if kind == "tk_ref":
            await self.t.save_cfg(ref_reward=number())
            self.wait.pop(uid, None)
            return await self.screen_ref_admin()
        elif kind == "tk_gate":
            c = await self.resolve_chat(message, need_admin=True)
            url = f"https://t.me/{c['username']}" if c.get("username") else c.get("url")
            gate = [x for x in self.t.cfg.get("gate") or [] if x["id"] != c["id"]]
            if len(gate) >= 10:
                raise ApiError("invalid", "Не больше 10 каналов")
            self.tdrafts[uid] = {"gate": {"id": c["id"], "title": c["title"], "username": c.get("username"),
                                          "url": url}}
            self.wait[uid] = ("tk_gatelink",)
            await message.answer(f"Канал: <b>{esc(c['title'])}</b>.\n\nКакую ссылку поставить на кнопку? Пришли свою "
                                 "(например пригласительную <code>https://t.me/+AbCd…</code> или ссылку с заявками)"
                                 + (f" или «-» — оставить стандартную: {esc(url)}" if url else
                                    ". У закрытого канала без своей ссылки кнопки не будет — пришли ссылку.")
                                 + "\n/cancel — отмена.", parse_mode="HTML", disable_web_page_preview=True)
            return None
        elif kind == "tk_gatebot":
            item = self.parse_bot_link(raw)
            gate = self.t.cfg.get("gate") or []
            if len([x for x in gate if x["id"] != item["id"]]) >= 10:
                raise ApiError("invalid", "Не больше 10 условий")
            self.tdrafts[uid] = {"gate": item}
            self.wait[uid] = ("tk_gatetoken",)
            await message.answer(f"Бот: {esc(item['title'])}.\n\n" + self.TOKEN_PROMPT, parse_mode="HTML")
            return None
        elif kind == "tk_gatetoken":
            ch = (self.tdrafts.get(uid) or {}).get("gate")
            if not ch:
                self.wait.pop(uid, None)
                return await self.screen_gate_admin()
            ch["token"] = await self.bot_token(message, raw, ch["username"])
            gate = [x for x in self.t.cfg.get("gate") or [] if x["id"] != ch["id"]] + [ch]
            await self.t.save_cfg(gate=gate)
            self.t.gate_ok.clear()
            self.tdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            return await self.screen_gate_admin()
        elif kind == "tk_gatelink":
            ch = (self.tdrafts.get(uid) or {}).get("gate")
            if not ch:
                self.wait.pop(uid, None)
                return await self.screen_gate_admin()
            if ch.get("kind") == "bot" and raw not in ("-", "—") and not re.fullmatch(
                    rf"(https?://)?(www\.)?(t\.me|telegram\.me)/{re.escape(ch['username'])}"
                    r"((/[A-Za-z0-9_]{1,64})?/?(\?\S*)?)", raw, re.I):
                raise ApiError("invalid", f"Нужна ссылка на этого же бота: https://t.me/{ch['username']}?start=…")
            if raw in ("-", "—"):
                if not ch.get("url"):
                    raise ApiError("invalid", "У этого канала нет стандартной ссылки — пришли свою")
            elif re.fullmatch(r"(https?://)?(t\.me|telegram\.me)/\S+|https?://\S+", raw):
                ch["url"] = raw if raw.startswith("http") else "https://" + raw
            else:
                raise ApiError("invalid", "Нужна ссылка вида https://t.me/+AbCd… или «-»")
            gate = [x for x in self.t.cfg.get("gate") or [] if x["id"] != ch["id"]]
            old = next((i for i, x in enumerate(self.t.cfg.get("gate") or []) if x["id"] == ch["id"]), None)
            gate.insert(old if old is not None else len(gate), ch)
            await self.t.save_cfg(gate=gate)
            self.t.gate_ok.clear()
            self.tdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            return await self.screen_gate_admin()
        elif kind == "tk_reftext":
            if len(raw) > 500:
                raise ApiError("invalid", "Слишком длинно — до 500 символов")
            await self.t.save_cfg(ref_text="" if raw in ("-", "—") else (message.text or "").strip())
            self.wait.pop(uid, None)
            return await self.screen_ref_admin()
        elif kind == "tk_refmin":
            what = self.wait[uid][1]
            mins = dict(self.t.cfg.get("ref_min") or {})
            if what == "rating":
                if raw in ("-", "—", ""):
                    mins["rating"] = None
                elif re.fullmatch(r"-?\d{1,3}", raw):
                    mins["rating"] = int(raw)
                else:
                    raise ApiError("invalid", "Нужно число (уровень рейтинга) или «-»")
            else:
                mins[what] = number()
            await self.t.save_cfg(ref_min=mins)
            self.wait.pop(uid, None)
            return await self.screen_ref_admin()
        elif kind == "tk_refbonus":
            m = re.fullmatch(r"(нфт|nft|подарк\w*|gifts?|рейтинг\w*|rating)\s+(-?\d{1,4})\s+(\d{1,9})", raw.lower())
            if not m:
                raise ApiError("invalid", "Формат: нфт 2 100, подарки 10 70 или рейтинг 3 80")
            k = "nft" if m.group(1) in ("нфт", "nft") else "rating" if m.group(1).startswith(("рейт", "rat")) \
                else "gifts"
            bonus = list(self.t.cfg.get("ref_bonus") or []) + [{"kind": k, "min": int(m.group(2)),
                                                               "reward": int(m.group(3))}]
            if len(bonus) > 10:
                raise ApiError("invalid", "Не больше 10 бонусов")
            await self.t.save_cfg(ref_bonus=bonus)
            self.wait.pop(uid, None)
            return await self.screen_ref_admin()
        elif kind == "tk_adj":
            m = re.fullmatch(r"(\d{3,20})\s+([+-]?\d{1,9})", raw)
            if not m:
                raise ApiError("invalid", "Формат: id сумма, например 123456789 100")
            bal = await self.t.adjust(int(m.group(1)), int(m.group(2)), f"admin:{uid}")
            await message.answer(f"✅ Готово. Баланс теперь: {bal} ✨")
        elif kind == "tk_chan":
            c = await self.resolve_chat(message, need_admin=True)
            url = f"https://t.me/{c['username']}" if c.get("username") else c.get("url")
            if not url:
                raise ApiError("invalid", "У закрытого канала нет ссылки-приглашения — дай боту право приглашать "
                                          "пользователей и пришли канал ещё раз")
            d.update(url=url, chat_id=c["id"], title=f"Подписаться на {c['title']}"[:60])
            self.tdrafts[uid] = d
            self.wait[uid] = ("tk_reward",)
            await message.answer(f"Канал: {esc(c['title'])}. Сколько ✨ за подписку?", parse_mode="HTML")
            return None
        elif kind == "tk_url":
            if not re.match(r"^(https?://|tg://)\S+$", raw):
                raise ApiError("invalid", "Нужна ссылка вида https://...")
            d["url"] = raw
            self.wait[uid] = ("tk_title",)
            await message.answer("Как назвать задание? Например «Запусти Boinkers» (до 60 символов).")
            return None
        elif kind == "tk_title":
            if not raw:
                raise ApiError("invalid", "Напиши название")
            d["title"] = raw[:60]
            self.tdrafts[uid] = d
            if d.get("kind") == "photo":
                self.wait[uid] = ("tk_descr",)
                await message.answer("Что нужно сделать и что должно быть на фото? Например: «Оставь отзыв в "
                                     "чате и пришли скриншот, где видно твой ник» (до 1000 символов).")
                return None
            self.wait[uid] = ("tk_reward",)
            await message.answer("Сколько ✨ за выполнение?")
            return None
        elif kind == "tk_descr":
            if not raw:
                raise ApiError("invalid", "Напиши условие задания")
            d["descr"] = raw[:1000]
            self.wait[uid] = ("tk_purl",)
            await message.answer("Ссылка для кнопки «🔗 Открыть» (куда идти выполнять), или «-» — без ссылки.")
            return None
        elif kind == "tk_purl":
            if raw in ("-", "—"):
                d["url"] = ""
            elif re.match(r"^(https?://|tg://)\S+$", raw):
                d["url"] = raw
            else:
                raise ApiError("invalid", "Нужна ссылка вида https://... или «-»")
            self.wait[uid] = ("tk_reward",)
            await message.answer("Сколько ✨ за выполнение (после того как примешь фото)?")
            return None
        elif kind == "tk_reward":
            await self.t.add_task(d["kind"], d["title"], d.get("url", ""), number(1), chat_id=d.get("chat_id"),
                                  descr=d.get("descr"))
            self.tdrafts.pop(uid, None)
        elif kind == "tk_price":
            if d.get("kind") == "nft":
                await self.t.add_item("nft", d["title"], number(1), item=d["item"])
            else:
                await self.t.add_item("gift", d["title"], number(1), gift=d["gift"])
            self.tdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            return await self.screen_shop_admin()
        self.wait.pop(uid, None)
        return await self.screen_tasks_admin()

    # ---------- рассылка ----------

    async def screen_bc(self):
        lines = ["📣 <b>Рассылка</b>", "",
                 "Пришли боту сообщение — он разошлёт его точной копией (текст, фото, видео, премиум-эмодзи, "
                 "форматирование) всем, кто запускал бота. Можно добавить кнопку-ссылку и выбрать, кому слать.", ""]
        icons = {"running": "▶️", "done": "✅", "stopped": "⛔"}
        for r in await self.bc.recent():
            p = r["progress"]
            lines.append(f"{icons.get(r['status'], '')} #{r['id']} {when(r['created_at'])} · "
                         f"{esc(bc.AUDIENCES.get(r['audience'], ''))} · доставлено {p.get('sent', 0)} / {r['total']}"
                         + (f" · заблокировали {p['blocked']}" if p.get("blocked") else ""))
        rows = [[b("⛔ Остановить рассылку", "bc:stop")]] if self.bc.running() else []
        rows += [[b("➕ Новая рассылка", "bc:new")], [b("🔄 Обновить", "bc"), b("← Назад", "m")]]
        return "\n".join(lines), kb(rows)

    async def screen_bc_draft(self, uid: int):
        d = self.bdrafts.get(uid)
        if not d:
            return await self.screen_bc()
        n = len(await self.bc.audience(d["audience"]))
        btn = f"{esc(d['button_text'])} → {esc(d['button_url'])}" if d.get("button_text") else "нет"
        text = ("📣 <b>Новая рассылка</b>\n\nСообщение — то, что ты прислал выше (нажми «👁 Предпросмотр», чтобы "
                f"увидеть, как его получат).\n\nКому: <b>{esc(bc.AUDIENCES[d['audience']])}</b> — {n} чел.\n"
                f"Кнопка: {btn}\n\n⚠️ Не удаляй исходное сообщение, пока рассылка не закончится.")
        rows = [[b(f"👥 Кому: {bc.AUDIENCES[d['audience']]}", "bc:aud")],
                [b("🔘 Кнопка-ссылка", "bc:btn"), b("👁 Предпросмотр", "bc:prev")],
                [b(f"🚀 Отправить ({n})", "bc:go"), b("✖️ Отмена", "bc:x")]]
        return text, kb(rows)

    async def on_bc_button(self, cq: CallbackQuery, data: str):
        uid = cq.from_user.id
        d = self.bdrafts.get(uid)
        if data == "bc":
            return await self.screen_bc()
        if data == "bc:stop":
            ok = await self.bc.stop()
            await cq.answer("Останавливаю рассылку" if ok else "Рассылка не идёт", show_alert=True)
            return await self.screen_bc()
        if data == "bc:new":
            self.wait[uid] = ("bc_msg",)
            await cq.message.answer("Пришли сообщение для рассылки — ровно так, как его должны увидеть люди: текст, "
                                    "фото или видео с подписью, жирный, ссылки, премиум-эмодзи. /cancel — отмена.")
            return None
        if d is None:
            await cq.answer("Черновик устарел — начни заново", show_alert=True)
            return await self.screen_bc()
        if data == "bc:d":
            return await self.screen_bc_draft(uid)
        if data == "bc:aud":
            order = list(bc.AUDIENCES)
            d["audience"] = order[(order.index(d["audience"]) + 1) % len(order)]
        elif data == "bc:btn":
            self.wait[uid] = ("bc_btn",)
            await cq.message.answer("Кнопка под сообщением: текст и ссылка через «|», например\n"
                                    "<code>🎁 Забрать подарок | https://t.me/zvezdych_bot?start=go</code>\n"
                                    "«-» — без кнопки. /cancel — отмена.", parse_mode="HTML")
            return None
        elif data == "bc:prev":
            try:
                await self.bc.preview(cq.message.chat.id, d)
            except Exception as e:  # noqa: BLE001
                await cq.message.answer(f"Не получилось показать: {esc(e)}")
            return None
        elif data == "bc:go":
            n = len(await self.bc.audience(d["audience"]))
            return (f"Отправить рассылку <b>{n}</b> людям ({esc(bc.AUDIENCES[d['audience']])})? Отменить уже "
                    "отправленное нельзя, но рассылку можно остановить.",
                    kb([[b("✅ Да, отправить", "bc:go!"), b("Нет", "bc:d")]]))
        elif data == "bc:go!":
            bid = await self.bc.create(d, uid)
            self.bdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            await cq.answer(f"📣 Рассылка #{bid} пошла! Прогресс пришлю сообщением.", show_alert=True)
            return await self.screen_bc()
        elif data == "bc:x":
            self.bdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            return await self.screen_bc()
        return await self.screen_bc_draft(uid)

    async def on_bc_input(self, message: Message, kind: str):
        uid = message.from_user.id
        if kind == "bc_msg":
            self.bdrafts[uid] = {"from_chat": message.chat.id, "message_id": message.message_id, "audience": "all",
                                 "button_text": None, "button_url": None}
        elif kind == "bc_btn":
            d = self.bdrafts.get(uid)
            if d is None:
                self.wait.pop(uid, None)
                return await self.screen_bc()
            raw = (message.text or "").strip()
            if raw in ("-", "—"):
                d["button_text"] = d["button_url"] = None
            else:
                m = re.fullmatch(r"(.{1,40}?)\s*\|\s*((?:https?|tg)://\S+)", raw)
                if not m:
                    raise ApiError("invalid", "Формат: Текст кнопки | https://ссылка")
                d["button_text"], d["button_url"] = m.group(1).strip(), m.group(2)
        self.wait.pop(uid, None)
        return await self.screen_bc_draft(uid)

    # ---------- посты в канал ----------

    async def screen_pc(self):
        lines = ["📰 <b>Посты в канал</b>", "",
                 "Пришли боту сообщение — текст, фото или видео, с форматированием и премиум-эмодзи. Бот опубликует "
                 "его в канале от своего имени с кнопками-ссылками, сразу или в назначенное время. Бот должен быть "
                 "админом канала с правом публикации.", ""]
        icons = {"scheduled": "⏰", "posting": "📤", "posted": "✅", "failed": "⚠️", "cancelled": "✖️"}
        rows = []
        for p in await self.ps.recent():
            link = self.ps.link(p)
            line = f"{icons.get(p['status'], '')} #{p['id']} · {esc(p['chat_title'] or p['chat_id'])}"
            if p["status"] == "scheduled":
                line += f" · {esc(rf.when_text(p['publish_at']))}"
                rows.append([b(f"✏️ Изменить #{p['id']}", f"pc:e:{p['id']}"),
                             b(f"✖️ Отменить #{p['id']}", f"pc:cancel:{p['id']}")])
            elif p["status"] == "posted":
                line += f" · {when(p['posted_at'])}" + (f' · <a href="{esc(link)}">пост</a>' if link else "")
                rows.append([b(f"✏️ Изменить #{p['id']}", f"pc:e:{p['id']}")])
            elif p.get("error"):
                line += f" · {esc(p['error'])}"
            lines.append(line)
        rows += [[b("➕ Новый пост", "pc:new")], [b("🔄 Обновить", "pc"), b("← Назад", "m")]]
        return "\n".join(lines), kb(rows)

    async def screen_pc_draft(self, uid: int):
        d = self.pdrafts.get(uid)
        if not d:
            return await self.screen_pc()
        ch = d.get("chat")
        when_ = esc(rf.when_text(d["publish_at"])) if d.get("publish_at") else "сразу"
        text = ("📰 <b>Новый пост в канал</b>\n\nСообщение — то, что ты прислал выше («👁 Предпросмотр» покажет, как "
                f"оно выйдет).\n\nКанал: " + (f"<b>{esc(ch['title'])}</b>" if ch else "⚠️ не выбран")
                + f"\nКнопки:\n{esc(ps.buttons_text(d['buttons']))}\nКогда: <b>{when_}</b>\n\n"
                "⚠️ Не удаляй исходное сообщение, пока пост не вышел.")
        rows = [[b("📍 Канал", "pc:where"), b("🔘 Кнопки", "pc:btn")],
                [b("⏰ Время", "pc:when")] + ([b("⚡ Сразу", "pc:now")] if d.get("publish_at") else []),
                [b("👁 Предпросмотр", "pc:prev")],
                [b("⏰ Запланировать" if d.get("publish_at") else "✅ Опубликовать", "pc:go"), b("✖️ Отмена", "pc:x")]]
        return text, kb(rows)

    async def screen_pc_edit(self, pid: int):
        p = await self.ps.get(pid)
        if not p or p["status"] not in ("posted", "scheduled"):
            return await self.screen_pc()
        link = self.ps.link(p)
        kind = p.get("kind") or "other"
        what = {"text": "текстовый", "photo": "с фото", "video": "с видео", "animation": "с GIF"}.get(kind, "")
        text = (f"✏️ <b>Пост #{pid}</b> {what} · {esc(p['chat_title'] or p['chat_id'])}"
                + (f' · <a href="{esc(link)}">открыть</a>' if link else f" · выйдет {esc(rf.when_text(p['publish_at']))}")
                + f"\n\nКнопки:\n{esc(ps.buttons_text(json.loads(p['buttons'] or '[]')))}")
        content = "📝 Текст" if kind == "text" else "📝 Подпись / медиа" if p["status"] == "posted" else "📝 Содержимое"
        rows = [[b(content, f"pc:et:{pid}"), b("🔘 Кнопки", f"pc:eb:{pid}")], [b("← Назад", "pc")]]
        return text, kb(rows)

    async def on_pc_button(self, cq: CallbackQuery, data: str):
        uid = cq.from_user.id
        d = self.pdrafts.get(uid)
        if data == "pc":
            return await self.screen_pc()
        if data.startswith("pc:e:"):
            return await self.screen_pc_edit(int(data[5:]))
        if data.startswith("pc:et:"):
            pid = int(data[6:])
            p = await self.ps.get(pid)
            self.wait[uid] = ("pc_etext", pid)
            hint = ("Пришли новый текст поста (форматирование и премиум-эмодзи сохранятся)."
                    if (p or {}).get("kind") == "text" or (p or {}).get("status") == "scheduled" else
                    "Пришли новую подпись текстом — или новое фото/видео с подписью, чтобы заменить и медиа.")
            await cq.message.answer(hint + " /cancel — отмена.")
            return None
        if data.startswith("pc:eb:"):
            pid = int(data[6:])
            self.wait[uid] = ("pc_ebtn", pid)
            await cq.message.answer("Новые кнопки — по строке на ряд, «Текст | ссылка», в одном ряду через «&&». "
                                    "«-» — убрать все кнопки. /cancel — отмена.")
            return None
        if data.startswith("pc:cancel:"):
            ok = await self.ps.cancel(int(data[10:]))
            await cq.answer("Отменено" if ok else "Уже не запланирован")
            return await self.screen_pc()
        if data == "pc:new":
            self.wait[uid] = ("pc_msg",)
            await cq.message.answer("Пришли пост — ровно так, как он должен выйти в канале: текст, фото или видео с "
                                    "подписью, форматирование, премиум-эмодзи. Кнопки добавим дальше. /cancel — отмена.")
            return None
        if d is None:
            await cq.answer("Черновик устарел — начни заново", show_alert=True)
            return await self.screen_pc()
        if data == "pc:d":
            return await self.screen_pc_draft(uid)
        if data == "pc:where":
            self.wait[uid] = ("pc_chan",)
            known = await self.ps.channels()
            markup = kb([[b(f"📍 {c['title']}", f"pc:ch:{i}")] for i, c in enumerate(known)]) if known else None
            await cq.message.answer("В какой канал? Пришли @username, ссылку t.me/... или перешли сообщение из канала"
                                    + (" — или выбери из недавних" if known else "")
                                    + ". Бот должен быть админом с правом публикации. /cancel — отмена.",
                                    reply_markup=markup)
            return None
        if data.startswith("pc:ch:"):
            known = await self.ps.channels()
            i = int(data[6:])
            if 0 <= i < len(known):
                d["chat"] = known[i]
                self.wait.pop(uid, None)
            return await self.screen_pc_draft(uid)
        if data == "pc:btn":
            self.wait[uid] = ("pc_btn",)
            await cq.message.answer("Кнопки под постом — по строке на ряд, «Текст | ссылка». Несколько кнопок в одном "
                                    "ряду — через «&&». Например:\n<code>🎁 Забрать подарок | https://t.me/zvezdych_bot"
                                    "?start=go\n📢 Канал | https://t.me/zvezd && 💬 Чат | https://t.me/zvezd_chat</code>"
                                    "\n«-» — без кнопок. /cancel — отмена.", parse_mode="HTML",
                                    disable_web_page_preview=True)
            return None
        if data == "pc:when":
            self.wait[uid] = ("pc_when",)
            await cq.message.answer("Когда опубликовать (МСК)? Например: 18:00, 12.12 18:00, через 2ч. «-» — сразу. "
                                    "/cancel — отмена.")
            return None
        if data == "pc:now":
            d["publish_at"] = None
        elif data == "pc:prev":
            try:
                await self.ps.preview(cq.message.chat.id, d)
            except Exception as e:  # noqa: BLE001
                await cq.message.answer(f"Не получилось показать: {esc(e)}")
            return None
        elif data == "pc:go":
            if not d.get("chat"):
                await cq.answer("Сначала выбери канал", show_alert=True)
                return None
            p = await self.ps.create(d, uid)
            self.pdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            if p["status"] == "posted":
                await cq.answer("✅ Пост опубликован!", show_alert=True)
            else:
                await cq.answer(f"⏰ Пост запланирован на {rf.when_text(p['publish_at'])}", show_alert=True)
            return await self.screen_pc()
        elif data == "pc:x":
            self.pdrafts.pop(uid, None)
            self.wait.pop(uid, None)
            return await self.screen_pc()
        return await self.screen_pc_draft(uid)

    async def on_pc_input(self, message: Message, kind: str):
        uid = message.from_user.id
        raw = (message.text or "").strip()
        if kind in ("pc_etext", "pc_ebtn"):
            pid = self.wait[uid][1]
            if kind == "pc_ebtn":
                await self.ps.edit_buttons(pid, ps.parse_buttons(message.text or ""))
                await message.answer("✅ Кнопки обновлены")
            else:
                what = await self.ps.edit_content(pid, message)
                await message.answer(f"✅ Изменено: {what}")
            self.wait.pop(uid, None)
            return await self.screen_pc_edit(pid)
        if kind == "pc_msg":
            known = await self.ps.channels()
            self.pdrafts[uid] = {"from_chat": message.chat.id, "message_id": message.message_id,
                                 "chat": known[0] if known else None, "buttons": [], "publish_at": None,
                                 "kind": ps.kind_of(message)}
        else:
            d = self.pdrafts.get(uid)
            if d is None:
                self.wait.pop(uid, None)
                return await self.screen_pc()
            if kind == "pc_chan":
                c = await self.resolve_chat(message, need_admin=False)
                d["chat"] = {"id": c["id"], "title": c["title"], "username": c.get("username")}
            elif kind == "pc_btn":
                d["buttons"] = ps.parse_buttons(message.text or "")
            elif kind == "pc_when":
                d["publish_at"] = None if raw in ("-", "—", "сейчас", "сразу") else rf.parse_when(raw)
        self.wait.pop(uid, None)
        return await self.screen_pc_draft(uid)

    # ---------- баны ----------

    async def screen_bans(self):
        rows_db = await self.t.banned_list()
        lines = ["🚫 <b>Баны</b>", "",
                 "Забаненный не может пользоваться ботом (меню, задания, магазин), не участвует в розыгрышах (и выбывает "
                 "из идущих на итогах), раздачах по комментариям и чат-дропе, не получает рассылки; за его приглашение "
                 "баллы не начисляются. Баланс сохраняется — после разбана всё вернётся.", ""]
        rows = []
        for u in rows_db:
            who_ = "@" + esc(u["username"]) if u.get("username") else esc(u.get("name") or "")
            lines.append(f"• {who_} id <code>{u['user_id']}</code> · {when(u['banned_at'])}"
                         + (f" · {esc(u['ban_reason'])}" if u.get("ban_reason") else ""))
            rows.append([b(f"✅ Разбанить {('@' + u['username']) if u.get('username') else u['user_id']}",
                           f"ban:un:{u['user_id']}")])
        if not rows_db:
            lines.append("Забаненных нет.")
        rows += [[b("➕ Забанить", "ban:add")], [b("← Назад", "m")]]
        return "\n".join(lines), kb(rows)

    async def on_ban_button(self, cq: CallbackQuery, data: str):
        uid = cq.from_user.id
        if data == "ban:add":
            self.wait[uid] = ("ban_add",)
            await cq.message.answer("Кого забанить? Пришли id или @username и, если хочешь, причину через пробел, "
                                    "например <code>123456789 накрутка рефералов</code>. /cancel — отмена.",
                                    parse_mode="HTML")
            return None
        if data.startswith("ban:un:"):
            ok = await self.t.unban(int(data[7:]))
            await cq.answer("✅ Разбанен" if ok else "Уже не в бане")
        return await self.screen_bans()

    async def on_ban_input(self, message: Message, kind: str):
        uid = message.from_user.id
        raw = (message.text or "").strip()
        ref, _, reason = raw.partition(" ")
        u = await self.t.find_user(ref)
        if not u:
            raise ApiError("invalid", "Не нашёл такого человека. По @username можно забанить только тех, кто "
                                      "запускал бота — иначе пришли id")
        await self.t.ban(u["user_id"], reason.strip() or None, uid)
        self.wait.pop(uid, None)
        name = "@" + esc(u["username"]) if u.get("username") else f"id {u['user_id']}"
        await message.answer(f"🚫 {name} забанен.", parse_mode="HTML")
        return await self.screen_bans()

    # ---------- статистика ----------

    async def screen_stats(self, period: str = "all"):
        st = await self.t.user_stats()
        days = {"1": 1, "7": 7, "30": 30}.get(period)
        since = int(time.time()) - days * 86400 if days else None
        leaders = await self.t.ref_leaders(since)
        lines = ["📈 <b>Пользователи</b>", "",
                 f"Всего в боте: <b>{st['total']}</b>",
                 f"Новых: за сутки <b>{st['day']}</b> · за 7 дней <b>{st['week']}</b> · за 30 дней <b>{st['month']}</b>",
                 f"Выполняли задания: {st['active']} (за 7 дней — {st['active_week']})",
                 f"Участвовали в розыгрышах: {st['raffles']}",
                 f"Пришли по приглашению: {st['invited']}, засчитано: {st['counted']}",
                 f"Баллы: на балансах {st['balance']} ✨ · заработано всего {st['earned']} ✨",
                 f"Обменов в магазине: {st['orders']} (на {st['spent']} ✨)", "",
                 "🏆 <b>Лидеры по приглашениям</b> — " + {"1": "за сутки", "7": "за 7 дней", "30": "за 30 дней"}
                 .get(period, "за всё время"),
                 "<i>засчитано / пришло по ссылке · заработано</i>"]
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        for i, r in enumerate(leaders, 1):
            name = "@" + esc(r["username"]) if r.get("username") else esc(r.get("name") or r["user_id"])
            lines.append(f"{medals.get(i, f'{i}.')} {name} (id <code>{r['user_id']}</code>) — "
                         f"<b>{r['counted'] or 0}</b> / {r['invited']} · {r['earned']} ✨")
        if not leaders:
            lines.append("пока никого")
        tabs = [(p, t) for p, t in (("1", "Сутки"), ("7", "7 дней"), ("30", "30 дней"), ("all", "Всё время"))]
        rows = [[b(("✅ " if p == period else "") + t, f"st:{p}") for p, t in tabs],
                [b("🔄 Обновить", f"st:{period}"), b("← Назад", "m")]]
        return "\n".join(lines), kb(rows)

    # ---------- кнопки ----------

    async def show(self, cq: CallbackQuery, screen) -> None:
        text, markup = screen
        try:
            await cq.message.edit_text(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)
        except Exception as e:  # noqa: BLE001
            if "not modified" not in str(e):
                log.info("admin edit: %s", e)
                await cq.message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)

    async def screen_by_name(self, name: str):
        return await {"m": self.screen_main, "lim": self.screen_limits, "post": self.screen_post,
                      "pz": self.screen_prizes}.get(name, self.screen_main)()

    async def on_button(self, cq: CallbackQuery) -> None:
        data = cq.data or ""
        uid = cq.from_user.id
        note = None
        if data == "ban" or data.startswith("ban:"):
            screen = await self.on_ban_button(cq, data)
            if screen is not None:
                await self.show(cq, screen)
            try:
                await cq.answer()
            except Exception:  # noqa: BLE001
                pass
            return
        if data == "st" or data.startswith("st:"):
            await self.show(cq, await self.screen_stats(data[3:] or "all"))
            await cq.answer()
            return
        if data.split(":")[0] in ("ga", "rf", "tk", "bc", "pc"):
            handler = {"ga": self.on_ga_button, "rf": self.on_rf_button, "tk": self.on_tk_button,
                       "bc": self.on_bc_button, "pc": self.on_pc_button}[data.split(":")[0]]
            screen = await handler(cq, data)
            if screen is None:
                await cq.answer()
                return
            await self.show(cq, screen)
            try:
                await cq.answer()
            except Exception:  # noqa: BLE001 - уже ответили всплывающим окном
                pass
            return
        if data in ("m", "r"):
            if data == "r":
                await gifter.status(fresh=True)
            self.wait.pop(uid, None)
            screen = await self.screen_main()
        elif data.startswith("t:"):
            _, key, back = data.split(":", 2)
            await self.save(**{key: not self.d.cfg.get(key)})
            screen = await self.screen_by_name(back)
        elif data == "pz":
            screen = await self.screen_prizes()
        elif data.startswith("pz:v:"):
            screen = await self.screen_prize(int(data[5:]))
        elif data.startswith("pz:add:"):
            screen = await self.screen_catalog(int(data[7:]))
        elif data.startswith("pz:new:"):
            gid = data[7:]
            g = next((x for x in await self.d.catalog() if x["id"] == gid), None)
            if not g:
                await cq.answer("Подарок не найден, обнови список", show_alert=True)
                return
            self.wait[uid] = ("chance", gid)
            await cq.message.answer(f"Приз {g['emoji']} {g['price']}★. Напиши шанс в % за одно сообщение "
                                    "(например <code>1</code> или <code>0.5</code>). /cancel — отмена.",
                                    parse_mode="HTML")
            await cq.answer()
            return
        elif data.startswith("pz:ch:"):
            i = int(data[6:])
            prizes = self.d.cfg["prizes"]
            if 0 <= i < len(prizes):
                self.wait[uid] = ("chance", prizes[i]["gift_id"])
                await cq.message.answer(f"Новый шанс для {esc(prizes[i]['label'])} в % (сейчас "
                                        f"{prizes[i]['chance']:g}%). /cancel — отмена.", parse_mode="HTML")
            await cq.answer()
            return
        elif data.startswith("pz:del:"):
            i = int(data[7:])
            prizes = list(self.d.cfg["prizes"])
            if 0 <= i < len(prizes):
                prizes.pop(i)
                await self.save(prizes=prizes)
            screen = await self.screen_prizes()
        elif data == "lim":
            screen = await self.screen_limits()
        elif data.startswith("n:"):
            key = data[2:]
            self.wait[uid] = ("num", key)
            cur = self.d.cfg.get(key)
            label = NUMS.get(key) or {"gift_text": "Текст к подарку", "post_url": "Ссылка кнопки"}.get(key, key)
            await cq.message.answer(f"<b>{esc(label)}</b> (сейчас: {esc(val(key, cur) if cur != '' else '—')})\n"
                                    f"{esc(HINTS.get(key, ''))}\n\nНапиши новое значение. /cancel — отмена.",
                                    parse_mode="HTML", disable_web_page_preview=True)
            await cq.answer()
            return
        elif data == "post":
            screen = await self.screen_post()
        elif data == "post:prev":
            await self.preview(cq.message, cq.from_user)
            await cq.answer()
            return
        elif data == "post:img":
            self.wait[uid] = ("photo",)
            await cq.message.answer("Пришли фото, видео или GIF для поста о выигрыше. /cancel — отмена.")
            await cq.answer()
            return
        elif data == "post:noimg":
            await self.d.clear_image()
            screen = await self.screen_post()
        elif data == "hist":
            screen = await self.screen_history()
        elif data == "diag":
            screen = await self.screen_diag()
        elif data == "test":
            u = cq.from_user
            try:
                res = await self.d.test_post({"id": u.id, "first_name": u.first_name, "username": u.username})
            except ApiError as e:
                await cq.answer(e.message, show_alert=True)
                return
            note = "✅ Тестовый пост отправлен в чат"
            if res.get("plain"):
                note += " (премиум-эмодзи не прошли — у владельца бота нет Premium)"
            if res.get("pin_error"):
                note += ". " + res["pin_error"]
            await cq.answer(note[:200], show_alert=True)
            return
        else:
            screen = await self.screen_main()
        await self.show(cq, screen)
        await cq.answer(note or None)

    async def preview(self, message: Message, user) -> None:
        row = {"user_id": user.id, "name": user.first_name, "username": user.username,
               "label": (self.d.cfg["prizes"] or [{"label": "🧸 15★"}])[0]["label"]}
        try:
            await self.d._send_post(message.chat.id, row)
        except Exception as e:  # noqa: BLE001
            await message.answer(f"Не получилось показать пост: {type(e).__name__}")

    # ---------- ввод значений ----------

    async def on_input(self, message: Message) -> None:
        uid = message.from_user.id
        what = self.wait.get(uid)
        if not what:
            return
        try:
            if what[0].startswith(("rf_", "tk_", "bc_", "ban_", "pc_")):
                screen = await {"rf": self.on_rf_input, "tk": self.on_tk_input, "bc": self.on_bc_input,
                                "ba": self.on_ban_input, "pc": self.on_pc_input}[what[0][:2]](message, what[0])
                if screen:
                    await message.answer(screen[0], reply_markup=screen[1], parse_mode="HTML",
                                         disable_web_page_preview=True)
                return
            if what[0] == "ga_link":
                await self.on_link(message)
                return
            if what[0] == "ga_count":
                raw = (message.text or "").strip()
                if not raw.isdigit() or not 1 <= int(raw) <= gw.MAX_TARGET:
                    raise ApiError("invalid", f"Нужно число от 1 до {gw.MAX_TARGET}")
                if uid not in self.drafts:
                    self.wait.pop(uid, None)
                    return
                self.drafts[uid]["count"] = int(raw)
                self.wait.pop(uid, None)
                text, markup = await self.screen_draft(uid)
            elif what[0] == "photo":
                m = media.from_message(message)
                if not m:
                    await message.answer("Пришли фото, видео или GIF. /cancel — отмена.")
                    return
                await self.d.set_image(m)
                self.wait.pop(uid, None)
                await message.answer(f"✅ {media.name(m).capitalize()} сохранено")
                text, markup = await self.screen_post()
            elif what[0] == "chance":
                text_in = (message.text or "").strip()
                chance = parse_chance(text_in)
                prizes = [dict(p) for p in self.d.cfg["prizes"]]
                cur = next((p for p in prizes if p["gift_id"] == what[1]), None)
                if cur is None:
                    g = next((x for x in await self.d.catalog() if x["id"] == what[1]), None)
                    if not g:
                        raise ApiError("invalid", "Подарок пропал из каталога Telegram")
                    cur = {"gift_id": g["id"], "label": f"{g['emoji']} {g['price']}★", "price": g["price"]}
                    prizes.append(cur)
                cur["chance"] = chance
                await self.save(prizes=prizes)
                self.wait.pop(uid, None)
                text, markup = await self.screen_prizes()
            else:
                key = what[1]
                raw = (message.text or "").strip()
                if key in SECONDS:
                    value = parse_seconds(raw)
                elif key in NUMS:
                    if not raw.isdigit():
                        raise ApiError("invalid", "Нужно целое число")
                    value = int(raw)
                else:
                    value = "" if raw in ("-", "—") else raw
                await self.save(**{key: value})
                self.wait.pop(uid, None)
                text, markup = await (self.screen_post() if key == "post_url" else self.screen_limits())
        except ApiError as e:
            await message.answer(f"⚠️ {e.message}\nПопробуй ещё раз или /cancel.")
            return
        await message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)

    # ---------- роутер ----------

    def router(self) -> Router:
        r = Router(name="admin")
        private = F.chat.type == "private"

        def is_owner(event) -> bool:
            u = getattr(event, "from_user", None)
            return self.owner(u.id if u else None)

        @r.message(CommandStart(), private)
        @r.message(Command("admin"), private)
        async def start(message: Message) -> None:
            if not is_owner(message):
                await message.answer("⭐ Я Звёздыч — раздаю подарки Telegram за активность в чате проекта. "
                                     "Общайся в чате — и, может быть, подарок прилетит тебе!")
                return
            self.wait.pop(message.from_user.id, None)
            text, markup = await self.screen_main()
            await message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)

        @r.message(Command("cancel"), private, is_owner)
        async def cancel(message: Message) -> None:
            self.wait.pop(message.from_user.id, None)
            self.drafts.pop(message.from_user.id, None)
            self.rdrafts.pop(message.from_user.id, None)
            self.tdrafts.pop(message.from_user.id, None)
            self.bdrafts.pop(message.from_user.id, None)
            self.pdrafts.pop(message.from_user.id, None)
            text, markup = await self.screen_main()
            await message.answer("Отменил.")
            await message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)

        # ссылка на пост - новая раздача (но не когда бот ждёт другое значение, например ссылку для кнопки)
        @r.message(private, is_owner, lambda m: gw.parse_link(m.text or "") is not None
                   and self.wait.get(m.from_user.id, ("ga_link",))[0] in ("ga_link", "ga_count"))
        async def link(message: Message) -> None:
            await self.on_link(message)

        @r.message(private, is_owner, lambda m: m.from_user.id in self.wait
                   and not (m.text or "").startswith("/"))
        async def value(message: Message) -> None:
            await self.on_input(message)

        @r.callback_query()
        async def button(cq: CallbackQuery) -> None:
            if not is_owner(cq):
                await cq.answer("Нет доступа")
                return
            try:
                await self.on_button(cq)
            except ApiError as e:
                await cq.answer(e.message[:200], show_alert=True)

        return r
