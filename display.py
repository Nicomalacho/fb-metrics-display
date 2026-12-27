#!/usr/bin/env python3
"""Framebuffer metrics display with btop-style views."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import select
import shutil
import struct
import subprocess
import sys
import termios
import time
import tty
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor"
if VENDOR.is_dir():
    sys.path.insert(0, str(VENDOR))

from PIL import Image, ImageDraw, ImageFont

CONFIG_PATH = Path(os.environ.get("DISPLAY_CONFIG", "/etc/fb-metrics-display.json"))
FB_DEV = "/dev/fb0"
FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602

BG = (0x00, 0x00, 0x00)
CARD = (0x0A, 0x0D, 0x14)
CYAN = (0x38, 0xBD, 0xF8)
EMERALD = (0x22, 0xC5, 0x5E)
VIOLET = (0xC0, 0x84, 0xFC)
AMBER = (0xF5, 0x9E, 0x0B)
CORAL = (0xF8, 0x71, 0x71)
WHITE = (0xF8, 0xFA, 0xFC)
MUTED = (0xA8, 0xB4, 0xC4)
DIM = (0x1E, 0x29, 0x3B)

HISTORY = 60
VIEWS = ("overview", "top", "prom")
VIEW_LABELS = ("1:SYS", "2:TOP", "3:PROM")

# linux/input-event-codes.h
EV_KEY = 0x01
KEY_1, KEY_2, KEY_3 = 2, 3, 4
KEY_SPACE = 57
KEY_LEFT, KEY_RIGHT = 105, 106
KEY_KP1, KEY_KP2, KEY_KP3 = 79, 80, 81
EVENT_SIZE = struct.calcsize("llHHi")

FONT_BOLD = [
    HERE / "fonts" / "DejaVuSans-Bold.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
]


def load_font(size: int):
    for path in FONT_BOLD:
        if path.is_file():
            return ImageFont.truetype(str(path), size=max(10, int(size)))
    return ImageFont.load_default()


def read_text(path: str) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def read_fb_geometry() -> dict:
    w, h = 1280, 720
    vs = read_text("/sys/class/graphics/fb0/virtual_size")
    if "," in vs:
        a, b = vs.split(",", 1)
        w, h = int(a), int(b)
    bpp = int(read_text("/sys/class/graphics/fb0/bits_per_pixel") or "32")
    stride = int(read_text("/sys/class/graphics/fb0/stride") or str(w * max(bpp // 8, 1)))
    fmt = "BGRA" if bpp == 32 else ("RGB565" if bpp == 16 else "BGRA")
    try:
        fd = os.open(FB_DEV, os.O_RDONLY)
    except OSError:
        return {"width": w, "height": h, "bpp": bpp, "stride": stride, "format": fmt}
    try:
        var = fcntl.ioctl(fd, FBIOGET_VSCREENINFO, bytes(160))
        u = struct.unpack_from("40I", var, 0)
        if u[0] and u[1]:
            w, h = int(u[0]), int(u[1])
        if u[6]:
            bpp = int(u[6])
        red_off = u[8]
        blue_off = u[14]
        if bpp == 16:
            fmt = "RGB565"
        elif bpp == 32:
            fmt = "RGBA" if red_off == 0 and blue_off >= 16 else "BGRA"
        fix = fcntl.ioctl(fd, FBIOGET_FSCREENINFO, bytes(128))
        line_length = struct.unpack_from("<I", fix, 46)[0]
        if 0 < line_length < 100000:
            stride = int(line_length)
    except OSError:
        pass
    finally:
        os.close(fd)
    return {"width": w, "height": h, "bpp": bpp, "stride": stride, "format": fmt}


def rgb_to_fb(img: Image.Image, geom: dict) -> bytes:
    w, h = geom["width"], geom["height"]
    if img.size != (w, h):
        img = img.resize((w, h), Image.Resampling.LANCZOS)
    stride = geom["stride"]
    bpp = geom["bpp"]
    fmt = geom["format"]
    px = img.convert("RGB").tobytes()
    if bpp == 32:
        row_bytes = w * 4
        out = bytearray(stride * h)
        bgra = fmt != "RGBA"
        for y in range(h):
            src = y * w * 3
            dst = y * stride
            row = bytearray(row_bytes)
            for x in range(w):
                i = src + x * 3
                o = x * 4
                if bgra:
                    row[o] = px[i + 2]
                    row[o + 1] = px[i + 1]
                    row[o + 2] = px[i]
                else:
                    row[o] = px[i]
                    row[o + 1] = px[i + 1]
                    row[o + 2] = px[i + 2]
                row[o + 3] = 0xFF
            out[dst : dst + row_bytes] = row
        return bytes(out)
    if bpp == 16:
        row_bytes = w * 2
        out = bytearray(stride * h)
        for y in range(h):
            src = y * w * 3
            dst = y * stride
            row = bytearray(row_bytes)
            for x in range(w):
                i = src + x * 3
                r, g, b = px[i], px[i + 1], px[i + 2]
                val = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
                o = x * 2
                row[o] = val & 0xFF
                row[o + 1] = (val >> 8) & 0xFF
            out[dst : dst + row_bytes] = row
        return bytes(out)
    raise RuntimeError(f"unsupported bits_per_pixel {bpp}")


def load_config() -> dict:
    defaults = {
        "prometheus_url": "http://127.0.0.1:9090",
        "prometheus_timeout_seconds": 1.5,
        "prometheus_discover_docker": True,
        "refresh_seconds": 1,
        "history_samples": 60,
        "auto_cycle_seconds": 12,
        "title": "LINUX BOX",
        "timezone": "",
        "lan_iface": "",
        "tailscale_iface": "tailscale0",
        "metrics": [],
    }
    data = {}
    for path in (CONFIG_PATH, HERE / "config.json", HERE / "config.example.json"):
        try:
            data = json.loads(path.read_text())
            break
        except (OSError, json.JSONDecodeError):
            continue
    defaults.update(data)
    return defaults


def http_json(url: str, timeout: float):
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return None


def docker_prometheus_urls() -> list:
    try:
        out = subprocess.run(
            ["docker", "ps", "--format", "{{.ID}} {{.Names}} {{.Image}}"],
            capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    urls = []
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        blob = " ".join(parts[1:]).lower()
        if "prometheus" not in blob or "exporter" in blob:
            continue
        try:
            insp = subprocess.run(
                ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", parts[0]],
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        for ip in insp.stdout.split():
            if ip:
                urls.append(f"http://{ip}:9090")
    return urls


def prometheus_base(cfg: dict):
    timeout = float(cfg.get("prometheus_timeout_seconds", 1.5))
    candidates = [str(cfg.get("prometheus_url") or "http://127.0.0.1:9090").rstrip("/")]
    if cfg.get("prometheus_discover_docker", True):
        candidates.extend(docker_prometheus_urls())
    seen = set()
    for base in candidates:
        if base in seen:
            continue
        seen.add(base)
        data = http_json(base + "/api/v1/query?query=vector(1)", timeout)
        if data and data.get("status") == "success":
            return base
    return None


def query_prometheus(base: str, query: str, timeout: float):
    url = base + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
    data = http_json(url, timeout)
    if not data or data.get("status") != "success":
        return None
    result = (data.get("data") or {}).get("result") or []
    if not result:
        return None
    try:
        value = float(result[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if value != value:
        return None
    return value


def format_metric(value, unit: str, decimals: int) -> str:
    if value is None:
        return "-"
    if unit == "bytes":
        n = float(value)
        for suffix, div in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
            if abs(n) >= div:
                return f"{n / div:.1f} {suffix}"
        return f"{n:.0f} B"
    text = f"{value:.{decimals}f}"
    return f"{text} {unit}" if unit else text


def rate_text(bps: float) -> str:
    if bps >= 1e6:
        return f"{bps / 1e6:.1f} MB/s"
    if bps >= 1e3:
        return f"{bps / 1e3:.0f} KB/s"
    return f"{bps:.0f} B/s"


def level_color(pct: float):
    if pct >= 90:
        return CORAL
    if pct >= 75:
        return AMBER
    return EMERALD


def shade(color, factor: float):
    return tuple(max(0, min(255, int(c * factor))) for c in color)


class Sampler:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.hist_len = int(cfg.get("history_samples") or HISTORY)
        self.prev_cpu = None
        self.prev_cores = None
        self.prev_net = None
        self.prev_proc = {}
        self.prev_proc_total = None
        self.cpu_hist = deque(maxlen=self.hist_len)
        self.ram_hist = deque(maxlen=self.hist_len)
        self.disk_hist = deque(maxlen=self.hist_len)
        self.rx_hist = deque(maxlen=self.hist_len)
        self.tx_hist = deque(maxlen=self.hist_len)
        self.load_hist = deque(maxlen=self.hist_len)
        self.prom_hist: dict[str, deque] = {}
        self.cores: list[float] = []
        self.snapshot: dict = {}

    def _cpu_times(self):
        total = None
        cores = []
        for line in read_text("/proc/stat").splitlines():
            if not line.startswith("cpu"):
                continue
            parts = line.split()
            nums = [int(x) for x in parts[1:]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            item = (idle, sum(nums))
            if parts[0] == "cpu":
                total = item
            else:
                cores.append(item)
        return total, cores

    def cpu(self):
        total, cores = self._cpu_times()
        if self.prev_cpu is None:
            self.prev_cpu = total
            self.prev_cores = cores
            time.sleep(0.15)
            return self.cpu()
        def pct(prev, cur):
            di = cur[0] - prev[0]
            dt = cur[1] - prev[1]
            if dt <= 0:
                return 0.0
            return max(0.0, min(100.0, (1.0 - di / dt) * 100.0))
        overall = pct(self.prev_cpu, total) if total and self.prev_cpu else 0.0
        core_pcts = []
        for i, cur in enumerate(cores):
            if self.prev_cores and i < len(self.prev_cores):
                core_pcts.append(pct(self.prev_cores[i], cur))
            else:
                core_pcts.append(0.0)
        self.prev_cpu = total
        self.prev_cores = cores
        self.cores = core_pcts
        return overall

    def temp(self):
        zones = Path("/sys/class/thermal")
        fallback = None
        if zones.is_dir():
            for z in sorted(zones.glob("thermal_zone*")):
                kind = read_text(str(z / "type"))
                raw = read_text(str(z / "temp"))
                if not raw:
                    continue
                try:
                    val = int(raw) / 1000.0
                except ValueError:
                    continue
                if kind == "x86_pkg_temp":
                    return val
                if fallback is None:
                    fallback = val
        return fallback

    def memory(self):
        info = {}
        for line in read_text("/proc/meminfo").splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])
        total = info.get("MemTotal", 0) / 1024 / 1024
        avail = info.get("MemAvailable", info.get("MemFree", 0)) / 1024 / 1024
        used = max(0.0, total - avail)
        pct = (used / total * 100.0) if total else 0.0
        return used, total, pct

    def disk(self):
        usage = shutil.disk_usage("/")
        total = usage.total / 1e9
        used = usage.used / 1e9
        pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
        return used, total, pct

    def iface(self) -> str:
        wanted = str(self.cfg.get("lan_iface") or "")
        names = []
        for line in read_text("/proc/net/dev").splitlines():
            if ":" not in line:
                continue
            names.append(line.split(":", 1)[0].strip())
        if wanted and wanted in names:
            return wanted
        for name in names:
            if name != "lo" and not name.startswith(("docker", "br-", "veth", "tailscale")):
                return name
        return wanted or "eth0"

    def net(self):
        iface = self.iface()
        rx = tx = 0
        for line in read_text("/proc/net/dev").splitlines():
            if ":" not in line:
                continue
            name, rest = line.split(":", 1)
            if name.strip() != iface:
                continue
            cols = rest.split()
            rx, tx = int(cols[0]), int(cols[8])
            break
        now = time.monotonic()
        if self.prev_net is None:
            self.prev_net = (now, rx, tx)
            return 0.0, 0.0
        pt, prx, ptx = self.prev_net
        self.prev_net = (now, rx, tx)
        dt = max(now - pt, 0.001)
        return max(0.0, (rx - prx) / dt), max(0.0, (tx - ptx) / dt)

    def docker(self):
        try:
            out = subprocess.run(
                ["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None, []
        if out.returncode != 0:
            return None, []
        rows = []
        for line in out.stdout.splitlines():
            if not line.strip():
                continue
            name, _, status = line.partition("\t")
            rows.append((name.strip(), status.strip()))
        return len(rows), rows

    def tunnel(self) -> bool | None:
        unit = str(self.cfg.get("status_service") or "")
        if not unit:
            return None
        try:
            out = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return out.stdout.strip() == "active"

    def uptime(self) -> str:
        raw = read_text("/proc/uptime").split()
        secs = int(float(raw[0])) if raw else 0
        days, rem = divmod(secs, 86400)
        hours, rem = divmod(rem, 3600)
        mins, _ = divmod(rem, 60)
        if days:
            return f"{days}d {hours}h {mins}m"
        if hours:
            return f"{hours}h {mins}m"
        return f"{mins}m"

    def loadavg(self) -> tuple[str, float]:
        parts = read_text("/proc/loadavg").split()
        if len(parts) >= 3:
            try:
                one = float(parts[0])
            except ValueError:
                one = 0.0
            return f"{parts[0]}  {parts[1]}  {parts[2]}", one
        return "-", 0.0

    def ipv4(self, iface: str) -> str:
        if not iface:
            return ""
        try:
            out = subprocess.run(
                ["ip", "-4", "-o", "addr", "show", "dev", iface],
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        for tok in out.stdout.split():
            if "/" in tok and tok[:1].isdigit():
                return tok.split("/", 1)[0]
        return ""

    def processes(self):
        clk = os.sysconf("SC_CLK_TCK") or 100
        page = os.sysconf("SC_PAGE_SIZE") or 4096
        mem_total_kb = 1
        for line in read_text("/proc/meminfo").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_kb = int(line.split()[1])
                break
        total_jiffies = 0
        first = read_text("/proc/stat").splitlines()[0].split()
        total_jiffies = sum(int(x) for x in first[1:])
        procs = []
        now_map = {}
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text()
                status = (entry / "status").read_text()
            except OSError:
                continue
            rparen = stat.rfind(")")
            lparen = stat.find("(")
            if rparen < 0 or lparen < 0:
                continue
            name = stat[lparen + 1 : rparen]
            rest = stat[rparen + 2 :].split()
            try:
                utime = int(rest[11])
                stime = int(rest[12])
                rss_pages = int(rest[21])
            except (IndexError, ValueError):
                continue
            ticks = utime + stime
            pid = int(entry.name)
            now_map[pid] = ticks
            rss_kb = rss_pages * page / 1024
            ram_pct = rss_kb / mem_total_kb * 100.0 if mem_total_kb else 0.0
            cpu_pct = 0.0
            if self.prev_proc_total is not None and pid in self.prev_proc:
                dt = total_jiffies - self.prev_proc_total
                if dt > 0:
                    cpu_pct = max(0.0, (ticks - self.prev_proc[pid]) / dt * 100.0 * (os.cpu_count() or 1))
            procs.append({"pid": pid, "name": name, "cpu": cpu_pct, "ram": ram_pct, "rss_mb": rss_kb / 1024})
        self.prev_proc = now_map
        self.prev_proc_total = total_jiffies
        by_cpu = sorted(procs, key=lambda p: p["cpu"], reverse=True)
        by_ram = sorted(procs, key=lambda p: p["ram"], reverse=True)
        return by_cpu, by_ram

    def sample(self) -> dict:
        cpu = self.cpu()
        ram_used, ram_total, ram_pct = self.memory()
        disk_used, disk_total, disk_pct = self.disk()
        rx, tx = self.net()
        load_s, load1 = self.loadavg()
        containers, docker_rows = self.docker()
        by_cpu, by_ram = self.processes()
        self.cpu_hist.append(cpu)
        self.ram_hist.append(ram_pct)
        self.disk_hist.append(disk_pct)
        self.rx_hist.append(rx)
        self.tx_hist.append(tx)
        self.load_hist.append(load1)
        self.snapshot = {
            "cpu": cpu,
            "temp": self.temp(),
            "cores": list(self.cores),
            "ram_used": ram_used,
            "ram_total": ram_total,
            "ram_pct": ram_pct,
            "disk_used": disk_used,
            "disk_total": disk_total,
            "disk_pct": disk_pct,
            "rx": rx,
            "tx": tx,
            "load": load_s,
            "containers": containers,
            "docker_rows": docker_rows,
            "by_cpu": by_cpu,
            "by_ram": by_ram,
            "tunnel": self.tunnel(),
            "uptime": self.uptime(),
            "lan": self.ipv4(self.iface()),
            "ts": self.ipv4(str(self.cfg.get("tailscale_iface") or "")),
        }
        return self.snapshot


class InputWatcher:
    def __init__(self) -> None:
        self.fds: dict[int, str] = {}
        self.tty_fd = None
        self.tty_attrs = None
        self.last_scan = 0.0
        self.pending: list[str] = []
        self.scan()
        self.open_tty()

    def scan(self) -> None:
        self.last_scan = time.monotonic()
        base = Path("/dev/input")
        if not base.is_dir():
            return
        known = set(self.fds.values())
        for path in sorted(base.glob("event*")):
            sp = str(path)
            if sp in known:
                continue
            name = read_text(f"/sys/class/input/{path.name}/device/name").lower()
            if any(skip in name for skip in ("mouse", "hdmi", "headphone", "mic", "video bus", "power button", "sleep")):
                continue
            try:
                fd = os.open(sp, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            self.fds[fd] = sp

    def open_tty(self) -> None:
        try:
            fd = os.open("/dev/tty1", os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            return
        try:
            attrs = termios.tcgetattr(fd)
            tty.setcbreak(fd)
            self.tty_attrs = attrs
        except termios.error:
            pass
        self.tty_fd = fd
        self.pending: list[str] = []

    def poll(self) -> list[str]:
        if time.monotonic() - self.last_scan > 5:
            self.scan()
        actions = []
        fds = list(self.fds)
        if self.tty_fd is not None:
            fds.append(self.tty_fd)
        if not fds:
            return actions
        try:
            ready, _, _ = select.select(fds, [], [], 0)
        except (OSError, ValueError):
            return actions
        for fd in ready:
            if fd == self.tty_fd:
                try:
                    data = os.read(fd, 64)
                except OSError:
                    continue
                actions.extend(self._tty_actions(data))
                continue
            try:
                data = os.read(fd, EVENT_SIZE * 32)
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                self.fds.pop(fd, None)
                continue
            for off in range(0, len(data) - EVENT_SIZE + 1, EVENT_SIZE):
                _s, _us, etype, code, value = struct.unpack_from("llHHi", data, off)
                if etype != EV_KEY or value != 1:
                    continue
                if code in (KEY_1, KEY_KP1):
                    actions.append("view0")
                elif code in (KEY_2, KEY_KP2):
                    actions.append("view1")
                elif code in (KEY_3, KEY_KP3):
                    actions.append("view2")
                elif code == KEY_SPACE or code == KEY_RIGHT:
                    actions.append("next")
                elif code == KEY_LEFT:
                    actions.append("prev")
        return actions

    def _tty_actions(self, data: bytes) -> list[str]:
        actions = []
        i = 0
        while i < len(data):
            b = data[i]
            if b == 0x1B and i + 2 < len(data) and data[i + 1] == ord("["):
                arrow = data[i + 2]
                if arrow == ord("C"):
                    actions.append("next")
                elif arrow == ord("D"):
                    actions.append("prev")
                i += 3
                continue
            ch = chr(b)
            if ch == "1":
                actions.append("view0")
            elif ch == "2":
                actions.append("view1")
            elif ch == "3":
                actions.append("view2")
            elif ch == " ":
                actions.append("next")
            i += 1
        return actions


def text_size(draw, text, font):
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0], box[3] - box[1]


def card(draw, box, outline, width=4, radius=14):
    draw.rounded_rectangle(box, radius=radius, fill=CARD, outline=outline, width=width)


def sparkline(draw, box, series, color, fill=True, ymax=None):
    x0, y0, x1, y1 = box
    if x1 - x0 < 4 or y1 - y0 < 4:
        return
    draw.rectangle(box, fill=shade(color, 0.08))
    vals = list(series)
    if len(vals) < 2:
        return
    peak = ymax if ymax is not None else max(vals)
    if peak <= 0:
        peak = 1.0
    n = len(vals)
    pts = []
    for i, v in enumerate(vals):
        x = x0 + (x1 - x0) * i / (n - 1)
        frac = max(0.0, min(1.0, v / peak))
        y = y1 - (y1 - y0) * frac
        pts.append((x, y))
    if fill:
        poly = [(pts[0][0], y1)] + pts + [(pts[-1][0], y1)]
        draw.polygon(poly, fill=shade(color, 0.38))
    draw.line(pts, fill=color, width=3)


def core_bars(draw, box, cores, color):
    x0, y0, x1, y1 = box
    if not cores:
        return
    n = len(cores)
    gap = 3
    bw = max(3, (x1 - x0 - gap * (n - 1)) / n)
    for i, pct in enumerate(cores):
        bx = x0 + i * (bw + gap)
        draw.rectangle((bx, y0, bx + bw, y1), fill=DIM)
        h = (y1 - y0) * max(0.0, min(100.0, pct)) / 100.0
        if h > 0:
            draw.rectangle((bx, y1 - h, bx + bw, y1), fill=color)


class Renderer:
    def __init__(self, geom, cfg, sampler: Sampler):
        self.geom = geom
        self.cfg = cfg
        self.s = sampler
        self.w = geom["width"]
        self.h = geom["height"]
        self.scale = self.h / 720.0

    def sz(self, n):
        return max(11, int(round(n * self.scale)))

    def frame_box(self):
        mx = int(round(self.w * 0.028))
        my = int(round(self.h * 0.028))
        return mx, my, self.w - mx, self.h - my

    def header(self, draw, view_idx: int):
        left, top, right, bottom = self.frame_box()
        title_font = load_font(self.sz(40))
        clock_font = load_font(self.sz(38))
        pill_font = load_font(self.sz(22))
        title = str(self.cfg.get("title") or "LINUX BOX")
        draw.text((left, top), title, font=title_font, fill=WHITE)

        tzname = str(self.cfg.get("timezone") or "")
        try:
            now = datetime.now(ZoneInfo(tzname)) if tzname else datetime.now().astimezone()
        except Exception:
            now = datetime.now().astimezone()
        clock = now.strftime("%H:%M:%S")
        cw, _ = text_size(draw, clock, clock_font)
        draw.text((right - cw, top), clock, font=clock_font, fill=CYAN)

        # view pills
        labels = list(VIEW_LABELS)
        gap = self.sz(8)
        widths = []
        for lab in labels:
            pw, ph = text_size(draw, lab, pill_font)
            widths.append(pw + self.sz(18))
        total = sum(widths) + gap * (len(labels) - 1)
        x = right - cw - self.sz(18) - total
        views_left = x
        y = top + self.sz(4)
        ph = self.sz(32)
        for i, lab in enumerate(labels):
            active = i == view_idx
            fill = shade(CYAN, 0.22) if active else CARD
            outline = CYAN if active else DIM
            fg = CYAN if active else MUTED
            card_w = widths[i]
            draw.rounded_rectangle((x, y, x + card_w, y + ph), radius=8, fill=fill, outline=outline, width=3)
            tw, th = text_size(draw, lab, pill_font)
            draw.text((x + (card_w - tw) / 2, y + (ph - th) / 2 - self.sz(3)), lab, font=pill_font, fill=fg)
            x += card_w + gap

        tunnel = self.s.snapshot.get("tunnel")
        if tunnel is not None:
            pill = "TUNNEL ON" if tunnel else "TUNNEL OFF"
            fg = EMERALD if tunnel else CORAL
            tw, th = text_size(draw, pill, pill_font)
            px1 = views_left - self.sz(12)
            px0 = px1 - tw - self.sz(20)
            draw.rounded_rectangle((px0, y, px1, y + ph), radius=8, fill=CARD, outline=fg, width=3)
            draw.text((px0 + self.sz(10), y + self.sz(3)), pill, font=pill_font, fill=fg)
        return top + self.sz(68)

    def footer(self, draw):
        left, top, right, bottom = self.frame_box()
        font = load_font(self.sz(24))
        snap = self.s.snapshot
        parts = []
        if snap.get("ts"):
            parts.append(f"TS {snap['ts']}")
        if snap.get("lan"):
            parts.append(f"LAN {snap['lan']}")
        parts.append(f"UP {snap.get('uptime', '-')}")
        text = "     ".join(parts)
        th = self.sz(30)
        draw.text((left, bottom - th), text, font=font, fill=MUTED)
        return bottom - th - self.sz(8)

    def overview(self, draw, prom, view_idx):
        left, _, right, _ = self.frame_box()
        body_top = self.header(draw, view_idx)
        foot = self.footer(draw)
        gap = self.sz(12)
        body_h = foot - body_top
        row1_h = int(body_h * 0.56)
        row2_top = body_top + row1_h + gap
        row2_h = foot - row2_top
        snap = self.s.snapshot
        tiles = [
            ("CPU", f"{snap['cpu']:.0f}%", level_color(snap["cpu"]), "cpu"),
            ("RAM", f"{snap['ram_pct']:.0f}%", level_color(snap["ram_pct"]), "ram"),
            ("NET", rate_text(snap["rx"]), CYAN, "net"),
            ("DISK", f"{snap['disk_pct']:.0f}%", level_color(snap["disk_pct"]), "disk"),
        ]
        n = 4
        tile_gap = self.sz(12)
        tile_w = (right - left - tile_gap * (n - 1)) / n
        label_font = load_font(self.sz(30))
        value_font = load_font(self.sz(78))
        sub_font = load_font(self.sz(26))
        for i, (label, value, color, kind) in enumerate(tiles):
            x0 = left + i * (tile_w + tile_gap)
            x1 = x0 + tile_w
            card(draw, (x0, body_top, x1, body_top + row1_h), color, 4, self.sz(14))
            draw.text((x0 + self.sz(14), body_top + self.sz(8)), label, font=label_font, fill=color)
            draw.text((x0 + self.sz(12), body_top + self.sz(40)), value, font=value_font, fill=WHITE)
            if kind == "cpu":
                temp = snap.get("temp")
                sub = f"{temp:.0f} °C" if temp is not None else ""
                core_bars(
                    draw,
                    (x0 + self.sz(14), body_top + self.sz(128), x1 - self.sz(14), body_top + self.sz(168)),
                    snap.get("cores") or [],
                    EMERALD,
                )
                sparkline(
                    draw,
                    (x0 + self.sz(12), body_top + self.sz(176), x1 - self.sz(12), body_top + row1_h - self.sz(12)),
                    self.s.cpu_hist,
                    CYAN,
                    ymax=100,
                )
                if sub:
                    tw, _ = text_size(draw, sub, sub_font)
                    draw.text((x1 - tw - self.sz(12), body_top + self.sz(10)), sub, font=sub_font, fill=AMBER)
            elif kind == "ram":
                sub = f"{snap['ram_used']:.1f} / {snap['ram_total']:.0f} GB"
                draw.text((x0 + self.sz(14), body_top + self.sz(128)), sub, font=sub_font, fill=MUTED)
                sparkline(
                    draw,
                    (x0 + self.sz(12), body_top + self.sz(164), x1 - self.sz(12), body_top + row1_h - self.sz(12)),
                    self.s.ram_hist,
                    EMERALD,
                    ymax=100,
                )
            elif kind == "net":
                sub = f"TX {rate_text(snap['tx'])}"
                draw.text((x0 + self.sz(14), body_top + self.sz(128)), sub, font=sub_font, fill=VIOLET)
                box = (x0 + self.sz(12), body_top + self.sz(164), x1 - self.sz(12), body_top + row1_h - self.sz(12))
                peak = max(list(self.s.rx_hist) + list(self.s.tx_hist) + [1.0])
                sparkline(draw, box, self.s.rx_hist, CYAN, ymax=peak)
                sparkline_line_only(draw, box, self.s.tx_hist, VIOLET, peak)
            else:
                sub = f"{snap['disk_used']:.0f} / {snap['disk_total']:.0f} GB"
                draw.text((x0 + self.sz(14), body_top + self.sz(128)), sub, font=sub_font, fill=MUTED)
                sparkline(
                    draw,
                    (x0 + self.sz(12), body_top + self.sz(164), x1 - self.sz(12), body_top + row1_h - self.sz(12)),
                    self.s.disk_hist,
                    AMBER,
                    ymax=100,
                )

        self.prom_panel(draw, (left, row2_top, right, row2_top + row2_h), prom, compact=True)

    def prom_panel(self, draw, box, prom, compact=False):
        x0, y0, x1, y1 = box
        label_font = load_font(self.sz(28 if compact else 32))
        value_font = load_font(self.sz(52 if compact else 72))
        wait_font = load_font(self.sz(36))
        sub_font = load_font(self.sz(26))
        if prom.get("up"):
            metrics = prom.get("metrics") or [{"label": "PROMETHEUS", "text": "UP", "hist": [], "color": EMERALD}]
            count = max(1, min(3, len(metrics)))
            gap = self.sz(12)
            mw = (x1 - x0 - gap * (count - 1)) / count
            colors = [CYAN, VIOLET, AMBER]
            for i, metric in enumerate(metrics[:count]):
                mx0 = x0 + i * (mw + gap)
                mx1 = mx0 + mw
                color = colors[i % len(colors)]
                card(draw, (mx0, y0, mx1, y1), color, 4, self.sz(14))
                draw.text((mx0 + self.sz(16), y0 + self.sz(10)), metric["label"], font=label_font, fill=color)
                draw.text((mx0 + self.sz(16), y0 + self.sz(46)), metric["text"], font=value_font, fill=WHITE)
                sparkline(
                    draw,
                    (mx0 + self.sz(12), y0 + (y1 - y0) * 0.58, mx1 - self.sz(12), y1 - self.sz(12)),
                    metric.get("hist") or [],
                    color,
                )
            return
        card(draw, box, AMBER, 4, self.sz(14))
        draw.text((x0 + self.sz(20), y0 + self.sz(12)), "PROMETHEUS   WAITING", font=wait_font, fill=AMBER)
        url = str(self.cfg.get("prometheus_url") or "http://127.0.0.1:9090")
        draw.text((x0 + self.sz(20), y0 + self.sz(56)), url, font=sub_font, fill=MUTED)
        snap = self.s.snapshot
        live = f"LOAD  {snap.get('load', '-')}      RX {rate_text(snap.get('rx', 0))}   TX {rate_text(snap.get('tx', 0))}"
        draw.text((x0 + self.sz(20), y0 + self.sz(90)), live, font=sub_font, fill=WHITE)
        mid = (x0 + x1) / 2
        spark_top = y0 + self.sz(128)
        if spark_top < y1 - self.sz(16):
            sparkline(draw, (x0 + self.sz(16), spark_top, mid - self.sz(8), y1 - self.sz(12)), self.s.load_hist, AMBER)
            peak = max(list(self.s.rx_hist) + list(self.s.tx_hist) + [1.0])
            sparkline(draw, (mid + self.sz(8), spark_top, x1 - self.sz(16), y1 - self.sz(12)), self.s.rx_hist, CYAN, ymax=peak)

    def top_view(self, draw, view_idx):
        left, _, right, _ = self.frame_box()
        body_top = self.header(draw, view_idx)
        foot = self.footer(draw)
        gap = self.sz(12)
        snap = self.s.snapshot
        chart_h = int((foot - body_top) * 0.30)
        label_font = load_font(self.sz(28))
        value_font = load_font(self.sz(48))
        row_font = load_font(self.sz(26))
        head_font = load_font(self.sz(24))
        half = (right - left - gap) / 2
        card(draw, (left, body_top, left + half, body_top + chart_h), CYAN, 4, self.sz(14))
        card(draw, (left + half + gap, body_top, right, body_top + chart_h), EMERALD, 4, self.sz(14))
        draw.text((left + self.sz(16), body_top + self.sz(6)), f"CPU  {snap['cpu']:.0f}%", font=value_font, fill=CYAN)
        draw.text((left + half + gap + self.sz(16), body_top + self.sz(6)), f"RAM  {snap['ram_pct']:.0f}%", font=value_font, fill=EMERALD)
        sparkline(draw, (left + self.sz(12), body_top + self.sz(62), left + half - self.sz(12), body_top + chart_h - self.sz(10)), self.s.cpu_hist, CYAN, ymax=100)
        sparkline(draw, (left + half + gap + self.sz(12), body_top + self.sz(62), right - self.sz(12), body_top + chart_h - self.sz(10)), self.s.ram_hist, EMERALD, ymax=100)

        list_top = body_top + chart_h + gap
        col_w = (right - left - gap * 2) / 3
        cols = [
            (left, "TOP CPU", snap.get("by_cpu") or [], "cpu", CYAN),
            (left + col_w + gap, "TOP RAM", snap.get("by_ram") or [], "ram", EMERALD),
            (left + 2 * (col_w + gap), "DOCKER", None, "docker", VIOLET),
        ]
        for x0, title, rows, kind, color in cols:
            x1 = x0 + col_w
            card(draw, (x0, list_top, x1, foot), color, 4, self.sz(14))
            draw.text((x0 + self.sz(14), list_top + self.sz(8)), title, font=label_font, fill=color)
            y = list_top + self.sz(48)
            if kind == "docker":
                drows = snap.get("docker_rows") or []
                if not drows:
                    draw.text((x0 + self.sz(14), y), "none running", font=row_font, fill=MUTED)
                for name, status in drows[:8]:
                    draw.text((x0 + self.sz(14), y), name[:18], font=row_font, fill=WHITE)
                    y += self.sz(32)
                continue
            draw.text((x0 + self.sz(14), y), "PID", font=head_font, fill=MUTED)
            draw.text((x0 + self.sz(118), y), "NAME", font=head_font, fill=MUTED)
            pct_label = "CPU%" if kind == "cpu" else "RAM%"
            tw, _ = text_size(draw, pct_label, head_font)
            draw.text((x1 - tw - self.sz(12), y), pct_label, font=head_font, fill=MUTED)
            y += self.sz(30)
            for proc in rows[:7]:
                draw.text((x0 + self.sz(14), y), str(proc["pid"]), font=row_font, fill=MUTED)
                draw.text((x0 + self.sz(118), y), proc["name"][:11], font=row_font, fill=WHITE)
                val = f"{proc['cpu']:.1f}" if kind == "cpu" else f"{proc['ram']:.1f}"
                tw, _ = text_size(draw, val, row_font)
                draw.text((x1 - tw - self.sz(12), y), val, font=row_font, fill=color)
                y += self.sz(30)

    def prom_view(self, draw, prom, view_idx):
        left, _, right, _ = self.frame_box()
        body_top = self.header(draw, view_idx)
        foot = self.footer(draw)
        if prom.get("up"):
            self.prom_panel(draw, (left, body_top, right, foot), prom, compact=False)
            return
        gap = self.sz(12)
        snap = self.s.snapshot
        card(draw, (left, body_top, right, foot), AMBER, 4, self.sz(14))
        title_font = load_font(self.sz(40))
        sub_font = load_font(self.sz(28))
        draw.text((left + self.sz(22), body_top + self.sz(14)), "PROMETHEUS   WAITING", font=title_font, fill=AMBER)
        draw.text((left + self.sz(22), body_top + self.sz(66)), str(self.cfg.get("prometheus_url") or ""), font=sub_font, fill=MUTED)
        mid_y = body_top + self.sz(112)
        half = (right - left - gap) / 2
        lab = load_font(self.sz(30))
        draw.text((left + self.sz(22), mid_y), f"LOAD  {snap.get('load', '-')}", font=lab, fill=AMBER)
        draw.text((left + half + gap, mid_y), f"NET  RX {rate_text(snap.get('rx', 0))}   TX {rate_text(snap.get('tx', 0))}", font=lab, fill=CYAN)
        spark_top = mid_y + self.sz(44)
        sparkline(draw, (left + self.sz(16), spark_top, left + half - self.sz(8), foot - self.sz(16)), self.s.load_hist, AMBER)
        peak = max(list(self.s.rx_hist) + list(self.s.tx_hist) + [1.0])
        box = (left + half + gap, spark_top, right - self.sz(16), foot - self.sz(16))
        sparkline(draw, box, self.s.rx_hist, CYAN, ymax=peak)
        sparkline_line_only(draw, box, self.s.tx_hist, VIOLET, peak)

    def render(self, view: str, prom: dict) -> Image.Image:
        img = Image.new("RGB", (self.w, self.h), BG)
        draw = ImageDraw.Draw(img)
        idx = VIEWS.index(view) if view in VIEWS else 0
        if view == "top":
            self.top_view(draw, idx)
        elif view == "prom":
            self.prom_view(draw, prom, idx)
        else:
            self.overview(draw, prom, idx)
        return img


def sparkline_line_only(draw, box, series, color, ymax):
    x0, y0, x1, y1 = box
    vals = list(series)
    if len(vals) < 2:
        return
    peak = ymax if ymax and ymax > 0 else 1.0
    n = len(vals)
    pts = []
    for i, v in enumerate(vals):
        x = x0 + (x1 - x0) * i / (n - 1)
        frac = max(0.0, min(1.0, v / peak))
        y = y1 - (y1 - y0) * frac
        pts.append((x, y))
    draw.line(pts, fill=color, width=3)


def collect_prom(cfg, sampler: Sampler) -> dict:
    info = {"up": False, "metrics": []}
    base = prometheus_base(cfg)
    if not base:
        return info
    info["up"] = True
    timeout = float(cfg.get("prometheus_timeout_seconds", 1.5))
    rendered = []
    for item in cfg.get("metrics") or []:
        label = str(item.get("label") or "METRIC")
        query = item.get("query") or ""
        value = query_prometheus(base, query, timeout) if query else None
        hist = sampler.prom_hist.setdefault(label, deque(maxlen=sampler.hist_len))
        if value is not None:
            hist.append(value)
        rendered.append({
            "label": label,
            "text": format_metric(value, str(item.get("unit") or ""), int(item.get("decimals", 1))),
            "hist": hist,
            "color": WHITE,
        })
    info["metrics"] = rendered
    return info


def write_fb(payload: bytes) -> None:
    with open(FB_DEV, "r+b", buffering=0) as fb:
        fb.seek(0)
        fb.write(payload)


def prepare_console() -> None:
    for path, value in (
        ("/sys/class/graphics/fbcon/cursor_blink", "0"),
        ("/sys/class/graphics/fb0/blank", "0"),
    ):
        try:
            Path(path).write_text(value)
        except OSError:
            pass
    try:
        env = os.environ.copy()
        env["TERM"] = "linux"
        with open("/dev/tty1", "wb") as tty_out:
            subprocess.run(
                ["setterm", "-blank", "0", "-cursor", "off"],
                stdout=tty_out, stderr=subprocess.DEVNULL, timeout=2, env=env,
            )
    except OSError:
        pass


def save_preview(img: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--view", choices=VIEWS, default="overview")
    parser.add_argument("--preview-path", default="")
    parser.add_argument("--warmup", type=float, default=0)
    args = parser.parse_args()

    cfg = load_config()
    geom = read_fb_geometry()
    print(
        f"framebuffer {geom['width']}x{geom['height']} bpp={geom['bpp']} stride={geom['stride']} format={geom['format']}",
        flush=True,
    )
    sampler = Sampler(cfg)
    sampler.sample()
    renderer = Renderer(geom, cfg, sampler)
    refresh = float(cfg.get("refresh_seconds", 1))

    if args.preview:
        warm = args.warmup if args.warmup > 0 else 8
        end = time.monotonic() + warm
        while time.monotonic() < end:
            sampler.sample()
            time.sleep(min(refresh, 1))
        sampler.sample()
        prom = collect_prom(cfg, sampler)
        img = renderer.render(args.view, prom)
        out = Path(args.preview_path) if args.preview_path else Path("/run/fb-metrics-display-preview.png")
        try:
            save_preview(img, out)
        except OSError:
            out = Path("/tmp/display-preview.png")
            save_preview(img, out)
        print(f"preview {out}", flush=True)
        return 0

    prepare_console()
    inputs = InputWatcher()
    view_idx = VIEWS.index(args.view) if args.view in VIEWS else 0
    cycle = float(cfg.get("auto_cycle_seconds") or 0)
    last_switch = time.monotonic()
    while True:
        started = time.monotonic()
        actions = inputs.pending + inputs.poll()
        inputs.pending = []
        for action in actions:
            if action == "view0":
                view_idx = 0
            elif action == "view1":
                view_idx = 1
            elif action == "view2":
                view_idx = 2
            elif action == "next":
                view_idx = (view_idx + 1) % len(VIEWS)
            elif action == "prev":
                view_idx = (view_idx - 1) % len(VIEWS)
            last_switch = time.monotonic()
        if cycle > 0 and time.monotonic() - last_switch >= cycle:
            view_idx = (view_idx + 1) % len(VIEWS)
            last_switch = time.monotonic()
        sampler.sample()
        prom = collect_prom(cfg, sampler)
        img = renderer.render(VIEWS[view_idx], prom)
        try:
            write_fb(rgb_to_fb(img, geom))
        except OSError as exc:
            print(f"framebuffer write failed: {exc}", flush=True)
        # keep blanking off
        try:
            if read_text("/sys/class/graphics/fb0/blank") not in ("", "0"):
                Path("/sys/class/graphics/fb0/blank").write_text("0")
        except OSError:
            pass
        elapsed = time.monotonic() - started
        deadline = time.monotonic() + max(0.05, refresh - elapsed)
        while time.monotonic() < deadline:
            got = inputs.poll()
            if got:
                inputs.pending.extend(got)
                break
            time.sleep(0.05)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
