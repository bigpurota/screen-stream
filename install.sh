#!/usr/bin/env bash
#
# install.sh — установка одной командой:
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/bigpurota/screen-stream/main/install.sh)
#
# Клонирует репозиторий в ~/screen-stream (или обновляет его) и ставит ffmpeg.
set -euo pipefail

REPO="https://github.com/bigpurota/screen-stream.git"
DIR="$HOME/screen-stream"

[[ "$(uname)" == "Darwin" ]] || { echo "Этот инструмент работает только на macOS."; exit 1; }

# Если запущен из уже склонированной папки — используем её, иначе клонируем.
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo /)"
if [[ -f "$SELF_DIR/stream.sh" ]]; then
  DIR="$SELF_DIR"
elif [[ -d "$DIR/.git" ]]; then
  echo "▸ Папка ${DIR} уже есть — обновляю…"
  git -C "$DIR" pull --ff-only
else
  echo "▸ Клонирую в ${DIR}…"
  git clone "$REPO" "$DIR"
fi

# ffmpeg
if command -v ffmpeg >/dev/null; then
  echo "✓ ffmpeg уже установлен"
elif command -v brew >/dev/null; then
  echo "▸ Ставлю ffmpeg через Homebrew (может занять пару минут)…"
  brew install ffmpeg
else
  echo "✗ Нет Homebrew. Поставь его командой с https://brew.sh,"
  echo "  затем запусти установку ещё раз."
  exit 1
fi

echo
echo "════════════════════════════════════════════════════════════"
echo " ✓ Установлено в: $DIR"
echo
echo " Остался один ручной шаг (macOS так требует):"
echo "   Системные настройки → Конфиденциальность и безопасность →"
echo "   Запись экрана → включи Терминал → перезапусти Терминал"
echo
echo " Дальше:"
echo "   cd $DIR"
echo "   ./stream.sh devices        # узнать номер своего экрана"
echo "   ./stream.sh record         # записать экран в mp4"
echo
echo " Полная инструкция: $DIR/НАЧНИ-ЗДЕСЬ.md"
echo "════════════════════════════════════════════════════════════"
