# Ember · Dr.Dabber Switch 2 bridge

[![Tests](https://github.com/drewfatstacks/switch2-bridge/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/drewfatstacks/switch2-bridge/actions/workflows/tests.yml)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)
![Windows](https://img.shields.io/badge/Platform-Windows-0078D4)
![Bluetooth Low Energy](https://img.shields.io/badge/Bluetooth-BLE-0082FC?logo=bluetooth&logoColor=white)
[![MIT license](https://img.shields.io/badge/License-MIT-39834e)](LICENSE)

Control your Switch 2 from any phone, tablet or computer on your private LAN. One PC handles Bluetooth and reconnects when the Switch 2 powers on. Open the same URL on each device to check temperature and battery, adjust presets or review sessions. You can close every tab and the bridge keeps running.

**LAN access is on by default.** Use a trusted private network: anyone who can reach the bridge from that network can control the heater and view history without a password. For this PC only, add `--host 127.0.0.1`.

**Unofficial project.** Ember is independent of Dr. Dabber. The primary target is Windows with Python 3.13 and Bluetooth Low Energy (BLE). The browser itself needs no Bluetooth support.

![Ember desktop dashboard showing temperature, battery, a completed session and the seven-day chart](docs/screenshots/sessions.png)

Open a small window for the widget. Widen it to see session history, presets, lights, cleaning, device information and connection controls.

| Ready | Heating | Paused |
| :---: | :---: | :---: |
| ![Ready at 75°F with a 475°F target](docs/screenshots/ready.png) | ![Live temperature and countdown with Stop Heat available](docs/screenshots/heating.png) | ![Paused bridge showing the last recorded session](docs/screenshots/paused.png) |

## Control from your phone

Open the bridge's LAN address in Safari on your iPhone or Chrome on Android. The PC handles Bluetooth, so your phone only needs access to the same private network. On iPhone, use **Share → Add to Home Screen** for quick access.

| Ready | Heating | Session history |
| :---: | :---: | :---: |
| ![Phone widget showing battery, current temperature, target and Start](docs/screenshots/iphone-ready.png) | ![Phone widget showing the live heating countdown and Stop Heat button](docs/screenshots/iphone-heating.png) | ![Phone session history with daily totals and a seven-day chart](docs/screenshots/iphone-history.png) |

Tap the session count below the temperature to see your charts and calendar. Tap **Back** to return to the controls. Presets and settings are available in the wider layout.

*All screenshots use simulator data. The iPhone mockups show the app rendered in WebKit at a phone-sized viewport.*

## Try it without hardware

Install [Python 3.13](https://www.python.org/downloads/). Download and extract the repository ZIP or clone it, then open PowerShell in the folder containing `bridge` and `web`.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m bridge --sim
```

Open **[http://127.0.0.1:8765](http://127.0.0.1:8765)**. Look for **simulator** in the header. You can try Start, Stop Heat and the session chart without a radio or a device. Simulator history disappears when the process exits. Press **Ctrl+C** in PowerShell to stop it.

## Install and connect a Switch 2

> [!WARNING]
> In device mode, Start and cleaning commands activate a real heater. Keep the device in sight, verify which device is connected, and follow the manufacturer's safety instructions. Closing a tab, pausing the bridge or losing Bluetooth does **not** guarantee heating has stopped. Check the device directly.

Use the virtual environment from the previous step. Turn on Bluetooth and the Switch 2, close the phone app, and keep other nearby Switch 2 devices off. The bridge connects to the first matching advertisement.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m bridge --scan-only
.\.venv\Scripts\python.exe -m bridge
```

The scan prints a candidate name and address, then exits. The last command starts the bridge. Open the printed LAN URL on your phone or another computer and check for **connected**. Keep PowerShell open while using the bridge. Use `--port 9000` if port 8765 is occupied.

### Everyday controls

- **Widget:** resize the browser to about 460 × 400 pixels. The widget shows the target, current temperature, countdown and today's count. When disconnected, it can show the last recorded start instead.
- **Full view:** widen the window to at least 700 pixels for the full controls. **Release for phone** disconnects Bluetooth for 30 minutes, then resumes scanning. **Pause** stays in effect until **Resume** or a bridge restart.
- **Firmware differences:** rename, hold time, heating profile, session extension and custom colors are experimental. Some firmware versions ignore these writes. Check the device's reported values before relying on a change.

## Connect from other devices

Both device mode and the simulator listen on all IPv4 interfaces by default. No extra setup is needed in Ember.

- **On the bridge PC:** open `http://127.0.0.1:8765`.
- **On a phone, tablet or another PC:** open the address printed at startup, for example `http://192.168.1.42:8765`. If Windows asks, allow access only on **Private** networks.

To restrict access to the bridge PC, stop the bridge and restart with:

```powershell
.\.venv\Scripts\python.exe -m bridge --host 127.0.0.1
```

To listen on just one network interface, pass the PC's private IPv4 address to `--host`. Restart without `--host` to restore the default.

> [!CAUTION]
> There is **no password or encryption**. Anyone who can reach the bridge from an allowed network can control heating, read device information and export history. Only use sharing on a network where you trust every client. Never forward this port, expose it through a tunnel or publish it on the internet.

## Sessions and privacy

The bridge records transitions from idle to heating, including physical button starts while the browser is closed. Cleaning cycles are excluded. Missing durations stay blank. A heating cycle does not measure consumption.

**Sessions** includes charts, a calendar, hourly patterns and CSV export. Dates follow the browser's time zone, weeks start Sunday, and CSV timestamps use UTC. The first lifetime counter reading sets a baseline. Later increases can reveal missed cycles; Ember shows those separately without inventing start times. Charts and CSV use observed starts only.

Device mode keeps history and a device counter checkpoint under `%USERPROFILE%\.ember\sessions.sqlite3`. All browsers using the same bridge share that history. Stop the bridge before backing up or deleting the database. Redact names, identifiers, network addresses and session details before sharing logs or screenshots.

## Start automatically on Windows

After testing device mode, stop the manual process. Preview the current user's scheduled task, then install it if the paths look right:

```powershell
.\bridge\autostart\install-task.ps1 -DryRun
.\bridge\autostart\install-task.ps1
```

`Switch2Bridge` starts the bridge with LAN access at logon using `.venv\Scripts\python.exe`. It retries failures three times at one-minute intervals. Open the browser separately. Use `-Python` with an absolute interpreter path or `-Port` to override the defaults. To remove autostart:

```powershell
.\bridge\autostart\uninstall-task.ps1
```

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `no candidates` | Check Bluetooth, power and range. Disconnect the phone app and stop any other bridge instance. Retry `--scan-only` after the device boots. |
| `bridge offline` | Check the terminal for errors and use the address and port shown at startup. Reload after restarting. |
| No controls in the widget | Widen the window. Use **Service → Resume** if the bridge is paused or released. |
| Another computer cannot connect | Check the bind address, private firewall profile and network isolation. Use the PC's numeric private address, not `localhost` or a custom hostname. |
| Python cannot import `bleak` | Repeat the install command with the same virtual environment used to start the bridge. |

## Development

The [BLE adapter](bridge/bleak_transport.py) feeds a [device session](bridge/device.py). The [supervisor](bridge/supervisor.py) manages reconnects. The [HTTP server](bridge/server.py) serves the [browser app](web/index.html), accepts commands and streams updates over WebSocket. The [simulator](bridge/transport.py) uses [sample frames](bridge/fixtures.py). The earlier [Web Bluetooth client](web/legacy/) is retained for reference.

Clients posting to `/api/command` must include the boolean `sim` from the current status snapshot. A missing or mismatched mode returns HTTP 409. Reload the page and verify the device before retrying.

Run these from the repository root after installing the Python requirements. The JavaScript tests use Node's built-in test runner (tested with Node 26). No npm install or frontend build is needed.

```powershell
.\.venv\Scripts\python.exe -m unittest discover
npm test
```

The automated suites exercise protocol decoding, session state, reconnects, HTTP and WebSocket behavior, history, Windows task scripts and browser logic. They do not certify physical device behavior.

## Credits and license

Protocol research: [micahelj/dr-dabber-ha](https://github.com/micahelj/dr-dabber-ha) (frame tables, write rules and captures) and [akxmkassa/switch-studio](https://github.com/akxmkassa/switch-studio) (Web Bluetooth controls and analytics). Created in [T3 Code](https://t3.codes).

Original project code is licensed under the [MIT License](LICENSE). The bundled Archivo fonts are distributed under the [SIL Open Font License 1.1](web/fonts/OFL.txt).
