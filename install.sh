#!/usr/bin/env bash
# Малика: битта буйруқ билан ўрнатиш (Ubuntu 22.04/24.04 ёки Debian 12, root сифатида).
set -euo pipefail
DIR=/opt/malika
SRC="$(cd "$(dirname "$0")" && pwd)"
echo "== Керакли дастурлар ўрнатиляпти…"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv python3-pip ffmpeg curl >/dev/null
mkdir -p "$DIR/data"
cp "$SRC/malika.py" "$SRC/requirements.txt" "$DIR/"
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q --upgrade pip
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
id malika >/dev/null 2>&1 || useradd -r -d "$DIR" -s /usr/sbin/nologin malika
chown -R malika:malika "$DIR"; chmod 700 "$DIR/data"

cat > /etc/systemd/system/malika.service <<UNIT
[Unit]
Description=Malika voice assistant
After=network-online.target
[Service]
User=malika
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python $DIR/malika.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT

# Хавфсиз https ҳавола учун Cloudflare tunnel (ҳисоб талаб қилмайди)
ARCH=$(dpkg --print-architecture)
if [ ! -x /usr/local/bin/cloudflared ]; then
  curl -fsSL -o /usr/local/bin/cloudflared \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$ARCH" \
    && chmod +x /usr/local/bin/cloudflared || rm -f /usr/local/bin/cloudflared
fi
if [ -x /usr/local/bin/cloudflared ]; then
cat > /etc/systemd/system/malika-tunnel.service <<UNIT
[Unit]
Description=Malika setup page tunnel
After=network-online.target malika.service
[Service]
ExecStart=/usr/local/bin/cloudflared tunnel --no-autoupdate --url http://localhost:8080
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
fi

systemctl daemon-reload
systemctl enable --now malika.service >/dev/null
[ -f /etc/systemd/system/malika-tunnel.service ] && systemctl enable --now malika-tunnel.service >/dev/null

echo "== Малика ишга тушяпти…"
KEY=""
for i in $(seq 1 30); do
  KEY=$(python3 -c "import json;print(json.load(open('$DIR/data/config.json'))['setup_key'])" 2>/dev/null || true)
  [ -n "$KEY" ] && break; sleep 1
done
URL=""
if systemctl is-active -q malika-tunnel 2>/dev/null; then
  for i in $(seq 1 30); do
    URL=$(journalctl -u malika-tunnel --no-pager -o cat | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1 || true)
    [ -n "$URL" ] && break; sleep 1
  done
fi
[ -z "$URL" ] && URL="http://$(curl -fsS -4 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}'):8080"
echo
echo "=============================================="
echo " Тайёр! Шу ҳаволани очинг:"
echo " $URL/?k=$KEY"
echo "=============================================="
echo "Ҳаволани ҳеч кимга берманг. Қайта кўриш: sudo bash $SRC/install.sh"
