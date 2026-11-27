# NTP Synchroscope

A lightweight, zero-dependency Python desktop application that displays one **analog generator-style synchroscope dial** per NTP server, paired with a live rolling offset strip chart.

Built with **Python 3.10+ standard library only** (`tkinter`, `socket`, `struct`, `configparser`, `ipaddress`, `winreg`, `threading`).

## Highlights

- **Multi-server dial panel:** Automatically discovers your registered Windows Time (`W32Time`) peers from the registry, merges any extra servers from `ntpsynchroscope.conf`, or accepts one-off server overrides on the command line.
- **Analog phase-sync dial:** Damped 60 FPS needle animation, fixed `±0.5 ms` green **IN SYNC** target arc that rescales dynamically with the meter range, and **Auto** ranging with boundary hysteresis (plus manual `±1` to `±500 ms` presets).
- **Polite public/pool protection:** Automatically classifies private LAN servers (`1 s` poll) vs. public / `pool.ntp.org` servers (`16 s` poll) and honors **RFC 5905 Kiss-o'-Death (`RATE`, `DENY`, `RSTR`)** backoff with a pulsing annunciator warning lamp on each dial.
- **Live offset history chart:** Color-coded rolling strip chart (`2m` / `5m` / `15m`) with a shaded sync band and an **inter-server Δ** footer that cancels out local PC clock error.
- **Zero-dependency test suite:** 32 deterministic unit and regression tests using `unittest` and `unittest.mock`.

## Requirements

- **Python 3.10 or newer** with Tkinter (bundled with standard Windows/macOS Python installers; on Debian/Ubuntu install `python3-tk`).
- No `pip` packages required.

## Quick Start

```powershell
# Run using Windows Registry peers + ntpsynchroscope.conf
python ntpsynchroscope.py

# Run with a custom config file
python ntpsynchroscope.py --config path\to\custom.conf

# Override servers one-off via CLI
python ntpsynchroscope.py 192.168.1.26 192.168.1.28 time.google.com
```

## Running Tests

```powershell
# Discover and run all unit & regression tests
python -m unittest discover -v

# Or run the test module directly
python tests\test_ntpsynchroscope.py
```

## Project Layout

```text
NTPSynchroscope/
├── ntpsynchroscope.py           # Main application (SNTP client, dials, strip chart, config loader)
├── ntpsynchroscope.conf         # User-editable INI configuration file
├── tests/
│   ├── __init__.py
│   └── test_ntpsynchroscope.py  # 32 unit & regression tests (offline, fully mocked)
├── Documentation/
│   ├── MANUAL.md                # Full operator manual, dial guide & config reference
│   └── CONTRIBUTE.md            # Architecture, testing & contribution guidelines
├── README.md                    # Project overview & quick start
├── LICENSE                      # MIT License
└── .gitignore
```

## Documentation

- **[Documentation/MANUAL.md](Documentation/MANUAL.md)** — How to read the dials, KoD warning lamp, strip chart, full `ntpsynchroscope.conf` reference, and Windows `W32Time` tuning tips.
- **[Documentation/CONTRIBUTE.md](Documentation/CONTRIBUTE.md)** — Architecture overview, coding conventions, and how to write and run unit/regression tests.

## License

Licensed under the [MIT License](LICENSE).
