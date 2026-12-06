"""Unit tests for the MAI-Transcribe provider.

No network and no API key: a fake httpx client records each outbound request
and replays canned responses, so the wire format is asserted, not assumed.
Live verification is scripts/compare_stt.py with OPENROUTER_API_KEY set.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from speech_mcp.providers.mai import (
    DEFAULT_OPENROUTER_MODEL,
    MAIConfig,
    MAIProvider,
    _clean_terms,
    _iso639_1,
    _normalize_azure,
    _normalize_openrouter,
)


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, text_body: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text_body or json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeClient:
    calls: list[dict] = []
    responses: list[_FakeResponse] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        type(self).calls.append({"url": url, **kwargs})
        return type(self).responses.pop(0)


@pytest.fixture
def fake_http(monkeypatch):
    _FakeClient.calls = []
    _FakeClient.responses = []
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    return _FakeClient


@pytest.fixture
def audio_file(tmp_path):
    path = tmp_path / "clip.flac"
    path.write_bytes(b"fLaC-fake-bytes")
    return str(path)


def _openrouter() -> MAIProvider:
    return MAIProvider(MAIConfig(api_key="test-key"))


def _azure() -> MAIProvider:
    return MAIProvider(
        MAIConfig(backend="azure", azure_endpoint="https://res.cognitiveservices.azure.com/", azure_key="k")
    )


# --- construction ------------------------------------------------------------


def test_requires_key_for_openrouter():
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        MAIProvider(MAIConfig(api_key=""))


def test_requires_endpoint_and_key_for_azure():
    with pytest.raises(ValueError, match="MAI_AZURE_ENDPOINT"):
        MAIProvider(MAIConfig(backend="azure", azure_key="k"))


def test_rejects_unknown_backend():
    with pytest.raises(ValueError, match="MAI_BACKEND"):
        MAIProvider(MAIConfig(backend="nope", api_key="k"))


def test_model_id_follows_backend():
    assert _openrouter().model_id == DEFAULT_OPENROUTER_MODEL
    assert _azure().model_id == "MAI-Transcribe-2"


# --- helpers -----------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [("auto", None), ("", None), ("ja-JP", "ja"), ("de", "de")])
def test_iso639_1(raw, expected):
    assert _iso639_1(raw) == expected


def test_clean_terms_dedupes_caps_and_drops_long():
    terms = ["FastMCP", "FastMCP", "", "x" * 101, "Goliath", "egui"]
    assert _clean_terms(terms, limit=2) == ["FastMCP", "Goliath"]


def test_normalize_openrouter_groups_diarized_words():
    payload = {
        "words": [
            {"word": "hello", "start": 0.0, "end": 0.4, "speaker": 0},
            {"word": "there", "start": 0.4, "end": 0.8, "speaker": 0},
            {"word": "hi", "start": 1.0, "end": 1.2, "speaker": 1},
            {"word": "[laughter]", "start": 1.2, "end": 1.5, "type": "audio_event", "speaker": 1},
        ]
    }
    segs = _normalize_openrouter(payload)
    assert [s["text"] for s in segs] == ["hello there", "hi"]
    assert segs[0]["speaker"] == 0 and segs[0]["end_s"] == 0.8
    assert segs[1]["speaker"] == 1


def test_normalize_openrouter_joins_cjk_without_spaces():
    payload = {
        "words": [
            {"word": "こんにちは", "start": 0.0, "end": 0.5, "speaker": 0},
            {"word": "世界", "start": 0.5, "end": 0.9, "speaker": 0},
        ]
    }
    assert _normalize_openrouter(payload)[0]["text"] == "こんにちは世界"


def test_normalize_openrouter_falls_back_to_segments():
    payload = {"segments": [{"id": 0, "start": 1.0, "end": 2.5, "text": " Guten Morgen "}]}
    assert _normalize_openrouter(payload) == [{"speaker": 1, "start_s": 1.0, "end_s": 2.5, "text": "Guten Morgen"}]


def test_normalize_azure_reads_milliseconds():
    payload = {
        "durationMilliseconds": 3000,
        "combinedPhrases": [{"text": "Hello Fritz."}],
        "phrases": [{"offsetMilliseconds": 500, "durationMilliseconds": 1500, "text": "Hello Fritz.", "speaker": 2}],
    }
    text, segs = _normalize_azure(payload)
    assert text == "Hello Fritz."
    assert segs == [{"speaker": 2, "start_s": 0.5, "end_s": 2.0, "text": "Hello Fritz."}]


# --- OpenRouter wire format ------------------------------------------------------


async def test_openrouter_request_body(fake_http, audio_file):
    fake_http.responses = [_FakeResponse(payload={"text": "ok", "usage": {"seconds": 1.0, "cost": 0.00003}})]
    result = await _openrouter().transcribe_file(audio_file, language="ja-JP", keyterms=["Benny"])

    assert result["success"] is True and result["text"] == "ok"
    assert result["usage"]["seconds"] == 1.0
    call = fake_http.calls[0]
    assert call["url"] == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert call["headers"]["Authorization"] == "Bearer test-key"
    body = call["json"]
    assert body["model"] == "microsoft/mai-transcribe-2.5"
    assert body["input_audio"]["format"] == "flac"
    assert base64.b64decode(body["input_audio"]["data"]) == b"fLaC-fake-bytes"
    assert body["language"] == "ja"
    assert body["keyterms"] == ["Benny"]
    assert body["diarize"] is True and body["response_format"] == "verbose_json"


async def test_openrouter_auto_language_omits_field_and_uses_default_terms(fake_http, audio_file):
    fake_http.responses = [_FakeResponse(payload={"text": "ok"})]
    await _openrouter().transcribe_file(audio_file)
    body = fake_http.calls[0]["json"]
    assert "language" not in body
    assert "FastMCP" in body["keyterms"]


async def test_openrouter_400_retries_minimal_and_reports_dropped(fake_http, audio_file):
    fake_http.responses = [
        _FakeResponse(400, payload={"error": {"message": "keyterms not supported"}}),
        _FakeResponse(payload={"text": "plain"}),
    ]
    result = await _openrouter().transcribe_file(audio_file)

    assert result["success"] is True and result["degraded"] is True
    assert set(result["dropped_options"]) >= {"keyterms", "diarize"}
    retry_body = fake_http.calls[1]["json"]
    assert "keyterms" not in retry_body and "diarize" not in retry_body
    assert "response_format" not in retry_body


async def test_openrouter_auth_error_is_reported(fake_http, audio_file):
    fake_http.responses = [_FakeResponse(401, payload={"error": "bad key"})]
    result = await _openrouter().transcribe_file(audio_file)
    assert result["success"] is False and "[401]" in result["error"]
    assert len(fake_http.calls) == 1


async def test_missing_file(fake_http):
    result = await _openrouter().transcribe_file("Z:/nope/missing.wav")
    assert result["success"] is False and "File not found" in result["error"]
    assert fake_http.calls == []


async def test_chunk_disables_diarization(fake_http):
    fake_http.responses = [_FakeResponse(payload={"text": "chunk"})]
    b64 = base64.b64encode(b"RIFFfake").decode()
    result = await _openrouter().transcribe_chunk(b64, sample_rate=8000)
    assert result["text"] == "chunk" and result["sample_rate"] == 8000
    assert "diarize" not in fake_http.calls[0]["json"]


async def test_chunk_rejects_empty():
    result = await _openrouter().transcribe_chunk("")
    assert result["success"] is False


# --- Azure wire format ---------------------------------------------------------


async def test_azure_multipart_definition(fake_http, audio_file):
    fake_http.responses = [
        _FakeResponse(payload={"combinedPhrases": [{"text": "hallo"}], "phrases": [], "durationMilliseconds": 900})
    ]
    result = await _azure().transcribe_file(audio_file, language="de", keyterms=["Alsergrund"])

    assert result["success"] is True and result["text"] == "hallo" and result["duration_s"] == 0.9
    call = fake_http.calls[0]
    assert call["url"] == (
        "https://res.cognitiveservices.azure.com/speechtotext/transcriptions:transcribe?api-version=2025-10-15"
    )
    assert call["headers"] == {"Ocp-Apim-Subscription-Key": "k"}
    assert "audio" in call["files"]
    definition = json.loads(call["data"]["definition"])
    assert definition["enhancedMode"] == {"enabled": True, "model": "MAI-Transcribe-2"}
    assert definition["phraseList"] == {"phrases": ["Alsergrund"]}
    assert definition["locales"] == ["de"]
    assert definition["diarization"]["enabled"] is True


async def test_azure_400_drops_diarization(fake_http, audio_file):
    fake_http.responses = [_FakeResponse(400, payload={"error": "no diarization"}), _FakeResponse(payload={})]
    result = await _azure().transcribe_file(audio_file)
    assert result["success"] is True and result["dropped_options"] == ["diarization"]
    assert "diarization" not in json.loads(fake_http.calls[1]["data"]["definition"])
