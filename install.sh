#!/usr/bin/env bash
# Загрузчик готового установочного архива из GitHub Releases.

install_from_release() (
  set -euo pipefail

  if (( $# > 1 )); then
    printf 'Использование: bash install.sh [--check | --update]\n' >&2
    exit 2
  fi
  case "${1:-}" in
    --help)
      printf 'Использование: bash install.sh [--check | --update]\n'
      exit 0
      ;;
    --check|--update)
      exec 3</dev/null
      ;;
    '')
      if ! exec 3</dev/tty; then
        printf 'Запустите установку в интерактивной SSH-сессии.\n' >&2
        exit 1
      fi
      ;;
    *)
      printf 'Использование: bash install.sh [--check | --update]\n' >&2
      exit 2
      ;;
  esac

  arch=$(dpkg --print-architecture)
  case "$arch" in
    amd64|arm64) ;;
    *) printf 'Архитектура %s не поддерживается.\n' "$arch" >&2; exit 1 ;;
  esac

  bundle=$(mktemp -d)
  trap 'rm -rf -- "$bundle"' EXIT
  release=https://github.com/mrdmitry1000/telegram-tasks-bot/releases/latest/download
  printf 'Скачиваю установочный архив для linux/%s…\n' "$arch"
  curl -fsSL --retry 3 "$release/tasks-bot-install-$arch.tar.gz" -o "$bundle/installer.tar.gz"
  tar -xzf "$bundle/installer.tar.gz" -C "$bundle"

  if (( EUID == 0 )); then
    bash "$bundle/install.sh" "$@" <&3
  else
    sudo bash "$bundle/install.sh" "$@" <&3
  fi
)

install_from_release "$@"
