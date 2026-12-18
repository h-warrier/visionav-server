"""Website accounts: sign-up, sign-in, devices with unique IDs, daily activity, admin, CORS."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from asgi_ws import http  # noqa: E402
from test_server import PHONE_T, PI_T, app_with, login, run  # noqa: E402
from visionav_server import accounts as A  # noqa: E402

H = {"host": "test", "content-type": "application/json"}


async def api(app, method, path, data=None, token=None, extra=None):
    h = dict(H)
    if token:
        h["authorization"] = "Bearer " + token
    h.update(extra or {})
    st, hdrs, body, _ = await http(app, method, path, h, json.dumps(data).encode() if data is not None else b"")
    return st, (json.loads(body) if body else {})


async def signup(app, email="a@example.com", pw="correct horse", name="Asha"):
    st, d = await api(app, "POST", "/api/register", {"email": email, "password": pw, "name": name})
    assert st == 201, d
    return d["token"], d["user"]


def test_device_ids_unique_and_stable():
    app = app_with()
    store = app.state.store
    rows = store.q("SELECT stick, device_id FROM devices ORDER BY stick")
    assert [r["stick"] for r in rows] == ["stick1", "stick2"]
    assert len({r["device_id"] for r in rows}) == 2
    assert all(A.norm_device_id(r["device_id"]) == r["device_id"] for r in rows)
    store.ensure_devices(["stick1"])                       # restart: same IDs
    assert [r["device_id"] for r in store.q("SELECT device_id FROM devices ORDER BY stick")] == [r["device_id"] for r in rows]


def test_signup_login_wrong_password_and_lockout():
    async def go():
        app = app_with()
        tok, user = await signup(app)
        assert user["role"] == "user" and "pw" not in user
        st, d = await api(app, "POST", "/api/register", {"email": "A@example.com", "password": "another pass"})
        assert st == 409
        st, d = await api(app, "POST", "/api/register", {"email": "bad", "password": "longenough"})
        assert st == 400
        st, d = await api(app, "POST", "/api/register", {"email": "b@example.com", "password": "short"})
        assert st == 400
        st, d = await api(app, "POST", "/api/login", {"email": "a@example.com", "password": "correct horse"})
        assert st == 200 and d["token"]
        for _ in range(5):
            st, _d = await api(app, "POST", "/api/login", {"email": "a@example.com", "password": "nope nope"})
            assert st == 401
        st, _d = await api(app, "POST", "/api/login", {"email": "a@example.com", "password": "correct horse"})
        assert st == 429
        st, _d = await api(app, "GET", "/api/me")
        assert st == 401
        st, _d = await api(app, "GET", "/api/me", token="not-a-token")
        assert st == 401
    run(go())


def test_claim_device_activity_and_privacy():
    async def go():
        app = app_with()
        did1 = app.state.store.q("SELECT device_id FROM devices WHERE stick='stick1'")[0]["device_id"]
        tok, _ = await signup(app)
        tok2, _ = await signup(app, "b@example.com")
        st, d = await api(app, "POST", "/api/devices/claim", {"device_id": "VAV-AAA-BBB"}, tok)
        assert st == 404
        st, d = await api(app, "POST", "/api/devices/claim", {"device_id": did1.lower().replace("-", " "), "label": "My cane"}, tok)
        assert st == 200 and d["devices"][0]["device_id"] == did1 and d["devices"][0]["label"] == "My cane"
        st, d = await api(app, "POST", "/api/devices/claim", {"device_id": did1}, tok2)
        assert st == 409
        # the cane reports in
        pi, _ = await login(app, PI_T, "pi")
        phone, _ = await login(app, PHONE_T, "phone")
        await pi.send({"type": "status", "battery": 81, "mode": "walk"})
        await pi.send({"type": "detection", "objects": [{"label": "chair", "zone": "left", "conf": .9}, {"label": "door", "zone": "front", "conf": .8}]})
        await pi.send({"type": "alert", "level": "critical", "text": "Step down ahead"})
        await pi.send({"type": "ocr_result", "text": "EXIT", "source": "gemini", "conf": .9})
        await phone.send({"type": "sos", "text": "help"})
        await phone.send({"type": "command", "action": "read_text"})
        await phone.recv_type("ocr_result")          # forwarded, so the server has handled everything before it
        await pi.recv_type("command")
        st, d = await api(app, "GET", "/api/activity?days=7&tz=330", token=tok)
        assert st == 200 and len(d["days"]) == 7
        t = d["totals"]
        assert t["detection"] == 2 and t["alert"] == 1 and t["alert_critical"] == 1 and t["ocr"] == 1
        assert t["sos"] == 1 and t["command"] == 1
        assert d["device"]["device_id"] == did1 and d["device"]["battery"] == 81 and d["device"]["online"]["pi"]
        assert any(r["type"] == "alert" for r in d["recent"])
        # another user sees nothing of it
        st, d2 = await api(app, "GET", "/api/activity?device_id=" + did1, token=tok2)
        assert st == 200 and d2["device"] is None
        st, d3 = await api(app, "GET", "/api/me", token=tok2)
        assert d3["devices"] == []
        st, _d = await api(app, "GET", "/api/admin/overview", token=tok)
        assert st == 403
        await pi.disconnect(); await phone.disconnect()
        # release then someone else can claim
        st, d = await api(app, "POST", f"/api/devices/{did1}/release", token=tok)
        assert st == 200 and d["devices"] == []
        st, d = await api(app, "POST", "/api/devices/claim", {"device_id": did1}, tok2)
        assert st == 200
    run(go())


def test_admin_overview_assign_delete_and_profile():
    async def go():
        app = app_with(ADMIN_EMAILS="boss@example.com")
        tok, u = await signup(app, "boss@example.com", "boss password")
        assert u["role"] == "admin"
        utok, user = await signup(app, "u@example.com")
        st, d = await api(app, "GET", "/api/admin/overview", token=tok)
        assert st == 200 and len(d["users"]) == 2 and len(d["devices"]) == 2
        did = d["devices"][0]["device_id"]
        st, d = await api(app, "POST", f"/api/admin/devices/{did}/assign", {"email": "u@example.com"}, tok)
        assert st == 200 and [x["owner"] for x in d["devices"] if x["device_id"] == did] == ["u@example.com"]
        st, d = await api(app, "GET", "/api/me", token=utok)
        assert d["devices"][0]["device_id"] == did
        st, d = await api(app, "PATCH", "/api/me", {"name": "Uma", "emergency_name": "Ravi", "emergency_phone": "+91 99999 99999"}, utok)
        assert d["user"]["name"] == "Uma" and d["user"]["emergency_name"] == "Ravi"
        st, d = await api(app, "POST", "/api/me/password", {"current": "wrong", "new": "new password 1"}, utok)
        assert st == 403
        st, d = await api(app, "POST", "/api/me/password", {"current": "correct horse", "new": "new password 1"}, utok)
        assert st == 200
        st, d = await api(app, "POST", "/api/login", {"email": "u@example.com", "password": "new password 1"})
        assert st == 200
        st, d = await api(app, "DELETE", f"/api/admin/users/{user['id']}", token=tok)
        assert st == 200 and len(d["users"]) == 1
        assert [x["owner"] for x in d["devices"] if x["device_id"] == did] == [None]
        st, d = await api(app, "DELETE", f"/api/admin/users/{u['id']}", token=tok)
        assert st == 400
    run(go())


def test_signup_can_be_closed_and_cors():
    async def go():
        app = app_with(ALLOW_SIGNUP="0", ADMIN_EMAILS="boss@example.com", ALLOWED_ORIGINS="https://site.example")
        st, d = await api(app, "POST", "/api/register", {"email": "x@example.com", "password": "password123"})
        assert st == 403
        await signup(app, "boss@example.com", "boss password")
        st, hdrs, _b, _c = await http(app, "OPTIONS", "/api/login", {"host": "test", "origin": "https://site.example",
                                      "access-control-request-method": "POST", "access-control-request-headers": "authorization,content-type"})
        assert st == 200
        flat = {k.lower() if isinstance(k, str) else k.decode().lower(): v for k, v in (hdrs.items() if isinstance(hdrs, dict) else hdrs)}
        assert flat.get("access-control-allow-origin") == "https://site.example"
    run(go())


def test_derived_codes_are_permanent_and_replace_random_ids():
    a, b = A.derive_device_id("s" * 20, "stick1"), A.derive_device_id("s" * 20, "stick2")
    assert a != b and a == A.derive_device_id("s" * 20, "stick1") and a != A.derive_device_id("t" * 20, "stick1")
    assert A.norm_device_id(a) == a
    store = A.Store(":memory:")
    store.ensure_devices(["stick1"])                                   # random first
    old = store.q("SELECT device_id FROM devices")[0]["device_id"]
    store.ensure_devices(["stick1"], "s" * 20)                         # secret added later -> permanent code
    assert store.q("SELECT device_id FROM devices")[0]["device_id"] == a != old
    store2 = A.Store(":memory:")                                       # wiped database -> same code again
    store2.ensure_devices(["stick1"], "s" * 20)
    assert store2.q("SELECT device_id FROM devices")[0]["device_id"] == a


def test_signup_with_activation_code_links_the_cane():
    async def go():
        app = app_with(DEVICE_SECRET="s" * 20)
        code = A.derive_device_id("s" * 20, "stick1")
        st, d = await api(app, "POST", "/api/register", {"email": "c@example.com", "password": "long enough", "device_code": "VAV-AAA-BBB"})
        assert st == 404                                               # bad code: no account created
        st, _d = await api(app, "POST", "/api/login", {"email": "c@example.com", "password": "long enough"})
        assert st == 401
        st, d = await api(app, "POST", "/api/register", {"email": "c@example.com", "password": "long enough", "device_code": code.lower().replace("-", " ")})
        assert st == 201
        st, me = await api(app, "GET", "/api/me", token=d["token"])
        assert [x["device_id"] for x in me["devices"]] == [code]
        st, d2 = await api(app, "POST", "/api/register", {"email": "d@example.com", "password": "long enough", "device_code": code})
        assert st == 409                                               # already registered to someone
        st, d3 = await api(app, "POST", "/api/register", {"email": "e@example.com", "password": "long enough"})
        assert st == 201                                               # code is optional
    run(go())


def test_old_long_ids_become_short_codes():
    store = A.Store(":memory:")
    store.run("INSERT INTO devices(device_id,stick,label,created) VALUES('VAV-AAAA-BBBB-CCCC','stick1','stick1',0)")
    store.ensure_devices(["stick1"])
    new = store.q("SELECT device_id FROM devices")[0]["device_id"]
    assert A.ID_RE.match(new) and A.norm_device_id(new) == new and len(new) == 11
