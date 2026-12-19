"""Multi-voice dialogue audio generator.

Turns a transcript in ``[MM:SS] Speaker: text`` format into a stitched WAV
using the TTS service (edge-tts neural voices or local Piper), with a
separate voice assigned to each speaker.
"""

import asyncio
import io
import json
import os
import re
import sys
from typing import NamedTuple

import tts_service

HERE = os.path.dirname(os.path.abspath(__file__))

LINE_RE = re.compile(r"^\[(\d{2}:\d{2})\]\s*([^:\n]{1,40}):\s*(.+)$", re.M)

# Default voices assigned to speakers in order of appearance.
DEFAULT_VOICES = [
    "en-US-AriaNeural",
    "en-US-GuyNeural",
    "en-IN-NeerjaNeural",
    "en-IN-PrabhatNeural",
    "en-GB-SoniaNeural",
    "ml-IN-SobhanaNeural",
    "ml-IN-MidhunNeural",
    "hi-IN-SwaraNeural",
]

MAX_LINES = 400
MAX_TOTAL_CHARS = 40000
MAX_SPEAKERS = 8
GAP_MS = 350
CONCURRENCY = 8


class TranscriptError(Exception):
    """Raised for invalid transcripts or unsupported voice requests."""


class TranscriptLine(NamedTuple):
    timestamp: str
    speaker: str
    text: str


def parse_transcript(text):
    if not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for match in LINE_RE.finditer(normalized):
        speaker = match.group(2).strip()
        body = match.group(3).strip()
        if not speaker or not body:
            continue
        lines.append(TranscriptLine(match.group(1), speaker, body[:2000]))
    return lines


def resolve_voice_map(speakers, voice_map=None):
    valid = {voice["id"] for voice in tts_service.voice_catalog()}
    requested = voice_map if isinstance(voice_map, dict) else {}
    resolved = {}
    for index, speaker in enumerate(speakers):
        voice = str(requested.get(speaker) or "").strip()
        if voice:
            if voice not in valid:
                raise TranscriptError(
                    f"Invalid voice '{voice}' for speaker '{speaker}'. "
                    f"Valid options: {', '.join(sorted(valid))}"
                )
            resolved[speaker] = voice
        else:
            resolved[speaker] = DEFAULT_VOICES[index % len(DEFAULT_VOICES)]
    return resolved


def _stitch(results, gap_ms=GAP_MS):
    try:
        from pydub import AudioSegment
    except ImportError as exc:
        raise TranscriptError("pydub is not installed. Run: uv sync") from exc

    combined = AudioSegment.silent(duration=0)
    gap = AudioSegment.silent(duration=gap_ms)
    try:
        for result in results:
            audio_format = "wav" if result.media_type == "audio/wav" else "mp3"
            segment = AudioSegment.from_file(io.BytesIO(result.data), format=audio_format)
            combined = combined.append(segment, crossfade=0)
            combined = combined.append(gap, crossfade=0)
    except Exception as exc:
        raise TranscriptError(
            f"Could not decode synthesized audio (is ffmpeg installed?): {exc}"
        ) from exc

    combined = combined.set_frame_rate(22050).set_channels(1).set_sample_width(2)
    buffer = io.BytesIO()
    combined.export(buffer, format="wav")
    return buffer.getvalue(), len(combined) / 1000.0


def _finish_audio(results, gap_ms=GAP_MS):
    """Stitch segments into a WAV; without ffmpeg, concatenate MP3 segments instead."""
    try:
        wav_bytes, duration_sec = _stitch(results, gap_ms)
        return wav_bytes, "audio/wav", duration_sec
    except TranscriptError:
        if results and all(result.media_type == "audio/mpeg" for result in results):
            return b"".join(result.data for result in results), "audio/mpeg", None
        raise


async def generate_audio_from_transcript(
    text, voice_map=None, provider="auto", gap_ms=GAP_MS
):
    """Synthesize every transcript line with its speaker's voice and stitch a WAV."""
    lines = parse_transcript(text)
    if not lines:
        raise TranscriptError(
            "No transcript lines matched. Use lines like: [00:00] Speaker: text"
        )
    if len(lines) > MAX_LINES:
        raise TranscriptError(
            f"Transcript is too long ({len(lines)} lines); max {MAX_LINES}."
        )
    total_chars = sum(len(line.text) for line in lines)
    if total_chars > MAX_TOTAL_CHARS:
        raise TranscriptError(
            f"Transcript is too long ({total_chars} characters); max {MAX_TOTAL_CHARS}."
        )

    speakers = list(dict.fromkeys(line.speaker for line in lines))
    if len(speakers) > MAX_SPEAKERS:
        raise TranscriptError(
            f"Too many speakers ({len(speakers)}); max {MAX_SPEAKERS}."
        )
    voices = resolve_voice_map(speakers, voice_map)

    semaphore = asyncio.Semaphore(CONCURRENCY)

    async def synthesize_line(index, line):
        async with semaphore:
            try:
                result = await tts_service.synthesize(
                    line.text, voice=voices[line.speaker], provider=provider
                )
            except tts_service.TTSError as exc:
                raise TranscriptError(f"TTS failed on line {index + 1}: {exc}") from exc
            return index, result

    pairs = await asyncio.gather(
        *(synthesize_line(index, line) for index, line in enumerate(lines))
    )
    pairs.sort(key=lambda pair: pair[0])
    audio_bytes, media_type, duration_sec = await asyncio.to_thread(
        _finish_audio, [pair[1] for pair in pairs], gap_ms
    )

    return {
        "audio": audio_bytes,
        "media_type": media_type,
        "speakers": speakers,
        "voices": voices,
        "lines": len(lines),
        "duration_sec": duration_sec,
    }


def main():
    if len(sys.argv) < 2:
        raise SystemExit(
            "usage: python make_audio.py <transcript.md> [voice_map_json]"
        )
    src_arg = sys.argv[1]
    src = src_arg if os.path.isabs(src_arg) else os.path.join(HERE, src_arg)
    voice_map = json.loads(sys.argv[2]) if len(sys.argv) > 2 else None
    with open(src, encoding="utf-8") as fh:
        text = fh.read()

    result = asyncio.run(generate_audio_from_transcript(text, voice_map=voice_map))

    base = os.path.splitext(os.path.basename(src))[0]
    extension = "wav" if result["media_type"] == "audio/wav" else "mp3"
    out = os.path.join(HERE, "assets", f"{base}_audio.{extension}")
    with open(out, "wb") as fh:
        fh.write(result["audio"])

    for speaker, voice in result["voices"].items():
        print(f"  {speaker} -> {voice}")
    duration_text = (
        f"{result['duration_sec'] / 60:.1f} min" if result["duration_sec"] else "duration n/a"
    )
    print(
        f"WROTE {out} — {duration_text}, "
        f"{result['lines']} lines, {len(result['speakers'])} speakers"
    )


if __name__ == "__main__":
    main()
