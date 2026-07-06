#!/usr/bin/env bash
#
# setup.sh — разворачивает webcast (WebRTC-стрим экрана) на VPS под Ubuntu/Debian.
# Без домена: самоподписанный TLS по IP + свой TURN-сервер (coturn) для пробивки любого NAT.
#
# Запуск на VPS под root:
#   scp -r webcast.py deploy  root@VPS_IP:/root/
#   ssh root@VPS_IP
#   bash /root/deploy/setup.sh
#
set -euo pipefail

APP_DIR=/opt/webcast
PORT="${PORT:-8443}"
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

[[ $EUID -eq 0 ]] || { echo "Запусти под root (sudo bash setup.sh)"; exit 1; }

# ── webcast.py рядом со скриптом (в deploy/ или на уровень выше) ──
WEBCAST_SRC=""
for c in "$SRC_DIR/webcast.py" "$SRC_DIR/../webcast.py"; do
  [[ -f "$c" ]] && WEBCAST_SRC="$c" && break
done
[[ -n "$WEBCAST_SRC" ]] || { echo "Не найден webcast.py рядом со скриптом — скопируй его на VPS."; exit 1; }

# ── публичный IP ──
IP="$(curl -fs4 ifconfig.me || curl -fs4 icanhazip.com || hostname -I | awk '{print $1}')"
[[ -n "$IP" ]] || { echo "Не смог определить публичный IP — задай вручную: IP=1.2.3.4 bash setup.sh"; exit 1; }
IP="${IP_OVERRIDE:-$IP}"
echo "▸ Публичный IP: $IP"

# ── зависимости ──
echo "▸ Ставлю пакеты (python3-venv, coturn, openssl, curl)…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq
apt-get install -y -qq python3-venv coturn openssl curl >/dev/null

# ── приложение + venv ──
mkdir -p "$APP_DIR"
cp "$WEBCAST_SRC" "$APP_DIR/webcast.py"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip aiohttp

# ── TURN-креды ──
TURN_USER=webcast
TURN_PASS="$(openssl rand -hex 16)"

# ── coturn (plain TURN по IP, без TLS — браузеру ок) ──
echo "▸ Настраиваю coturn…"
cat > /etc/turnserver.conf <<EOF
listening-port=3478
fingerprint
lt-cred-mech
user=$TURN_USER:$TURN_PASS
realm=$IP
external-ip=$IP
min-port=49152
max-port=65535
no-tls
no-dtls
no-cli
no-multicast-peers
EOF
# включить демон coturn в Debian/Ubuntu
if grep -q TURNSERVER_ENABLED /etc/default/coturn 2>/dev/null; then
  sed -i 's/^#\?TURNSERVER_ENABLED=.*/TURNSERVER_ENABLED=1/' /etc/default/coturn
else
  echo "TURNSERVER_ENABLED=1" >> /etc/default/coturn
fi
systemctl enable coturn >/dev/null 2>&1 || true
systemctl restart coturn

# ── systemd-сервис webcast ──
echo "▸ Создаю сервис webcast…"
cat > /etc/systemd/system/webcast.service <<EOF
[Unit]
Description=WebRTC screen broadcast (webcast)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP_DIR
Environment=PORT=$PORT
Environment=IP=$IP
Environment=TURN_HOST=$IP
Environment=TURN_USER=$TURN_USER
Environment=TURN_PASS=$TURN_PASS
ExecStart=$APP_DIR/.venv/bin/python -u $APP_DIR/webcast.py
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable webcast >/dev/null 2>&1 || true
systemctl restart webcast

# ── firewall (ufw): добавляю правила, НО не включаю сам, чтобы не отрезать SSH ──
if command -v ufw >/dev/null; then
  ufw allow 22/tcp        >/dev/null 2>&1 || true
  ufw allow "$PORT"/tcp   >/dev/null 2>&1 || true
  ufw allow 3478          >/dev/null 2>&1 || true
  ufw allow 49152:65535/udp >/dev/null 2>&1 || true
fi

sleep 2
echo
echo "════════════════════════════════════════════════════════════"
echo " ✓ Готово."
echo
echo "   Вести с Мака:   https://$IP:$PORT"
echo "   Ссылка зрителю: https://$IP:$PORT/view"
echo
echo "   (оба один раз подтвердят самоподписанный сертификат)"
echo "   TURN: $TURN_USER / $TURN_PASS  @ $IP:3478"
echo "════════════════════════════════════════════════════════════"
echo
echo " Проверка: systemctl status webcast coturn --no-pager"
echo " ВАЖНО: открой в фаерволе провайдера (security group) порты:"
echo "   $PORT/tcp, 3478/tcp+udp, 49152-65535/udp"
echo " Если на VPS включён ufw — правила уже добавлены."
