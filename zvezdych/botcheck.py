"""Проверка «запустил ли человек бота» через Bot API этого бота (нужен его токен - бот владельца)."""
import logging

log = logging.getLogger(__name__)


async def call(token: str, method: str, params: dict, api=None) -> dict:
    if api is not None:                      # подмена в тестах
        return await api(token, method, params)
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        async with s.post(f"https://api.telegram.org/bot{token}/{method}", data=params) as r:
            return await r.json(content_type=None)


async def started_bot(token: str, uid: int, api=None) -> bool | None:
    """True - запускал, False - нет (или заблокировал), None - не удалось узнать."""
    try:
        res = await call(token, "getChat", {"chat_id": uid}, api)
    except Exception as e:  # noqa: BLE001
        log.warning("bot check: %s", type(e).__name__)
        return None
    if res.get("ok"):
        return True
    desc = str(res.get("description", "")).lower()
    if "chat not found" in desc or "user not found" in desc or "blocked" in desc:
        return False
    log.warning("bot check: %s", desc[:100])
    return None
