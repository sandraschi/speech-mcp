"""Microsoft AI MAI-Transcribe provider - batch speech-to-text over two hosted routes.

MAI-Transcribe has no published weights; it is cloud-only. FunASR stays the
local default. This provider is an opt-in accuracy/diarization/biasing lane.

Verified against the public docs on 2026-12-06:

OpenRouter (default backend, model ``microsoft/mai-transcribe-2.5``)
    POST https://openrouter.ai/api/v1/audio/transcriptions   (application/json)
    header: Authorization: Bearer <OPENROUTER_API_KEY>
    fields: model, input_audio {data: <base64>, format: wav|mp3|flac|...},
            language (ISO-639-1), temperature, keyterms (<=1000 terms, 1-100 chars),
            diarize (requires response_format=verbose_json),
            response_format (json|verbose_json), timestamp_granularities
    -> {text, usage{cost, seconds, ...}, language?, duration?, segments?, words?}
    keyterms / diarize / verbose_json return 400 when the routed model does not
    support them, so this module retries once with a minimal payload and
    reports which options were dropped instead of failing outright.

Azure Speech (``MAI_BACKEND=azure``, model ``MAI-Transcribe-2`` at time of writing;
2.5 was not yet listed in the Azure Speech docs)
    POST {endpoint}/speechtotext/transcriptions:transcribe?api-version=2025-10-15
    header: Ocp-Apim-Subscription-Key: <key>
    multipart: audio=<file>, definition=<json>
    definition: {"enhancedMode": {"enabled": true, "model": "<model>"},
                 "phraseList": {"phrases": [...]}, "locales": ["ja"],
                 "diarization": {"enabled": true, "maxSpeakers": N}}
    -> fast-transcription shape: {durationMilliseconds, combinedPhrases[{text}],
       phrases[{offsetMilliseconds, durationMilliseconds, text, speaker?, locale?}]}

Japanese and German are both listed as supported for MAI-Transcribe-2 on Azure.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_OPENROUTER_BASE = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "microsoft/mai-transcribe-2.5"
DEFAULT_AZURE_MODEL = "MAI-Transcribe-2"
AZURE_API_VERSION = "2025-10-15"
OPENROUTER_MAX_KEYTERMS = 1000
AZURE_MAX_PHRASES = 10000
BACKENDS = ("openrouter", "azure")

# Fleet vocabulary general ASR mangles. Override with MAI_KEYTERMS (comma-separated).
_DEFAULT_KEYTERMS: tuple[str, ...] = (
    "FastMCP",
    "MCP",
    "NSSM",
    "FunASR",
    "Voxtral",
    "OpenRouter",
    "OpenCode",
    "Goliath",
    "Tauri",
    "egui",
    "speech-mcp",
    "devcraft",
    "wikicraft",
    "celcraft",
)

_AUDIO_FORMATS = {
    ".wav": "wav",
    ".mp3": "mp3",
    ".flac": "flac",
    ".m4a": "m4a",
    ".ogg": "ogg",
    ".opus": "ogg",
    ".webm": "webm",
    ".aac": "aac",
}

_STATUS_HINTS: dict[int, str] = {
    400: "malformed audio or an option the routed model does not support",
    401: "the API key was not accepted",
    402: "insufficient credits on the account",
    403: "key lacks access to this model or resource",
    404: "model or endpoint not found (check MAI_MODEL / MAI_AZURE_ENDPOINT)",
    413: "audio payload too large",
    429: "rate limited; back off and retry",
}


@dataclass(frozen=True)
class MAIConfig:
    """Runtime configuration for MAI-Transcribe (env vars resolved in server.py)."""

    backend: str = "openrouter"
    api_key: str = ""
    base_url: str = DEFAULT_OPENROUTER_BASE
    model: str = DEFAULT_OPENROUTER_MODEL
    azure_endpoint: str = ""
    azure_key: str = ""
    azure_model: str = DEFAULT_AZURE_MODEL
    timeout_s: float = 300.0
    diarize: bool = True
    max_speakers: int = 4
    keyterms: tuple[str, ...] = field(default_factory=lambda: _DEFAULT_KEYTERMS)

    @property
    def active_model(self) -> str:
        return self.azure_model if self.backend == "azure" else self.model


def _iso639_1(language: str) -> str | None:
    """'auto' -> None, 'ja-JP' -> 'ja', 'de' -> 'de'."""
    if not language or language.lower() == "auto":
        return None
    return language.split("-")[0].split("_")[0].lower()


def _audio_format(file_path: str) -> str:
    return _AUDIO_FORMATS.get(os.path.splitext(file_path)[1].lower(), "wav")


def _clean_terms(terms: list[str] | tuple[str, ...] | None, limit: int) -> list[str]:
    """Dedupe, drop empties and over-long terms (OpenRouter caps at 100 chars), cap count."""
    seen: set[str] = set()
    out: list[str] = []
    for term in terms or ():
        t = str(term).strip()
        if not t or len(t) > 100 or t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def _format_transcript_lines(segments: list[dict]) -> str:
    """Human-readable transcript with timestamps and speaker labels (matches funasr.py)."""
    return "\n".join(
        f"[{s['start_s']:05.2f}s -> {s['end_s']:05.2f}s] [Speaker {s['speaker']}]: {s['text']}" for s in segments
    )


def _speaker_of(item: dict) -> Any:
    for key in ("speaker", "speaker_label", "speakerId"):
        if item.get(key) is not None:
            return item[key]
    return None


def _segments_from_words(words: list[Any]) -> list[dict]:
    """Group diarized words into contiguous same-speaker segments."""
    segments: list[dict] = []
    for w in words or []:
        if not isinstance(w, dict) or w.get("type") == "audio_event":
            continue
        token = str(w.get("word", "")).strip()
        if not token:
            continue
        speaker = _speaker_of(w)
        speaker = speaker if speaker is not None else 1
        start = float(w.get("start") or 0.0)
        end = float(w.get("end") or start)
        if segments and segments[-1]["speaker"] == speaker:
            seg = segments[-1]
            # CJK words carry no spaces; latin words do.
            joiner = "" if token[:1] and ord(token[0]) > 0x2E80 else " "
            seg["text"] = f"{seg['text']}{joiner}{token}"
            seg["end_s"] = round(max(seg["end_s"], end), 3)
        else:
            segments.append({"speaker": speaker, "start_s": round(start, 3), "end_s": round(end, 3), "text": token})
    return segments


def _normalize_openrouter(payload: dict) -> list[dict]:
    """OpenRouter verbose_json -> {speaker, start_s, end_s, text}. Prefers diarized words."""
    words = payload.get("words") or []
    if any(isinstance(w, dict) and _speaker_of(w) is not None for w in words):
        return _segments_from_words(words)
    segments: list[dict] = []
    for item in payload.get("segments") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        start = float(item.get("start") or 0.0)
        end = float(item.get("end") or start)
        speaker = _speaker_of(item)
        segments.append(
            {
                "speaker": speaker if speaker is not None else 1,
                "start_s": round(start, 3),
                "end_s": round(max(end, start), 3),
                "text": text,
            }
        )
    return segments


def _normalize_azure(payload: dict) -> tuple[str, list[dict]]:
    """Azure fast-transcription response -> (text, segments). Offsets are milliseconds."""
    segments: list[dict] = []
    for item in payload.get("phrases") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        start_ms = float(item.get("offsetMilliseconds") or 0)
        dur_ms = float(item.get("durationMilliseconds") or 0)
        speaker = item.get("speaker")
        segments.append(
            {
                "speaker": speaker if speaker is not None else 1,
                "start_s": round(start_ms / 1000.0, 3),
                "end_s": round((start_ms + dur_ms) / 1000.0, 3),
                "text": text,
            }
        )
    combined = payload.get("combinedPhrases") or []
    text = " ".join(str(c.get("text", "")).strip() for c in combined if isinstance(c, dict)).strip()
    if not text:
        text = " ".join(s["text"] for s in segments).strip()
    return text, segments


class MAIProvider:
    """MAI-Transcribe batch STT. Async surface matches FunASRProvider / MistralProvider."""

    def __init__(self, config: MAIConfig):
        if config.backend not in BACKENDS:
            raise ValueError(f"MAI_BACKEND must be one of {BACKENDS}, got {config.backend!r}")
        if config.backend == "openrouter" and not config.api_key:
            raise ValueError("OPENROUTER_API_KEY (or MAI_API_KEY) is not set.")
        if config.backend == "azure" and not (config.azure_endpoint and config.azure_key):
            raise ValueError("MAI_AZURE_ENDPOINT and MAI_AZURE_KEY are required for MAI_BACKEND=azure.")
        self._config = config

    @property
    def config(self) -> MAIConfig:
        return self._config

    @property
    def model_id(self) -> str:
        return self._config.active_model

    def describe(self) -> dict:
        """Status block for provider listings (never includes keys)."""
        return {
            "backend": self._config.backend,
            "model": self._config.active_model,
            "diarize_default": self._config.diarize,
            "keyterms": len(self._config.keyterms),
        }

    async def transcribe_file(
        self,
        file_path: str,
        language: str = "auto",
        diarize: bool | None = None,
        keyterms: list[str] | None = None,
    ) -> dict:
        """Transcribe a local audio file. ``keyterms`` defaults to the configured fleet vocabulary."""
        if not os.path.isfile(file_path):
            return {
                "success": False,
                "error": f"File not found: {file_path}",
                "recovery": "Provide an existing WAV/MP3/FLAC path, or use transcribe_stream_chunk for raw audio.",
                "provider": "mai",
            }
        with open(file_path, "rb") as fh:
            audio = fh.read()
        return await self.transcribe_bytes(
            audio,
            filename=os.path.basename(file_path),
            audio_format=_audio_format(file_path),
            language=language,
            diarize=diarize,
            keyterms=keyterms,
        )

    async def transcribe_chunk(
        self,
        audio_base64: str,
        sample_rate: int = 16000,
        language: str = "auto",
        mime_type: str = "audio/wav",
    ) -> dict:
        """Stateless transcription of one base64 chunk (no diarization; chunks are short)."""
        try:
            audio = base64.b64decode(audio_base64)
        except Exception as exc:
            return {"success": False, "error": f"Invalid base64 audio: {exc}", "provider": "mai"}
        if not audio:
            return {"success": False, "error": "Empty audio payload", "provider": "mai"}
        fmt = "mp3" if ("mpeg" in mime_type or "mp3" in mime_type) else "flac" if "flac" in mime_type else "wav"
        result = await self.transcribe_bytes(
            audio, filename=f"chunk.{fmt}", audio_format=fmt, language=language, diarize=False
        )
        if result.get("success"):
            result["sample_rate"] = sample_rate
        return result

    async def transcribe_bytes(
        self,
        audio: bytes,
        filename: str = "audio.wav",
        audio_format: str = "wav",
        language: str = "auto",
        diarize: bool | None = None,
        keyterms: list[str] | None = None,
    ) -> dict:
        want_diarize = self._config.diarize if diarize is None else diarize
        terms_src = keyterms if keyterms is not None else self._config.keyterms
        if self._config.backend == "azure":
            terms = _clean_terms(terms_src, AZURE_MAX_PHRASES)
            return await self._azure(audio, filename, language, want_diarize, terms)
        terms = _clean_terms(terms_src, OPENROUTER_MAX_KEYTERMS)
        return await self._openrouter(audio, audio_format, language, want_diarize, terms)

    # --- OpenRouter -------------------------------------------------------

    async def _openrouter(self, audio: bytes, fmt: str, language: str, diarize: bool, terms: list[str]) -> dict:
        base: dict[str, Any] = {
            "model": self._config.model,
            "input_audio": {"data": base64.b64encode(audio).decode("ascii"), "format": fmt},
        }
        lang = _iso639_1(language)
        if lang:
            base["language"] = lang

        full = dict(base)
        optional: list[str] = []
        if terms:
            full["keyterms"] = terms
            optional.append("keyterms")
        if diarize:
            full["diarize"] = True
            full["response_format"] = "verbose_json"
            full["timestamp_granularities"] = ["segment", "word"]
            optional.append("diarize")
        else:
            full["response_format"] = "verbose_json"
            full["timestamp_granularities"] = ["segment"]

        url = f"{self._config.base_url.rstrip('/')}/audio/transcriptions"
        headers = {"Authorization": f"Bearer {self._config.api_key}", "X-Title": "speech-mcp"}

        resp, err = await self._post_json(url, headers, full)
        dropped: list[str] = []
        first_error: str | None = None
        if resp is not None and resp.status_code == 400 and optional:
            # Retry once with a minimal body so an unsupported option degrades instead of failing.
            first_error = resp.text[:300]
            dropped = [*optional, "verbose_json"]
            resp, err = await self._post_json(url, headers, base)
        if err:
            return {"success": False, "error": err, "provider": "mai"}
        assert resp is not None
        if resp.status_code != 200:
            return self._http_error(resp)
        try:
            payload = resp.json()
        except ValueError:
            return {"success": False, "error": "response was not JSON", "provider": "mai"}

        segments = _normalize_openrouter(payload)
        text = str(payload.get("text") or " ".join(s["text"] for s in segments)).strip()
        result: dict[str, Any] = {
            "success": True,
            "provider": "mai",
            "backend": "openrouter",
            "model": self._config.model,
            "language": payload.get("language"),
            "text": text,
            "segments": segments,
            "formatted": _format_transcript_lines(segments) or text,
            "usage": payload.get("usage"),
        }
        if payload.get("confidence") is not None:
            result["confidence"] = payload["confidence"]
        if dropped:
            result["degraded"] = True
            result["dropped_options"] = dropped
            result["first_error"] = first_error
        return result

    async def _post_json(self, url: str, headers: dict, body: dict) -> tuple[Any, str | None]:
        try:
            async with httpx.AsyncClient(timeout=self._config.timeout_s) as client:
                return await client.post(url, headers=headers, json=body), None
        except Exception as exc:
            logger.exception("MAI-Transcribe request failed")
            return None, str(exc)

    # --- Azure Speech -----------------------------------------------------

    async def _azure(self, audio: bytes, filename: str, language: str, diarize: bool, terms: list[str]) -> dict:
        definition: dict[str, Any] = {"enhancedMode": {"enabled": True, "model": self._config.azure_model}}
        if terms:
            definition["phraseList"] = {"phrases": terms}
        lang = _iso639_1(language)
        if lang:
            definition["locales"] = [lang]
        minimal = dict(definition)
        if diarize:
            definition["diarization"] = {"enabled": True, "maxSpeakers": self._config.max_speakers}

        url = (
            f"{self._config.azure_endpoint.rstrip('/')}/speechtotext/transcriptions:transcribe"
            f"?api-version={AZURE_API_VERSION}"
        )
        headers = {"Ocp-Apim-Subscription-Key": self._config.azure_key}

        resp, err = await self._post_multipart(url, headers, audio, filename, definition)
        dropped: list[str] = []
        first_error: str | None = None
        if resp is not None and resp.status_code == 400 and diarize:
            first_error = resp.text[:300]
            dropped = ["diarization"]
            resp, err = await self._post_multipart(url, headers, audio, filename, minimal)
        if err:
            return {"success": False, "error": err, "provider": "mai"}
        assert resp is not None
        if resp.status_code != 200:
            return self._http_error(resp)
        try:
            payload = resp.json()
        except ValueError:
            return {"success": False, "error": "response was not JSON", "provider": "mai"}

        text, segments = _normalize_azure(payload)
        result: dict[str, Any] = {
            "success": True,
            "provider": "mai",
            "backend": "azure",
            "model": self._config.azure_model,
            "language": lang,
            "text": text,
            "segments": segments,
            "formatted": _format_transcript_lines(segments) or text,
            "duration_s": round(float(payload.get("durationMilliseconds") or 0) / 1000.0, 3) or None,
        }
        if dropped:
            result["degraded"] = True
            result["dropped_options"] = dropped
            result["first_error"] = first_error
        return result

    async def _post_multipart(
        self, url: str, headers: dict, audio: bytes, filename: str, definition: dict
    ) -> tuple[Any, str | None]:
        try:
            async with httpx.AsyncClient(timeout=self._config.timeout_s) as client:
                resp = await client.post(
                    url,
                    headers=headers,
                    files={"audio": (filename, audio, "application/octet-stream")},
                    data={"definition": json.dumps(definition)},
                )
                return resp, None
        except Exception as exc:
            logger.exception("MAI-Transcribe (Azure) request failed")
            return None, str(exc)

    # --- shared -------------------------------------------------------------

    @staticmethod
    def _http_error(resp: Any) -> dict:
        hint = _STATUS_HINTS.get(resp.status_code, "unexpected response")
        return {"success": False, "error": f"[{resp.status_code}] {hint}: {resp.text[:300]}", "provider": "mai"}
