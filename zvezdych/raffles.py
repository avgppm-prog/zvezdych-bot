"""Розыгрыши: пост с кнопкой «Участвовать (N)» в канале или чате -> в назначенное время (или по кнопке владельца)
случайные победители -> релеер дарит им подарки или передаёт НФТ -> итоги дописываются внизу того же поста,
кнопка со счётчиком остаётся, в последней строке - ссылка «Проверить результаты».

- Участвовать можно один раз; боты не участвуют. Если заданы каналы для подписки - бот проверяет подписку при
  нажатии и ещё раз при подведении итогов (отписавшиеся выбывают).
- В посте - только текст и медиа владельца и одна кнопка «Участвовать (N)».
- Честная жеребьёвка, которую можно проверить: при публикации бот загадывает секретный ключ и запоминает
  его хэш sha256. На итогах ключ раскрывается; участники нумеруются по порядку вступления, хэш списка L, на шаге k
  выбирается позиция int(sha256("ключ:L:k")) mod (сколько осталось). Ключ, список и ход жеребьёвки - на странице
  проверки (telegra.ph), пересчитать может кто угодно. Кроме победителей выбираются запасные: если победителю нельзя
  выдать приз (не принимает подарки, релеер его не нашёл), приз уходит следующему по жеребьёвке.
- Выдача - через общую очередь раздач (паузы между подарками, ожидание на «подождите» от Telegram,
  продолжение после перезапуска). Итоги публикуются, когда подарки выданы.
"""
import asyncio
import hashlib
import html
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from . import botcheck
from . import drops as dr
from . import giveaways as gw
from . import media
from .errors import ApiError

log = logging.getLogger(__name__)
MSK = timezone(timedelta(hours=3))
ENDS = [3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 3 * 86400, 7 * 86400, 0]     # 0 - итоги вручную
DEFAULT_END = 4
MEMBER_OK = ("creator", "administrator", "member")
MAX_WINNERS = 500
MAX_NFT = 30
TAGS_PREMIUM = re.compile(r"</?tg-emoji[^>]*>")
TAGS = re.compile(r"<[^>]+>")
PLACES = {1: "🥇", 2: "🥈", 3: "🥉"}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def list_hash(ids: list[int]) -> str:
    return sha("\n".join(str(i) for i in ids))


def pick_index(seed: str, lhash: str, k: int, left: int) -> int:
    """Шаг жеребьёвки: позиция в списке оставшихся участников."""
    return int(sha(f"{seed}:{lhash}:{k}"), 16) % left


def place(i: int) -> str:
    return PLACES.get(i, f"{i}.")


def tg_len(html_text: str) -> int:
    """Длина текста так, как её считает Telegram (без тегов)."""
    return len(html.unescape(TAGS.sub("", html_text)))


def nft_link(item: dict) -> str:
    return f'<a href="https://t.me/nft/{esc(item["slug"])}">{esc(item["title"])}</a>'


def custom_items(r: dict) -> list[str]:
    items = r.get("items")
    return items if isinstance(items, list) else json.loads(items or "[]")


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


def mention(u: dict) -> str:
    if u.get("username"):
        return "@" + esc(u["username"])
    return f'<a href="tg://user?id={u["user_id"]}">{esc(u.get("name") or "участник")}</a>'


class Raffles:
    def __init__(self, db, bot, giveaways: gw.Giveaways, notifier=None, telegraph=None):
        self.db = db
        self.telegraph = telegraph               # страница проверки результатов (checkpage.Telegraph)
        self.bot = bot
        self.g = giveaways
        self.notifier = notifier
        self.dirty: set[int] = set()             # у каких постов обновить счётчик на кнопке
        self.username: str | None = None         # @username бота: кнопка ведёт в бота через /start rf<id>
        self.after_join = None                   # async f(message, user) - что показать после участия (меню заданий)
        self.bot_api = None                      # подмена Bot API ботов-партнёров в тестах
        self.is_banned = lambda uid: False       # забаненные не участвуют и выбывают на итогах
        self.seen: dict[tuple[int, int], float] = {}   # (розыгрыш, человек) -> когда показали условия
        self.drawing: set[int] = set()
        giveaways.hooks.append(self.on_delivered)

    # ---------- пост ----------

    def keyboard(self, r: dict):
        """Одна кнопка - участие со счётчиком (остаётся и после итогов). Ведёт в бота: /start rf<id> - человек
        запускает бота и участвует уже в личке."""
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        text = f"{r['button']} ({r.get('members_n') or 0})"
        if self.username:
            btn = InlineKeyboardButton(text=text, url=f"https://t.me/{self.username}?start=rf{r['id']}")
        else:
            btn = InlineKeyboardButton(text=text, callback_data=f"rj:{r['id']}")
        return InlineKeyboardMarkup(inline_keyboard=[[btn]])

    async def _send(self, chat_id, body: str, photo: str | None, markup):
        """Пост; премиум-эмодзи не прошли (у владельца бота нет Premium) - отправляем без них."""
        for text in (body, TAGS_PREMIUM.sub("", body)):
            try:
                if photo:           # фото, видео или GIF
                    msg = await media.send(self.bot, chat_id, photo, text, parse_mode="HTML", reply_markup=markup)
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
        body = dr.render_html(d["text"], {})          # в посте - только то, что прислал владелец
        fake = {"id": 0, "button": d["button"], "members_n": 0, "required": json.dumps(d["required"])}
        await self._send(chat_id, body, d.get("photo"), self.keyboard(fake))

    @staticmethod
    def label(d: dict) -> str:
        if d.get("prize_kind") == "nft":
            return "💎 НФТ"
        if d.get("prize_kind") == "custom":
            items = d.get("items") or []
            return (items[0] if len(items) == 1 else "✍️ свой приз")[:100]
        g = d["gift"]
        return f"{g['emoji']} {g['price']}★" if g else "—"

    def _prize_row(self, d: dict) -> dict:
        per_place = d.get("prize_kind") == "nft" or (d.get("prize_kind") == "custom" and len(d.get("items") or []) > 1)
        return {"winners": len(d.get("items") or []) if per_place else int(d["winners"]),
                "prize_kind": d.get("prize_kind"),
                "items": d.get("items") or [], "label": self.label(d)}

    async def reserved(self) -> set[str]:
        """НФТ, уже обещанные в идущих розыгрышах (и ещё не переданные) - их нельзя ставить второй раз."""
        out = set()
        for r in await self.db.all("SELECT id, items FROM raffles WHERE prize_kind = 'nft' "
                                   "AND status IN ('active', 'delivering')"):
            sent = await self._delivered_items(r["id"])
            out |= {it["slug"] for it in json.loads(r["items"] or "[]") if it["slug"] not in sent}
        return out

    async def _delivered_items(self, rid: int) -> set[str]:
        rows = await self.db.all("SELECT u.item FROM giveaway_users u JOIN giveaways g ON g.id = u.giveaway_id "
                                 "WHERE g.post_key = ? AND u.status IN ('sent', 'unclear') AND u.item IS NOT NULL",
                                 (f"raffle/{rid}",))
        return {r["item"] for r in rows}

    @staticmethod
    def ends_at(d: dict) -> int | None:
        if d.get("ends_at"):
            return d["ends_at"]
        sec = ENDS[d.get("end_i", DEFAULT_END)]
        return int(time.time() + sec) if sec else None

    async def publish(self, d: dict, owner_id: int) -> dict:
        """d: text (шаблон), photo, chat{id,title,username}, button, winners, gift | prize_kind=nft + items,
        end_i | ends_at, required."""
        if not d.get("chat"):
            raise ApiError("no_chat", "Выбери, где публиковать розыгрыш")
        nft = d.get("prize_kind") == "nft"
        if nft:
            items = d.get("items") or []
            if not items:
                raise ApiError("no_gift", "Выбери НФТ для призов")
            busy = await self.reserved() & {it["slug"] for it in items}
            if busy:
                raise ApiError("busy", "Часть НФТ уже стоит призом в другом розыгрыше")
        elif d.get("prize_kind") == "custom":
            if not [t for t in d.get("items") or [] if t.strip()]:
                raise ApiError("no_gift", "Напиши свой приз")
        elif not d.get("gift"):
            raise ApiError("no_gift", "Выбери приз")
        row = self._prize_row(d)
        if not 1 <= row["winners"] <= MAX_WINNERS:
            raise ApiError("invalid", f"Победителей - от 1 до {MAX_WINNERS}")
        ends_at = self.ends_at(d)
        seed = secrets.token_hex(32)
        commit = sha(seed)
        g = d.get("gift") if d.get("prize_kind", "gift") == "gift" else {"id": d["prize_kind"], "price": 0}
        body = dr.render_html(d["text"], {})          # в посте - только то, что прислал владелец
        async with self.db.tx() as tx:
            cur = await tx.run(
                "INSERT INTO raffles(created_at, owner_id, chat_id, chat_title, chat_username, post_html, photo, "
                "button, winners, gift_id, label, price, ends_at, required, status, prize_kind, items, seed, "
                "commit_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'active', ?,?,?,?)",
                (int(time.time()), owner_id, d["chat"]["id"], d["chat"].get("title"), d["chat"].get("username"), body,
                 d.get("photo"), d["button"], row["winners"], str(g["id"]), self.label(d), int(g["price"]), ends_at,
                 json.dumps(d["required"], ensure_ascii=False), d.get("prize_kind") or "gift",
                 json.dumps(d["items"], ensure_ascii=False) if d.get("prize_kind") in ("nft", "custom") else None,
                 seed, commit))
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

    async def _edit_post(self, r: dict, extra: str = "") -> bool:
        """Пост остаётся как был, внизу - extra; кнопка со счётчиком остаётся."""
        if not r.get("message_id"):
            return False
        markup = self.keyboard(r)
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
            return "not modified" in str(e)
        return True

    # ---------- участие ----------

    async def subscribed(self, r: dict, user_id: int) -> list[dict]:
        """Условия, которые человек НЕ выполнил (пусто - всё в порядке): каналы - подписка; боты - запуск
        (с токеном бота - настоящая проверка, без токена - засчитано по «Я выполнил»)."""
        missing = []
        for ch in json.loads(r.get("required") or "[]"):
            if ch.get("kind") == "bot":
                if ch.get("token"):
                    ok = await botcheck.started_bot(ch["token"], user_id, self.bot_api) is not False
                else:
                    ok = bool(await self.db.one("SELECT 1 FROM gate_done WHERE user_id = ? AND item = ?",
                                                (user_id, f"rf{r['id']}:{ch['key']}")))
                if not ok:
                    missing.append(ch)
                continue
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
        if self.is_banned(user.id):
            return "⛔ Ты не можешь участвовать в розыгрышах"
        if await self.db.one("SELECT 1 FROM raffle_members WHERE raffle_id = ? AND user_id = ?", (rid, user.id)):
            return "✅ Ты уже участвуешь. Удачи!"
        missing = await self.subscribed(r, user.id)
        if missing:
            names = ", ".join(("@" + c["username"]) if c.get("username") else (c.get("title") or "канал")
                              for c in missing)
            return f"Чтобы участвовать, подпишись или запусти: {names} — и нажми кнопку под постом ещё раз"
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

    def _deliver_args(self, r: dict, users: list[dict], count: int, items: list | None) -> dict:
        return {"link": post_link(r["chat_id"], r["chat_username"], r["message_id"]) or "-",
                "key": f"raffle/{r['id']}", "title": r["chat_title"], "chat_id": r["chat_id"], "users": users,
                "count": count, "mode": "first", "label": r["label"], "items": items,
                "gift": {"id": r["gift_id"], "emoji": r["label"].split(" ")[0], "price": r["price"]},
                "delay": gw.DELAYS[0]}

    async def draw(self, rid: int) -> dict:
        """Жеребьёвка (проверяемая) и запуск выдачи призов."""
        if rid in self.drawing:
            raise ApiError("busy", "Итоги уже подводятся")
        r = await self.get(rid)
        if not r or r["status"] != "active":
            raise ApiError("not_active", "Розыгрыш уже не идёт")
        self.drawing.add(rid)
        try:
            if not r["seed"]:           # розыгрыш из старой версии без хэша в посте
                await self.db.run("UPDATE raffles SET seed = ? WHERE id = ?", (secrets.token_hex(32), rid))
                r = await self.get(rid)
            await self.db.run("UPDATE raffles SET status = 'delivering' WHERE id = ?", (rid,))
            members = await self.db.all("SELECT * FROM raffle_members WHERE raffle_id = ? ORDER BY joined_at, user_id",
                                        (rid,))
            ids = [m["user_id"] for m in members]
            lh = list_hash(ids)
            custom = r["prize_kind"] == "custom"
            need = r["winners"] if custom else r["winners"] + max(5, r["winners"])   # победители + запасные
            has_subs = bool(json.loads(r["required"] or "[]"))
            left = list(range(len(members)))
            picks, picked, k = [], [], 0
            while left and len(picked) < need:
                i = left.pop(pick_index(r["seed"], lh, k, len(left)))
                m = members[i]
                banned = self.is_banned(m["user_id"])
                ok = not banned and not (has_subs and await self.subscribed(r, m["user_id"]))
                picks.append({"k": k, "n": i + 1, "user_id": m["user_id"], "ok": ok,
                              **({"why": "ban"} if banned else {})})
                if ok:
                    picked.append({"user_id": m["user_id"], "username": m["username"], "name": m["name"],
                                   "msg_id": None})
                k += 1
            log_json = json.dumps({"list_hash": lh, "picks": picks, "winners": picked if custom else None},
                                  ensure_ascii=False)
            await self.db.run("UPDATE raffles SET draw_log = ?, members_n = ? WHERE id = ?",
                              (log_json, len(members), rid))
            r = await self.get(rid)
            await self._edit_post(r, "\n\n⏳ <b>Подводим итоги…</b>")
            if not picked or custom:            # свой приз выдаёт организатор - итоги сразу
                await self.on_finished(rid, force=True)
                return await self.get(rid)
            items = json.loads(r["items"] or "null") if r["prize_kind"] == "nft" else None
            await self.g.create(self._deliver_args(r, picked, r["winners"], items), r["owner_id"])
            log.info("raffle #%s: %d members, %d picked", rid, len(members), len(picked))
            return await self.get(rid)
        finally:
            self.drawing.discard(rid)

    async def redeliver(self, rid: int) -> None:
        """Выдача прервалась (кончились звёзды, НФТ не передался) - довыдать оставшиеся призы по жеребьёвке."""
        r = await self.get(rid)
        if not r or r["status"] != "delivering":
            raise ApiError("not_delivering", "Довыдавать нечего")
        if await self.db.one("SELECT 1 FROM giveaways WHERE post_key = ? AND status = 'running'", (f"raffle/{rid}",)):
            raise ApiError("busy", "Выдача по этому розыгрышу ещё идёт")
        got = await self.g.received(f"raffle/{rid}")
        items = None
        if r["prize_kind"] == "nft":
            done = await self._delivered_items(rid)
            items = [it for it in json.loads(r["items"] or "[]") if it["slug"] not in done]
            left = len(items)
        else:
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
        await self.g.create(self._deliver_args(r, users, left, items), r["owner_id"])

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
            return          # владельцу пришёл отчёт; после исправления - «Довыдать» в админке
        await self.on_finished(rid)

    async def results(self, rid: int) -> list[dict]:
        """Кто получил приз, по порядку выдачи: user_id, username, name, item (slug НФТ), status."""
        r = await self.get(rid)
        if r and r["prize_kind"] == "custom":
            return json.loads(r["draw_log"] or "{}").get("winners") or []
        return await self.db.all(
            "SELECT u.user_id, u.username, u.name, u.item, u.status, MIN(u.pos) pos FROM giveaway_users u "
            "JOIN giveaways g ON g.id = u.giveaway_id WHERE g.post_key = ? AND u.status IN ('sent', 'unclear') "
            "GROUP BY u.user_id ORDER BY MIN(COALESCE(u.sent_at, 9e18)), MIN(g.id), pos", (f"raffle/{rid}",))

    def _results_block(self, r: dict, winners: list[dict], limit: int) -> str:
        """Итоги внизу поста; не влезают целиком - сколько влезет и «остальные - по ссылке»."""
        items = {it["slug"]: it for it in json.loads(r["items"] or "[]")} if r["prize_kind"] == "nft" else {}
        custom = custom_items(r) if r["prize_kind"] == "custom" else []
        head = f"\n\n🏁 <b>Итоги</b> · участников: {r['members_n']}"
        if not winners:
            return head + "\nПобедителей нет — участников не было." if not r["members_n"] else \
                head + "\nПризы выдать не удалось — организатор разберётся."
        lines = []
        for i, w in enumerate(winners, 1):
            if custom:
                prize = esc(custom[i - 1] if len(custom) > 1 else custom[0])
            else:
                prize = nft_link(items[w["item"]]) if w.get("item") in items else esc(r["label"])
            lines.append(f"{place(i)} {mention(w)} — {prize}")
        tail = "\n🎁 Организатор свяжется с победителями. Поздравляем!" if custom else \
            "\n🎁 Призы отправлены. Поздравляем!"
        check = f'\n\n<i><a href="{esc(r["check_url"])}">Проверить результаты</a></i>' if r.get("check_url") else ""
        base = tg_len(r["post_html"])
        for n in range(len(lines), -1, -1):
            more = f"\n…и ещё {len(lines) - n} — все победители по ссылке ниже" if n < len(lines) else ""
            block = head + "\n" + "\n".join(lines[:n]) + more + tail + check
            if base + tg_len(block) <= limit:
                return block
        return ""

    async def on_finished(self, rid: int, force: bool = False) -> None:
        r = await self.get(rid)
        if not r or r["status"] != "delivering":
            return
        winners = await self.results(rid)
        try:
            url = await self.check_page(r, winners)
            await self.db.run("UPDATE raffles SET check_url = ? WHERE id = ?", (url, rid))
        except Exception as e:  # noqa: BLE001 - без страницы проверки итоги всё равно публикуем
            log.warning("raffle #%s check page: %s", rid, e)
        await self._close(r, "done")
        r = await self.get(rid)
        block = self._results_block(r, winners, 1024 if r.get("photo") else 4096)
        if not block or not await self._edit_post(r, block):
            # пост удалён или итоги не влезают - отдельным сообщением ответом на пост
            await self._reply(r, self._results_block({**r, "post_html": ""}, winners, 4096).strip())
        msg = f"🏁 Итоги розыгрыша #{rid} опубликованы. Победителей: {len(winners)}."
        if r["prize_kind"] == "custom" and winners:
            custom = custom_items(r)
            msg += "\n\n✍️ Приз выдаёшь сам — напиши победителям:\n" + "\n".join(
                f"{place(i)} {mention(w)} (id <code>{w['user_id']}</code>) — "
                f"{esc(custom[i - 1] if len(custom) > 1 else custom[0])}" for i, w in enumerate(winners, 1))
        if r.get("check_url"):
            msg += f"\nПроверка: {r['check_url']}"
        await self._dm(r, msg)

    async def check_page(self, r: dict, winners: list[dict]) -> str:
        """Страница проверки: ключ, хэши, правило, ход жеребьёвки, кто получил, все участники."""
        from . import checkpage as cp

        if self.telegraph is None:
            raise RuntimeError("telegraph off")
        members = await self.db.all("SELECT * FROM raffle_members WHERE raffle_id = ? ORDER BY joined_at, user_id",
                                    (r["id"],))
        log_ = json.loads(r["draw_log"] or "{}")
        num = {m["user_id"]: i for i, m in enumerate(members, 1)}

        def who(u: dict) -> str:
            return " ".join(x for x in [u.get("name") or "", ("@" + u["username"]) if u.get("username") else ""] if x)

        items = {it["slug"]: it for it in json.loads(r["items"] or "[]")} if r["prize_kind"] == "nft" else {}
        got = {w["user_id"]: w for w in winners}
        status = {u["user_id"]: u for u in await self.db.all(
            "SELECT u.user_id, u.status, u.error FROM giveaway_users u JOIN giveaways g ON g.id = u.giveaway_id "
            "WHERE g.post_key = ? ORDER BY g.id", (f"raffle/{r['id']}",))}
        steps = []
        for st in log_.get("picks", []):
            uid = st["user_id"]
            if not st["ok"]:
                res = "заблокирован организатором — выбыл" if st.get("why") == "ban" else \
                    "не выполнил условия участия — выбыл"
            elif uid in got:
                res = "🏆 победитель" if r["prize_kind"] == "custom" else "🏆 получил приз"
            elif uid in status and status[uid]["status"] == "failed":
                res = "пропущен: " + (status[uid]["error"] or "приз не выдался")
            else:
                res = "запасной"
            steps.append(f"шаг {st['k']}: №{st['n']} (id {uid}) — {res}")
        link = post_link(r["chat_id"], r["chat_username"], r["message_id"])
        custom = custom_items(r) if r["prize_kind"] == "custom" else []

        def prize_of(i: int, w: dict) -> str:
            if custom:
                return custom[i - 1] if len(custom) > 1 else custom[0]
            return items[w["item"]]["title"] if w.get("item") in items else r["label"]
        prize_lines = [f"{place(i)} {who(w)} (id {w['user_id']}, №{num.get(w['user_id'], '?')}) — {prize_of(i, w)}"
                       for i, w in enumerate(winners, 1)]
        head = [
            cp.p("Розыгрыш в ", cp.a(r["chat_title"] or "Telegram", link) if link else (r["chat_title"] or ""),
                 f". Итоги: {when_text(r['finished_at'] or int(time.time()))}. Участников: {len(members)}, "
                 f"призовых мест: {r['winners']}."),
            cp.h("Победители"), cp.lines(prize_lines),
            cp.h("Как проверить"),
            cp.p("1. Ключ жеребьёвки бот загадал в момент публикации розыгрыша и тогда же записал его хэш. "
                 "Проверьте, что sha256 от ключа совпадает с хэшем."),
            cp.p("Хэш ключа: ", {"tag": "code", "children": [r["commit_hash"] or ""]}),
            cp.p("Ключ: ", {"tag": "code", "children": [r["seed"] or ""]}),
            cp.p("2. Участники пронумерованы по порядку вступления (список внизу). L = sha256 от их id, "
                 "записанных через перевод строки: ", {"tag": "code", "children": [log_.get("list_hash", "")]}),
            cp.p("3. На шаге k (с 0) из оставшихся выбирается позиция int(sha256(\"ключ:L:k\"), 16) mod "
                 "(сколько осталось), участник убирается из списка. Первые подходящие — победители, дальше — "
                 "запасные на случай, если приз выдать нельзя."),
            cp.pre("import hashlib\nh = lambda s: hashlib.sha256(s.encode()).hexdigest()\n"
                   "ids = [...]  # id участников по порядку\nKEY = '...'\nL = h('\\n'.join(map(str, ids)))\n"
                   "left = list(range(len(ids)))\nfor k in range(STEPS):\n"
                   "    i = left.pop(int(h(f'{KEY}:{L}:{k}'), 16) % len(left))\n    print(k, i + 1, ids[i])"),
            cp.h("Ход жеребьёвки"), cp.lines(steps),
        ]
        member_lines = [f"{i}. {who(m) or 'участник'} — id {m['user_id']}" for i, m in enumerate(members, 1)]
        return await self.telegraph.publish(f"Итоги розыгрыша #{r['id']} — Звёздыч", head, member_lines)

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

    async def confirm(self, rid: int, uid: int, now: float | None = None) -> None:
        """«Я выполнил»: боты без проверки засчитываем, если условия показали хотя бы 8 секунд назад."""
        now = time.time() if now is None else now
        seen = self.seen.get((rid, uid))
        r = await self.get(rid)
        if not r or seen is None or now - seen < 8:
            return
        for ch in json.loads(r.get("required") or "[]"):
            if ch.get("kind") == "bot" and not ch.get("token"):
                await self.db.run("INSERT OR IGNORE INTO gate_done(user_id, item, at) VALUES (?, ?, ?)",
                                  (uid, f"rf{rid}:{ch['key']}", int(now)))

    def conditions(self, rid: int, uid: int, missing: list[dict], now: float | None = None):
        """Что сделать, чтобы участвовать: кнопки каналов/ботов и «Я выполнил»."""
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        self.seen.setdefault((rid, uid), time.time() if now is None else now)
        lines = []
        rows = []
        for c in missing:
            bot = c.get("kind") == "bot"
            title = c.get("title") or ("@" + c["username"] if c.get("username") else "канал")
            lines.append(("🤖 Запусти бота " if bot else "📢 Подпишись на ") + esc(title))
            url = c.get("url") or (f"https://t.me/{c['username']}" if c.get("username") else "")
            if url:
                rows.append([InlineKeyboardButton(text=("🤖 " if bot else "📢 ") + title, url=url)])
        rows.append([InlineKeyboardButton(text="✅ Я выполнил", callback_data=f"rc:{rid}")])
        text = "🎲 <b>Чтобы участвовать в розыгрыше:</b>\n\n" + "\n".join(lines) + "\n\nПотом нажми «✅ Я выполнил»."
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def join_text(self, rid: int, user) -> tuple[str, object]:
        """Ответ в личке на /start rf<id>: (текст, кнопки или None)."""
        r = await self.get(rid)
        if r and r["status"] == "active" and not getattr(user, "is_bot", False) and not self.is_banned(user.id) \
                and not await self.db.one(
                "SELECT 1 FROM raffle_members WHERE raffle_id = ? AND user_id = ?", (rid, user.id)):
            missing = await self.subscribed(r, user.id)
            if missing:
                return self.conditions(rid, user.id, missing)
        text = await self.join(rid, user)
        if r and text.startswith("🎉"):
            self.seen.pop((rid, user.id), None)
            link = post_link(r["chat_id"], r["chat_username"], r["message_id"])
            text = "🎉 <b>Ты участвуешь в розыгрыше!</b>\n\nИтоги — " + esc(when_text(r["ends_at"])) + \
                (f'. <a href="{esc(link)}">Пост розыгрыша</a>' if link else "") + "\nУдачи! 🍀"
        else:
            text = esc(text)
        return text, None

    def router(self):
        from aiogram import F, Router
        from aiogram.filters import CommandStart
        from aiogram.types import CallbackQuery, Message

        r = Router(name="raffles")

        @r.message(CommandStart(deep_link=True, magic=F.args.regexp(r"^rf\d+$")), F.chat.type == "private")
        async def start_join(message: Message, command) -> None:
            markup = None
            try:
                text, markup = await self.join_text(int(command.args[2:]), message.from_user)
            except Exception:  # noqa: BLE001
                log.exception("raffle join")
                text = "Что-то пошло не так, нажми кнопку под постом ещё раз"
            await message.answer(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup)
            if markup is None and self.after_join is not None:
                try:
                    await self.after_join(message, message.from_user)
                except Exception:  # noqa: BLE001
                    log.exception("after join")

        @r.callback_query(F.data.startswith("rc:"))
        async def conditions_done(cq: CallbackQuery) -> None:
            rid = int(cq.data[3:])
            markup = None
            try:
                await self.confirm(rid, cq.from_user.id)
                text, markup = await self.join_text(rid, cq.from_user)
            except Exception:  # noqa: BLE001
                log.exception("raffle conditions")
                text = "Что-то пошло не так, попробуй ещё раз"
            if markup is not None:
                await cq.answer("Условия ещё не выполнены — подпишись / запусти бота и нажми ещё раз", show_alert=True)
                return
            try:
                await cq.message.edit_text(text, parse_mode="HTML", disable_web_page_preview=True)
            except Exception:  # noqa: BLE001
                pass
            await cq.answer()
            if text.startswith("🎉") and self.after_join is not None:
                try:
                    await self.after_join(cq.message, cq.from_user)
                except Exception:  # noqa: BLE001
                    log.exception("after join")

        @r.callback_query(F.data.startswith("rj:"))
        async def join(cq: CallbackQuery) -> None:
            try:
                text = await self.join(int(cq.data[3:]), cq.from_user)
            except Exception:  # noqa: BLE001
                log.exception("raffle join")
                text = "Что-то пошло не так, попробуй ещё раз"
            await cq.answer(text, show_alert=True)

        return r
