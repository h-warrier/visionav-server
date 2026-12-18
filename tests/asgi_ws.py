"""A tiny in-memory WebSocket client for ASGI apps (no network, no extra packages)."""

import asyncio
import json


class WS:
    def __init__(self, app, path="/ws", headers=None):
        self.app, self.path = app, path
        self.headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        self.inbox: asyncio.Queue = asyncio.Queue()     # app -> test
        self.outbox: asyncio.Queue = asyncio.Queue()    # test -> app
        self.closed = None
        self.task = None

    async def connect(self):
        scope = {"type": "websocket", "path": self.path, "raw_path": self.path.encode(), "headers": self.headers,
                 "query_string": b"", "scheme": "ws", "server": ("test", 80), "client": ("test", 1),
                 "subprotocols": [], "root_path": "", "asgi": {"version": "3.0"}}
        await self.outbox.put({"type": "websocket.connect"})

        async def receive():
            return await self.outbox.get()

        async def send(event):
            if event["type"] == "websocket.close":
                self.closed = event.get("code", 1000)
            await self.inbox.put(event)

        self.task = asyncio.create_task(self.app(scope, receive, send))
        ev = await asyncio.wait_for(self.inbox.get(), 2)
        self.accepted = ev["type"] == "websocket.accept"
        if not self.accepted:
            self.closed = ev.get("code")
        return self

    async def send(self, obj):
        await self.outbox.put({"type": "websocket.receive", "text": obj if isinstance(obj, str) else json.dumps(obj)})

    async def recv(self, timeout=2.0):
        """Next message (dict), or {'type': '__closed__', 'code': ...} when the server closed."""
        ev = await asyncio.wait_for(self.inbox.get(), timeout)
        if ev["type"] == "websocket.close":
            return {"type": "__closed__", "op": "__closed__", "code": ev.get("code")}
        return json.loads(ev["text"])

    async def recv_type(self, t, timeout=2.0):
        while True:
            m = await self.recv(timeout)
            if m.get("type", m.get("op")) in (t, "__closed__"):
                return m

    async def nothing(self, wait=0.2):
        try:
            m = await asyncio.wait_for(self.inbox.get(), wait)
            return m
        except asyncio.TimeoutError:
            return None

    async def disconnect(self):
        await self.outbox.put({"type": "websocket.disconnect", "code": 1000})
        try:
            await asyncio.wait_for(self.task, 2)
        except Exception:
            pass


async def http(app, method, path, headers=None, body=b""):
    """One HTTP request to an ASGI app -> (status, {header: value}, body bytes, [set-cookie values])."""
    sent = []
    path, _, qs = path.partition("?")
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    done = False

    async def receive():
        nonlocal done
        if done:
            await asyncio.sleep(3600)
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(ev):
        sent.append(ev)
    await app({"type": "http", "method": method, "path": path, "raw_path": path.encode(), "headers": hdrs,
               "query_string": qs.encode(), "scheme": "http", "server": ("test", 80), "client": ("10.0.0.9", 1),
               "root_path": "", "asgi": {"version": "3.0"}, "http_version": "1.1"}, receive, send)
    start = next(e for e in sent if e["type"] == "http.response.start")
    out_h, cookies = {}, []
    for k, v in start["headers"]:
        if k.decode().lower() == "set-cookie":
            cookies.append(v.decode())
        out_h[k.decode().lower()] = v.decode()
    return start["status"], out_h, b"".join(e.get("body", b"") for e in sent if e["type"] == "http.response.body"), cookies
