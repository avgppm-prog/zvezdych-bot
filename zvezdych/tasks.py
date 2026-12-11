"""Задания и баллы: участник в личке бота выполняет задания (подписка на канал, бот-партнёр, ссылка, пригласить
друга), получает баллы ✨ и меняет их в магазине на подарки - их выдаёт релеер через общую очередь раздач.

- Задание с фото-доказательством: человек присылает фото, владельцы принимают или отклоняют его кнопками,
  баллы - только после «Принять».
- Подписку бот проверяет сам (он должен быть админом в канале). Бот-партнёр и ссылку проверить нельзя - они
  засчитываются по кнопке «Проверить», но не раньше чем через несколько секунд после открытия задания.
- Друг засчитывается, когда пришёл по ссылке-приглашению впервые и выполнил своё первое задание (от накруток).
  Можно поставить условия по профилю друга (НФТ, подарки, рейтинг Telegram) и бонусы за «богатый» профиль -
  профиль смотрит релеер.
- Баллы меняются только в одной транзакции (нельзя уйти в минус, нельзя купить последний товар дважды). Если подарок
  отправить не вышло - баллы возвращаются, товар - на склад.
"""
import html
import json
import logging
import re
import time
from urllib.parse import quote

import asyncio

from . import botcheck
from . import giveaways as gw
from .errors import ApiError
from .gifter import SendError, gifter

log = logging.getLogger(__name__)
CFG_KEY = "tasks_cfg"
DEFAULTS = {"ref_reward": 50,
            # кого засчитывать: минимум НФТ / подарков в профиле, минимальный рейтинг (None - не важно)
            "ref_min": {"nft": 0, "gifts": 0, "rating": None},
            # бонусы: [{"kind": nft|gifts|rating, "min": N, "reward": X}] - даётся наибольшая подходящая награда
            "ref_bonus": [],
            # обязательная подписка на вход в бота (меню, задания, магазин); на розыгрыши не действует
            "gate": [],
            # текст, который подставляется при «Отправить другу» (ссылка добавится сама)
            "ref_text": "🎁 Раздают БЕСПЛАТНЫЕ подарки Telegram — мишки, звёзды и даже НФТ! 🧸💎\n"
                        "Я уже забираю — выполняй простые задания и меняй баллы на подарки. "
                        "Заходи по моей ссылке, пока не разобрали 👇"}
REF_KINDS = {"nft": "НФТ в профиле", "gifts": "подарков в профиле", "rating": "рейтинг"}
REF_TRIES = 6                          # столько раз (раз в 10 минут) пробуем посмотреть профиль друга
UNIT = "✨"
KINDS = {"channel": "📢", "bot": "🤖", "link": "🔗", "photo": "📸"}
VISIT_SECONDS = 8
MAX_PROOF_PHOTOS = 10
PROOF_SETTLE = 1.5
REJECT_REASONS = ["Не видно ника", "Не по условию задания", "Фото не подходит / нечитаемо"]                     # альбом приходит пачкой сообщений - ждём, пока все придут                      # бот/ссылка: «Проверить» не раньше чем через столько секунд
MEMBER_OK = ("creator", "administrator", "member")


def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def pts(n: int) -> str:
    return f"{n} {UNIT}"


def needs_profile(cfg: dict) -> bool:
    m = cfg.get("ref_min") or {}
    return bool(m.get("nft") or m.get("gifts") or m.get("rating") is not None or cfg.get("ref_bonus"))


def cond_text(kind: str, n) -> str:
    if kind == "rating":
        return f"рейтинг от {n}"
    return f"от {n} {'НФТ' if kind == 'nft' else 'подарков'} в профиле"


def ref_rules_text(cfg: dict) -> list[str]:
    m = cfg.get("ref_min") or {}
    need = [cond_text(k, m[k]) for k in ("nft", "gifts") if m.get(k)]
    if m.get("rating") is not None:
        need.append(cond_text("rating", m["rating"]))
    out = []
    if need:
        out.append("Засчитываются друзья, у которых " + ", ".join(need) + ".")
    for bn in sorted(cfg.get("ref_bonus") or [], key=lambda x: -x["reward"]):
        out.append(f"Если у друга {cond_text(bn['kind'], bn['min'])} — {pts(bn['reward'])}.")
    return out


def ref_reward_for(cfg: dict, prof: dict | None) -> tuple[int, str]:
    """Награда за друга по его профилю: (баллы, пояснение). prof None - профиль посмотреть не удалось."""
    base = int(cfg.get("ref_reward") or 0)
    if not needs_profile(cfg):
        return base, ""
    if prof is None:
        m = cfg.get("ref_min") or {}
        if m.get("nft") or m.get("gifts") or m.get("rating") is not None:
            return 0, "не удалось посмотреть профиль друга (нет username и его нет в чате проекта)"
        return base, "профиль посмотреть не удалось — без бонусов"

    def value(kind: str) -> int | None:
        return prof.get(kind)

    m = cfg.get("ref_min") or {}
    for kind in ("nft", "gifts"):
        if m.get(kind) and (value(kind) or 0) < m[kind]:
            return 0, f"у друга {value(kind) or 0} {'НФТ' if kind == 'nft' else 'подарков'}, нужно от {m[kind]}"
    if m.get("rating") is not None and (value("rating") is None or value("rating") < m["rating"]):
        return 0, f"рейтинг друга {'скрыт' if value('rating') is None else value('rating')}, нужно от {m['rating']}"
    best, why = base, ""
    for bn in cfg.get("ref_bonus") or []:
        v = value(bn["kind"])
        if v is not None and v >= bn["min"] and bn["reward"] > best:
            best, why = bn["reward"], f"бонус: {cond_text(bn['kind'], bn['min'])}"
    return best, why


class Tasks:
    def __init__(self, db, bot, giveaways: gw.Giveaways, notifier=None, chat_id=lambda: None):
        self.db = db
        self.bot = bot
        self.g = giveaways
        self.notifier = notifier
        self.chat_id = chat_id                    # чат проекта: там релеер ищет покупателей
        self.cfg = dict(DEFAULTS)
        self.opened: dict[tuple[int, int], float] = {}   # (user, task) -> когда открыл задание
        self.username: str | None = None
        self.owner_ids = lambda: []
        self.wait_proof: dict[int, int] = {}     # кто сейчас присылает фото: user -> task
        self.proof_files: dict[int, list[str]] = {}   # собранные фото: user -> file_id
        self.proof_timer: dict[int, asyncio.Task] = {}
        # владелец пишет причину отказа: owner -> (proof, chat, message_id сообщения с кнопками, фото ли, текст)
        self.reject_wait: dict[int, tuple] = {}
        self.banned: set[int] = set()            # забаненные владельцем
        self.ban_told: dict[int, float] = {}     # когда забаненному последний раз ответили (не спамим)
        self.gate_ok: dict[int, float] = {}
        self.gate_seen: dict[int, float] = {}    # когда человеку показали условия (для ботов без проверки)
        self.bot_api = None                      # async f(token, method, params) -> dict; по умолчанию - HTTP      # кто недавно прошёл обязательную подписку (не дёргаем Telegram)
        giveaways.hooks.append(self.on_delivered)

    async def load(self) -> None:
        self.cfg = {**DEFAULTS, **(await self.db.get_setting(CFG_KEY, {}) or {})}
        self.banned = {r["user_id"] for r in await self.db.all("SELECT user_id FROM users WHERE banned = 1")}

    # ---------- баны ----------

    def is_banned(self, uid: int | None) -> bool:
        return uid is not None and uid in self.banned

    async def find_user(self, ref: str) -> dict | None:
        """Человек по id или @username (среди тех, кого бот знает)."""
        ref = (ref or "").strip()
        if re.fullmatch(r"\d{3,20}", ref):
            row = await self.db.one("SELECT * FROM users WHERE user_id = ?", (int(ref),))
            return row or {"user_id": int(ref), "username": None, "name": None}
        name = ref.lstrip("@").removeprefix("https://t.me/").lower()
        return await self.db.one("SELECT * FROM users WHERE lower(username) = ?", (name,))

    async def ban(self, uid: int, reason: str | None, by: int | None = None) -> None:
        """Бан: бот, задания, магазин, розыгрыши, раздачи, чат-дроп и рассылки - без него. Баланс сохраняется."""
        if uid in set(self.owner_ids()):
            raise ApiError("invalid", "Владельца забанить нельзя")
        await self.db.run("INSERT OR IGNORE INTO users(user_id, created_at) VALUES (?, ?)", (uid, int(time.time())))
        await self.db.run("UPDATE users SET banned = 1, ban_reason = ?, banned_at = ? WHERE user_id = ?",
                          ((reason or "")[:200] or None, int(time.time()), uid))
        await self.db.run("UPDATE proofs SET status = 'rejected', reviewed_by = ?, reviewed_at = ? WHERE user_id = ? "
                          "AND status = 'pending'", (by, int(time.time()), uid))
        self.banned.add(uid)
        self.drop_proof(uid)
        log.info("ban %s by %s: %s", uid, by, reason)

    async def unban(self, uid: int) -> bool:
        cur = await self.db.run("UPDATE users SET banned = 0 WHERE user_id = ? AND banned = 1", (uid,))
        self.banned.discard(uid)
        return bool(cur.rowcount)

    async def banned_list(self, limit: int = 30) -> list[dict]:
        return await self.db.all("SELECT * FROM users WHERE banned = 1 ORDER BY banned_at DESC LIMIT ?", (limit,))

    async def tell_banned(self, uid: int, answer) -> None:
        """Ответ забаненному - не чаще раза в час, чтобы не спамить."""
        if time.time() - self.ban_told.get(uid, 0) < 3600:
            return
        self.ban_told[uid] = time.time()
        await answer("⛔ Доступ к боту для тебя закрыт.")

    async def save_cfg(self, **kw) -> None:
        self.cfg.update(kw)
        await self.db.set_setting(CFG_KEY, self.cfg)

    # ---------- участники и баланс ----------

    async def touch(self, user, ref: int | None = None) -> dict:
        """Запомнить человека (при /start). ref - кто пригласил: только для новых и не себя."""
        name = " ".join(x for x in [user.first_name, getattr(user, "last_name", None)] if x) or None
        row = await self.db.one("SELECT * FROM users WHERE user_id = ?", (user.id,))
        if row is None:
            ok_ref = None
            if ref and ref != user.id and await self.db.one("SELECT 1 FROM users WHERE user_id = ?", (ref,)):
                ok_ref = ref
            await self.db.run("INSERT OR IGNORE INTO users(user_id, username, name, ref_by, created_at) "
                              "VALUES (?, ?, ?, ?, ?)", (user.id, user.username, name, ok_ref, int(time.time())))
        else:
            await self.db.run("UPDATE users SET username = ?, name = ?, blocked = 0 WHERE user_id = ?",
                              (user.username, name, user.id))
        return await self.db.one("SELECT * FROM users WHERE user_id = ?", (user.id,))

    async def balance(self, uid: int) -> int:
        row = await self.db.one("SELECT balance FROM users WHERE user_id = ?", (uid,))
        return row["balance"] if row else 0

    async def credit(self, tx, uid: int, delta: int, reason: str) -> None:
        await tx.run("UPDATE users SET balance = balance + ?, earned = earned + ? WHERE user_id = ?",
                     (delta, max(0, delta), uid))
        await tx.run("INSERT INTO ledger(user_id, delta, reason, at) VALUES (?, ?, ?, ?)",
                     (uid, delta, reason, int(time.time())))

    async def adjust(self, uid: int, delta: int, reason: str) -> int:
        """Ручное начисление/списание владельцем. Баланс не уходит в минус."""
        async with self.db.tx() as tx:
            row = await tx.one("SELECT balance FROM users WHERE user_id = ?", (uid,))
            if not row:
                raise ApiError("no_user", "Такой человек ещё не запускал бота")
            delta = max(delta, -row["balance"])
            await self.credit(tx, uid, delta, reason)
        return await self.balance(uid)

    # ---------- обязательная подписка ----------

    async def call_bot_api(self, token: str, method: str, params: dict) -> dict:
        """Запрос к Bot API другого бота (бота-партнёра владельца)."""
        return await botcheck.call(token, method, params, self.bot_api)

    async def started_bot(self, token: str, uid: int) -> bool | None:
        """Запускал ли человек бота с этим токеном: True / False / None - не удалось узнать."""
        return await botcheck.started_bot(token, uid, self.bot_api)

    async def gate_missing(self, uid: int, fresh: bool = False) -> list[dict]:
        """Условия обязательной подписки, которые человек не выполнил. Владельцев не проверяем.
        Каналы - подписка (проверяет бот); боты - запуск: с токеном бота-партнёра проверяем по-настоящему,
        без токена - засчитываем по «Я выполнил» (см. gate_confirm)."""
        channels = self.cfg.get("gate") or []
        if not channels or uid in set(self.owner_ids()):
            return []
        if not fresh and time.time() - self.gate_ok.get(uid, 0) < 600:
            return []
        missing = []
        for ch in channels:
            if ch.get("kind") == "bot":
                if ch.get("token"):
                    ok = await self.started_bot(ch["token"], uid) is not False     # не узнали - не запираем
                else:
                    ok = bool(await self.db.one("SELECT 1 FROM gate_done WHERE user_id = ? AND item = ?",
                                                (uid, ch["key"])))
                if not ok:
                    missing.append(ch)
                continue
            try:
                m = await self.bot.get_chat_member(ch["id"], uid)
                status = getattr(m.status, "value", m.status)
                ok = status in MEMBER_OK or (status == "restricted" and getattr(m, "is_member", False))
            except Exception as e:  # noqa: BLE001 - бот не видит канал: не запираем людей из-за настройки
                log.warning("gate %s: %s", ch.get("id"), type(e).__name__)
                ok = True
            if not ok:
                missing.append(ch)
        if missing:
            self.gate_ok.pop(uid, None)
        else:
            self.gate_ok[uid] = time.time()
        return missing

    async def gate_confirm(self, uid: int, now: float | None = None) -> None:
        """«Я выполнил»: боты без проверки засчитываем, если условия показали хотя бы VISIT_SECONDS назад."""
        now = time.time() if now is None else now
        seen = self.gate_seen.get(uid)
        if seen is None or now - seen < VISIT_SECONDS:
            return
        for ch in self.cfg.get("gate") or []:
            if ch.get("kind") == "bot" and not ch.get("token"):
                await self.db.run("INSERT OR IGNORE INTO gate_done(user_id, item, at) VALUES (?, ?, ?)",
                                  (uid, ch["key"], int(now)))

    def gate_screen(self, missing: list[dict], uid: int | None = None, now: float | None = None):
        if uid is not None:
            self.gate_seen.setdefault(uid, time.time() if now is None else now)
        chans = [c for c in missing if c.get("kind") != "bot"]
        bots = [c for c in missing if c.get("kind") == "bot"]
        need = []
        if chans:
            need.append("подпишись на " + ("канал" if len(chans) == 1 else "каналы"))
        if bots:
            need.append("запусти " + ("бота" if len(bots) == 1 else "ботов"))
        text = ("🔒 <b>Чтобы пользоваться ботом, " + " и ".join(need) + ":</b>\n\n"
                + "\n".join(f"• {esc(c.get('title') or c.get('username'))}" for c in missing)
                + "\n\nПотом нажми «✅ Я выполнил».")
        rows = [[{"text": ("🤖 " if c.get("kind") == "bot" else "📢 ") + f"{c.get('title') or c.get('username')}",
                  "url": c.get("url") or f"https://t.me/{c.get('username')}"}] for c in missing
                if c.get("url") or c.get("username")]
        rows.append([{"text": "✅ Я выполнил", "callback_data": "u:g"}])
        return text, self._kb(rows)

    # ---------- задания ----------

    async def add_task(self, kind: str, title: str, url: str, reward: int, chat_id: int | None = None,
                       max_done: int = 0, descr: str | None = None) -> int:
        if kind not in KINDS:
            raise ApiError("invalid", "Неизвестный тип задания")
        if not 1 <= reward <= 1_000_000:
            raise ApiError("invalid", "Награда - от 1 до 1 000 000")
        if not (kind == "photo" and not url) and not re.match(r"^(https?://|tg://)", url or ""):
            raise ApiError("invalid", "Нужна ссылка https://... или t.me/...")
        cur = await self.db.run("INSERT INTO tasks(kind, title, url, chat_id, reward, max_done, descr, created_at) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (kind, title[:60], url or "", chat_id, reward,
                                                                    max_done, (descr or "")[:1000] or None,
                                                                    int(time.time())))
        return cur.lastrowid

    async def all_tasks(self) -> list[dict]:
        return await self.db.all("SELECT * FROM tasks ORDER BY active DESC, id DESC")

    async def open_tasks(self, uid: int) -> list[dict]:
        """Задания, которые человек ещё не выполнил (и которые не кончились)."""
        return await self.db.all(
            "SELECT * FROM tasks t WHERE active = 1 AND (max_done = 0 OR done < max_done) AND NOT EXISTS "
            "(SELECT 1 FROM task_done d WHERE d.task_id = t.id AND d.user_id = ?) ORDER BY id", (uid,))

    def open(self, uid: int, task_id: int, now: float | None = None) -> None:
        self.opened[(uid, task_id)] = time.time() if now is None else now

    async def check(self, user, task_id: int, now: float | None = None) -> str:
        """Нажали «Проверить». Возвращает текст ответа; при успехе начисляет баллы."""
        now = time.time() if now is None else now
        t = await self.db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not t or not t["active"]:
            return "Это задание больше не доступно"
        if await self.db.one("SELECT 1 FROM task_done WHERE task_id = ? AND user_id = ?", (task_id, user.id)):
            return "✅ Уже выполнено"
        if t["max_done"] and t["done"] >= t["max_done"]:
            return "Это задание уже выполнили максимальное число раз"
        if t["kind"] == "photo":
            return "Для этого задания пришли фото по кнопке «📸 Отправить фото»"
        if t["kind"] == "channel":
            try:
                m = await self.bot.get_chat_member(t["chat_id"], user.id)
                status = getattr(m.status, "value", m.status)
                ok = status in MEMBER_OK or (status == "restricted" and getattr(m, "is_member", False))
            except Exception as e:  # noqa: BLE001
                log.warning("task %s check: %s", task_id, type(e).__name__)
                return "Не получилось проверить подписку, попробуй чуть позже"
            if not ok:
                return "Ты ещё не подписан. Подпишись по кнопке и нажми «Проверить»"
        else:
            started = self.opened.get((user.id, task_id))
            if started is None or now - started < VISIT_SECONDS:
                self.opened.setdefault((user.id, task_id), now)
                return "Сначала открой ссылку и выполни задание, потом нажми «Проверить»"
        if not await self._complete(user.id, t, now):
            return "✅ Уже выполнено"
        self.opened.pop((user.id, task_id), None)
        return f"✅ Задание выполнено! +{pts(t['reward'])}"

    async def _complete(self, uid: int, t: dict, now: float | None = None) -> bool:
        """Засчитать задание: отметка, баллы, награда пригласившему. False - уже было засчитано (или бан)."""
        if self.is_banned(uid):
            return False
        ref_pending = None
        async with self.db.tx() as tx:
            cur = await tx.run("INSERT OR IGNORE INTO task_done(task_id, user_id, at) VALUES (?, ?, ?)",
                               (t["id"], uid, int(now or time.time())))
            if not cur.rowcount:
                return False
            await tx.run("UPDATE tasks SET done = done + 1 WHERE id = ?", (t["id"],))
            await self.credit(tx, uid, t["reward"], f"task:{t['id']}")
            u = await tx.one("SELECT ref_by, ref_paid FROM users WHERE user_id = ?", (uid,))
            if u and u["ref_by"] and not u["ref_paid"]:
                await tx.run("UPDATE users SET ref_paid = 2 WHERE user_id = ?", (uid,))   # ждёт проверки
                ref_pending = uid
        if ref_pending:
            await self.settle_ref(ref_pending)
        return True

    # ---------- фото-доказательства ----------

    async def proof_state(self, uid: int, task_id: int) -> str | None:
        row = await self.db.one("SELECT status FROM proofs WHERE task_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
                                (task_id, uid))
        return row["status"] if row else None

    async def submit_proof(self, user, task_id: int, files) -> str:
        """Человек прислал фото (одно или несколько): в очередь на проверку и владельцам на кнопки."""
        files = [files] if isinstance(files, str) else list(files)[:MAX_PROOF_PHOTOS]
        if not files:
            return "Сначала пришли фото"
        t = await self.db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not t or not t["active"] or t["kind"] != "photo":
            return "Это задание больше не доступно"
        if await self.db.one("SELECT 1 FROM task_done WHERE task_id = ? AND user_id = ?", (task_id, user.id)):
            return "✅ Это задание уже засчитано"
        if t["max_done"] and t["done"] >= t["max_done"]:
            return "Это задание уже выполнили максимальное число раз"
        if await self.proof_state(user.id, task_id) == "pending":
            return "⏳ Твоё фото уже на проверке — дождись решения"
        pid = (await self.db.run("INSERT INTO proofs(task_id, user_id, file_id, files, status, at) VALUES (?, ?, ?, ?, "
                                 "'pending', ?)", (task_id, user.id, files[0], json.dumps(files),
                                                   int(time.time())))).lastrowid
        await self.send_proof(pid)
        return "📨 Фото отправлено на проверку! Баллы придут, как только его примут."

    async def send_proof(self, pid: int, to: list[int] | None = None) -> None:
        p = await self.db.one("SELECT p.*, t.title, t.reward, u.username, u.name FROM proofs p JOIN tasks t ON "
                              "t.id = p.task_id LEFT JOIN users u ON u.user_id = p.user_id WHERE p.id = ?", (pid,))
        if not p:
            return
        who = ("@" + esc(p["username"])) if p["username"] else \
            f'<a href="tg://user?id={p["user_id"]}">{esc(p["name"] or p["user_id"])}</a>'
        files = json.loads(p["files"] or "null") or [p["file_id"]]
        caption = (f"📸 <b>Проверка задания</b> #{pid}\n\n«{esc(p['title'])}» · +{pts(p['reward'])}\n"
                   f"От: {who} (id <code>{p['user_id']}</code>)" + (f"\nФото: {len(files)}" if len(files) > 1 else ""))
        kb = self._kb([[{"text": "✅ Принять", "callback_data": f"pr:a:{pid}"},
                        {"text": "❌ Отклонить", "callback_data": f"pr:r:{pid}"}],
                       [{"text": "🚫 Отклонить и забанить", "callback_data": f"pr:b:{pid}"}]])
        for uid in to or list(self.owner_ids()):
            try:
                if len(files) == 1:
                    await self.bot.send_photo(uid, files[0], caption=caption, parse_mode="HTML", reply_markup=kb)
                else:       # альбом без кнопок (так в Telegram нельзя) + сообщение с кнопками ответом на него
                    from aiogram.types import InputMediaPhoto, ReplyParameters

                    album = await self.bot.send_media_group(uid, [InputMediaPhoto(media=f) for f in files])
                    await self.bot.send_message(uid, caption, parse_mode="HTML", reply_markup=kb,
                                                reply_parameters=ReplyParameters(message_id=album[0].message_id,
                                                                                 allow_sending_without_reply=True))
            except Exception as e:  # noqa: BLE001 - владелец ещё не писал боту
                log.info("proof %s to %s: %s", pid, uid, type(e).__name__)

    async def add_proof_photo(self, message) -> None:
        """Фото от человека, который сдаёт задание: копим (альбом - пачкой), потом одна кнопка «Отправить»."""
        uid = message.from_user.id
        files = self.proof_files.setdefault(uid, [])
        if len(files) >= MAX_PROOF_PHOTOS:
            return
        files.append(message.photo[-1].file_id)
        old = self.proof_timer.get(uid)
        if old and not old.done():
            old.cancel()

        async def later():
            await asyncio.sleep(PROOF_SETTLE)
            n = len(self.proof_files.get(uid) or [])
            more = f" (максимум {MAX_PROOF_PHOTOS})" if n >= MAX_PROOF_PHOTOS else " — можешь прислать ещё"
            await message.answer(f"📎 Фото: {n}{more}. Когда всё готово — отправь на проверку.",
                                 reply_markup=self._kb([[{"text": "✅ Отправить на проверку", "callback_data": "u:ps"}],
                                                        [{"text": "🗑 Начать заново", "callback_data": "u:pc"}]]))
        self.proof_timer[uid] = asyncio.create_task(later())

    def drop_proof(self, uid: int) -> None:
        self.wait_proof.pop(uid, None)
        self.proof_files.pop(uid, None)
        t = self.proof_timer.pop(uid, None)
        if t and not t.done():
            t.cancel()

    async def review(self, pid: int, approve: bool, by: int, reason: str | None = None) -> str:
        """Решение владельца по фото. reason - причина отказа (её увидит человек). Возвращает текст для владельца."""
        reason = (reason or "").strip()[:300] or None
        async with self.db.tx() as tx:
            cur = await tx.run("UPDATE proofs SET status = ?, reviewed_by = ?, reviewed_at = ?, reason = ? WHERE id = ? "
                               "AND status = 'pending'", ("approved" if approve else "rejected", by, int(time.time()),
                                                         None if approve else reason, pid))
            if not cur.rowcount:
                p = await tx.one("SELECT status FROM proofs WHERE id = ?", (pid,))
                return {"approved": "Уже принято", "rejected": "Уже отклонено"}.get((p or {}).get("status"),
                                                                                   "Не найдено")
            p = await tx.one("SELECT * FROM proofs WHERE id = ?", (pid,))
        t = await self.db.one("SELECT * FROM tasks WHERE id = ?", (p["task_id"],))
        if approve:
            if t and await self._complete(p["user_id"], t):
                await self._send(p["user_id"], f"✅ Фото к заданию «{esc(t['title'])}» принято — тебе "
                                               f"+{pts(t['reward'])}!")
            return "✅ Принято"
        await self._send(p["user_id"], f"❌ Фото к заданию «{esc((t or {}).get('title', ''))}» не приняли."
                         + (f"\n<b>Причина:</b> {esc(reason)}" if reason else "")
                         + "\n\nИсправь и пришли новое фото в /tasks.")
        return "❌ Отклонено" + (f": {reason}" if reason else "")

    async def on_review(self, cq) -> None:
        """Кнопки на фото-проверке: принять / отклонить (с причиной) / отклонить и забанить."""
        parts = cq.data.split(":")
        act, pid = parts[1], parts[2]
        if act == "r":          # отказ: сначала спросим причину
            photo = bool(getattr(cq.message, "photo", None))
            self.reject_wait[cq.from_user.id] = (int(pid), cq.message.chat.id, cq.message.message_id, photo,
                                                 (cq.message.caption if photo else cq.message.text) or "")
            kb = self._kb([[{"text": t, "callback_data": f"pr:rq:{pid}:{i}"}] for i, t in enumerate(REJECT_REASONS)]
                          + [[{"text": "Без причины", "callback_data": f"pr:rq:{pid}:-1"}]])
            await cq.message.answer(f"❌ Причина отказа по фото #{pid}? Напиши своими словами или выбери. "
                                    "/cancel — не отклонять.", reply_markup=kb)
            await cq.answer()
            return
        if act == "rq":         # готовая причина или без причины
            i = int(parts[3])
            w = self.reject_wait.pop(cq.from_user.id, None)
            res = await self.review(int(pid), False, cq.from_user.id, REJECT_REASONS[i] if i >= 0 else None)
            await self._mark_proof(w if w and w[0] == int(pid) else None, res)
            try:
                await cq.message.edit_text(f"{esc(res)} (фото #{pid})", reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            await cq.answer(res[:200])
            return
        if act == "b":
            p = await self.db.one("SELECT user_id FROM proofs WHERE id = ?", (int(pid),))
            await self.review(int(pid), False, cq.from_user.id)
            if p:
                await self.ban(p["user_id"], "фото-доказательство", cq.from_user.id)
            res = "🚫 Отклонено, пользователь забанен"
        else:
            res = await self.review(int(pid), act == "a", cq.from_user.id)
        try:
            if getattr(cq.message, "photo", None):
                await cq.message.edit_caption(caption=esc(cq.message.caption or "") + f"\n\n<b>{esc(res)}</b>",
                                              parse_mode="HTML", reply_markup=None)
            else:           # несколько фото: кнопки на отдельном сообщении под альбомом
                await cq.message.edit_text(esc(cq.message.text or "") + f"\n\n<b>{esc(res)}</b>",
                                           parse_mode="HTML", reply_markup=None)
        except Exception:  # noqa: BLE001
            pass
        await cq.answer(res)

    async def on_reject_text(self, message) -> None:
        """Владелец написал причину отказа."""
        w = self.reject_wait.pop(message.from_user.id)
        text = (message.text or "").strip()
        if not text or text.startswith("/cancel"):
            await message.answer(f"Ок, фото #{w[0]} не отклоняю — оно ждёт решения.")
            return
        if text.startswith("/"):
            self.reject_wait[message.from_user.id] = w
            await message.answer("Напиши причину текстом или /cancel.")
            return
        res = await self.review(w[0], False, message.from_user.id, text)
        await self._mark_proof(w, res)
        await message.answer(f"{esc(res)} (фото #{w[0]})", parse_mode="HTML")

    async def _mark_proof(self, w: tuple | None, res: str) -> None:
        """Под сообщением с фото на проверке пишем решение и убираем кнопки."""
        if not w:
            return
        _, chat_id, msg_id, photo, text = w
        try:
            if photo:
                await self.bot.edit_message_caption(chat_id=chat_id, message_id=msg_id, parse_mode="HTML",
                                                    caption=esc(text) + f"\n\n<b>{esc(res)}</b>", reply_markup=None)
            else:
                await self.bot.edit_message_text(esc(text) + f"\n\n<b>{esc(res)}</b>", chat_id=chat_id,
                                                 message_id=msg_id, parse_mode="HTML", reply_markup=None)
        except Exception:  # noqa: BLE001
            pass

    async def pending_proofs(self) -> list[dict]:
        return await self.db.all("SELECT id FROM proofs WHERE status = 'pending' ORDER BY id")

    async def settle_ref(self, friend_id: int) -> None:
        """Друг выполнил первое задание: смотрим его профиль (если есть условия) и платим пригласившему."""
        u = await self.db.one("SELECT * FROM users WHERE user_id = ?", (friend_id,))
        if not u or u["ref_paid"] != 2 or not u["ref_by"]:
            return
        prof = None
        if needs_profile(self.cfg) and not (self.is_banned(friend_id) or self.is_banned(u["ref_by"])):
            try:
                prof = await gifter.profile(friend_id, u["username"], u["name"], chat=self.chat_id())
            except SendError as e:
                if e.kind in ("wait", "account", "other") and u["ref_tries"] + 1 < REF_TRIES:
                    await self.db.run("UPDATE users SET ref_tries = ref_tries + 1 WHERE user_id = ?", (friend_id,))
                    return          # попробуем позже (фоновая проверка раз в 10 минут)
                log.info("ref profile %s: %s", friend_id, e.text)
        reward, why = ref_reward_for(self.cfg, prof)
        if self.is_banned(friend_id) or self.is_banned(u["ref_by"]):
            reward, why = 0, "участник заблокирован"
        async with self.db.tx() as tx:
            cur = await tx.run("UPDATE users SET ref_paid = 1, ref_reward = ?, ref_note = ? WHERE user_id = ? "
                               "AND ref_paid = 2", (reward, why or None, friend_id))
            if not cur.rowcount:
                return
            if reward > 0:
                await self.credit(tx, u["ref_by"], reward, f"ref:{friend_id}")
        who = "@" + esc(u["username"]) if u["username"] else esc(u["name"] or "друг")
        if reward > 0:
            await self._send(u["ref_by"], f"👥 Твой друг {who} выполнил первое задание — тебе +{pts(reward)}!"
                             + (f"\n<i>{esc(why)}</i>" if why else ""))
        else:
            await self._send(u["ref_by"], f"👥 Друг {who} выполнил первое задание, но не подошёл под условия "
                                          f"приглашения: {esc(why)}.")

    async def run(self) -> None:
        """Фон: повторная проверка профилей друзей, которые не удалось посмотреть сразу."""
        while True:
            await asyncio.sleep(600)
            try:
                for row in await self.db.all("SELECT user_id FROM users WHERE ref_paid = 2"):
                    await self.settle_ref(row["user_id"])
            except Exception:  # noqa: BLE001
                log.exception("ref retry")

    # ---------- приглашения ----------

    def ref_link(self, uid: int) -> str:
        return f"https://t.me/{self.username}?start=r{uid}" if self.username else ""

    def share_url(self, uid: int) -> str:
        """Кнопка «Отправить другу»: Telegram откроет выбор чата с готовым текстом и ссылкой."""
        link = self.ref_link(uid)
        text = (self.cfg.get("ref_text") or "").strip()
        return f"https://t.me/share/url?url={quote(link, safe='')}" + (f"&text={quote(text, safe='')}" if text else "")

    async def ref_stats(self, uid: int) -> dict:
        row = await self.db.one("SELECT COUNT(*) n, SUM(ref_paid = 1 AND ref_reward > 0) paid, "
                                "COALESCE(SUM(CASE WHEN ref_paid = 1 THEN ref_reward END), 0) earned "
                                "FROM users WHERE ref_by = ?", (uid,))
        return {"invited": row["n"] or 0, "paid": row["paid"] or 0, "earned": row["earned"] or 0}

    # ---------- магазин ----------

    async def add_item(self, kind: str, title: str, price: int, gift: dict | None = None, item: dict | None = None,
                       stock: int = -1) -> int:
        if not 1 <= price <= 100_000_000:
            raise ApiError("invalid", "Цена - от 1 балла")
        if kind == "nft":
            if await self.db.one("SELECT 1 FROM shop WHERE kind = 'nft' AND active = 1 AND item LIKE ?",
                                 (f'%"slug": "{item["slug"]}"%',)):
                raise ApiError("busy", "Этот НФТ уже в магазине")
            stock = 1
        cur = await self.db.run(
            "INSERT INTO shop(kind, gift_id, title, price, stars, item, stock, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (kind, str(gift["id"]) if gift else None, title[:60], price,
             int(gift["price"]) if gift else int((item or {}).get("fee") or 0),
             json.dumps(item, ensure_ascii=False) if item else None, stock, int(time.time())))
        return cur.lastrowid

    async def items(self, only_active: bool = True) -> list[dict]:
        where = "WHERE active = 1 AND (stock < 0 OR sold < stock)" if only_active else ""
        return await self.db.all(f"SELECT * FROM shop {where} ORDER BY price, id")

    async def buy(self, user, item_id: int) -> int:
        """Списать баллы и поставить подарок в очередь релеера. Возвращает id заказа."""
        async with self.db.tx() as tx:
            it = await tx.one("SELECT * FROM shop WHERE id = ?", (item_id,))
            if not it or not it["active"] or (it["stock"] >= 0 and it["sold"] >= it["stock"]):
                raise ApiError("gone", "Этот подарок закончился")
            cur = await tx.run("UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                               (it["price"], user.id, it["price"]))
            if not cur.rowcount:
                raise ApiError("funds", f"Не хватает баллов: нужно {pts(it['price'])}")
            await tx.run("INSERT INTO ledger(user_id, delta, reason, at) VALUES (?, ?, ?, ?)",
                         (user.id, -it["price"], f"shop:{item_id}", int(time.time())))
            await tx.run("UPDATE shop SET sold = sold + 1 WHERE id = ?", (item_id,))
            oid = (await tx.run("INSERT INTO orders(user_id, shop_id, price, status, at) VALUES (?, ?, ?, 'sending', ?)",
                                (user.id, item_id, it["price"], int(time.time())))).lastrowid
        name = " ".join(x for x in [user.first_name, getattr(user, "last_name", None)] if x) or None
        nft = json.loads(it["item"]) if it["kind"] == "nft" else None
        try:
            await self.g.create({"link": "-", "key": f"shop/{oid}", "title": it["title"], "chat_id": self.chat_id(),
                                 "users": [{"user_id": user.id, "username": user.username, "name": name,
                                            "msg_id": None}],
                                 "count": 1, "mode": "first", "label": it["title"], "items": [nft] if nft else None,
                                 "gift": {"id": it["gift_id"] or "nft", "emoji": "🎁", "price": it["stars"]},
                                 "delay": (3, 6)}, (self.owner_ids() or [None])[0])
        except Exception as e:  # noqa: BLE001
            log.exception("shop order %s", oid)
            await self._refund(oid, f"не удалось поставить в очередь: {type(e).__name__}")
            raise ApiError("error", "Не получилось оформить обмен, баллы вернули")
        return oid

    async def _refund(self, oid: int, error: str) -> None:
        async with self.db.tx() as tx:
            o = await tx.one("SELECT * FROM orders WHERE id = ?", (oid,))
            if not o or o["status"] not in ("sending",):
                return
            await tx.run("UPDATE orders SET status = 'refunded', error = ? WHERE id = ?", (error, oid))
            await tx.run("UPDATE shop SET sold = sold - 1 WHERE id = ?", (o["shop_id"],))
            await tx.run("UPDATE users SET balance = balance + ? WHERE user_id = ?", (o["price"], o["user_id"]))
            await tx.run("INSERT INTO ledger(user_id, delta, reason, at) VALUES (?, ?, ?, ?)",
                         (o["user_id"], o["price"], f"refund:{oid}", int(time.time())))

    async def on_delivered(self, gid: int) -> None:
        """Выдача заказа закончилась: отправлен - сообщаем; не вышло - возвращаем баллы."""
        g = await self.db.one("SELECT * FROM giveaways WHERE id = ?", (gid,))
        key = (g or {}).get("post_key") or ""
        if not key.startswith("shop/"):
            return
        oid = int(key[5:])
        o = await self.db.one("SELECT * FROM orders WHERE id = ?", (oid,))
        u = await self.db.one("SELECT * FROM giveaway_users WHERE giveaway_id = ?", (gid,))
        if not o or o["status"] != "sending":
            return
        status = (u or {}).get("status")
        if status == "sent":
            await self.db.run("UPDATE orders SET status = 'sent' WHERE id = ?", (oid,))
            await self._send(o["user_id"], f"🎁 Подарок «{esc(g['label'])}» отправлен! Загляни в профиль Telegram.")
        elif status == "unclear":
            await self.db.run("UPDATE orders SET status = 'unclear', error = ? WHERE id = ?", (u.get("error"), oid))
            await self._send(o["user_id"], "⏳ Подарок отправлен, но Telegram не подтвердил доставку. Если он не "
                                           "придёт — напиши организатору.")
        else:
            why = (u or {}).get("error") or g.get("error") or "не получилось отправить"
            await self._refund(oid, why)
            hint = ""
            if (u or {}).get("status") == "failed":
                hint = "\nПроверь, что в настройках приватности Telegram разрешено получать подарки, и что у тебя " \
                       "есть username (или ты в чате проекта)."
            await self._send(o["user_id"], f"😔 Подарок «{esc(g['label'])}» отправить не получилось ({esc(why)}). "
                                           f"Баллы вернули на баланс.{hint}")

    async def _send(self, uid: int, text: str) -> None:
        try:
            await self.bot.send_message(uid, text, parse_mode="HTML", disable_web_page_preview=True)
        except Exception as e:  # noqa: BLE001 - человек заблокировал бота
            log.info("tasks dm %s: %s", uid, type(e).__name__)

    async def stats(self) -> dict:
        u = await self.db.one("SELECT COUNT(*) n, COALESCE(SUM(balance), 0) bal, COALESCE(SUM(earned), 0) earned "
                              "FROM users")
        o = await self.db.one("SELECT COUNT(*) n FROM orders WHERE status IN ('sent', 'unclear')")
        return {"users": u["n"], "balance": u["bal"], "earned": u["earned"], "orders": o["n"]}

    async def user_stats(self, now: float | None = None) -> dict:
        """Сколько людей в боте: всего, новые за сутки/неделю/месяц, активные, пришедшие по приглашению."""
        now = int(time.time() if now is None else now)
        day, week, month = now - 86400, now - 7 * 86400, now - 30 * 86400
        u = await self.db.one(
            "SELECT COUNT(*) total, SUM(created_at >= ?) d, SUM(created_at >= ?) w, SUM(created_at >= ?) m, "
            "SUM(ref_by IS NOT NULL) invited, SUM(ref_paid = 1 AND ref_reward > 0) counted, "
            "COALESCE(SUM(balance), 0) balance, COALESCE(SUM(earned), 0) earned FROM users", (day, week, month))
        active = await self.db.one("SELECT COUNT(DISTINCT user_id) n FROM task_done")
        active_w = await self.db.one("SELECT COUNT(DISTINCT user_id) n FROM task_done WHERE at >= ?", (week,))
        raffles = await self.db.one("SELECT COUNT(DISTINCT user_id) n FROM raffle_members")
        orders = await self.db.one("SELECT COUNT(*) n, COALESCE(SUM(price), 0) spent FROM orders "
                                   "WHERE status IN ('sent', 'unclear')")
        return {"total": u["total"] or 0, "day": u["d"] or 0, "week": u["w"] or 0, "month": u["m"] or 0,
                "invited": u["invited"] or 0, "counted": u["counted"] or 0, "balance": u["balance"],
                "earned": u["earned"], "active": active["n"] or 0, "active_week": active_w["n"] or 0,
                "raffles": raffles["n"] or 0, "orders": orders["n"] or 0, "spent": orders["spent"]}

    async def ref_leaders(self, since: int | None = None, limit: int = 10) -> list[dict]:
        """Лидеры по приглашениям: засчитанные друзья (и все пришедшие), заработано на приглашениях.
        since - считать только друзей, пришедших после этого времени."""
        cond, args = ("AND f.created_at >= ?", (since,)) if since else ("", ())
        return await self.db.all(
            f"SELECT f.ref_by user_id, u.username, u.name, COUNT(*) invited, "
            f"SUM(f.ref_paid = 1 AND f.ref_reward > 0) counted, "
            f"COALESCE(SUM(CASE WHEN f.ref_paid = 1 THEN f.ref_reward END), 0) earned "
            f"FROM users f LEFT JOIN users u ON u.user_id = f.ref_by WHERE f.ref_by IS NOT NULL {cond} "
            f"GROUP BY f.ref_by ORDER BY counted DESC, invited DESC, earned DESC LIMIT ?", (*args, limit))

    # ---------- меню участника ----------

    def _kb(self, rows):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(**btn) for btn in row] for row in rows
                                                     if row])

    async def screen_home(self, user) -> tuple[str, object]:
        bal = await self.balance(user.id)
        n = len(await self.open_tasks(user.id))
        text = (f"⭐ <b>Звёздыч</b>\n\nТвой баланс: <b>{pts(bal)}</b>\n\n"
                "Выполняй задания, зови друзей и меняй баллы на подарки Telegram!")
        rows = [[{"text": f"📋 Задания ({n})" if n else "📋 Задания", "callback_data": "u:t"}],
                [{"text": "🛒 Магазин", "callback_data": "u:s"},
                 {"text": "👥 Пригласить друга", "callback_data": "u:r"}]]
        return text, self._kb(rows)

    async def screen_tasks(self, user):
        tasks = await self.open_tasks(user.id)
        if not tasks:
            return ("📋 Заданий пока нет — ты всё выполнил! Загляни позже.",
                    self._kb([[{"text": "← Назад", "callback_data": "u:h"}]]))
        pending = {r["task_id"] for r in await self.db.all("SELECT task_id FROM proofs WHERE user_id = ? AND "
                                                           "status = 'pending'", (user.id,))}
        rows = [[{"text": ("⏳ " if t["id"] in pending else "") + f"{KINDS.get(t['kind'], '•')} {t['title']} · "
                          f"+{pts(t['reward'])}", "callback_data": f"u:t:{t['id']}"}] for t in tasks[:30]]
        rows.append([{"text": "← Назад", "callback_data": "u:h"}])
        return "📋 <b>Задания</b>\n\nВыбери задание, выполни его и нажми «Проверить».", self._kb(rows)

    async def screen_task(self, user, task_id: int):
        t = await self.db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not t or not t["active"]:
            return await self.screen_tasks(user)
        self.open(user.id, task_id)
        if t["kind"] == "photo":
            state = await self.proof_state(user.id, task_id)
            text = (f"📸 <b>{esc(t['title'])}</b>\n\n{esc(t['descr'] or 'Выполни задание и пришли фото-доказательство.')}"
                    f"\n\nНаграда: <b>+{pts(t['reward'])}</b>")
            if state == "pending":
                text += "\n\n⏳ Твоё фото на проверке."
            elif state == "rejected":
                text += "\n\n❌ Прошлое фото не приняли — можно прислать новое."
            rows = [[{"text": "🔗 Открыть", "url": t["url"]}]] if t["url"] else []
            if state != "pending":
                rows.append([{"text": "📸 Отправить фото", "callback_data": f"u:p:{task_id}"}])
            rows.append([{"text": "← К заданиям", "callback_data": "u:t"}])
            return text, self._kb(rows)
        what = {"channel": "Подпишись на канал", "bot": "Запусти бота", "link": "Перейди по ссылке"}[t["kind"]]
        text = f"{KINDS[t['kind']]} <b>{esc(t['title'])}</b>\n\n{what} и нажми «Проверить».\nНаграда: <b>+{pts(t['reward'])}</b>"
        go = {"channel": "📢 Подписаться", "bot": "🤖 Открыть бота", "link": "🔗 Открыть"}[t["kind"]]
        return text, self._kb([[{"text": go, "url": t["url"]}],
                               [{"text": "✅ Проверить", "callback_data": f"u:c:{task_id}"}],
                               [{"text": "← К заданиям", "callback_data": "u:t"}]])

    async def screen_shop(self, user, tab: str | None = None):
        """Магазин с вкладками: g - обычные подарки, n - НФТ."""
        bal = await self.balance(user.id)
        items = await self.items()
        gifts = [it for it in items if it["kind"] == "gift"]
        nfts = [it for it in items if it["kind"] == "nft"]
        if tab not in ("g", "n"):
            tab = "n" if nfts and not gifts else "g"
        shown = gifts if tab == "g" else nfts
        lines = [f"🛒 <b>Магазин</b>\n\nТвой баланс: <b>{pts(bal)}</b>"]
        if not shown:
            lines.append("\n" + ("Обычных подарков пока нет — скоро появятся!" if tab == "g"
                                 else "НФТ пока нет — скоро появятся!"))
        rows = [[{"text": ("✅ " if tab == "g" else "") + f"🎁 Обычные подарки ({len(gifts)})", "callback_data": "u:s:g"},
                 {"text": ("✅ " if tab == "n" else "") + f"💎 НФТ ({len(nfts)})", "callback_data": "u:s:n"}]]
        rows += [[{"text": f"{it['title']} — {pts(it['price'])}" + ("" if bal >= it["price"] else " 🔒"),
                   "callback_data": f"u:b:{it['id']}"}] for it in shown[:30]]
        rows.append([{"text": "← Назад", "callback_data": "u:h"}])
        return "\n".join(lines), self._kb(rows)

    async def screen_ref(self, user):
        st = await self.ref_stats(user.id)
        link = self.ref_link(user.id)
        reward = int(self.cfg.get("ref_reward") or 0)
        bonus = max([bn["reward"] for bn in self.cfg.get("ref_bonus") or []] + [0])
        on = reward > 0 or bonus > 0
        rules = ref_rules_text(self.cfg)
        text = (f"👥 <b>Пригласи друга</b>\n\nОтправь другу свою ссылку. Когда он запустит бота и выполнит первое "
                f"задание, тебе начислятся баллы: <b>+{pts(reward)}</b>"
                + (f" (до {pts(bonus)} с бонусом)" if bonus > reward else "") + ".\n"
                + ("\n" + "\n".join("• " + esc(x) for x in rules) + "\n" if rules else "")
                + f"\nТвоя ссылка:\n<code>{esc(link)}</code>\n\n"
                f"Пришли по ссылке: {st['invited']}, засчитано: {st['paid']}, заработано: {pts(st['earned'])}") \
            if on else "👥 Приглашения друзей сейчас не награждаются."
        rows = [[{"text": "📤 Отправить другу", "url": self.share_url(user.id)}]] if on and link else []
        rows.append([{"text": "← Назад", "callback_data": "u:h"}])
        return text, self._kb(rows)

    async def on_button(self, cq) -> None:
        data, user = cq.data, cq.from_user
        await self.touch(user)
        note, alert = None, False
        if data == "u:g":
            await self.gate_confirm(user.id)
        missing = await self.gate_missing(user.id, fresh=data == "u:g")
        if missing:
            screen = self.gate_screen(missing, user.id)
            if data == "u:g":
                note, alert = "Условия ещё не выполнены — подпишись / запусти бота и нажми ещё раз", True
            data = "-"
        elif data == "u:g":
            self.gate_seen.pop(user.id, None)
            note = "✅ Спасибо, всё выполнено!"
            screen = await self.screen_home(user)
            data = "-"
        if data == "-":
            pass
        elif data == "u:h":
            screen = await self.screen_home(user)
        elif data == "u:t":
            screen = await self.screen_tasks(user)
        elif data.startswith("u:t:"):
            screen = await self.screen_task(user, int(data[4:]))
        elif data.startswith("u:p:"):
            self.drop_proof(user.id)
            self.wait_proof[user.id] = int(data[4:])
            note, alert, screen = (f"📸 Пришли фото-доказательство — одно или несколько (до {MAX_PROOF_PHOTOS}, можно "
                                   "альбомом). Именно фото, не файлом.", True, None)
        elif data == "u:ps":
            task_id, files = self.wait_proof.get(user.id), list(self.proof_files.get(user.id) or [])
            if not task_id or not files:
                note, alert, screen = "Сначала выбери задание и пришли фото", True, await self.screen_tasks(user)
            else:
                self.drop_proof(user.id)
                note, alert = await self.submit_proof(user, task_id, files), True
                screen = await self.screen_tasks(user)
        elif data == "u:pc":
            self.proof_files.pop(user.id, None)
            note, alert, screen = "Фото сброшены — присылай заново", False, None
        elif data.startswith("u:c:"):
            note = await self.check(user, int(data[4:]))
            alert = True
            screen = await self.screen_tasks(user) if note.startswith("✅") else None
        elif data == "u:s" or data.startswith("u:s:"):
            screen = await self.screen_shop(user, data[4:] or None)
        elif data.startswith("u:b:"):
            it = await self.db.one("SELECT * FROM shop WHERE id = ?", (int(data[4:]),))
            if not it:
                screen = await self.screen_shop(user)
            else:
                bal = await self.balance(user.id)
                if bal < it["price"]:
                    note, alert, screen = f"Не хватает баллов: нужно {pts(it['price'])}, у тебя {pts(bal)}", True, None
                else:
                    screen = (f"Обменять <b>{pts(it['price'])}</b> на «{esc(it['title'])}»?\n\nПодарок придёт тебе в "
                              "Telegram от нашего аккаунта для призов.",
                              self._kb([[{"text": "✅ Обменять", "callback_data": f"u:B:{it['id']}"},
                                         {"text": "Отмена", "callback_data": "u:s:" + ("n" if it["kind"] == "nft"
                                                                                         else "g")}]]))
        elif data.startswith("u:B:"):
            try:
                await self.buy(user, int(data[4:]))
                note = "🎁 Готово! Подарок уже в очереди — придёт в течение пары минут."
            except ApiError as e:
                note = e.message
            alert = True
            it = await self.db.one("SELECT kind FROM shop WHERE id = ?", (int(data[4:]),))
            screen = await self.screen_shop(user, "n" if it and it["kind"] == "nft" else "g")
        elif data == "u:r":
            screen = await self.screen_ref(user)
        else:
            screen = await self.screen_home(user)
        if screen is not None:
            try:
                await cq.message.edit_text(screen[0], reply_markup=screen[1], parse_mode="HTML",
                                           disable_web_page_preview=True)
            except Exception as e:  # noqa: BLE001
                if "not modified" not in str(e):
                    await cq.message.answer(screen[0], reply_markup=screen[1], parse_mode="HTML",
                                            disable_web_page_preview=True)
        await cq.answer(note, show_alert=alert)

    async def send_home(self, message, user=None) -> None:
        user = user or message.from_user
        if self.is_banned(user.id):
            await self.tell_banned(user.id, message.answer)
            return
        missing = await self.gate_missing(user.id)
        text, kb = self.gate_screen(missing, user.id) if missing else await self.screen_home(user)
        await message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)

    def router(self, is_owner):
        from aiogram import F, Router
        from aiogram.filters import Command, CommandObject, CommandStart
        from aiogram.types import CallbackQuery, Message

        r = Router(name="tasks")
        private = F.chat.type == "private"

        @r.message(private, lambda m: self.is_banned(getattr(m.from_user, "id", None)))
        async def banned(message: Message) -> None:
            await self.tell_banned(message.from_user.id, message.answer)

        @r.callback_query(lambda cq: self.is_banned(cq.from_user.id) and not is_owner(cq.from_user.id))
        async def banned_button(cq: CallbackQuery) -> None:
            await cq.answer("⛔ Доступ к боту для тебя закрыт.", show_alert=True)

        @r.message(CommandStart(), private, lambda m: not is_owner(m.from_user.id) or
                   bool(re.match(r"^/start\s+r\d+", m.text or "")))
        async def start(message: Message, command: CommandObject) -> None:
            ref = None
            m = re.fullmatch(r"r(\d+)", command.args or "")
            if m:
                ref = int(m.group(1))
            await self.touch(message.from_user, ref)
            await self.send_home(message)

        @r.message(Command("tasks", "menu"), private)
        async def menu(message: Message) -> None:
            self.drop_proof(message.from_user.id)
            await self.touch(message.from_user)
            await self.send_home(message)

        @r.message(private, lambda m: m.from_user.id in self.wait_proof and (m.photo or m.document))
        async def proof(message: Message) -> None:
            if not message.photo:
                await message.answer("Пришли именно фото (не файлом) — или /tasks, чтобы вернуться.")
                return
            if await self.gate_missing(message.from_user.id):
                self.drop_proof(message.from_user.id)
                await self.send_home(message)
                return
            await self.touch(message.from_user)
            await self.add_proof_photo(message)

        @r.callback_query(F.data.startswith("pr:"))
        async def review(cq: CallbackQuery) -> None:
            if not is_owner(cq.from_user.id):
                await cq.answer("Нет доступа")
                return
            await self.on_review(cq)

        @r.message(private, lambda m: is_owner(m.from_user.id) and m.from_user.id in self.reject_wait)
        async def reject_reason(message: Message) -> None:
            await self.on_reject_text(message)

        @r.callback_query(F.data.startswith("u:"))
        async def button(cq: CallbackQuery) -> None:
            try:
                await self.on_button(cq)
            except Exception:  # noqa: BLE001
                log.exception("tasks button")
                await cq.answer("Что-то пошло не так, попробуй ещё раз", show_alert=True)

        return r
