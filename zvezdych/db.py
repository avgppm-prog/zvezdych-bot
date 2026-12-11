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
CREATE TABLE IF NOT EXISTS giveaways (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  INTEGER NOT NULL,
    owner_id    INTEGER,                -- кто запустил: ему отчёт
    link        TEXT NOT NULL,
    post_key    TEXT NOT NULL,          -- канал/пост: повторная раздача по тому же посту пропускает получивших
    title       TEXT,
    chat_id     INTEGER,                -- группа обсуждения, где комментарии
    gift_id     TEXT NOT NULL,
    label       TEXT,
    price       INTEGER NOT NULL,
    target      INTEGER NOT NULL,       -- сколько людей наградить
    mode        TEXT NOT NULL,          -- first | random
    delay_min   INTEGER NOT NULL,
    delay_max   INTEGER NOT NULL,
    status      TEXT NOT NULL,          -- running | done | stopped | failed
    error       TEXT,
    finished_at INTEGER,
    items       TEXT                    -- JSON: НФТ по местам (вместо обычного подарка) или NULL
);
CREATE TABLE IF NOT EXISTS giveaway_users (
    giveaway_id INTEGER NOT NULL,
    pos         INTEGER NOT NULL,       -- очередь: первые/случайные
    user_id     INTEGER NOT NULL,
    username    TEXT,
    name        TEXT,
    msg_id      INTEGER,                -- его комментарий (по нему релеер находит человека)
    status      TEXT NOT NULL,          -- wait | sending | sent | failed | unclear
    error       TEXT,
    sent_at     INTEGER,
    item        TEXT,                   -- slug переданного НФТ
    PRIMARY KEY (giveaway_id, user_id)
);
CREATE TABLE IF NOT EXISTS raffles (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    INTEGER NOT NULL,
    owner_id      INTEGER,
    chat_id       INTEGER NOT NULL,     -- где опубликован пост
    chat_title    TEXT,
    chat_username TEXT,
    message_id    INTEGER,
    post_html     TEXT NOT NULL,        -- текст поста (HTML, как ушёл в Telegram)
    photo         TEXT,                 -- file_id фото или NULL
    button        TEXT NOT NULL,
    winners       INTEGER NOT NULL,
    gift_id       TEXT NOT NULL,
    label         TEXT,
    price         INTEGER NOT NULL,
    ends_at       INTEGER,              -- NULL - итоги вручную
    required      TEXT,                 -- JSON: каналы, на которые надо быть подписанным
    status        TEXT NOT NULL,        -- active | delivering | done | cancelled
    members_n     INTEGER NOT NULL DEFAULT 0,
    finished_at   INTEGER,
    prize_kind    TEXT NOT NULL DEFAULT 'gift',   -- gift | nft
    items         TEXT,                 -- JSON: НФТ по местам
    seed          TEXT,                 -- секретный ключ жеребьёвки (раскрывается в итогах)
    commit_hash   TEXT,                 -- sha256(seed) - в посте с самого начала
    check_url     TEXT,                 -- страница проверки результатов
    draw_log      TEXT                  -- JSON: участники и ход жеребьёвки
);
CREATE TABLE IF NOT EXISTS raffle_members (
    raffle_id INTEGER NOT NULL,
    user_id   INTEGER NOT NULL,
    username  TEXT,
    name      TEXT,
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (raffle_id, user_id)
);
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT,
    name       TEXT,
    balance    INTEGER NOT NULL DEFAULT 0,   -- баллы
    earned     INTEGER NOT NULL DEFAULT 0,   -- заработано всего
    ref_by     INTEGER,                      -- кто пригласил
    ref_paid   INTEGER NOT NULL DEFAULT 0,   -- 0 - ещё нет, 1 - решено (выплачено или не подошёл), 2 - ждёт проверки
    ref_reward INTEGER,                      -- сколько получил пригласивший
    ref_note   TEXT,                         -- почему столько / почему не засчитан
    ref_tries  INTEGER NOT NULL DEFAULT 0,   -- попыток проверить профиль
    blocked    INTEGER NOT NULL DEFAULT 0,   -- заблокировал бота (рассылки пропускают)
    banned     INTEGER NOT NULL DEFAULT 0,   -- забанен владельцем: ни бота, ни розыгрышей, ни раздач
    ban_reason TEXT,
    banned_at  INTEGER,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,                -- channel | bot | link | photo
    title      TEXT NOT NULL,
    url        TEXT NOT NULL,                -- для photo может быть пустой
    descr      TEXT,                         -- что сделать (для заданий с фото-доказательством)
    chat_id    INTEGER,                      -- канал для проверки подписки
    reward     INTEGER NOT NULL,
    max_done   INTEGER NOT NULL DEFAULT 0,   -- 0 - без ограничения
    done       INTEGER NOT NULL DEFAULT 0,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS task_done (
    task_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    at      INTEGER NOT NULL,
    PRIMARY KEY (task_id, user_id)
);
CREATE TABLE IF NOT EXISTS ledger (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    delta   INTEGER NOT NULL,
    reason  TEXT,
    at      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS shop (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,                -- gift | nft
    gift_id    TEXT,
    title      TEXT NOT NULL,
    price      INTEGER NOT NULL,             -- в баллах
    stars      INTEGER NOT NULL DEFAULT 0,   -- сколько звёзд стоит релееру
    item       TEXT,                         -- JSON НФТ
    stock      INTEGER NOT NULL DEFAULT -1,  -- -1 - без ограничения
    sold       INTEGER NOT NULL DEFAULT 0,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    shop_id INTEGER NOT NULL,
    price   INTEGER NOT NULL,
    status  TEXT NOT NULL,                   -- sending | sent | unclear | refunded
    error   TEXT,
    at      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS proofs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    file_id     TEXT NOT NULL,           -- первое фото-доказательство
    files       TEXT,                    -- JSON: все фото (до 10)
    status      TEXT NOT NULL,           -- pending | approved | rejected
    at          INTEGER NOT NULL,
    reviewed_by INTEGER,
    reviewed_at INTEGER,
    reason      TEXT                     -- причина отказа (её видит человек)
);
CREATE INDEX IF NOT EXISTS proofs_status ON proofs(status, id);
CREATE TABLE IF NOT EXISTS broadcasts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  INTEGER NOT NULL,
    owner_id    INTEGER,
    from_chat   INTEGER NOT NULL,        -- откуда копировать сообщение (личка владельца)
    message_id  INTEGER NOT NULL,
    button_text TEXT,
    button_url  TEXT,
    audience    TEXT NOT NULL,           -- all | active | balance
    status      TEXT NOT NULL,           -- running | done | stopped
    total       INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS broadcast_users (
    broadcast_id INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    status       TEXT NOT NULL,          -- wait | sending | sent | blocked | failed | unclear
    PRIMARY KEY (broadcast_id, user_id)
);
CREATE INDEX IF NOT EXISTS broadcast_users_wait ON broadcast_users(broadcast_id, status, user_id);
CREATE TABLE IF NOT EXISTS gate_done (
    user_id INTEGER NOT NULL,
    item    TEXT NOT NULL,               -- условие «запустить бота» без проверки: bot:<username>
    at      INTEGER NOT NULL,
    PRIMARY KEY (user_id, item)
);
CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    INTEGER NOT NULL,
    owner_id      INTEGER,
    from_chat     INTEGER NOT NULL,      -- откуда копировать (личка владельца)
    message_id    INTEGER NOT NULL,
    chat_id       INTEGER NOT NULL,      -- канал
    chat_title    TEXT,
    chat_username TEXT,
    buttons       TEXT,                  -- JSON: ряды кнопок-ссылок
    publish_at    INTEGER,               -- NULL - сразу
    status        TEXT NOT NULL,         -- scheduled | posting | posted | failed | cancelled
    posted_id     INTEGER,
    posted_at     INTEGER,
    error         TEXT,
    kind          TEXT                   -- text | photo | video | animation | other: что можно менять
);
CREATE INDEX IF NOT EXISTS ledger_user ON ledger(user_id, id);
CREATE INDEX IF NOT EXISTS giveaway_users_pos ON giveaway_users(giveaway_id, status, pos);
"""


# колонки, добавленные после первых версий: в старой базе их нет - добавляем
MIGRATIONS = {
    "giveaways": {"items": "TEXT"},
    "giveaway_users": {"item": "TEXT"},
    "tasks": {"descr": "TEXT"},
    "proofs": {"files": "TEXT", "reason": "TEXT"},
    "posts": {"kind": "TEXT"},
    "users": {"ref_reward": "INTEGER", "ref_note": "TEXT", "ref_tries": "INTEGER NOT NULL DEFAULT 0",
              "blocked": "INTEGER NOT NULL DEFAULT 0", "banned": "INTEGER NOT NULL DEFAULT 0", "ban_reason": "TEXT",
              "banned_at": "INTEGER"},
    "raffles": {"prize_kind": "TEXT NOT NULL DEFAULT 'gift'", "items": "TEXT", "seed": "TEXT", "commit_hash": "TEXT",
                "check_url": "TEXT", "draw_log": "TEXT"},
}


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
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in await self.conn.execute_fetchall(f"PRAGMA table_info({table})")}
            for col, decl in cols.items():
                if col not in have:
                    await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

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
