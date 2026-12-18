"""
visionav_server/accounts.py  —  user accounts, devices and daily activity for the website panel.

    POST /api/register          {email, password, name}            -> {token, user}
    POST /api/login             {email, password}                  -> {token, user}
    POST /api/logout
    GET  /api/me                profile + the devices this user owns (live status)
    PATCH /api/me               {name, phone, emergency_name, emergency_phone}
    POST /api/me/password       {current, new}
    POST /api/devices/claim     {device_id, label?}                link a cane to this account
    PATCH /api/devices/<id>     {label}
    POST /api/devices/<id>/release
    GET  /api/activity          ?device_id=...&days=14&tz=<minutes east of UTC>
    GET  /api/admin/overview    admins only: every user and device
    POST /api/admin/devices/<id>/assign   {email | null}
    DELETE /api/admin/users/<id>

Every cane (stick) listed in VISIONAV_DEVICES gets one permanent unique device ID, e.g. VAV-7K3-Q9X.
Sign-in gives a random bearer token (sent in the Authorization header, kept as a hash on the server),
so the website can live on any other host. Passwords are stored as scrypt hashes.

The data lives in one SQLite file (env ACCOUNTS_DB, or DATA_DIR/accounts.db). On hosts with a throw-away
disk (Render's free plan) attach a persistent disk and point DATA_DIR at it, or the accounts are lost
when the server restarts.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

log = logging.getLogger("visionav.accounts")

SESSION_S = 24 * 3600
MAX_TRIES, LOCK_S = 5, 15 * 60
ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"          # no 0/O/1/I
KINDS = ("detection", "alert", "alert_critical", "sos", "ocr", "describe", "command", "location")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL DEFAULT '',
  pw TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', phone TEXT NOT NULL DEFAULT '',
  emergency_name TEXT NOT NULL DEFAULT '', emergency_phone TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL, last_login REAL);
CREATE TABLE IF NOT EXISTS devices(
  device_id TEXT PRIMARY KEY, stick TEXT UNIQUE NOT NULL, label TEXT NOT NULL DEFAULT '',
  user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, created REAL NOT NULL, claimed REAL);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS activity(
  stick TEXT NOT NULL, hour INTEGER NOT NULL, kind TEXT NOT NULL, n INTEGER NOT NULL,
  PRIMARY KEY(stick, hour, kind));
"""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except Exception:
        return False


_DUMMY = hash_password("not-a-real-password")


ID_RE = re.compile(r"^VAV-[A-Z2-9]{3}-[A-Z2-9]{3}$")


def new_device_id() -> str:
    c = "".join(secrets.choice(ID_ALPHABET) for _ in range(6))
    return f"VAV-{c[:3]}-{c[3:]}"


def derive_device_id(secret: str, stick: str) -> str:
    """The cane's activation code, computed from a server secret + the stick name.
    The same secret always gives the same code, so it survives restarts and a wiped database, and the
    codes can be printed for the packaging in advance (tools/print_codes.py). Without the secret nobody
    can work out another cane's code."""
    d = hmac.new(secret.encode(), b"visionav-device-id:" + stick.encode(), hashlib.sha256).digest()
    c = "".join(ID_ALPHABET[b % 32] for b in d[:6])
    return f"VAV-{c[:3]}-{c[3:]}"


def norm_device_id(text: str) -> str:
    c = re.sub(r"[^A-Z0-9]", "", str(text).upper())
    if c.startswith("VAV"):
        c = c[3:]
    return f"VAV-{c[:3]}-{c[3:6]}" if len(c) == 6 else ""


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            try:
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            except OSError as e:
                log.warning("cannot create %s (%s): accounts are kept in memory only", path, e)
                path = ":memory:"
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.execute("PRAGMA foreign_keys=ON")
            if path != ":memory:":
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            self.db.commit()
        self.pending: Dict[Tuple[str, int, str], int] = {}
        self.flushed = time.time()

    # ---- helpers
    def q(self, sql: str, args: tuple = ()) -> List[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def run(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    # ---- devices
    def ensure_devices(self, sticks, secret: str = "") -> None:
        """One row per cane. With a [secret] the ID is the permanent derived activation code (an older random
        ID is replaced, keeping its owner); without one it is random and lives only as long as the database."""
        for s in sorted(set(sticks)):
            want = derive_device_id(secret, s) if secret else ""
            rows = self.q("SELECT device_id FROM devices WHERE stick=?", (s,))
            if not rows:
                self.run("INSERT INTO devices(device_id,stick,label,created) VALUES(?,?,?,?)",
                         (want or new_device_id(), s, s, time.time()))
            elif want and rows[0]["device_id"] != want:
                self.run("UPDATE devices SET device_id=? WHERE stick=?", (want, s))
            elif not ID_RE.match(rows[0]["device_id"]):              # an older, longer random ID -> new short format
                self.run("UPDATE devices SET device_id=? WHERE stick=?", (new_device_id(), s))

    # ---- activity (batched in memory, flushed every few seconds)
    def record(self, stick: str, kind: str, n: int = 1) -> None:
        if n <= 0:
            return
        key = (stick, int(time.time() // 3600), kind)
        self.pending[key] = self.pending.get(key, 0) + int(n)
        if time.time() - self.flushed > 5:
            self.flush()

    def flush(self) -> None:
        pend, self.pending = self.pending, {}
        self.flushed = time.time()
        if not pend:
            return
        with self.lock:
            self.db.executemany(
                "INSERT INTO activity(stick,hour,kind,n) VALUES(?,?,?,?) "
                "ON CONFLICT(stick,hour,kind) DO UPDATE SET n=n+excluded.n",
                [(s, h, k, n) for (s, h, k), n in pend.items()])
            self.db.commit()

    def daily(self, stick: str, days: int, tz_min: int) -> List[Dict[str, Any]]:
        self.flush()
        now = time.time()
        today = int((now + tz_min * 60) // 86400)
        first = today - days + 1
        out = {d: {k: 0 for k in KINDS + ("online_s",)} for d in range(first, today + 1)}
        lo_hour = int((first * 86400 - tz_min * 60) // 3600)
        for r in self.q("SELECT hour,kind,n FROM activity WHERE stick=? AND hour>=?", (stick, lo_hour)):
            d = int((r["hour"] * 3600 + tz_min * 60) // 86400)
            if d in out and r["kind"] in out[d]:
                out[d][r["kind"]] += r["n"]
        res = []
        for d in range(first, today + 1):
            row = out[d]
            res.append({"day": (dt.date(1970, 1, 1) + dt.timedelta(days=d)).isoformat(),
                        **{k: row[k] for k in KINDS}, "online_min": round(row["online_s"] / 60)})
        return res


class Limiter:
    def __init__(self, tries: int = MAX_TRIES, window: int = LOCK_S):
        self.tries, self.window, self.hits = tries, window, {}

    def blocked(self, key: str) -> float:
        now = time.time()
        h = [t for t in self.hits.get(key, []) if now - t < self.window]
        self.hits[key] = h
        return (h[0] + self.window - now) if len(h) >= self.tries else 0.0

    def fail(self, key: str) -> None:
        self.hits.setdefault(key, []).append(time.time())

    def clear(self, key: str) -> None:
        self.hits.pop(key, None)


def _addr(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "?"


def routes(store: Store, hub, settings) -> list:
    login_lim, signup_lim, claim_lim = Limiter(), Limiter(10, 3600), Limiter(10, 3600)
    admins = {e.strip().lower() for e in (getattr(settings, "admin_emails", "") or "").split(",") if e.strip()}

    def err(status: int, message: str) -> JSONResponse:
        return JSONResponse({"error": message}, status_code=status, headers={"Cache-Control": "no-store"})

    def ok(obj: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(obj, status_code=status, headers={"Cache-Control": "no-store"})

    async def body(request: Request) -> Dict[str, Any]:
        raw = await request.body()
        if len(raw) > 20_000:
            raise ValueError("request too large")
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise ValueError("body must be JSON") from None
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        return data

    def public_user(u: sqlite3.Row) -> Dict[str, Any]:
        return {"id": u["id"], "email": u["email"], "name": u["name"], "role": u["role"], "phone": u["phone"],
                "emergency_name": u["emergency_name"], "emergency_phone": u["emergency_phone"],
                "created": u["created"], "last_login": u["last_login"]}

    def new_session(uid: int) -> str:
        tok = secrets.token_urlsafe(32)
        store.run("DELETE FROM sessions WHERE expires<?", (time.time(),))
        store.run("INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)",
                  (hashlib.sha256(tok.encode()).hexdigest(), uid, time.time() + SESSION_S))
        return tok

    def current(request: Request) -> Optional[sqlite3.Row]:
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("bearer "):
            return None
        th = hashlib.sha256(h[7:].strip().encode()).hexdigest()
        rows = store.q("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>?",
                       (th, time.time()))
        return rows[0] if rows else None

    def device_view(d: sqlite3.Row) -> Dict[str, Any]:
        last = hub.last.get(d["stick"], {})
        st = last.get("status", {})
        seen = max([x.get("at", 0) for x in last.values()] or [0])
        return {"device_id": d["device_id"], "stick": d["stick"], "label": d["label"],
                "claimed": d["claimed"], "online": hub.online(d["stick"]),
                "last_seen": seen or None, "battery": st.get("battery"), "mode": st.get("mode"),
                "location": ({"lat": last["location"].get("lat"), "lon": last["location"].get("lon"),
                              "at": last["location"].get("at")} if "location" in last else None)}

    def my_devices(uid: int) -> List[Dict[str, Any]]:
        return [device_view(d) for d in store.q("SELECT * FROM devices WHERE user_id=? ORDER BY created", (uid,))]

    # ------------------------------------------------------------------ auth
    async def register(request: Request):
        addr = _addr(request)
        if signup_lim.blocked(addr):
            return err(429, "too many sign-ups from this address, try later")
        try:
            data = await body(request)
        except ValueError as e:
            return err(400, str(e))
        email = str(data.get("email", "")).strip().lower()
        pw, name = str(data.get("password", "")), str(data.get("name", "")).strip()[:80]
        if not EMAIL_RE.match(email):
            return err(400, "enter a valid email address")
        if len(pw) < 8 or len(pw) > 200:
            return err(400, "password must be at least 8 characters")
        if not (settings.allow_signup or email in admins):
            return err(403, "sign-up is closed on this server")
        signup_lim.fail(addr)
        if store.q("SELECT 1 FROM users WHERE email=?", (email,)):
            return err(409, "an account with this email already exists")
        # Optional activation code from the packaging: checked BEFORE the account is created, so a typo
        # never leaves a half-made account.
        code_raw = str(data.get("device_code", "")).strip()
        dev = None
        if code_raw:
            if claim_lim.blocked(addr):
                return err(429, "too many wrong codes, try again later")
            did = norm_device_id(code_raw)
            rows = store.q("SELECT * FROM devices WHERE device_id=?", (did,)) if did else []
            if not rows:
                claim_lim.fail(addr)
                return err(404, "that activation code is not valid; check the code on the box")
            if rows[0]["user_id"] is not None:
                claim_lim.fail(addr)
                return err(409, "that cane is already registered to an account; ask an admin")
            dev = rows[0]
        pwh = await asyncio.to_thread(hash_password, pw)
        role = "admin" if email in admins else "user"
        cur = store.run("INSERT INTO users(email,name,pw,role,created,last_login) VALUES(?,?,?,?,?,?)",
                        (email, name or email.split("@")[0], pwh, role, time.time(), time.time()))
        u = store.q("SELECT * FROM users WHERE id=?", (cur.lastrowid,))[0]
        log.info("new account %s (%s)", email, role)
        if dev is not None:
            # only takes it if still unowned (two sign-ups with the same code at once: first wins)
            c2 = store.run("UPDATE devices SET user_id=?, claimed=? WHERE device_id=? AND user_id IS NULL",
                           (u["id"], time.time(), dev["device_id"]))
            if c2.rowcount:
                log.info("%s activated cane %s at sign-up", email, dev["device_id"])
        return ok({"token": new_session(u["id"]), "user": public_user(u)}, 201)

    async def login(request: Request):
        addr = _addr(request)
        try:
            data = await body(request)
        except ValueError as e:
            return err(400, str(e))
        email, pw = str(data.get("email", "")).strip().lower(), str(data.get("password", ""))
        key = addr + "|" + email
        wait = max(login_lim.blocked(addr), login_lim.blocked(key))
        if wait:
            return err(429, f"too many wrong tries, wait {int(wait // 60) + 1} minutes")
        rows = store.q("SELECT * FROM users WHERE email=?", (email,))
        good = await asyncio.to_thread(check_password, pw, rows[0]["pw"] if rows else _DUMMY)
        if not rows or not good:
            login_lim.fail(addr)
            login_lim.fail(key)
            log.warning("failed sign-in for %s from %s", email[:60], addr)
            return err(401, "wrong email or password")
        login_lim.clear(key)
        store.run("UPDATE users SET last_login=? WHERE id=?", (time.time(), rows[0]["id"]))
        return ok({"token": new_session(rows[0]["id"]), "user": public_user(rows[0])})

    async def logout(request: Request):
        h = request.headers.get("authorization", "")
        if h.lower().startswith("bearer "):
            store.run("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(h[7:].strip().encode()).hexdigest(),))
        return ok({"ok": True})

    # ------------------------------------------------------------------ me
    async def me(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        if request.method == "PATCH":
            try:
                data = await body(request)
            except ValueError as e:
                return err(400, str(e))
            fields = {"name": 80, "phone": 30, "emergency_name": 80, "emergency_phone": 30}
            sets = {k: str(data[k]).strip()[:n] for k, n in fields.items() if k in data}
            if sets:
                store.run(f"UPDATE users SET {','.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), u["id"]))
            u = store.q("SELECT * FROM users WHERE id=?", (u["id"],))[0]
        return ok({"user": public_user(u), "devices": my_devices(u["id"])})

    async def password(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        try:
            data = await body(request)
        except ValueError as e:
            return err(400, str(e))
        cur, new = str(data.get("current", "")), str(data.get("new", ""))
        if not await asyncio.to_thread(check_password, cur, u["pw"]):
            return err(403, "current password is wrong")
        if len(new) < 8 or len(new) > 200:
            return err(400, "new password must be at least 8 characters")
        store.run("UPDATE users SET pw=? WHERE id=?", (await asyncio.to_thread(hash_password, new), u["id"]))
        h = request.headers.get("authorization", "")[7:].strip()
        store.run("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (u["id"], hashlib.sha256(h.encode()).hexdigest()))
        return ok({"ok": True})

    # ------------------------------------------------------------------ devices
    async def claim(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        addr = _addr(request)
        if claim_lim.blocked(u["email"]):
            return err(429, "too many tries, wait a while")
        try:
            data = await body(request)
        except ValueError as e:
            return err(400, str(e))
        did = norm_device_id(data.get("device_id", ""))
        rows = store.q("SELECT * FROM devices WHERE device_id=?", (did,)) if did else []
        if not rows:
            claim_lim.fail(u["email"])
            return err(404, "no device with that ID")
        d = rows[0]
        if d["user_id"] not in (None, u["id"]):
            claim_lim.fail(u["email"])
            return err(409, "that device already belongs to another account; ask an admin")
        label = str(data.get("label", "")).strip()[:60] or d["label"]
        store.run("UPDATE devices SET user_id=?, claimed=?, label=? WHERE device_id=?", (u["id"], time.time(), label, did))
        log.info("%s linked device %s", u["email"], did)
        return ok({"devices": my_devices(u["id"])})

    def owned(u: sqlite3.Row, did: str) -> Optional[sqlite3.Row]:
        rows = store.q("SELECT * FROM devices WHERE device_id=?", (norm_device_id(did),))
        if rows and (rows[0]["user_id"] == u["id"] or u["role"] == "admin"):
            return rows[0]
        return None

    async def device_edit(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        d = owned(u, request.path_params["did"])
        if not d:
            return err(404, "no such device on your account")
        try:
            data = await body(request)
        except ValueError as e:
            return err(400, str(e))
        store.run("UPDATE devices SET label=? WHERE device_id=?", (str(data.get("label", ""))[:60].strip() or d["label"], d["device_id"]))
        return ok({"devices": my_devices(u["id"])})

    async def device_release(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        d = owned(u, request.path_params["did"])
        if not d:
            return err(404, "no such device on your account")
        store.run("UPDATE devices SET user_id=NULL, claimed=NULL WHERE device_id=?", (d["device_id"],))
        return ok({"devices": my_devices(u["id"])})

    # ------------------------------------------------------------------ activity
    async def activity(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        q = request.query_params
        d = owned(u, q.get("device_id", "")) if q.get("device_id") else None
        if not d:
            mine = store.q("SELECT * FROM devices WHERE user_id=? ORDER BY created LIMIT 1", (u["id"],))
            d = mine[0] if mine else None
        if not d:
            return ok({"device": None, "days": [], "totals": {}, "recent": []})
        try:
            days = min(90, max(1, int(q.get("days", 14))))
            tz = min(14 * 60, max(-12 * 60, int(q.get("tz", 0))))
        except ValueError:
            return err(400, "days and tz must be numbers")
        rows = store.daily(d["stick"], days, tz)
        totals = {k: sum(r[k] for r in rows) for k in KINDS + ("online_min",)}
        recent = []
        for ev in reversed(list(hub.events)):
            if ev.get("kind") != "msg" or ev.get("stick") != d["stick"] or ev.get("dir") != "in":
                continue
            m = ev.get("msg", {})
            if m.get("type") in ("alert", "sos", "ocr_result"):
                recent.append({"t": ev["t"], "type": m["type"], "level": m.get("level"), "text": str(m.get("text", ""))[:160]})
            if len(recent) >= 15:
                break
        return ok({"device": device_view(d), "days": rows, "totals": totals, "recent": recent})

    # ------------------------------------------------------------------ admin
    async def admin_overview(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        if u["role"] != "admin":
            return err(403, "admins only")
        users = []
        for r in store.q("SELECT * FROM users ORDER BY created"):
            n = store.q("SELECT COUNT(*) c FROM devices WHERE user_id=?", (r["id"],))[0]["c"]
            users.append({**public_user(r), "devices": n})
        devs = []
        for r in store.q("SELECT d.*, u.email owner FROM devices d LEFT JOIN users u ON u.id=d.user_id ORDER BY d.created"):
            devs.append({**device_view(r), "owner": r["owner"]})
        return ok({"users": users, "devices": devs, "online_sticks": len(hub.sticks)})

    async def admin_assign(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        if u["role"] != "admin":
            return err(403, "admins only")
        rows = store.q("SELECT * FROM devices WHERE device_id=?", (norm_device_id(request.path_params["did"]),))
        if not rows:
            return err(404, "no such device")
        try:
            data = await body(request)
        except ValueError as e:
            return err(400, str(e))
        email = str(data.get("email") or "").strip().lower()
        if email:
            t = store.q("SELECT id FROM users WHERE email=?", (email,))
            if not t:
                return err(404, "no user with that email")
            store.run("UPDATE devices SET user_id=?, claimed=? WHERE device_id=?", (t[0]["id"], time.time(), rows[0]["device_id"]))
        else:
            store.run("UPDATE devices SET user_id=NULL, claimed=NULL WHERE device_id=?", (rows[0]["device_id"],))
        return await admin_overview(request)

    async def admin_delete_user(request: Request):
        u = current(request)
        if not u:
            return err(401, "sign in first")
        if u["role"] != "admin":
            return err(403, "admins only")
        try:
            uid = int(request.path_params["uid"])
        except ValueError:
            return err(400, "bad id")
        if uid == u["id"]:
            return err(400, "you cannot delete your own account here")
        store.run("DELETE FROM users WHERE id=?", (uid,))
        return await admin_overview(request)

    return [
        Route("/api/register", register, methods=["POST"]),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/me", me, methods=["GET", "PATCH"]),
        Route("/api/me/password", password, methods=["POST"]),
        Route("/api/devices/claim", claim, methods=["POST"]),
        Route("/api/devices/{did}", device_edit, methods=["PATCH"]),
        Route("/api/devices/{did}/release", device_release, methods=["POST"]),
        Route("/api/activity", activity, methods=["GET"]),
        Route("/api/admin/overview", admin_overview, methods=["GET"]),
        Route("/api/admin/devices/{did}/assign", admin_assign, methods=["POST"]),
        Route("/api/admin/users/{uid}", admin_delete_user, methods=["DELETE"]),
    ]


def activity_sink(store: Store):
    """Turns hub messages into daily counters."""
    def sink(stick: str, msg: Dict[str, Any]) -> None:
        t = msg.get("type")
        if t == "detection":
            objs = msg.get("objects")
            store.record(stick, "detection", len(objs) if isinstance(objs, list) and objs else 1)
        elif t == "alert":
            store.record(stick, "alert")
            if msg.get("level") == "critical":
                store.record(stick, "alert_critical")
        elif t == "sos":
            store.record(stick, "sos")
        elif t in ("ocr_result", "ocr_request"):
            store.record(stick, "ocr")
        elif t == "describe_request":
            store.record(stick, "describe")
        elif t == "command":
            store.record(stick, "command")
        elif t == "location":
            store.record(stick, "location")
        elif t == "_online_s":
            store.record(stick, "online_s", int(msg.get("seconds", 0)))
    return sink
