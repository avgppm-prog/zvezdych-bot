"""Медиа к постам: фото, видео или GIF. Хранится одной строкой: file_id (фото, как в старых версиях),
"video:<file_id>" или "animation:<file_id>"."""

KINDS = ("video", "animation")
NAMES = {"photo": "фото", "video": "видео", "animation": "GIF"}


def from_message(message) -> str | None:
    """Медиа из сообщения владельца или None. GIF проверяем раньше документа (у GIF есть и то и другое)."""
    if getattr(message, "photo", None):
        return message.photo[-1].file_id
    if getattr(message, "animation", None):
        return "animation:" + message.animation.file_id
    if getattr(message, "video", None):
        return "video:" + message.video.file_id
    doc = getattr(message, "document", None)
    if doc and str(getattr(doc, "mime_type", "") or "").startswith("video/"):
        return "video:" + doc.file_id         # видео, отправленное файлом
    return None


def split(value: str | None) -> tuple[str | None, str | None]:
    if not value:
        return None, None
    kind, _, fid = value.partition(":")
    if kind in KINDS and fid:
        return kind, fid
    return "photo", value


def name(value: str | None) -> str:
    kind, _ = split(value)
    return NAMES.get(kind, "нет") if kind else "нет"


async def send(bot, chat_id, value: str, caption: str, **kw):
    """Пост с медиа: фото, видео (со звуком, во весь экран) или GIF."""
    kind, fid = split(value)
    if kind == "video":
        return await bot.send_video(chat_id, fid, caption=caption, supports_streaming=True, **kw)
    if kind == "animation":
        return await bot.send_animation(chat_id, fid, caption=caption, **kw)
    return await bot.send_photo(chat_id, fid, caption=caption, **kw)
