"""Tests for the multi-voice dialogue audio generator (mocked TTS)."""

import io
import json
import os
import struct
import sys
import wave

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agent_store  # noqa: E402
import make_audio  # noqa: E402
import tts_service  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("AUTH_SECRET", "")
    agent_store.init_db()
    import app as app_module

    test_client = TestClient(app_module.app)
    res = test_client.post(
        "/api/auth/register",
        json={
            "name": "Audio Tester",
            "email": "audio@example.com",
            "password": "password123",
            "accept_privacy": True,
        },
    )
    assert res.status_code == 201, res.text
    test_client.headers.update({"Authorization": "Bearer " + res.json()["access_token"]})
    return test_client


def _silent_wav(duration_ms=60, sample_rate=24000):
    frames = int(sample_rate * duration_ms / 1000)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(struct.pack("<h", 0) * frames)
    return buffer.getvalue()


def test_parse_transcript_and_speakers():
    text = (
        "[00:00] Harry: Hello there\n"
        "[00:05] Sahla: Hi Harry\n"
        "not a dialogue line\n"
        "[00:09] Harry: Bye\n"
    )
    lines = make_audio.parse_transcript(text)
    assert [(line.speaker, line.text) for line in lines] == [
        ("Harry", "Hello there"),
        ("Sahla", "Hi Harry"),
        ("Harry", "Bye"),
    ]
    speakers = list(dict.fromkeys(line.speaker for line in lines))
    voices = make_audio.resolve_voice_map(speakers)
    assert voices["Harry"] != voices["Sahla"]
    assert voices["Harry"] == make_audio.DEFAULT_VOICES[0]


def test_resolve_voice_map_rejects_unknown_voice():
    with pytest.raises(make_audio.TranscriptError):
        make_audio.resolve_voice_map(["Harry"], {"Harry": "not-a-voice"})


def test_audio_endpoint_multi_voice(client, monkeypatch):
    calls = []

    async def fake_synthesize(text, voice=None, provider="auto", rate=None):
        calls.append((text, voice))
        return tts_service.TTSResult(_silent_wav(60), "audio/wav", voice or "", "edge")

    monkeypatch.setattr(tts_service, "synthesize", fake_synthesize)

    transcript = (
        "[00:00] Harry: Hello Sahla, good morning.\n"
        "[00:04] Sahla: Hi Harry, how are you?"
    )
    res = client.post(
        "/generate/audio",
        files={"file": ("call.txt", transcript.encode("utf-8"), "text/plain")},
        data={
            "voice_map": json.dumps(
                {"Harry": "en-US-GuyNeural", "Sahla": "ml-IN-SobhanaNeural"}
            )
        },
    )
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "audio/wav"
    assert res.content[:4] == b"RIFF"
    assert res.headers["x-audio-speakers"] == "2"
    assert res.headers["x-audio-lines"] == "2"
    assert "call_audio.wav" in res.headers["content-disposition"]
    # Spoken text is the line body only (speaker name is not read aloud).
    assert ("Hello Sahla, good morning.", "en-US-GuyNeural") in calls
    assert ("Hi Harry, how are you?", "ml-IN-SobhanaNeural") in calls


def test_audio_endpoint_default_voices(client, monkeypatch):
    calls = []

    async def fake_synthesize(text, voice=None, provider="auto", rate=None):
        calls.append(voice)
        return tts_service.TTSResult(_silent_wav(40), "audio/wav", voice or "", "edge")

    monkeypatch.setattr(tts_service, "synthesize", fake_synthesize)

    transcript = "[00:00] Alice: Hi\n[00:01] Bob: Hello"
    res = client.post(
        "/generate/audio",
        files={"file": ("t.txt", transcript.encode("utf-8"), "text/plain")},
    )
    assert res.status_code == 200
    assert calls == ["en-US-AriaNeural", "en-US-GuyNeural"]


def test_finish_audio_falls_back_to_mp3_without_ffmpeg(monkeypatch):
    segments = [
        tts_service.TTSResult(b"MP3-FRAME-A", "audio/mpeg", "v", "edge"),
        tts_service.TTSResult(b"MP3-FRAME-B", "audio/mpeg", "v", "edge"),
    ]

    def fake_stitch(results, gap_ms):
        raise make_audio.TranscriptError(
            "Could not decode synthesized audio (is ffmpeg installed?)"
        )

    monkeypatch.setattr(make_audio, "_stitch", fake_stitch)
    audio, media_type, duration = make_audio._finish_audio(segments)
    assert media_type == "audio/mpeg"
    assert audio == b"MP3-FRAME-AMP3-FRAME-B"
    assert duration is None


def test_finish_audio_no_fallback_for_wav_segments(monkeypatch):
    def fake_stitch(results, gap_ms):
        raise make_audio.TranscriptError("boom")

    monkeypatch.setattr(make_audio, "_stitch", fake_stitch)
    with pytest.raises(make_audio.TranscriptError):
        make_audio._finish_audio([tts_service.TTSResult(b"RIFF", "audio/wav", "v", "piper")])


def test_audio_endpoint_rejects_bad_input(client):
    res = client.post(
        "/generate/audio",
        files={"file": ("t.txt", b"just some text without dialogue format", "text/plain")},
    )
    assert res.status_code == 400
    assert "No transcript lines matched" in res.json()["detail"]

    res = client.post(
        "/generate/audio",
        files={"file": ("t.txt", b"[00:00] A: Hi", "text/plain")},
        data={"voice_map": json.dumps({"A": "bogus-voice"})},
    )
    assert res.status_code == 400
    assert "Invalid voice" in res.json()["detail"]

    res = client.post(
        "/generate/audio",
        files={"file": ("t.txt", b"[00:00] A: Hi", "text/plain")},
        data={"voice_map": "not json"},
    )
    assert res.status_code == 400
