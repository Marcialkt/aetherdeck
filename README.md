# AetherDeck

**A phone-first web panel for your HackRF or RTL-SDR on a Raspberry Pi.**
Plug the SDR into the Pi, open the panel on your phone, and listen. One install command,
no desktop, no VNC, and it is private by default: you reach it through your own
[Tailscale](https://tailscale.com) network.

[![CI](https://github.com/Marcialkt/aetherdeck/actions/workflows/ci.yml/badge.svg)](https://github.com/Marcialkt/aetherdeck/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

| Radio | Decoders |
|---|---|
| ![Radio view: frequency display, meters, spectrum and waterfall](docs/radio.png) | ![Decoders view: amateur packet / APRS and wireless sensors](docs/decoders.png) |

*Screenshots taken in demo mode (synthetic signals).*

The interface is in **English** and **Spanish**. It follows your browser language by default; you can change it in **System → Preferences → Language**. To add a language, add a dictionary to [`static/i18n.js`](static/i18n.js).

## What it does

- **Live receiver**: spectrum + waterfall, WFM / NFM / AM / USB / LSB audio streamed to the browser.
  Tap a signal to tune, drag to move, pinch to zoom.
- **RDS**: shows the name, the text and the programme type that FM stations send, also on the phone's lock screen.
- **"Find people talking"**: hops through the 2 m and 70 cm amateur bands and stops on channels where it hears *voice*, not data or noise.
- **Auto mode**: tells you what you are hearing (analog voice, data, carrier, tone) and decodes APRS and amateur packet.
- **Band names on the spectrum**: broadcast, amateur and ISM bands are marked (ITU Region 1; can be switched off).
- **Decoders**: rtl_433 (weather stations and home sensors, one card per sensor with its latest reading) and multimon-ng for amateur radio data
  (APRS, packet, Morse). It does not decode digital voice, pagers or private systems.
- **Wideband sweep**: `hackrf_sweep` on HackRF, a fast hopping sweep on RTL-SDR.
- **Recording**: audio (.wav) and raw IQ (.cs8) with a file manager in the browser.
- **Memories and memory scan** (export and import them as a file), hot-plug detection of the dongle, Pi temperature and load,
  and a **web terminal** to the Pi.
- Works as a home-screen app (PWA) on Android and iPhone.

## Install

On a Raspberry Pi 3/4/5 with Raspberry Pi OS (or any Debian / Ubuntu machine):

```bash
curl -fsSL https://raw.githubusercontent.com/Marcialkt/aetherdeck/main/install.sh | bash -s -- --tailscale
```

That command:

1. installs the Debian packages that are missing (SoapySDR, hackrf, rtl-sdr, rtl-433, multimon-ng, numpy, scipy, aiohttp),
2. copies the panel to `/opt/aetherdeck` and starts the `aetherdeck` systemd service,
3. with `--tailscale`, publishes it on your tailnet over HTTPS (`tailscale serve`).

Then open the address printed by `tailscale serve status` on your phone. Only the owner of the tailnet is let in.

Other options:

| Option | What it does |
|---|---|
| `--port 8091` | Local port of the panel. |
| `--uninstall` | Removes the service and the program (keeps your recordings in `/var/lib/aetherdeck`). |

Prefer to read before you run? Clone the repo and run `bash install.sh` from the folder.
Optional Pi tuning (CPU governor, USB buffers, smaller journal): `sudo bash scripts/optimize-pi.sh`.

### Access without Tailscale

The panel listens on `127.0.0.1` only. From your computer you can use an SSH tunnel:

```bash
ssh -L 8091:127.0.0.1:8091 pi@your-pi
# then open http://localhost:8091 and set SDR_DEV_NOAUTH=1 in the service (see below)
```

Setting `SDR_HOST=0.0.0.0` together with `SDR_DEV_NOAUTH=1` exposes the panel to your whole LAN without
any login. The web terminal is switched off automatically in that case, but anyone on the network can still
use the radio, so only do it on a network you trust.

## Configuration

Environment variables for the service (`sudo systemctl edit aetherdeck`):

| Variable | Default | Meaning |
|---|---|---|
| `SDR_PORT` | `8091` | HTTP port |
| `SDR_HOST` | `127.0.0.1` | Listen address |
| `SDR_DATA_DIR` | `/var/lib/aetherdeck` | Settings and recordings |
| `SDR_ONLY` | (all) | Only use these SDR kinds, e.g. `hackrf` |
| `SDR_EXCLUDE` | | Serials or USB product names to never touch (e.g. a dongle used by an ADS-B decoder) |
| `SDR_ALLOWED` | tailnet owner | Comma-separated Tailscale logins allowed in |
| `SDR_TERMINAL` | `1` | `0` disables the web terminal |
| `SDR_DEV_NOAUTH` | | `1` disables the login check (development only) |
| `SDR_HOSTS` | | Extra host names accepted when the login check is off (by default only `localhost` / `127.0.0.1`) |
| `SDR_DEMO` | | `1` adds a fake SDR with synthetic signals, no hardware needed |

## Try it without hardware

```bash
git clone https://github.com/Marcialkt/aetherdeck && cd aetherdeck
SDR_DEMO=1 SDR_ONLY=demo SDR_DEV_NOAUTH=1 python3 sdrpanel.py
# open http://127.0.0.1:8091
```

Needs Linux with `python3-aiohttp`, `python3-numpy` and `python3-scipy`.

## How it works

One Python process (`sdrpanel.py`, aiohttp):

- A receiver thread reads IQ samples with SoapySDR, computes the FFT for the spectrum and demodulates the
  selected channel (`DSP` class: frequency shift, two decimating FIR stages, FM/AM/SSB detectors).
- `rds.py` decodes the 57 kHz RDS subcarrier of FM stations in pure numpy.
- Spectrum and audio go to the browser as small binary WebSocket frames; settings and events as JSON.
- Sweeps and rtl_433 run as separate processes that take the SDR exclusively.
- The browser side is plain HTML/CSS/JS in `static/`, no build step.

Security model: the server binds to localhost; `tailscale serve` adds HTTPS and the
`Tailscale-User-Login` header, which the server checks against the tailnet owner (if the owner cannot be
read, nobody gets in). Cross-site requests are rejected by an Origin check, with or without login, and
without login only local host names are accepted.

## Development

```bash
pip install pytest numpy scipy aiohttp
python -m pytest -q
```

The tests run without any SDR: they check the demodulators and the RDS decoder with synthetic signals, the file API, the login check and a full demo receiver session over WebSocket.

Changes of each version: [CHANGELOG.md](CHANGELOG.md).

## Legal

AetherDeck is meant for broadcast radio, amateur radio and your own sensors. It has no digital voice decoder, no pager decoder and no presets for business or emergency
services, and it never decrypts anything. In many countries (Spain included) private radio
communications are protected: you may not record, share or use what you overhear. Respect the law
where you live.

## Credits

Built by [@Marcialkt](https://github.com/Marcialkt), with help from AI coding tools.
Uses [SoapySDR](https://github.com/pothosware/SoapySDR), [rtl_433](https://github.com/merbanan/rtl_433),
[multimon-ng](https://github.com/EliasOenal/multimon-ng) and [xterm.js](https://xtermjs.org) (MIT, bundled in `static/vendor`).

## License

[MIT](LICENSE)
