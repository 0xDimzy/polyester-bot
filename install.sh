#!/usr/bin/env bash
# Pasang bot sebagai service systemd: jalan 24/7, hidup lagi setelah crash/reboot.
# Pakai:  bash pasang-service.sh [nama_file_bot.py]
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="${1:-bot.py}"
[ -f "$DIR/$SCRIPT" ] || { echo "File $DIR/$SCRIPT tidak ada"; exit 1; }

PY=""
for c in "${VIRTUAL_ENV:-}/bin/python" "$DIR/.venv/bin/python" "$DIR/venv/bin/python" "$(command -v python3)"; do
  if [ -x "$c" ] && "$c" -c "import polyester, dotenv" 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "Python dengan paket polyester tidak ketemu. Aktifkan venv kamu dulu, lalu ulangi."; exit 1; }

SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
$SUDO tee /etc/systemd/system/polybot.service >/dev/null <<UNIT
[Unit]
Description=Polyester volume bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
User=$(id -un)
WorkingDirectory=$DIR
ExecStart="$PY" "$DIR/$SCRIPT"
Restart=always
RestartSec=10
TimeoutStopSec=90

[Install]
WantedBy=multi-user.target
UNIT
$SUDO systemctl daemon-reload
$SUDO systemctl enable polybot
$SUDO systemctl restart polybot
echo "Terpasang. Lihat log: journalctl -u polybot -f"
