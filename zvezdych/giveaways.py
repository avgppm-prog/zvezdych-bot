"""Раздача: владелец присылает боту ссылку на пост канала - релеер собирает тех, кто писал в комментариях,
и дарит подарки (по умолчанию мишек) заданному числу людей.

- Без повторений: один человек - один подарок за раздачу; повторная раздача по тому же посту пропускает тех,
  кто уже получил. Очередь хранится в базе - после перезапуска раздача продолжается с того же места, а
  «неясные» отправки (Telegram не ответил) не повторяются.
- С задержкой: между подарками случайная пауза (например, 30-60 сек), на «подождите» от Telegram - ждём сколько
  сказано. Так релеер не ловит ограничения и сессия не слетает.
- Можно раздавать только тем, кто прислал в комментарии фото.
- Кто не принимает подарки или не нашёлся - пропускается, подарок уходит следующему в очереди, пока не
  наберётся нужное число.
"""
import asyncio
import html
import json
import logging
import random
import re
import time

from .errors import ApiError
from .gifter import SendError, gifter

log = logging.getLogger(__name__)

LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:s/)?(?:(c)/(\d{5,20})|([A-Za-z][A-Za-z0-9_]{3,31}))"
                  r"/(\d{1,10})(?:[/?#][^\s]*)?", re.I)
DELAYS = [(10, 20), (30, 60), (60, 120), (120, 240)]
DEFAULT_DELAY = 1
TAKEN = ("sent", "unclear", "sending")      # уже выдано (или могло уйти) - повторять нельзя
MAX_TARGET = 5000
GIFT_TEXT = "⭐ Подарок от Звёздыча за комментарий!"


def parse_link(text: str) -> dict | None:
    """Ссылка на пост -> {"peer": для релеера, "post_id", "key": канал/пост, "link"}. None - не ссылка на пост."""
    m = LINK.search(text or "")
    if not m:
        return None
    post_id = int(m.group(4))
    if m.group(1):
        cid = int(m.group(2))
        return {"peer": int(f"-100{cid}"), "post_id": post_id, "key": f"c/{cid}/{post_id}",
                "link": f"https://t.me/c/{cid}/{post_id}"}
    name = m.group(3)
    return {"peer": name, "post_id": post_id, "key": f"{name.lower()}/{post_id}",
            "link": f"https://t.me/{name}/{post_id}"}


def g_text(g: dict) -> str:
    return "🏆 Приз за победу в розыгрыше Звёздыча!" if str(g.get("post_key", "")).startswith("raffle/") else GIFT_TEXT


def duration(n: int, delay: tuple[int, int]) -> str:
    """Сколько примерно займёт раздача."""
    secs = int(max(0, n - 1) * (delay[0] + delay[1]) / 2 + n * 3)
    if secs < 90:
        return f"~{max(1, secs)} сек"
    if secs < 5400:
        return f"~{round(secs / 60)} мин"
    return f"~{secs / 3600:.1f} ч"


class Giveaways:
    def __init__(self, db, notifier=None, sleep=asyncio.sleep):
        self.db = db
        self.notifier = notifier
        self.sleep = sleep                       # в тестах - без ожидания
        self.tasks: dict[int, asyncio.Task] = {}
        self.stop_flags: dict[int, asyncio.Event] = {}
        self.run_lock = asyncio.Lock()           # раздачи идут по очереди, одна за другой
        self.hooks = []                          # async f(giveaway_id) - после окончания (итоги розыгрыша)
        self.is_banned = lambda uid: False       # забаненным не раздаём

    async def load(self) -> None:
        """После перезапуска: «отправляется» - неизвестно, ушёл ли подарок (не повторяем); идущие - продолжаем."""
        await self.db.run("UPDATE giveaway_users SET status = 'unclear', error = 'Сервер перезапустился во время "
                          "отправки' WHERE status = 'sending'")
        for row in await self.db.all("SELECT id FROM giveaways WHERE status = 'running' ORDER BY id"):
            self.start(row["id"])

    # ---------- создание ----------

    async def received(self, post_key: str) -> set[int]:
        """Кто уже получил подарок в раздачах по этому посту."""
        marks = ",".join("?" * len(TAKEN))
        rows = await self.db.all(
            f"SELECT DISTINCT u.user_id FROM giveaway_users u JOIN giveaways g ON g.id = u.giveaway_id "
            f"WHERE g.post_key = ? AND u.status IN ({marks})", (post_key, *TAKEN))
        return {r["user_id"] for r in rows}

    async def create(self, d: dict, owner_id: int, rng=random) -> int:
        """d: link, key, title, chat_id, users, count, gift{id,emoji,price}, mode, delay(min,max)."""
        target = int(d["count"])
        if not 1 <= target <= MAX_TARGET:
            raise ApiError("invalid", f"Сколько человек наградить - от 1 до {MAX_TARGET}")
        done = await self.received(d["key"])
        users = [u for u in d["users"] if u["user_id"] not in done and not self.is_banned(u["user_id"])]
        if d.get("photo_only"):
            # только те, у кого в комментарии есть фото; «первые» - по первому комментарию с фото,
            # подарок ищем через этот комментарий
            users = sorted((dict(u, msg_id=u.get("photo_msg_id") or u.get("msg_id")) for u in users if u.get("photo")),
                           key=lambda u: u.get("photo_order", 0))
        if not users:
            raise ApiError("empty", "В комментариях нет никого, кто ещё не получил подарок за этот пост"
                           + (" и прислал фото" if d.get("photo_only") else ""))
        if d["mode"] == "random":
            users = list(users)
            rng.shuffle(users)
        g = d["gift"]
        label = f"{g['emoji']} {g['price']}★"
        async with self.db.tx() as tx:
            cur = await tx.run(
                "INSERT INTO giveaways(created_at, owner_id, link, post_key, title, chat_id, gift_id, label, price, "
                "target, mode, delay_min, delay_max, status, items) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'running', ?)",
                (int(time.time()), owner_id, d["link"], d["key"], d.get("title") or "", d.get("chat_id"), str(g["id"]),
                 d.get("label") or label, int(g["price"]), target, d["mode"], d["delay"][0], d["delay"][1],
                 json.dumps(d["items"], ensure_ascii=False) if d.get("items") else None))
            gid = cur.lastrowid
            for pos, u in enumerate(users):
                await tx.run("INSERT INTO giveaway_users(giveaway_id, pos, user_id, username, name, msg_id, status) "
                             "VALUES (?, ?, ?, ?, ?, ?, 'wait')",
                             (gid, pos, u["user_id"], u.get("username"), u.get("name"), u.get("msg_id")))
        log.info("giveaway #%s: %s, %s x %s, %d in queue", gid, d["key"], target, label, len(users))
        self.start(gid)
        return gid

    # ---------- ход раздачи ----------

    def running(self) -> list[int]:
        return [gid for gid, t in self.tasks.items() if not t.done()]

    def start(self, gid: int) -> None:
        self.stop_flags[gid] = asyncio.Event()
        self.tasks[gid] = asyncio.create_task(self._run(gid))

    async def stop(self, gid: int) -> bool:
        flag = self.stop_flags.get(gid)
        if flag is None or gid not in self.running():
            row = await self.db.one("SELECT status FROM giveaways WHERE id = ?", (gid,))
            if row and row["status"] == "running":       # задачи нет (сбой) - просто помечаем
                await self._finish(gid, "stopped")
                return True
            return False
        flag.set()          # текущий подарок дойдёт, следующий уже не начнётся
        return True

    async def _pause(self, gid: int, seconds: float) -> bool:
        """Пауза между подарками; True - пока ждали, раздачу остановили."""
        flag = self.stop_flags.get(gid)
        if seconds <= 0:
            return bool(flag and flag.is_set())
        if flag is None:
            await self.sleep(seconds)
            return False
        if self.sleep is not asyncio.sleep:
            await self.sleep(seconds)
            return flag.is_set()
        try:
            await asyncio.wait_for(flag.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def _set_user(self, gid: int, uid: int, status: str, error: str | None = None,
                        item: str | None = None) -> None:
        await self.db.run("UPDATE giveaway_users SET status = ?, error = ?, sent_at = ?, item = COALESCE(?, item) "
                          "WHERE giveaway_id = ? AND user_id = ?",
                          (status, error, int(time.time()) if status == "sent" else None, item, gid, uid))

    async def _finish(self, gid: int, status: str, error: str | None = None) -> None:
        await self.db.run("UPDATE giveaways SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                          (status, error, int(time.time()), gid))

    async def progress(self, gid: int) -> dict:
        rows = await self.db.all("SELECT status, COUNT(*) n FROM giveaway_users WHERE giveaway_id = ? GROUP BY status",
                                 (gid,))
        return {r["status"]: r["n"] for r in rows}

    async def _run(self, gid: int) -> None:
        try:
            async with self.run_lock:            # если идёт другая раздача - ждём её
                await self._loop(gid)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("giveaway #%s", gid)
            await self._finish(gid, "failed", f"Сбой: {type(e).__name__}")
        await self._report(gid)
        for hook in self.hooks:
            try:
                await hook(gid)
            except Exception:  # noqa: BLE001
                log.exception("giveaway hook #%s", gid)

    async def _loop(self, gid: int) -> None:
        g = await self.db.one("SELECT * FROM giveaways WHERE id = ?", (gid,))
        if not g or g["status"] != "running":
            return
        items = json.loads(g.get("items") or "null") or None      # НФТ по местам
        waits = 0
        while True:
            if self.stop_flags.get(gid) and self.stop_flags[gid].is_set():
                return await self._finish(gid, "stopped")
            p = await self.progress(gid)
            if p.get("sent", 0) + p.get("unclear", 0) >= g["target"]:
                return await self._finish(gid, "done")
            u = await self.db.one("SELECT * FROM giveaway_users WHERE giveaway_id = ? AND status = 'wait' "
                                  "ORDER BY pos LIMIT 1", (gid,))
            if u is None:
                return await self._finish(gid, "done", "Участники в комментариях закончились")
            item = items[p.get("sent", 0) + p.get("unclear", 0)] if items else None
            await self._set_user(gid, u["user_id"], "sending", item=item["slug"] if item else None)
            try:
                if item:
                    await gifter.transfer(item, u["user_id"], u["username"], chat=g["chat_id"], msg_id=u["msg_id"],
                                          name=u["name"])
                else:
                    await gifter.buy_gift(int(g["gift_id"]), u["user_id"], u["username"], text=g_text(g),
                                          chat=g["chat_id"], msg_id=u["msg_id"], name=u["name"])
            except SendError as e:
                if e.unclear:
                    await self._set_user(gid, u["user_id"], "unclear", e.text)
                elif e.kind == "wait":
                    # Telegram просит подождать - ждём и пробуем того же человека, это не его вина
                    await self.db.run("UPDATE giveaway_users SET status = 'wait', item = NULL WHERE giveaway_id = ? "
                                      "AND user_id = ?", (gid, u["user_id"]))
                    waits += 1
                    log.info("giveaway #%s: flood wait %ss", gid, e.wait)
                    if waits > 20:
                        return await self._finish(gid, "failed", "Telegram слишком часто просит подождать")
                    if await self._pause(gid, e.wait + 5):
                        return await self._finish(gid, "stopped")
                    continue
                elif e.kind in ("funds", "account", "gone", "nft"):
                    await self.db.run("UPDATE giveaway_users SET status = 'wait', item = NULL WHERE giveaway_id = ? "
                                      "AND user_id = ?", (gid, u["user_id"]))     # человек остаётся в очереди
                    return await self._finish(gid, "failed", e.text)
                else:                                                   # не нашёлся / не принимает - следующий
                    await self.db.run("UPDATE giveaway_users SET status = 'failed', error = ?, item = NULL "
                                      "WHERE giveaway_id = ? AND user_id = ?", (e.text, gid, u["user_id"]))
            else:
                await self._set_user(gid, u["user_id"], "sent")
            waits = 0
            if await self._pause(gid, random.uniform(g["delay_min"], g["delay_max"])):
                return await self._finish(gid, "stopped")

    async def _report(self, gid: int) -> None:
        g = await self.db.one("SELECT * FROM giveaways WHERE id = ?", (gid,))
        if not g or not g["owner_id"] or self.notifier is None:
            return
        if str(g["post_key"]).startswith("shop/") and g["status"] == "done":
            return          # обмен баллов прошёл - владельцу не пишем (покупателю пишет магазин)
        p = await self.progress(gid)
        head = {"done": "✅ Раздача завершена", "stopped": "⛔ Раздача остановлена",
                "failed": "⚠️ Раздача прервалась"}.get(g["status"], "Раздача")
        lines = [f"{head} #{gid}", f"Пост: {html.escape(g['link'])}",
                 f"Выдано: {p.get('sent', 0)} из {g['target']} ({html.escape(g['label'] or '')})"]
        if p.get("unclear"):
            lines.append(f"Неясно, дошли ли: {p['unclear']} — проверьте на релеере")
        if p.get("failed"):
            lines.append(f"Пропущено (не принимают подарки / не нашлись): {p['failed']}")
        if g["error"]:
            lines.append(f"Причина: {html.escape(g['error'])}")
        if g["status"] == "failed":
            lines.append("Исправьте причину и запустите раздачу по тому же посту снова — получившие не повторятся.")
        try:
            await self.notifier.dm(g["owner_id"], "\n".join(lines))
        except Exception:  # noqa: BLE001
            pass

    async def recent(self, n: int = 5) -> list[dict]:
        rows = await self.db.all("SELECT * FROM giveaways WHERE post_key NOT LIKE 'raffle/%' AND post_key NOT LIKE "
                                 "'shop/%' ORDER BY id DESC LIMIT ?",
                                 (n,))
        for r in rows:
            r["progress"] = await self.progress(r["id"])
        return rows
