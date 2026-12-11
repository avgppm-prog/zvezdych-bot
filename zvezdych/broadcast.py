"""Рассылка: владелец присылает боту сообщение (текст, фото, видео, премиум-эмодзи - что угодно), бот копирует его
всем, кто запускал бота (copy_message - один в один, без «Переслано от»).

- Кому: всем / активным за 7 дней (выполняли задания или участвовали в розыгрышах) / тем, у кого есть баллы.
- Кнопка-ссылка под сообщением - по желанию.
- Скорость ~20 сообщений в секунду (лимит Telegram ~30), на «подождите» от Telegram - ждём сколько сказано.
- Очередь в базе: после перезапуска рассылка продолжается, никто не получит сообщение дважды.
- Кто заблокировал бота - считается отдельно и отмечается (в следующие рассылки не попадает).
"""
import asyncio
import html
import logging
import time

from .errors import ApiError

log = logging.getLogger(__name__)
AUDIENCES = {"all": "всем", "active": "активным за 7 дней", "balance": "у кого есть баллы"}
PAUSE = 0.05                    # между сообщениями: ~20 в секунду
PROGRESS_EVERY = 100


def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


class Broadcasts:
    def __init__(self, db, bot, sleep=asyncio.sleep):
        self.db = db
        self.bot = bot
        self.sleep = sleep
        self.task: asyncio.Task | None = None
        self.stop_flag = False

    # ---------- кому ----------

    async def audience(self, kind: str, now: float | None = None) -> list[int]:
        week = int((time.time() if now is None else now) - 7 * 86400)
        base = "SELECT user_id FROM users WHERE COALESCE(blocked, 0) = 0 AND COALESCE(banned, 0) = 0"
        if kind == "active":
            rows = await self.db.all(
                base + " AND (user_id IN (SELECT user_id FROM task_done WHERE at >= ?) OR user_id IN "
                       "(SELECT user_id FROM raffle_members WHERE joined_at >= ?) OR created_at >= ?) ORDER BY user_id",
                (week, week, week))
        elif kind == "balance":
            rows = await self.db.all(base + " AND balance > 0 ORDER BY user_id")
        else:
            rows = await self.db.all(base + " ORDER BY user_id")
        return [r["user_id"] for r in rows]

    # ---------- запуск ----------

    def keyboard(self, b: dict):
        if not (b.get("button_text") and b.get("button_url")):
            return None
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=b["button_text"],
                                                                           url=b["button_url"])]])

    async def preview(self, chat_id: int, d: dict) -> None:
        await self.bot.copy_message(chat_id=chat_id, from_chat_id=d["from_chat"], message_id=d["message_id"],
                                    reply_markup=self.keyboard(d))

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def create(self, d: dict, owner_id: int) -> int:
        """d: from_chat, message_id, audience, button_text, button_url."""
        if self.running():
            raise ApiError("busy", "Уже идёт другая рассылка — дождись её или останови")
        users = await self.audience(d.get("audience") or "all")
        if not users:
            raise ApiError("empty", "Некому отправлять")
        async with self.db.tx() as tx:
            bid = (await tx.run(
                "INSERT INTO broadcasts(created_at, owner_id, from_chat, message_id, button_text, button_url, audience, "
                "status, total) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?)",
                (int(time.time()), owner_id, d["from_chat"], d["message_id"], d.get("button_text"),
                 d.get("button_url"), d.get("audience") or "all", len(users)))).lastrowid
            for uid in users:
                await tx.run("INSERT INTO broadcast_users(broadcast_id, user_id, status) VALUES (?, ?, 'wait')",
                             (bid, uid))
        self.start(bid)
        return bid

    def start(self, bid: int) -> None:
        self.stop_flag = False
        self.task = asyncio.create_task(self._run(bid))

    async def load(self) -> None:
        """После перезапуска: «отправляется» - могло уйти, не повторяем; идущую рассылку продолжаем."""
        await self.db.run("UPDATE broadcast_users SET status = 'unclear' WHERE status = 'sending'")
        row = await self.db.one("SELECT id FROM broadcasts WHERE status = 'running' ORDER BY id DESC LIMIT 1")
        if row:
            self.start(row["id"])

    async def stop(self) -> bool:
        if not self.running():
            return False
        self.stop_flag = True
        return True

    async def progress(self, bid: int) -> dict:
        rows = await self.db.all("SELECT status, COUNT(*) n FROM broadcast_users WHERE broadcast_id = ? GROUP BY status",
                                 (bid,))
        return {r["status"]: r["n"] for r in rows}

    async def _run(self, bid: int) -> None:
        b = await self.db.one("SELECT * FROM broadcasts WHERE id = ?", (bid,))
        kb = self.keyboard(b)
        status_msg = None
        try:
            status_msg = await self.bot.send_message(b["owner_id"], f"📣 Рассылка #{bid} началась: 0 / {b['total']}")
        except Exception:  # noqa: BLE001
            pass
        done = 0
        try:
            while not self.stop_flag:
                batch = await self.db.all("SELECT user_id FROM broadcast_users WHERE broadcast_id = ? AND status = 'wait' "
                                          "ORDER BY user_id LIMIT 200", (bid,))
                if not batch:
                    break
                for row in batch:
                    if self.stop_flag:
                        break
                    await self._send_one(bid, b, row["user_id"], kb)
                    done += 1
                    if status_msg is not None and done % PROGRESS_EVERY == 0:
                        await self._status(status_msg, bid, b, final=False)
                    await self.sleep(PAUSE)
        except Exception:  # noqa: BLE001
            log.exception("broadcast #%s", bid)
        status = "stopped" if self.stop_flag else "done"
        await self.db.run("UPDATE broadcasts SET status = ?, finished_at = ? WHERE id = ?", (status, int(time.time()), bid))
        if status_msg is not None:
            await self._status(status_msg, bid, {**b, "status": status}, final=True)

    async def _send_one(self, bid: int, b: dict, uid: int, kb) -> None:
        await self.db.run("UPDATE broadcast_users SET status = 'sending' WHERE broadcast_id = ? AND user_id = ?", (bid, uid))
        for _ in range(5):
            try:
                await self.bot.copy_message(chat_id=uid, from_chat_id=b["from_chat"], message_id=b["message_id"],
                                            reply_markup=kb)
                status = "sent"
                break
            except Exception as e:  # noqa: BLE001
                wait = getattr(e, "retry_after", None)
                if isinstance(wait, (int, float)):          # Telegram просит притормозить
                    await self.sleep(wait + 1)
                    continue
                text = str(e).lower()
                if type(e).__name__ == "TelegramForbiddenError" or "blocked" in text or "deactivated" in text:
                    status = "blocked"
                    await self.db.run("UPDATE users SET blocked = 1 WHERE user_id = ?", (uid,))
                elif "message to copy not found" in text:
                    self.stop_flag = True           # владелец удалил исходное сообщение - дальше нечего слать
                    status = "failed"
                else:
                    status = "failed"
                break
        else:
            status = "failed"
        await self.db.run("UPDATE broadcast_users SET status = ? WHERE broadcast_id = ? AND user_id = ?",
                          (status, bid, uid))

    async def _status(self, msg, bid: int, b: dict, final: bool) -> None:
        p = await self.progress(bid)
        sent, blocked = p.get("sent", 0), p.get("blocked", 0)
        failed = p.get("failed", 0) + p.get("unclear", 0)
        done = sent + blocked + failed
        head = (f"✅ Рассылка #{bid} завершена" if b.get("status") == "done" else f"⛔ Рассылка #{bid} остановлена") \
            if final else f"📣 Рассылка #{bid}: {done} / {b['total']}"
        text = (f"{head}\nДоставлено: {sent}\nЗаблокировали бота: {blocked}" + (f"\nНе доставлено: {failed}" if failed
                                                                                 else ""))
        if final and p.get("wait"):
            text += f"\nНе отправлено (остановлено): {p['wait']}"
        try:
            await msg.edit_text(text)
        except Exception:  # noqa: BLE001
            pass

    async def recent(self, n: int = 5) -> list[dict]:
        rows = await self.db.all("SELECT * FROM broadcasts ORDER BY id DESC LIMIT ?", (n,))
        for r in rows:
            r["progress"] = await self.progress(r["id"])
        return rows
