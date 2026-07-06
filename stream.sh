#!/usr/bin/env bash
#
# stream.sh — лёгкий захват экрана macOS через ffmpeg.
#
# Режимы:
#   ./stream.sh devices                 — показать устройства захвата
#   ./stream.sh rtmp <URL>              — стрим на RTMP (Telegram / Twitch / YouTube)
#   ./stream.sh rtmp <SERVER> <KEY>     — то же, но сервер и ключ отдельно (удобно для Telegram)
#   ./stream.sh local                   — локальный просмотр в браузере (HLS)
#   ./stream.sh record [файл.mp4]       — запись экрана в файл
#
# Настройки переопределяются через переменные окружения, например:
#   FPS=60 VBITRATE=4000k ./stream.sh rtmp <URL>
#   AUDIO_INDEX=1 ./stream.sh local            # 1 = микрофон (см. ./stream.sh devices)
#
set -euo pipefail

# ─────────────────────────── Настройки ───────────────────────────
SCREEN_INDEX="${SCREEN_INDEX:-3}"   # индекс "Capture screen" из ./stream.sh devices
AUDIO_INDEX="${AUDIO_INDEX:-none}"  # индекс микрофона или "none" — без звука
FPS="${FPS:-30}"                    # кадров в секунду
SCALE="${SCALE:-}"                  # ширина вывода в px для стримов; пусто = 1280 по умолч., "native" = без масштаба
VBITRATE="${VBITRATE:-2500k}"       # битрейт видео
ABITRATE="${ABITRATE:-128k}"        # битрейт звука
BUFSIZE="${BUFSIZE:-5000k}"         # буфер (обычно ~2x от VBITRATE)
PRESET="${PRESET:-veryfast}"        # ultrafast..veryslow — баланс CPU/качество
HLS_PORT="${HLS_PORT:-8080}"        # порт локального веб-сервера
CURSOR="${CURSOR:-1}"               # 1 = показывать курсор, 0 = нет

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PUBLIC_DIR="$SCRIPT_DIR/.live"      # сюда пишутся HLS-сегменты и кладётся плеер

# ─────────────────────────── Утилиты ───────────────────────────
die()  { printf '\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
info() { printf '\033[36m▸ %s\033[0m\n' "$*"; }
ok()   { printf '\033[32m✓ %s\033[0m\n' "$*"; }

need_ffmpeg() { command -v ffmpeg >/dev/null 2>&1 || die "ffmpeg не найден. Установи: brew install ffmpeg"; }

lan_ip() {
  local ip=""
  for ifc in en0 en1 en2; do
    ip="$(ipconfig getifaddr "$ifc" 2>/dev/null || true)"
    [[ -n "$ip" ]] && { echo "$ip"; return; }
  done
  echo "127.0.0.1"
}

# Формирует массив INPUT_ARGS для ffmpeg на основе настроек захвата.
build_input() {
  local av
  if [[ "$AUDIO_INDEX" == "none" ]]; then av="${SCREEN_INDEX}:none"; else av="${SCREEN_INDEX}:${AUDIO_INDEX}"; fi
  INPUT_ARGS=( -f avfoundation -capture_cursor "$CURSOR" -framerate "$FPS" -i "$av" )
}

# Возвращает аргумент фильтра масштабирования по ширине ($1) или пусто для нативного.
scale_filter() {
  local w="$1"
  if [[ -z "$w" || "$w" == "0" || "$w" == "native" ]]; then echo ""; else echo "-vf scale=${w}:-2"; fi
}

# Формирует массив AUDIO_ARGS (кодирование звука или его отключение).
build_audio() {
  if [[ "$AUDIO_INDEX" == "none" ]]; then
    AUDIO_ARGS=( -an )
  else
    AUDIO_ARGS=( -c:a aac -b:a "$ABITRATE" -ar 44100 )
  fi
}

# Собирает полный конвейер трансляции в массив LIVE_ARGS:
#   вход экрана (+ тихий звук, если микрофон не выбран — Telegram/RTMP без аудио не показывают поток),
#   фильтр постоянного fps + масштаб,
#   видео h264 с регулярными ключевыми кадрами (раз в секунду) + аудио aac.
build_live_args() {
  local vf amap w="${SCALE:-1280}"
  if [[ "$w" == "0" || "$w" == "native" ]]; then
    vf="fps=${FPS},format=yuv420p"
  else
    vf="fps=${FPS},scale=${w}:-2,format=yuv420p"
  fi

  LIVE_ARGS=( -f avfoundation -capture_cursor "$CURSOR" -framerate "$FPS" )
  if [[ "$AUDIO_INDEX" == "none" ]]; then
    LIVE_ARGS+=( -i "${SCREEN_INDEX}:none"
                 -f lavfi -i "anullsrc=channel_layout=stereo:sample_rate=44100" )
    amap=( -map 0:v -map 1:a )
  else
    LIVE_ARGS+=( -i "${SCREEN_INDEX}:${AUDIO_INDEX}" )
    amap=( -map 0:v -map 0:a )
  fi
  LIVE_ARGS+=(
    "${amap[@]}"
    -filter:v "$vf"
    -c:v libx264 -preset "$PRESET" -tune zerolatency
    -g "$FPS" -keyint_min "$FPS" -sc_threshold 0
    -b:v "$VBITRATE" -maxrate "$VBITRATE" -bufsize "$BUFSIZE"
    -c:a aac -b:a "$ABITRATE" -ar 44100 -ac 2
  )
}

# ─────────────────────────── Режимы ───────────────────────────
cmd_devices() {
  need_ffmpeg
  info "Устройства захвата avfoundation (ищи строку «Capture screen»):"
  ffmpeg -hide_banner -f avfoundation -list_devices true -i "" 2>&1 | grep -E "AVFoundation (video|audio)|\[[0-9]+\]" || true
  echo
  info "Текущие настройки: SCREEN_INDEX=$SCREEN_INDEX  AUDIO_INDEX=$AUDIO_INDEX  FPS=$FPS"
}

cmd_rtmp() {
  need_ffmpeg
  local url
  case $# in
    1) url="$1" ;;
    2) url="${1%/}/$2" ;;   # СЕРВЕР + КЛЮЧ → склеиваем через /
    *) die "Использование: ./stream.sh rtmp <URL>  |  ./stream.sh rtmp <СЕРВЕР> <КЛЮЧ>" ;;
  esac
  build_live_args
  info "Стрим экрана → $url"
  info "Остановить: Ctrl+C"
  exec ffmpeg -hide_banner "${LIVE_ARGS[@]}" -f flv "$url"
}

cmd_local() {
  need_ffmpeg
  command -v python3 >/dev/null 2>&1 || die "python3 не найден (нужен для веб-сервера)."
  build_live_args

  rm -rf "$PUBLIC_DIR"; mkdir -p "$PUBLIC_DIR"
  cp "$SCRIPT_DIR/viewer/index.html" "$PUBLIC_DIR/index.html"

  # Лёгкий статический веб-сервер для плеера и HLS-сегментов.
  ( cd "$PUBLIC_DIR" && exec python3 -m http.server "$HLS_PORT" >/dev/null 2>&1 ) &
  local server_pid=$!
  cleanup() { kill "$server_pid" 2>/dev/null || true; }
  trap cleanup EXIT INT TERM

  local ip; ip="$(lan_ip)"
  echo
  ok "Плеер запущен. Открой ссылку в браузере:"
  printf '\033[1;33m    http://%s:%s\033[0m   (с другого устройства в той же сети)\n' "$ip" "$HLS_PORT"
  printf '\033[2m    http://localhost:%s   (на этом Mac)\033[0m\n' "$HLS_PORT"
  echo
  info "Остановить: Ctrl+C"

  ffmpeg -hide_banner "${LIVE_ARGS[@]}" \
    -f hls -hls_time 1 -hls_list_size 6 \
    -hls_flags delete_segments+omit_endlist \
    -hls_segment_filename "$PUBLIC_DIR/seg_%03d.ts" \
    "$PUBLIC_DIR/stream.m3u8"
}

cmd_record() {
  need_ffmpeg
  local out="${1:-$SCRIPT_DIR/record_$(date +%Y%m%d_%H%M%S).mp4}"
  build_input; build_audio
  local vf; vf="$(scale_filter "${SCALE:-}")"   # запись — нативное разрешение, если SCALE не задан
  info "Запись экрана → $out"
  info "Остановить и сохранить: Ctrl+C"
  # shellcheck disable=SC2046
  ffmpeg -hide_banner "${INPUT_ARGS[@]}" \
    $vf -c:v libx264 -preset "$PRESET" -crf 20 -pix_fmt yuv420p "${AUDIO_ARGS[@]}" \
    "$out"
  ok "Сохранено: $out"
}

usage() {
  cat <<'EOF'
stream.sh — лёгкий захват экрана macOS (ffmpeg)

  ./stream.sh devices                 список устройств захвата
  ./stream.sh rtmp <URL>              стрим на RTMP (Telegram / Twitch / YouTube)
  ./stream.sh rtmp <СЕРВЕР> <КЛЮЧ>    то же, сервер и ключ отдельно (удобно для Telegram)
  ./stream.sh local                   локальный просмотр в браузере (HLS)
  ./stream.sh record [файл.mp4]       запись экрана в файл

Настройки через переменные окружения:
  FPS=60 VBITRATE=4000k ./stream.sh rtmp <URL>
  AUDIO_INDEX=1 ./stream.sh local        # включить микрофон (индекс из ./stream.sh devices)
  SCALE=1920 ./stream.sh rtmp <URL>      # ширина вывода 1920px (по умолч. 1280; native = без масштаба)

Первый запуск: дай Терминалу доступ к записи экрана в
  Системные настройки → Конфиденциальность и безопасность → Запись экрана.
EOF
}

# ─────────────────────────── Точка входа ───────────────────────────
main() {
  local cmd="${1:-help}"; shift || true
  case "$cmd" in
    devices)        cmd_devices "$@" ;;
    rtmp|stream)    cmd_rtmp "$@" ;;
    local|web)      cmd_local "$@" ;;
    record|rec)     cmd_record "$@" ;;
    help|-h|--help) usage ;;
    *)              usage; die "Неизвестная команда: $cmd" ;;
  esac
}
main "$@"
