"""
visionav_server/app.py  —  the VisionAV server (optional helper for the smart cane).

    GET  /health        is it up? which features are on? (no secrets)
    WS   /ws            one WebSocket per device (Pi or phone). First message: hello {token, role}
    GET  /              debug dashboard (password: env DASHBOARD_PASSWORD), see dashboard.py

Run locally:   uvicorn visionav_server.app:app --port 8000
"""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import time

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import __version__
from . import config as C
from . import protocol as P
from . import dashboard as D
from . import accounts as A
from .gemini import DESCRIBE_PROMPT, OCR_PROMPT, Gemini, decode_image
from .hub import Conn, Hub

log = logging.getLogger("visionav.server")


def create_app(settings: C.Settings = None, gemini: Gemini = None) -> Starlette:
    settings = settings or C.load()
    gemini = gemini or Gemini(settings.gemini_key, settings.gemini_model, settings.gemini_timeout_s)
    hub = Hub()
    store = A.Store(settings.accounts_db)
    store.ensure_devices((d.stick for d in settings.devices.values()), settings.device_secret)
    hub.sink = A.activity_sink(store)
    logbuf = D.LogBuffer()
    logging.getLogger("visionav").addHandler(logbuf)
    for p in settings.problems:
        log.warning("config: %s", p)

    async def health(request):
        return JSONResponse({
            "ok": True, "service": "visionav-server", "version": __version__,
            "protocol": P.PROTOCOL_VERSION, "devices_configured": len(settings.devices),
            "cloud_reading": gemini.enabled, "voice_assistant": gemini.enabled, "sticks_online": len(hub.sticks),
            "dashboard": bool(settings.dashboard_password),
        })

    async def send_error(ws: WebSocket, code: str, message: str) -> None:
        await ws.send_text(P.dumps(P.make("error", code=code, message=message)))

    async def handle_image(conn: Conn, msg: dict) -> None:
        kind = "ocr" if msg["type"] == "ocr_request" else "describe"
        rid = str(msg["request_id"])[:64]
        try:
            jpeg = decode_image(msg["image_b64"], P.MAX_IMAGE_BYTES)
        except ValueError as e:
            conn.push(P.dumps(P.make(f"{kind}_reply", request_id=rid, ok=False, text="", error=str(e))))
            return
        prompt = OCR_PROMPT if kind == "ocr" else DESCRIBE_PROMPT
        q = str(msg.get("question") or "").strip()[:200]
        if kind == "describe" and q:
            prompt += f" The user asked: {q!r}"
        res = await asyncio.to_thread(gemini.ask, jpeg, prompt)
        reply = P.make(f"{kind}_reply", request_id=rid, ok=res["ok"], text=res["text"],
                       conf=res["conf"], error=res["error"], ms=res["ms"])
        conn.push(P.dumps(reply))
        hub.record(conn, reply, "out")

    async def handle_live_token(conn: Conn, msg: dict, issued: collections.deque) -> None:
        rid = str(msg["request_id"])[:64]
        mode = msg.get("mode", "fast")

        def reply(**kw):
            r = P.make("live_token_reply", request_id=rid, **kw)
            conn.push(P.dumps(r))
            hub.record(conn, r, "out")              # brief() drops the token from the dashboard copy

        if mode not in P.LIVE_MODES:
            return reply(ok=False, error="mode must be fast or thinking")
        now = time.time()
        while issued and now - issued[0] > 3600:
            issued.popleft()
        if (issued and now - issued[-1] < 3) or len(issued) >= 40:
            return reply(ok=False, error="too many assistant sessions, try again in a moment")
        issued.append(now)
        model = settings.gemini_live_model if mode == "fast" else settings.gemini_live_thinking_model
        res = await asyncio.to_thread(gemini.live_token, model)
        if res["ok"]:
            log.info("%s %s: voice assistant ticket (%s)", conn.stick, conn.device, model)
            reply(ok=True, token=res["token"], model=model, expires_in=res["expires_in"])
        else:
            reply(ok=False, model=model, error=res["error"])

    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        # ---- login: hello within a few seconds, valid token, role matches the token
        try:
            raw = await asyncio.wait_for(ws.receive_text(), settings.hello_timeout_s)
            hello = P.parse(raw, None)
        except asyncio.TimeoutError:
            await send_error(ws, "timeout", "send hello first")
            await ws.close(code=4401)
            return
        except P.ProtocolError as e:
            await send_error(ws, e.code, str(e))
            await ws.close(code=4400)
            return
        except WebSocketDisconnect:
            return
        dev = settings.find(hello["token"])
        addr = D._addr(ws.client, ws.headers)
        if dev is None or dev.role != hello["role"]:
            log.warning("refused %s login from %s: unknown device token", hello.get("role"), addr)
            hub.emit("error", stick="?", role=str(hello.get("role")), code="unauthorized",
                     message=f"unknown device token from {addr}")
            await send_error(ws, "unauthorized", "unknown device token")
            await ws.close(code=4401)
            return
        if str(hello.get("protocol", P.PROTOCOL_VERSION)) != str(P.PROTOCOL_VERSION):
            await send_error(ws, "protocol", f"server speaks protocol {P.PROTOCOL_VERSION}")
            # keep going: newer/older clients still get the messages they understand

        conn = Conn(stick=dev.stick, role=dev.role, device=str(hello.get("device", dev.role))[:40],
                    queue=asyncio.Queue(maxsize=settings.send_queue), address=addr)

        async def close_conn(code: int = 4000):
            try:
                await ws.close(code=code)
            except Exception:
                pass
        conn.close = close_conn
        await hub.add(conn)
        conn.push(P.dumps(P.make("welcome", stick=dev.stick, role=dev.role,
                                 protocol=P.PROTOCOL_VERSION, peers=hub.online(dev.stick),
                                 cloud_reading=gemini.enabled, voice_assistant=gemini.enabled)))

        async def sender():
            while True:
                text = await conn.queue.get()
                await ws.send_text(text)

        send_task = asyncio.create_task(sender())
        busy = set()                         # at most one image request per connection at a time
        live_issued: collections.deque = collections.deque()   # voice-assistant tickets, for the rate limit
        live_tasks = set()
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = P.parse(raw, conn.role)
                except P.ProtocolError as e:
                    conn.push(P.dumps(P.make("error", code=e.code, message=str(e))))
                    hub.emit("error", stick=conn.stick, role=conn.role, device=conn.device, code=e.code,
                             message=str(e), raw=str(raw)[:300])
                    continue
                hub.record(conn, msg)
                t = msg["type"]
                if t == "ping":
                    conn.push(P.dumps(P.make("pong")))
                elif t == "live_token_request":
                    task = asyncio.create_task(handle_live_token(conn, msg, live_issued))
                    live_tasks.add(task)
                    task.add_done_callback(live_tasks.discard)
                elif t in ("ocr_request", "describe_request"):
                    if busy:
                        conn.push(P.dumps(P.make(t.replace("request", "reply"),
                                                 request_id=str(msg["request_id"])[:64], ok=False,
                                                 text="", error="busy with the previous picture")))
                        continue
                    task = asyncio.create_task(handle_image(conn, msg))
                    busy.add(task)
                    task.add_done_callback(busy.discard)
                else:
                    hub.forward(conn, msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.remove(conn)
            send_task.cancel()
            for t in list(busy) + list(live_tasks):
                t.cancel()

    app = Starlette(routes=[Route("/health", health), WebSocketRoute("/ws", ws_endpoint),
                            *D.routes(hub, settings, gemini, logbuf), *A.routes(store, hub, settings)],
                  middleware=[Middleware(CORSMiddleware, allow_origins=list(settings.allowed_origins),
                                         allow_methods=["GET", "POST", "PATCH", "DELETE"],
                                         allow_headers=["authorization", "content-type"], max_age=600)])
    app.state.hub, app.state.settings, app.state.gemini, app.state.store = hub, settings, gemini, store
    return app


logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
