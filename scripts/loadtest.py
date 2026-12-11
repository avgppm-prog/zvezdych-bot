"""Нагрузочный тест розыгрыша: сколько участий в секунду выдерживает код бота.

Прогоняет N одновременных «нажатий Участвовать» (/start rf<id>) через настоящую логику бота - запись в базу,
проверку условий, ответ и меню - но вместо Telegram подставляет заглушку. Заглушка может изображать лимит
Telegram на отправку (~30 сообщений в секунду) и задержку сети.

Запуск (на сервере, бот можно не останавливать - база временная):
    /opt/zvezdych/venv/bin/python /opt/zvezdych/scripts/loadtest.py --users 5000
    ... --users 5000 --subs 2          # с 2 каналами обязательной подписки (по запросу в Telegram на канал)
    ... --users 5000 --tg-limit 30     # с лимитом Telegram 30 сообщений/с - покажет реальное время очереди ответов
"""
import argparse
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class FakeBot:
    """Вместо Telegram: считает вызовы, держит задержку сети и (по желанию) лимит отправки."""

    def __init__(self, latency: float, limit: float):
        self.latency, self.limit = latency, limit
        self.sent = self.checks = 0
        self.lock = asyncio.Lock()
        self.next_slot = 0.0

    async def _rate(self):
        if not self.limit:
            return
        async with self.lock:
            now = time.perf_counter()
            slot = max(now, self.next_slot)
            self.next_slot = slot + 1 / self.limit
        await asyncio.sleep(max(0.0, slot - time.perf_counter()))

    async def send_message(self, chat_id, text, **kw):
        await self._rate()
        await asyncio.sleep(self.latency)
        self.sent += 1
        return SimpleNamespace(message_id=self.sent)

    async def get_chat_member(self, chat_id, user_id):
        await asyncio.sleep(self.latency)
        self.checks += 1
        return SimpleNamespace(status="member")

    async def edit_message_reply_markup(self, **kw):
        await asyncio.sleep(self.latency)


def fake_aiogram():
    """Если aiogram не установлен (запуск не на сервере) - простые заглушки кнопок."""
    try:
        import aiogram.types  # noqa: F401
        return
    except ImportError:
        import types
        t = types.ModuleType("aiogram.types")
        t.InlineKeyboardButton = lambda **k: k
        t.InlineKeyboardMarkup = lambda **k: k
        t.ReplyParameters = lambda **k: SimpleNamespace(**k)
        sys.modules["aiogram"] = types.ModuleType("aiogram")
        sys.modules["aiogram.types"] = t


async def make_db(path: str):
    """Настоящая база бота (aiosqlite), а если его нет - тот же SQLite через простую обёртку."""
    try:
        import aiosqlite  # noqa: F401
        from zvezdych.db import Database
        db = Database(Path(path))
        await db.connect()
        return db
    except ImportError:
        import sqlite3
        from contextlib import asynccontextmanager

        from zvezdych.db import SCHEMA

        class Tx:
            def __init__(self, c):
                self.c = c

            async def one(self, sql, a=()):
                r = self.c.execute(sql, a).fetchone()
                return dict(r) if r else None

            async def all(self, sql, a=()):
                return [dict(r) for r in self.c.execute(sql, a).fetchall()]

            async def run(self, sql, a=()):
                return self.c.execute(sql, a)

        class DB(Tx):
            def __init__(self):
                c = sqlite3.connect(path, isolation_level=None)
                c.row_factory = sqlite3.Row
                c.execute("PRAGMA journal_mode=WAL")
                c.executescript(SCHEMA)
                super().__init__(c)
                self.lock = asyncio.Lock()

            @asynccontextmanager
            async def tx(self):
                async with self.lock:
                    self.c.execute("BEGIN IMMEDIATE")
                    try:
                        yield Tx(self.c)
                    except BaseException:
                        self.c.execute("ROLLBACK")
                        raise
                    else:
                        self.c.execute("COMMIT")

            async def get_setting(self, key, default=None):
                import json
                r = self.c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
                return json.loads(r["value"]) if r else default

            async def set_setting(self, key, value):
                import json
                self.c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, json.dumps(value)))

        return DB()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=2000, help="сколько человек нажимают «Участвовать»")
    ap.add_argument("--subs", type=int, default=0, help="каналов в условиях участия")
    ap.add_argument("--latency", type=float, default=0.05, help="задержка ответа Telegram, сек")
    ap.add_argument("--tg-limit", type=float, default=0, help="лимит отправки Telegram, сообщений/с (0 - без)")
    args = ap.parse_args()
    fake_aiogram()

    from zvezdych import giveaways as gw
    from zvezdych import raffles as rf
    from zvezdych import tasks as tk

    tmp = tempfile.mkdtemp()
    db = await make_db(os.path.join(tmp, "load.db"))
    bot = FakeBot(args.latency, args.tg_limit)
    ga = gw.Giveaways(db)
    raffles = rf.Raffles(db, bot, ga)
    tasks = tk.Tasks(db, bot, ga)
    await tasks.load()
    req = [{"id": -1000 - i, "title": f"Канал {i}", "username": f"ch{i}"} for i in range(args.subs)]
    d = {"text": "Розыгрыш", "photo": None, "chat": {"id": -1001, "title": "Канал", "username": "zv"},
         "winners": 1, "gift": {"id": "1", "emoji": "🧸", "price": 15}, "end_i": rf.DEFAULT_END, "ends_at": None,
         "required": req, "button": "Участвовать", "prize_kind": "gift", "items": []}
    r = await raffles.publish(d, 1)
    rid = r["id"]
    lat = []

    class Msg:
        def __init__(self, u):
            self.from_user = u

        async def answer(self, text, **kw):
            return await bot.send_message(self.from_user.id, text, **kw)

    async def one(i: int) -> None:
        u = SimpleNamespace(id=10_000 + i, first_name=f"U{i}", last_name=None, username=f"user{i}", is_bot=False)
        t0 = time.perf_counter()
        text, kb = await raffles.join_text(rid, u)               # участие (как /start rf<id>)
        await Msg(u).answer(text, reply_markup=kb)               # ответ «Ты участвуешь»
        await tasks.touch(u)                                     # меню заданий после участия
        await tasks.send_home(Msg(u), u)
        lat.append(time.perf_counter() - t0)

    t0 = time.perf_counter()
    await asyncio.gather(*(one(i) for i in range(args.users)))   # все нажали одновременно
    total = time.perf_counter() - t0
    await raffles.flush_counts()
    members = (await db.one("SELECT COUNT(*) n FROM raffle_members WHERE raffle_id = ?", (rid,)))["n"]
    lat.sort()

    def pct(p):
        return lat[min(len(lat) - 1, int(len(lat) * p))]
    print(f"Участников: {members} из {args.users} (без потерь: {'да' if members == args.users else 'НЕТ'})")
    print(f"Время на всех: {total:.1f} с → {args.users / total:.0f} участий в секунду")
    print(f"Сколько ждал ответа человек: медиана {pct(0.5):.2f} с, 95% — до {pct(0.95):.2f} с, "
          f"последний — {lat[-1]:.2f} с")
    print(f"Запросов в Telegram: сообщений {bot.sent}, проверок подписки {bot.checks}")


if __name__ == "__main__":
    asyncio.run(main())
