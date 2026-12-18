"""VisionAV server tests: protocol checks, login, routing between stick and phone, Gemini (fake network)."""

import asyncio
import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from asgi_ws import WS  # noqa: E402
from visionav_server import config as C  # noqa: E402
from visionav_server import protocol as P  # noqa: E402
from visionav_server.app import create_app  # noqa: E402
from visionav_server.gemini import Gemini, parse_reply, pick_models  # noqa: E402

PI_T, PHONE_T, OTHER_T = "pi-token-0123456789abcdef", "phone-token-0123456789abcd", "other-token-0123456789abc"
DEVICES = f"stick1:pi:{PI_T},stick1:phone:{PHONE_T},stick2:pi:{OTHER_T}"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 200


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 15))


def app_with(gemini=None, **env):
    s = C.load({"VISIONAV_DEVICES": DEVICES, "ACCOUNTS_DB": ":memory:", **env})
    s.hello_timeout_s = 0.5
    return create_app(s, gemini or Gemini(None))


async def login(app, token, role, device=None):
    ws = await WS(app).connect()
    await ws.send({"type": "hello", "token": token, "role": role, "device": device or role, "protocol": 1})
    welcome = await ws.recv()
    return ws, welcome


# ------------------------------------------------------------------ protocol
def test_protocol_rules():
    assert P.parse('{"type":"hello","token":"x","role":"pi"}', None)["role"] == "pi"
    bad = [('nope', None, "bad_json"), ('{"type":"status"}', None, "not_authenticated"),
           ('{"type":"teleport"}', "pi", "unknown_type"), ('{"type":"command","action":"read_text"}', "pi", "not_allowed"),
           ('{"type":"command","action":"self_destruct"}', "phone", "bad_action"),
           ('{"type":"alert","level":"meh","text":"x"}', "pi", "bad_level"),
           ('{"type":"location","lat":123,"lon":0}', "pi", "bad_location"),
           ('{"type":"detection"}', "pi", "missing_field"), ('{"type":"hello","token":"x","role":"pi"}', "pi", "bad_message")]
    for raw, role, code in bad:
        with pytest.raises(P.ProtocolError) as e:
            P.parse(raw, role)
        assert e.value.code == code, raw
    with pytest.raises(P.ProtocolError):
        P.parse("x" * (P.MAX_MESSAGE_BYTES + 1), "pi")
    assert P.receiver_role("alert", "pi") == "phone" and P.receiver_role("command", "phone") == "pi"
    assert P.receiver_role("location", "phone") == "pi" and P.receiver_role("ocr_request", "pi") is None


def test_config_parsing_and_token_lookup():
    devs, problems = C.parse_devices(f"s:pi:{PI_T}, s:phone:short, bad, s:car:{OTHER_T}, s:phone:{PI_T}")
    assert list(devs) == [PI_T] and len(problems) == 4
    s = C.load({"VISIONAV_DEVICES": DEVICES})
    assert s.find(PHONE_T).role == "phone" and s.find("wrong") is None and s.gemini_key is None
    assert C.load({}).problems                                       # nobody configured -> warned


# ------------------------------------------------------------------ login
def test_login_ok_bad_token_wrong_role_and_timeout():
    async def go():
        app = app_with()
        ws, w = await login(app, PI_T, "pi", "cane")
        assert w["type"] == "welcome" and w["stick"] == "stick1" and w["peers"] == {"pi": True, "phone": False}
        await ws.disconnect()
        for token, role in (("wrong-token-xxxxxxxxxxxx", "pi"), (PI_T, "phone")):
            bad, err = await login(app, token, role)
            assert err["type"] == "error" and err["code"] == "unauthorized"
            assert (await bad.recv())["type"] == "__closed__"
        slow = await WS(app).connect()                            # never says hello
        assert (await slow.recv())["code"] == "timeout"
        assert (await slow.recv())["code"] == 4401
        first = await WS(app).connect()
        await first.send({"type": "status"})                         # must log in first
        assert (await first.recv())["code"] == "not_authenticated"
    run(go())


def test_health_has_no_secrets():
    async def go():
        app = app_with(GEMINI_API_KEY="AIzaSECRET")
        sent = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(ev):
            sent.append(ev)
        await app({"type": "http", "method": "GET", "path": "/health", "raw_path": b"/health", "headers": [],
                   "query_string": b"", "scheme": "http", "server": ("t", 80), "client": ("t", 1),
                   "root_path": "", "asgi": {"version": "3.0"}, "http_version": "1.1"}, receive, send)
        body = json.loads(b"".join(e.get("body", b"") for e in sent if e["type"] == "http.response.body"))
        assert body["ok"] and body["devices_configured"] == 3
        assert "AIza" not in json.dumps(body) and PI_T not in json.dumps(body)
    run(go())


# ------------------------------------------------------------------ routing
def test_stick_events_reach_phone_and_commands_reach_stick_only_same_stick():
    async def go():
        app = app_with()
        pi, _ = await login(app, PI_T, "pi")
        phone, w = await login(app, PHONE_T, "phone")
        assert w["peers"]["pi"] is True
        assert (await pi.recv_type("peer"))["online"] is True        # Pi hears the phone came online
        other, _ = await login(app, OTHER_T, "pi")                   # another stick

        await pi.send({"type": "alert", "level": "high", "text": "Person ahead"})
        m = await phone.recv_type("alert")
        assert m["text"] == "Person ahead" and m["from"] == "pi"
        await phone.send({"type": "command", "action": "read_text"})
        m = await pi.recv_type("command")
        assert m["action"] == "read_text" and m["from"] == "phone"
        await phone.send({"type": "location", "lat": 22.57, "lon": 88.36})
        assert (await pi.recv_type("location"))["lat"] == 22.57
        assert await other.nothing() is None                         # other stick sees nothing

        await phone.send({"type": "alert", "level": "info", "text": "x"})   # phones can't fake alerts
        assert (await phone.recv())["code"] == "not_allowed"
        await phone.send({"type": "ping"})
        assert (await phone.recv())["type"] == "pong"

        await pi.disconnect()
        m = await phone.recv_type("peer")
        assert m == {**m, "role": "pi", "online": False}
    run(go())


def test_new_pi_connection_replaces_old_one():
    async def go():
        app = app_with()
        old, _ = await login(app, PI_T, "pi", "old")
        new, _ = await login(app, PI_T, "pi", "new")
        assert (await old.recv_type("__closed__"))["code"] == 4000
        phone, _ = await login(app, PHONE_T, "phone")
        await phone.send({"type": "command", "action": "repeat"})
        assert (await new.recv_type("command"))["action"] == "repeat"
        assert len(app.state.hub.sticks["stick1"]["pi"]) == 1
    run(go())


def test_same_phone_reconnecting_replaces_its_old_connection():
    async def go():
        app = app_with()
        pi, _ = await login(app, PI_T, "pi")
        old, _ = await login(app, PHONE_T, "phone", "android-moto")
        await pi.recv_type("peer")                                   # phone came online
        new, _ = await login(app, PHONE_T, "phone", "android-moto")
        assert (await old.recv_type("__closed__"))["code"] == 4001
        phones = app.state.hub.sticks["stick1"]["phone"]
        assert len(phones) == 1 and phones[0].device == "android-moto"
        assert await pi.nothing() is None                            # no false "phone offline / online"
        await pi.send({"type": "alert", "level": "high", "text": "Person ahead"})
        assert (await new.recv_type("alert"))["text"] == "Person ahead"
        other, _ = await login(app, PHONE_T, "phone", "tablet")      # a different phone is kept
        assert len(app.state.hub.sticks["stick1"]["phone"]) == 2
    run(go())


def test_sos_round_trip_cane_to_phone_and_result_back():
    async def go():
        app = app_with()
        pi, _ = await login(app, PI_T, "pi")
        phone, _ = await login(app, PHONE_T, "phone")
        await pi.recv_type("peer")
        await pi.send({"type": "sos", "id": "abc123", "state": "send", "user": "Asha", "age_s": 11.0})
        got = await phone.recv_type("sos")
        assert got["id"] == "abc123" and got["state"] == "send" and got["from"] == "pi"
        await phone.send({"type": "sos", "id": "abc123", "result": "sent", "sent": 2, "total": 2,
                          "detail": "2 of 2 accepted by the mobile network", "lat": 26.8, "lon": 75.6})
        back = await pi.recv_type("sos")
        assert back["result"] == "sent" and back["sent"] == 2 and back["from"] == "phone"
    run(go())


def test_slow_phone_never_blocks_the_stick():
    from visionav_server.hub import Conn

    async def go():
        c = Conn("s", "phone", "p", queue=asyncio.Queue(maxsize=3))
        for i in range(10):
            c.push(str(i))                                            # never waits
        assert c.dropped == 7 and [c.queue.get_nowait() for _ in range(3)] == ["7", "8", "9"]
    run(go())


# ------------------------------------------------------------------ Gemini
def gem_http(text="EXIT", conf=95, status=200, calls=None):
    def http(method, url, body, headers, timeout):
        if calls is not None:
            calls.append((method, url, headers))
        if method == "GET":
            return 200, json.dumps({"models": [
                {"name": "models/gemini-9-pro", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-9-flash-lite", "supportedGenerationMethods": ["generateContent"]}]}).encode()
        reply = {"candidates": [{"content": {"parts": [{"text": json.dumps({"text": text, "confidence": conf})}]}}]}
        return status, json.dumps(reply).encode()
    return http


def test_gemini_parsing_and_model_choice():
    assert pick_models({"models": [
        {"name": "models/gemini-9-pro", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9-flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9-flash-lite", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9-flash-image", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]}]}) == [
        "gemini-9-flash-lite", "gemini-9-flash", "gemini-9-pro"]
    fenced = {"candidates": [{"content": {"parts": [{"text": '```json\n{"text": "EXIT", "confidence": 88}\n```'}]}}]}
    assert parse_reply(fenced) == ("EXIT", 88.0, None)
    assert parse_reply({"candidates": []})[2]


def test_ocr_request_reads_with_key_in_header_and_never_guesses():
    async def go():
        calls = []
        app = app_with(Gemini("AIza-test-key", http=gem_http("ROOM 204", 93, calls=calls)))
        pi, w = await login(app, PI_T, "pi")
        assert w["cloud_reading"] is True
        img = base64.b64encode(JPEG).decode()
        await pi.send({"type": "ocr_request", "request_id": "r1", "image_b64": img})
        r = await pi.recv_type("ocr_reply")
        assert r["ok"] and r["text"] == "ROOM 204" and r["request_id"] == "r1"
        post = [c for c in calls if c[0] == "POST"][0]
        assert "gemini-9-flash-lite" in post[1] and "key=" not in post[1] and post[2]["x-goog-api-key"] == "AIza-test-key"

        app2 = app_with(Gemini("k", http=gem_http("R0OM 2O4", 30)))      # unsure -> not spoken
        pi2, _ = await login(app2, PI_T, "pi")
        await pi2.send({"type": "ocr_request", "request_id": "r2", "image_b64": img})
        r = await pi2.recv_type("ocr_reply")
        assert not r["ok"] and "unsure" in r["error"]

        await pi2.send({"type": "ocr_request", "request_id": "r3", "image_b64": base64.b64encode(b"GIF89a").decode()})
        assert "JPEG" in (await pi2.recv_type("ocr_reply"))["error"]
    run(go())


def test_voice_assistant_ticket_phone_only_key_never_leaves_server():
    async def go():
        calls = []

        def http(method, url, body, headers, timeout):
            calls.append((method, url, json.loads(body or b"{}"), headers))
            return 200, json.dumps({"name": "auth_tokens/ephemeral-123"}).encode()

        app = app_with(Gemini("AIza-test-key", http=http))
        phone, w = await login(app, PHONE_T, "phone")
        assert w["voice_assistant"] is True
        await phone.send({"type": "live_token_request", "request_id": "a1", "mode": "fast"})
        r = await phone.recv_type("live_token_reply")
        assert r["ok"] and r["token"] == "auth_tokens/ephemeral-123" and r["model"] == "gemini-3.8-live"
        method, url, body, headers = calls[-1]
        assert url.endswith("/v1beta/auth_tokens") and headers["x-goog-api-key"] == "AIza-test-key"
        assert body["uses"] == 1 and body["liveConnectConstraints"]["model"] == "models/gemini-3.8-live"
        assert body["liveConnectConstraints"]["config"]["responseModalities"] == ["AUDIO"]
        assert "AIza-test-key" not in json.dumps(r)                       # the key itself never goes out
        shown = json.dumps(list(app.state.hub.events))
        assert "ephemeral-123" not in shown and "AIza" not in shown       # dashboard copy has no secrets

        await phone.send({"type": "live_token_request", "request_id": "a2", "mode": "thinking"})
        r = await phone.recv_type("live_token_reply")
        assert not r["ok"] and "too many" in r["error"]                    # 3 s between tickets

        pi, _ = await login(app, PI_T, "pi")                               # the cane can't ask for one
        await pi.send({"type": "live_token_request", "request_id": "x"})
        assert (await pi.recv())["code"] == "not_allowed"

        app2 = app_with(Gemini("k", http=http), GEMINI_LIVE_THINKING_MODEL="gemini-test-think")
        p2, _ = await login(app2, PHONE_T, "phone")
        await p2.send({"type": "live_token_request", "request_id": "b", "mode": "thinking"})
        r = await p2.recv_type("live_token_reply")
        assert r["ok"] and r["model"] == "gemini-test-think"
        await asyncio.sleep(3.1)
        await p2.send({"type": "live_token_request", "request_id": "c", "mode": "loud"})
        assert "mode" in (await p2.recv_type("live_token_reply"))["error"]

        app3 = app_with()                                                 # no key
        p3, w3 = await login(app3, PHONE_T, "phone")
        assert w3["voice_assistant"] is False
        await p3.send({"type": "live_token_request", "request_id": "d"})
        r = await p3.recv_type("live_token_reply")
        assert not r["ok"] and "not set up" in r["error"]
    run(go())


def test_voice_ticket_falls_back_to_plain_token_and_explains_errors():
    async def go():
        seen = []

        def http(method, url, body, headers, timeout):
            b = json.loads(body)
            seen.append(b)
            if "liveConnectConstraints" in b:
                return 400, json.dumps({"error": {"message": "Invalid JSON payload"}}).encode()
            return 200, json.dumps({"name": "auth_tokens/plain"}).encode()

        app = app_with(Gemini("k", http=http))
        phone, _ = await login(app, PHONE_T, "phone")
        await phone.send({"type": "live_token_request", "request_id": "a", "mode": "fast"})
        r = await phone.recv_type("live_token_reply")
        assert r["ok"] and r["token"] == "auth_tokens/plain" and len(seen) == 2

        def bad(method, url, body, headers, timeout):
            return 400, json.dumps({"error": {"message": "API key not valid"}}).encode()
        app2 = app_with(Gemini("k", http=bad))
        p2, _ = await login(app2, PHONE_T, "phone")
        await p2.send({"type": "live_token_request", "request_id": "b"})
        r = await p2.recv_type("live_token_reply")
        assert not r["ok"] and r["error"] == "gemini error 400 (API key not valid)"
    run(go())


def test_no_key_or_no_internet_answers_quickly_so_stick_reads_offline():
    async def go():
        app = app_with()                                              # no GEMINI_API_KEY
        pi, w = await login(app, PI_T, "pi")
        assert w["cloud_reading"] is False
        await pi.send({"type": "describe_request", "request_id": "d1", "image_b64": base64.b64encode(JPEG).decode()})
        r = await pi.recv_type("describe_reply")
        assert not r["ok"] and "not set up" in r["error"]

        def down(*a):
            raise OSError("network unreachable")
        res = Gemini("k", http=down).ask(JPEG, "x")
        assert not res["ok"] and "not reachable" in res["error"]
        res = Gemini("k", http=gem_http(status=429)).ask(JPEG, "x")    # no free quota on any model
        assert not res["ok"] and "429" in res["error"]
    run(go())


def test_one_picture_at_a_time_per_device():
    import threading
    gate = threading.Event()

    def slow_http(method, url, body, headers, timeout):
        if method == "POST":
            gate.wait(3)
        return gem_http()(method, url, body, headers, timeout)

    async def go():
        app = app_with(Gemini("k", http=slow_http))
        pi, _ = await login(app, PI_T, "pi")
        img = base64.b64encode(JPEG).decode()
        await pi.send({"type": "ocr_request", "request_id": "a", "image_b64": img})
        await asyncio.sleep(0.1)
        await pi.send({"type": "ocr_request", "request_id": "b", "image_b64": img})
        r = await pi.recv_type("ocr_reply")
        assert r["request_id"] == "b" and "busy" in r["error"]
        gate.set()
        r = await pi.recv_type("ocr_reply")
        assert r["request_id"] == "a" and r["ok"]
    run(go())
