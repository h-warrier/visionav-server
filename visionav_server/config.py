"""
visionav_server/config.py  —  settings, all from environment variables (never from files in the repo).

    VISIONAV_DEVICES   which devices may connect, comma-separated  stick:role:token
                       e.g.  "stick1:pi:<long random token>,stick1:phone:<another token>"
                       Make tokens with:  python -m visionav_server.make_token
    GEMINI_API_KEY     free key from aistudio.google.com/apikey (optional: without it, text reading
                       and scene description answer "not available" and the stick reads offline)
    GEMINI_LIVE_MODEL           optional; voice assistant, fast mode   (default gemini-3.8-live)
    GEMINI_LIVE_THINKING_MODEL  optional; voice assistant, thinking mode (default gemini-3.8-live-extended-thinking)
    GEMINI_MODEL       optional; default: picked automatically (a fast "flash-lite" model)
    DASHBOARD_PASSWORD password for the debug dashboard at "/" (without it the dashboard is off)
    ACCOUNTS_DB / DATA_DIR  where the website accounts database lives (default data/accounts.db)
    ADMIN_EMAILS       comma list: these emails become admins when they sign up on the website
    ALLOW_SIGNUP       0 closes public sign-up (admin emails can still register)
    ALLOWED_ORIGINS    comma list of website addresses allowed to call /api (default *)
    PORT               set by the host (Render / Railway); 8000 locally

The repo is PUBLIC: tokens and keys live only in the host's environment settings.
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

from .protocol import ROLES

MIN_TOKEN_LEN = 16


@dataclass
class Device:
    stick: str
    role: str
    token: str


@dataclass
class Settings:
    devices: Dict[str, Device] = field(default_factory=dict)     # token -> device
    gemini_key: Optional[str] = None
    gemini_model: Optional[str] = None
    gemini_live_model: str = "gemini-3.8-live"
    gemini_live_thinking_model: str = "gemini-3.8-live-extended-thinking"
    dashboard_password: Optional[str] = None
    hello_timeout_s: float = 5.0
    send_queue: int = 64              # per connection; a slow phone never blocks the stick
    gemini_timeout_s: float = 8.0
    accounts_db: str = "data/accounts.db"
    admin_emails: str = ""
    device_secret: str = ""           # makes each cane's activation code permanent (see accounts.derive_device_id)
    allow_signup: bool = True
    allowed_origins: Tuple[str, ...] = ("*",)
    problems: Tuple[str, ...] = ()

    def find(self, token: str) -> Optional[Device]:
        """Constant-time lookup so tokens can't be guessed by timing."""
        found = None
        for t, dev in self.devices.items():
            if hmac.compare_digest(t.encode(), str(token).encode()):
                found = dev
        return found


def parse_devices(spec: str) -> Tuple[Dict[str, Device], Tuple[str, ...]]:
    devices: Dict[str, Device] = {}
    problems = []
    for i, item in enumerate(x.strip() for x in (spec or "").split(",")):
        if not item:
            continue
        parts = item.split(":", 2)
        if len(parts) != 3:
            problems.append(f"VISIONAV_DEVICES entry {i + 1}: use stick:role:token")
            continue
        stick, role, token = (p.strip() for p in parts)
        if role not in ROLES:
            problems.append(f"VISIONAV_DEVICES entry {i + 1}: role must be pi or phone")
        elif len(token) < MIN_TOKEN_LEN:
            problems.append(f"VISIONAV_DEVICES entry {i + 1}: token shorter than {MIN_TOKEN_LEN} characters")
        elif not stick:
            problems.append(f"VISIONAV_DEVICES entry {i + 1}: missing stick name")
        elif token in devices:
            problems.append(f"VISIONAV_DEVICES entry {i + 1}: token used twice")
        else:
            devices[token] = Device(stick, role, token)
    return devices, tuple(problems)


def load(env: Optional[Dict[str, str]] = None) -> Settings:
    env = os.environ if env is None else env
    devices, problems = parse_devices(env.get("VISIONAV_DEVICES", ""))
    if not devices:
        problems += ("no devices configured: set VISIONAV_DEVICES, nobody can connect",)
    return Settings(devices=devices,
                    gemini_key=(env.get("GEMINI_API_KEY") or "").strip() or None,
                    gemini_model=(env.get("GEMINI_MODEL") or "").strip() or None,
                    gemini_live_model=(env.get("GEMINI_LIVE_MODEL") or "").strip() or "gemini-3.8-live",
                    gemini_live_thinking_model=(env.get("GEMINI_LIVE_THINKING_MODEL") or "").strip()
                    or "gemini-3.8-live-extended-thinking",
                    dashboard_password=env.get("DASHBOARD_PASSWORD") or None,
                    accounts_db=(env.get("ACCOUNTS_DB") or os.path.join(env.get("DATA_DIR") or "data", "accounts.db")),
                    admin_emails=env.get("ADMIN_EMAILS", ""),
                    device_secret=(env.get("DEVICE_SECRET") or "").strip(),
                    allow_signup=(env.get("ALLOW_SIGNUP", "1").strip().lower() not in ("0", "false", "no", "off")),
                    allowed_origins=tuple(o.strip() for o in (env.get("ALLOWED_ORIGINS") or "*").split(",") if o.strip()),
                    problems=problems)
