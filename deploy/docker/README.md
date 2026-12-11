# Установка и обслуживание бота на VPS

## Что подготовить

- VPS с Ubuntu 24.04 или 26.04, amd64 или arm64, SSH и доступом `sudo` или `root`.
- HTTPS-домен. DNS должен вести на VPS. Для автоматического выпуска сертификата
  Caddy порты 80 и 443 должны быть доступны извне.
- Токен бота из `@BotFather`, Telegram ID администратора и короткое имя Mini App.
  При подключении существующей базы используйте токен того же бота.

### Как узнать Telegram ID

Для нового бота нажмите **Start** в личном чате с ним до запуска установки.
На VPS выполните команду ниже. Она скрытно спросит токен, запросит сообщения
вашего бота у Telegram и выведет ID отправителя `/start`.

```bash
python3 - <<'PYTHON'
import json
import re
from getpass import getpass
from urllib.request import urlopen

token = getpass("Токен нового бота: ").strip()
if not re.fullmatch(r"[1-9][0-9]+:[A-Za-z0-9_-]+", token):
    raise SystemExit("Вставьте токен целиком.")
try:
    with urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10) as response:
        result = json.load(response)
except (OSError, ValueError):
    raise SystemExit("Telegram не ответил. Проверьте токен и доступ к api.telegram.org.") from None
if not result.get("ok"):
    raise SystemExit("Telegram отклонил запрос. Проверьте токен нового бота.")
users = set()
for update in result["result"]:
    message = update.get("message", {})
    if message.get("chat", {}).get("type") == "private" and message.get("text") == "/start":
        user = message.get("from", {})
        if "id" in user:
            users.add((user["id"], user.get("first_name", "")))
for user_id, name in sorted(users):
    print(f"{user_id}  {name}")
if not users:
    print("Откройте личный чат с новым ботом, отправьте /start и повторите команду.")
PYTHON
```

Команда рассчитана на нового бота до запуска контейнера и настройки webhook.
[Telegram Bot API getUpdates](https://core.telegram.org/bots/api#getupdates)

## Интерактивная установка

Запустите [команду из корневого README](../../README.md#установить-через-docker)
в SSH-сессии самого VPS. Архив из публичного релиза содержит установщик
и готовый Docker-образ.

Перед действиями установщик перечислит обнаруженные Docker, Compose,
Caddy, пользователя `tasks-bot`, базу и настройки. Для проверки без установки
замените конец команды на `| bash -s -- --check`.

Установщик использует существующего пользователя `tasks-bot` и SQLite
в `/var/lib/tasks-bot`. На новом VPS он создаст пользователя, каталог данных
и пустую базу. При отсутствии Docker он до установки пакетов запишет
[daemon.json](daemon.json). Установленный Docker используется с его текущим
конфигом. Бот слушает `127.0.0.1:8904`.

Установщик остановится, если порт бота занят или прежняя служба бота
работает либо включена в автозапуск. Перед переносом существующего бота
сделайте [снимок базы](#снимок-базы) и остановите прежнюю службу.

## Прокси и HTTPS

Если Caddy отсутствует и порты 80 и 443 свободны, установщик установит Caddy
и настроит HTTPS для указанного домена. Если Caddy уже работает, используется
его текущая конфигурация. Добавьте этот маршрут в блок нужного домена, если его там ещё нет.

~~~caddyfile
redir /tasks /tasks/ 308
handle_path /tasks/* {
    reverse_proxy 127.0.0.1:8904
}
~~~

`handle_path` срезает префикс `/tasks`. Проверьте конфигурацию перед перечитыванием.
[Документация Caddy](https://caddyserver.com/docs/caddyfile/directives/handle_path)

~~~bash
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile &&
  sudo systemctl reload caddy
~~~

## Первый запуск

1. В `@BotFather` зарегистрируйте прямую ссылку Mini App через **Mini Apps →
   Direct Links** или `/newapp`. Укажите адрес вроде
   `https://tasks.example.org/tasks/` со своим доменом. Короткое имя должно
   совпасть с введённым при установке, например `tasks`.
   [Прямые ссылки Telegram Mini Apps](https://core.telegram.org/bots/webapps#direct-link-mini-apps)
2. Откройте личный чат с ботом от аккаунта с ID, который указали при
   установке. Отправьте `/start` и при первом входе выберите рабочую роль.
3. Откройте Mini App кнопкой **«Задачи»**. Создайте тестовую задачу и
   закройте её с отчётом.

Для работы в группе разрешите добавление бота в `@BotFather`, дайте боту
права на удаление и закрепление сообщений и выполните `/bindgroup`.
[Настройка рабочей группы](../../ADMIN.md#группа-задач)

## Состояние экземпляра и диагностика

| Что | Где |
| --- | --- |
| Compose и выбранный образ | `/opt/tasks-bot-docker/compose.yml` и `/opt/tasks-bot-docker/.env` |
| Настройки и токен | `/etc/tasks-bot/tasks.env`, доступ к файлу у root |
| Рабочая SQLite | `/var/lib/tasks-bot/tasks.db` |
| Плановые копии | `/var/lib/tasks-bot/backups/` |
| Снимки перед обновлением и ручные копии | `/var/lib/tasks-bot/deploy-backups/` |

~~~bash
cd /opt/tasks-bot-docker
sudo docker compose ps
sudo docker compose logs --tail 100 app
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8904/
curl -sS -o /dev/null -w '%{http_code}\n' https://tasks.example.org/tasks/
curl -sS -o /dev/null -w '%{http_code}\n' https://tasks.example.org/tasks/api/me
~~~

Подставьте свой домен. Страницы Mini App должны вернуть `200`, API без
подписи Telegram — `401`. Если локальная страница возвращает `200`, а
публичная — `404` или `502`, сверьте [маршрут Caddy](#прокси-и-https).
Проверьте доступ к задачам из Mini App в Telegram.

## Снимок базы

Сделайте проверенный снимок SQLite. Снимок сохраняется рядом с плановыми
резервными копиями. Контейнер будет работать с исходной базой.

~~~bash
sudo -u tasks-bot test -s /var/lib/tasks-bot/tasks.db &&
  sudo -u tasks-bot python3 - <<'PY'
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import mkstemp

data = Path("/var/lib/tasks-bot")
directory = data / "deploy-backups"
directory.mkdir(mode=0o700, exist_ok=True)
fd, filename = mkstemp(prefix="before-docker-", suffix=".db", dir=directory)
os.close(fd)
snapshot = Path(filename)
try:
    with closing(sqlite3.connect((data / "tasks.db").as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
            if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Снимок не прошёл проверку SQLite")
except Exception:
    snapshot.unlink()
    raise
print(snapshot)
PY
~~~

## Обновление

В SSH-сессии VPS выполните одну команду с учётной записи, у которой есть
доступ `sudo`.

~~~bash
curl -fsSL https://raw.githubusercontent.com/mrdmitry1000/telegram-tasks-bot/main/install.sh | bash -s -- --update
~~~

Раз в сутки бот проверяет публичные GitHub Releases. О каждом новом релизе
он отправляет действующим администраторам личное сообщение со ссылками на
релиз и инструкцию. Администратор запускает обновление в удобное время.

Установщик проверяет и загружает образ до остановки бота, сохраняет снимок
SQLite и параметры запуска, затем перезапускает только контейнер `app` и
проверяет Mini App по HTTPS. Токен берётся из существующего `tasks.env`.
Обновляется образ. Настройки Compose, Docker и действующего HTTPS-прокси
сохраняются.

При сбое установщик пытается вернуть прежний контейнер с рабочей базой.
Снимок остаётся в `/var/lib/tasks-bot/deploy-backups/`. Если прежняя версия
не может открыть базу после изменения схемы, используйте
[восстановление из снимка](#восстановление).

## Смена токена

При смене токена получите новый токен **для того же бота** в `@BotFather`.
Измените `TASKS_BOT_TOKEN` через `sudoedit /etc/tasks-bot/tasks.env` и
пересоздайте контейнер.

~~~bash
cd /opt/tasks-bot-docker
sudo docker compose up -d --force-recreate --pull never --wait
~~~

## Восстановление

1. В `/opt/tasks-bot-docker` остановите контейнер командой
   `sudo docker compose stop app`.
2. Перенесите текущие `tasks.db`, `tasks.db-wal` и `tasks.db-shm`, если они
   есть, в отдельный каталог. Оставьте их вместе как копию перед
   восстановлением.
3. Поместите проверенный снимок на место `/var/lib/tasks-bot/tasks.db`
   с владельцем `tasks-bot` и правами `0600`. Используйте прежнего бота
   из BotFather для доступа к Telegram-вложениям.
4. Запустите контейнер командой `sudo docker compose up -d --pull never --wait`
   и проверьте задачи и отчёты в Mini App. В базе будут данные на момент снимка.

Корневой `docker-compose.yml` служит для локального запуска. Конфигурация
контейнера на VPS находится в `/opt/tasks-bot-docker`.
