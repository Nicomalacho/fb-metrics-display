#!/bin/bash
# Install the framebuffer metrics display. Run with sudo.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

if ! python3 -c "import PIL" 2>/dev/null; then
  apt-get update
  apt-get install -y python3-pil fonts-dejavu-core
fi

install -d -m 0755 /opt/fb-metrics-display
install -m 0755 "$SRC/display.py" /opt/fb-metrics-display/display.py
if [[ ! -f /etc/fb-metrics-display.json ]]; then
  install -m 0644 "$SRC/config.example.json" /etc/fb-metrics-display.json
fi
install -m 0644 "$SRC/fb-metrics-display.service" /etc/systemd/system/fb-metrics-display.service

# Keep the tty1 login prompt from drawing over the dashboard. SSH is untouched.
systemctl stop getty@tty1 || true
systemctl mask getty@tty1 || true

systemctl daemon-reload
systemctl enable --now fb-metrics-display.service
systemctl restart fb-metrics-display.service
sleep 2
systemctl is-active fb-metrics-display.service
