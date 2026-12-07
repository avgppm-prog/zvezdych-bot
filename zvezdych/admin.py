"""Админка Звёздыча в личке бота: кнопки для владельцев (OWNER_IDS).

/admin - главный экран: вкл/выкл, призы и шансы, лимиты, пост в чат, история, диагностика, тестовый пост.
Числа и тексты бот спрашивает сообщением; /cancel - отменить ввод.
"""
import html
import logging
import re
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import drops as dr
from . import giveaways as gw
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
    def __init__(self, drops: dr.ChatDrops, giveaways: gw.Giveaways, owner_ids):
        self.d = drops
        self.g = giveaways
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
                f"Кнопка: {btn}\nФото: {'есть' if c['post_image'] else 'нет'}\n\n"
                "Поменять текст: <code>/droppost текст</code> — {user} победитель, {gift} подарок, "
                "{prize} подарок с ценой. Премиум-эмодзи и жирный сохранятся.\n"
                "Текст кнопки: <code>/dropbutton текст</code>")
        rows = [[b(("✅ " if c[k] else "▫️ ") + label, f"t:{k}:post")] for k, label in FLAGS_POST.items()]
        rows += [[b("👁 Показать пост", "post:prev")],
                 [b("🔗 Ссылка кнопки", "n:post_url"), b("🖼 Фото", "post:img")]]
        if c["post_image"]:
            rows.append([b("🗑 Убрать фото", "post:noimg")])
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
        if data == "ga" or data.startswith("ga:"):
            screen = await self.on_ga_button(cq, data)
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
            await cq.message.answer("Пришли фото для поста о выигрыше. /cancel — отмена.")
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
                if not message.photo:
                    await message.answer("Нужна именно фотография (не файлом). /cancel — отмена.")
                    return
                await self.d.set_image(message.photo[-1].file_id)
                self.wait.pop(uid, None)
                await message.answer("✅ Фото сохранено")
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
