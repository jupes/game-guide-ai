"""Timing, overlap and reproducibility checks for the offline speech fixtures."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import wave
from array import array
from pathlib import Path

import pytest

from ingestion import live_session_audio as audio
from ingestion.live_session_corpus import CORPUS, Scene


def test_overlap_contains_both_voices_and_scheduled_gaps_remain_silent(tmp_path, monkeypatch):
    scene = Scene.model_validate_json((CORPUS / "lantern-archive.json").read_bytes())
    monkeypatch.setattr(audio, "synthesize", lambda text, voice, scratch: array("h", [
        2000 if voice == "rms" else 4000,
    ]) * audio.RATE)
    path = tmp_path / "test.wav"
    rows = audio.render_scene(scene, path, tmp_path)["events"]
    player, gm = rows[5:7]
    assert player["end_frame"] - gm["start_frame"] == 6400  # 400 ms of cross-talk
    with wave.open(str(path)) as wav:
        for frame, value in [(rows[0]["end_frame"], 0), (gm["start_frame"] - 1, 2000),
                             (gm["start_frame"], 3000), (player["end_frame"], 1000)]:
            wav.setpos(frame)
            assert int.from_bytes(wav.readframes(1), "little", signed=True) == value


def test_failure_removes_only_the_new_run(tmp_path, monkeypatch):
    monkeypatch.setattr(audio.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "ffmpeg"))

    def fail(*args):
        raise ValueError("fixture failed")

    monkeypatch.setattr(audio, "render_scene", fail)
    earlier = tmp_path / "earlier"
    earlier.mkdir()
    with pytest.raises(ValueError, match="fixture failed"):
        audio.render(tmp_path)
    assert list(tmp_path.iterdir()) == [earlier]


def test_real_flite_render_matches_wav_headers_and_repeats(tmp_path: Path):
    if not shutil.which("ffmpeg"):
        pytest.skip("offline fixture renderer requires FFmpeg")
    filters = subprocess.run(["ffmpeg", "-filters"], capture_output=True, text=True, check=True)
    if " flite " not in filters.stdout:
        pytest.skip("this FFmpeg build lacks Flite")
    output = audio.render(tmp_path)
    manifest = json.loads((output / "manifest.json").read_text())
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o700
    assert len(manifest["campaigns"]) == 3
    for scene in manifest["campaigns"]:
        path = output / scene["wav"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == scene["sha256"]
        with wave.open(str(path)) as wav:
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, manifest["sample_rate_hz"])
            assert wav.getnframes() == scene["frames"]
            for event in scene["events"]:
                assert 0 <= event["start_frame"] < wav.getnframes()
                if event["kind"] == "button":
                    assert {"text", "speaker", "voice", "end_frame"}.isdisjoint(event)
                    continue
                assert event["start_frame"] < event["end_frame"] <= wav.getnframes()
                wav.setpos(event["start_frame"])
                assert int.from_bytes(wav.readframes(1), "little", signed=True) != 0
    repeated = audio.render(tmp_path)
    assert (output / "manifest.json").read_bytes() == (repeated / "manifest.json").read_bytes()
