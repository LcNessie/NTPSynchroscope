#!/usr/bin/env python3
"""
Unit and regression tests for ntpsynchroscope.py.
Uses only Python standard library (unittest + unittest.mock) with zero live network
or real Windows Registry dependencies.
"""

import csv
import io
from pathlib import Path
import queue
import socket
import struct
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest import mock

ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import ntpsynchroscope as nts


def build_ntp_packet(
    *,
    leap: int = 0,
    version: int = 4,
    mode: int = 4,
    stratum: int = 2,
    poll_exp: int = 6,
    precision: int = -20,
    ref_id: bytes = b"\xc1\x00\x00\xe5",
    t2_unix: float = 1700000000.0,
    t3_unix: float = 1700000000.001,
) -> bytes:
    """Build a valid 48-byte NTPv4 server response packet for deterministic tests."""
    li_vn_mode = ((leap & 0x03) << 6) | ((version & 0x07) << 3) | (mode & 0x07)
    header_word = (
        (li_vn_mode << 24)
        | ((stratum & 0xFF) << 16)
        | ((poll_exp & 0xFF) << 8)
        | (precision & 0xFF)
    )
    ref_int = struct.unpack("!I", ref_id[:4].ljust(4, b"\x00"))[0]

    def to_ntp_ts(unix_sec: float) -> tuple[int, int]:
        ntp_sec = unix_sec + nts.NTP_DELTA
        sec_int = int(ntp_sec)
        frac = int(round((ntp_sec - sec_int) * (2**32))) & 0xFFFFFFFF
        return sec_int, frac

    t2_s, t2_f = to_ntp_ts(t2_unix)
    t3_s, t3_f = to_ntp_ts(t3_unix)
    return struct.pack(
        "!12I",
        header_word,
        0,       # root delay
        0,       # root dispersion
        ref_int, # reference ID
        0, 0,    # reference timestamp
        0, 0,    # originate timestamp
        t2_s, t2_f,
        t3_s, t3_f,
    )


class FakeUDPSocket:
    """Context-manager mock for socket.socket returning a scripted NTP payload."""

    def __init__(self, payload: bytes, peer_ip: str = "192.168.1.26"):
        self.payload = payload
        self.peer_ip = peer_ip
        self.sent = []
        self.timeout = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def settimeout(self, value):
        self.timeout = value

    def sendto(self, data, addr):
        self.sent.append((data, addr))
        return len(data)

    def recvfrom(self, _bufsize):
        return self.payload, (self.peer_ip, 123)


class TestQueryNtp(unittest.TestCase):
    """Unit & regression tests for SNTP packet parsing, sign convention, and RTT."""

    def _run_query(self, packet: bytes, t1: float, t4: float, p1: float, p4: float, peer_ip: str = "192.168.1.26"):
        fake_sock = FakeUDPSocket(packet, peer_ip=peer_ip)
        with (
            mock.patch.object(nts.socket, "socket", return_value=fake_sock),
            mock.patch.object(nts.time, "time", side_effect=[t1, t4]),
            mock.patch.object(nts.time, "perf_counter", side_effect=[p1, p4]),
        ):
            return nts.query_ntp(peer_ip)

    def test_sign_convention_local_ahead_is_positive(self):
        """Regression: when local clock is FAST (ahead of server), local_error_ms must be positive."""
        # Server true time is 1700000000.000; local clock reads +3.5 ms ahead; 2 ms RTT.
        t_server = 1700000000.000
        pkt = build_ntp_packet(t2_unix=t_server, t3_unix=t_server)
        res = self._run_query(
            pkt,
            t1=t_server + 0.0035 - 0.001,
            t4=t_server + 0.0035 + 0.001,
            p1=10.000,
            p4=10.002,
        )
        self.assertAlmostEqual(res["local_error_ms"], +3.5, places=3)
        self.assertAlmostEqual(res["delay_ms"], 2.0, places=3)

    def test_sign_convention_local_behind_is_negative(self):
        """Regression: when local clock is SLOW (behind server), local_error_ms must be negative."""
        t_server = 1700000000.000
        pkt = build_ntp_packet(t2_unix=t_server, t3_unix=t_server + 0.002)
        res = self._run_query(
            pkt,
            t1=t_server - 0.00425 - 0.009,
            t4=t_server + 0.002 - 0.00425 + 0.009,
            p1=50.000,
            p4=50.020,
        )
        self.assertAlmostEqual(res["local_error_ms"], -4.25, places=3)
        # delay = (p4 - p1) - (t3 - t2) = 20ms - 2ms = 18ms
        self.assertAlmostEqual(res["delay_ms"], 18.0, places=3)

    def test_negative_lan_rtt_clamped_to_zero(self):
        """Regression: perf_counter vs server timestamp jitter must never produce negative RTT."""
        t_server = 1700000000.000
        pkt = build_ntp_packet(t2_unix=t_server, t3_unix=t_server + 0.005)
        res = self._run_query(pkt, t1=t_server, t4=t_server + 0.001, p1=1.000, p4=1.001)
        self.assertEqual(res["delay_ms"], 0.0)

    def test_stratum1_ascii_and_stratum2_ipv4_ref_ids(self):
        pkt_s1 = build_ntp_packet(stratum=1, ref_id=b"DCF\x00", poll_exp=4)
        res_s1 = self._run_query(pkt_s1, 1700000000.0, 1700000000.001, 1.0, 1.001)
        self.assertEqual(res_s1["stratum"], 1)
        self.assertEqual(res_s1["ref_id"], "DCF")
        self.assertEqual(res_s1["poll_exp"], 4)

        pkt_s2 = build_ntp_packet(stratum=2, ref_id=bytes([193, 0, 0, 229]), poll_exp=-6)
        res_s2 = self._run_query(pkt_s2, 1700000000.0, 1700000000.001, 1.0, 1.001)
        self.assertEqual(res_s2["stratum"], 2)
        self.assertEqual(res_s2["ref_id"], "193.0.0.229")
        self.assertEqual(res_s2["poll_exp"], -6)

    def test_kod_and_leap_indicator_decoding(self):
        pkt = build_ntp_packet(leap=3, stratum=0, ref_id=b"RATE", poll_exp=6)
        res = self._run_query(pkt, 1700000000.0, 1700000000.001, 1.0, 1.001)
        self.assertEqual(res["leap"], 3)
        self.assertEqual(res["stratum"], 0)
        self.assertEqual(res["ref_id"], "RATE")
        self.assertEqual(res["poll_exp"], 6)

    def test_short_packet_raises_value_error(self):
        with self.assertRaises(ValueError):
            self._run_query(b"\x24" * 12, 1.0, 1.0, 1.0, 1.0)


class TestServerDiscovery(unittest.TestCase):
    """Unit tests for Windows Registry peer discovery and CLI override precedence."""

    def test_registry_strips_flags_and_deduplicates(self):
        fake_winreg = mock.MagicMock()
        fake_winreg.HKEY_LOCAL_MACHINE = object()
        fake_winreg.QueryValueEx.return_value = (
            "192.168.1.26,0x8  192.168.1.28,0x9 192.168.1.26,0x1 ",
            1,
        )
        with mock.patch.object(nts, "winreg", fake_winreg):
            servers = nts.get_registered_ntp_servers()
        self.assertEqual(servers, ["192.168.1.26", "192.168.1.28"])

    def test_registry_unavailable_or_oserror_returns_empty(self):
        with mock.patch.object(nts, "winreg", None):
            self.assertEqual(nts.get_registered_ntp_servers(), [])

        fake_winreg = mock.MagicMock()
        fake_winreg.OpenKey.side_effect = OSError("Access denied")
        with mock.patch.object(nts, "winreg", fake_winreg):
            self.assertEqual(nts.get_registered_ntp_servers(), [])

    def test_resolve_servers_precedence(self):
        # 1. CLI args win over registry
        with (
            mock.patch.object(nts.sys, "argv", ["ntpsynchroscope.py", "time.google.com,0x8", "192.168.1.26", "time.google.com"]),
            mock.patch.object(nts, "get_registered_ntp_servers", return_value=["192.168.1.28"]),
        ):
            servers, src = nts.resolve_servers()
            self.assertEqual(servers, ["time.google.com", "192.168.1.26"])
            self.assertEqual(src, "CLI arguments")

        # 2. Registry used when no CLI args
        with (
            mock.patch.object(nts.sys, "argv", ["ntpsynchroscope.py"]),
            mock.patch.object(nts, "get_registered_ntp_servers", return_value=["192.168.1.26", "192.168.1.28"]),
        ):
            servers, src = nts.resolve_servers()
            self.assertEqual(servers, ["192.168.1.26", "192.168.1.28"])
            self.assertIn("Registry", src)

        # 3. Default fallback when registry returns empty
        with (
            mock.patch.object(nts.sys, "argv", ["ntpsynchroscope.py"]),
            mock.patch.object(nts, "get_registered_ntp_servers", return_value=[]),
        ):
            servers, src = nts.resolve_servers()
            self.assertEqual(servers, nts.DEFAULT_FALLBACK_SERVERS)
            self.assertEqual(src, "Default fallback")


class TestClassifyHost(unittest.TestCase):
    """Unit tests for LAN vs. public/pool server auto-detection."""

    def test_literal_private_and_public_ips(self):
        for ip in ("192.168.1.26", "10.0.0.5", "172.16.4.2", "127.0.0.1", "169.254.1.10"):
            is_lan, resolved = nts.classify_host(ip)
            self.assertTrue(is_lan, f"Expected LAN=True for {ip}")
            self.assertEqual(resolved, ip)

        for ip in ("216.239.35.12", "192.42.116.40", "1.1.1.1"):
            is_lan, resolved = nts.classify_host(ip)
            self.assertFalse(is_lan, f"Expected LAN=False for {ip}")
            self.assertEqual(resolved, ip)

    def test_dns_hostnames_and_failure_fallback(self):
        fake_pub = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("216.239.35.12", 123))]
        with mock.patch.object(nts.socket, "getaddrinfo", return_value=fake_pub):
            self.assertEqual(nts.classify_host("time.google.com"), (False, "216.239.35.12"))

        fake_lan = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("192.168.1.29", 123))]
        with mock.patch.object(nts.socket, "getaddrinfo", return_value=fake_lan):
            self.assertEqual(nts.classify_host("pi-dcf77.local"), (True, "192.168.1.29"))

        # DNS failure must conservatively throttle as non-LAN
        with mock.patch.object(nts.socket, "getaddrinfo", side_effect=socket.gaierror("fail")):
            self.assertEqual(nts.classify_host("unreachable.example"), (False, None))


class TestScaleAndFormatting(unittest.TestCase):
    """Unit & regression tests for auto-range hysteresis and tick formatting."""

    def test_initial_auto_scale_selection(self):
        self.assertEqual(nts.pick_auto_scale(0.3), 1.0)
        self.assertEqual(nts.pick_auto_scale(1.5), 2.0)
        self.assertEqual(nts.pick_auto_scale(4.2), 5.0)
        self.assertEqual(nts.pick_auto_scale(332.0), 500.0)
        self.assertEqual(nts.pick_auto_scale(99999.0), nts.AUTO_SCALE_STEPS_MS[-1])

    def test_auto_scale_hysteresis_prevents_flicker(self):
        # Staying below 92% of 5ms holds 5ms
        self.assertEqual(nts.pick_auto_scale(4.5, current_scale=5.0), 5.0)
        # Exceeding 92% of 5ms steps up to 10ms
        self.assertEqual(nts.pick_auto_scale(4.7, current_scale=5.0), 10.0)
        # Dropping slightly to 4.1ms on 10ms holds 10ms (hysteresis)
        self.assertEqual(nts.pick_auto_scale(4.1, current_scale=10.0), 10.0)
        # Dropping below 65% of 5ms (3.25ms) steps back down to 5ms
        self.assertEqual(nts.pick_auto_scale(3.0, current_scale=10.0), 5.0)

    def test_format_tick_label(self):
        self.assertEqual(nts.format_tick_label(0.0, 5.0), "0")
        self.assertEqual(nts.format_tick_label(3.0, 5.0), "+3")
        self.assertEqual(nts.format_tick_label(-2.0, 5.0), "-2")
        self.assertEqual(nts.format_tick_label(0.4, 1.0), "+0.4")
        self.assertEqual(nts.format_tick_label(-0.8, 2.0), "-0.8")


class TestKodPollLoop(unittest.TestCase):
    """Regression tests for RFC 5905 Kiss-o'-Death RATE backoff and DENY/RSTR stop."""

    def _make_stub_dial(self, host: str):
        dial = object.__new__(nts.SynchroscopeDial)
        dial.config = nts.AppConfig()
        dial.server = host
        dial.stop_event = threading.Event()
        dial.result_queue = queue.Queue(maxsize=10)
        dial.is_lan = False
        dial.classified = False
        dial.poll_interval_sec = nts.PUBLIC_POLL_INTERVAL_SEC
        dial.kod_state = None
        return dial

    def test_kod_rate_doubles_poll_interval_and_honors_server_poll_floor(self):
        dial = self._make_stub_dial("pool.ntp.org")
        responses = [
            {"local_error_ms": 999.0, "delay_ms": 0.0, "stratum": 0, "leap": 3, "poll_exp": 6, "ref_id": "RATE", "peer_ip": "192.42.116.40"},
            {"local_error_ms": 999.0, "delay_ms": 0.0, "stratum": 0, "leap": 3, "poll_exp": 0, "ref_id": "RATE", "peer_ip": "192.42.116.40"},
        ]

        call_count = 0

        def fake_query(_host, **_kwargs):
            nonlocal call_count
            res = responses[call_count]
            call_count += 1
            if call_count >= len(responses):
                dial.stop_event.set()
            return res

        with (
            mock.patch.object(nts, "classify_host", return_value=(False, "192.42.116.40")),
            mock.patch.object(nts, "query_ntp", side_effect=fake_query),
            mock.patch.object(dial.stop_event, "wait", side_effect=lambda _s: dial.stop_event.is_set()),
        ):
            dial._poll_loop()

        events = []
        while not dial.result_queue.empty():
            events.append(dial.result_queue.get_nowait())

        kod_events = [payload for kind, payload in events if kind == "kod_rate"]
        self.assertEqual(len(kod_events), 2)
        # First RATE had poll_exp=6 -> 2^6 = 64s floor
        self.assertEqual(kod_events[0]["interval"], 64.0)
        # Second RATE doubles 64s -> 128s
        self.assertEqual(kod_events[1]["interval"], 128.0)
        # Never emitted bogus "ok" sample from KoD packets
        self.assertFalse(any(kind == "ok" for kind, _ in events))

    def test_kod_deny_stops_polling_immediately(self):
        dial = self._make_stub_dial("pool.ntp.org")
        query_mock = mock.Mock(
            return_value={
                "local_error_ms": 0.0,
                "delay_ms": 0.0,
                "stratum": 0,
                "leap": 3,
                "poll_exp": 0,
                "ref_id": "DENY",
                "peer_ip": "192.42.116.40",
            }
        )
        with (
            mock.patch.object(nts, "classify_host", return_value=(False, "192.42.116.40")),
            mock.patch.object(nts, "query_ntp", query_mock),
        ):
            dial._poll_loop()

        self.assertEqual(query_mock.call_count, 1)
        events = []
        while not dial.result_queue.empty():
            events.append(dial.result_queue.get_nowait())
        self.assertTrue(any(kind == "kod_stop" and p["ref_id"] == "DENY" for kind, p in events))


class TestTkinterUIAndRegressions(unittest.TestCase):
    """UI & regression tests covering Tkinter widgets, green arc scaling, sign direction, and chart."""

    @classmethod
    def setUpClass(cls):
        cls._tk_root = tk.Tk()
        cls._tk_root.withdraw()

    @classmethod
    def tearDownClass(cls):
        try:
            cls._tk_root.update_idletasks()
            cls._tk_root.destroy()
        except tk.TclError:
            pass

    def setUp(self):
        self.root = tk.Toplevel(self._tk_root)
        self.root.withdraw()

    def tearDown(self):
        try:
            if self.root.winfo_exists():
                self.root.destroy()
        except tk.TclError:
            pass

    def test_green_sync_arc_scales_with_meter_range(self):
        """Regression: green arc must represent fixed +/- IN_SYNC_TOLERANCE_MS scaled to full_scale_ms."""
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            dial = nts.SynchroscopeDial(
                self.root,
                server="192.168.1.26",
                trace_color="#00d2ff",
                size=330,
                full_scale_ms=5.0,
                auto_scale=False,
            )

        expected = [
            (1.0, 15.0, 150.0),
            (2.0, 52.5, 75.0),
            (5.0, 75.0, 30.0),
            (10.0, 82.5, 15.0),
            (50.0, 88.5, 3.0),
            (500.0, 89.25, 1.5),  # Minimum visible floor
        ]
        for scale_ms, exp_start, exp_extent in expected:
            dial.set_scale(scale_ms, auto=False)
            actual_start = float(dial.canvas.itemcget(dial.sync_arc_id, "start"))
            actual_extent = float(dial.canvas.itemcget(dial.sync_arc_id, "extent"))
            self.assertAlmostEqual(actual_start, exp_start, places=2, msg=f"scale={scale_ms}")
            self.assertAlmostEqual(actual_extent, exp_extent, places=2, msg=f"scale={scale_ms}")

    def test_lock_status_uses_fixed_tolerance_not_percentage_of_scale(self):
        """Regression: -4.0 ms on a +/- 50 ms dial must stay red / SLOW, not flip to LOCKED."""
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            dial = nts.SynchroscopeDial(
                self.root,
                server="192.168.1.26",
                trace_color="#00d2ff",
                size=330,
                full_scale_ms=50.0,
                auto_scale=False,
            )

        dial._enqueue((
            "ok",
            {
                "local_error_ms": -4.0,
                "delay_ms": 0.5,
                "stratum": 2,
                "leap": 0,
                "ref_id": "193.0.0.229",
                "ts": time.monotonic(),
                "is_lan": True,
                "interval": 1.0,
                "kod": None,
            },
        ))
        changed, point = dial.process_updates()
        self.assertTrue(changed)
        self.assertIsNotNone(point)
        self.assertLess(dial.target_angle, 0.0)  # Left = SLOW
        self.assertEqual(dial.canvas.itemcget(dial.needle, "fill"), "#ff3b30")
        self.assertIn("SLOW", dial.canvas.itemcget(dial.status_text, "text"))

        # Now feed +0.2 ms (within +/-0.5 ms) -> LOCKED / green
        dial.ema_error_ms = None
        dial._enqueue((
            "ok",
            {
                "local_error_ms": +0.2,
                "delay_ms": 0.5,
                "stratum": 2,
                "leap": 0,
                "ref_id": "193.0.0.229",
                "ts": time.monotonic(),
                "is_lan": True,
                "interval": 1.0,
                "kod": None,
            },
        ))
        dial.process_updates()
        self.assertGreater(dial.target_angle, 0.0)  # Right = FAST side of 0
        self.assertEqual(dial.canvas.itemcget(dial.needle, "fill"), "#2ecc71")
        self.assertIn("LOCKED", dial.canvas.itemcget(dial.status_text, "text"))

    def test_offset_strip_chart_construction_and_redraw(self):
        """Regression: OffsetStripChart must construct without TclError (e.g. invalid tuple pady)."""
        chart = nts.OffsetStripChart(self.root)
        chart.pack(fill=tk.X)
        chart.register_server("192.168.1.26", "#00d2ff")
        now = time.monotonic()
        chart.add_point("192.168.1.26", now - 10.0, -1.2)
        chart.add_point("192.168.1.26", now, -0.8)
        self.root.update()
        chart.set_window(120)
        chart.redraw()
        self.assertEqual(len(chart.history["192.168.1.26"]), 2)
        chart.clear()
        self.assertEqual(len(chart.history["192.168.1.26"]), 0)

    def test_app_defaults_to_auto_and_computes_inter_server_delta(self):
        """Regression: App starts in Auto mode, manages add/remove dials, and computes server1 - server2."""
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            app = nts.SynchroscopeApp(self.root, ["192.168.1.26", "192.168.1.28"], "Test")
            self.root.update()

            # Auto must be default
            self.assertTrue(app.current_auto_scale)
            self.assertTrue(all(d.auto_scale for d in app.dials))
            self.assertEqual(app.scale_buttons["auto"].cget("bg"), "#2ecc71")

            # Feed known errors: e1 = local - s1 = -1.0ms, e2 = local - s2 = -2.5ms
            # Therefore s1 - s2 = e2 - e1 = -1.5ms
            app.dials[0].ema_error_ms = -1.0
            app.dials[1].ema_error_ms = -2.5
            app._update_diff_bar()
            self.assertIn("-1.500 ms", app.diff_label.cget("text"))

            # Adding duplicate is ignored; adding new server adds dial & chart series
            app.add_server("192.168.1.26")
            self.assertEqual(len(app.dials), 2)
            app.add_server("time.google.com")
            self.assertEqual(len(app.dials), 3)
            self.assertIn("time.google.com", app.chart.history)

            # Removing down to 1 dial works; removing the last remaining dial is blocked
            app.remove_dial(app.dials[2])
            app.remove_dial(app.dials[1])
            self.assertEqual(len(app.dials), 1)
            app.remove_dial(app.dials[0])
            self.assertEqual(len(app.dials), 1)

            app._on_close()

    def test_custom_config_propagates_to_ui_and_sync_arc(self):
        cfg = nts.AppConfig(
            auto_scale=False,
            default_scale_ms=10.0,
            in_sync_tolerance_ms=1.0,
            chart_window_sec=120,
            dial_size=300,
        )
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            app = nts.SynchroscopeApp(self.root, ["192.168.1.26"], "ntpsynchroscope.conf", config=cfg)
            self.root.update()
            self.assertFalse(app.current_auto_scale)
            self.assertEqual(app.scale_buttons["10"].cget("bg"), "#2ecc71")
            self.assertEqual(app.chart.window_sec, 120)
            # +/- 1.0 ms on +/- 10.0 ms scale = +/- 15 deg -> start=75, extent=30
            dial = app.dials[0]
            self.assertAlmostEqual(float(dial.canvas.itemcget(dial.sync_arc_id, "start")), 75.0, places=2)
            self.assertAlmostEqual(float(dial.canvas.itemcget(dial.sync_arc_id, "extent")), 30.0, places=2)
            app._on_close()

    def test_kod_warning_lamp_states_and_counter(self):
        """Regression: KoD annunciator lamp starts dim, lights amber on RATE (with counter), red on DENY."""
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            dial = nts.SynchroscopeDial(
                self.root,
                server="pool.ntp.org",
                trace_color="#c56cf0",
                size=330,
                full_scale_ms=5.0,
                auto_scale=True,
            )

        # Initially dim / off
        self.assertEqual(dial.kod_count, 0)
        self.assertIsNone(dial.kod_active_kind)
        self.assertEqual(dial.canvas.itemcget(dial.kod_led_id, "fill"), "#2a2d30")
        self.assertEqual(dial.canvas.itemcget(dial.kod_label_id, "text"), "KoD")
        self.assertEqual(dial.canvas.itemcget(dial.outer_bezel_id, "outline"), "#5f6368")

        # First KoD RATE -> amber LED, amber bezel, "KoD RATE"
        dial._enqueue(("kod_rate", {"ref_id": "RATE", "interval": 32.0, "is_lan": False}))
        dial.process_updates()
        self.assertEqual(dial.kod_count, 1)
        self.assertEqual(dial.canvas.itemcget(dial.kod_led_id, "fill"), "#f39c12")
        self.assertEqual(dial.canvas.itemcget(dial.kod_label_id, "text"), "KoD RATE")
        self.assertEqual(dial.canvas.itemcget(dial.outer_bezel_id, "outline"), "#f39c12")

        # Second KoD RATE -> counter increments to "KoD ×2"
        dial._enqueue(("kod_rate", {"ref_id": "RATE", "interval": 64.0, "is_lan": False}))
        dial.process_updates()
        self.assertEqual(dial.kod_count, 2)
        self.assertEqual(dial.canvas.itemcget(dial.kod_label_id, "text"), "KoD ×2")

        # Pulse step runs cleanly without errors
        dial.animate_step()

        # KoD DENY -> red alarm LED, red bezel, "KoD DENY"
        dial._enqueue(("kod_stop", {"ref_id": "DENY", "is_lan": False}))
        dial.process_updates()
        self.assertEqual(dial.kod_active_kind, "DENY")
        self.assertEqual(dial.canvas.itemcget(dial.kod_led_id, "fill"), "#ff3b30")
        self.assertEqual(dial.canvas.itemcget(dial.kod_label_id, "text"), "KoD DENY")
        self.assertEqual(dial.canvas.itemcget(dial.outer_bezel_id, "outline"), "#ff3b30")

    def test_unreachable_and_kod_stopped_peers_excluded_from_spread(self):
        """Regression: timed-out or KoD-stopped peers must not skew the inter-server spread bar."""
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            app = nts.SynchroscopeApp(
                self.root,
                ["192.168.1.26", "192.168.1.28", "time.esa.int"],
                "Test",
            )
            self.root.update()
            app.dials[0].ema_error_ms = -1.0
            app.dials[1].ema_error_ms = -1.5
            app.dials[2].ema_error_ms = -11.0
            app._update_diff_bar()
            self.assertIn("across 3 peers: 10.000 ms", app.diff_label.cget("text"))

            # Simulate timeout on 3rd dial -> excluded from comparison
            app.dials[2]._enqueue(("err", "timed out"))
            app.dials[2].process_updates()
            app._update_diff_bar()
            self.assertFalse(app.dials[2].is_healthy)
            self.assertIn("192.168.1.26 − 192.168.1.28", app.diff_label.cget("text"))
            self.assertIn("-0.500 ms", app.diff_label.cget("text"))
            app._on_close()

    def test_four_dials_use_two_by_two_grid_and_avoid_sync_green_trace(self):
        """Regression: 4 dials lay out as 2x2 and trace colors stay distinct from #2ecc71 sync green."""
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            app = nts.SynchroscopeApp(
                self.root,
                ["192.168.1.26", "192.168.1.28", "time.google.com", "time.esa.int"],
                "Test",
            )
            self.root.update()
            positions = [(int(d.grid_info()["row"]), int(d.grid_info()["column"])) for d in app.dials]
            self.assertEqual(positions, [(0, 0), (0, 1), (1, 0), (1, 1)])
            self.assertNotIn("#2ecc71", [d.trace_color for d in app.dials])
            app._on_close()

    def test_chart_export_csv_writes_chronological_utc_rows(self):
        chart = nts.OffsetStripChart(self.root)
        base = time.monotonic()
        chart.register_server("192.168.1.26", "#00d2ff")
        chart.register_server("time.google.com", "#c56cf0")
        chart.add_point("192.168.1.26", base - 2.0, -1.125)
        chart.add_point("time.google.com", base - 5.0, +0.250)
        chart.add_point("192.168.1.26", base - 1.0, -0.900)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_csv = Path(tmpdir) / "export.csv"
            count = chart.export_csv(out_csv)
            self.assertEqual(count, 3)
            with open(out_csv, newline="", encoding="utf-8") as fh:
                rows = list(csv.reader(fh))

        self.assertEqual(rows[0], ["timestamp_utc", "server", "local_error_ms"])
        self.assertEqual([r[1] for r in rows[1:]], ["time.google.com", "192.168.1.26", "192.168.1.26"])
        self.assertEqual([r[2] for r in rows[1:]], ["0.250", "-1.125", "-0.900"])
        self.assertTrue(all(r[0].endswith("+00:00") for r in rows[1:]))

    def test_yellow_warn_arc_scales_behind_green_and_colors_needle(self):
        """Regression: yellow +/-1ms caution arc scales with range, hides at 0, and colors needle yellow."""
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            dial = nts.SynchroscopeDial(
                self.root,
                server="192.168.1.28",
                trace_color="#ff9f43",
                size=330,
                full_scale_ms=5.0,
                auto_scale=False,
            )

        # Default warn=1.0ms on +/-5ms scale -> +/-30 deg (start=60, extent=60)
        self.assertEqual(dial.canvas.itemcget(dial.warn_arc_id, "state"), "normal")
        self.assertAlmostEqual(float(dial.canvas.itemcget(dial.warn_arc_id, "start")), 60.0, places=2)
        self.assertAlmostEqual(float(dial.canvas.itemcget(dial.warn_arc_id, "extent")), 60.0, places=2)

        # On +/-2ms scale -> +/-75 deg (start=15, extent=150)
        dial.set_scale(2.0, auto=False)
        self.assertAlmostEqual(float(dial.canvas.itemcget(dial.warn_arc_id, "start")), 15.0, places=2)
        self.assertAlmostEqual(float(dial.canvas.itemcget(dial.warn_arc_id, "extent")), 150.0, places=2)

        # On +/-1ms scale -> full +/-150 deg (start=300 [equiv -60], extent=300)
        dial.set_scale(1.0, auto=False)
        self.assertAlmostEqual(float(dial.canvas.itemcget(dial.warn_arc_id, "start")), 300.0, places=2)
        self.assertAlmostEqual(float(dial.canvas.itemcget(dial.warn_arc_id, "extent")), 300.0, places=2)

        # Offset -0.75 ms (between 0.5 and 1.0 ms) -> yellow needle, still SLOW
        dial._enqueue((
            "ok",
            {
                "local_error_ms": -0.75,
                "delay_ms": 0.5,
                "stratum": 2,
                "leap": 0,
                "ref_id": "193.0.0.229",
                "ts": time.monotonic(),
                "is_lan": True,
                "interval": 1.0,
                "kod": None,
            },
        ))
        dial.process_updates()
        self.assertEqual(dial.canvas.itemcget(dial.needle, "fill"), "#f1c40f")
        self.assertIn("SLOW", dial.canvas.itemcget(dial.status_text, "text"))

        # Disabling warn band (warn_tolerance_ms = 0) hides the yellow arc
        cfg_no_warn = nts.AppConfig(warn_tolerance_ms=0.0)
        with mock.patch.object(nts.SynchroscopeDial, "_poll_loop", return_value=None):
            dial_off = nts.SynchroscopeDial(
                self.root,
                server="192.168.1.28",
                trace_color="#ff9f43",
                size=330,
                full_scale_ms=5.0,
                auto_scale=False,
                config=cfg_no_warn,
            )
        self.assertEqual(dial_off.canvas.itemcget(dial_off.warn_arc_id, "state"), "hidden")


class TestConfigFile(unittest.TestCase):
    """Unit & regression tests for ntpsynchroscope.conf loading and CLI config overrides."""

    def test_default_project_conf_loads_cleanly(self):
        self.assertTrue(nts.DEFAULT_CONFIG_PATH.is_file())
        cfg = nts.load_config(nts.DEFAULT_CONFIG_PATH)
        self.assertTrue(cfg.include_registry)
        self.assertEqual(cfg.extra_servers, [])
        self.assertEqual(cfg.lan_interval_sec, 1.0)
        self.assertEqual(cfg.public_interval_sec, 16.0)
        self.assertTrue(cfg.auto_scale)
        self.assertEqual(cfg.in_sync_tolerance_ms, 0.5)

    def test_missing_conf_returns_defaults(self):
        cfg = nts.load_config(Path(tempfile.gettempdir()) / "nonexistent_ntpsynchroscope_xyz.conf")
        self.assertIsNone(cfg.config_path)
        self.assertTrue(cfg.auto_scale)
        self.assertEqual(cfg.default_scale_ms, nts.DEFAULT_SCALE_MS)

    def test_custom_conf_parsing_clamping_and_invalid_values(self):
        content = """
        [servers]
        include_registry = false
        extra = time.google.com, 192.168.1.29,0x8
            time.cloudflare.com # inline comment
        fallback = 10.0.0.1

        [polling]
        lan_interval_sec = 0.01     # clamped up to 0.2
        public_interval_sec = 2.0   # clamped up to 4.0
        max_backoff_sec = 120.0
        timeout_sec = not_a_number  # falls back to default
        ema_alpha = 0.5

        [display]
        auto_scale = no
        default_scale_ms = 10
        in_sync_tolerance_ms = 1.25
        chart_window_sec = 900
        dial_size = 280
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            conf_file = Path(tmpdir) / "custom.conf"
            conf_file.write_text(content, encoding="utf-8")
            cfg = nts.load_config(conf_file)

        self.assertFalse(cfg.include_registry)
        self.assertEqual(cfg.extra_servers, ["time.google.com", "192.168.1.29", "time.cloudflare.com"])
        self.assertEqual(cfg.fallback_servers, ["10.0.0.1"])
        self.assertEqual(cfg.lan_interval_sec, 0.2)
        self.assertEqual(cfg.public_interval_sec, 4.0)
        self.assertEqual(cfg.max_backoff_sec, 120.0)
        self.assertEqual(cfg.timeout_sec, nts.NTP_TIMEOUT_SEC)
        self.assertEqual(cfg.ema_alpha, 0.5)
        self.assertFalse(cfg.auto_scale)
        self.assertEqual(cfg.default_scale_ms, 10.0)
        self.assertEqual(cfg.in_sync_tolerance_ms, 1.25)
        self.assertEqual(cfg.chart_window_sec, 900)
        self.assertEqual(cfg.dial_size, 280)

    def test_resolve_servers_combines_registry_and_conf_extra(self):
        cfg = nts.AppConfig(
            include_registry=True,
            extra_servers=["time.google.com", "192.168.1.26"],
            config_path="ntpsynchroscope.conf",
        )
        with mock.patch.object(nts, "get_registered_ntp_servers", return_value=["192.168.1.26", "192.168.1.28"]):
            servers, src = nts.resolve_servers(cfg, argv=[])
        self.assertEqual(servers, ["192.168.1.26", "192.168.1.28", "time.google.com"])
        self.assertEqual(src, "Registry + ntpsynchroscope.conf")

        # include_registry=False uses only conf extra servers
        cfg.include_registry = False
        servers_only_conf, src_conf = nts.resolve_servers(cfg, argv=[])
        self.assertEqual(servers_only_conf, ["time.google.com", "192.168.1.26"])
        self.assertEqual(src_conf, "ntpsynchroscope.conf")

    def test_parse_cli_args_extracts_config_flag_and_servers(self):
        path, servers = nts.parse_cli_args(["--config", "my.conf", "192.168.1.26", "time.google.com"])
        self.assertEqual(path, "my.conf")
        self.assertEqual(servers, ["192.168.1.26", "time.google.com"])

        path2, servers2 = nts.parse_cli_args(["--config=other.conf"])
        self.assertEqual(path2, "other.conf")
        self.assertEqual(servers2, [])

    def test_cli_help_and_version_exit_cleanly(self):
        """Regression: --help and --version must print info and exit 0 instead of querying '--help'."""
        for flag in ("--help", "--version"):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit) as ctx:
                    nts.parse_cli_args([flag])
            self.assertEqual(ctx.exception.code, 0)
            self.assertTrue(len(buf.getvalue()) > 0)

    def test_effective_ema_alpha_scales_for_slow_polls(self):
        """Regression: 16s public polls must converge faster than raw 1s ema_alpha=0.35."""
        self.assertAlmostEqual(nts.effective_ema_alpha(0.35, 1.0), 0.35)
        self.assertAlmostEqual(nts.effective_ema_alpha(0.35, 16.0), 0.85)
        self.assertAlmostEqual(nts.effective_ema_alpha(0.95, 16.0), 0.95)
        self.assertEqual(nts.effective_ema_alpha(1.0, 16.0), 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
