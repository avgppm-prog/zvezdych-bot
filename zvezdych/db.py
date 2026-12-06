"""SQLite: настройки (ключ - JSON) и история чат-дропа."""
import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS chat_drops (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at INTEGER NOT NULL,
    day        TEXT NOT NULL,           -- UTC-день для дневных лимитов
    user_id    INTEGER NOT NULL,
    name       TEXT,
    username   TEXT,
    gift_id    TEXT NOT NULL,           -- id обычного подарка Telegram
    label      TEXT,
    price      INTEGER NOT NULL,
    status     TEXT NOT NULL,           -- pending | sending | sent | failed | unclear
    error      TEXT,
    sent_at    INTEGER
);
CREATE INDEX IF NOT EXISTS chat_drops_day ON chat_drops(day, status);
CREATE INDEX IF NOT EXISTS chat_drops_user ON chat_drops(user_id, id);
"""


class Tx:
    def __init__(self, conn):
        self.conn = conn

    async def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = await self.conn.execute_fetchall(sql, args)
        return dict(rows[0]) if rows else None

    async def all(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in await self.conn.execute_fetchall(sql, args)]

    async def run(self, sql: str, args: tuple = ()):
        return await self.conn.execute(sql, args)


class Database:
    def __init__(self, path=config.DB_PATH):
        self.path = path
        self.conn = None
        self.lock = asyncio.Lock()

    async def connect(self) -> None:
        import aiosqlite

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path, isolation_level=None)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA busy_timeout=5000")
        await self.conn.executescript(SCHEMA)

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    async def one(self, sql: str, args: tuple = ()) -> dict | None:
        async with self.lock:
            return await Tx(self.conn).one(sql, args)

    async def all(self, sql: str, args: tuple = ()) -> list[dict]:
        async with self.lock:
            return await Tx(self.conn).all(sql, args)

    async def run(self, sql: str, args: tuple = ()):
        async with self.lock:
            return await self.conn.execute(sql, args)

    @asynccontextmanager
    async def tx(self):
        async with self.lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield Tx(self.conn)
            except BaseException:
                await self.conn.execute("ROLLBACK")
                raise
            else:
                await self.conn.execute("COMMIT")

    async def get_setting(self, key: str, default: Any = None) -> Any:
        row = await self.one("SELECT value FROM settings WHERE key = ?", (key,))
        if not row or row["value"] is None:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    async def set_setting(self, key: str, value: Any) -> None:
        await self.run("INSERT INTO settings(key, value) VALUES (?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                       (key, json.dumps(value, ensure_ascii=False)))
