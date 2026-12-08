"""Розыгрыши: пост с кнопкой «Участвовать» в канале или чате -> в назначенное время (или по кнопке владельца)
случайные победители -> релеер дарит им подарки -> итоги ответом на пост.

- Участвовать можно один раз; боты не участвуют. Если заданы каналы для подписки - бот проверяет подписку при
  нажатии и ещё раз при подведении итогов (отписавшиеся выбывают).
- Победители выбираются криптостойким генератором (random.SystemRandom). Кроме победителей выбираются запасные:
  если победителю нельзя подарить подарок (не принимает подарки, релеер его не нашёл), подарок уходит следующему.
- Выдача - через общую очередь раздач (паузы между подарками, ожидание на «подождите» от Telegram,
  продолжение после перезапуска). Итоги публикуются, когда подарки выданы.
"""
import asyncio
import html
import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone

from . import drops as dr
from . import giveaways as gw
from .errors import ApiError

log = logging.getLogger(__name__)
MSK = timezone(timedelta(hours=3))
SYSRAND = random.SystemRandom()
ENDS = [3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 3 * 86400, 7 * 86400, 0]     # 0 - итоги вручную
DEFAULT_END = 4
MEMBER_OK = ("creator", "administrator", "member")
MAX_WINNERS = 500
TAGS_PREMIUM = re.compile(r"</?tg-emoji[^>]*>")


def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def when_text(ts: int | None) -> str:
    if not ts:
        return "по решению организатора"
    return datetime.fromtimestamp(int(ts), MSK).strftime("%d.%m в %H:%M") + " МСК"


def end_preset_text(sec: int) -> str:
    if not sec:
        return "вручную"
    if sec % 86400 == 0:
        return f"через {sec // 86400} д"
    return f"через {sec // 3600} ч"


def parse_when(text: str, now: float | None = None) -> int:
    """«18:00», «12.12 18:00», «12.12.2026 18:00» (МСК) или «через» интервал: «2ч», «30м», «1д» -> unix-время."""
    now = time.time() if now is None else now
    t = (text or "").strip().lower().replace("через", "").strip()
    base = datetime.fromtimestamp(now, MSK)
    m = re.fullmatch(r"(?:(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+)?(\d{1,2})[:.](\d{2})", t)
    if m:
        day, month, year, hh, mm = m.groups()
        try:
            if day:
                y = int(year) if year else base.year
                y = y + 2000 if y < 100 else y
                dt = datetime(y, int(month), int(day), int(hh), int(mm), tzinfo=MSK)
                if not year and dt.timestamp() < now - 60:
                    dt = dt.replace(year=y + 1)
            else:
                dt = base.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
                if dt.timestamp() <= now:
                    dt += timedelta(days=1)
        except ValueError:
            raise ApiError("invalid", "Нет такой даты")
        ts = int(dt.timestamp())
    else:
        m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([a-zа-я]*)", t)
        if not m:
            raise ApiError("invalid", "Не понял время. Примеры: 18:00, 12.12 18:00, 2ч, 30м, 1д")
        n, unit = float(m.group(1).replace(",", ".")), m.group(2)
        mult = 3600
        if unit.startswith(("м", "m")):
            mult = 60
        elif unit.startswith(("д", "d")):
            mult = 86400
        elif unit and not unit.startswith(("ч", "h")):
            raise ApiError("invalid", "Единицы: м, ч или д")
        ts = int(now + n * mult)
    if ts < now + 60:
        raise ApiError("invalid", "Время итогов уже прошло")
    if ts > now + 90 * 86400:
        raise ApiError("invalid", "Не дальше чем через 90 дней")
    return ts


def post_link(chat_id: int, username: str | None, message_id: int | None) -> str:
    if not message_id:
        return ""
    if username:
        return f"https://t.me/{username}/{message_id}"
    cid = str(chat_id)
    return f"https://t.me/c/{cid[4:] if cid.startswith('-100') else cid.lstrip('-')}/{message_id}"


def footer(winners: int, label: str, ends_at: int | None) -> str:
    return (f"\n\n🏆 Победителей: <b>{winners}</b>\n🎁 Приз: {esc(label)}\n"
            f"⏰ Итоги: <b>{esc(when_text(ends_at))}</b>")


def mention(u: dict) -> str:
    if u.get("username"):
        return "@" + esc(u["username"])
    return f'<a href="tg://user?id={u["user_id"]}">{esc(u.get("name") or "участник")}</a>'


class Raffles:
    def __init__(self, db, bot, giveaways: gw.Giveaways, notifier=None, rng=SYSRAND):
        self.db = db
        self.bot = bot
        self.g = giveaways
        self.notifier = notifier
        self.rng = rng
        self.dirty: set[int] = set()             # у каких постов обновить счётчик на кнопке
        self.drawing: set[int] = set()
        giveaways.hooks.append(self.on_delivered)

    # ---------- пост ----------

    def keyboard(self, r: dict, count: int | None = None):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        n = r.get("members_n", 0) if count is None else count
        rows = [[InlineKeyboardButton(text=f"{r['button']} ({n})" if n else r["button"],
                                      callback_data=f"rj:{r['id']}")]]
        for ch in json.loads(r.get("required") or "[]"):
            url = ch.get("url") or (f"https://t.me/{ch['username']}" if ch.get("username") else "")
            if url:
                rows.append([InlineKeyboardButton(text=f"📢 {ch.get('title') or ch.get('username')}", url=url)])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _send(self, chat_id, body: str, photo: str | None, markup):
        """Пост; премиум-эмодзи не прошли (у владельца бота нет Premium) - отправляем без них."""
        for text in (body, TAGS_PREMIUM.sub("", body)):
            try:
                if photo:
                    msg = await self.bot.send_photo(chat_id, photo, caption=text, parse_mode="HTML",
                                                    reply_markup=markup)
                else:
                    msg = await self.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup,
                                                      disable_web_page_preview=True)
                return msg, text
            except Exception as e:  # noqa: BLE001
                if text != body or "<tg-emoji" not in body or "Bad Request" not in str(e) and \
                        type(e).__name__ != "TelegramBadRequest":
                    raise
        raise ApiError("send", "Не получилось отправить пост")

    async def preview(self, chat_id: int, d: dict) -> None:
        body = dr.render_html(d["text"], {}) + footer(d["winners"], self.label(d), self.ends_at(d))
        fake = {"id": 0, "button": d["button"], "members_n": 0, "required": json.dumps(d["required"])}
        await self._send(chat_id, body, d.get("photo"), self.keyboard(fake))

    @staticmethod
    def label(d: dict) -> str:
        g = d["gift"]
        return f"{g['emoji']} {g['price']}★" if g else "—"

    @staticmethod
    def ends_at(d: dict) -> int | None:
        if d.get("ends_at"):
            return d["ends_at"]
        sec = ENDS[d.get("end_i", DEFAULT_END)]
        return int(time.time() + sec) if sec else None

    async def publish(self, d: dict, owner_id: int) -> dict:
        """d: text (шаблон), photo, chat{id,title,username}, button, winners, gift, end_i | ends_at, required."""
        if not d.get("chat"):
            raise ApiError("no_chat", "Выбери, где публиковать розыгрыш")
        if not d.get("gift"):
            raise ApiError("no_gift", "Выбери приз")
        if not 1 <= int(d["winners"]) <= MAX_WINNERS:
            raise ApiError("invalid", f"Победителей - от 1 до {MAX_WINNERS}")
        ends_at = self.ends_at(d)
        g = d["gift"]
        body = dr.render_html(d["text"], {}) + footer(d["winners"], self.label(d), ends_at)
        async with self.db.tx() as tx:
            cur = await tx.run(
                "INSERT INTO raffles(created_at, owner_id, chat_id, chat_title, chat_username, post_html, photo, "
                "button, winners, gift_id, label, price, ends_at, required, status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'active')",
                (int(time.time()), owner_id, d["chat"]["id"], d["chat"].get("title"), d["chat"].get("username"), body,
                 d.get("photo"), d["button"], int(d["winners"]), str(g["id"]), self.label(d), int(g["price"]), ends_at,
                 json.dumps(d["required"], ensure_ascii=False)))
            rid = cur.lastrowid
        r = await self.get(rid)
        try:
            msg, sent_body = await self._send(d["chat"]["id"], body, d.get("photo"), self.keyboard(r))
        except Exception as e:  # noqa: BLE001
            await self.db.run("DELETE FROM raffles WHERE id = ?", (rid,))
            if isinstance(e, ApiError):
                raise
            raise ApiError("send", f"Не получилось опубликовать: {e}")
        await self.db.run("UPDATE raffles SET message_id = ?, post_html = ? WHERE id = ?",
                          (msg.message_id, sent_body, rid))
        log.info("raffle #%s published in %s", rid, d["chat"]["id"])
        return await self.get(rid)

    async def get(self, rid: int) -> dict | None:
        return await self.db.one("SELECT * FROM raffles WHERE id = ?", (rid,))

    async def recent(self, n: int = 6) -> list[dict]:
        return await self.db.all("SELECT * FROM raffles ORDER BY (status = 'active') DESC, id DESC LIMIT ?", (n,))

    async def _edit_post(self, r: dict, extra: str = "", markup=None) -> None:
        if not r.get("message_id"):
            return
        try:
            if r.get("photo"):
                await self.bot.edit_message_caption(chat_id=r["chat_id"], message_id=r["message_id"],
                                                    caption=r["post_html"] + extra, parse_mode="HTML",
                                                    reply_markup=markup)
            else:
                await self.bot.edit_message_text(r["post_html"] + extra, chat_id=r["chat_id"],
                                                 message_id=r["message_id"], parse_mode="HTML",
                                                 reply_markup=markup, disable_web_page_preview=True)
        except Exception as e:  # noqa: BLE001 - пост удалили или текст не изменился
            log.info("raffle #%s edit: %s", r["id"], type(e).__name__)

    # ---------- участие ----------

    async def subscribed(self, r: dict, user_id: int) -> list[dict]:
        """Каналы, на которые человек НЕ подписан (пусто - всё в порядке)."""
        missing = []
        for ch in json.loads(r.get("required") or "[]"):
            try:
                m = await self.bot.get_chat_member(ch["id"], user_id)
                status = getattr(m.status, "value", m.status)
                ok = status in MEMBER_OK or (status == "restricted" and getattr(m, "is_member", False))
            except Exception as e:  # noqa: BLE001 - бот не админ в канале: не наказываем участника
                log.info("raffle subscription check %s: %s", ch.get("id"), type(e).__name__)
                ok = True
            if not ok:
                missing.append(ch)
        return missing

    async def join(self, rid: int, user) -> str:
        """Нажали «Участвовать». Возвращает текст всплывающего ответа."""
        r = await self.get(rid)
        if not r or r["status"] != "active":
            return "Этот розыгрыш уже завершён"
        if getattr(user, "is_bot", False):
            return "Боты не участвуют"
        if await self.db.one("SELECT 1 FROM raffle_members WHERE raffle_id = ? AND user_id = ?", (rid, user.id)):
            return "✅ Ты уже участвуешь. Удачи!"
        missing = await self.subscribed(r, user.id)
        if missing:
            names = ", ".join(("@" + c["username"]) if c.get("username") else (c.get("title") or "канал")
                              for c in missing)
            return f"Чтобы участвовать, подпишись: {names} — и нажми ещё раз"
        name = " ".join(x for x in [user.first_name, getattr(user, "last_name", None)] if x) or None
        cur = await self.db.run("INSERT OR IGNORE INTO raffle_members(raffle_id, user_id, username, name, joined_at) "
                                "VALUES (?, ?, ?, ?, ?)", (rid, user.id, user.username, name, int(time.time())))
        if getattr(cur, "rowcount", 1):
            await self.db.run("UPDATE raffles SET members_n = members_n + 1 WHERE id = ?", (rid,))
            self.dirty.add(rid)
        return "🎉 Ты участвуешь! Итоги — " + when_text(r["ends_at"])

    async def flush_counts(self) -> None:
        for rid in list(self.dirty):
            self.dirty.discard(rid)
            r = await self.get(rid)
            if r and r["status"] == "active" and r["message_id"]:
                try:
                    await self.bot.edit_message_reply_markup(chat_id=r["chat_id"], message_id=r["message_id"],
                                                             reply_markup=self.keyboard(r))
                except Exception as e:  # noqa: BLE001
                    log.info("raffle #%s count: %s", rid, type(e).__name__)

    # ---------- итоги ----------

    async def draw(self, rid: int) -> dict:
        """Выбрать победителей и запустить выдачу подарков."""
        if rid in self.drawing:
            raise ApiError("busy", "Итоги уже подводятся")
        r = await self.get(rid)
        if not r or r["status"] != "active":
            raise ApiError("not_active", "Розыгрыш уже не идёт")
        self.drawing.add(rid)
        try:
            await self.db.run("UPDATE raffles SET status = 'delivering' WHERE id = ?", (rid,))
            members = await self.db.all("SELECT * FROM raffle_members WHERE raffle_id = ? ORDER BY joined_at, user_id",
                                        (rid,))
            self.rng.shuffle(members)
            need = r["winners"] + max(5, r["winners"])            # победители + запасные
            picked = []
            for m in members:
                if len(picked) >= need:
                    break
                if r["required"] and r["required"] != "[]" and await self.subscribed(r, m["user_id"]):
                    continue                                       # отписался до итогов
                picked.append({"user_id": m["user_id"], "username": m["username"], "name": m["name"], "msg_id": None})
            await self._edit_post(r, f"\n\n✅ <b>Розыгрыш завершён.</b> Участников: {len(members)}. "
                                     "Подарки отправляются победителям — итоги ниже.")
            if not picked:
                await self._close(r, "done")
                await self._reply(r, "😔 Розыгрыш завершён, но участников не было.")
                await self._dm(r, f"Розыгрыш #{rid}: участников не было, призы не выданы.")
                return r
            await self.g.create({"link": post_link(r["chat_id"], r["chat_username"], r["message_id"]) or "-",
                                 "key": f"raffle/{rid}", "title": r["chat_title"], "chat_id": r["chat_id"],
                                 "users": picked, "count": r["winners"], "mode": "first",
                                 "gift": {"id": r["gift_id"], "emoji": r["label"].split(" ")[0], "price": r["price"]},
                                 "delay": gw.DELAYS[0]}, r["owner_id"])
            log.info("raffle #%s: %d members, %d picked", rid, len(members), len(picked))
            return await self.get(rid)
        finally:
            self.drawing.discard(rid)

    async def redeliver(self, rid: int) -> None:
        """Выдача прервалась (кончились звёзды) - довыдать оставшимся из тех же запасных."""
        r = await self.get(rid)
        if not r or r["status"] != "delivering":
            raise ApiError("not_delivering", "Довыдавать нечего")
        if await self.db.one("SELECT 1 FROM giveaways WHERE post_key = ? AND status = 'running'", (f"raffle/{rid}",)):
            raise ApiError("busy", "Выдача по этому розыгрышу ещё идёт")
        got = await self.g.received(f"raffle/{rid}")
        left = r["winners"] - len(got)
        if left <= 0:
            await self.on_finished(rid)
            return
        rows = await self.db.all(
            "SELECT u.user_id, u.username, u.name, MIN(u.pos) pos FROM giveaway_users u JOIN giveaways g "
            "ON g.id = u.giveaway_id WHERE g.post_key = ? AND u.status = 'wait' GROUP BY u.user_id ORDER BY pos",
            (f"raffle/{rid}",))
        users = [{"user_id": x["user_id"], "username": x["username"], "name": x["name"], "msg_id": None} for x in rows
                 if x["user_id"] not in got]
        if not users:
            raise ApiError("empty", "Запасные участники закончились")
        await self.g.create({"link": post_link(r["chat_id"], r["chat_username"], r["message_id"]) or "-",
                             "key": f"raffle/{rid}", "title": r["chat_title"], "chat_id": r["chat_id"], "users": users,
                             "count": left, "mode": "first",
                             "gift": {"id": r["gift_id"], "emoji": r["label"].split(" ")[0], "price": r["price"]},
                             "delay": gw.DELAYS[0]}, r["owner_id"])

    @staticmethod
    def _raffle_of(g: dict | None) -> int | None:
        key = (g or {}).get("post_key") or ""
        return int(key[7:]) if key.startswith("raffle/") and key[7:].isdigit() else None

    async def on_delivered(self, gid: int) -> None:
        """Раздача закончилась: если это выдача розыгрыша и она не сорвалась - публикуем итоги."""
        g = await self.db.one("SELECT * FROM giveaways WHERE id = ?", (gid,))
        rid = self._raffle_of(g)
        if rid is None:
            return
        if g["status"] == "failed":
            return          # владельцу пришёл отчёт; после пополнения - «Довыдать» в админке
        await self.on_finished(rid)

    async def on_finished(self, rid: int) -> None:
        r = await self.get(rid)
        if not r or r["status"] != "delivering":
            return
        winners = await self.db.all(
            "SELECT u.user_id, u.username, u.name, MIN(u.pos) pos FROM giveaway_users u JOIN giveaways g "
            "ON g.id = u.giveaway_id WHERE g.post_key = ? AND u.status IN ('sent', 'unclear') GROUP BY u.user_id "
            "ORDER BY MIN(g.id), pos", (f"raffle/{rid}",))
        if winners:
            lines = ["🏆 <b>Итоги розыгрыша!</b>", "", "Победители:"]
            lines += [f"{i}. {mention(w)} — {esc(r['label'])}" for i, w in enumerate(winners, 1)]
            lines += ["", "🎁 Подарки уже отправлены. Поздравляем!"]
        else:
            lines = ["😔 Розыгрыш завершён, но подарки выдать не удалось — организатор разберётся."]
        await self._reply(r, "\n".join(lines))
        await self._close(r, "done")

    async def cancel(self, rid: int) -> None:
        r = await self.get(rid)
        if not r or r["status"] != "active":
            raise ApiError("not_active", "Розыгрыш уже не идёт")
        await self._close(r, "cancelled")
        await self._edit_post(r, "\n\n❌ <b>Розыгрыш отменён организатором.</b>")

    async def _close(self, r: dict, status: str) -> None:
        await self.db.run("UPDATE raffles SET status = ?, finished_at = ? WHERE id = ?",
                          (status, int(time.time()), r["id"]))

    async def _reply(self, r: dict, text: str) -> None:
        from aiogram.types import ReplyParameters

        kw = {"reply_parameters": ReplyParameters(message_id=r["message_id"], allow_sending_without_reply=True)} \
            if r.get("message_id") else {}
        try:
            await self.bot.send_message(r["chat_id"], text, parse_mode="HTML", disable_web_page_preview=True, **kw)
        except Exception as e:  # noqa: BLE001
            log.warning("raffle #%s result post: %s", r["id"], e)
            await self._dm(r, f"Не получилось опубликовать итоги розыгрыша #{r['id']} в чат: {esc(e)}\n\n{text}")

    async def _dm(self, r: dict, text: str) -> None:
        if self.notifier and r.get("owner_id"):
            try:
                await self.notifier.dm(r["owner_id"], text)
            except Exception:  # noqa: BLE001
                pass

    # ---------- фон ----------

    async def tick(self) -> None:
        await self.flush_counts()
        due = await self.db.all("SELECT id FROM raffles WHERE status = 'active' AND ends_at IS NOT NULL AND ends_at <= ?",
                                (int(time.time()),))
        for row in due:
            try:
                await self.draw(row["id"])
            except Exception:  # noqa: BLE001
                log.exception("raffle #%s draw", row["id"])

    async def run(self) -> None:
        # после перезапуска: итоги подведены, выдача закончилась, а итоги не опубликованы
        for r in await self.db.all("SELECT id FROM raffles WHERE status = 'delivering'"):
            keys = await self.db.all("SELECT status FROM giveaways WHERE post_key = ?", (f"raffle/{r['id']}",))
            if keys and all(k["status"] in ("done", "stopped") for k in keys):
                await self.on_finished(r["id"])
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("raffles tick")
            await asyncio.sleep(15)

    def router(self):
        from aiogram import F, Router
        from aiogram.types import CallbackQuery

        r = Router(name="raffles")

        @r.callback_query(F.data.startswith("rj:"))
        async def join(cq: CallbackQuery) -> None:
            try:
                text = await self.join(int(cq.data[3:]), cq.from_user)
            except Exception:  # noqa: BLE001
                log.exception("raffle join")
                text = "Что-то пошло не так, попробуй ещё раз"
            await cq.answer(text, show_alert=True)

        return r
