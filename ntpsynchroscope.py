#!/usr/bin/env python3
"""
NTP Synchroscope — Multi-Server Analog Phase-Sync Meter & Rolling Offset Chart
Reads registered Windows Time (W32Time) NTP peers from the registry (or CLI args),
automatically throttles public/pool servers and honors RFC 5905 Kiss-o'-Death backoff,
and plots a live rolling offset diagram below the synchroscope dials.
Uses only Python standard library.
"""

import argparse
from collections import deque
import configparser
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import math
from pathlib import Path
import queue
import re
import socket
import struct
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog

try:
    import winreg
except ImportError:
    winreg = None

# --- Configuration ---
__version__ = "1.0.0"
LAN_POLL_INTERVAL_SEC = 1.0
PUBLIC_POLL_INTERVAL_SEC = 16.0  # Polite floor for public / pool.ntp.org servers
MAX_BACKOFF_INTERVAL_SEC = 256.0
NTP_TIMEOUT_SEC = 0.8
NTP_DELTA = 2208988800  # 1900-01-01 to 1970-01-01 in seconds
EMA_ALPHA = 0.35

DEFAULT_FALLBACK_SERVERS = ["192.168.1.26", "192.168.1.28"]
SCALE_PRESETS_MS = [1.0, 2.0, 5.0, 10.0, 50.0, 500.0]
AUTO_SCALE_STEPS_MS = [1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 5000.0]
DEFAULT_SCALE_MS = 5.0
IN_SYNC_TOLERANCE_MS = 0.5  # Fixed +/- ms window shown by the green arc & chart band
WARN_TOLERANCE_MS = 1.0     # Outer +/- ms caution window shown by the yellow arc behind green

CHART_WINDOWS_SEC = [("2m", 120), ("5m", 300), ("15m", 900)]
DEFAULT_CHART_WINDOW_SEC = 300
MAX_HISTORY_SEC = 960

DIAL_SIZE = 330
TRACE_COLORS = ["#00d2ff", "#ff9f43", "#c56cf0", "#feca57", "#ff6b81", "#1abc9c"]
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "ntpsynchroscope.conf"


@dataclass
class AppConfig:
    include_registry: bool = True
    extra_servers: list[str] = field(default_factory=list)
    fallback_servers: list[str] = field(default_factory=lambda: list(DEFAULT_FALLBACK_SERVERS))
    lan_interval_sec: float = LAN_POLL_INTERVAL_SEC
    public_interval_sec: float = PUBLIC_POLL_INTERVAL_SEC
    max_backoff_sec: float = MAX_BACKOFF_INTERVAL_SEC
    timeout_sec: float = NTP_TIMEOUT_SEC
    ema_alpha: float = EMA_ALPHA
    auto_scale: bool = True
    default_scale_ms: float = DEFAULT_SCALE_MS
    in_sync_tolerance_ms: float = IN_SYNC_TOLERANCE_MS
    warn_tolerance_ms: float = WARN_TOLERANCE_MS
    chart_window_sec: int = DEFAULT_CHART_WINDOW_SEC
    dial_size: int = DIAL_SIZE
    config_path: str | None = None


def parse_server_list(raw: str) -> list[str]:
    """Parse comma-, space-, or newline-separated hostnames/IPs, stripping W32Time ',0x...' flags."""
    cleaned = re.sub(r",0x[0-9a-fA-F]+\b", "", raw)
    servers: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[\s,;]+", cleaned):
        host = token.strip()
        if host and host.lower() not in seen:
            seen.add(host.lower())
            servers.append(host)
    return servers


def load_config(path: str | Path | None = None) -> AppConfig:
    """
    Load settings from ntpsynchroscope.conf (INI format).
    Missing files, sections, keys, or invalid values gracefully fall back to built-in defaults.
    """
    cfg = AppConfig()
    conf_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not conf_path.is_file():
        return cfg

    parser = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    try:
        parser.read(conf_path, encoding="utf-8")
    except (OSError, configparser.Error):
        return cfg

    cfg.config_path = str(conf_path)

    def get_bool(section: str, option: str, default: bool) -> bool:
        try:
            return parser.getboolean(section, option, fallback=default)
        except ValueError:
            return default

    def get_float(section: str, option: str, default: float, min_val: float, max_val: float | None = None) -> float:
        try:
            val = parser.getfloat(section, option, fallback=default)
        except ValueError:
            return default
        if val < min_val:
            return min_val
        if max_val is not None and val > max_val:
            return max_val
        return val

    def get_int(section: str, option: str, default: int, min_val: int, max_val: int | None = None) -> int:
        try:
            val = parser.getint(section, option, fallback=default)
        except ValueError:
            return default
        if val < min_val:
            return min_val
        if max_val is not None and val > max_val:
            return max_val
        return val

    cfg.include_registry = get_bool("servers", "include_registry", cfg.include_registry)
    if parser.has_option("servers", "extra"):
        cfg.extra_servers = parse_server_list(parser.get("servers", "extra"))
    if parser.has_option("servers", "fallback"):
        parsed_fallback = parse_server_list(parser.get("servers", "fallback"))
        if parsed_fallback:
            cfg.fallback_servers = parsed_fallback

    cfg.lan_interval_sec = get_float("polling", "lan_interval_sec", cfg.lan_interval_sec, 0.2, 300.0)
    cfg.public_interval_sec = get_float("polling", "public_interval_sec", cfg.public_interval_sec, 4.0, 3600.0)
    cfg.max_backoff_sec = get_float(
        "polling", "max_backoff_sec", cfg.max_backoff_sec, cfg.public_interval_sec, 3600.0
    )
    cfg.timeout_sec = get_float("polling", "timeout_sec", cfg.timeout_sec, 0.1, 10.0)
    cfg.ema_alpha = get_float("polling", "ema_alpha", cfg.ema_alpha, 0.05, 1.0)

    cfg.auto_scale = get_bool("display", "auto_scale", cfg.auto_scale)
    cfg.default_scale_ms = get_float("display", "default_scale_ms", cfg.default_scale_ms, 0.1, 5000.0)
    cfg.in_sync_tolerance_ms = get_float("display", "in_sync_tolerance_ms", cfg.in_sync_tolerance_ms, 0.01, 500.0)
    cfg.warn_tolerance_ms = get_float("display", "warn_tolerance_ms", cfg.warn_tolerance_ms, 0.0, 5000.0)
    cfg.chart_window_sec = get_int("display", "chart_window_sec", cfg.chart_window_sec, 30, MAX_HISTORY_SEC)
    cfg.dial_size = get_int("display", "dial_size", cfg.dial_size, 220, 600)

    return cfg


def parse_cli_args(argv: list[str] | None = None) -> tuple[str | None, list[str]]:
    """Parse CLI arguments including --help, --version, --config, and optional server overrides."""
    parser = argparse.ArgumentParser(
        prog="ntpsynchroscope",
        description=(
            "Multi-server analog NTP synchroscope & rolling offset chart. "
            "Reads registered Windows Time peers and ntpsynchroscope.conf by default."
        ),
        epilog=(
            "Examples:\n"
            "  python ntpsynchroscope.py\n"
            "  python ntpsynchroscope.py --config custom.conf\n"
            "  python ntpsynchroscope.py 192.168.1.26 192.168.1.28 time.google.com"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-c", "--config",
        dest="config_path",
        metavar="PATH",
        help="Path to a custom ntpsynchroscope.conf file.",
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "servers",
        nargs="*",
        help="Optional NTP server hostnames/IPs (overrides registry and config).",
    )

    ns = parser.parse_args(sys.argv[1:] if argv is None else argv)
    servers: list[str] = []
    seen: set[str] = set()
    for token in ns.servers:
        host = token.split(",", 1)[0].strip()
        if host and host.lower() not in seen:
            seen.add(host.lower())
            servers.append(host)
    return ns.config_path, servers


def effective_ema_alpha(base_alpha: float, interval_sec: float) -> float:
    """
    Scale EMA weight for slower poll intervals (e.g. 16s public servers) so the
    needle converges in a reasonable wall-clock time instead of lagging for >1 minute.
    """
    if base_alpha >= 1.0:
        return 1.0
    if interval_sec <= 1.0:
        return base_alpha
    scaled = 1.0 - (1.0 - base_alpha) ** interval_sec
    return max(base_alpha, min(0.85, scaled))


def get_registered_ntp_servers() -> list[str]:
    """
    Read registered NTP peers from Windows W32Time registry key:
    HKLM\\SYSTEM\\CurrentControlSet\\Services\\W32Time\\Parameters\\NtpServer
    Strips W32Time peer flags (e.g. ',0x8', ',0x9') and preserves order.
    """
    if winreg is None:
        return []

    key_path = r"SYSTEM\CurrentControlSet\Services\W32Time\Parameters"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            raw_value, _ = winreg.QueryValueEx(key, "NtpServer")
    except OSError:
        return []

    servers = []
    seen = set()
    for token in str(raw_value).split():
        host = token.split(",", 1)[0].strip()
        if host and host not in seen:
            seen.add(host)
            servers.append(host)
    return servers


def classify_host(host: str) -> tuple[bool, str | None]:
    """
    Determine whether host resolves to a private/LAN IPv4 address.
    Returns (is_lan, resolved_ip). Defaults conservatively to False (public) if unresolved.
    """
    try:
        ip_obj = ipaddress.ip_address(host)
        is_lan = ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
        return is_lan, str(ip_obj)
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, 123, socket.AF_INET, socket.SOCK_DGRAM)
        if infos:
            ip_str = infos[0][4][0]
            ip_obj = ipaddress.ip_address(ip_str)
            is_lan = ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
            return is_lan, ip_str
    except OSError:
        pass

    return False, None


def query_ntp(host: str, port: int = 123, timeout: float = NTP_TIMEOUT_SEC):
    """
    Perform an SNTP v4 query.
    Returns dict with:
      local_error_ms: local_time - server_time in ms (+ = local FAST/ahead, - = local SLOW/behind)
      delay_ms: round-trip delay in ms
      stratum: server stratum (0 = Kiss-o'-Death / unspecified, 1..15 = valid)
      leap: leap indicator (3 = unsynchronized)
      poll_exp: signed 8-bit server poll exponent (seconds = 2**poll_exp)
      ref_id: decoded reference ID string (e.g. 'GPS', 'DCF', 'GOOG', 'RATE', 'DENY', or IPv4)
      peer_ip: remote IPv4 address that responded
    """
    packet = b"\x23" + 47 * b"\0"  # LI=0, VN=4, Mode=3 (Client)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        t1 = time.time()
        p1 = time.perf_counter()
        sock.sendto(packet, (host, port))
        data, addr = sock.recvfrom(1024)
        p4 = time.perf_counter()
        t4 = time.time()

    if len(data) < 48:
        raise ValueError(f"Short NTP response ({len(data)} bytes)")

    unpacked = struct.unpack("!12I", data[:48])
    leap = (unpacked[0] >> 30) & 0x03
    stratum = (unpacked[0] >> 16) & 0xFF
    poll_exp = struct.unpack("!b", bytes([(unpacked[0] >> 8) & 0xFF]))[0]

    ref_bytes = data[12:16]
    if stratum <= 1:
        ref_id = ref_bytes.rstrip(b"\x00").decode("ascii", errors="replace") or "?"
    else:
        ref_id = ".".join(str(b) for b in ref_bytes)

    t2 = unpacked[8] + unpacked[9] / 2**32 - NTP_DELTA
    t3 = unpacked[10] + unpacked[11] / 2**32 - NTP_DELTA

    # Standard NTP offset is (server_time - local_time).
    # Negate it so positive = local clock FAST/ahead (right), negative = local clock SLOW/behind (left).
    ntp_offset_sec = ((t2 - t1) + (t3 - t4)) / 2.0
    local_error_ms = -ntp_offset_sec * 1000.0
    delay_ms = max(0.0, ((p4 - p1) - (t3 - t2)) * 1000.0)

    return {
        "local_error_ms": local_error_ms,
        "delay_ms": delay_ms,
        "stratum": stratum,
        "leap": leap,
        "poll_exp": poll_exp,
        "ref_id": ref_id,
        "peer_ip": addr[0],
    }


def pick_auto_scale(abs_ms: float, current_scale: float | None = None) -> float:
    """Choose a clean dial range with hysteresis to avoid flickering near range boundaries."""
    if current_scale is None or abs_ms > current_scale * 0.92:
        for step in AUTO_SCALE_STEPS_MS:
            if abs_ms <= step * 0.85:
                return step
        return AUTO_SCALE_STEPS_MS[-1]

    for step in AUTO_SCALE_STEPS_MS:
        if step >= current_scale:
            return current_scale
        if abs_ms <= step * 0.65:
            return step
    return current_scale


def format_tick_label(val: float, full_scale: float) -> str:
    if abs(val) < 1e-9:
        return "0"
    if full_scale >= 5.0:
        return f"{val:+.0f}"
    return f"{val:+.1f}"


class SynchroscopeDial(tk.Frame):
    """Single analog synchroscope gauge bound to one NTP server."""

    def __init__(
        self,
        parent,
        server: str,
        trace_color: str,
        size: int,
        full_scale_ms: float,
        auto_scale: bool = True,
        on_remove=None,
        config: AppConfig | None = None,
    ):
        super().__init__(parent, bg="#181a1b", padx=4, pady=4)
        self.config = config or AppConfig()
        self.server = server
        self.trace_color = trace_color
        self.on_remove = on_remove
        self.size = size
        self.cx = size // 2
        self.cy = size // 2
        self.radius = int(size * 0.40)
        self.full_scale_ms = full_scale_ms
        self.auto_scale = auto_scale
        self._has_auto_ranged = False
        self.stop_event = threading.Event()

        self.is_lan = False
        self.classified = False
        self.poll_interval_sec = self.config.public_interval_sec
        self.kod_state: str | None = None  # None, "RATE", "DENY", "RSTR"
        self.kod_active_kind: str | None = None
        self.kod_count = 0
        self._kod_blink_on: bool | None = None

        self.current_angle = 0.0
        self.target_angle = 0.0
        self.ema_error_ms: float | None = None
        self.last_raw_error_ms: float | None = None
        self.is_healthy = True
        self.result_queue: queue.Queue = queue.Queue(maxsize=4)

        self.canvas = tk.Canvas(
            self,
            width=self.size,
            height=self.size + 78,
            bg="#181a1b",
            highlightthickness=0,
        )
        self.canvas.pack()

        self.remove_btn = tk.Button(
            self,
            text="×",
            command=self._handle_remove,
            bg="#25282c",
            fg="#9aa0a6",
            activebackground="#c0392b",
            activeforeground="#ffffff",
            font=("Consolas", 9, "bold"),
            relief=tk.FLAT,
            bd=0,
            padx=5,
            pady=0,
            cursor="hand2",
        )
        self.remove_btn.place(x=self.size - 24, y=4)

        self.tick_label_ids: list[tuple[int, int]] = []
        self.outer_bezel_id = None
        self.scale_badge_id = None
        self.poll_badge_id = None
        self.warn_arc_id = None
        self.sync_arc_id = None
        self.kod_box_id = None
        self.kod_glow_id = None
        self.kod_led_id = None
        self.kod_label_id = None
        self._draw_static_dial()
        self._draw_needle_and_readouts()

        self.worker = threading.Thread(target=self._poll_loop, daemon=True)
        self.worker.start()

    def _handle_remove(self):
        if self.on_remove is not None:
            self.on_remove(self)

    def set_removable(self, removable: bool):
        if removable:
            self.remove_btn.place(x=self.size - 24, y=4)
        else:
            self.remove_btn.place_forget()

    def stop(self):
        self.stop_event.set()

    def _draw_static_dial(self):
        r = self.radius
        cx, cy = self.cx, self.cy

        # Outer metallic bezel & dark dial face
        self.outer_bezel_id = self.canvas.create_oval(
            cx - r - 15, cy - r - 15, cx + r + 15, cy + r + 15,
            fill="#25282c", outline="#5f6368", width=4,
        )
        self.canvas.create_oval(
            cx - r, cy - r, cx + r, cy + r,
            fill="#101214", outline="#3c4043", width=2,
        )

        # Yellow caution window behind the green arc (fixed +/- warn_tolerance_ms, scaled to range)
        warn_start, warn_extent, warn_visible = self._warn_arc_geometry()
        self.warn_arc_id = self.canvas.create_arc(
            cx - r + 4, cy - r + 4, cx + r - 4, cy + r - 4,
            start=warn_start,
            extent=warn_extent,
            style=tk.ARC,
            outline="#f1c40f",
            width=7,
            state=tk.NORMAL if warn_visible else tk.HIDDEN,
        )

        # Green "IN SYNC" target window at 12 o'clock (fixed +/- in_sync_tolerance_ms, scaled to range)
        arc_start, arc_extent = self._sync_arc_geometry()
        self.sync_arc_id = self.canvas.create_arc(
            cx - r + 4, cy - r + 4, cx + r - 4, cy + r - 4,
            start=arc_start, extent=arc_extent, style=tk.ARC, outline="#2ecc71", width=7,
        )

        # Top synchronization index triangle
        self.canvas.create_polygon(
            cx, cy - r + 9,
            cx - 7, cy - r - 6,
            cx + 7, cy - r - 6,
            fill="#2ecc71",
        )

        # Scale ticks (-150 deg to +150 deg)
        label_radius = r - max(28, int(r * 0.22))
        tick_font = ("Consolas", 8, "bold")
        for i in range(-10, 11):
            deg = i * 15.0
            rad = math.radians(deg - 90.0)
            is_major = (i % 2 == 0)
            inner = r - (18 if is_major else 10)
            outer = r - 4
            x1 = cx + inner * math.cos(rad)
            y1 = cy + inner * math.sin(rad)
            x2 = cx + outer * math.cos(rad)
            y2 = cy + outer * math.sin(rad)
            color = "#2ecc71" if i == 0 else ("#e8eaed" if is_major else "#5f6368")
            self.canvas.create_line(x1, y1, x2, y2, fill=color, width=2 if is_major else 1)

            if is_major:
                val = (i / 10.0) * self.full_scale_ms
                lx = cx + label_radius * math.cos(rad)
                ly = cy + label_radius * math.sin(rad)
                item_id = self.canvas.create_text(
                    lx, ly,
                    text=format_tick_label(val, self.full_scale_ms),
                    fill="#bdc1c6",
                    font=tick_font,
                )
                self.tick_label_ids.append((i, item_id))

        # Directional labels & dial legends
        label_dx = int(r * 0.40)
        label_dy = int(r * 0.25)
        dir_font = ("Consolas", 9, "bold")
        self.canvas.create_text(cx - label_dx, cy - label_dy, text="← SLOW", fill="#f39c12", font=dir_font)
        self.canvas.create_text(cx + label_dx, cy - label_dy, text="FAST →", fill="#3498db", font=dir_font)
        self.canvas.create_text(cx, cy + int(r * 0.30), text="SYNCHROSCOPE", fill="#5f6368", font=("Consolas", 8, "bold"))
        self.scale_badge_id = self.canvas.create_text(
            cx, cy + int(r * 0.43),
            text=f"±{self.full_scale_ms:g} ms",
            fill="#80868b",
            font=("Consolas", 8),
        )
        self.poll_badge_id = self.canvas.create_text(
            cx, cy + int(r * 0.56),
            text="probing...",
            fill="#80868b",
            font=("Consolas", 8, "bold"),
        )

        # Top-left recessed KoD annunciator warning lamp (dim until triggered)
        self.kod_box_id = self.canvas.create_rectangle(
            4, 4, 94, 25,
            fill="#1b1e21", outline="#32363a", width=1,
        )
        self.kod_glow_id = self.canvas.create_oval(
            9, 7, 23, 21,
            fill="", outline="", width=2,
        )
        self.kod_led_id = self.canvas.create_oval(
            11, 9, 21, 19,
            fill="#2a2d30", outline="#45494e", width=1,
        )
        self.kod_label_id = self.canvas.create_text(
            27, 14,
            text="KoD",
            anchor=tk.W,
            fill="#4f5459",
            font=("Consolas", 8, "bold"),
        )

    def _draw_needle_and_readouts(self):
        cx, cy, r = self.cx, self.cy, self.radius
        self.needle = self.canvas.create_line(
            cx, cy, cx, cy - r + 18,
            fill="#9aa0a6", width=4, capstyle=tk.ROUND,
        )
        self.counterweight = self.canvas.create_line(
            cx, cy, cx, cy + int(r * 0.20),
            fill="#9aa0a6", width=6, capstyle=tk.ROUND,
        )
        self.canvas.create_oval(
            cx - 10, cy - 10, cx + 10, cy + 10,
            fill="#2c2f33", outline="#9aa0a6", width=2,
        )

        # Server title with matching chart-trace color swatch
        self.server_title_text = self.canvas.create_text(
            cx, self.size + 10,
            text=f"● {self.server}",
            fill=self.trace_color,
            font=("Consolas", 11, "bold"),
        )
        self.readout_text = self.canvas.create_text(
            cx, self.size + 34,
            text="Local: --- ms   RTT: --- ms",
            fill="#e8eaed",
            font=("Consolas", 10, "bold"),
        )
        self.status_text = self.canvas.create_text(
            cx, self.size + 57,
            text="Polling...",
            fill="#9aa0a6",
            font=("Consolas", 9),
        )

    def _arc_geometry(self, tolerance_ms: float) -> tuple[float, float]:
        half_deg = min(150.0, (tolerance_ms / self.full_scale_ms) * 150.0)
        visual_half_deg = max(0.75, half_deg)
        return (90.0 - visual_half_deg) % 360.0, 2.0 * visual_half_deg

    def _sync_arc_geometry(self) -> tuple[float, float]:
        return self._arc_geometry(self.config.in_sync_tolerance_ms)

    def _warn_arc_geometry(self) -> tuple[float, float, bool]:
        if self.config.warn_tolerance_ms <= self.config.in_sync_tolerance_ms:
            return 90.0, 0.0, False
        start, extent = self._arc_geometry(self.config.warn_tolerance_ms)
        return start, extent, True

    def set_scale(self, full_scale_ms: float, auto: bool):
        self.auto_scale = auto
        if not auto:
            self._has_auto_ranged = False
            self._apply_scale(full_scale_ms)
        elif self.ema_error_ms is not None:
            self._has_auto_ranged = True
            self._apply_scale(pick_auto_scale(abs(self.ema_error_ms)))

    def _apply_scale(self, new_scale_ms: float):
        if abs(new_scale_ms - self.full_scale_ms) < 1e-9:
            return
        self.full_scale_ms = new_scale_ms
        for i, item_id in self.tick_label_ids:
            val = (i / 10.0) * self.full_scale_ms
            self.canvas.itemconfig(item_id, text=format_tick_label(val, self.full_scale_ms))
        warn_start, warn_extent, warn_visible = self._warn_arc_geometry()
        self.canvas.itemconfig(
            self.warn_arc_id,
            start=warn_start,
            extent=warn_extent,
            state=tk.NORMAL if warn_visible else tk.HIDDEN,
        )
        arc_start, arc_extent = self._sync_arc_geometry()
        self.canvas.itemconfig(self.sync_arc_id, start=arc_start, extent=arc_extent)
        self.canvas.itemconfig(self.scale_badge_id, text=f"±{self.full_scale_ms:g} ms")
        if self.ema_error_ms is not None:
            self._update_target_and_style()

    def _enqueue(self, item):
        try:
            self.result_queue.put_nowait(item)
        except queue.Full:
            try:
                self.result_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.result_queue.put_nowait(item)
            except queue.Full:
                pass

    def _poll_loop(self):
        cfg = self.config
        is_lan, resolved_ip = classify_host(self.server)
        self.is_lan = is_lan
        self.classified = resolved_ip is not None
        self.poll_interval_sec = cfg.lan_interval_sec if is_lan else cfg.public_interval_sec
        self._enqueue(("meta", {"is_lan": is_lan, "interval": self.poll_interval_sec, "kod": None}))

        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                res = query_ntp(self.server, timeout=cfg.timeout_sec)

                # If initial DNS failed, classify from the responding peer IP now
                if not self.classified and res.get("peer_ip"):
                    ip_obj = ipaddress.ip_address(res["peer_ip"])
                    self.is_lan = ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                    self.classified = True
                    if self.kod_state is None:
                        self.poll_interval_sec = cfg.lan_interval_sec if self.is_lan else cfg.public_interval_sec

                stratum = res["stratum"]
                ref_id = res["ref_id"]

                if stratum == 0:
                    if ref_id == "RATE":
                        poll_exp = res["poll_exp"]
                        server_floor = float(2 ** poll_exp) if 4 <= poll_exp <= 10 else 0.0
                        self.poll_interval_sec = min(
                            cfg.max_backoff_sec,
                            max(self.poll_interval_sec * 2.0, server_floor, cfg.public_interval_sec),
                        )
                        self.kod_state = "RATE"
                        self._enqueue(("kod_rate", {
                            "ref_id": ref_id,
                            "interval": self.poll_interval_sec,
                            "is_lan": self.is_lan,
                        }))
                    elif ref_id in ("DENY", "RSTR"):
                        self.kod_state = ref_id
                        self._enqueue(("kod_stop", {"ref_id": ref_id, "is_lan": self.is_lan}))
                        break
                    else:
                        self._enqueue(("unsynced", {
                            "ref_id": ref_id,
                            "interval": self.poll_interval_sec,
                            "is_lan": self.is_lan,
                        }))
                else:
                    res["ts"] = time.monotonic()
                    res["is_lan"] = self.is_lan
                    res["interval"] = self.poll_interval_sec
                    res["kod"] = self.kod_state
                    self._enqueue(("ok", res))
            except Exception as exc:
                self._enqueue(("err", str(exc)))

            elapsed = time.monotonic() - started
            wait_sec = max(0.05, self.poll_interval_sec - elapsed)
            self.stop_event.wait(wait_sec)

    def _trigger_kod_lamp(self, kod_kind: str):
        """Latch the KoD annunciator lamp and highlight the dial bezel."""
        self.kod_count += 1
        self.kod_active_kind = kod_kind
        self._kod_blink_on = None

        if kod_kind in ("DENY", "RSTR"):
            self.canvas.itemconfig(self.kod_box_id, fill="#2d1517", outline="#ff3b30")
            self.canvas.itemconfig(self.kod_led_id, fill="#ff3b30", outline="#ffb3ae")
            self.canvas.itemconfig(self.kod_glow_id, outline="#ff3b30")
            self.canvas.itemconfig(self.kod_label_id, text=f"KoD {kod_kind}", fill="#ff6b6b")
            self.canvas.itemconfig(self.outer_bezel_id, outline="#ff3b30")
        else:
            label = f"KoD ×{self.kod_count}" if self.kod_count > 1 else "KoD RATE"
            self.canvas.itemconfig(self.kod_box_id, fill="#2a2112", outline="#f39c12")
            self.canvas.itemconfig(self.kod_led_id, fill="#f39c12", outline="#fde3a7")
            self.canvas.itemconfig(self.kod_glow_id, outline="#f39c12")
            self.canvas.itemconfig(self.kod_label_id, text=label, fill="#f39c12")
            self.canvas.itemconfig(self.outer_bezel_id, outline="#f39c12")

    def _update_poll_badge(self, is_lan: bool, interval: float, kod: str | None = None):
        if kod in ("DENY", "RSTR"):
            self.canvas.itemconfig(self.poll_badge_id, text=f"KoD {kod} · STOPPED", fill="#ff6b6b")
        elif kod == "RATE":
            self.canvas.itemconfig(self.poll_badge_id, text=f"KoD RATE · {interval:g}s", fill="#f39c12")
        elif is_lan:
            self.canvas.itemconfig(self.poll_badge_id, text=f"LAN · {interval:g}s", fill="#2ecc71")
        else:
            self.canvas.itemconfig(self.poll_badge_id, text=f"PUB · {interval:g}s", fill="#f39c12")

    def process_updates(self) -> tuple[bool, tuple[float, float] | None]:
        """
        Drain queued samples.
        Returns (ui_updated, new_chart_point) where new_chart_point is (ts, local_error_ms) or None.
        """
        latest = None
        while True:
            try:
                latest = self.result_queue.get_nowait()
            except queue.Empty:
                break

        if latest is None:
            return False, None

        kind, payload = latest
        if kind == "meta":
            self._update_poll_badge(payload["is_lan"], payload["interval"], payload["kod"])
            return False, None

        if kind == "ok":
            err_ms = payload["local_error_ms"]
            delay_ms = payload["delay_ms"]
            stratum = payload["stratum"]
            leap = payload["leap"]
            ref_id = payload["ref_id"]

            self._update_poll_badge(payload["is_lan"], payload["interval"], payload["kod"])
            self.last_raw_error_ms = err_ms
            self.is_healthy = True
            if self.ema_error_ms is None:
                self.ema_error_ms = err_ms
            else:
                alpha = effective_ema_alpha(self.config.ema_alpha, payload["interval"])
                self.ema_error_ms = alpha * err_ms + (1.0 - alpha) * self.ema_error_ms

            if self.auto_scale:
                cur = self.full_scale_ms if self._has_auto_ranged else None
                self._has_auto_ranged = True
                self._apply_scale(pick_auto_scale(abs(self.ema_error_ms), cur))

            in_sync = self._update_target_and_style()
            self.canvas.itemconfig(
                self.readout_text,
                text=f"Local: {err_ms:+.3f} ms   RTT: {delay_ms:.2f} ms",
            )

            if leap == 3:
                state = "SERVER UNSYNCED"
                status_color = "#f39c12"
            elif in_sync:
                state = "LOCKED / IN-SYNC"
                status_color = "#2ecc71"
            elif self.ema_error_ms > 0:
                state = "FAST (Local Ahead)"
                status_color = "#3498db"
            else:
                state = "SLOW (Local Behind)"
                status_color = "#f39c12"

            self.canvas.itemconfig(
                self.status_text,
                text=f"S{stratum} [{ref_id}] | {state}",
                fill=status_color,
            )
            return True, (payload["ts"], err_ms)

        if kind == "kod_rate":
            self._trigger_kod_lamp("RATE")
            self._update_poll_badge(payload["is_lan"], payload["interval"], "RATE")
            self.canvas.itemconfig(self.needle, fill="#f39c12")
            self.canvas.itemconfig(self.counterweight, fill="#f39c12")
            self.canvas.itemconfig(
                self.status_text,
                text=f"KoD [RATE] | Backed off to {payload['interval']:g}s",
                fill="#f39c12",
            )
            return True, None

        if kind == "kod_stop":
            self.last_raw_error_ms = None
            self.is_healthy = False
            self._trigger_kod_lamp(payload["ref_id"])
            self._update_poll_badge(payload["is_lan"], 0, payload["ref_id"])
            self.canvas.itemconfig(self.needle, fill="#7f8c8d")
            self.canvas.itemconfig(self.counterweight, fill="#7f8c8d")
            self.canvas.itemconfig(
                self.status_text,
                text=f"KoD [{payload['ref_id']}] | Polling stopped",
                fill="#ff6b6b",
            )
            return True, None

        if kind == "unsynced":
            self._update_poll_badge(payload["is_lan"], payload["interval"], None)
            self.canvas.itemconfig(
                self.status_text,
                text=f"S0 [{payload['ref_id']}] | SERVER UNSYNCED",
                fill="#f39c12",
            )
            return True, None

        # Error / timeout
        self.last_raw_error_ms = None
        self.is_healthy = False
        self.canvas.itemconfig(self.needle, fill="#7f8c8d")
        self.canvas.itemconfig(self.counterweight, fill="#7f8c8d")
        self.canvas.itemconfig(
            self.status_text,
            text=f"Unreachable ({payload})",
            fill="#ff6b6b",
        )
        return True, None

    def _update_target_and_style(self) -> bool:
        clamped = max(-self.full_scale_ms, min(self.full_scale_ms, self.ema_error_ms))
        self.target_angle = (clamped / self.full_scale_ms) * 150.0
        abs_err = abs(self.ema_error_ms)
        in_sync = abs_err <= self.config.in_sync_tolerance_ms
        in_warn = (
            not in_sync
            and self.config.warn_tolerance_ms > self.config.in_sync_tolerance_ms
            and abs_err <= self.config.warn_tolerance_ms
        )
        color = "#2ecc71" if in_sync else ("#f1c40f" if in_warn else "#ff3b30")
        self.canvas.itemconfig(self.needle, fill=color)
        self.canvas.itemconfig(self.counterweight, fill=color)
        return in_sync

    def animate_step(self):
        self.current_angle += (self.target_angle - self.current_angle) * 0.15
        rad = math.radians(self.current_angle - 90.0)
        r = self.radius
        cx, cy = self.cx, self.cy

        tip_x = cx + (r - 18) * math.cos(rad)
        tip_y = cy + (r - 18) * math.sin(rad)
        tail_len = int(r * 0.20)
        tail_x = cx - tail_len * math.cos(rad)
        tail_y = cy - tail_len * math.sin(rad)

        self.canvas.coords(self.needle, cx, cy, tip_x, tip_y)
        self.canvas.coords(self.counterweight, cx, cy, tail_x, tail_y)

        if self.kod_active_kind is not None:
            blink_on = bool(int(time.monotonic() * 2.0) % 2)
            if blink_on != self._kod_blink_on:
                self._kod_blink_on = blink_on
                if self.kod_active_kind in ("DENY", "RSTR"):
                    glow = "#ff3b30" if blink_on else "#5c1b18"
                else:
                    glow = "#f39c12" if blink_on else "#5c3f0d"
                self.canvas.itemconfig(self.kod_glow_id, outline=glow)


class OffsetStripChart(tk.Frame):
    """Rolling multi-server offset strip chart rendered on a Tkinter Canvas."""

    def __init__(self, parent, config: AppConfig | None = None):
        super().__init__(parent, bg="#181a1b", padx=10, pady=4)
        self.config = config or AppConfig()
        self.window_sec = self.config.chart_window_sec
        self.history: dict[str, deque[tuple[float, float]]] = {}
        self.colors: dict[str, str] = {}

        header = tk.Frame(self, bg="#181a1b")
        header.pack(fill=tk.X, pady=(0, 3))

        tk.Label(
            header,
            text="OFFSET HISTORY (ms, + Local Ahead / − Local Behind)",
            bg="#181a1b",
            fg="#9aa0a6",
            font=("Consolas", 8, "bold"),
        ).pack(side=tk.LEFT)

        right_box = tk.Frame(header, bg="#181a1b")
        right_box.pack(side=tk.RIGHT)

        self.win_buttons: dict[int, tk.Button] = {}
        for label, secs in CHART_WINDOWS_SEC:
            btn = tk.Button(
                right_box,
                text=label,
                command=lambda s=secs: self.set_window(s),
                font=("Consolas", 8, "bold"),
                relief=tk.FLAT,
                bd=0,
                padx=6,
                pady=1,
                cursor="hand2",
            )
            btn.pack(side=tk.LEFT, padx=2)
            self.win_buttons[secs] = btn

        tk.Button(
            right_box,
            text="Export CSV",
            command=self._on_export_csv,
            bg="#2c2f33",
            fg="#bdc1c6",
            activebackground="#3c4043",
            font=("Consolas", 8, "bold"),
            relief=tk.FLAT,
            bd=0,
            padx=6,
            pady=1,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(6, 0))

        tk.Button(
            right_box,
            text="Clear",
            command=self.clear,
            bg="#2c2f33",
            fg="#bdc1c6",
            activebackground="#3c4043",
            font=("Consolas", 8, "bold"),
            relief=tk.FLAT,
            bd=0,
            padx=6,
            pady=1,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(4, 0))

        self.canvas = tk.Canvas(
            self,
            height=165,
            bg="#101214",
            highlightthickness=1,
            highlightbackground="#3c4043",
        )
        self.canvas.pack(fill=tk.X, expand=True)
        self.canvas.bind("<Configure>", lambda _e: self.redraw())

        self._style_window_buttons()

    def register_server(self, server: str, color: str):
        self.colors[server] = color
        if server not in self.history:
            self.history[server] = deque()

    def unregister_server(self, server: str):
        self.history.pop(server, None)
        self.colors.pop(server, None)
        self.redraw()

    def add_point(self, server: str, ts: float, error_ms: float):
        buf = self.history.setdefault(server, deque())
        buf.append((ts, error_ms))
        cutoff = ts - MAX_HISTORY_SEC
        while buf and buf[0][0] < cutoff:
            buf.popleft()

    def set_window(self, secs: int):
        self.window_sec = secs
        self._style_window_buttons()
        self.redraw()

    def _style_window_buttons(self):
        for secs, btn in self.win_buttons.items():
            if secs == self.window_sec:
                btn.configure(bg="#2ecc71", fg="#101214", activebackground="#27ae60")
            else:
                btn.configure(bg="#2c2f33", fg="#bdc1c6", activebackground="#3c4043")

    def clear(self):
        for buf in self.history.values():
            buf.clear()
        self.redraw()

    def export_csv(self, filepath: str | Path) -> int:
        """Write all recorded offset samples to CSV sorted chronologically. Returns row count."""
        wall_offset = time.time() - time.monotonic()
        rows: list[tuple[float, str, float]] = []
        for server, buf in self.history.items():
            for mono_ts, err_ms in buf:
                rows.append((mono_ts + wall_offset, server, err_ms))
        rows.sort(key=lambda r: r[0])

        with open(filepath, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["timestamp_utc", "server", "local_error_ms"])
            for epoch_ts, server, err_ms in rows:
                iso_utc = datetime.fromtimestamp(epoch_ts, tz=timezone.utc).isoformat(timespec="milliseconds")
                writer.writerow([iso_utc, server, f"{err_ms:.3f}"])
        return len(rows)

    def _on_export_csv(self):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = filedialog.asksaveasfilename(
            parent=self,
            title="Export Offset History to CSV",
            defaultextension=".csv",
            initialfile=f"ntpsynchroscope_{stamp}.csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if path:
            self.export_csv(path)

    def redraw(self):
        c = self.canvas
        c.delete("all")
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 80 or h < 60:
            return

        left, right, top, bottom = 54, 16, 14, 22
        pw = max(10, w - left - right)
        ph = max(10, h - top - bottom)

        now = time.monotonic()
        t_min = now - self.window_sec

        sync_tol = self.config.in_sync_tolerance_ms
        warn_tol = self.config.warn_tolerance_ms
        visible: dict[str, list[tuple[float, float]]] = {}
        max_abs = max(sync_tol, warn_tol) if warn_tol > sync_tol else sync_tol
        for server, buf in self.history.items():
            pts = [(t, v) for (t, v) in buf if t >= t_min]
            visible[server] = pts
            for _, v in pts:
                av = abs(v)
                if av > max_abs:
                    max_abs = av

        y_max = pick_auto_scale(max_abs)

        def to_x(t: float) -> float:
            return left + ((t - t_min) / self.window_sec) * pw

        def to_y(val: float) -> float:
            clamped = max(-y_max, min(y_max, val))
            return top + (1.0 - (clamped + y_max) / (2.0 * y_max)) * ph

        # Yellow caution band (+/- warn_tolerance_ms) behind green sync band
        if warn_tol > sync_tol:
            wy_hi = to_y(min(y_max, warn_tol))
            wy_lo = to_y(max(-y_max, -warn_tol))
            if wy_lo - wy_hi < 2:
                mid = (wy_hi + wy_lo) / 2.0
                wy_hi, wy_lo = mid - 1, mid + 1
            c.create_rectangle(left, wy_hi, left + pw, wy_lo, fill="#2a2410", outline="")

        # Green sync band (+/- in_sync_tolerance_ms)
        y_hi = to_y(min(y_max, sync_tol))
        y_lo = to_y(max(-y_max, -sync_tol))
        if y_lo - y_hi < 2:
            mid = (y_hi + y_lo) / 2.0
            y_hi, y_lo = mid - 1, mid + 1
        c.create_rectangle(left, y_hi, left + pw, y_lo, fill="#162b1f", outline="")

        # Horizontal gridlines (+y_max, +y_max/2, 0, -y_max/2, -y_max)
        for frac in (1.0, 0.5, 0.0, -0.5, -1.0):
            val = frac * y_max
            y = to_y(val)
            if frac == 0.0:
                c.create_line(left, y, left + pw, y, fill="#2ecc71", dash=(4, 4))
                lbl = "0"
                lbl_color = "#2ecc71"
            else:
                c.create_line(left, y, left + pw, y, fill="#232629")
                lbl = f"{val:+.0f}" if y_max >= 5.0 else f"{val:+.1f}"
                lbl_color = "#80868b"
            c.create_text(left - 6, y, text=lbl, anchor=tk.E, fill=lbl_color, font=("Consolas", 8))

        # Vertical time gridlines
        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            x = left + frac * pw
            c.create_line(x, top, x, top + ph, fill="#1e2124")
            age = int(round((1.0 - frac) * self.window_sec))
            if age == 0:
                tlbl = "now"
            elif age >= 60 and age % 60 == 0:
                tlbl = f"-{age // 60}m"
            else:
                tlbl = f"-{age}s"
            anchor = tk.W if frac == 0.0 else (tk.E if frac == 1.0 else tk.CENTER)
            c.create_text(x, top + ph + 11, text=tlbl, anchor=anchor, fill="#80868b", font=("Consolas", 8))

        # Plot border
        c.create_rectangle(left, top, left + pw, top + ph, outline="#3c4043")

        # Traces
        any_points = False
        for server, pts in visible.items():
            if not pts:
                continue
            any_points = True
            color = self.colors.get(server, "#ffffff")
            coords = []
            for t, v in pts:
                coords.extend((to_x(t), to_y(v)))

            if len(pts) >= 2:
                c.create_line(*coords, fill=color, width=2, smooth=False)

            # Draw point dots for sparse (public) traces and always highlight the newest point
            if len(pts) <= 40:
                for idx in range(0, len(coords), 2):
                    px, py = coords[idx], coords[idx + 1]
                    c.create_oval(px - 2.5, py - 2.5, px + 2.5, py + 2.5, fill=color, outline="")
            else:
                px, py = coords[-2], coords[-1]
                c.create_oval(px - 3, py - 3, px + 3, py + 3, fill=color, outline="#101214", width=1)

        if not any_points:
            c.create_text(
                left + pw / 2, top + ph / 2,
                text="Waiting for NTP samples...",
                fill="#5f6368",
                font=("Consolas", 9),
            )


class SynchroscopeApp:
    def __init__(self, root: tk.Tk, servers: list[str], source_label: str, config: AppConfig | None = None):
        self.root = root
        self.config = config or AppConfig()
        self.dials: list[SynchroscopeDial] = []
        self.color_index = 0
        self.current_scale_ms = self.config.default_scale_ms
        self.current_auto_scale = self.config.auto_scale
        self.closing = False

        self.root.configure(bg="#181a1b")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # --- Top Bar 1: Source & Scale Controls ---
        top_bar = tk.Frame(root, bg="#202326", padx=12, pady=7)
        top_bar.pack(fill=tk.X)

        if self.config.warn_tolerance_ms > self.config.in_sync_tolerance_ms:
            band_text = (
                f"Sync: ±{self.config.in_sync_tolerance_ms:g} ms"
                f" / Warn: ±{self.config.warn_tolerance_ms:g} ms"
            )
        else:
            band_text = f"Sync band: ±{self.config.in_sync_tolerance_ms:g} ms"

        tk.Label(
            top_bar,
            text=f"Source: {source_label}  |  {band_text}",
            bg="#202326",
            fg="#9aa0a6",
            font=("Consolas", 9),
        ).pack(side=tk.LEFT)

        controls = tk.Frame(top_bar, bg="#202326")
        controls.pack(side=tk.RIGHT)

        tk.Label(
            controls,
            text="Scale:",
            bg="#202326",
            fg="#9aa0a6",
            font=("Consolas", 9),
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.scale_buttons: dict[str, tk.Button] = {}
        for preset in SCALE_PRESETS_MS:
            key = f"{preset:g}"
            btn = tk.Button(
                controls,
                text=f"±{key}",
                command=lambda p=preset, k=key: self._select_scale(p, False, k),
                font=("Consolas", 8, "bold"),
                relief=tk.FLAT,
                bd=0,
                padx=6,
                pady=2,
                cursor="hand2",
            )
            btn.pack(side=tk.LEFT, padx=2)
            self.scale_buttons[key] = btn

        auto_btn = tk.Button(
            controls,
            text="Auto",
            command=lambda: self._select_scale(DEFAULT_SCALE_MS, True, "auto"),
            font=("Consolas", 8, "bold"),
            relief=tk.FLAT,
            bd=0,
            padx=6,
            pady=2,
            cursor="hand2",
        )
        auto_btn.pack(side=tk.LEFT, padx=(4, 0))
        self.scale_buttons["auto"] = auto_btn

        # --- Top Bar 2: Add Server Controls ---
        add_bar = tk.Frame(root, bg="#1b1e21", padx=12, pady=5)
        add_bar.pack(fill=tk.X)

        tk.Label(
            add_bar,
            text="Add NTP server:",
            bg="#1b1e21",
            fg="#9aa0a6",
            font=("Consolas", 9),
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.add_entry = tk.Entry(
            add_bar,
            width=26,
            bg="#101214",
            fg="#e8eaed",
            insertbackground="#e8eaed",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#3c4043",
            highlightcolor="#2ecc71",
            font=("Consolas", 9),
        )
        self.add_entry.pack(side=tk.LEFT, padx=(0, 6))
        self.add_entry.bind("<Return>", lambda _e: self._on_add_entry())

        tk.Button(
            add_bar,
            text="+ Add",
            command=self._on_add_entry,
            bg="#2c2f33",
            fg="#e8eaed",
            activebackground="#3c4043",
            font=("Consolas", 8, "bold"),
            relief=tk.FLAT,
            bd=0,
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        tk.Button(
            add_bar,
            text="+ time.google.com",
            command=lambda: self.add_server("time.google.com"),
            bg="#25282c",
            fg="#9aa0a6",
            activebackground="#3c4043",
            activeforeground="#e8eaed",
            font=("Consolas", 8),
            relief=tk.FLAT,
            bd=0,
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(8, 0))

        tk.Label(
            add_bar,
            text=(
                f"LAN: {self.config.lan_interval_sec:g}s poll  |  "
                f"Public/Pool: auto-throttled {self.config.public_interval_sec:g}s + KoD backoff"
            ),
            bg="#1b1e21",
            fg="#5f6368",
            font=("Consolas", 8),
        ).pack(side=tk.RIGHT)

        # --- Dials Grid ---
        self.grid_frame = tk.Frame(root, bg="#181a1b", padx=8, pady=4)
        self.grid_frame.pack()

        # --- Rolling Offset Time Diagram ---
        self.chart = OffsetStripChart(root, config=self.config)
        self.chart.pack(fill=tk.X)

        # --- Bottom Inter-Server Comparison Bar ---
        bottom_bar = tk.Frame(root, bg="#202326", padx=12, pady=6)
        bottom_bar.pack(fill=tk.X)
        self.diff_label = tk.Label(
            bottom_bar,
            text="Inter-server comparison: waiting for samples...",
            bg="#202326",
            fg="#bdc1c6",
            font=("Consolas", 9),
        )
        self.diff_label.pack()

        for server in servers:
            self.add_server(server)

        active_key = "auto" if self.current_auto_scale else f"{self.current_scale_ms:g}"
        self._style_scale_buttons(active_key)
        self._tick_ui()

    def _next_color(self) -> str:
        used = {d.trace_color for d in self.dials}
        for color in TRACE_COLORS:
            if color not in used:
                return color
        color = TRACE_COLORS[self.color_index % len(TRACE_COLORS)]
        self.color_index += 1
        return color

    def _on_add_entry(self):
        raw = self.add_entry.get().strip()
        if not raw:
            return
        host = raw.split(",", 1)[0].strip()
        if host:
            self.add_server(host)
            self.add_entry.delete(0, tk.END)

    def add_server(self, server: str):
        host = server.split(",", 1)[0].strip()
        if not host:
            return
        if any(d.server.lower() == host.lower() for d in self.dials):
            return

        color = self._next_color()
        dial = SynchroscopeDial(
            self.grid_frame,
            server=host,
            trace_color=color,
            size=self.config.dial_size,
            full_scale_ms=self.current_scale_ms,
            auto_scale=self.current_auto_scale,
            on_remove=self.remove_dial,
            config=self.config,
        )
        self.dials.append(dial)
        self.chart.register_server(host, color)
        self._relayout_dials()

    def remove_dial(self, dial: SynchroscopeDial):
        if len(self.dials) <= 1 or dial not in self.dials:
            return
        dial.stop()
        self.dials.remove(dial)
        dial.destroy()
        self.chart.unregister_server(dial.server)
        self._relayout_dials()

    def _relayout_dials(self):
        count = len(self.dials)
        cols = 2 if count == 4 else min(3, max(1, count))
        for idx, dial in enumerate(self.dials):
            dial.grid_forget()
            dial.grid(row=idx // cols, column=idx % cols, padx=4, pady=4)
            dial.set_removable(count > 1)

        self.root.title("NTP Synchroscope — " + ", ".join(d.server for d in self.dials))
        self._update_diff_bar()
        self.root.after_idle(self.chart.redraw)

    def _select_scale(self, full_scale_ms: float, auto: bool, active_key: str):
        self.current_scale_ms = full_scale_ms
        self.current_auto_scale = auto
        self._style_scale_buttons(active_key)
        for dial in self.dials:
            dial.set_scale(full_scale_ms, auto)

    def _style_scale_buttons(self, active_key: str):
        for key, btn in self.scale_buttons.items():
            if key == active_key:
                btn.configure(bg="#2ecc71", fg="#101214", activebackground="#27ae60")
            else:
                btn.configure(bg="#2c2f33", fg="#bdc1c6", activebackground="#3c4043")

    def _update_diff_bar(self):
        if len(self.dials) < 2:
            self.diff_label.configure(text="Add another server above to compare inter-server Δ")
            return

        valid = [
            (d.server, d.ema_error_ms)
            for d in self.dials
            if d.ema_error_ms is not None and d.is_healthy
        ]
        if len(valid) < 2:
            self.diff_label.configure(text="Inter-server comparison: waiting for active samples...")
            return

        if len(valid) == 2:
            (s1, e1), (s2, e2) = valid
            # e = local - server  =>  server1 - server2 = e2 - e1
            delta = e2 - e1
            self.diff_label.configure(
                text=f"Inter-server Δ ({s1} − {s2}): {delta:+.3f} ms  (independent of local PC clock)"
            )
        else:
            vals = [e for _, e in valid]
            spread = max(vals) - min(vals)
            self.diff_label.configure(
                text=f"Inter-server spread across {len(valid)} peers: {spread:.3f} ms  (independent of local PC clock)"
            )

    def _tick_ui(self):
        if self.closing:
            return
        updated = False
        chart_updated = False
        for dial in self.dials:
            changed, point = dial.process_updates()
            if changed:
                updated = True
            if point is not None:
                self.chart.add_point(dial.server, point[0], point[1])
                chart_updated = True
            dial.animate_step()

        if updated:
            self._update_diff_bar()
        if chart_updated:
            self.chart.redraw()
        self.root.after(16, self._tick_ui)

    def _on_close(self):
        self.closing = True
        for dial in self.dials:
            dial.stop()
        self.root.destroy()


def resolve_servers(config: AppConfig | None = None, argv: list[str] | None = None) -> tuple[list[str], str]:
    cfg = config or AppConfig()
    _, cli_servers = parse_cli_args(argv)
    if cli_servers:
        return cli_servers, "CLI arguments"

    combined: list[str] = []
    seen: set[str] = set()

    def extend_unique(items: list[str]):
        for host in items:
            key = host.lower()
            if host and key not in seen:
                seen.add(key)
                combined.append(host)

    reg_servers = get_registered_ntp_servers() if cfg.include_registry else []
    extend_unique(reg_servers)
    extend_unique(cfg.extra_servers)

    conf_name = Path(cfg.config_path).name if cfg.config_path else DEFAULT_CONFIG_PATH.name
    if reg_servers and cfg.extra_servers:
        return combined, f"Registry + {conf_name}"
    if reg_servers:
        return combined, r"Registry (W32Time\Parameters\NtpServer)"
    if combined:
        return combined, conf_name

    return list(cfg.fallback_servers), "Default fallback"


if __name__ == "__main__":
    config_path, _ = parse_cli_args()
    app_config = load_config(config_path)
    servers, source_label = resolve_servers(app_config)
    root = tk.Tk()
    app = SynchroscopeApp(root, servers, source_label, config=app_config)
    root.mainloop()
