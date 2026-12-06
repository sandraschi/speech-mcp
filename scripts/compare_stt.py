"""Side-by-side STT comparison: same clips through FunASR, MAI-Transcribe and (optionally) Voxtral.

Usage:
    uv run python scripts/compare_stt.py                       # bundled en/de/ja test clips
    uv run python scripts/compare_stt.py --providers mai       # cloud only
    uv run python scripts/compare_stt.py --clips D:/audio/a.wav D:/audio/b.mp3 --refs D:/audio/refs.tsv

References: a TSV of ``<filename><TAB><reference text>`` lines (filename only, no
directory). The bundled English clips ship LibriSpeech references (trans.txt).
Clips without a reference still get transcribed; they just show no score.

Metric: WER for space-delimited languages, CER for ja/zh (no word boundaries).
Both are computed after lowercasing and stripping punctuation, so they measure
recognition, not formatting. Scores on 3-5 short clips are a smoke signal, not
a benchmark - bring your own audio for a verdict.

Keys come from the environment / .env: OPENROUTER_API_KEY (or MAI_API_KEY),
MISTRAL_API_KEY. FunASR uses FUNASR_OPENAI_URL if set, else loads in-process.
Writes reports/stt-compare-<timestamp>.md.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

MODELS = ROOT / "models" / "sherpa-onnx"
DEFAULT_CLIPS: list[tuple[Path, str]] = [
    (MODELS / "en" / "test_wavs" / "0.wav", "en"),
    (MODELS / "en" / "test_wavs" / "1.wav", "en"),
    (MODELS / "en" / "test_wavs" / "8k.wav", "en"),
    (MODELS / "de" / "test_wavs" / "0.wav", "de"),
    (MODELS / "ja" / "test_wavs" / "ja.wav", "ja"),
]
CHAR_LANGS = {"ja", "zh", "yue", "ko"}


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env", override=False)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[^\w\s']", " ", text)


def _edit_distance(ref: list[str], hyp: list[str]) -> int:
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i]
        for j, h in enumerate(hyp, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h)))
        prev = cur
    return prev[-1]


def error_rate(ref: str, hyp: str, lang: str) -> tuple[str, float]:
    """(metric name, rate). CER for CJK, WER otherwise."""
    if lang in CHAR_LANGS:
        r = [c for c in _normalize(ref) if not c.isspace()]
        h = [c for c in _normalize(hyp) if not c.isspace()]
        metric = "CER"
    else:
        r = _normalize(ref).split()
        h = _normalize(hyp).split()
        metric = "WER"
    if not r:
        return metric, 0.0 if not h else 1.0
    return metric, _edit_distance(r, h) / len(r)


def load_refs(paths: list[Path]) -> dict[str, str]:
    """Merge LibriSpeech-style 'name TEXT' and TSV 'name<TAB>text' files.

    Keys are absolute paths of the clip next to the reference file, so en/0.wav
    and de/0.wav never share a reference; ``ref_for`` falls back to the bare
    filename only for --clips that live elsewhere.
    """
    refs: dict[str, str] = {}
    for p in paths:
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            name, _, text = line.partition("\t") if "\t" in line else line.partition(" ")
            if text:
                refs[str((p.parent / name.strip()).resolve())] = text.strip()
                refs.setdefault(name.strip(), text.strip())
    return refs


def ref_for(refs: dict[str, str], clip: Path, allow_bare_name: bool) -> str | None:
    hit = refs.get(str(clip.resolve()))
    if hit is None and allow_bare_name:
        hit = refs.get(clip.name)
    return hit


def build_providers(names: list[str]) -> dict[str, object]:
    providers: dict[str, object] = {}
    if "mai" in names:
        from speech_mcp.providers.mai import MAIConfig, MAIProvider

        key = (os.getenv("MAI_API_KEY") or os.getenv("OPENROUTER_API_KEY") or "").strip()
        backend = os.getenv("MAI_BACKEND", "openrouter").strip().lower() or "openrouter"
        try:
            providers["mai"] = MAIProvider(
                MAIConfig(
                    backend=backend,
                    api_key=key,
                    model=os.getenv("MAI_MODEL", "microsoft/mai-transcribe-2.5"),
                    azure_endpoint=os.getenv("MAI_AZURE_ENDPOINT", ""),
                    azure_key=os.getenv("MAI_AZURE_KEY", ""),
                    diarize=False,  # single-speaker clips; keep the comparison apples to apples
                )
            )
        except ValueError as exc:
            print(f"[skip] mai: {exc}")
    if "funasr" in names:
        try:
            from speech_mcp.providers.funasr import FunASRConfig, FunASRProvider

            url = os.getenv("FUNASR_OPENAI_URL", "").strip() or None
            providers["funasr"] = FunASRProvider(FunASRConfig(openai_base_url=url))
        except Exception as exc:
            print(f"[skip] funasr: {exc}")
    if "mistral" in names:
        try:
            from speech_mcp.providers.mistral import MistralConfig, MistralProvider

            providers["mistral"] = MistralProvider(MistralConfig(api_key=os.getenv("MISTRAL_API_KEY", "").strip()))
        except ValueError as exc:
            print(f"[skip] mistral: {exc}")
    return providers


async def run_one(name: str, provider: object, clip: Path, lang: str) -> dict:
    t0 = time.perf_counter()
    kwargs: dict = {"language": lang}
    if name == "mistral":
        kwargs["diarize"] = False
    try:
        result = await provider.transcribe_file(str(clip), **kwargs)  # type: ignore[attr-defined]
    except Exception as exc:
        result = {"success": False, "error": str(exc)}
    result["latency_s"] = round(time.perf_counter() - t0, 2)
    return result


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--providers", default="funasr,mai", help="comma list: funasr, mai, mistral")
    ap.add_argument("--clips", nargs="*", type=Path, help="audio files (default: bundled en/de/ja clips)")
    ap.add_argument("--lang", default="auto", help="language for --clips (default auto)")
    ap.add_argument("--refs", nargs="*", type=Path, default=[], help="reference TSV file(s)")
    args = ap.parse_args()

    _load_env()
    if args.clips:
        clips = [(p, args.lang) for p in args.clips]
        ref_files = list(args.refs)
    else:
        clips = [(p, lang) for p, lang in DEFAULT_CLIPS if p.is_file()]
        ref_files = [MODELS / "en" / "test_wavs" / "trans.txt", *args.refs]
    refs = load_refs(ref_files)

    providers = build_providers([n.strip() for n in args.providers.split(",") if n.strip()])
    if not providers:
        print("No providers available.")
        return 1

    rows: list[str] = []
    totals: dict[str, list[float]] = {n: [] for n in providers}
    for clip, lang in clips:
        ref = ref_for(refs, clip, allow_bare_name=bool(args.clips))
        for name, provider in providers.items():
            res = await run_one(name, provider, clip, lang)
            if not res.get("success"):
                score = "error"
                hyp = str(res.get("error", ""))[:120]
            else:
                hyp = str(res.get("text", "")).strip()
                if ref:
                    metric, rate = error_rate(ref, hyp, lang)
                    totals[name].append(rate)
                    score = f"{metric} {rate:.1%}"
                else:
                    score = "no ref"
                if res.get("degraded"):
                    score += f" (dropped {','.join(res.get('dropped_options', []))})"
            label = f"{clip.parent.parent.name}/{clip.name}" if not args.clips else clip.name
            rows.append(f"| {label} | {lang} | {name} | {score} | {res['latency_s']}s | {hyp.replace('|', '/')} |")
            print(rows[-1])

    summary = [
        f"| {n} | {sum(v) / len(v):.1%} over {len(v)} scored clip(s) |" if v else f"| {n} | no scored clips |"
        for n, v in totals.items()
    ]
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    out = ROOT / "reports" / f"stt-compare-{stamp}.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text(
        "\n".join(
            [
                f"# STT comparison {stamp}",
                "",
                "| clip | lang | provider | score | latency | hypothesis |",
                "|---|---|---|---|---|---|",
                *rows,
                "",
                "## Mean error rate (scored clips only)",
                "",
                "| provider | mean |",
                "|---|---|",
                *summary,
                "",
                "Few short clips: a smoke signal, not a benchmark.",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    print("\n".join(summary))
    print(f"Report: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
