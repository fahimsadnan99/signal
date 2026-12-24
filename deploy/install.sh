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
#
# Quotex OTC signals (optional): put the account login in /etc/signal.env (created below, only root can
# read it), then: systemctl restart signal
set -euo pipefail

DOMAIN="${1:-}"
REPO="https://github.com/fahimsadnan99/signal.git"
DIR=/opt/signal
PORT=8000

if [ "$(id -u)" -ne 0 ]; then echo "Please run as root (sudo)."; exit 1; fi
command -v apt-get >/dev/null || { echo "This script is for Ubuntu/Debian (apt-get)."; exit 1; }

echo "==> Installing python3 and git"
apt-get update -y
apt-get install -y python3 python3-venv git curl fonts-dejavu-core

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

echo "==> Quotex OTC library (optional, needs Python 3.12+)"
PY=/usr/bin/python3
VENV=/opt/signal-venv
if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
  if { [ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"; } \
     && "$VENV/bin/pip" install -q --upgrade "git+https://github.com/cleitonleonel/pyquotex.git"; then
    PY="$VENV/bin/python"
  else
    echo "!! Could not install pyquotex - the server runs without OTC."
  fi
else
  echo "!! Python is older than 3.12 - OTC signals need Ubuntu 24.04 / Debian 13 or newer. Real-market signals still work."
fi
echo "==> numpy (the ML signal; without it the site gives no signals)"
if [ "$PY" = "$VENV/bin/python" ]; then
  "$VENV/bin/pip" install -q --upgrade numpy || echo "!! Could not install numpy - no ML signals."
else
  apt-get install -y python3-numpy || echo "!! Could not install numpy - no ML signals."
fi
echo "==> scikit-learn 1.9.1, pandas, joblib (the six-model signal ML4-ML11; the model file needs this exact scikit-learn)"
if [ "$PY" = "$VENV/bin/python" ]; then
  "$VENV/bin/pip" install -q "scikit-learn==1.9.1" pandas joblib || echo "!! Could not install scikit-learn - no six-model signals."
else
  echo "!! The six-model signal needs Python 3.12+ with the venv (scikit-learn 1.9.1) - no signals without it."
fi
echo "==> Pillow (pictures for the Telegram result chart; without it the channel gets stickers only)"
if [ "$PY" = "$VENV/bin/python" ]; then
  "$VENV/bin/pip" install -q --upgrade pillow || echo "!! Could not install Pillow - no result charts."
  echo "==> anthropic (news signal by AI; used only when ANTHROPIC_API_KEY is set in /etc/signal.env)"
  "$VENV/bin/pip" install -q --upgrade anthropic || echo "!! Could not install anthropic - news signal uses the forecast rule."
else
  apt-get install -y python3-pil || echo "!! Could not install Pillow - no result charts."
fi
if [ ! -f /etc/signal.env ]; then
  cat > /etc/signal.env <<'ENV'
# Quotex login for OTC signals. Fill both lines, then: systemctl restart signal
# Use a DEMO / separate account: the library is unofficial and Quotex can block the account.
QUOTEX_EMAIL=
QUOTEX_PASSWORD=
# OTC_PAIRS=EURUSD,GBPUSD,USDJPY,AUDUSD,USDCAD,USDCHF,EURGBP,EURJPY,GBPJPY,AUDCAD
# The ML signal reads Quotex's live prices through this login (quotex.com now redirects to this host):
# QUOTEX_HOST=market-qx.info
# ML_LOCK_CONF=0.10     (a signal is locked at second 50-55 only when the model is at least 60% sure)
# Pairs Quotex shows as a LIVE market (not OTC); signals come only on these (the Quotex login, if set, checks it live):
# QUOTEX_LIVE_PAIRS=EURUSD,GBPUSD,USDJPY,AUDUSD,USDCAD,USDCHF,EURGBP,EURJPY,GBPJPY,AUDJPY,EURAUD,EURCAD,EURCHF,GBPAUD,GBPCAD,GBPCHF,AUDCAD,AUDCHF,CADJPY,CHFJPY,CADCHF
# Telegram: every signal + its result go to your channel (bot = channel admin). Then: systemctl restart signal
# TELEGRAM_BOT_TOKEN=
# TELEGRAM_CHAT_ID=
# TELEGRAM_ONLY_SUPER=1
# TELEGRAM_STICKER_UP=
# TELEGRAM_STICKER_DOWN=
# TELEGRAM_STICKER_SUPER_UP=
# TELEGRAM_STICKER_SUPER_DOWN=
# TELEGRAM_STICKER_MTG=
# TELEGRAM_STICKER_WIN=
# TELEGRAM_STICKER_LOSS=
# TELEGRAM_CARDS=0      (signal as plain text, no picture card)
# TELEGRAM_CHARTS=0     (no result chart)
# News signal 5 min before red news (UP / DOWN per pair): forecast vs previous, checked against what
# most people online expect. Free: with no key the forex news feeds' headlines are counted; with a
# FREE Gemini key (Google AI Studio) Gemini searches Google. ANTHROPIC_API_KEY (paid) only if no Gemini key.
# GEMINI_API_KEY=
# ANTHROPIC_API_KEY=
# NEWS_CROWD_WINS=65    (% of sources the crowd needs to overrule the forecast rule)
# NEWS_AI=0             (forecast vs previous only, no crowd)
ENV
fi
chmod 600 /etc/signal.env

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
EnvironmentFile=-/etc/signal.env
ExecStart=$PY $DIR/server.py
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
  echo "    OTC:  nano /etc/signal.env  (Quotex e-mail + password), then: systemctl restart signal"
else
  echo "!! The service did not start. Last log lines:"
  journalctl -u signal --no-pager -n 30
  exit 1
fi
