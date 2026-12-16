"""
visionav_server/gemini.py  —  text reading and short scene descriptions with the free Gemini API.

The key stays on the server (GEMINI_API_KEY); the stick and phone never see it.
Answers are never guessed: an unsure reading comes back ok=False with "unsure", and the stick then
uses its own offline reader.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger("visionav.gemini")

API = "https://generativelanguage.googleapis.com/v1beta"
HttpFn = Callable[[str, str, Optional[bytes], Dict[str, str], float], Tuple[int, bytes]]

OCR_PROMPT = (
    "You read text for a blind person from a photo taken by a camera on a walking cane. "
    "Transcribe exactly the text that is clearly visible (signs, labels, handwriting), line by line, "
    "in reading order. Do not guess letters you cannot see; do not describe the image. "
    'Reply with JSON only: {"text": "<lines separated by \\n, empty if none>", "confidence": <0-100>}'
)
DESCRIBE_PROMPT = (
    "You help a blind person walking with a smart cane. In at most two short sentences, describe what is "
    "directly ahead and anything that matters for walking safely (obstacles, steps, doors, people, vehicles), "
    "using left / ahead / right. Do not guess what you cannot see. If unsure, say so. "
    'Reply with JSON only: {"text": "<description>", "confidence": <0-100>}'
)


def _urllib_http(method: str, url: str, body: Optional[bytes], headers: Dict[str, str],
                 timeout: float) -> Tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b""


def decode_image(image_b64: str, max_bytes: int) -> bytes:
    try:
        data = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise ValueError("image is not valid base64") from None
    if len(data) > max_bytes:
        raise ValueError("image too large")
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("image must be a JPEG")
    return data


def pick_models(listing: dict) -> List[str]:
    """Usable generateContent models, fastest first: flash-lite, flash, then the rest. No image/tts models."""
    names = []
    for m in listing.get("models", []):
        name = str(m.get("name", "")).replace("models/", "")
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        if not name.startswith("gemini") or any(k in name for k in ("image", "tts", "audio", "embedding", "live")):
            continue
        names.append(name)

    def rank(n: str):
        return (0 if "flash-lite" in n else 1 if "flash" in n else 2, n)

    return sorted(names, key=rank)


def parse_reply(resp: dict) -> Tuple[str, float, Optional[str]]:
    """-> (text, confidence, error)"""
    try:
        part = resp["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError):
        return "", 0.0, "gemini gave no answer"
    s = part.strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s[s.find("{"):] if "{" in s else s
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return "", 0.0, "gemini answer was not JSON"
    try:
        obj = json.loads(s[start:end + 1])
        text = str(obj.get("text", "")).strip()
        conf = float(obj.get("confidence", 0))
    except (ValueError, TypeError, AttributeError):
        return "", 0.0, "gemini answer was not JSON"
    return text, max(0.0, min(100.0, conf)), None


class Gemini:
    def __init__(self, key: Optional[str], model: Optional[str] = None, timeout_s: float = 8.0,
                 http: Optional[HttpFn] = None, min_conf: float = 60.0):
        self.key = key
        self.fixed_model = model
        self.timeout_s = timeout_s
        self.http = http or _urllib_http
        self.min_conf = min_conf
        self._models: Optional[List[str]] = None
        self._models_at = 0.0
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.key)

    def _headers(self) -> Dict[str, str]:
        return {"x-goog-api-key": self.key or "", "Content-Type": "application/json"}

    def models(self) -> List[str]:
        if self.fixed_model:
            return [self.fixed_model]
        with self._lock:
            if self._models and time.time() - self._models_at < 6 * 3600:
                return self._models
            status, body = self.http("GET", f"{API}/models?pageSize=200", None, self._headers(), self.timeout_s)
            found = pick_models(json.loads(body or b"{}")) if status == 200 else []
            self._models = found or ["gemini-flash-lite-latest", "gemini-flash-latest"]
            self._models_at = time.time()
            return self._models

    def ask(self, jpeg: bytes, prompt: str) -> Dict[str, object]:
        """Blocking call (run it in a worker thread). -> {ok, text, conf, error, model, ms}"""
        t0 = time.perf_counter()

        def out(ok, text="", conf=0.0, error=None, model=None):
            return {"ok": ok, "text": text, "conf": conf, "error": error, "model": model,
                    "ms": round((time.perf_counter() - t0) * 1000)}

        if not self.enabled:
            return out(False, error="cloud reading not set up on the server")
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt},
                                    {"inline_data": {"mime_type": "image/jpeg",
                                                     "data": base64.b64encode(jpeg).decode()}}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        }).encode()
        last = "gemini not reachable"
        try:
            models = self.models()
        except Exception as e:                       # network down: the stick reads offline
            return out(False, error=f"gemini not reachable ({type(e).__name__})")
        for model in models[:3]:
            try:
                status, raw = self.http("POST", f"{API}/models/{model}:generateContent", body,
                                        self._headers(), self.timeout_s)
            except Exception as e:
                return out(False, error=f"gemini not reachable ({type(e).__name__})")
            if status == 200:
                text, conf, err = parse_reply(json.loads(raw or b"{}"))
                if err:
                    return out(False, error=err, model=model)
                if not text:
                    return out(False, error="no readable text found", conf=conf, model=model)
                if conf < self.min_conf:
                    return out(False, error=f"unsure ({conf:.0f}%)", conf=conf, model=model)
                return out(True, text, conf, model=model)
            if status in (429, 404, 403):            # no free quota / model gone: try the next one
                last = f"gemini {status} on {model}"
                continue
            return out(False, error=f"gemini error {status}", model=model)
        return out(False, error=last)

    def live_token(self, model: str, session_window_s: int = 120, lifetime_s: int = 1800) -> Dict[str, object]:
        """Blocking. A single-use ephemeral token for the Live API, locked to `model`.
        -> {ok, token, expires_in, error}. The token is short-lived; the key itself is never returned."""
        if not self.enabled:
            return {"ok": False, "token": None, "expires_in": 0, "error": "voice assistant not set up on the server"}
        now = time.time()

        def iso(t: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))

        basic = {"uses": 1, "expireTime": iso(now + lifetime_s), "newSessionExpireTime": iso(now + session_window_s)}
        locked = dict(basic, liveConnectConstraints={
            "model": f"models/{model}",
            "config": {"sessionResumption": {}, "responseModalities": ["AUDIO"]},
        })
        status, raw = 0, b""
        # Locked to the model first (as in Google's example); if Google rejects that form, a plain token.
        for body in (locked, basic):
            try:
                status, raw = self.http("POST", f"{API}/auth_tokens", json.dumps(body).encode(), self._headers(), self.timeout_s)
            except Exception as e:
                return {"ok": False, "token": None, "expires_in": 0, "error": f"gemini not reachable ({type(e).__name__})"}
            if status != 400:
                break
            log.warning("live token: gemini 400 for %s form: %s", "locked" if body is locked else "plain", _gemini_error(raw))
        if status != 200:
            why = _gemini_error(raw)
            log.warning("live token: gemini answered %s: %s", status, why)
            return {"ok": False, "token": None, "expires_in": 0,
                    "error": f"gemini error {status}" + (f" ({why})" if why else "")}
        try:
            token = json.loads(raw or b"{}").get("name")
        except ValueError:
            token = None
        if not token:
            return {"ok": False, "token": None, "expires_in": 0, "error": "gemini gave no token"}
        return {"ok": True, "token": token, "expires_in": lifetime_s, "error": None}


def _gemini_error(raw: bytes) -> str:
    """Google's own error message (never contains the key), shortened for logs and the phone."""
    try:
        return str(json.loads(raw or b"{}").get("error", {}).get("message", ""))[:160]
    except (ValueError, AttributeError):
        return ""
