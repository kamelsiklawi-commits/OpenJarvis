"""Tests for live phone calls over Twilio Voice."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi", reason="openjarvis[server] not installed")
pytest.importorskip("twilio", reason="openjarvis[channel-twilio] not installed")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from openjarvis.server.voice_routes import format_for_speech, parse_allowed_callers
from openjarvis.server.webhook_routes import create_webhook_router

TOKEN = "test_token"
OWNER = "+15551234567"
BASE = "http://testserver"


def _post(client, path, data, *, token=TOKEN, headers=None):
    url = BASE + path
    sig = RequestValidator(token).compute_signature(url, data)
    return client.post(
        path, data=data, headers={"X-Twilio-Signature": sig, **(headers or {})}
    )


def _app(bridge=None, allowed=OWNER, state=None):
    app = FastAPI()
    app.include_router(
        create_webhook_router(
            bridge=bridge,
            twilio_auth_token=TOKEN,
            twilio_voice_allowed_callers=allowed,
        )
    )
    for k, v in (state or {}).items():
        setattr(app.state, k, v)
    return TestClient(app)


@pytest.fixture
def bridge():
    b = MagicMock()
    b.handle_incoming.return_value = "**Sure.** You have 2 meetings today."
    return b


def test_incoming_call_greets_and_listens(bridge):
    resp = _post(
        _app(bridge), "/webhooks/twilio/voice", {"From": OWNER, "CallSid": "CA1"}
    )
    assert resp.status_code == 200
    assert '<Gather input="speech"' in resp.text
    assert "this is Jarvis" in resp.text


def test_unsigned_request_rejected(bridge):
    resp = _app(bridge).post("/webhooks/twilio/voice", data={"From": OWNER})
    assert resp.status_code == 403


def test_bad_signature_rejected(bridge):
    resp = _post(_app(bridge), "/webhooks/twilio/voice", {"From": OWNER}, token="wrong")
    assert resp.status_code == 403


def test_unknown_caller_refused(bridge):
    resp = _post(
        _app(bridge),
        "/webhooks/twilio/voice",
        {"From": "+15550000000", "CallSid": "CA1"},
    )
    assert "not authorised" in resp.text
    assert "<Hangup/>" in resp.text


def test_no_allowlist_refuses_everyone(bridge):
    resp = _post(
        _app(bridge, allowed=""),
        "/webhooks/twilio/voice",
        {"From": OWNER, "CallSid": "CA1"},
    )
    assert "<Hangup/>" in resp.text


def test_speech_is_answered_and_spoken(bridge):
    resp = _post(
        _app(bridge),
        "/webhooks/twilio/voice/gather",
        {"From": OWNER, "CallSid": "CA1", "SpeechResult": "What's on my calendar?"},
    )
    assert resp.status_code == 200
    assert "You have 2 meetings today." in resp.text
    assert "**" not in resp.text
    bridge.handle_incoming.assert_called_once()
    args, kwargs = bridge.handle_incoming.call_args
    assert args[:3] == (OWNER, "What's on my calendar?", "twilio_voice")


def test_slow_answer_is_polled(bridge):
    release = threading.Event()

    def slow(*a, **k):
        release.wait(10)
        return "Done thinking."

    bridge.handle_incoming.side_effect = slow
    client = _app(bridge)
    resp = _post(
        client,
        "/webhooks/twilio/voice/gather",
        {"From": OWNER, "CallSid": "CA2", "SpeechResult": "hard one"},
    )
    assert "/webhooks/twilio/voice/poll" in resp.text
    release.set()
    resp = _post(
        client, "/webhooks/twilio/voice/poll?wait=0", {"From": OWNER, "CallSid": "CA2"}
    )
    assert "Done thinking." in resp.text


def test_goodbye_hangs_up(bridge):
    resp = _post(
        _app(bridge),
        "/webhooks/twilio/voice/gather",
        {"From": OWNER, "CallSid": "CA1", "SpeechResult": "Goodbye."},
    )
    assert "<Hangup/>" in resp.text
    bridge.handle_incoming.assert_not_called()


def test_falls_back_to_server_agent_with_history():
    agent = MagicMock()
    agent.run.side_effect = [
        SimpleNamespace(content="It is sunny."),
        SimpleNamespace(content="Yes, take sunglasses."),
    ]
    client = _app(bridge=None, state={"agent": agent, "engine": None})
    r1 = _post(
        client,
        "/webhooks/twilio/voice/gather",
        {"From": OWNER, "CallSid": "CA3", "SpeechResult": "Weather?"},
    )
    assert "It is sunny." in r1.text
    r2 = _post(
        client,
        "/webhooks/twilio/voice/gather",
        {"From": OWNER, "CallSid": "CA3", "SpeechResult": "Sunglasses?"},
    )
    assert "take sunglasses" in r2.text
    second_query = agent.run.call_args_list[1].args[0]
    assert "It is sunny." in second_query


def test_signature_checked_against_tunnel_url(bridge):
    client = _app(bridge)
    data = {"From": OWNER, "CallSid": "CA1"}
    public = "https://abc.ngrok.app/webhooks/twilio/voice"
    sig = RequestValidator(TOKEN).compute_signature(public, data)
    resp = client.post(
        "/webhooks/twilio/voice",
        data=data,
        headers={
            "X-Twilio-Signature": sig,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "abc.ngrok.app",
        },
    )
    assert "<Gather" in resp.text


def test_helpers():
    assert parse_allowed_callers("+1 (555) 123-4567, +44 20 7946 0000") == {
        "+15551234567",
        "+442079460000",
    }
    spoken = format_for_speech("# Title\n- **one** [link](http://x)\n```py\nx\n```")
    assert spoken == "Title one link (code omitted)"
