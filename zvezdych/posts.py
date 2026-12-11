"""Посты в канал от имени бота (после публикации можно менять текст/подпись, фото/видео и кнопки): владелец присылает сообщение (текст, фото, видео, премиум-эмодзи - что угодно),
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

from . import media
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


def kind_of(message) -> str:
    """Что за пост: text | photo | video | animation | other (от этого зависит, что можно редактировать)."""
    m = media.from_message(message)
    if m:
        return media.split(m)[0]
    return "text" if getattr(message, "text", None) else "other"


def html_of(message) -> str:
    """Текст или подпись сообщения владельца в HTML (жирный, ссылки, премиум-эмодзи сохраняются)."""
    h = getattr(message, "html_text", None)
    if isinstance(h, str):
        return h
    import html as _h
    return _h.escape(getattr(message, "text", None) or getattr(message, "caption", None) or "")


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
            "publish_at, status, kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', ?)",
            (int(time.time()), owner_id, d["from_chat"], d["message_id"], ch["id"], ch.get("title"), ch.get("username"),
             json.dumps(d.get("buttons") or [], ensure_ascii=False), d.get("publish_at"), d.get("kind")))).lastrowid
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

    # ---------- редактирование ----------

    async def _editable(self, pid: int) -> dict:
        p = await self.get(pid)
        if not p or p["status"] not in ("posted", "scheduled"):
            raise ApiError("not_found", "Этот пост нельзя изменить")
        return p

    @staticmethod
    def _edit_error(e: Exception) -> None:
        text = str(e).lower()
        if "not modified" in text:
            return                                   # ничего не поменялось - не ошибка
        if "message to edit not found" in text:
            raise ApiError("gone", "Пост удалён из канала")
        if "can't be edited" in text or "not enough rights" in text or "forbidden" in text:
            raise ApiError("rights", "Telegram не даёт изменить пост: у бота нет прав в канале")
        raise ApiError("edit", f"Не получилось изменить: {str(e)[:200]}")

    async def edit_buttons(self, pid: int, rows: list[list[dict]]) -> None:
        p = await self._editable(pid)
        if p["status"] == "posted":
            try:
                await self.bot.edit_message_reply_markup(chat_id=p["chat_id"], message_id=p["posted_id"],
                                                         reply_markup=self.keyboard(rows))
            except Exception as e:  # noqa: BLE001
                self._edit_error(e)
        await self.db.run("UPDATE posts SET buttons = ? WHERE id = ?", (json.dumps(rows, ensure_ascii=False), pid))

    async def edit_content(self, pid: int, message) -> str:
        """Новое содержимое поста из сообщения владельца. Текстовый пост - новый текст; пост с медиа - новая
        подпись (если прислан текст) или новое фото/видео с подписью. Возвращает, что изменили."""
        p = await self._editable(pid)
        new_kind = kind_of(message)
        if new_kind == "other":
            raise ApiError("invalid", "Пришли текст, фото, видео или GIF")
        if p["status"] == "scheduled":                # ещё не вышел - просто берём новое сообщение
            await self.db.run("UPDATE posts SET from_chat = ?, message_id = ?, kind = ? WHERE id = ?",
                              (message.chat.id, message.message_id, new_kind, pid))
            return "пост"
        old = p.get("kind") or "other"
        kb = self.keyboard(json.loads(p["buttons"] or "[]"))
        body = html_of(message)
        try:
            if new_kind == "text" and old == "text":
                if not body.strip():
                    raise ApiError("invalid", "Пустой текст")
                await self.bot.edit_message_text(body, chat_id=p["chat_id"], message_id=p["posted_id"],
                                                 parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
                what = "текст"
            elif new_kind == "text":                  # пост с медиа - меняем подпись
                await self.bot.edit_message_caption(chat_id=p["chat_id"], message_id=p["posted_id"], caption=body,
                                                    parse_mode="HTML", reply_markup=kb)
                what = "подпись"
            elif old in ("photo", "video", "animation"):
                from aiogram.types import InputMediaAnimation, InputMediaPhoto, InputMediaVideo

                cls = {"photo": InputMediaPhoto, "video": InputMediaVideo, "animation": InputMediaAnimation}[new_kind]
                fid = media.split(media.from_message(message))[1]
                await self.bot.edit_message_media(chat_id=p["chat_id"], message_id=p["posted_id"], reply_markup=kb,
                                                  media=cls(media=fid, caption=body or None, parse_mode="HTML"))
                what = {"photo": "фото", "video": "видео", "animation": "GIF"}[new_kind] + " и подпись"
            else:
                raise ApiError("invalid", "К текстовому посту нельзя добавить фото или видео — так устроен Telegram. "
                                          "Пришли новый текст или выложи новый пост")
        except ApiError:
            raise
        except Exception as e:  # noqa: BLE001
            self._edit_error(e)
            what = "ничего (то же самое)"
        # новая подпись не меняет тип поста; новое фото/видео - меняет
        await self.db.run("UPDATE posts SET kind = ? WHERE id = ?", (old if new_kind == "text" else new_kind, pid))
        return what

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
