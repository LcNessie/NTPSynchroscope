# NTP Synchroscope — Operator Manual

This manual explains how to read the synchroscope dials, interpret the offset diagram and Kiss-o'-Death (KoD) warnings, configure `ntpsynchroscope.conf`, and tune Windows Time (`W32Time`) if your local PC clock drifts off scale.

---

## 1. Reading a Synchroscope Dial

Each dial compares **your local PC clock** against one NTP server.

### Sign Convention
Standard NTP computes `offset = server_time − local_time`. NTP Synchroscope negates that value to display **local clock error** (`local_time − server_time`) so the needle direction, dial ticks, and numeric readout always agree:

| Local Clock State | Value | Needle Direction | Status Label |
| :--- | :--- | :--- | :--- |
| **Behind server (slow)** | Negative (`-`) | Left (`← SLOW`) | `SLOW (Local Behind)` |
| **Within sync tolerance** | `|err| ≤ tolerance` | Inside green arc at 12 o'clock | `LOCKED / IN-SYNC` |
| **Ahead of server (fast)** | Positive (`+`) | Right (`FAST →`) | `FAST (Local Ahead)` |

### Dial Elements
- **Green IN SYNC Arc & Yellow Caution Arc (12 o'clock):** The green arc represents the tight `±in_sync_tolerance_ms` window (default **`±0.5 ms`**), layered on top of a wider yellow caution arc (`±warn_tolerance_ms`, default **`±1.0 ms`**). Both rescale dynamically whenever the meter range changes (with a `1.5°` minimum visible floor on very wide scales). Set `warn_tolerance_ms = 0` in `ntpsynchroscope.conf` to hide the yellow band.
- **Needle Color:**
  - **Green:** Smoothed (EMA) error is within `±in_sync_tolerance_ms` (`±0.5 ms`).
  - **Yellow:** Within the outer caution band (`±0.5` to `±1.0 ms`).
  - **Red:** Outside the caution band.
  - **Amber:** `KoD RATE` received on the last poll.
  - **Grey:** Server unreachable / timed out, or polling stopped after `KoD DENY` / `RSTR`.
- **Dial Center Badges:**
  - Range badge: e.g. `±2 ms`.
  - Poll-rate badge:
    - `LAN · 1s` (green) — private/local network address.
    - `PUB · 16s` (amber) — public internet / NTP pool server (auto-throttled).
    - `KoD RATE · 32s` (amber) — rate-limited and backed off.
    - `KoD DENY · STOPPED` (red) — polling halted per RFC 5905.
- **Digital Readout & Status Line:**
  - `● <server>` — colored dot matches the server's trace on the rolling offset chart below.
  - `Local: <±ms>   RTT: <ms>` — latest raw local error and round-trip time measured with `time.perf_counter()`.
  - `S<stratum> [<ref_id>] | <state>` — server stratum and decoded reference ID:
    - Stratum 1 shows ASCII source codes (e.g. `GPS`, `DCF`, `PPS`, `GOOG`, `MRS`).
    - Stratum 2+ shows the upstream IPv4 reference address.
    - `SERVER UNSYNCED` indicates `LI = 3` or `Stratum 0`.

---

## 2. Scale Modes & Auto-Ranging

Use the **Scale** buttons in the top-right bar to switch all dials between:
- **Manual presets:** `±1`, `±2`, `±5`, `±10`, `±50`, `±500` ms.
- **Auto (default):** Each dial picks the tightest clean scale from `[1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 5000]` ms with built-in hysteresis:
  - Steps **up** when smoothed error exceeds **92%** of the current full scale.
  - Steps **down** only when smoothed error drops below **65%** of a smaller range, preventing flicker near scale boundaries.

Changing the dial range never changes what counts as `LOCKED / IN-SYNC`—that always uses the fixed `in_sync_tolerance_ms`.

---

## 3. Polite Polling & KoD Warning Lamp

To avoid hammering volunteer `pool.ntp.org` servers or public NTP infrastructure:

1. **Automatic LAN vs. Public Classification:**
   - Addresses resolving to RFC 1918 private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), loopback (`127.0.0.0/8`), or link-local (`169.254.0.0/16`) poll at `lan_interval_sec` (default **`1.0 s`**).
   - All globally routable addresses (and unresolved hostnames) automatically throttle to `public_interval_sec` (default **`16.0 s`**).
2. **KoD Annunciator Warning Lamp (top-left of each dial):**
   - **Off (dim):** No Kiss-o'-Death packets received.
   - **`KoD RATE` (pulsing amber LED + amber bezel):** Server returned `Stratum 0` with `RefID = RATE`. The packet's timestamps are discarded, the poll interval doubles (or adopts the server's `poll` exponent floor, up to `max_backoff_sec`), and repeat hits increment the lamp label (`KoD ×2`, `KoD ×3`, …).
   - **`KoD DENY` / `KoD RSTR` (pulsing red LED + red bezel):** Server refused access. Per RFC 5905, the worker thread immediately stops polling that server.

---

## 4. Live Controls, Offset History Chart & Inter-Server Δ

- **Add NTP server:** Type any hostname or IPv4 address in the **Add NTP server** box and press **Enter** (or click **`+ Add`**). A one-click **`+ time.google.com`** shortcut is included.
- **Remove a server:** Click the **`×`** button in the top-right corner of any dial (available whenever 2 or more dials are open) to stop its polling thread and remove its trace.
- **Offset History Chart:**
  - Plots every active server's raw offset over a rolling **`2m`**, **`5m`**, or **`15m`** window.
  - Auto-scales symmetrically around the dashed green `0` line and shades the `±in_sync_tolerance_ms` sync band.
  - Click **`Export CSV`** to save all recorded samples (`timestamp_utc,server,local_error_ms`) to a CSV file for offline analysis.
  - Click **`Clear`** to wipe historical samples (useful after stepping your system clock).
- **Inter-Server Δ Footer:**
  - With **2 active servers**, displays `Inter-server Δ (server1 − server2) = e2 − e1`. Because `e = local − server`, your PC's own clock error cancels out completely.
  - With **3+ active servers**, displays the total peak-to-peak spread across all responding peers. Timed-out or `KoD DENY`-stopped peers are automatically excluded so stale readings don't skew the spread.

---

## 5. Configuration Reference (`ntpsynchroscope.conf`)

By default, NTP Synchroscope reads `ntpsynchroscope.conf` in the same folder as `ntpsynchroscope.py`. Missing files, sections, or keys fall back to built-in defaults; out-of-range values are safely clamped.

### Server Discovery Precedence
1. **CLI server arguments** (e.g. `python ntpsynchroscope.py 192.168.1.26 time.google.com`) — overrides everything.
2. **Windows Registry + `ntpsynchroscope.conf`:**
   - When `include_registry = true`, reads `HKLM\SYSTEM\CurrentControlSet\Services\W32Time\Parameters\NtpServer` (stripping `,0x8`/`,0x9` flags) and appends any `[servers] extra` entries.
   - When `include_registry = false`, uses only `[servers] extra`.
3. **Fallback:** `[servers] fallback` if neither of the above yields any servers.

### Keys

| Section | Key | Type | Default | Bounds | Description |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `[servers]` | `include_registry` | bool | `true` | — | Auto-load registered Windows `W32Time` peers |
| `[servers]` | `extra` | list | *(empty)* | — | Additional hosts/IPs (comma-, space-, or newline-separated) |
| `[servers]` | `fallback` | list | `192.168.1.26, 192.168.1.28` | — | Used if registry and `extra` are both empty |
| `[polling]` | `lan_interval_sec` | float | `1.0` | `0.2 .. 300.0` | Poll interval (s) for private LAN servers |
| `[polling]` | `public_interval_sec` | float | `16.0` | `4.0 .. 3600.0` | Poll interval (s) for public / pool servers |
| `[polling]` | `max_backoff_sec` | float | `256.0` | `public .. 3600.0` | Upper cap (s) for `KoD RATE` exponential backoff |
| `[polling]` | `timeout_sec` | float | `0.8` | `0.1 .. 10.0` | UDP receive timeout (s) per NTP request |
| `[polling]` | `ema_alpha` | float | `0.35` | `0.05 .. 1.0` | Needle EMA smoothing weight (higher = faster response) |
| `[display]` | `auto_scale` | bool | `true` | — | Start dials in Auto-ranging mode |
| `[display]` | `default_scale_ms` | float | `5.0` | `0.1 .. 5000.0` | Initial/fixed dial full-scale range (ms) |
| `[display]` | `in_sync_tolerance_ms` | float | `0.5` | `0.01 .. 500.0` | Fixed `±ms` window for green arc, lock status, and chart band |
| `[display]` | `warn_tolerance_ms` | float | `1.0` | `0.0 .. 5000.0` | Outer `±ms` yellow caution arc behind green (`0` hides it) |
| `[display]` | `chart_window_sec` | int | `300` | `30 .. 960` | Default chart rolling window in seconds (`120`, `300`, `900`) |
| `[display]` | `dial_size` | int | `330` | `220 .. 600` | Dial canvas width/diameter in pixels |

---

## 6. Tuning Windows Time (`W32Time`) for Millisecond Accuracy

Default Windows workstations often configure peers with flag `,0x9` (`SpecialPollInterval = 32768 s`, ~9 hours) and `UpdateInterval = 360000` (1 hour), which lets the local clock drift tens to hundreds of milliseconds.

To keep Windows tightly locked to local LAN NTP servers, run in an **Administrator PowerShell** (substituting your own server IPs):

```powershell
# Switch peers from 0x9 (SpecialPollInterval) to 0x8 (dynamic NTP polling)
w32tm /config /manualpeerlist:"192.168.1.26,0x8 192.168.1.28,0x8" /syncfromflags:manual /update

# Apply Microsoft's high-accuracy W32Time polling & discipline tuning (64s poll, 1s ticks)
$cfg = 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\Config'
Set-ItemProperty $cfg -Name MinPollInterval      -Value 6   -Type DWord
Set-ItemProperty $cfg -Name MaxPollInterval      -Value 6   -Type DWord
Set-ItemProperty $cfg -Name UpdateInterval       -Value 100 -Type DWord
Set-ItemProperty $cfg -Name FrequencyCorrectRate -Value 2   -Type DWord

Restart-Service W32Time
Start-Sleep -Seconds 2
w32tm /resync /force
w32tm /query /status
```

---

## 7. Troubleshooting

- **Dial shows `Unreachable (timed out)`:** Verify UDP port `123` is open to the target server and that an NTP daemon is listening on it.
- **`localhost` / `127.0.0.1` times out on Windows:** Workstation Windows disables `W32Time`'s `NtpServer` provider by default (`Enabled = 0`), so nothing listens locally on UDP `123`.
- **Large offset (>50 ms) on all servers:** Check `w32tm /query /status`; your PC is likely running unsynchronized off its local CMOS clock. Use the **Auto** scale button (or tune `W32Time` as shown in Section 6).
- **Public server differs by several ms from LAN servers:** Asymmetric WAN routing introduces half of the uplink/downlink latency difference into SNTP offset estimates.
