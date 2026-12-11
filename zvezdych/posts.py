"""Посты в канал от имени бота: владелец присылает сообщение (текст, фото, видео, премиум-эмодзи - что угодно),
бот копирует его в канал с кнопками-ссылками. Можно сразу или в назначенное время.

Кнопки: по строке на ряд, «Текст | ссылка»; несколько кнопок в ряду - через «&&»:
    🎁 Забрать подарок | https://t.me/zvezdych_bot?start=go
    📢 Канал | https://t.me/zvezd && 💬 Чат | https://t.me/zvezd_chat
"""
import asyncio
import json
import logging
import re
import time

from .errors import ApiError

log = logging.getLogger(__name__)
MAX_ROWS = 8
MAX_IN_ROW = 4
URL = re.compile(r"^(https?://|tg://)\S+$")


def parse_buttons(text: str) -> list[list[dict]]:
    """«Текст | ссылка» по строке на ряд, «&&» - несколько в ряду. «-» - без кнопок."""
    text = (text or "").strip()
    if text in ("-", "—", ""):
        return []
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        row = []
        for part in line.split("&&"):
            label, sep, url = part.partition("|")
            label, url = label.strip(), url.strip()
            if not sep or not label or not URL.match(url):
                raise ApiError("invalid", f"Не понял кнопку «{part.strip()[:40]}». Формат: Текст | https://ссылка")
            if len(label) > 64:
                raise ApiError("invalid", "Текст кнопки - до 64 символов")
            row.append({"text": label, "url": url})
        if len(row) > MAX_IN_ROW:
            raise ApiError("invalid", f"В одном ряду - не больше {MAX_IN_ROW} кнопок")
        rows.append(row)
    if len(rows) > MAX_ROWS:
        raise ApiError("invalid", f"Не больше {MAX_ROWS} рядов кнопок")
    return rows


def buttons_text(rows: list[list[dict]]) -> str:
    return "\n".join(" · ".join(f"[{b['text']}]" for b in row) for row in rows) or "нет"


class Posts:
    def __init__(self, db, bot):
        self.db = db
        self.bot = bot

    def keyboard(self, rows: list[list[dict]]):
        if not rows:
            return None
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=b["text"], url=b["url"]) for b in row]
                                                     for row in rows])

    async def send(self, chat_id: int, d: dict) -> int:
        msg = await self.bot.copy_message(chat_id=chat_id, from_chat_id=d["from_chat"], message_id=d["message_id"],
                                          reply_markup=self.keyboard(d.get("buttons") or []))
        return msg.message_id

    async def preview(self, chat_id: int, d: dict) -> None:
        await self.send(chat_id, d)

    async def create(self, d: dict, owner_id: int) -> dict:
        """d: from_chat, message_id, chat{id,title,username}, buttons, publish_at (None - сейчас)."""
        if not d.get("chat"):
            raise ApiError("no_chat", "Выбери канал")
        ch = d["chat"]
        pid = (await self.db.run(
            "INSERT INTO posts(created_at, owner_id, from_chat, message_id, chat_id, chat_title, chat_username, buttons, "
            "publish_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'scheduled')",
            (int(time.time()), owner_id, d["from_chat"], d["message_id"], ch["id"], ch.get("title"), ch.get("username"),
             json.dumps(d.get("buttons") or [], ensure_ascii=False), d.get("publish_at")))).lastrowid
        await self.remember(ch)
        if not d.get("publish_at"):
            await self.publish(pid)
        return await self.get(pid)

    async def get(self, pid: int) -> dict | None:
        return await self.db.one("SELECT * FROM posts WHERE id = ?", (pid,))

    async def publish(self, pid: int) -> None:
        p = await self.get(pid)
        if not p or p["status"] != "scheduled":
            return
        await self.db.run("UPDATE posts SET status = 'posting' WHERE id = ?", (pid,))
        try:
            mid = await self.send(p["chat_id"], {"from_chat": p["from_chat"], "message_id": p["message_id"],
                                                 "buttons": json.loads(p["buttons"] or "[]")})
        except Exception as e:  # noqa: BLE001
            log.warning("post #%s: %s", pid, e)
            err = str(e)
            if "message to copy not found" in err.lower():
                err = "исходное сообщение удалено из лички бота"
            await self.db.run("UPDATE posts SET status = 'failed', error = ? WHERE id = ?", (err[:300], pid))
            if p["publish_at"]:
                await self._dm(p["owner_id"], f"⚠️ Запланированный пост #{pid} не опубликован: {err[:300]}")
            raise ApiError("send", f"Не получилось опубликовать: {err[:200]}")
        await self.db.run("UPDATE posts SET status = 'posted', posted_id = ?, posted_at = ? WHERE id = ?",
                          (mid, int(time.time()), pid))
        if p["publish_at"]:
            await self._dm(p["owner_id"], f"✅ Запланированный пост #{pid} опубликован: {self.link(await self.get(pid))}")

    @staticmethod
    def link(p: dict) -> str:
        if not p or not p.get("posted_id"):
            return ""
        if p.get("chat_username"):
            return f"https://t.me/{p['chat_username']}/{p['posted_id']}"
        cid = str(p["chat_id"])
        return f"https://t.me/c/{cid[4:] if cid.startswith('-100') else cid.lstrip('-')}/{p['posted_id']}"

    async def cancel(self, pid: int) -> bool:
        cur = await self.db.run("UPDATE posts SET status = 'cancelled' WHERE id = ? AND status = 'scheduled'", (pid,))
        return bool(cur.rowcount)

    async def recent(self, n: int = 8) -> list[dict]:
        return await self.db.all("SELECT * FROM posts ORDER BY (status = 'scheduled') DESC, id DESC LIMIT ?", (n,))

    async def remember(self, ch: dict) -> None:
        """Последние каналы - чтобы выбирать кнопкой, а не присылать заново."""
        known = [c for c in await self.channels() if c["id"] != ch["id"]]
        await self.db.set_setting("post_channels", [{k: ch.get(k) for k in ("id", "title", "username")}] + known[:4])

    async def channels(self) -> list[dict]:
        return await self.db.get_setting("post_channels", []) or []

    async def tick(self, now: float | None = None) -> None:
        now = int(time.time() if now is None else now)
        for row in await self.db.all("SELECT id FROM posts WHERE status = 'scheduled' AND publish_at IS NOT NULL AND "
                                     "publish_at <= ? ORDER BY publish_at", (now,)):
            try:
                await self.publish(row["id"])
            except ApiError:
                pass

    async def run(self) -> None:
        # после перезапуска: «публикуется» - неизвестно, ушёл ли пост; не повторяем, отмечаем
        await self.db.run("UPDATE posts SET status = 'failed', error = 'сервер перезапустился во время публикации' "
                          "WHERE status = 'posting'")
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("posts tick")
            await asyncio.sleep(20)

    async def _dm(self, uid: int | None, text: str) -> None:
        if not uid:
            return
        try:
            await self.bot.send_message(uid, text, disable_web_page_preview=True)
        except Exception:  # noqa: BLE001
            pass
