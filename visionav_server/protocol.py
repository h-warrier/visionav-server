"""
visionav_server/protocol.py  —  the message format shared by the server, the stick (Pi) and the phone app.

CORE FILE: changing it changes how all three talk to each other. In the private repo, any change
here is pushed to the public server repo automatically (see .github/workflows/sync-server.yml),
and PROTOCOL_VERSION must be raised whenever an existing message changes meaning.

Every message is one JSON object sent over the WebSocket:
    {"type": "<one of the types below>", "v": PROTOCOL_VERSION, ...fields}

Connection:
    client -> server   hello        {token, role: "pi" | "phone", device: "<name>", protocol: <int>}
    server -> client   welcome      {stick, role, protocol, peers: {"pi": bool, "phone": bool}}
    server -> client   peer         {role, online}           another device of the same stick came / went
    server -> client   error        {code, message}

Stick (Pi) -> phones of the same stick (forwarded unchanged, plus "from"):
    status      {battery?, mode?, readers?}                 periodic, a few seconds apart
    detection   {objects: [{label, zone, conf}]}            what the camera sees (informational)
    alert       {level: "info" | "high" | "critical", text} what the stick just announced
    ocr_result  {text, source, conf}                        what the stick just read out
    location    {lat, lon, acc?}
    sos         {lat?, lon?, text?}

Phone -> stick (forwarded unchanged, plus "from"):
    command     {action: one of COMMAND_ACTIONS, args?: {}}
    location    {lat, lon, acc?}                            phone GPS, for the stick

Close codes: 4401 bad token / no hello, 4400 bad hello, 4000 replaced (Pi) or disconnected from the
dashboard, 4001 replaced by a newer connection from the same phone (same device name).

Either device -> server (answered by the server itself, never forwarded):
    ocr_request       {request_id, image_b64}               JPEG, base64. Server reads it with Gemini.
    live_token_request {request_id, mode: "fast"|"thinking"} phone only: a short-lived Gemini Live ticket
    server -> phone   live_token_reply {request_id, ok, token?, model?, expires_in?, error?}
                      The phone then talks to Google's Live API directly with that ticket (voice assistant);
                      the Gemini key itself never leaves the server.
    describe_request  {request_id, image_b64, question?}    short scene description for a blind user
    server -> sender  ocr_reply / describe_reply {request_id, ok, text, conf?, error?}

Safety: nothing on the stick waits for the server. Obstacle warnings run on the Arduino and the Pi.
The server only adds features that can tolerate delay or being unavailable.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional, Tuple

PROTOCOL_VERSION = 1

ROLES = ("pi", "phone")

# message type -> (allowed sender roles, required fields)
CLIENT_MESSAGES: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "hello": (ROLES, ("token", "role")),
    "status": (("pi",), ()),
    "detection": (("pi",), ("objects",)),
    "alert": (("pi",), ("level", "text")),
    "ocr_result": (("pi",), ("text",)),
    "sos": (("pi", "phone"), ()),
    "location": (ROLES, ("lat", "lon")),
    "command": (("phone",), ("action",)),
    "ocr_request": (ROLES, ("request_id", "image_b64")),
    "describe_request": (ROLES, ("request_id", "image_b64")),
    "live_token_request": (("phone",), ("request_id",)),
    "ping": (ROLES, ()),
}

SERVER_MESSAGES = ("welcome", "peer", "error", "ocr_reply", "describe_reply", "live_token_reply", "pong")

# where each forwarded message goes: sender role -> receiver role
FORWARD = {
    "status": "phone", "detection": "phone", "alert": "phone", "ocr_result": "phone",
    "command": "pi",
}
# sent to the other role whoever sends it
FORWARD_TO_OTHER = ("location", "sos")
# handled by the server itself
SERVER_HANDLED = ("hello", "ocr_request", "describe_request", "live_token_request", "ping")
LIVE_MODES = ("fast", "thinking")

COMMAND_ACTIONS = ("read_text", "describe", "set_mode", "find_object", "repeat", "stop", "sos_cancel")
ALERT_LEVELS = ("info", "high", "critical")

MAX_MESSAGE_BYTES = 2_000_000        # one JPEG of a few hundred kB, base64, fits easily
MAX_IMAGE_BYTES = 1_500_000          # decoded JPEG


class ProtocolError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def make(msg_type: str, **fields: Any) -> Dict[str, Any]:
    msg = {"type": msg_type, "v": PROTOCOL_VERSION, "ts": round(time.time(), 3)}
    msg.update(fields)
    return msg


def dumps(msg: Dict[str, Any]) -> str:
    return json.dumps(msg, separators=(",", ":"), ensure_ascii=False)


def parse(raw: Any, role: Optional[str]) -> Dict[str, Any]:
    """Decode and check one message from a client. role=None means 'not logged in yet'."""
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_MESSAGE_BYTES:
            raise ProtocolError("too_large", "message too large")
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        raise ProtocolError("bad_json", "message must be JSON text")
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("too_large", "message too large")
    try:
        msg = json.loads(raw)
    except ValueError:
        raise ProtocolError("bad_json", "message is not valid JSON") from None
    if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
        raise ProtocolError("bad_message", "message needs a 'type'")
    t = msg["type"]
    if t not in CLIENT_MESSAGES:
        raise ProtocolError("unknown_type", f"unknown message type '{t[:40]}'")
    if role is None and t != "hello":
        raise ProtocolError("not_authenticated", "send 'hello' first")
    if role is not None and t == "hello":
        raise ProtocolError("bad_message", "already logged in")
    roles, required = CLIENT_MESSAGES[t]
    if role is not None and role not in roles:
        raise ProtocolError("not_allowed", f"a {role} may not send '{t}'")
    missing = [f for f in required if f not in msg]
    if missing:
        raise ProtocolError("missing_field", f"'{t}' needs: {', '.join(missing)}")
    if t == "hello" and msg["role"] not in ROLES:
        raise ProtocolError("bad_role", "role must be 'pi' or 'phone'")
    if t == "command" and msg["action"] not in COMMAND_ACTIONS:
        raise ProtocolError("bad_action", f"unknown command '{str(msg['action'])[:40]}'")
    if t == "alert" and msg["level"] not in ALERT_LEVELS:
        raise ProtocolError("bad_level", "alert level must be info, high or critical")
    if t == "location":
        try:
            lat, lon = float(msg["lat"]), float(msg["lon"])
        except (TypeError, ValueError):
            raise ProtocolError("bad_location", "lat/lon must be numbers") from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ProtocolError("bad_location", "lat/lon out of range")
    return msg


def receiver_role(msg_type: str, sender_role: str) -> Optional[str]:
    """Which role a client message is forwarded to (None = handled by the server)."""
    if msg_type in FORWARD:
        return FORWARD[msg_type]
    if msg_type in FORWARD_TO_OTHER:
        return "phone" if sender_role == "pi" else "pi"
    return None
