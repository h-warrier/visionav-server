"""
visionav_server/hub.py  —  who is connected, and passing messages between a stick and its phones.

Each connection has its own small send queue. If a phone is slow or its network stalls, its queue
fills and the OLDEST messages are dropped for that phone only: the stick is never slowed down.
One Pi per stick: a new Pi connection replaces the old one (e.g. after a reconnect).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List, Optional

from . import protocol as P

log = logging.getLogger("visionav.hub")


@dataclass(eq=False)
class Conn:
    stick: str
    role: str
    device: str
    queue: "asyncio.Queue[str]" = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    dropped: int = 0
    close: Optional[Callable[[], Awaitable[None]]] = None

    def push(self, text: str) -> None:
        """Queue a message without ever waiting; drop the oldest one if the queue is full."""
        while True:
            try:
                self.queue.put_nowait(text)
                return
            except asyncio.QueueFull:
                try:
                    self.queue.get_nowait()
                    self.dropped += 1
                except asyncio.QueueEmpty:
                    pass


class Hub:
    def __init__(self):
        self.sticks: Dict[str, Dict[str, List[Conn]]] = {}

    def _group(self, stick: str) -> Dict[str, List[Conn]]:
        return self.sticks.setdefault(stick, {"pi": [], "phone": []})

    def online(self, stick: str) -> Dict[str, bool]:
        g = self.sticks.get(stick, {"pi": [], "phone": []})
        return {r: bool(g.get(r)) for r in P.ROLES}

    async def add(self, conn: Conn) -> None:
        g = self._group(conn.stick)
        old: List[Conn] = []
        if conn.role == "pi":
            old, g["pi"] = g["pi"], []
        g[conn.role].append(conn)
        for o in old:                                  # replaced Pi connection
            if o.close:
                try:
                    await o.close()
                except Exception:
                    pass
        other = "phone" if conn.role == "pi" else "pi"
        was_online = bool(old) or len(g[conn.role]) > 1
        if not was_online:
            self._send_role(conn.stick, other, P.make("peer", role=conn.role, online=True))
        log.info("%s %s connected (%s)", conn.stick, conn.role, conn.device)

    def remove(self, conn: Conn) -> None:
        g = self.sticks.get(conn.stick)
        if not g or conn not in g[conn.role]:
            return                                     # already replaced
        g[conn.role].remove(conn)
        if not g[conn.role]:
            other = "phone" if conn.role == "pi" else "pi"
            self._send_role(conn.stick, other, P.make("peer", role=conn.role, online=False))
        if not g["pi"] and not g["phone"]:
            self.sticks.pop(conn.stick, None)
        log.info("%s %s disconnected (%s)", conn.stick, conn.role, conn.device)

    def _send_role(self, stick: str, role: str, msg: dict) -> int:
        targets = self.sticks.get(stick, {}).get(role, [])
        text = P.dumps(msg)
        for c in targets:
            c.push(text)
        return len(targets)

    def forward(self, sender: Conn, msg: dict) -> int:
        """Send a checked client message to the other side of the same stick. Returns receiver count."""
        to = P.receiver_role(msg["type"], sender.role)
        if to is None:
            return 0
        out = dict(msg)
        out.pop("token", None)
        out["from"] = sender.role
        return self._send_role(sender.stick, to, out)
