"""Debug dashboard: password, lockout, session cookie, origin checks, live feed and controls."""

import asyncio
import base64
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from asgi_ws import WS, http  # noqa: E402
from test_server import DEVICES, JPEG, PHONE_T, PI_T, gem_http, login, run  # noqa: E402
from visionav_server import config as C  # noqa: E402
from visionav_server.app import create_app  # noqa: E402
from visionav_server.gemini import Gemini  # noqa: E402

PW = "test-dashboard-password"
HOST = {"host": "test"}


def make_app(password=PW, gemini=None):
    env = {"VISIONAV_DEVICES": DEVICES, "ACCOUNTS_DB": ":memory:"}
    if password:
        env["DASHBOARD_PASSWORD"] = password
    return create_app(C.load(env), gemini or Gemini(None))


def form(pw):
    return urllib.parse.urlencode({"password": pw}).encode()


async def sign_in(app, pw=PW, origin="http://test"):
    h = {**HOST, "content-type": "application/x-www-form-urlencoded"}
    if origin:
        h["origin"] = origin
    return await http(app, "POST", "/login", h, form(pw))


def cookie_of(cookies):
    c = [x for x in cookies if x.startswith("vav_session=")][0]
    return c.split(";")[0], c


async def dash(app, cookie, origin="http://test"):
    hdr = {**HOST, "cookie": cookie}
    if origin:
        hdr["origin"] = origin
    ws = await WS(app, "/dashboard/ws", hdr).connect()
    return ws


def test_dashboard_off_without_password():
    async def go():
        app = make_app(password=None)
        st, h, body, _ = await http(app, "GET", "/", HOST)
        assert st == 503 and b"Dashboard is off" in body
        st, *_ = await sign_in(app, "anything")
        assert st == 401
    run(go())


def test_login_page_then_wrong_and_right_password():
    async def go():
        app = make_app()
        st, h, body, _ = await http(app, "GET", "/", HOST)
        assert st == 200 and b'name="password"' in body and b"Live events" not in body
        assert h["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in h["content-security-policy"]
        st, _, body, cookies = await sign_in(app, "wrong")
        assert st == 401 and b"Wrong password" in body and not cookies
        st, h, _, cookies = await sign_in(app)
        assert st == 303 and h["location"] == "/"
        cookie, raw = cookie_of(cookies)
        assert "HttpOnly" in raw and "SameSite=strict" in raw.replace("Strict", "strict")
        st, _, body, _ = await http(app, "GET", "/", {**HOST, "cookie": cookie})
        assert st == 200 and b"Live events" in body
        st, _, body, _ = await http(app, "GET", "/", {**HOST, "cookie": "vav_session=forged"})
        assert b"Live events" not in body
    run(go())


def test_lockout_after_five_wrong_tries_even_with_right_password():
    async def go():
        app = make_app()
        for _ in range(5):
            st, *_ = await sign_in(app, "nope")
        st, _, body, cookies = await sign_in(app)            # right password, but locked
        assert st == 429 and b"Too many" in body and not cookies
    run(go())


def test_other_sites_cannot_log_in_or_open_the_feed():
    async def go():
        app = make_app()
        st, *_ = await sign_in(app, origin="https://evil.example")
        assert st == 403
        _, _, _, cookies = await sign_in(app)
        cookie, _ = cookie_of(cookies)
        ws = await dash(app, cookie, origin="https://evil.example")
        assert not ws.accepted
        ws = await dash(app, "vav_session=forged")
        assert not ws.accepted
    run(go())


def test_logout_ends_the_session():
    async def go():
        app = make_app()
        _, _, _, cookies = await sign_in(app)
        cookie, _ = cookie_of(cookies)
        st, *_ = await http(app, "POST", "/logout", {**HOST, "cookie": cookie, "origin": "http://test"})
        assert st == 303
        ws = await dash(app, cookie)
        assert not ws.accepted
    run(go())


def test_feed_shows_devices_and_messages_and_controls_work():
    async def go():
        app = make_app(gemini=Gemini("k", http=gem_http("EXIT", 95)))
        _, _, _, cookies = await sign_in(app)
        cookie, _ = cookie_of(cookies)
        d = await dash(app, cookie)
        assert d.accepted
        snap = await d.recv_type("snapshot")
        assert snap["configured"]["stick1"] == {"pi": 1, "phone": 1}
        assert PI_T not in json.dumps(snap) and PHONE_T not in json.dumps(snap)   # tokens never shown

        pi, _ = await login(app, PI_T, "pi", "cane")
        phone, _ = await login(app, PHONE_T, "phone", "android")

        async def event(pred):
            while True:
                m = await d.recv()
                if m.get("op") == "event" and pred(m["event"]):
                    return m["event"]

        ev = await event(lambda e: e["kind"] == "conn" and e["role"] == "phone")
        assert ev["online"] and ev["device"] == "android"
        await pi.send({"type": "alert", "level": "high", "text": "Person ahead"})
        ev = await event(lambda e: e["kind"] == "msg" and e["msg"]["type"] == "alert")
        assert ev["msg"]["text"] == "Person ahead" and ev["role"] == "pi"
        await pi.send({"type": "teleport"})                                   # bad message -> error event
        ev = await event(lambda e: e["kind"] == "error")
        assert ev["code"] == "unknown_type"

        # command to the Pi, like the phone
        await d.send({"op": "command", "id": 1, "stick": "stick1", "action": "read_text"})
        r = await d.recv_type("reply")
        assert r["ok"] and r["delivered"] == 1
        m = await pi.recv_type("command")
        assert m["action"] == "read_text" and m["from"] == "dashboard"
        await d.send({"op": "command", "id": 2, "stick": "stick1", "action": "self_destruct"})
        assert not (await d.recv_type("reply"))["ok"]

        # test message to the phone as if from the Pi
        await d.send({"op": "simulate", "id": 3, "stick": "stick1", "as": "pi",
                      "msg": {"type": "alert", "level": "info", "text": "hello phone"}})
        assert (await d.recv_type("reply"))["delivered"] == 1
        assert (await phone.recv_type("alert"))["text"] == "Person ahead"     # the real one, earlier
        m = await phone.recv_type("alert")
        assert m["text"] == "hello phone" and m["simulated"] is True

        # cloud reading test
        await d.send({"op": "ocr_test", "id": 4, "image_b64": base64.b64encode(JPEG).decode()})
        r = await d.recv_type("reply")
        assert r["result"]["ok"] and r["result"]["text"] == "EXIT"

        # disconnect the phone
        await d.send({"op": "kick", "id": 5, "stick": "stick1", "role": "phone"})
        assert (await d.recv_type("reply"))["disconnected"] == 1
        assert (await phone.recv_type("__closed__"))["type"] == "__closed__"

        # garbage from the page never kills the dashboard
        await d.send("not json")
        assert not (await d.recv_type("reply"))["ok"]
        await d.send({"op": "snapshot", "id": 6})
        assert (await d.recv_type("reply"))["ok"]
    run(go())


def test_refused_device_shows_up_as_error():
    async def go():
        app = make_app()
        _, _, _, cookies = await sign_in(app)
        d = await dash(app, cookie_of(cookies)[0])
        await d.recv_type("snapshot")
        bad, _ = await login(app, "wrong-token-xxxxxxxxxxxx", "pi")
        while True:
            m = await d.recv()
            if m.get("op") == "event" and m["event"]["kind"] == "error":
                assert m["event"]["code"] == "unauthorized"
                break
    run(go())


def test_works_behind_a_proxy_like_render_but_still_blocks_other_sites():
    """Render: browser at https://x.onrender.com, but the app may see another Host and a port."""
    async def go():
        app = make_app()
        h = {"host": "10.214.3.7:10000", "content-type": "application/x-www-form-urlencoded",
             "origin": "https://visionav-server.onrender.com", "sec-fetch-site": "same-origin",
             "x-forwarded-proto": "https"}
        st, _, _, cookies = await http(app, "POST", "/login", h, form(PW))
        assert st == 303
        cookie, raw = cookie_of(cookies)
        assert "Secure" in raw                                   # HTTPS behind the proxy -> Secure cookie
        h2 = {"host": "visionav-server.onrender.com:443", "content-type": "application/x-www-form-urlencoded",
              "origin": "https://visionav-server.onrender.com"}  # older browser: no Sec-Fetch-Site, port in Host
        assert (await http(app, "POST", "/login", h2, form(PW)))[0] == 303
        h3 = {"host": "10.0.0.1", "x-forwarded-host": "visionav-server.onrender.com",
              "content-type": "application/x-www-form-urlencoded", "origin": "https://visionav-server.onrender.com"}
        assert (await http(app, "POST", "/login", h3, form(PW)))[0] == 303
        ws = await WS(app, "/dashboard/ws", {"host": "10.214.3.7:10000", "cookie": cookie,
                                             "origin": "https://visionav-server.onrender.com",
                                             "sec-fetch-site": "same-origin"}).connect()
        assert ws.accepted
        evil = {"host": "visionav-server.onrender.com", "content-type": "application/x-www-form-urlencoded",
                "origin": "https://evil.example", "sec-fetch-site": "cross-site"}
        st, _, body, cookies = await http(app, "POST", "/login", evil, form(PW))
        assert st == 403 and not cookies and b"another website" in body
        evil2 = {"host": "10.214.3.7:10000", "origin": "https://evil.example",
                 "content-type": "application/x-www-form-urlencoded"}   # no Sec-Fetch-Site, foreign origin
        assert (await http(app, "POST", "/login", evil2, form(PW)))[0] == 403
        ws = await WS(app, "/dashboard/ws", {"host": "10.214.3.7:10000", "cookie": cookie,
                                             "origin": "https://evil.example", "sec-fetch-site": "cross-site"}).connect()
        assert not ws.accepted
    run(go())
