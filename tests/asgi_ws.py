"""A tiny in-memory WebSocket client for ASGI apps (no network, no extra packages)."""

import asyncio
import json


class WS:
    def __init__(self, app, path="/ws"):
        self.app, self.path = app, path
        self.inbox: asyncio.Queue = asyncio.Queue()     # app -> test
        self.outbox: asyncio.Queue = asyncio.Queue()    # test -> app
        self.closed = None
        self.task = None

    async def connect(self):
        scope = {"type": "websocket", "path": self.path, "raw_path": self.path.encode(), "headers": [],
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
        assert ev["type"] == "websocket.accept", ev
        return self

    async def send(self, obj):
        await self.outbox.put({"type": "websocket.receive", "text": obj if isinstance(obj, str) else json.dumps(obj)})

    async def recv(self, timeout=2.0):
        """Next message (dict), or {'type': '__closed__', 'code': ...} when the server closed."""
        ev = await asyncio.wait_for(self.inbox.get(), timeout)
        if ev["type"] == "websocket.close":
            return {"type": "__closed__", "code": ev.get("code")}
        return json.loads(ev["text"])

    async def recv_type(self, t, timeout=2.0):
        while True:
            m = await self.recv(timeout)
            if m["type"] in (t, "__closed__"):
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
