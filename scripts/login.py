"""Вход в релеер - Telegram-аккаунт, с которого Звёздыч дарит подарки победителям.

Запускать на сервере в обычном терминале, от пользователя zvezdych, пока бот ОСТАНОВЛЕН:

    sudo systemctl stop zvezdych
    sudo -u zvezdych /opt/zvezdych/venv/bin/python /opt/zvezdych/scripts/login.py
    sudo systemctl start zvezdych

Скрипт спросит api_id и api_hash (my.telegram.org → API development tools; если их нет в .env), номер телефона,
код из Telegram и облачный пароль, если он есть. Код и пароль не отображаются при вводе и нигде не сохраняются.
На сервере остаётся только сессия data/gifter.session.

Проверить сессию и баланс звёзд без нового входа:  ... login.py --check
"""
import argparse
import asyncio
import getpass
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zvezdych import config  # noqa: E402  (читает .env)
from zvezdych.gifter import DEVICE, META, SESSION  # noqa: E402


def secret_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_conf() -> dict:
    try:
        return json.loads(META.read_text())
    except (OSError, ValueError):
        return {}


def save_conf(conf: dict) -> None:
    META.parent.mkdir(parents=True, exist_ok=True)
    META.write_text(json.dumps(conf, ensure_ascii=False, indent=1))
    secret_file(META)


def ask(prompt: str, hidden: bool = False) -> str:
    while True:
        value = (getpass.getpass(prompt) if hidden else input(prompt)).strip()
        if value:
            return value


async def report(client) -> None:
    from telethon.tl.functions.payments import GetStarsStatusRequest
    from telethon.tl.types import InputPeerSelf

    me = await client.get_me()
    print()
    print(f"Релеер: {me.first_name or ''} {('@' + me.username) if me.username else ''} (id {me.id})")
    try:
        st = await client(GetStarsStatusRequest(peer=InputPeerSelf()))
        print(f"Звёзд на аккаунте: {getattr(st.balance, 'amount', st.balance)}")
    except Exception as e:  # noqa: BLE001
        print(f"Звёзды: не удалось узнать ({type(e).__name__})")
    print("Не забудьте добавить этот аккаунт в чат проекта - так он точно найдёт победителей.")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="только проверить сохранённую сессию, без входа")
    args = ap.parse_args()
    try:
        from telethon import TelegramClient
        from telethon.errors import SessionPasswordNeededError
    except ImportError:
        sys.exit("Нет библиотеки telethon: pip install -r requirements.txt")

    conf = load_conf()
    api_id = os.environ.get("TG_API_ID") or conf.get("api_id")
    api_hash = os.environ.get("TG_API_HASH") or conf.get("api_hash")
    if not (api_id and api_hash):
        if args.check:
            sys.exit("Нет ключей и сессии - запустите скрипт без --check, чтобы войти.")
        print("Нужны api_id и api_hash: https://my.telegram.org → API development tools.")
        api_id = int(ask("api_id: "))
        api_hash = ask("api_hash (не отображается при вводе): ", hidden=True)
        conf.update(api_id=api_id, api_hash=api_hash)
        save_conf(conf)

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(SESSION), int(api_id), api_hash, **DEVICE)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            if args.check:
                sys.exit("Сессия не авторизована - нужен вход (запустите без --check).")
            phone = ask("Номер телефона релеера (в формате +7...): ")
            await client.send_code_request(phone)
            code = ask("Код из Telegram: ", hidden=True)
            try:
                await client.sign_in(phone=phone, code=code)
            except SessionPasswordNeededError:
                pw = ask("Облачный пароль (2FA, не отображается): ", hidden=True)
                await client.sign_in(password=pw)
            conf["logged_in_at"] = time.time()
            save_conf(conf)
            print("\nГотово, вход выполнен.")
        await report(client)
    finally:
        await client.disconnect()
        for p in SESSION.parent.glob("gifter.session*"):
            secret_file(p)


if __name__ == "__main__":
    asyncio.run(main())
