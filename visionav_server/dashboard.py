"""
visionav_server/dashboard.py  —  password-protected debug dashboard (web page) for the whole system.

    GET  /                      -> the dashboard (or the login page)
    POST /login                 password -> session cookie
    POST /logout
    WS   /dashboard/ws          live feed + controls (needs the session cookie)

The password comes ONLY from the environment variable DASHBOARD_PASSWORD (this repo is public).
Without it the dashboard is switched off. Protection:
  * password compared in constant time; 5 wrong tries per address -> 15 minutes locked
  * session = random 256-bit id in an HttpOnly, SameSite=Strict cookie (Secure over HTTPS), 12 h
  * POST and WebSocket must come from this same site (Origin check)
  * device tokens and API keys are never sent to the page

After login the page can: see every device and message live, read the server log, send any command
to a Pi, send test messages to phones as if they came from the Pi (and to the Pi as if from a phone),
disconnect devices, and test cloud text reading / scene description with a photo.
"""

from __future__ import annotations

import asyncio
import collections
import hmac
import json
import logging
import os
import secrets
import time
import urllib.parse
from typing import Any, Deque, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import __version__
from . import protocol as P
from .gemini import DESCRIBE_PROMPT, OCR_PROMPT, decode_image
from .hub import Hub, brief

log = logging.getLogger("visionav.dashboard")
COOKIE = "vav_session"
SESSION_S = 12 * 3600
MAX_TRIES, LOCK_S = 5, 15 * 60
HERE = os.path.dirname(os.path.abspath(__file__))


class LogBuffer(logging.Handler):
    """Keeps the last server log lines for the dashboard and streams new ones to it."""

    def __init__(self, size: int = 400):
        super().__init__(level=logging.INFO)
        self.lines: Deque[Dict[str, Any]] = collections.deque(maxlen=size)
        self.listeners: List = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = {"t": round(record.created, 3), "level": record.levelname, "logger": record.name,
                    "text": record.getMessage()[:1000]}
        except Exception:
            return
        self.lines.append(line)
        for fn in list(self.listeners):
            try:
                fn(line)
            except Exception:
                pass


class Auth:
    def __init__(self, password: Optional[str]):
        self.password = password or None
        self.sessions: Dict[str, float] = {}
        self.fails: Dict[str, List[float]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.password)

    def locked_for(self, addr: str) -> float:
        now = time.time()
        tries = [t for t in self.fails.get(addr, []) if now - t < LOCK_S]
        self.fails[addr] = tries
        return (tries[0] + LOCK_S - now) if len(tries) >= MAX_TRIES else 0.0

    def login(self, addr: str, password: str) -> Optional[str]:
        if not self.enabled or self.locked_for(addr):
            return None
        if hmac.compare_digest(password.encode(), self.password.encode()):
            self.fails.pop(addr, None)
            sid = secrets.token_urlsafe(32)
            self.sessions[sid] = time.time() + SESSION_S
            return sid
        self.fails.setdefault(addr, []).append(time.time())
        return None

    def valid(self, sid: Optional[str]) -> bool:
        if not sid:
            return False
        exp = self.sessions.get(sid)
        if exp is None or exp < time.time():
            self.sessions.pop(sid, None)
            return False
        return True

    def logout(self, sid: Optional[str]) -> None:
        self.sessions.pop(sid or "", None)


def _addr(scope_client, headers) -> str:
    fwd = headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return scope_client[0] if scope_client else "?"


def _hostname(value: str) -> str:
    """'https://a.onrender.com:443/' -> 'a.onrender.com' (scheme, port and path dropped, lower case)."""
    v = value.strip().lower().split("://", 1)[-1].split("/", 1)[0]
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


def _same_origin(headers) -> bool:
    """
    True when the request comes from this dashboard's own page, not from another website.
    Hosts like Render sit behind a proxy, so the Host header the server sees may differ from the
    address in the browser. Two checks, either is enough:
      * Sec-Fetch-Site (set by the browser itself, scripts cannot fake it): same-origin / none
      * the Origin's host name equals one of the host names the request arrived for
    """
    site = (headers.get("sec-fetch-site") or "").lower()
    if site in ("same-origin", "none"):
        return True
    if site in ("cross-site", "same-site"):
        return False
    origin = headers.get("origin")
    if not origin or origin == "null":
        return True                      # non-browser clients send none; cookies are still required
    candidates = {_hostname(headers.get(h, "")) for h in ("host", "x-forwarded-host", "x-original-host")}
    candidates |= {_hostname(x) for x in (headers.get("x-forwarded-host") or "").split(",")}
    candidates.discard("")
    ok = _hostname(origin) in candidates
    if not ok:
        log.warning("dashboard: refused request from origin %s (server is %s)", origin[:100],
                    ", ".join(sorted(candidates))[:200])
    return ok


def _page(name: str) -> str:
    with open(os.path.join(HERE, "static", name), encoding="utf-8") as f:
        return f.read()


SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data: blob:; connect-src 'self' wss: ws:; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def routes(hub: Hub, settings, gemini, logbuf: LogBuffer) -> list:
    auth = Auth(getattr(settings, "dashboard_password", None))
    if auth.enabled and len(auth.password) < 10:
        log.warning("dashboard: the password is short; a longer one is much harder to guess")
    if not auth.enabled:
        log.warning("dashboard: off (set DASHBOARD_PASSWORD to turn it on)")

    def html(body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(body, status_code=status, headers=SECURITY_HEADERS)

    async def index(request: Request):
        if not auth.enabled:
            return html(_page("login.html").replace("{{MESSAGE}}", "Dashboard is off: the server has no "
                                                    "DASHBOARD_PASSWORD set.").replace("{{DISABLED}}", "disabled"), 503)
        if auth.valid(request.cookies.get(COOKIE)):
            return html(_page("dashboard.html"))
        return html(_page("login.html").replace("{{MESSAGE}}", "").replace("{{DISABLED}}", ""))

    async def login(request: Request):
        if not _same_origin(request.headers):
            return html(_page("login.html").replace("{{MESSAGE}}", "This sign-in came from another website, so it "
                        "was refused. Open the dashboard address directly and try again.").replace("{{DISABLED}}", ""), 403)
        addr = _addr(request.client, request.headers)
        body = (await request.body())[:4096]               # plain form post; no extra packages needed
        password = urllib.parse.parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0]
        wait = auth.locked_for(addr)
        sid = auth.login(addr, password[:200]) if not wait else None
        if not sid:
            wait = auth.locked_for(addr)
            log.warning("dashboard: failed login from %s%s", addr, " (locked)" if wait else "")
            msg = (f"Too many wrong tries. Try again in {int(wait // 60) + 1} minutes." if wait
                   else "Wrong password." if auth.enabled else "Dashboard is off.")
            body = _page("login.html").replace("{{MESSAGE}}", msg).replace("{{DISABLED}}", "")
            return html(body, 429 if wait else 401)
        log.info("dashboard: login from %s", addr)
        resp = RedirectResponse("/", status_code=303, headers=SECURITY_HEADERS)
        resp.set_cookie(COOKIE, sid, max_age=SESSION_S, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
                        path="/")
        return resp

    async def logout(request: Request):
        if not _same_origin(request.headers):
            return Response("bad origin", status_code=403)
        auth.logout(request.cookies.get(COOKIE))
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    def snapshot() -> Dict[str, Any]:
        configured: Dict[str, Dict[str, int]] = {}
        for dev in settings.devices.values():
            configured.setdefault(dev.stick, {"pi": 0, "phone": 0})[dev.role] += 1
        return {
            "server": {"version": __version__, "protocol": P.PROTOCOL_VERSION, "started_at": hub.started_at,
                       "cloud_reading": gemini.enabled, "config_problems": list(settings.problems),
                       "counts": dict(hub.counts), "now": time.time()},
            "configured": configured,
            "connections": [c.info() for c in hub.connections()],
            "last": hub.last,
            "events": list(hub.events)[-300:],
            "logs": list(logbuf.lines)[-300:],
            "commands": list(P.COMMAND_ACTIONS),
            "alert_levels": list(P.ALERT_LEVELS),
        }

    async def dash_ws(ws: WebSocket):
        if not auth.enabled or not auth.valid(ws.cookies.get(COOKIE)) or not _same_origin(ws.headers):
            await ws.close(code=4401)
            return
        await ws.accept()
        sid = ws.cookies.get(COOKIE)
        out: asyncio.Queue = asyncio.Queue(maxsize=500)

        def push(obj):
            try:
                out.put_nowait(obj)
            except asyncio.QueueFull:
                pass                                       # a slow browser just misses some lines

        on_event = lambda ev: push({"op": "event", "event": ev})   # noqa: E731
        on_log = lambda line: push({"op": "log", "line": line})    # noqa: E731
        hub.observers.append(on_event)
        logbuf.listeners.append(on_log)
        push({"op": "snapshot", **snapshot()})

        async def sender():
            while True:
                obj = await out.get()
                await ws.send_text(json.dumps(obj, default=str))

        async def ticker():                                # refresh device stats every 2 s
            while True:
                await asyncio.sleep(2)
                if not auth.valid(sid):
                    await ws.close(code=4401)
                    return
                push({"op": "stats", "connections": [c.info() for c in hub.connections()],
                      "last": hub.last, "counts": dict(hub.counts), "now": time.time()})

        tasks = [asyncio.create_task(sender()), asyncio.create_task(ticker())]
        try:
            while True:
                raw = await ws.receive_text()
                req: Dict[str, Any] = {}
                try:
                    req = json.loads(raw)
                    reply = await handle(req) if isinstance(req, dict) else {"ok": False, "error": "bad request"}
                except Exception as e:                     # never let one bad request kill the page
                    reply = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
                if not isinstance(req, dict):
                    req = {}
                push({"op": "reply", "id": req.get("id"), **reply})
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            for t in tasks:
                t.cancel()
            if on_event in hub.observers:
                hub.observers.remove(on_event)
            if on_log in logbuf.listeners:
                logbuf.listeners.remove(on_log)

    async def handle(req: Dict[str, Any]) -> Dict[str, Any]:
        op = req.get("op")
        stick = str(req.get("stick", ""))[:60]
        if op == "snapshot":
            return {"ok": True, "snapshot": snapshot()}
        if op == "command":                                # dashboard -> Pi, like the phone would
            msg = P.make("command", action=str(req.get("action")), args=req.get("args") or {})
            P.parse(P.dumps(msg), "phone")                 # same rules as a real phone command
            msg["from"] = "dashboard"
            n = hub.send_to(stick, "pi", msg)
            log.info("dashboard: command %s -> %s (%d Pi)", msg["action"], stick, n)
            return {"ok": n > 0, "delivered": n, "error": None if n else "that stick's Pi is not connected"}
        if op == "simulate":                               # pretend to be the Pi (to phones) or a phone (to the Pi)
            as_role = req.get("as")
            if as_role not in P.ROLES:
                return {"ok": False, "error": "as must be pi or phone"}
            body = dict(req.get("msg") or {})
            msg = P.parse(P.dumps(P.make(str(body.pop("type", "")), **body)), as_role)
            to = P.receiver_role(msg["type"], as_role)
            if to is None:
                return {"ok": False, "error": "that message is handled by the server, not forwarded"}
            msg["from"] = as_role
            msg["simulated"] = True
            n = hub.send_to(stick, to, msg)
            return {"ok": n > 0, "delivered": n, "error": None if n else f"no {to} connected for {stick}"}
        if op == "kick":
            role = req.get("role")
            if role not in P.ROLES:
                return {"ok": False, "error": "role must be pi or phone"}
            n = await hub.kick(stick, role)
            log.info("dashboard: disconnected %d %s of %s", n, role, stick)
            return {"ok": True, "disconnected": n}
        if op in ("ocr_test", "describe_test"):
            jpeg = decode_image(str(req.get("image_b64", "")), P.MAX_IMAGE_BYTES)
            prompt = OCR_PROMPT if op == "ocr_test" else DESCRIBE_PROMPT
            res = await asyncio.to_thread(gemini.ask, jpeg, prompt)
            hub.emit("test", what=op, result={k: res[k] for k in ("ok", "text", "conf", "error", "model", "ms")})
            return {"ok": True, "result": res}
        if op == "event_types":
            return {"ok": True, "types": list(P.CLIENT_MESSAGES)}
        return {"ok": False, "error": f"unknown op {str(op)[:40]}"}

    async def favicon(request):
        return Response(status_code=204)

    return [Route("/", index), Route("/login", login, methods=["POST"]), Route("/logout", logout, methods=["POST"]),
            Route("/favicon.ico", favicon), WebSocketRoute("/dashboard/ws", dash_ws)]
