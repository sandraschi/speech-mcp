"""Gemini Live Translate WebSocket proxy, against a fake Live session (no network)."""

import json
from types import SimpleNamespace as NS

import pytest
from fastapi import WebSocketDisconnect

from speech_mcp import streaming


class FakeWebSocket:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent_text = []
        self.sent_bytes = []

    async def receive(self):
        if not self.incoming:
            raise WebSocketDisconnect()
        return self.incoming.pop(0)

    async def send_text(self, text):
        self.sent_text.append(json.loads(text))

    async def send_bytes(self, data):
        self.sent_bytes.append(data)


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.sent = []

    async def send_realtime_input(self, **kw):
        self.sent.append(kw)

    async def receive(self):
        for r in self.responses:
            yield r


class FakeConnect:
    def __init__(self, session, record):
        self.session, self.record = session, record

    def __call__(self, model, config):
        self.record["model"], self.record["config"] = model, config
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def fake_genai(monkeypatch):
    from google import genai

    record = {}
    responses = [
        NS(
            server_content=NS(
                model_turn=NS(parts=[NS(inline_data=NS(data=b"\x00\x01" * 240))]),
                input_transcription=NS(text="Guten Morgen"),
                output_transcription=NS(text="Good morning"),
                turn_complete=True,
            )
        ),
        NS(server_content=None),
    ]
    session = FakeSession(responses)
    client = NS(aio=NS(live=NS(connect=FakeConnect(session, record))))

    def make_client(api_key, http_options=None):
        record["http"] = http_options
        return client

    monkeypatch.setattr(genai, "Client", make_client)
    return record, session


async def test_translate_config_and_relay(fake_genai):
    record, session = fake_genai
    ws = FakeWebSocket(
        [
            {"type": "websocket.receive", "bytes": b"\x00" * 3200},
            {"type": "websocket.receive", "text": json.dumps({"type": "end_turn"})},
            {"type": "websocket.receive", "text": json.dumps({"type": "text", "text": "ignored"})},
            {"type": "websocket.disconnect"},
        ]
    )

    await streaming._handle_gemini_translate(ws, "k", target_language="ja", echo_target_language=True)

    assert record["model"] == "gemini-4-live-translate"
    assert record["http"] == {"api_version": "v1beta"}
    tc = record["config"].translation_config
    assert tc.target_language_code == "ja" and tc.echo_target_language is True

    assert ws.sent_text[0] == {
        "type": "session_ready",
        "model": "gemini-4-live-translate",
        "target": "ja",
        "echo": True,
    }
    assert {"type": "transcript", "role": "source", "text": "Guten Morgen"} in ws.sent_text
    assert {"type": "transcript", "role": "translation", "text": "Good morning"} in ws.sent_text
    assert {"type": "turn_complete"} in ws.sent_text
    assert len(ws.sent_bytes) == 1 and ws.sent_bytes[0][:4] == b"RIFF"

    # audio forwarded, end_turn flushed, text injection ignored (audio-only model)
    assert "audio" in session.sent[0]
    assert session.sent[1] == {"audio_stream_end": True}
    assert len(session.sent) == 2


async def test_translate_connect_error_reaches_browser(monkeypatch):
    from google import genai

    def connect(model, config):
        raise RuntimeError("API_KEY_INVALID")

    monkeypatch.setattr(genai, "Client", lambda api_key, http_options=None: NS(aio=NS(live=NS(connect=connect))))
    ws = FakeWebSocket([])
    await streaming._handle_gemini_translate(ws, "k")
    assert ws.sent_text == [{"type": "error", "message": "API_KEY_INVALID"}]
