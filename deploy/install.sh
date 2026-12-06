#!/usr/bin/env bash
# Установка Звёздыча на сервер (Ubuntu), рядом с Teddy Gifts - отдельная папка, пользователь и служба.
# Запускать от root из /opt/zvezdych:   bash deploy/install.sh
# Повторный запуск безопасен (так же обновляются библиотеки после git pull).
set -euo pipefail
APP=/opt/zvezdych
U=zvezdych
SVC=zvezdych

say(){ printf '\n\033[1;36m▶ %s\033[0m\n' "$*"; }
ok(){ printf '\033[1;32m✓ %s\033[0m\n' "$*"; }
die(){ printf '\033[1;31m✗ %s\033[0m\n' "$*"; exit 1; }

[ "$(id -u)" = 0 ] || die "Запустите от root"
cd "$APP"

say "1/4 Пользователь $U и папки"
id "$U" >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/zvezdych --shell /usr/sbin/nologin "$U"
mkdir -p data venv
# код принадлежит root, бот пишет только в data и venv; .env читает, но не меняет
chown -R "root:$U" "$APP"
chmod -R u=rwX,g=rX,o= "$APP"
chown -R "$U:$U" data venv
ok "готово"

say "2/4 Python-библиотеки"
[ -x venv/bin/python ] || runuser -u "$U" -- env HOME=/var/lib/zvezdych python3 -m venv venv
runuser -u "$U" -- env HOME=/var/lib/zvezdych venv/bin/pip install -q --disable-pip-version-check --upgrade pip
runuser -u "$U" -- env HOME=/var/lib/zvezdych venv/bin/pip install -q --disable-pip-version-check -r requirements.txt
ok "библиотеки установлены"

say "3/4 Настройки (.env)"
if [ ! -s .env ]; then
  read -rp "Токен бота от @BotFather: " TOKEN
  read -rp "Твой Telegram id (несколько - через запятую): " OWNERS
  printf 'BOT_TOKEN=%s\nOWNER_IDS=%s\n' "$TOKEN" "$OWNERS" > .env
fi
grep -qE '^BOT_TOKEN=[0-9]+:' .env || die "В .env нет BOT_TOKEN"
chown "root:$U" .env; chmod 640 .env
ok ".env на месте"

say "4/4 Служба $SVC"
install -m 644 deploy/zvezdych.service "/etc/systemd/system/$SVC.service"
systemctl daemon-reload
systemctl enable --quiet "$SVC"
systemctl restart "$SVC"
sleep 3
systemctl is-active --quiet "$SVC" && ok "Звёздыч запущен" || die "Не запустился: journalctl -u $SVC -n 50"

cat <<TXT

Дальше:
  1) Релеер (аккаунт для призов) - один раз:
       systemctl stop $SVC
       sudo -u $U $APP/venv/bin/python $APP/scripts/login.py
       systemctl start $SVC
  2) Добавь бота в чат проекта админом и напиши в чате /bind. Релеер тоже добавь в чат.
  3) В личке бота: /admin - призы, шансы, лимиты, включить.
Логи: journalctl -u $SVC -f
TXT
