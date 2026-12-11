#!/usr/bin/env bash
# Установка на Ubuntu из готового архива или образа GHCR.
set -euo pipefail
umask 077

fail() { printf '%s\n' "$*" >&2; exit 1; }

if [[ "${1:-}" == --help ]]; then
  printf 'Использование: sudo bash %s [--check | образ GHCR с тегом или digest]\n' "$0"
  exit 0
fi
check_only=false
if [[ "${1:-}" == --check ]]; then
  check_only=true
  shift
fi
(( EUID == 0 && $# <= 1 )) || fail 'Запустите установщик через sudo.'
. /etc/os-release
arch=$(dpkg --print-architecture)
[[ $ID == ubuntu && ( $VERSION_ID == 24.04 || $VERSION_ID == 26.04 ) && ( $arch == amd64 || $arch == arm64 ) ]] ||
  fail 'Требуется Ubuntu 24.04 или 26.04 на amd64 или arm64 с systemd.'
[[ -d /run/systemd/system ]] || fail 'На VPS должен работать systemd.'

repo=ghcr.io/mrdmitry1000/telegram-tasks-bot
image=${1:-$repo:stable}
[[ "$image" == "$repo:"* || "$image" == "$repo@sha256:"* ]] || fail "Введите тег или digest образа $repo."
project=/opt/tasks-bot-docker
data=/var/lib/tasks-bot
config=/etc/tasks-bot
caddyfile=/etc/caddy/Caddyfile
for dir in "$project" "$data" "$config"; do
  [[ ! -L "$dir" ]] || fail "Каталог $dir не должен быть символической ссылкой."
done

env_file="$config/tasks.env"
docker_found=false
compose_version=
caddy_found=false
caddy_state=$(systemctl is-active caddy 2>/dev/null || true)
legacy_unit=$(systemctl show -p LoadState --value tasks-bot.service)
web_sockets=$(ss -H -ltn '( sport = :80 or sport = :443 )')
bot_sockets=$(ss -H -ltn 'sport = :8904')

printf 'Проверка VPS %s\n' "$(hostname)"
if command -v docker >/dev/null; then
  docker_found=true
  printf 'Docker уже установлен (%s). Состояние службы: %s.\n' \
    "$(docker --version)" "$(systemctl is-active docker 2>/dev/null || true)"
  if compose_version=$(docker compose version --short 2>/dev/null); then
    printf 'Docker Compose уже установлен (%s).\n' "$compose_version"
  else
    printf 'Docker Compose не найден. Нужен плагин для установленного Docker.\n'
  fi
else
  printf 'Docker и Docker Compose не найдены. Установщик поставит их.\n'
fi
if command -v caddy >/dev/null; then
  caddy_found=true
  printf 'Caddy уже установлен (%s). Состояние службы: %s.\n' "$(caddy version)" "$caddy_state"
  if [[ "$caddy_state" == active ]]; then
    printf 'Используем существующую конфигурацию Caddy. Маршрут /tasks/ проверим после запуска бота.\n'
  fi
elif [[ -e "$caddyfile" || -n "$web_sockets" ]]; then
  printf 'Caddy не найден, но конфигурация или порты 80/443 заняты. Проверьте существующий прокси.\n'
else
  printf 'Caddy не найден, порты 80/443 свободны. Установщик поставит Caddy.\n'
fi
if id tasks-bot >/dev/null 2>&1; then
  printf 'Пользователь tasks-bot уже есть (UID %s, GID %s).\n' "$(id -u tasks-bot)" "$(id -g tasks-bot)"
else
  printf 'Пользователь tasks-bot не найден.\n'
fi
if [[ -f "$data/tasks.db" ]]; then
  printf 'Найдена база %s. Она будет использована при запуске.\n' "$data/tasks.db"
else
  printf 'База не найдена. При установке будет создана новая.\n'
fi
if [[ -f "$env_file" ]]; then
  printf 'Найдены настройки %s. Повторный ввод не нужен.\n' "$env_file"
else
  printf 'Настройки не найдены. Установщик запросит домен и токен бота.\n'
fi
if [[ -f "$project/compose.yml" ]]; then
  printf 'Найдена конфигурация развёртывания %s/compose.yml.\n' "$project"
fi
if [[ "$legacy_unit" != not-found ]]; then
  if systemctl is-active --quiet tasks-bot.service || systemctl is-enabled --quiet tasks-bot.service; then
    printf 'Прежняя служба tasks-bot работает или включена в автозапуск. Отключите её перед установкой.\n'
  else
    printf 'Найдена остановленная служба systemd для tasks-bot.\n'
  fi
fi
if [[ -n "$bot_sockets" ]]; then
  printf 'Порт 8904 занят. Для установки его нужно освободить.\n'
fi
[[ "$check_only" == false ]] || exit 0
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

exec 9>/run/lock/tasks-bot-docker.lock
flock -n 9 || fail 'Установка бота уже идёт.'
if systemctl is-active --quiet tasks-bot.service || systemctl is-enabled --quiet tasks-bot.service ||
   [[ -n $(ss -H -ltn 'sport = :8904') ]]; then
  fail 'Прежняя служба работает или включена в автозапуск либо порт 8904 уже занят.'
fi
if [[ "$docker_found" == true && -z "$compose_version" ]]; then
  fail 'Установите Docker Compose для существующего Docker и повторите.'
fi

caddy_mode=existing
if [[ "$caddy_found" == true ]]; then
  if [[ "$caddy_state" != active ]]; then
    [[ -f "$caddyfile" ]] && grep -Fxq '# Managed by telegram-tasks-bot' "$caddyfile" ||
      fail 'Caddy установлен, но не запущен. Проверьте его службу перед повтором.'
    caddy_mode=managed
  fi
else
  [[ ! -e "$caddyfile" && -z "$web_sockets" ]] ||
    fail 'Порты 80/443 или конфигурация Caddy уже заняты. Проверьте существующий прокси.'
  caddy_mode=new
fi

install -d -m 0700 "$config"
if [[ ! -f "$env_file" ]]; then
  [[ -t 0 ]] || fail 'Для ввода настроек нужна интерактивная SSH-сессия.'
  read -r -p 'HTTPS-домен Mini App: ' domain
  domain_re='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$'
  [[ "${#domain}" -le 253 && "$domain" =~ $domain_re ]] || fail 'Введите доменное имя без https:// и пути.'
  read -r -p 'Telegram ID администратора: ' admin
  [[ "$admin" =~ ^[1-9][0-9]{0,15}$ ]] || fail 'Введите числовой Telegram ID.'
  read -r -p 'Короткое имя Mini App [tasks]: ' app_name
  app_name=${app_name:-tasks}
  [[ "$app_name" =~ ^[a-zA-Z0-9_]{3,30}$ ]] || fail 'Имя Mini App должно содержать 3–30 букв, цифр или подчёркиваний.'
  read -rs -p 'Токен бота из BotFather: ' token
  printf '\n'
  [[ "$token" =~ ^[1-9][0-9]+:[a-zA-Z0-9_-]+$ ]] || fail 'Токен не прошёл проверку формата.'
  temp_file=$(mktemp "$config/.tasks-env.XXXXXX")
  trap 'rm -f -- "$temp_file"' EXIT
  printf '%s\n' "TASKS_BOT_TOKEN=$token" "TASKS_ADMIN_ID=$admin" \
    "TASKS_WEBAPP_URL=https://$domain/tasks/" "TASKS_WEBAPP_NAME=$app_name" \
    "TASKS_DB=$data/tasks.db" "TASKS_BACKUP_DIR=$data/backups" \
    'TASKS_PORT=8904' > "$temp_file"
  unset token
  python3 - "$temp_file" <<'PY'
import json
import sys
from pathlib import Path
from urllib.request import urlopen

line = Path(sys.argv[1]).read_text().splitlines()[0]
token = line.split("=", 1)[1]
try:
    with urlopen(f"https://api.telegram.org/bot{token}/getWebhookInfo", timeout=10) as response:
        result = json.load(response)
except (OSError, ValueError):
    raise SystemExit("Telegram не подтвердил токен. Проверьте токен и доступ к Telegram.")
if not result.get("ok") or result["result"]["url"]:
    raise SystemExit("Для запуска через polling нужен действующий токен без активного webhook.")
PY
  mv -T -- "$temp_file" "$env_file"
  trap - EXIT
fi
[[ ! -L "$env_file" && $(stat -c '%u:%a' "$env_file") == 0:600 ]] ||
  fail "Владельцем $env_file должен быть root, права 0600."
url=$(sed -n 's/^TASKS_WEBAPP_URL=//p' "$env_file")
[[ "$url" =~ ^https://([a-z0-9.-]+)/tasks/$ ]] || fail "Проверьте TASKS_WEBAPP_URL в $env_file."
domain=${BASH_REMATCH[1]}

if ! id tasks-bot >/dev/null 2>&1; then
  [[ ! -e "$data/tasks.db" ]] || fail 'Существующей базе нужен её пользователь tasks-bot.'
  useradd --system --user-group --no-create-home --shell /usr/sbin/nologin tasks-bot
fi
uid=$(id -u tasks-bot)
gid=$(id -g tasks-bot)
install -d -m 0700 -o "$uid" -g "$gid" "$data" "$data/backups"
runuser -u tasks-bot -- test -w "$data" || fail 'Пользователь tasks-bot не может писать в каталог базы.'

unset DOCKER_CONTEXT DOCKER_HOST
docker_local() { docker --host unix:///var/run/docker.sock "$@"; }
if [[ "$docker_found" == false ]]; then
  [[ ! -e /etc/docker/daemon.json ]] || cmp -s "$here/daemon.json" /etc/docker/daemon.json ||
    fail 'Уже есть отличающийся /etc/docker/daemon.json. Проверьте его перед запуском Docker.'
  install -d -m 0755 /etc/docker
  install -m 0644 "$here/daemon.json" /etc/docker/daemon.json
  systemctl mask docker.service docker.socket containerd.service
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends docker.io docker-compose-v2
  dockerd --validate --config-file /etc/docker/daemon.json
  systemctl unmask docker.service docker.socket containerd.service
  systemctl enable --now docker.service
fi
docker_local info >/dev/null && docker_local compose version >/dev/null ||
  fail 'Docker Engine или Compose недоступен. Проверьте их перед повтором.'

if [[ -f "$here/image.ref" && $# == 0 ]]; then
  runtime_image=$(<"$here/image.ref")
  [[ "$runtime_image" =~ ^tasks-bot:[0-9a-f]{40}-(amd64|arm64)$ && "$runtime_image" == *-"$arch" ]] ||
    fail "Архив не подходит для архитектуры $arch."
  printf 'Проверяем образ из установочного архива.\n'
  (cd "$here" && sha256sum --check --strict image.tar.sha256)
  docker_local image load --input "$here/image.tar"
else
  if ! docker_local pull --platform "linux/$arch" "$image"; then
    [[ -t 0 ]] || fail 'Образ недоступен. Войдите в ghcr.io от root и повторите.'
    read -r -p 'Аккаунт GitHub для GHCR [mrdmitry1000]: ' gh_user
    docker_local login ghcr.io -u "${gh_user:-mrdmitry1000}"
    docker_local pull --platform "linux/$arch" "$image"
  fi
  runtime_image=$(docker_local image inspect --format '{{index .RepoDigests 0}}' "$image")
  [[ "$runtime_image" =~ @sha256:[0-9a-f]{64}$ && "$runtime_image" == "$repo@"* ]] ||
    fail 'У скачанного образа не удалось подтвердить digest GHCR.'
fi
[[ $(docker_local image inspect --format '{{.Os}}/{{.Architecture}}' "$runtime_image") == "linux/$arch" ]] ||
  fail "Не найден образ для linux/$arch."

install -d -m 0755 "$project"
install -m 0644 "$here/compose.yml" "$project/compose.yml"
printf 'TASKS_IMAGE=%s\nTASKS_UID=%s\nTASKS_GID=%s\nTASKS_ARCH=%s\n' \
  "$runtime_image" "$uid" "$gid" "$arch" > "$project/.env"
cd "$project"

if [[ "$caddy_mode" == new ]]; then
  [[ ! -e "$caddyfile" && -z $(ss -H -ltn '( sport = :80 or sport = :443 )') ]] ||
    fail 'Пока готовился бот, порты 80/443 или конфигурация Caddy были заняты.'
  systemctl mask caddy.service
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends caddy
  cat > "$caddyfile" <<CADDY
# Managed by telegram-tasks-bot
$domain {
    redir /tasks /tasks/ 308
    handle_path /tasks/* {
        reverse_proxy 127.0.0.1:8904
    }
}
CADDY
  chmod 0644 "$caddyfile"
  caddy_mode=managed
fi
if [[ "$caddy_mode" == managed ]]; then
  caddy validate --config "$caddyfile" --adapter caddyfile
  systemctl unmask caddy.service
  systemctl enable --now caddy.service
fi

if [[ ! -e "$data/tasks.db" ]]; then
  zone=UTC
  if [[ -t 0 ]]; then
    read -r -p 'Смещение от UTC, например +5 [0]: ' offset
    offset=${offset:-0}
    [[ "$offset" =~ ^[+-]?(0|[1-9]|1[0-4])$ ]] && (( offset >= -12 )) ||
      fail 'Введите целое смещение от -12 до +14.'
    if (( offset > 0 )); then zone="Etc/GMT-$((offset))"; fi
    if (( offset < 0 )); then zone="Etc/GMT+$((-offset))"; fi
  fi
  docker_local compose run --rm --no-deps -T --entrypoint python app - "$zone" <<'PY'
import os
import sys
from contextlib import closing

from app import db, settings

with closing(db.connect(os.environ["TASKS_DB"])) as conn:
    settings.set_value(conn, "timezone", sys.argv[1])
PY
fi

docker_local compose up -d --pull never --wait --wait-timeout 90
local_sha=$(curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8904/ | sha256sum)
for attempt in $(seq 1 12); do
  public_sha=$(curl -fsS --max-time 6 "$url" | sha256sum) || public_sha=
  status=$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "${url}api/me") || status=
  if [[ "$public_sha" == "$local_sha" && "$status" == 401 ]]; then
    printf 'Бот установлен. Mini App %s\n' "$url"
    exit 0
  fi
  sleep 3
done
printf 'Мини-приложение не прошло HTTPS-проверку. Проверьте маршрут Caddy и сертификат. Контейнер доступен локально.\n' >&2
exit 1
