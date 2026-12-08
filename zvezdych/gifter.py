"""Релеер - Telegram-аккаунт, который покупает подарки за свои звёзды и дарит их победителям чат-дропа.

Вход делается один раз на сервере скриптом scripts/login.py (номер, код, облачный пароль - не печатаются и не
сохраняются). На сервере остаётся только сессия data/gifter.session. Ключи программы (api_id, api_hash с
my.telegram.org) - в .env (TG_API_ID, TG_API_HASH) или в data/gifter.json (их туда пишет скрипт входа).
"""
import asyncio
import json
import logging
import os
import re
import time

from . import config
from .errors import ApiError

log = logging.getLogger(__name__)

SESSION = config.DATA_DIR / "gifter"        # telethon допишет .session
META = config.DATA_DIR / "gifter.json"
DEVICE = dict(device_model="Zvezdych Server", system_version="Linux", app_version="1.0",
              lang_code="ru", system_lang_code="ru")


def _secret(path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class SendError(Exception):
    """Подарить не получилось.

    kind: wait - Telegram просит подождать (wait секунд); peer - релеер не может найти получателя;
    funds - не хватает звёзд; nft - НФТ нельзя передать (нет на релеере / ещё рано); refused - получатель не принимает подарки; gone - подарка больше нет в продаже;
    account - релеер не подключён; other - всё остальное. unclear=True - ответа нет, подарок мог и уйти.
    """

    def __init__(self, kind: str, text: str, wait: int = 0, unclear: bool = False):
        super().__init__(text)
        self.kind = kind
        self.unclear = unclear
        self.text = text
        self.wait = wait


GENERIC = {"", "BAD_REQUEST", "FORBIDDEN", "UNAUTHORIZED", "FLOOD", "NOT_FOUND", "INTERNAL", "SEE_OTHER",
           "NOT_ACCEPTABLE", "AUTH_RESTART", "TIMEOUT"}


def error_code(e: Exception) -> str:
    """Код ошибки Telegram: PeerIdInvalidError -> PEER_ID_INVALID."""
    msg = str(getattr(e, "message", None) or "").upper()
    name = type(e).__name__
    if msg in GENERIC and name.endswith("Error") and name not in ("RPCError", "BadRequestError", "ForbiddenError"):
        return re.sub(r"(?<!^)(?=[A-Z])", "_", name[:-5]).upper()
    return msg or name.upper()


def unclear(e: Exception) -> bool:
    """Ответа нет или сервер Telegram сломался: неизвестно, выполнен ли запрос."""
    return isinstance(e, (OSError, asyncio.TimeoutError)) or getattr(e, "code", None) in (500, -503)


def send_error(e: Exception) -> SendError:
    if unclear(e):
        return SendError("other", "Telegram не ответил: " + error_code(e), unclear=True)
    code = error_code(e)
    seconds = getattr(e, "seconds", None)
    if isinstance(seconds, int) and seconds > 0 and code.startswith("FLOOD"):
        return SendError("wait", "Telegram просит подождать", wait=seconds)
    if "BALANCE_TOO_LOW" in code:
        return SendError("funds", "Не хватает звёзд на релеере")
    if any(k in code for k in ("PEER_ID_INVALID", "USER_ID_INVALID", "INPUT_USER_DEACTIVATED", "USER_DEACTIVATED")):
        return SendError("peer", "Релеер не может найти получателя")
    if any(k in code for k in ("STARGIFT_NOT_FOUND", "STARGIFT_INVALID", "STARGIFT_SOLD_OUT", "GIFT_SOLD_OUT")):
        return SendError("gone", "Такого подарка больше нет в продаже")
    if "TRANSFER_TOO_EARLY" in code or "TOO_EARLY" in code:
        return SendError("nft", "Этот НФТ пока нельзя передать (Telegram держит его после получения)")
    if any(k in code for k in ("STARGIFT_OWNER_INVALID", "SAVED_ID_EMPTY", "STARGIFT_SLUG_INVALID")):
        return SendError("nft", "НФТ больше нет на релеере")
    if any(k in code for k in ("PRIVACY", "DISALLOWED", "USAGE_LIMITED", "NOT_ACCEPT")):
        return SendError("refused", "Получатель не принимает такие подарки")
    return SendError("other", "Telegram: " + code)


def _ts(value) -> int | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(value.timestamp())
    except (AttributeError, OverflowError, ValueError):
        return None


def has_photo(m) -> bool:
    """В комментарии есть картинка: фото или изображение файлом (стикеры не считаются)."""
    if getattr(m, "photo", None):
        return True
    doc = getattr(m, "document", None)
    return bool(doc and str(getattr(doc, "mime_type", "") or "").startswith("image/") and not getattr(m, "sticker", None))


class Gifter:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.client = None
        self.cache = None
        self.cache_at = 0.0

    def keys(self) -> tuple[int, str] | None:
        meta = self.meta()
        try:
            api_id = int(os.environ.get("TG_API_ID") or meta.get("api_id") or 0)
        except ValueError:
            api_id = 0
        api_hash = (os.environ.get("TG_API_HASH") or meta.get("api_hash") or "").strip()
        return (api_id, api_hash) if api_id and api_hash else None

    def meta(self) -> dict:
        try:
            return json.loads(META.read_text())
        except (OSError, ValueError):
            return {}

    async def _client(self):
        keys = self.keys()
        if not keys:
            raise ApiError("no_keys", "Нет api_id / api_hash - запустите scripts/login.py")
        try:
            from telethon import TelegramClient
        except ImportError:
            raise ApiError("no_lib", "Не установлена библиотека telethon (pip install -r requirements.txt)")
        if self.client is None:
            SESSION.parent.mkdir(parents=True, exist_ok=True)
            self.client = TelegramClient(str(SESSION), keys[0], keys[1], **DEVICE)
        if not self.client.is_connected():
            await self.client.connect()
        for p in SESSION.parent.glob("gifter.session*"):
            _secret(p)
        return self.client

    async def _ready(self):
        """Клиент подключённого релеера или None."""
        if not self.keys():
            return None
        try:
            client = await self._client()
            if not await client.is_user_authorized():
                return None
        except ApiError:
            return None
        return client

    async def status(self, fresh: bool = False) -> dict:
        """state: ready | none (не вошли) | no_keys | error. Для ready - name, username, stars."""
        if not self.keys():
            return {"state": "no_keys"}
        if not fresh and self.cache and time.time() - self.cache_at < 300:
            return dict(self.cache)
        async with self.lock:
            try:
                client = await self._client()
                if not await client.is_user_authorized():
                    info = {"state": "none"}
                else:
                    from telethon.tl.functions.payments import GetStarsStatusRequest
                    from telethon.tl.types import InputPeerSelf

                    me = await client.get_me()
                    info = {"state": "ready", "id": me.id, "username": me.username,
                            "name": " ".join(x for x in [me.first_name, me.last_name] if x)}
                    try:
                        st = await client(GetStarsStatusRequest(peer=InputPeerSelf()))
                        info["stars"] = int(getattr(st.balance, "amount", 0))
                    except Exception:  # noqa: BLE001
                        pass
            except ApiError as e:
                return {"state": "error", "error": e.message}
            except Exception as e:  # noqa: BLE001
                log.warning("gifter status: %s", type(e).__name__)
                return {"state": "error", "error": "Telegram не ответил, попробуйте позже"}
        self.cache, self.cache_at = info, time.time()
        return dict(info)

    async def _peer(self, client, user_id: int, username: str | None):
        """Получатель: релеер находит человека, если тот у него в кэше, есть username или писал ему."""
        from telethon.tl.types import InputPeerUser

        def flood(e: Exception) -> None:
            if type(e).__name__.startswith("Flood") and isinstance(getattr(e, "seconds", None), int):
                raise SendError("wait", "Telegram просит подождать", wait=e.seconds) from e

        try:
            peer = await client.get_input_entity(user_id)
            if isinstance(peer, InputPeerUser):
                return peer
        except Exception as e:  # noqa: BLE001
            flood(e)
        if username:
            try:
                peer = await client.get_input_entity(username)
                if isinstance(peer, InputPeerUser) and peer.user_id == user_id:
                    return peer
            except Exception as e:  # noqa: BLE001
                flood(e)
        return None

    async def _peer_from_chat(self, client, chat, msg_id: int, user_id: int):
        """Получатель через его сообщение в чате: релеер состоит в чате - Telegram отдаёт автора с доступом."""
        from telethon.tl.types import InputPeerUser

        try:
            msg = await client.get_messages(chat, ids=msg_id)
            if msg is not None and getattr(msg, "sender_id", None) == user_id:
                peer = await client.get_input_entity(user_id)
                if isinstance(peer, InputPeerUser):
                    return peer
        except Exception as e:  # noqa: BLE001
            log.info("peer from chat: %s", type(e).__name__)
        return None

    async def _peer_search(self, client, chat, user_id: int, name: str | None, username: str | None):
        """Получатель через поиск по участникам чата/канала (релеер там состоит или админ) - для победителей
        розыгрыша, которые нажимали кнопку и не писали сообщений."""
        from telethon.tl.types import InputPeerUser

        queries = [q for q in ((name or "").split(" ")[0], username or "") if q] or [""]
        for q in queries:
            try:
                for u in await client.get_participants(chat, search=q, limit=200):
                    if u.id == user_id:
                        peer = await client.get_input_entity(u)
                        if isinstance(peer, InputPeerUser):
                            return peer
            except Exception as e:  # noqa: BLE001
                if type(e).__name__.startswith("Flood") and isinstance(getattr(e, "seconds", None), int):
                    raise SendError("wait", "Telegram просит подождать", wait=e.seconds) from e
                log.info("peer search: %s", type(e).__name__)
                return None
        return None

    async def _resolve(self, client, user_id: int, username: str | None, chat, msg_id: int | None, name: str | None):
        peer = await self._peer(client, user_id, username)
        if peer is None and chat is not None and msg_id:
            peer = await self._peer_from_chat(client, chat, msg_id, user_id)
        if peer is None and chat is not None and not msg_id:
            peer = await self._peer_search(client, chat, user_id, name, username)
        if peer is None:
            raise SendError("peer", "Релеер не может найти получателя (добавьте релеер в чат)")
        return peer

    async def profile(self, user_id: int, username: str | None, name: str | None = None, chat=None) -> dict:
        """Профиль человека глазами релеера: nft - НФТ в профиле, gifts - всего подарков в профиле,
        rating - уровень рейтинга Telegram (None - не показан). Не нашёлся - SendError("peer")."""
        from telethon.tl.functions.payments import GetSavedStarGiftsRequest
        from telethon.tl.functions.users import GetFullUserRequest
        from telethon.tl.types import StarGiftUnique

        async with self.lock:
            client = await self._ready()
            if client is None:
                raise SendError("account", "Релеер не подключён")
            peer = await self._resolve(client, user_id, username, chat, None, name)
            try:
                full = await client(GetFullUserRequest(peer))
                rating = getattr(getattr(full.full_user, "stars_rating", None), "level", None)
                nft, gifts, offset = 0, None, ""
                for _ in range(5):              # до 500 подарков - НФТ считаем по списку
                    res = await client(GetSavedStarGiftsRequest(peer=peer, offset=offset, limit=100))
                    if gifts is None:
                        gifts = int(getattr(res, "count", 0) or 0)
                    nft += sum(1 for sg in res.gifts if isinstance(sg.gift, StarGiftUnique))
                    offset = res.next_offset
                    if not offset or not res.gifts:
                        break
            except SendError:
                raise
            except Exception as e:  # noqa: BLE001
                raise send_error(e) from e
        return {"nft": nft, "gifts": gifts or 0, "rating": rating}

    async def nfts(self) -> list[dict]:
        """НФТ (уникальные подарки) на релеере: slug, title, msg_id, can_transfer_at, transfer_stars."""
        from telethon.tl.functions.payments import GetSavedStarGiftsRequest
        from telethon.tl.types import InputPeerSelf, StarGiftUnique

        async with self.lock:
            client = await self._ready()
            if client is None:
                raise ApiError("account", "Релеер не подключён (scripts/login.py)")
            items, offset = [], ""
            try:
                for _ in range(30):
                    res = await client(GetSavedStarGiftsRequest(peer=InputPeerSelf(), offset=offset, limit=100))
                    for sg in res.gifts:
                        g = sg.gift
                        if not isinstance(g, StarGiftUnique) or not g.slug:
                            continue
                        items.append({"slug": g.slug, "title": f"{g.title} #{g.num}", "msg_id": sg.msg_id,
                                      "can_transfer_at": _ts(getattr(sg, "can_transfer_at", None)),
                                      "fee": int(getattr(sg, "transfer_stars", 0) or 0)})
                    offset = res.next_offset
                    if not offset or not res.gifts:
                        break
            except Exception as e:  # noqa: BLE001
                log.info("nfts: %s", error_code(e))
                raise ApiError("nfts", "Не получилось загрузить НФТ релеера, попробуйте позже")
        return items

    async def transfer(self, item: dict, user_id: int, username: str | None, chat=None, msg_id: int | None = None,
                       name: str | None = None) -> int:
        """Передаёт НФТ релеера человеку. item: slug, msg_id, fee. Возвращает уплаченную комиссию."""
        from telethon.tl.functions.payments import (GetPaymentFormRequest, SendStarsFormRequest,
                                                    TransferStarGiftRequest)
        from telethon.tl.types import InputInvoiceStarGiftTransfer, InputSavedStarGiftSlug, InputSavedStarGiftUser

        async with self.lock:
            client = await self._ready()
            if client is None:
                raise SendError("account", "Релеер не подключён (scripts/login.py)")
            peer = await self._resolve(client, user_id, username, chat, msg_id, name)
            gift = InputSavedStarGiftUser(msg_id=item["msg_id"]) if item.get("msg_id") else \
                InputSavedStarGiftSlug(slug=item["slug"])
            fee = int(item.get("fee") or 0)

            async def paid() -> None:
                invoice = InputInvoiceStarGiftTransfer(stargift=gift, to_id=peer)
                form = await client(GetPaymentFormRequest(invoice=invoice))
                await client(SendStarsFormRequest(form_id=form.form_id, invoice=invoice))

            try:
                if fee > 0:
                    await paid()
                else:
                    try:
                        await client(TransferStarGiftRequest(stargift=gift, to_id=peer))
                        fee = 0
                    except Exception as e:  # noqa: BLE001
                        if "PAYMENT_REQUIRED" not in (getattr(e, "message", None) or str(e)).upper():
                            raise
                        await paid()        # бесплатно нельзя - Telegram берёт комиссию звёздами
            except SendError:
                raise
            except Exception as e:  # noqa: BLE001
                raise send_error(e) from e
        self.cache = None
        return fee

    async def buy_gift(self, gift_id: int, user_id: int, username: str | None, text: str = "",
                       hide_name: bool = False, chat=None, msg_id: int | None = None, name: str | None = None) -> None:
        """Покупает обычный подарок Telegram за звёзды релеера и дарит человеку. Не вышло - SendError."""
        from telethon.tl.functions.payments import GetPaymentFormRequest, SendStarsFormRequest
        from telethon.tl.types import InputInvoiceStarGift, TextWithEntities

        async with self.lock:
            client = await self._ready()
            if client is None:
                raise SendError("account", "Релеер не подключён (scripts/login.py)")
            peer = await self._resolve(client, user_id, username, chat, msg_id, name)
            invoice = InputInvoiceStarGift(
                peer=peer, gift_id=int(gift_id), hide_name=bool(hide_name) or None,
                message=TextWithEntities(text=text[:128], entities=[]) if text else None)
            try:
                form = await client(GetPaymentFormRequest(invoice=invoice))
                await client(SendStarsFormRequest(form_id=form.form_id, invoice=invoice))
            except Exception as e:  # noqa: BLE001
                raise send_error(e) from e
        self.cache = None       # звёзды на релеере изменились

    async def comments(self, peer, post_id: int, limit: int = 20000) -> dict:
        """Кто писал в комментариях к посту канала: {"title", "chat_id", "users": [{user_id, username, name,
        msg_id}]} - уникальные люди в порядке первого комментария. Боты, каналы, удалённые аккаунты и сам релеер
        не попадают. Релеер должен видеть канал (для закрытого - быть подписан)."""
        from telethon.tl.types import User

        async with self.lock:
            client = await self._ready()
            if client is None:
                raise ApiError("account", "Релеер не подключён (scripts/login.py)")
            try:
                entity = await client.get_entity(peer)
            except Exception:  # noqa: BLE001 - закрытый канал не в кэше сессии: подтягиваем диалоги и пробуем снова
                try:
                    await client.get_dialogs(limit=300)
                    entity = await client.get_entity(peer)
                except Exception as e:  # noqa: BLE001
                    log.info("giveaway channel: %s", type(e).__name__)
                    raise ApiError("no_channel", "Релеер не видит этот канал. Для закрытого канала релеер "
                                                 "должен быть на него подписан.")
            users: dict[int, dict] = {}
            chat_id = None
            photos = 0                  # порядок первых комментариев с фото (для «первых» среди «только с фото»)
            try:
                async for m in client.iter_messages(entity, reply_to=post_id, limit=limit, reverse=True):
                    chat_id = m.chat_id
                    s = m.sender
                    if not isinstance(s, User) or s.bot or s.deleted or s.is_self:
                        continue
                    pic = has_photo(m)
                    u = users.get(s.id)
                    if u is None:
                        u = users[s.id] = {"user_id": s.id, "username": s.username, "msg_id": m.id, "photo": False,
                                           "name": " ".join(x for x in [s.first_name, s.last_name] if x) or None}
                    if pic and not u["photo"]:
                        u.update(photo=True, photo_order=photos, photo_msg_id=m.id)
                        photos += 1
            except Exception as e:  # noqa: BLE001
                code = error_code(e)
                if code.startswith("FLOOD"):
                    raise ApiError("wait", f"Telegram просит подождать {getattr(e, 'seconds', '')} сек и "
                                           "попробовать снова")
                log.info("giveaway comments: %s", code)
                raise ApiError("no_comments", "Не получилось прочитать комментарии: нет такого поста или у "
                                              f"него выключены комментарии ({code})")
        return {"title": getattr(entity, "title", "") or "", "chat_id": chat_id, "users": list(users.values())}

    async def close(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass


gifter = Gifter()
