#!/usr/bin/env bash
# Trader Sadnan signal server - one-command install on a VPS (Ubuntu / Debian).
#
#   IP only (http://IP:8000):
#     curl -fsSL https://raw.githubusercontent.com/fahimsadnan99/signal/main/deploy/install.sh | sudo bash
#
#   With a domain + HTTPS (needed for phone notifications). Point the domain's A record to the VPS first:
#     curl -fsSL https://raw.githubusercontent.com/fahimsadnan99/signal/main/deploy/install.sh | sudo bash -s -- signal.example.com
#
# Run the same command again later to update to the newest code from GitHub.
set -euo pipefail

DOMAIN="${1:-}"
REPO="https://github.com/fahimsadnan99/signal.git"
DIR=/opt/signal
PORT=8000

if [ "$(id -u)" -ne 0 ]; then echo "Please run as root (sudo)."; exit 1; fi
command -v apt-get >/dev/null || { echo "This script is for Ubuntu/Debian (apt-get)."; exit 1; }

echo "==> Installing python3 and git"
apt-get update -y
apt-get install -y python3 git curl

id signal >/dev/null 2>&1 || useradd --system --home-dir "$DIR" --shell /usr/sbin/nologin signal

echo "==> Getting the code"
if [ -d "$DIR/.git" ]; then
  git config --global --add safe.directory "$DIR" || true
  git -C "$DIR" fetch --depth 1 origin main
  git -C "$DIR" reset --hard origin/main
else
  git clone --depth 1 "$REPO" "$DIR"
fi
mkdir -p "$DIR/data"
chown -R signal:signal "$DIR"

if [ -n "$DOMAIN" ]; then HOST=127.0.0.1; else HOST=0.0.0.0; fi

echo "==> Creating the always-on service"
cat > /etc/systemd/system/signal.service <<EOF
[Unit]
Description=Trader Sadnan signal server
After=network-online.target
Wants=network-online.target

[Service]
User=signal
WorkingDirectory=$DIR
Environment=HOST=$HOST
Environment=PORT=$PORT
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $DIR/server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable signal >/dev/null
systemctl restart signal

if [ -n "$DOMAIN" ]; then
  echo "==> Setting up nginx + HTTPS for $DOMAIN"
  apt-get install -y nginx certbot python3-certbot-nginx
  cat > /etc/nginx/sites-available/signal <<EOF
server {
    listen 80;
    server_name $DOMAIN;
    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
  ln -sf /etc/nginx/sites-available/signal /etc/nginx/sites-enabled/signal
  nginx -t && systemctl reload nginx
  if command -v ufw >/dev/null; then ufw allow 'Nginx Full' || true; fi
  certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --register-unsafely-without-email --redirect \
    || echo "!! HTTPS failed. Check that $DOMAIN points to this server's IP, then run this script again."
  URL="https://$DOMAIN"
else
  if command -v ufw >/dev/null; then ufw allow "$PORT/tcp" || true; fi
  IP="$(curl -fsS -4 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
  URL="http://$IP:$PORT"
fi

sleep 3
if systemctl is-active --quiet signal; then
  echo
  echo "==> DONE. The signal server is running."
  echo "    Open: $URL"
  echo "    Logs: journalctl -u signal -f      Restart: systemctl restart signal"
else
  echo "!! The service did not start. Last log lines:"
  journalctl -u signal --no-pager -n 30
  exit 1
fi
