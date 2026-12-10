"""Live phone calls with Jarvis over Twilio Voice.

Call flow (all TwiML, no media streams needed):

1. ``POST /webhooks/twilio/voice`` — Twilio hits this when someone calls the
   Jarvis number.  Unknown callers are refused; allowed callers hear a
   greeting and Jarvis starts listening (``<Gather input="speech">``).
2. ``POST /webhooks/twilio/voice/gather`` — Twilio sends the caller's
   transcribed speech.  The agent runs in a background thread (agents can
   take longer than Twilio's 15 s webhook timeout), and Twilio is told to
   wait and poll.
3. ``POST /webhooks/twilio/voice/poll`` — returns the spoken answer once it
   is ready, then listens again; otherwise pauses and polls again.

Conversation history is kept per caller by the ``ChannelBridge`` session
store under the ``twilio_voice`` channel type, so follow-up questions work
within a call and across calls.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, Optional
from urllib.parse import urlencode
from xml.sax.saxutils import escape, quoteattr

from fastapi import APIRouter, Request, Response

logger = logging.getLogger(__name__)

CHANNEL_TYPE = "twilio_voice"
VOICE_BASE = "/webhooks/twilio/voice"

_MAX_SPOKEN_CHARS = 1500
_POLL_PAUSE_SECONDS = 2
_MAX_WAIT_SECONDS = 180
_RESULT_TTL_SECONDS = 600
_HANGUP_PHRASES = {
    "bye",
    "goodbye",
    "good bye",
    "bye bye",
    "hang up",
    "that's all",
    "that is all",
    "end call",
    "stop",
}


def parse_allowed_callers(raw: str | Iterable[str] | None) -> set[str]:
    """Parse a comma-separated list of E.164 numbers into a set."""
    if raw is None:
        return set()
    items = re.split(r"[,;\n]+", raw) if isinstance(raw, str) else list(raw)
    return {_normalize_number(n) for n in items if n and n.strip()}


def _normalize_number(number: str) -> str:
    number = number.strip()
    digits = re.sub(r"\D", "", number)
    return f"+{digits}" if digits else ""


def format_for_speech(text: str) -> str:
    """Turn agent markdown into something pleasant to read aloud."""
    text = re.sub(r"```[\s\S]*?```", " (code omitted) ", text)
    text = re.sub(r"\$\$[\s\S]*?\$\$", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"\*{1,3}([^*]+)\*{1,3}", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"^\s*(?:[-*•]|\d+\.)\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > _MAX_SPOKEN_CHARS:
        cut = text[:_MAX_SPOKEN_CHARS]
        cut = cut[: cut.rfind(". ") + 1] or cut
        text = cut + " I've cut that short; ask me for more if you need it."
    return text


def _public_url(request: Request) -> str:
    """URL Twilio signed, honouring a reverse proxy / tunnel (e.g. ngrok)."""
    url = request.url
    proto = request.headers.get("X-Forwarded-Proto")
    host = request.headers.get("X-Forwarded-Host")
    if proto:
        url = url.replace(scheme=proto.split(",")[0].strip())
    if host:
        url = url.replace(netloc=host.split(",")[0].strip())
    return str(url)


class _Turn:
    __slots__ = ("done", "answer", "started")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.answer = ""
        self.started = time.monotonic()


class _TurnStore:
    """Pending answers, keyed by CallSid (one in-flight turn per call)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turns: Dict[str, _Turn] = {}

    def start(self, call_sid: str) -> _Turn:
        with self._lock:
            self._prune()
            turn = _Turn()
            self._turns[call_sid] = turn
            return turn

    def get(self, call_sid: str) -> Optional[_Turn]:
        with self._lock:
            return self._turns.get(call_sid)

    def pop(self, call_sid: str) -> None:
        with self._lock:
            self._turns.pop(call_sid, None)

    def _prune(self) -> None:
        now = time.monotonic()
        stale = [
            sid
            for sid, t in self._turns.items()
            if now - t.started > _RESULT_TTL_SECONDS
        ]
        for sid in stale:
            del self._turns[sid]


_VOICE_SYSTEM_PROMPT = (
    "You are Jarvis, talking to your owner on a live phone call. Your reply "
    "will be read aloud, so answer in a few short spoken sentences with no "
    "markdown, lists, links or code."
)


class _DirectAnswerer:
    """Answers with the server's own agent or engine.

    Used when no ``ChannelBridge`` with a backend is available (for example
    when phone calls are the only channel configured).  Keeps a short
    per-caller history so follow-up questions make sense.
    """

    def __init__(self, max_turns: int = 10) -> None:
        self._lock = threading.Lock()
        self._history: Dict[str, list[tuple[str, str]]] = {}
        self._max_turns = max_turns

    def answer(self, state: Any, caller: str, speech: str) -> str:
        with self._lock:
            history = list(self._history.get(caller, []))

        agent = getattr(state, "agent", None)
        engine = getattr(state, "engine", None)
        if agent is not None:
            lines = [f"{role}: {text}" for role, text in history]
            query = speech
            if lines:
                query = (
                    "Previous conversation on this call:\n"
                    + "\n".join(lines)
                    + f"\n\nCurrent message: {speech}"
                )
            query = f"{_VOICE_SYSTEM_PROMPT}\n\n{query}"
            result = agent.run(query)
            reply = getattr(result, "content", None) or str(result)
        elif engine is not None:
            from openjarvis.core.types import Message, Role

            messages = [Message(role=Role.SYSTEM, content=_VOICE_SYSTEM_PROMPT)]
            for role, text in history:
                messages.append(
                    Message(
                        role=Role.USER if role == "user" else Role.ASSISTANT,
                        content=text,
                    )
                )
            messages.append(Message(role=Role.USER, content=speech))
            result = engine.generate(
                messages, model=getattr(state, "model", "") or "", max_tokens=400
            )
            reply = result.get("content", "") if isinstance(result, dict) else ""
        else:
            return "Jarvis has no model running right now, so I can't answer."

        with self._lock:
            hist = self._history.setdefault(caller, [])
            hist += [("user", speech), ("assistant", reply)]
            del hist[: -2 * self._max_turns]
        return reply


def _bridge_can_answer(bridge: Any) -> bool:
    if bridge is None:
        return False
    # ChannelBridge answers only if it was given a backend; other bridge
    # implementations (and test doubles) are trusted as-is.
    if hasattr(bridge, "_system") and hasattr(bridge, "_deep_research_agent"):
        return bool(bridge._system or bridge._deep_research_agent)
    return True


def _twiml(*verbs: str) -> Response:
    body = '<?xml version="1.0" encoding="UTF-8"?><Response>'
    body += "".join(verbs) + "</Response>"
    return Response(content=body, media_type="application/xml")


def _say(text: str, voice: str) -> str:
    return f"<Say voice={quoteattr(voice)}>{escape(text)}</Say>"


def _gather(prompt: str, voice: str, language: str) -> str:
    inner = _say(prompt, voice) if prompt else ""
    return (
        f'<Gather input="speech" action="{VOICE_BASE}/gather" method="POST"'
        f' speechTimeout="auto" language={quoteattr(language)}>'
        f"{inner}</Gather>"
    )


def _redirect_to_poll(wait: int) -> str:
    query = escape(urlencode({"wait": wait}))
    return f'<Redirect method="POST">{VOICE_BASE}/poll?{query}</Redirect>'


def register_voice_routes(
    router: APIRouter,
    *,
    bridge: Any,
    validate_signature: Callable[[str, str, dict, str], bool],
    twilio_auth_token: str = "",
    allowed_callers: str | Iterable[str] | None = None,
    greeting: str = "Hi, this is Jarvis. How can I help?",
    voice: str = "Polly.Matthew",
    language: str = "en-US",
) -> None:
    """Attach the Twilio Voice endpoints to *router* (prefix ``/webhooks``)."""
    allowed = parse_allowed_callers(allowed_callers)
    turns = _TurnStore()
    direct = _DirectAnswerer()

    async def _verify(request: Request) -> tuple[Optional[dict], Optional[Response]]:
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        if not twilio_auth_token:
            logger.error("Twilio voice webhook rejected: TWILIO_AUTH_TOKEN not set.")
            return None, Response("Webhook signature verification not configured", 403)
        signature = request.headers.get("X-Twilio-Signature", "")
        if not validate_signature(
            twilio_auth_token, _public_url(request), params, signature
        ):
            return None, Response("Invalid signature", status_code=403)
        caller = _normalize_number(params.get("From", ""))
        if not allowed or caller not in allowed:
            # Fail closed: Jarvis can read your mail, calendar and files, so
            # only explicitly allowed phone numbers may talk to it.
            logger.warning("Refusing voice call from non-allowed caller %s", caller)
            return None, _twiml(
                _say("Sorry, this number is not authorised to use Jarvis.", voice),
                "<Hangup/>",
            )
        params["From"] = caller
        return params, None

    def _bridge(request: Request) -> Any:
        return bridge or getattr(request.app.state, "channel_bridge", None)

    @router.post("/twilio/voice")
    async def voice_incoming(request: Request) -> Response:
        params, err = await _verify(request)
        if err is not None:
            return err
        logger.info("Voice call %s from %s", params.get("CallSid"), params["From"])
        return _twiml(
            _gather(greeting, voice, language),
            _say("I didn't hear anything. Goodbye.", voice),
        )

    @router.post("/twilio/voice/gather")
    async def voice_gather(request: Request) -> Response:
        params, err = await _verify(request)
        if err is not None:
            return err
        call_sid = params.get("CallSid", "")
        speech = params.get("SpeechResult", "").strip()

        if not speech:
            return _twiml(
                _gather(
                    "Sorry, I didn't catch that. Could you say it again?",
                    voice,
                    language,
                ),
                _say("Goodbye.", voice),
            )
        if speech.lower().strip(" .!?") in _HANGUP_PHRASES:
            turns.pop(call_sid)
            return _twiml(_say("Goodbye!", voice), "<Hangup/>")

        active = _bridge(request)
        state = request.app.state
        caller = params["From"]
        turn = turns.start(call_sid)

        def _run() -> None:
            try:
                if _bridge_can_answer(active):
                    turn.answer = active.handle_incoming(
                        caller,
                        speech,
                        CHANNEL_TYPE,
                        metadata={"call_sid": call_sid},
                        max_length=_MAX_SPOKEN_CHARS * 2,
                    )
                else:
                    turn.answer = direct.answer(state, caller, speech)
            except Exception:
                logger.exception("Voice turn failed for call %s", call_sid)
                turn.answer = "Sorry, something went wrong while I was thinking."
            finally:
                turn.done.set()

        threading.Thread(target=_run, name=f"voice-{call_sid}", daemon=True).start()

        # Give fast answers a moment so they don't need a poll round-trip.
        await asyncio.to_thread(turn.done.wait, 4)
        if turn.done.is_set():
            return _answer(call_sid, turn)
        return _twiml(_say("One moment.", voice), _redirect_to_poll(0))

    @router.post("/twilio/voice/poll")
    async def voice_poll(request: Request) -> Response:
        params, err = await _verify(request)
        if err is not None:
            return err
        call_sid = params.get("CallSid", "")
        turn = turns.get(call_sid)
        if turn is None:
            return _twiml(
                _gather("What else can I do for you?", voice, language),
                _say("Goodbye.", voice),
            )

        await asyncio.to_thread(turn.done.wait, 8)
        if turn.done.is_set():
            return _answer(call_sid, turn)

        try:
            waited = int(request.query_params.get("wait", "0"))
        except ValueError:
            waited = 0
        waited += 8 + _POLL_PAUSE_SECONDS
        if waited > _MAX_WAIT_SECONDS:
            turns.pop(call_sid)
            return _twiml(
                _gather(
                    "Sorry, that is taking too long. "
                    "Try asking again, or ask something simpler.",
                    voice,
                    language,
                ),
                _say("Goodbye.", voice),
            )
        filler = "Still working on it." if waited % 30 < 10 else ""
        verbs = [_say(filler, voice)] if filler else []
        verbs += [f'<Pause length="{_POLL_PAUSE_SECONDS}"/>', _redirect_to_poll(waited)]
        return _twiml(*verbs)

    def _answer(call_sid: str, turn: _Turn) -> Response:
        turns.pop(call_sid)
        spoken = format_for_speech(turn.answer or "I don't have an answer for that.")
        return _twiml(
            _say(spoken, voice),
            _gather("", voice, language),
            _gather("Anything else?", voice, language),
            _say("Okay, goodbye.", voice),
            "<Hangup/>",
        )
