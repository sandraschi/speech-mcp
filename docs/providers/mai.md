# Microsoft AI MAI-Transcribe provider

Batch speech-to-text through Microsoft AI's MAI-Transcribe 2.5, a hosted model
with no published weights. It is an opt-in accuracy lane; FunASR stays the local
default for offline and private audio.

- Provider id: `mai`
- Env: `MAI_ENABLED=true` plus `OPENROUTER_API_KEY` (or `MAI_API_KEY`)
- Source: `src/speech_mcp/providers/mai.py`
- Registered in `transcribe_audio_file(provider="mai")` and
  `transcribe_stream_chunk(provider="mai")`
- Tests: `tests/test_mai_provider.py` (wire format, no network)
- Live comparison: `scripts/compare_stt.py`

## What it adds

| Capability | Notes |
|---|---|
| **Keyword biasing** | `bias_terms=[...]` on `transcribe_audio_file`, or `MAI_KEYTERMS`. Defaults to fleet vocabulary (FastMCP, NSSM, Goliath, craft names). OpenRouter caps at 1000 terms; Microsoft advertises up to 10,000 on its own route. |
| **Diarization** | Requested by default (`MAI_DIARIZE`). Diarized words are grouped into the repo's `{speaker, start_s, end_s, text}` segments. |
| **65 languages** | Japanese and German are listed as supported for MAI-Transcribe-2 in the Azure Speech docs. |
| **Speed / price** | Microsoft claims an hour of audio in under 6 s, at $0.10 per audio hour. |

Benchmark claims (FLEURS, WildASR, David AI leaderboard) are Microsoft's own.
Run `scripts/compare_stt.py` on your own audio before trusting them.

## Two backends

### OpenRouter (default)

```
MAI_ENABLED=true
MAI_BACKEND=openrouter
OPENROUTER_API_KEY=...
MAI_MODEL=microsoft/mai-transcribe-2.5
```

`POST https://openrouter.ai/api/v1/audio/transcriptions` with base64 `input_audio`.
`keyterms` and `diarize` return 400 when the routed model does not support them;
the provider then retries once with a minimal body and returns
`degraded: true, dropped_options: [...]`, so a capability gap shows up in the
result instead of as a failure. The account needs purchased credits (402 otherwise).
Not available through OpenRouter's EU in-region routing.

### Azure Speech (Foundry)

```
MAI_ENABLED=true
MAI_BACKEND=azure
MAI_AZURE_ENDPOINT=https://<resource>.cognitiveservices.azure.com
MAI_AZURE_KEY=...
MAI_AZURE_MODEL=MAI-Transcribe-2
```

`POST {endpoint}/speechtotext/transcriptions:transcribe?api-version=2025-10-15`,
multipart `audio` + `definition` JSON (`enhancedMode.model`, `phraseList.phrases`,
`locales`, `diarization`). Set `MAI_AZURE_MODEL` to the 2.5 id once Azure lists it.

## Not covered

- **Streaming.** MAI-Transcribe 2.5 is batch. Vercel's AI Gateway lists a separate
  `microsoft/mai-transcribe-2-streaming` WebSocket model; not wired here. Gemini Live
  stays the realtime path.
- **Confidence scores.** Passed through as `confidence` only when the route returns one.
