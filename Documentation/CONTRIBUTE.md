# Contributing to NTP Synchroscope

Contributions, bug fixes, and ideas are welcome. This guide covers the project's design principles, code structure, and testing requirements.

---

## Design Principles

1. **Zero external dependencies:** Both the application (`ntpsynchroscope.py`) and the test suite (`tests/test_ntpsynchroscope.py`) must run on a stock **Python 3.10+** installation with Tkinter—no third-party `pip` packages required.
2. **Never block the Tkinter UI thread:** All UDP socket I/O and DNS lookups run inside per-dial daemon worker threads (`SynchroscopeDial._poll_loop`), passing results to the UI thread through a bounded `queue.Queue`.
3. **Be a good NTP citizen:**
   - Never lower the hard clamp on `public_interval_sec` below `4.0 s` (default `16.0 s`).
   - Always honor RFC 5905 Kiss-o'-Death packets (`RATE` backoff, `DENY`/`RSTR` halt) and never treat `Stratum 0` KoD timestamps as valid clock offsets.
4. **Keep sign and sync invariants consistent:**
   - `local_error_ms = local_time − server_time` (`+` = local ahead / `FAST →` right; `-` = local behind / `← SLOW` left).
   - `LOCKED / IN-SYNC` status and the green dial arc must both use `config.in_sync_tolerance_ms`, never a percentage of `full_scale_ms`.

---

## Architecture Overview

Everything lives in [ntpsynchroscope.py](../ntpsynchroscope.py) organized into five clean layers:

| Layer | Key Symbols | Responsibility |
| :--- | :--- | :--- |
| **Config & CLI** | `AppConfig`, `load_config`, `parse_server_list`, `parse_cli_args`, `get_registered_ntp_servers`, `resolve_servers` | Loads `ntpsynchroscope.conf`, parses CLI overrides, reads Windows `W32Time` peers via `winreg`. |
| **SNTP Client** | `classify_host`, `query_ntp` | Classifies LAN vs. public IPs via `ipaddress`, sends SNTPv4 UDP packets, decodes timestamps, `stratum`, `leap`, `poll_exp`, and `ref_id`. |
| **Scale Math** | `pick_auto_scale`, `format_tick_label` | Auto-range step selection with hysteresis (`>92%` up, `≤65%` down) and dial tick formatting. |
| **Dial Widget** | `SynchroscopeDial` | Self-contained `tk.Frame` with canvas dial, scaled green sync arc, KoD annunciator lamp, per-server polling thread, EMA smoothing, and 60 FPS needle inertia. |
| **Chart & App Shell** | `OffsetStripChart`, `SynchroscopeApp` | Rolling multi-trace strip chart (`collections.deque`), toolbar controls, dynamic add/remove dial grid, and inter-server Δ bar. |

---

## Development Setup & Running Tests

No dependencies need to be installed—just use Python 3.10+ (or a clean virtual environment):

```powershell
# Run full test suite via unittest discovery
python -m unittest discover -v

# Or run the test file directly
python tests\test_ntpsynchroscope.py
```

In VS Code / Antigravity IDE, `.vscode/settings.json` (git-ignored) can enable `unittest` discovery with `"-s", "."` so right-clicking **`tests` → `Run Tests`** executes the full suite directly in the IDE.

---

## Writing Tests

All tests live in `tests/test_ntpsynchroscope.py` and follow these rules:

- **Offline & deterministic:** Never send real UDP packets or read the host's live Windows Registry in unit tests. Use the `build_ntp_packet()` helper, `FakeUDPSocket`, and `unittest.mock.patch`.
- **Clean Tkinter teardown:** UI tests in `TestTkinterUIAndRegressions` share one withdrawn `tk.Tk()` root (`setUpClass`/`tearDownClass`) and create a fresh withdrawn `tk.Toplevel` per test. Always mock `SynchroscopeDial._poll_loop` in UI tests so background network threads are not spawned.
- **Add regression tests for every bug fix:** If you fix a bug (e.g., sign inversion, Tkinter geometry error, KoD handling, config parsing), include a dedicated test method whose docstring begins with `Regression:` explaining what broke.

---

## Pull Request Checklist

Before submitting changes:

- [ ] `python -m unittest discover -v` passes with **0 failures, 0 errors, and 0 warnings**.
- [ ] No third-party dependencies were introduced.
- [ ] Any new configuration key is documented in `ntpsynchroscope.conf` and `Documentation/MANUAL.md`, with safe defaults and bounds clamping in `load_config()`.
- [ ] UI changes are verified visually (no clipped labels, responsive resizing when adding/removing dials).
- [ ] `README.md` / `Documentation/MANUAL.md` are updated if user-facing behavior changed.
