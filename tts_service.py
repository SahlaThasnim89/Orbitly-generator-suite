"""Text-to-speech service with provider fallback.

Providers
---------
edge   Microsoft Edge neural voices through the free ``edge-tts`` package (online).
piper  Local Piper ONNX voice, CPU friendly. Requires the ``piper`` binary and a
       voice model, configured with PIPER_BIN / PIPER_MODEL environment vars.
auto   Use piper when it is configured, otherwise edge.

Both providers return raw audio bytes: edge produces MP3, piper produces WAV.
"""

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
from typing import NamedTuple

MAX_CHARS = 5000
DEFAULT_EDGE_VOICE = "en-US-AriaNeural"

# Curated Microsoft neural voices. Any valid edge-tts voice name is accepted too.
EDGE_VOICES = [
    {"id": "en-US-AriaNeural", "label": "English (US) · Aria (female)"},
    {"id": "en-US-GuyNeural", "label": "English (US) · Guy (male)"},
    {"id": "en-GB-SoniaNeural", "label": "English (UK) · Sonia (female)"},
    {"id": "en-IN-NeerjaNeural", "label": "English (India) · Neerja (female)"},
    {"id": "en-IN-PrabhatNeural", "label": "English (India) · Prabhat (male)"},
    {"id": "ml-IN-SobhanaNeural", "label": "Malayalam · Sobhana (female)"},
    {"id": "ml-IN-MidhunNeural", "label": "Malayalam · Midhun (male)"},
    {"id": "hi-IN-SwaraNeural", "label": "Hindi · Swara (female)"},
    {"id": "hi-IN-MadhurNeural", "label": "Hindi · Madhur (male)"},
    {"id": "ta-IN-PallaviNeural", "label": "Tamil · Pallavi (female)"},
    {"id": "ta-IN-ValluvarNeural", "label": "Tamil · Valluvar (male)"},
]

_RATE_RE = re.compile(r"^[+-]\d{1,3}%$")


class TTSError(Exception):
    """Raised when speech cannot be synthesized."""


class TTSResult(NamedTuple):
    data: bytes
    media_type: str
    voice: str
    provider: str


def _piper_bin():
    return os.environ.get("PIPER_BIN") or shutil.which("piper")


def _piper_model():
    path = os.environ.get("PIPER_MODEL")
    return path if path and os.path.exists(path) else None


def piper_available():
    return bool(_piper_bin() and _piper_model())


def available_providers():
    providers = ["edge"]
    if piper_available():
        providers.insert(0, "piper")
    return providers


def voice_catalog():
    return EDGE_VOICES


async def _synthesize_edge(text, voice, rate):
    try:
        import edge_tts
    except ImportError as exc:
        raise TTSError("edge-tts is not installed. Run: pip install edge-tts") from exc

    voice = voice or os.environ.get("EDGE_TTS_VOICE") or DEFAULT_EDGE_VOICE
    kwargs = {}
    if rate:
        kwargs["rate"] = rate

    communicate = edge_tts.Communicate(text, voice, **kwargs)
    audio = bytearray()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            audio.extend(chunk["data"])

    if not audio:
        raise TTSError(
            "edge-tts returned no audio; check the voice name and network access."
        )
    return TTSResult(bytes(audio), "audio/mpeg", voice, "edge")


def _synthesize_piper(text):
    binary = _piper_bin()
    model = _piper_model()
    if not binary or not model:
        raise TTSError(
            "Piper is not configured. Set PIPER_BIN (or put piper on PATH) and "
            "PIPER_MODEL to a voice .onnx file."
        )

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        out_path = tmp.name
    try:
        proc = subprocess.run(
            [binary, "--model", model, "--output_file", out_path],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=120,
        )
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip()[:300]
            raise TTSError(f"piper failed: {detail or proc.returncode}")
        with open(out_path, "rb") as fh:
            data = fh.read()
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass

    if not data:
        raise TTSError("piper returned no audio.")
    return TTSResult(data, "audio/wav", os.path.basename(model), "piper")


async def synthesize(text, voice=None, provider="auto", rate=None):
    text = (text or "").strip()
    if not text:
        raise TTSError("Text is empty.")
    if len(text) > MAX_CHARS:
        raise TTSError(f"Text is too long ({len(text)} chars); max {MAX_CHARS}.")
    if rate and not _RATE_RE.match(rate):
        raise TTSError("Rate must look like +10% or -20%.")

    provider = (provider or "auto").lower()
    if provider not in {"auto", "edge", "piper"}:
        raise TTSError("Provider must be one of: auto, edge, piper.")

    if provider == "auto":
        provider = "piper" if piper_available() else "edge"

    if provider == "piper":
        return await asyncio.to_thread(_synthesize_piper, text)
    return await _synthesize_edge(text, voice, rate)
