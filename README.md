# VisionAV server

An **optional** helper server for **VisionAV**, an AI smart cane for visually impaired people
(Raspberry Pi + Arduino + phone app).

The cane never depends on this server. Obstacle detection with the camera, ultrasonic sensors and
vibration all run on the cane itself, with or without internet. When the server is reachable, it adds:

- **Live link between the cane and the phone app**: alerts, what the camera sees, text that was read,
  location and SOS go to the phone; commands ("read this sign", "describe", "find…") go to the cane.
- **Cloud text reading and scene description** with the free Gemini API. The API key stays on the
  server; the cane and phone never hold it. Unsure answers are never spoken — the cane then uses its
  own offline reader.

```
 Pi (cane) ──WebSocket──┐                ┌──WebSocket── Phone app
                        └── this server ─┘
 Arduino ──USB── Pi     (safety: works with no server, no phone, no internet)
```

## Debug dashboard

Open the server's address in a browser (e.g. `https://<your-app>.onrender.com/`) and sign in with the
password set in `DASHBOARD_PASSWORD`. After sign-in you can:

- see every stick: Pi and phone online/offline, last message, dropped messages, battery, mode,
  last alert, last text read, what the camera sees, location (map link);
- follow **every message live** (filter by type / stick, search, click a line for the full JSON);
- read the **server log**;
- **control the cane** like the phone app does (read text, describe, set mode, find, stop, …);
- **test the phone app** by sending alerts / readings / a test SOS as if they came from the cane,
  and test the cane by sending a location as if it came from the phone;
- disconnect a device (it reconnects by itself);
- test cloud text reading and scene description with a photo.

Security: the password is only ever read from the environment (this repo is public). Five wrong
tries lock that address out for 15 minutes; the session cookie is HttpOnly and SameSite=Strict
(Secure over HTTPS) and lasts 12 hours; requests from other websites are refused; device tokens and
API keys are never sent to the page. Use a long password.

## Website accounts (login panel)

The project website has an **Account** page: people sign up, link their cane with its unique device ID
(like `VAV-7K3M-Q9XD-4WTA`, one per stick in `VISIONAV_DEVICES`, shown to admins in the panel), and see
their profile, emergency contact, live device status and **daily activity charts** (detections, alerts,
SOS, text readings, scene descriptions, commands). Admins also see every user and device and can assign
a cane to a user. Passwords are stored as scrypt hashes; sign-in gives a random token that the site sends
in the `Authorization` header. Wrong passwords lock an address for 15 minutes after 5 tries.

| Variable | |
|---|---|
| `ADMIN_EMAILS` | comma list; these emails become admins when they sign up |
| `DEVICE_SECRET` | 16+ random characters. Makes every cane's activation code (`VAV-XXXX-XXXX-XXXX`) permanent, so it survives restarts and can be printed on the packaging before anyone signs up. A customer types it when creating an account and the cane is linked to them automatically. Keep it private; `python3 tools/print_codes.py` lists the codes |
| `ALLOW_SIGNUP` | `0` closes public sign-up (admin emails can still register) |
| `ALLOWED_ORIGINS` | comma list of website addresses allowed to call `/api` (default `*`) |
| `DATA_DIR` / `ACCOUNTS_DB` | where the SQLite accounts file lives (default `data/accounts.db`) |

**Keep the data:** on Render's free plan the disk is erased on every restart or deploy, which would delete
all accounts and history. Attach a persistent disk (paid plan; see `render.yaml`) and set `DATA_DIR=/var/data`.

Endpoints: `POST /api/register`, `/api/login`, `/api/logout`, `GET/PATCH /api/me`, `POST /api/me/password`,
`POST /api/devices/claim`, `PATCH /api/devices/<id>`, `POST /api/devices/<id>/release`, `GET /api/activity`,
`GET /api/admin/overview`, `POST /api/admin/devices/<id>/assign`, `DELETE /api/admin/users/<id>`.

## Endpoints

| | |
|---|---|
| `GET /` | debug dashboard (sign-in page until you sign in) |
| `GET /health` | status, protocol version, whether cloud reading is on (no secrets) |
| `WS /ws` | one connection per device; first message `hello` with the device token |

The message format is in [`visionav_server/protocol.py`](visionav_server/protocol.py).

## Configuration (environment variables only — this repo is public)

| Variable | |
|---|---|
| `VISIONAV_DEVICES` | `stick1:pi:<token>,stick1:phone:<token>` — make tokens with `python -m visionav_server.make_token` |
| `GEMINI_API_KEY` | optional, free from [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |
| `GEMINI_MODEL` | optional; otherwise a fast flash-lite model is picked automatically |
| `GEMINI_LIVE_MODEL` | optional; phone voice assistant, Fast mode (default `gemini-3.8-live`) |
| `GEMINI_LIVE_THINKING_MODEL` | optional; phone voice assistant, Thinking mode (default `gemini-3.8-live-extended-thinking`) |

The phone's voice assistant asks the server for a short-lived Gemini Live ticket (an ephemeral token, single use,
30 minutes, at most one every 3 s and 40 an hour per phone) and then talks to Google directly. The key itself
never leaves the server, and tickets are never shown on the dashboard.
| `DASHBOARD_PASSWORD` | password for the dashboard; without it the dashboard is off |

## Run locally

```bash
pip install -r requirements.txt
VISIONAV_DEVICES="stick1:pi:$(python -m visionav_server.make_token),stick1:phone:$(python -m visionav_server.make_token)" \
  uvicorn visionav_server.app:app --port 8000
```
On Windows (PowerShell): `$env:VISIONAV_DEVICES="stick1:pi:<token>,stick1:phone:<token>"` then the `uvicorn` line.

## Deploy

**Render:** New → Blueprint → this repo (uses `render.yaml`), then set `VISIONAV_DEVICES` and
`GEMINI_API_KEY` and `DASHBOARD_PASSWORD` in Render's Environment settings. Every push to `main`
redeploys. **Always on:** the free plan stops after ~15 minutes without visitors, so for a dashboard
that is up 24/7 use a paid instance (`plan: starter` in `render.yaml`). The cane keeps working
offline either way and reconnects by itself.

**Docker:** `docker build -t visionav-server . && docker run -p 8000:8000 -e VISIONAV_DEVICES=... visionav-server`

## Tests

```bash
pip install -r requirements-dev.txt && python -m pytest -q
```

> This repository is updated automatically from the private VisionAV source repository whenever a
> server file changes. Edit the server there, not here.
