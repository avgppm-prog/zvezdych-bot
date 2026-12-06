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
    funds - не хватает звёзд; refused - получатель не принимает подарки; gone - подарка больше нет в продаже;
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
    if any(k in code for k in ("PRIVACY", "DISALLOWED", "USAGE_LIMITED", "NOT_ACCEPT")):
        return SendError("refused", "Получатель не принимает такие подарки")
    return SendError("other", "Telegram: " + code)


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

    async def buy_gift(self, gift_id: int, user_id: int, username: str | None, text: str = "",
                       hide_name: bool = False, chat=None, msg_id: int | None = None) -> None:
        """Покупает обычный подарок Telegram за звёзды релеера и дарит человеку. Не вышло - SendError."""
        from telethon.tl.functions.payments import GetPaymentFormRequest, SendStarsFormRequest
        from telethon.tl.types import InputInvoiceStarGift, TextWithEntities

        async with self.lock:
            client = await self._ready()
            if client is None:
                raise SendError("account", "Релеер не подключён (scripts/login.py)")
            peer = await self._peer(client, user_id, username)
            if peer is None and chat is not None and msg_id:
                peer = await self._peer_from_chat(client, chat, msg_id, user_id)
            if peer is None:
                raise SendError("peer", "Релеер не может найти получателя (добавьте релеер в чат)")
            invoice = InputInvoiceStarGift(
                peer=peer, gift_id=int(gift_id), hide_name=bool(hide_name) or None,
                message=TextWithEntities(text=text[:128], entities=[]) if text else None)
            try:
                form = await client(GetPaymentFormRequest(invoice=invoice))
                await client(SendStarsFormRequest(form_id=form.form_id, invoice=invoice))
            except Exception as e:  # noqa: BLE001
                raise send_error(e) from e
        self.cache = None       # звёзды на релеере изменились

    async def close(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass


gifter = Gifter()
