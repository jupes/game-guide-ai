"""Offline coverage and reference checks for the scripted tabletop corpus."""

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from ingestion.live_session_corpus import CORPUS, SPOKEN_CODES, Button, Scene, Speech, load_corpus, validate_scene


def test_corpus_covers_each_trigger_in_the_right_medium():
    scenes = load_corpus(CORPUS)
    speech = [event for scene in scenes for event in scene.events if isinstance(event, Speech)]
    assert {label.code for event in speech for label in event.labels} == SPOKEN_CODES
    assert any(isinstance(event, Button) for scene in scenes for event in scene.events)
    assert any(event.ambiguous_alias for event in speech)
    assert any(not event.labels and not event.ambiguous_alias for event in speech)
    assert any(
        later.speaker != earlier.speaker and later.start_ms < earlier.end_ms
        for scene in scenes
        for earlier, later in zip(scene.events, scene.events[1:])
        if isinstance(earlier, Speech) and isinstance(later, Speech)
    )


def test_ash_gate_replays_the_original_twelve_lab_turns():
    ash = Scene.model_validate_json((CORPUS / "ash-gate.json").read_bytes())
    seed = [event for event in ash.events if isinstance(event, Speech) and event.lab_case is not None]
    assert len(seed) == 12
    lines = "".join(f"{i}\t{e.speaker}\t{e.text}\t{e.lab_case}\n" for i, e in enumerate(seed, 1))
    # Canonical turn, speaker, text and expected value in the original GCP lab scene.json.
    expected = "05f3b8f21209baa943272a988b3b235aced88deae4442bcf21af1a1aa0bc699e"
    assert hashlib.sha256(lines.encode()).hexdigest() == expected


@pytest.mark.parametrize(("field", "value"), [
    ("quote", "Words outside the recording script"),
    ("entity", "absent-warden"),
    ("fact", "gallery-seam"),  # belongs to a different entity
    ("code", "T24"),          # the button has no speech
])
def test_bad_speech_annotations_fail(field, value):
    scene = Scene.model_validate_json((CORPUS / "lantern-archive.json").read_bytes())
    intro = scene.events[1]
    assert isinstance(intro, Speech)
    setattr(intro.labels[1], field, value)
    with pytest.raises(ValueError):
        validate_scene(scene)


def test_anonymous_button_cannot_acquire_a_speaker_or_transcript():
    button = {"kind": "button", "start_ms": 10, "action": "anonymous_safety_signal", "code": "T24"}
    for field in ("speaker", "text"):
        with pytest.raises(ValidationError):
            Button.model_validate({**button, field: "GM"})


def test_cross_campaign_canaries_stay_out_of_transcripts(tmp_path: Path):
    for path in CORPUS.glob("*.json"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    archive = json.loads((tmp_path / "lantern-archive.json").read_bytes())
    orchard = tmp_path / "mirror-orchard.json"
    data = json.loads(orchard.read_bytes())
    data["events"][0]["text"] += " " + archive["facts"]["gallery-seam"]["canary"]
    orchard.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="canary appears in speech"):
        load_corpus(tmp_path)
