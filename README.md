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

## Endpoints

| | |
|---|---|
| `GET /health` | status, protocol version, whether cloud reading is on (no secrets) |
| `WS /ws` | one connection per device; first message `hello` with the device token |

The message format is in [`visionav_server/protocol.py`](visionav_server/protocol.py).

## Configuration (environment variables only — this repo is public)

| Variable | |
|---|---|
| `VISIONAV_DEVICES` | `stick1:pi:<token>,stick1:phone:<token>` — make tokens with `python -m visionav_server.make_token` |
| `GEMINI_API_KEY` | optional, free from [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |
| `GEMINI_MODEL` | optional; otherwise a fast flash-lite model is picked automatically |

## Run locally

```bash
pip install -r requirements.txt
VISIONAV_DEVICES="stick1:pi:$(python -m visionav_server.make_token),stick1:phone:$(python -m visionav_server.make_token)" \
  uvicorn visionav_server.app:app --port 8000
```
On Windows (PowerShell): `$env:VISIONAV_DEVICES="stick1:pi:<token>,stick1:phone:<token>"` then the `uvicorn` line.

## Deploy

**Render:** New → Blueprint → this repo (uses `render.yaml`), then set `VISIONAV_DEVICES` and
`GEMINI_API_KEY` in the dashboard. Every push to `main` redeploys. The free plan sleeps when idle;
the cane keeps working offline and reconnects by itself.

**Docker:** `docker build -t visionav-server . && docker run -p 8000:8000 -e VISIONAV_DEVICES=... visionav-server`

## Tests

```bash
pip install -r requirements-dev.txt && python -m pytest -q
```

> This repository is updated automatically from the private VisionAV source repository whenever a
> server file changes. Edit the server there, not here.
