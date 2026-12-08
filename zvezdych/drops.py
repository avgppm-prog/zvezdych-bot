"""Чат-дроп Звёздыча: подарки Telegram за общение в чате проекта.

Каждое «засчитанное» сообщение участника чата - бросок кубика: у каждого приза свой шанс в процентах, шансы
складываются в одну шкалу, остаток - «ничего». Выпал приз - релеер (аккаунт для призов) покупает обычный подарок
Telegram за свои звёзды и дарит его автору сообщения.

Настройки и история - только у владельцев в личке бота (/admin). Сообщения приходят из привязанного чата
(/bind в чате или CHAT в .env).
"""
import asyncio
import hashlib
import html
import logging
import random
import re
import time
from datetime import datetime, timezone

from .errors import ApiError
from .gifter import SendError, gifter

log = logging.getLogger(__name__)

SETTING = "chat_drops"
DEFAULTS = {
    "enabled": False,
    "prizes": [],               # [{gift_id, label, price, chance}]
    "min_len": 5,               # короче - сообщение не участвует
    "count_every": 20,          # сек: от одного человека засчитывается не чаще (флуд не повышает шанс)
    "cooldown": 3600,           # сек: после выигрыша человек ждёт
    "user_day_limit": 1,        # подарков одному человеку в сутки (UTC)
    "day_limit": 20,            # подарков на всех в сутки
    "day_budget": 300,          # звёзд в сутки
    "announce": True,           # написать в чат, кто выиграл
    "hide_name": False,         # подарок без имени отправителя (аккаунта для призов)
    "gift_text": "⭐ Подарок от Звёздыча за активность в чате!",
    "admins_play": False,       # админы чата тоже участвуют (удобно проверить самому)
    # пост в чат о выигрыше: фото, видео или GIF (необязательно, file_id Telegram), текст с {user} и {gift}, кнопка-ссылка
    "post_image": "",
    "post_text": "⭐ {user} выиграл подарок {gift} за сообщение в нашем чате!\n\nОбщайся больше - Звёздыч раздаёт ещё!",
    "post_button": "",
    "post_url": "",             # кнопка показывается, только если заданы и текст, и ссылка
    "post_button_emoji": "",    # премиум-эмодзи на кнопке (id), задаётся командой /dropbutton в боте
    "post_reply": True,         # пост - ответом на сообщение, за которое выпал подарок
    "post_pin": True,           # закреплять пост в чате (бот должен уметь закреплять)
    "post_unpin_old": True,     # при этом откреплять прошлый такой пост
}
POST_FIELDS = ("post_text", "post_button", "post_button_emoji", "post_url")   # их меняет и бот (/droppost)
PIN_KEY = "chat_drops_pinned"
CHAT_KEY = "chat"
REASONS = {
    "off": "чат-дроп выключен", "no_prizes": "нет призов", "admin": "пишет админ чата", "bot": "бот",
    "forward": "пересылка / от канала", "command": "команда", "short": "короткое", "old": "старое сообщение",
    "repeat": "повтор того же текста", "often": "чаще, чем «засчитывать не чаще»", "nothing": "бросок: ничего не выпало",
    "day_limit": "дневной лимит подарков", "budget": "дневной бюджет звёзд", "user_limit": "лимит одному в сутки",
    "cooldown": "пауза после выигрыша", "won": "выиграл",
}
LIVE = ("pending", "sending", "sent", "unclear")    # занимают лимиты и бюджет
MAX_PRIZES = 20


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _int_in(raw, key: str, lo: int, hi: int, label: str) -> int:
    try:
        v = int(float(raw.get(key)))
    except (TypeError, ValueError):
        raise ApiError("invalid", f"{label}: нужно число", 400)
    if not lo <= v <= hi:
        raise ApiError("invalid", f"{label}: от {lo} до {hi}", 400)
    return v


def clean_settings(raw: dict) -> dict:
    """Проверяет настройки из админки. Ошибка - ApiError с понятным текстом."""
    if not isinstance(raw, dict):
        raise ApiError("invalid", "Нужны настройки", 400)
    out = {
        "enabled": bool(raw.get("enabled")),
        "announce": bool(raw.get("announce")),
        "hide_name": bool(raw.get("hide_name")),
        "min_len": _int_in(raw, "min_len", 0, 500, "Мин. длина сообщения"),
        "count_every": _int_in(raw, "count_every", 0, 3600, "Засчитывать не чаще"),
        "cooldown": _int_in(raw, "cooldown", 0, 30 * 86400, "Пауза после выигрыша"),
        "user_day_limit": _int_in(raw, "user_day_limit", 1, 1000, "Подарков одному в сутки"),
        "day_limit": _int_in(raw, "day_limit", 0, 100000, "Подарков на всех в сутки"),
        "day_budget": _int_in(raw, "day_budget", 0, 10_000_000, "Звёзд в сутки"),
        "gift_text": str(raw.get("gift_text") or "").strip()[:128],
        "admins_play": bool(raw.get("admins_play")),
        "post_image": str(raw.get("post_image") or "")[:300],
        "post_text": str(raw.get("post_text") if raw.get("post_text") is not None else DEFAULTS["post_text"]).strip()[:8000],
        "post_button": str(raw.get("post_button") or "").strip()[:40],
        "post_url": str(raw.get("post_url") or "").strip()[:300],
        "post_button_emoji": str(raw.get("post_button_emoji") or "").strip()[:32],
        "post_reply": bool(raw.get("post_reply", True)),
        "post_pin": bool(raw.get("post_pin", True)),
        "post_unpin_old": bool(raw.get("post_unpin_old", True)),
    }
    if out["post_button_emoji"] and not out["post_button_emoji"].isdigit():
        out["post_button_emoji"] = ""
    if len(plain_text(out["post_text"])) > 900:
        raise ApiError("invalid", "Текст поста длиннее 900 символов", 400)
    if out["post_url"] and not out["post_url"].startswith(("https://", "http://", "tg://")):
        raise ApiError("invalid", "Ссылка кнопки должна начинаться с https://", 400)
    prizes, seen, total = [], set(), 0.0
    for p in raw.get("prizes") or []:
        if not isinstance(p, dict):
            continue
        gid = str(p.get("gift_id") or "").strip()
        if not gid.isdigit() or gid in seen:
            raise ApiError("invalid", "Приз без подарка или подарок повторяется", 400)
        try:
            chance = round(float(p.get("chance")), 4)
            price = int(p.get("price"))
        except (TypeError, ValueError):
            raise ApiError("invalid", "Шанс приза - число в процентах", 400)
        if not 0 <= chance <= 100 or price <= 0:
            raise ApiError("invalid", "Шанс приза - от 0 до 100%", 400)
        seen.add(gid)
        total += chance
        prizes.append({"gift_id": gid, "label": str(p.get("label") or "🎁")[:40], "price": price, "chance": chance})
    if len(prizes) > MAX_PRIZES:
        raise ApiError("invalid", f"Не больше {MAX_PRIZES} призов", 400)
    if total > 100 + 1e-9:
        raise ApiError("invalid", f"Сумма шансов {total:g}% - больше 100%", 400)
    out["prizes"] = prizes
    return out


def roll(prizes: list[dict], rng=random) -> dict | None:
    """Один бросок: шансы призов подряд на шкале 0..100, остаток - ничего."""
    r = rng.uniform(0, 100)
    acc = 0.0
    for p in prizes:
        acc += p["chance"]
        if r < acc:
            return p
    return None


# ---------- текст поста: обычный текст + разрешённые теги Telegram (премиум-эмодзи, жирный и т.п.) ----------

TAG = re.compile(r'<tg-emoji emoji-id="\d{1,32}">|</tg-emoji>|</?(?:b|i|u|s|tg-spoiler|blockquote)>'
                 r'|<a href="(?:https?|tg)://[^"<>\s]{1,300}">|</a>')
STYLE = {"bold": "b", "italic": "i", "underline": "u", "strikethrough": "s", "spoiler": "tg-spoiler",
         "blockquote": "blockquote", "expandable_blockquote": "blockquote"}


def split_tags(tpl: str) -> list[tuple[bool, str]]:
    """[(это тег?, кусок)] - всё, что не разрешённый тег, считается текстом."""
    out, pos = [], 0
    for m in TAG.finditer(tpl or ""):
        if m.start() > pos:
            out.append((False, tpl[pos:m.start()]))
        out.append((True, m.group(0)))
        pos = m.end()
    if pos < len(tpl or ""):
        out.append((False, tpl[pos:]))
    return out


def plain_text(tpl: str) -> str:
    """Текст без тегов (премиум-эмодзи остаются обычными эмодзи) - запасной вариант и подсчёт длины."""
    return "".join(part for tag, part in split_tags(tpl) if not tag)


def render_html(tpl: str, subs: dict[str, str]) -> str:
    """Шаблон -> HTML для Telegram: текст экранируется, разрешённые теги остаются, {user}/{gift}/{prize} - готовый HTML."""
    out = []
    for tag, part in split_tags(tpl):
        if tag:
            out.append(part)
            continue
        t = html.escape(part, quote=False)
        for k, v in subs.items():
            t = t.replace("{" + k + "}", v)
        out.append(t)
    return "".join(out)


def entities_to_template(text: str, entities) -> str:
    """Сообщение из Telegram (текст + сущности) -> шаблон поста с тегами: премиум-эмодзи, жирный, курсив, ссылки."""
    raw = (text or "").encode("utf-16-le")
    opens: dict[int, list] = {}
    closes: dict[int, list] = {}
    for e in sorted(entities or [], key=lambda e: (e.offset, -e.length)):
        kind = getattr(e, "type", "")
        kind = getattr(kind, "value", kind)
        if kind == "custom_emoji" and getattr(e, "custom_emoji_id", None):
            o, c = f'<tg-emoji emoji-id="{e.custom_emoji_id}">', "</tg-emoji>"
        elif kind == "text_link" and str(getattr(e, "url", "") or "").startswith(("https://", "http://", "tg://")):
            o, c = f'<a href="{html.escape(e.url)}">', "</a>"
        elif kind in STYLE:
            o, c = f"<{STYLE[kind]}>", f"</{STYLE[kind]}>"
        else:
            continue
        opens.setdefault(e.offset, []).append(o)
        closes.setdefault(e.offset + e.length, []).insert(0, c)
    out, n = [], len(raw) // 2
    for i in range(n + 1):
        out.extend(closes.get(i, []))
        out.extend(opens.get(i, []))
        if i < n:
            out.append(raw[i * 2:i * 2 + 2])
    # байты и теги вперемешку: склеиваем байты подряд и декодируем (суррогатные пары не рвутся - теги на границах символов)
    res, buf = [], b""
    for x in out:
        if isinstance(x, bytes):
            buf += x
        else:
            if buf:
                res.append(buf.decode("utf-16-le", errors="ignore"))
                buf = b""
            res.append(x)
    if buf:
        res.append(buf.decode("utf-16-le", errors="ignore"))
    return "".join(res)


def _hash(text: str) -> str:
    return hashlib.md5(" ".join(text.lower().split()).encode()).hexdigest()


class ChatDrops:
    def __init__(self, db, bot, notifier=None, owner_ids=None):
        self.db = db
        self.bot = bot
        self.notifier = notifier
        self.owner_ids = owner_ids or (lambda: [])
        self.cfg = dict(DEFAULTS)
        self.queue: asyncio.Queue = asyncio.Queue()
        self.counted: dict[int, float] = {}     # user_id -> когда засчитали последнее сообщение
        self.last_hash: dict[int, str] = {}
        self.catalog_cache: list[dict] = []
        self.catalog_at = 0.0
        self.alerted: dict[str, str] = {}       # вид тревоги -> день, когда уже писали владельцам
        self.chat: dict = {}                    # привязанный чат: {"id", "title", "username"}
        self.lock = asyncio.Lock()               # бросок и запись выигрыша - по одному, чтобы не превысить лимиты
        # диагностика для админки: что приходит из чата и почему не участвует (с перезапуска)
        self.stats: dict[str, int] = {}
        self.seen = 0
        self.last_seen = 0
        self.last_reason = ""

    # ---------- настройки ----------

    async def load(self) -> None:
        saved = await self.db.get_setting(SETTING, None)
        cfg = dict(DEFAULTS)
        if isinstance(saved, dict):
            try:
                cfg.update(clean_settings({**DEFAULTS, **saved}))
            except ApiError as e:
                log.warning("chat drops settings ignored: %s", e.message)
        self.cfg = cfg
        chat = await self.db.get_setting(CHAT_KEY, None)
        if isinstance(chat, dict) and chat.get("id"):
            self.chat = chat
        # после перезапуска: «в очереди» - отправим; «отправляется» - неизвестно, ушёл ли подарок
        await self.db.run("UPDATE chat_drops SET status = 'unclear', error = 'Сервер перезапустился во время отправки' "
                          "WHERE status = 'sending'")
        for row in await self.db.all("SELECT id FROM chat_drops WHERE status = 'pending' ORDER BY id"):
            self.queue.put_nowait(row["id"])

    async def save(self, raw: dict) -> dict:
        # текст поста и кнопку админка присылает, только если их правили: иначе сохранение из открытой раньше
        # вкладки затёрло бы то, что задали командой /droppost (с премиум-эмодзи)
        keep = {k: self.cfg.get(k, DEFAULTS[k]) for k in POST_FIELDS if k not in raw}
        cfg = clean_settings({**raw, **keep, "post_image": self.cfg.get("post_image", "")})
        await self.db.set_setting(SETTING, cfg)
        self.cfg = cfg
        log.info("chat drops: %s, %d prizes", "on" if cfg["enabled"] else "off", len(cfg["prizes"]))
        return await self.summary()

    # ---------- каталог подарков Telegram ----------

    async def catalog(self) -> list[dict]:
        if self.catalog_cache and time.time() - self.catalog_at < 600:
            return self.catalog_cache
        try:
            res = await self.bot.get_available_gifts()
        except Exception as e:  # noqa: BLE001
            log.warning("available gifts: %s", type(e).__name__)
            return self.catalog_cache
        items = []
        for g in res.gifts:
            emoji = getattr(getattr(g, "sticker", None), "emoji", None) or "🎁"
            items.append({"id": str(g.id), "emoji": emoji, "price": int(g.star_count),
                          "limited": bool(getattr(g, "total_count", None)),
                          "remaining": getattr(g, "remaining_count", None)})
        items.sort(key=lambda x: (x["price"], x["id"]))
        self.catalog_cache, self.catalog_at = items, time.time()
        return items

    # ---------- сообщения из чата ----------

    def _skip(self, reason: str):
        self.stats[reason] = self.stats.get(reason, 0) + 1
        self.last_reason = reason
        return None

    def _countable(self, message, admin: bool = False) -> tuple[int, str] | None:
        """Можно ли засчитать сообщение: (user_id, текст) или None."""
        cfg = self.cfg
        u = message.from_user
        if not cfg["enabled"]:
            return self._skip("off")
        if not cfg["prizes"]:
            return self._skip("no_prizes")
        if u is None or u.is_bot:
            return self._skip("bot")
        if admin and not cfg.get("admins_play"):
            return self._skip("admin")
        if message.forward_origin or message.via_bot or message.sender_chat:
            return self._skip("forward")
        text = (message.text or message.caption or "").strip()
        if text.startswith("/"):
            return self._skip("command")
        if not text or len(text) < cfg["min_len"]:
            return self._skip("short")
        if time.time() - message.date.timestamp() > 120:     # старые апдейты после простоя не разыгрываем
            return self._skip("old")
        h = _hash(text)
        if self.last_hash.get(u.id) == h:
            return self._skip("repeat")
        self.last_hash[u.id] = h
        now = time.time()
        if now - self.counted.get(u.id, 0) < cfg["count_every"]:
            return self._skip("often")
        self.counted[u.id] = now
        if len(self.counted) > 50000:            # память не растёт бесконечно
            self.counted.clear()
            self.last_hash.clear()
        return u.id, text

    async def on_message(self, message, admin: bool = False) -> None:
        self.seen += 1
        self.last_seen = int(time.time())
        try:
            await self._on_message(message, admin)
        except Exception:  # noqa: BLE001 - чат-дроп не должен мешать модерации
            log.exception("chat drop")

    async def _on_message(self, message, admin: bool = False) -> None:
        got = self._countable(message, admin)
        if not got:
            return
        uid = got[0]
        cfg = self.cfg
        async with self.lock:
            prize = roll(cfg["prizes"])
            if not prize:
                return self._skip("nothing")
            day, now = today(), int(time.time())
            marks = ",".join("?" * len(LIVE))
            total = await self.db.one(
                f"SELECT COUNT(*) n, COALESCE(SUM(price), 0) s FROM chat_drops WHERE day = ? AND status IN ({marks})",
                (day, *LIVE))
            if total["n"] >= cfg["day_limit"]:
                return self._skip("day_limit")
            if total["s"] + prize["price"] > cfg["day_budget"]:
                return self._skip("budget")
            mine = await self.db.one(
                f"SELECT SUM(day = ?) n, MAX(created_at) last FROM chat_drops WHERE user_id = ? AND status IN ({marks})",
                (day, uid, *LIVE))
            if (mine["n"] or 0) >= cfg["user_day_limit"]:
                return self._skip("user_limit")
            if now - (mine["last"] or 0) < cfg["cooldown"]:
                return self._skip("cooldown")
            u = message.from_user
            async with self.db.tx() as tx:
                cur = await tx.run(
                    "INSERT INTO chat_drops(created_at, day, user_id, name, username, gift_id, label, price, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                    (now, day, uid, u.full_name, u.username, prize["gift_id"], prize["label"], prize["price"]))
                drop_id = cur.lastrowid
        self._skip("won")
        log.info("chat drop #%s: %s -> %s", drop_id, uid, prize["label"])
        self.queue.put_nowait((drop_id, message.chat.username or message.chat.id, message.message_id))

    # ---------- отправка ----------

    async def run(self) -> None:
        while True:
            item = await self.queue.get()
            drop_id, chat, msg_id = item if isinstance(item, tuple) else (item, None, None)
            try:
                await self._deliver(drop_id, chat, msg_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("chat drop #%s", drop_id)
                await self._set(drop_id, "unclear", "Сбой при отправке - проверьте вручную")

    async def _set(self, drop_id: int, status: str, error: str | None = None) -> None:
        await self.db.run("UPDATE chat_drops SET status = ?, error = ?, sent_at = ? WHERE id = ?",
                          (status, error, int(time.time()) if status == "sent" else None, drop_id))

    async def _deliver(self, drop_id: int, chat, msg_id: int | None) -> None:
        row = await self.db.one("SELECT * FROM chat_drops WHERE id = ?", (drop_id,))
        if not row or row["status"] != "pending":
            return
        for attempt in range(3):
            await self._set(drop_id, "sending")
            try:
                await gifter.buy_gift(int(row["gift_id"]), row["user_id"], row["username"],
                                      text=self.cfg["gift_text"], hide_name=self.cfg["hide_name"],
                                      chat=chat, msg_id=msg_id)
            except SendError as e:
                if e.unclear:
                    await self._set(drop_id, "unclear", e.text)
                    await self._alert("unclear", f"⚠️ Чат-дроп: не ясно, дошёл ли {row['label']} до "
                                                 f"{html.escape(row['name'] or str(row['user_id']))} - Telegram не ответил. "
                                                 "Проверьте на релеере.")
                    return
                if e.kind == "wait" and e.wait <= 600 and attempt < 2:
                    await self._set(drop_id, "pending")
                    await asyncio.sleep(e.wait + 1)
                    continue
                await self._set(drop_id, "failed", e.text)
                if e.kind in ("funds", "account", "gone"):
                    await self._alert(e.kind, f"⚠️ Чат-дроп: {e.text}. Подарки за общение не выдаются, пока это не "
                                              "исправить (/admin).")
                return
            await self._set(drop_id, "sent")
            await self._announce(row, msg_id)
            return

    async def _post_url(self) -> str:
        return self.cfg.get("post_url") or ""

    def _post_text(self, row: dict, premium: bool = True) -> str:
        if row.get("username"):
            who = "@" + html.escape(row["username"])
        else:
            who = f'<a href="tg://user?id={row["user_id"]}">{html.escape(row.get("name") or "Участник")}</a>'
        label = row.get("label") or "🎁"
        gift = html.escape(label.split()[0] if label.split() else label)
        tpl = self.cfg.get("post_text") or DEFAULTS["post_text"]
        if not premium:
            tpl = plain_text(tpl)
        return render_html(tpl, {"user": who, "gift": gift, "prize": html.escape(label)})

    async def _send_post(self, chat_id, row: dict, reply_to: int | None = None):
        """Пост о выигрыше: фото (если задано) с подписью и кнопкой-ссылкой. Премиум-эмодзи бот может слать, только
        если у владельца бота (кто создал его в @BotFather) есть Telegram Premium. Если Telegram их не принял -
        шлём тот же пост с обычными эмодзи. Возвращает (сообщение, ушёл ли с премиум-эмодзи)."""
        try:
            return await self._send_post_once(chat_id, row, premium=True, reply_to=reply_to), True
        except Exception as e:  # noqa: BLE001
            bad_request = type(e).__name__ == "TelegramBadRequest" or "Bad Request" in str(e)
            if not self._has_premium() or not bad_request:
                raise
            log.info("chat drop post with custom emoji refused: %s", e)
        return await self._send_post_once(chat_id, row, premium=False, reply_to=reply_to), False

    def _has_premium(self) -> bool:
        return bool(self.cfg.get("post_button_emoji")) or any(tag for tag, _ in split_tags(self.cfg.get("post_text") or ""))

    async def _send_post_once(self, chat_id, row: dict, premium: bool, reply_to: int | None = None):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

        text = self._post_text(row, premium)
        kb = None
        url = await self._post_url() if self.cfg.get("post_button") else ""
        if url:
            extra = {"icon_custom_emoji_id": self.cfg["post_button_emoji"]} \
                if premium and self.cfg.get("post_button_emoji") else {}
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=self.cfg["post_button"], url=url,
                                                                             **extra)]])
        # ответом на сообщение победителя; если его уже удалили - просто в чат
        rp = {"reply_parameters": ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)} \
            if reply_to else {}
        img = self.cfg.get("post_image") or ""
        if img:
            from . import media
            return await media.send(self.bot, chat_id, img, text, parse_mode="HTML", reply_markup=kb, **rp)
        return await self.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb,
                                           disable_web_page_preview=True, **rp)

    async def _pin(self, chat_id, msg) -> str | None:
        """Закрепляет пост о выигрыше (без уведомления), прошлый такой пост открепляет. Ошибка - текст для админки."""
        if not self.cfg.get("post_pin") or msg is None:
            return None
        try:
            await self.bot.pin_chat_message(chat_id, msg.message_id, disable_notification=True)
        except Exception as e:  # noqa: BLE001
            log.info("chat drop pin: %s", e)
            return "Бот не смог закрепить пост - дайте ему в чате право «Закреплять сообщения»"
        old = await self.db.get_setting(PIN_KEY, None)
        if self.cfg.get("post_unpin_old") and isinstance(old, dict) and old.get("id") and old.get("id") != msg.message_id:
            try:
                await self.bot.unpin_chat_message(chat_id, message_id=int(old["id"]))
            except Exception as e:  # noqa: BLE001
                log.info("chat drop unpin: %s", e)
        await self.db.set_setting(PIN_KEY, {"chat": str(chat_id), "id": msg.message_id})
        return None

    def _chat_id(self):
        return self.chat.get("id") or None

    async def bind_chat(self, chat_id: int, title: str = "", username: str | None = None) -> None:
        """Привязать чат проекта: из него засчитываются сообщения и туда пишутся посты о выигрыше."""
        self.chat = {"id": chat_id, "title": title or "", "username": username}
        await self.db.set_setting(CHAT_KEY, self.chat)
        log.info("chat drops: chat %s (%s)", chat_id, title)

    async def _announce(self, row: dict, msg_id: int | None = None) -> None:
        if not self.cfg["announce"]:
            return
        chat_id = self._chat_id()
        if not chat_id:
            return
        try:
            msg, _ = await self._send_post(chat_id, row, reply_to=msg_id if self.cfg.get("post_reply") else None)
        except Exception as e:  # noqa: BLE001
            log.info("chat drop announce: %s", type(e).__name__)
            return
        await self._pin(chat_id, msg)

    async def test_post(self, admin: dict) -> dict:
        """Проверка из админки: пост о выигрыше в чат, победитель - сам админ, подарок - первый приз."""
        chat_id = self._chat_id()
        if not chat_id:
            raise ApiError("no_chat", "Чат не привязан: добавьте бота в чат админом и напишите там /bind", 409)
        p = (self.cfg["prizes"] or [{"label": "🧸 15★"}])[0]
        row = {"user_id": admin["id"], "name": admin.get("first_name") or admin.get("name") or "Админ",
               "username": admin.get("username"), "label": p["label"]}
        try:
            msg, premium = await self._send_post(chat_id, row)
        except Exception as e:  # noqa: BLE001
            raise ApiError("send_failed", f"Бот не смог написать в чат: {type(e).__name__}. Он админ чата?", 502)
        return {"ok": True, "plain": self._has_premium() and not premium, "pin_error": await self._pin(chat_id, msg)}

    async def set_image(self, file_id: str) -> None:
        """Фото, видео или GIF поста (см. media.py) - то, что владелец прислал боту."""
        self.cfg = clean_settings({**self.cfg, "post_image": file_id})
        await self.db.set_setting(SETTING, self.cfg)

    # ---------- текст поста и кнопка из бота (так можно вставить премиум-эмодзи) ----------

    async def set_from_bot(self, what: str, text: str, entities) -> dict:
        """/droppost и /dropbutton: владелец пишет боту текст с премиум-эмодзи, сохраняем его с тегами."""
        tpl = entities_to_template(text, entities).strip()
        if what == "button":
            emoji_id = ""
            m = re.match(r'<tg-emoji emoji-id="(\d+)">[^<]*</tg-emoji>\s*', tpl)
            if m:                       # первый премиум-эмодзи - иконка кнопки, остальное - текст
                emoji_id, tpl = m.group(1), tpl[m.end():]
            raw = {**self.cfg, "post_button": plain_text(tpl).strip(), "post_button_emoji": emoji_id}
        else:
            raw = {**self.cfg, "post_text": tpl}
        cfg = clean_settings(raw)
        await self.db.set_setting(SETTING, cfg)
        self.cfg = cfg
        return cfg

    def router(self):
        """Команды владельцам в личке бота: /droppost <текст поста>, /dropbutton <текст кнопки>.
        Можно и ответом на своё сообщение с готовым текстом."""
        from aiogram import F, Router
        from aiogram.filters import Command

        r = Router(name="chat_drops")

        def cut(message, cmd: str):
            src = message.reply_to_message if message.reply_to_message and not (message.text or "").split(maxsplit=1)[1:] \
                else message
            text = src.text if src.text is not None else (src.caption or "")
            ents = list((src.entities if src.text is not None else src.caption_entities) or [])
            if src is message:          # убираем саму команду: смещения сущностей - в UTF-16
                m = re.match(r"/" + cmd + r"(@\w+)?\s*", text)
                skip = len(text[:m.end()].encode("utf-16-le")) // 2 if m else 0
                text = text[m.end():] if m else text
                moved = []
                for e in ents:
                    if e.offset >= skip:
                        moved.append(e.model_copy(update={"offset": e.offset - skip}))
                ents = moved
            return text, ents

        def owner(message) -> bool:
            u = message.from_user
            return bool(u and u.id in set(self.owner_ids()))

        async def handle(message, what: str, cmd: str) -> None:
            text, ents = cut(message, cmd)
            if not text.strip():
                if what == "post":
                    hint = ("Напишите текст поста после команды, например:\n<code>/droppost {user} выиграл {gift}! 😎</code>\n\n"
                            "Премиум-эмодзи, жирный и курсив сохранятся. {user} - победитель, {gift} - подарок, "
                            "{prize} - подарок с ценой. Можно и ответить командой на своё сообщение с готовым текстом.")
                else:
                    hint = ("Напишите текст кнопки после команды, например:\n<code>/dropbutton ⭐ Наш канал</code>\n\n"
                            "Если первым поставить премиум-эмодзи - он станет иконкой кнопки. Ссылку кнопки задайте в /admin → Пост в чат.")
                await message.answer(hint, parse_mode="HTML")
                return
            try:
                await self.set_from_bot(what, text, ents)
            except ApiError as e:
                await message.answer(e.message)
                return
            row = {"user_id": message.from_user.id, "name": message.from_user.first_name,
                   "username": message.from_user.username,
                   "label": (self.cfg["prizes"] or [{"label": "🧸 15★"}])[0]["label"]}
            await message.answer("✅ Сохранил. Так пост будет выглядеть в чате:")
            try:
                _, premium = await self._send_post(message.chat.id, row)
            except Exception as e:  # noqa: BLE001
                await message.answer(f"Не получилось показать пост: {type(e).__name__}")
                return
            if self._has_premium() and not premium:
                await message.answer("⚠️ Telegram не пропустил премиум-эмодзи, пост ушёл с обычными. Бот может слать "
                                     "премиум-эмодзи, только если у владельца бота (аккаунт, создавший его в "
                                     "@BotFather) есть Telegram Premium.")

        @r.message(Command("droppost"), F.chat.type == "private", owner)
        async def drop_post(message) -> None:
            await handle(message, "post", "droppost")

        @r.message(Command("dropbutton"), F.chat.type == "private", owner)
        async def drop_button(message) -> None:
            await handle(message, "button", "dropbutton")

        return r

    async def clear_image(self) -> None:
        self.cfg = {**self.cfg, "post_image": ""}
        await self.db.set_setting(SETTING, self.cfg)

    async def _alert(self, kind: str, text: str) -> None:
        """Пишет владельцам о проблеме - не чаще раза в сутки на каждый вид."""
        if self.alerted.get(kind) == today() or self.notifier is None:
            return
        self.alerted[kind] = today()
        for uid in self.owner_ids():
            try:
                await self.notifier.dm(uid, text)
            except Exception:  # noqa: BLE001
                pass

    # ---------- админка ----------

    async def summary(self) -> dict:
        day = today()
        marks = ",".join("?" * len(LIVE))
        t = await self.db.one(
            f"SELECT COUNT(*) n, COALESCE(SUM(price), 0) s FROM chat_drops WHERE day = ? AND status IN ({marks})",
            (day, *LIVE))
        a = await self.db.one("SELECT COUNT(*) n, COALESCE(SUM(price), 0) s FROM chat_drops WHERE status = 'sent'")
        recent = await self.db.all(
            "SELECT id, created_at, user_id, name, username, label, price, status, error FROM chat_drops "
            "ORDER BY id DESC LIMIT 30")
        top = await self.db.all(
            "SELECT user_id, MAX(name) name, MAX(username) username, COUNT(*) n, SUM(price) s FROM chat_drops "
            "WHERE status = 'sent' GROUP BY user_id ORDER BY n DESC, s DESC LIMIT 10")
        acc = await gifter.status()
        chat = {"title": self.chat.get("title") or "", "ready": bool(self._chat_id())}
        return {
            "settings": self.cfg,
            "catalog": await self.catalog(),
            "account": {k: acc.get(k) for k in ("state", "name", "username", "stars", "error")},
            "chat": chat,
            "today": {"count": t["n"], "stars": t["s"]},
            "total": {"count": a["n"], "stars": a["s"]},
            "recent": recent,
            "top": top,
            "queue": self.queue.qsize(),
            "diag": {"seen": self.seen, "last_seen": self.last_seen, "last_reason": REASONS.get(self.last_reason, ""),
                     "reasons": [{"key": k, "label": REASONS.get(k, k), "n": n}
                                 for k, n in sorted(self.stats.items(), key=lambda x: -x[1])]},
        }
