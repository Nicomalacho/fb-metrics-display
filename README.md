# fb-metrics-display

A lightweight btop-style metrics display for the Linux framebuffer (/dev/fb0). It is meant for a headless box whose HDMI output goes to a small screen, including an HDMI-to-RCA converter feeding a repurposed display.

No desktop, browser, or X server is required. The program draws large, high-contrast panels with Pillow and writes pixels straight to the framebuffer.

## What it shows

Three views:

1. SYS: CPU, RAM, network, and disk, with rolling sparklines, per-core bars, and a Prometheus panel.
2. TOP: CPU and RAM history, the busiest processes, and running Docker containers.
3. PROM: Prometheus metrics with sparklines. If Prometheus is not reachable, this view shows host load and network graphs instead.

The views rotate every 12 seconds by default. A USB keyboard can switch them with 1, 2, 3, Space, Left, and Right. Set auto_cycle_seconds to 0 to stay on one view.

## Requirements

- Linux with /dev/fb0
- Python 3 with Pillow (python3-pil)
- DejaVu Sans Bold (fonts-dejavu-core)
- Optional: Docker, if you want the container list
- Optional: Prometheus HTTP API

## Install

    sudo bash install.sh

The installer copies:

- /opt/fb-metrics-display/display.py
- /etc/fb-metrics-display.json
- /etc/systemd/system/fb-metrics-display.service

It masks getty@tty1 so the login prompt does not paint over the dashboard. SSH is not changed.

## Configuration

Edit /etc/fb-metrics-display.json.

- title: text in the top bar. Default LINUX BOX.
- timezone: IANA timezone for the clock. Empty uses the system local time.
- refresh_seconds: redraw interval. Default 1.
- history_samples: sparkline length. Default 60.
- auto_cycle_seconds: seconds between automatic view changes. 0 disables cycling.
- prometheus_url: Prometheus base URL. Default http://127.0.0.1:9090.
- metrics: up to three PromQL queries, each with label, query, unit, and decimals.
- lan_iface: network interface for RX/TX. Empty picks the first non-loopback interface.
- status_service: optional systemd unit shown as an ON/OFF pill. Empty hides the pill.

Example queries:

    {"label": "TARGETS UP", "query": "sum(up)", "unit": "", "decimals": 0}
    {"label": "REQUESTS / S", "query": "sum(rate(http_requests_total[5m]))", "unit": "", "decimals": 2}

If Prometheus is only reachable on a Docker network, leave prometheus_discover_docker enabled. The display then looks up a running Prometheus container and queries its container IP on port 9090.

## Preview

Render one frame to a PNG without writing the framebuffer:

    python3 display.py --preview --view overview --preview-path ./overview.png
    python3 display.py --preview --view top --preview-path ./top.png
    python3 display.py --preview --view prom --preview-path ./prom.png

## Keyboard

The service reads /dev/input/event* and /dev/tty1.

- 1: overview
- 2: processes
- 3: Prometheus
- Space or Right: next view
- Left: previous view

A manual key resets the auto-cycle timer.
