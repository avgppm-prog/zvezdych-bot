"""Страница проверки результатов розыгрыша на telegra.ph (бесплатно, без своего сайта).

Аккаунт Telegraph создаётся один раз, токен хранится в настройках. Большие списки участников режутся на
несколько страниц (у Telegraph ограничение ~64 КБ на страницу), главная страница ссылается на части.
"""
import json
import logging

log = logging.getLogger(__name__)
API = "https://api.telegra.ph/"
TOKEN_KEY = "telegraph_token"
PART = 600                  # участников на одной странице


def p(*children) -> dict:
    return {"tag": "p", "children": [c for c in children if c != ""]}


def h(text: str) -> dict:
    return {"tag": "h4", "children": [text]}


def a(text: str, href: str) -> dict:
    return {"tag": "a", "attrs": {"href": href}, "children": [text]}


def pre(text: str) -> dict:
    return {"tag": "pre", "children": [text]}


def br() -> dict:
    return {"tag": "br"}


def lines(items: list[str]) -> dict:
    """Много строк одним абзацем: компактнее, чем абзац на строку."""
    out = []
    for i, t in enumerate(items):
        if i:
            out.append(br())
        out.append(t)
    return {"tag": "p", "children": out or ["—"]}


class Telegraph:
    def __init__(self, db, post=None):
        self.db = db
        self._post = post            # в тестах - подмена HTTP

    async def call(self, method: str, **params) -> dict:
        if self._post is not None:
            return await self._post(method, params)
        import aiohttp

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
            async with s.post(API + method, data=params) as r:
                res = await r.json(content_type=None)
        if not res.get("ok"):
            raise RuntimeError(f"telegraph {method}: {res.get('error')}")
        return res["result"]

    async def token(self) -> str:
        tok = await self.db.get_setting(TOKEN_KEY, None)
        if not tok:
            res = await self.call("createAccount", short_name="Zvezdych", author_name="Звёздыч")
            tok = res["access_token"]
            await self.db.set_setting(TOKEN_KEY, tok)
        return tok

    async def page(self, title: str, content: list) -> str:
        res = await self.call("createPage", access_token=await self.token(), title=title[:256],
                              author_name="Звёздыч — розыгрыши", content=json.dumps(content, ensure_ascii=False),
                              return_content="false")
        return res["url"]

    async def publish(self, title: str, head: list, member_lines: list[str]) -> str:
        """Главная страница (head + участники или ссылки на части списка участников)."""
        if len(member_lines) <= PART:
            return await self.page(title, head + [h(f"Участники ({len(member_lines)})"), lines(member_lines)])
        links = []
        for i in range(0, len(member_lines), PART):
            chunk = member_lines[i:i + PART]
            url = await self.page(f"{title} — участники {i + 1}–{i + len(chunk)}", [lines(chunk)])
            links += [a(f"Участники {i + 1}–{i + len(chunk)}", url), br()]
        return await self.page(title, head + [h(f"Участники ({len(member_lines)})"), {"tag": "p", "children": links}])
