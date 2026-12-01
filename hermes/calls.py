"""Calls with a Hermes agent on the person's ChatGPT or Grok plan, with no API key.

Hermes only starts a call: it mints a short-lived client secret with its own sign-in, and the device
talks to OpenAI (WebRTC) or xAI (a WebSocket) itself, so no audio passes through Hermes. The app sends
each request the voice hands the agent as a turn of the chat. Hermes keeps no rows for what was said,
so this module also keeps each chat's call record beside the profile: the lines, and which turns the
voice asked for. No Hermes imports at load: the dashboard route passes Hermes's helpers in.
"""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

CHATGPT_MODEL = "gpt-realtime-2.1"
CHATGPT_SECRETS_URL = "https://api.openai.com/v1/realtime/client_secrets"
CHATGPT_OFFER_URL = "https://api.openai.com/v1/realtime/calls"
CHATGPT_VOICES = ["marin", "cedar", "alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse"]
GROK_MODEL = "grok-voice-latest"
GROK_SECRETS_URL = "https://api.x.ai/v1/realtime/client_secrets"
GROK_URL = "wss://api.x.ai/v1/realtime?model=" + GROK_MODEL
GROK_VOICES = ["eve", "ara", "rex", "sal", "leo"]
# Hermes's sign-ins, as `requires_auth` in plugin.yaml names them.
CHATGPT_SIGN_IN = "openai-codex"
GROK_SIGN_IN = "xai-oauth"
DEFAULT_THRESHOLD = 0.7
SOUL_LIMIT = 12000

# The app's names for the voice's tools (App/Calls/CallRealtimeEvents.swift, `CallTools`), the same
# on OpenClaw, so the app answers them one way.
TOOLS = [
    {"type": "function", "name": "openclaw_agent_consult",
     "description": "Hand the caller's request to the agent for real work: anything needing tools, files, the web, "
                    "memory, the person's accounts, or careful reasoning. Returns the agent's answer to speak.",
     "parameters": {"type": "object", "properties": {
         "question": {"type": "string", "description": "The concrete question or task the person asked."},
         "context": {"type": "string", "description": "Optional relevant context from the call."}},
         "required": ["question"]}},
    {"type": "function", "name": "openclaw_agent_control",
     "description": "Change what the agent is already working on: add a detail, redirect it, or stop it.",
     "parameters": {"type": "object", "properties": {
         "text": {"type": "string", "description": "What to tell the agent."},
         "mode": {"type": "string", "enum": ["steer", "cancel"]}}, "required": ["text"]}},
]


class CallError(Exception):
    """A call that couldn't be set up, as the route answers it: 409 is no sign-in for the plan."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def instructions(agent, soul=""):
    """The voice's framing, with the profile's persona (`SOUL.md`) so it sounds like the agent."""
    name = (agent or "").strip()[:80] or "the agent"
    lines = [
        f"You are the voice of {name}, an AI agent, on a live phone call with the person you work for.",
        "Speak naturally and briefly, like a person on the phone. Never read out Markdown, links or code.",
        "You cannot see files, use tools or remember past chats yourself. For anything beyond small talk, call "
        f"openclaw_agent_consult with the person's request, say in a few words that you're on it, and when the "
        f"answer comes back, tell it to them in your own words. Never make up what {name} would find.",
        "If they add to or change a request the agent is still on, call openclaw_agent_control.",
    ]
    soul = (soul or "")[:SOUL_LIMIT].strip()
    if soul:
        lines += ["", f"Who {name} is (their persona, in their own words):", soul]
    return "\n".join(lines)


def read_soul(home):
    try:
        return (Path(home) / "SOUL.md").read_text(encoding="utf-8")[:SOUL_LIMIT]
    except (OSError, UnicodeError):
        return ""


def threshold(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1 else DEFAULT_THRESHOLD


def chatgpt_session(voice, agent, vad, soul=""):
    """OpenAI's realtime session for a WebRTC call: its model, voice, tools and hearing."""
    return {
        "type": "realtime", "model": CHATGPT_MODEL,
        "instructions": instructions(agent, soul),
        "audio": {"output": {"voice": voice},
                  "input": {"transcription": {"model": "gpt-4o-mini-transcribe"},
                            "noise_reduction": {"type": "near_field"},
                            "turn_detection": {"type": "server_vad", "threshold": threshold(vad)}}},
        "tools": TOOLS,
    }


def grok_session(voice, agent, vad, soul=""):
    """xAI's session for a Grok call, which the device sends as its first `session.update`. PCM16 at
    24 kHz both ways (xAI defaults to G.711) and xAI's transcriber, as OpenClaw's Grok sessions set
    them: without them the call has no lines and the voice never hands a request over."""
    pcm = {"type": "audio/pcm", "rate": 24000}
    return {"instructions": instructions(agent, soul), "voice": voice, "tools": TOOLS, "tool_choice": "auto",
            "output_modalities": ["audio"],
            "audio": {"input": {"format": pcm, "transcription": {"model": "grok-transcribe"}}, "output": {"format": pcm}},
            "turn_detection": {"type": "server_vad", "threshold": threshold(vad),
                               "prefix_padding_ms": 333, "silence_duration_ms": 500}}


def _refusal(provider, answer):
    """A refused secret, by its status and the provider's error code. Never the provider's words:
    they can echo the request, so they reach neither the log nor the app."""
    try:
        error = answer.json().get("error") or {}
        code = error.get("code") or error.get("type") if isinstance(error, dict) else None
    except Exception:
        code = None
    code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", code) else None
    return CallError(502, f"{provider} refused the call ({answer.status}{', ' + code if code else ''})")


def _not_signed_in(exc):
    return type(exc).__name__ == "ProviderNotSignedIn"


def start_chatgpt(value, home, request):
    """A ChatGPT call: OpenAI mints a one-use client secret on Hermes's own ChatGPT sign-in, which
    `request` (Hermes's `credentialed_provider_request`) attaches without this plugin seeing it."""
    voice = value.get("voice") if value.get("voice") in CHATGPT_VOICES else CHATGPT_VOICES[0]
    session = chatgpt_session(voice, value.get("agent"), value.get("vadThreshold"), read_soul(home))
    try:
        answer = request(CHATGPT_SIGN_IN, "POST", CHATGPT_SECRETS_URL, json={"session": session})
    except Exception as exc:
        if _not_signed_in(exc):
            raise CallError(409, "Hermes isn't signed in to ChatGPT") from None
        raise CallError(502, f"Couldn't reach OpenAI ({type(exc).__name__})") from None  # its text can hold secrets
    if answer.status >= 300:
        # A token OpenAI turned down reads as no sign-in: the person signs in again. Its words
        # can quote part of the token, so they stay out.
        if answer.status in (401, 403):
            raise CallError(409, "Hermes's ChatGPT sign-in was turned down")
        raise _refusal("OpenAI", answer)
    minted = answer.json()
    if not minted.get("value"):
        raise CallError(502, "OpenAI sent no call secret")
    return {"transport": "webrtc", "voiceSessionId": "hermes-call-" + uuid.uuid4().hex[:12],
            "clientSecret": minted["value"], "offerUrl": CHATGPT_OFFER_URL, "voice": voice,
            "model": CHATGPT_MODEL, "expiresAt": minted.get("expires_at")}


def start_grok(value, home, request, private_token=None):
    """A Grok call: xAI mints a short-lived client secret on Hermes's own X Premium or SuperGrok
    sign-in, and the device opens xAI's realtime socket with it. Through Hermes's signed requests
    where it signs for xAI; a Hermes whose helper signs only for ChatGPT (`ValueError`) is read
    through its own locked-refresh resolver instead (`private_token`; README, "What could break")."""
    voice = value.get("voice") if value.get("voice") in GROK_VOICES else GROK_VOICES[0]
    body = {"expires_after": {"seconds": 300}}
    try:
        try:
            answer = request(GROK_SIGN_IN, "POST", GROK_SECRETS_URL, json=body)
        except ValueError:
            if private_token is None:
                raise CallError(501, "This Hermes can't sign Grok requests for plugins") from None
            answer = private_token(GROK_SECRETS_URL, body)
    except CallError:
        raise
    except Exception as exc:
        if _not_signed_in(exc) or type(exc).__name__ == "AuthError":
            raise CallError(409, "Hermes isn't signed in to Grok") from None
        raise CallError(502, f"Couldn't reach xAI ({type(exc).__name__})") from None
    if answer.status >= 300:
        # A token xAI turned down reads as no sign-in: the person signs in again.
        if answer.status in (401, 403):
            raise CallError(409, "Hermes's Grok sign-in was turned down")
        raise _refusal("xAI", answer)
    minted = answer.json()
    if not minted.get("value"):
        raise CallError(502, "xAI sent no call secret")
    return {"transport": "websocket", "voiceSessionId": "hermes-grok-" + uuid.uuid4().hex[:12],
            "clientSecret": minted["value"], "url": GROK_URL,
            "session": grok_session(voice, value.get("agent"), value.get("vadThreshold"), read_soul(home)),
            "voice": voice, "model": GROK_MODEL, "expiresAt": minted.get("expires_at")}


def start(value, home, request, private_token=None):
    if value.get("plan") == "grok":
        return start_grok(value, home, request, private_token)
    return start_chatgpt(value, home, request)


def status():
    """That this profile's plugin takes calls, with each plan's voices. Whether a plan is signed in
    is Hermes's own answer (`/api/providers/oauth`), which the app reads as Models does."""
    return {"calls": 1, "voices": CHATGPT_VOICES, "grokVoices": GROK_VOICES}


# ── The call record ─────────────────────────────────────────────────────────────────────────────

MAX_LINES = 2000
MAX_CONSULTS = 500
MAX_TEXT = 4000
# A request the voice handed over, as long as its row: the app finds it there by its words.
MAX_REQUEST = 16000
MAX_ID = 128


def _bounded_id(value):
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= MAX_ID else None


# A SQLite row id, which JSON readers on the device take whole (a larger number fails the record).
MAX_ROW = 2**53


def _is_row(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_ROW


class Records:
    """Each chat's calls, one private file per chat under `<profile home>/moonstone-calls/`: the
    lines said on them, the rows of the turns the voice asked for, and the rows whose answer a voice
    was given, oldest first, bounded."""

    def __init__(self, home):
        self.dir = Path(home) / "moonstone-calls"

    def _file(self, session):
        # Session ids come from the request: hashed, so none can name a path.
        return self.dir / (hashlib.sha256(session.encode("utf-8")).hexdigest()[:40] + ".json")

    @contextlib.contextmanager
    def _locked(self, file):
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(file) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _read(self, file):
        try:
            if file.is_symlink():
                return {}
            value = json.loads(file.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, UnicodeError):
            return {}

    def read(self, session):
        session = _bounded_id(session)
        if session is None:
            raise ValueError("session")
        file = self._file(session)
        if not file.exists():
            return {"lines": [], "consults": [], "answered": []}
        with self._locked(file):
            value = self._read(file)
        # A row a device couldn't take whole would make it drop the whole record.
        def rows(field):
            return [c for c in value.get(field) or [] if isinstance(c, dict) and _is_row(c.get("row"))]
        return {"lines": value.get("lines") or [], "consults": rows("consults"), "answered": rows("answered")}

    def add(self, value):
        """Files a line (`entry`, `person`, `text`, `at`), a consult (`row`, the request's `text`
        and its `request` id) said on `call` in `session`, or that a voice was given the answer of
        the consult turn at row `answered` (asked on `call`), so the chat shows the voice's line in
        place of the agent's written answer. Once each: a retry of a line already filed, of a
        consult, or of an answer changes nothing. Hermes merges requests it held into one row, so a
        row can carry several consults, one per request, the same words twice included."""
        session, call = _bounded_id(value.get("session")), _bounded_id(value.get("call"))
        if session is None or call is None:
            raise ValueError("session and call")
        row, answered = value.get("row"), value.get("answered")
        if answered is not None:
            if not _is_row(answered):
                raise ValueError("answered")
            item = {"call": call, "row": answered}
            key, field, limit = (lambda c: c.get("row") == answered), "answered", MAX_CONSULTS
        elif row is not None:
            if not _is_row(row):
                raise ValueError("row")
            text, request = value.get("text"), value.get("request")
            if text is not None and not isinstance(text, str):
                raise ValueError("text")
            if request is not None and _bounded_id(request) is None:
                raise ValueError("request")
            item = {"call": call, "row": row, **({"text": text[:MAX_REQUEST]} if text else {}), **({"request": request} if request else {})}
            same = "request" if request else "text"
            key, field, limit = (lambda c: c.get("row") == row and c.get(same) == item.get(same)), "consults", MAX_CONSULTS
        else:
            entry, text, at = _bounded_id(value.get("entry")), value.get("text"), value.get("at")
            if entry is None or not isinstance(text, str) or not text.strip() or not isinstance(value.get("person"), bool):
                raise ValueError("line")
            # A time JSON can say but not hold (inf) would make the whole record unreadable.
            at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and 0 < at < 1e11 else time.time()
            item = {"call": call, "entry": entry, "person": value["person"], "text": text[:MAX_TEXT], "at": at}
            key, field, limit = (lambda c: c.get("call") == call and c.get("entry") == entry), "lines", MAX_LINES
        file = self._file(session)
        with self._locked(file):
            record = self._read(file)
            items = record.get(field) or []
            if any(key(existing) for existing in items):
                return False
            record[field] = (items + [item])[-limit:]
            fd, temp = tempfile.mkstemp(prefix=".moonstone-", dir=self.dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump(record, out, ensure_ascii=False, separators=(",", ":"))
                os.replace(temp, file)  # mkstemp is always 0600.
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
        return True
