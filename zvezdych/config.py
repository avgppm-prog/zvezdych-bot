"""Настройки из .env (лежит рядом с папкой zvezdych). Пример - .env.example."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"


def _load_env(path: Path) -> None:
    """Простой .env: KEY=value, # - комментарий. Переменные окружения сервера важнее файла."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


_load_env(BASE_DIR / ".env")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
# кто управляет ботом: id Telegram через запятую (узнать свой id - @userinfobot)
OWNER_IDS = [int(x) for x in os.environ.get("OWNER_IDS", "").replace(" ", "").split(",") if x.lstrip("-").isdigit()]
# чат проекта: можно не задавать - привязать командой /bind прямо в чате
CHAT = os.environ.get("CHAT", "").strip()
DB_PATH = DATA_DIR / "zvezdych.db"
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
