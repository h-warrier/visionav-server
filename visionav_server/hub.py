"""
visionav_server/hub.py  —  who is connected, and passing messages between a stick and its phones.

Each connection has its own small send queue. If a phone is slow or its network stalls, its queue
fills and the OLDEST messages are dropped for that phone only: the stick is never slowed down.
One Pi per stick: a new Pi connection replaces the old one (e.g. after a reconnect).

Observers (the debug dashboard) get a copy of every event: connections, messages, errors.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional

from . import protocol as P

log = logging.getLogger("visionav.hub")

Observer = Callable[[Dict[str, Any]], None]


@dataclass(eq=False)
class Conn:
    stick: str
    role: str
    device: str
    queue: "asyncio.Queue[str]" = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    dropped: int = 0
    received: int = 0
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    address: str = ""
    close: Optional[Callable[..., Awaitable[None]]] = None   # close(code=4000)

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

    def info(self) -> Dict[str, Any]:
        return {"stick": self.stick, "role": self.role, "device": self.device, "address": self.address,
                "connected_at": self.connected_at, "last_seen": self.last_seen,
                "received": self.received, "dropped": self.dropped, "queued": self.queue.qsize()}


def brief(msg: Dict[str, Any]) -> Dict[str, Any]:
    """A copy safe to show and keep: no token, pictures replaced by their size."""
    out = {}
    for k, v in msg.items():
        if k == "token":
            continue
        if k == "image_b64" and isinstance(v, str):
            out[k] = f"<jpeg ~{len(v) * 3 // 4 // 1024} kB>"
        elif isinstance(v, str) and len(v) > 2000:
            out[k] = v[:2000] + "..."
        else:
            out[k] = v
    return out


class Hub:
    def __init__(self, history: int = 500):
        self.sticks: Dict[str, Dict[str, List[Conn]]] = {}
        self.observers: List[Observer] = []
        self.events: Deque[Dict[str, Any]] = collections.deque(maxlen=history)
        self.last: Dict[str, Dict[str, Any]] = {}            # stick -> {"status": msg, "location": msg, ...}
        self.started_at = time.time()
        self.counts: Dict[str, int] = collections.Counter()
        self.sink: Optional[Callable[[str, Dict[str, Any]], None]] = None   # daily activity counters (accounts.py)

    # ------------------------------------------------------------------ events for the dashboard
    def emit(self, kind: str, **fields: Any) -> None:
        ev = {"kind": kind, "t": round(time.time(), 3), **fields}
        self.events.append(ev)
        self.counts[kind] += 1
        for obs in list(self.observers):
            try:
                obs(ev)
            except Exception:
                log.exception("dashboard observer failed")

    def record(self, conn: Conn, msg: Dict[str, Any], direction: str = "in") -> None:
        conn.last_seen = time.time()
        if direction == "in":
            conn.received += 1
        t = msg.get("type")
        if direction == "in" and self.sink:
            try:
                self.sink(conn.stick, msg)
            except Exception:
                log.exception("activity counter failed")
        if t in ("status", "location", "alert", "ocr_result", "sos", "detection"):
            self.last.setdefault(conn.stick, {})[t] = {**brief(msg), "from": conn.role, "at": time.time()}
        if t not in ("ping",):
            self.emit("msg", stick=conn.stick, role=conn.role, device=conn.device, dir=direction, msg=brief(msg))

    # ------------------------------------------------------------------ connections
    def _group(self, stick: str) -> Dict[str, List[Conn]]:
        return self.sticks.setdefault(stick, {"pi": [], "phone": []})

    def online(self, stick: str) -> Dict[str, bool]:
        g = self.sticks.get(stick, {"pi": [], "phone": []})
        return {r: bool(g.get(r)) for r in P.ROLES}

    def connections(self) -> List[Conn]:
        return [c for g in self.sticks.values() for r in P.ROLES for c in g.get(r, [])]

    async def add(self, conn: Conn) -> None:
        g = self._group(conn.stick)
        old: List[Conn] = []
        code = 4000
        if conn.role == "pi":
            old, g["pi"] = g["pi"], []
        else:
            # The same phone reconnecting (network change, app restart): its old connection is stale.
            # Replace it instead of listing the phone twice. Different phones (other device names) stay.
            old = [c for c in g["phone"] if c.device == conn.device]
            g["phone"] = [c for c in g["phone"] if c.device != conn.device]
            code = 4001                                 # "replaced by your own newer connection"
        g[conn.role].append(conn)
        for o in old:
            self.emit("conn", stick=o.stick, role=o.role, device=o.device, online=False,
                      note="replaced by a new connection")
            if o.close:
                try:
                    await o.close(code)
                except Exception:
                    pass
        other = "phone" if conn.role == "pi" else "pi"
        was_online = bool(old) or len(g[conn.role]) > 1
        if not was_online:
            self._send_role(conn.stick, other, P.make("peer", role=conn.role, online=True))
        self.emit("conn", stick=conn.stick, role=conn.role, device=conn.device, online=True, address=conn.address)
        log.info("%s %s connected (%s)", conn.stick, conn.role, conn.device)

    def remove(self, conn: Conn) -> None:
        g = self.sticks.get(conn.stick)
        if not g or conn not in g[conn.role]:
            return                                     # already replaced
        g[conn.role].remove(conn)
        if self.sink and conn.role == "pi":
            try:
                self.sink(conn.stick, {"type": "_online_s", "seconds": time.time() - conn.connected_at})
            except Exception:
                log.exception("activity counter failed")
        if not g[conn.role]:
            other = "phone" if conn.role == "pi" else "pi"
            self._send_role(conn.stick, other, P.make("peer", role=conn.role, online=False))
        if not g["pi"] and not g["phone"]:
            self.sticks.pop(conn.stick, None)
        self.emit("conn", stick=conn.stick, role=conn.role, device=conn.device, online=False,
                  dropped=conn.dropped)
        log.info("%s %s disconnected (%s)", conn.stick, conn.role, conn.device)

    async def kick(self, stick: str, role: str) -> int:
        conns = list(self.sticks.get(stick, {}).get(role, []))
        for c in conns:
            self.emit("conn", stick=stick, role=role, device=c.device, online=False, note="disconnected from dashboard")
            if c.close:
                try:
                    await c.close()
                except Exception:
                    pass
        return len(conns)

    # ------------------------------------------------------------------ sending
    def _send_role(self, stick: str, role: str, msg: dict) -> int:
        targets = self.sticks.get(stick, {}).get(role, [])
        text = P.dumps(msg)
        for c in targets:
            c.push(text)
        return len(targets)

    def send_to(self, stick: str, role: str, msg: dict) -> int:
        """Server/dashboard -> devices of one role (logged in the event feed)."""
        n = self._send_role(stick, role, msg)
        self.emit("msg", stick=stick, role=role, device="(dashboard)", dir="out", msg=brief(msg), delivered=n)
        return n

    def forward(self, sender: Conn, msg: dict) -> int:
        """Send a checked client message to the other side of the same stick. Returns receiver count."""
        to = P.receiver_role(msg["type"], sender.role)
        if to is None:
            return 0
        out = dict(msg)
        out.pop("token", None)
        out["from"] = sender.role
        return self._send_role(sender.stick, to, out)
