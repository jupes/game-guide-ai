import hashlib
import json
import socket
import wave

import pytest

from scripts.gcp import spoken_rules as spoken
from service.workbench_contracts import RulesCard


def test_fixture_scores_every_intended_question_and_keeps_it_local(monkeypatch, capsys):
    def offline(*args, **kwargs):
        pytest.fail("a local review must never contact a service")

    monkeypatch.setattr(socket, "socket", offline)
    spoken.main([])
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {"lookup", "scripted_scene"}
    scene = report["scripted_scene"]
    assert (scene["correct_cards"], scene["intended_triggers"]) == (2, 6)
    assert [row["case"] for row in scene["missed"]] == ["Q09", "Q19", "Q17", "Q18"]
    assert (scene["false_prompts_on_chatter"], scene["duplicate_cards"], scene["held_low_confidence"]) == (0, 0, 1)
    by_case = {r["case"]: r for r in scene["turns"]}
    assert by_case["Q11"]["interim_candidate"]
    bonus = RulesCard.model_validate(by_case["Q11"]["card"]).rules
    assert "at least half" in bonus.answer and "+2" in bonus.answer
    source = bonus.citations[0].source
    assert (source.book, source.page, source.snippet) == (spoken.BOOK, 96, spoken.PASSAGE)
    clarification = RulesCard.model_validate(by_case["low wall"]["card"]).rules
    assert "attacker" in clarification.answer and "?" in clarification.answer and "+2" not in clarification.answer
    assert by_case["repeat Q11"]["status"] == "repeat suppressed"
    assert not any(r["card"] for r in scene["turns"] if r["case"] in ("scene", "chatter", "low confidence"))


def test_interim_candidates_are_private_and_only_a_matching_final_uses_them():
    calls = []

    def lookup(query):
        calls.append(query)
        return spoken.cover_source()

    session = spoken.Review(lookup)
    turn = session.turn()
    assert turn.interim(" half cover")
    assert turn.interim("what does half cover")
    assert calls == [spoken.BONUS] and not session.shown
    assert turn.final("I'll cover the snacks next time.", 2) == ("no card", None)
    assert turn.final(spoken.WALL, 3)[0] == "card"
    assert calls == [spoken.BONUS, spoken.WALL]
    assert turn.final(spoken.BONUS, 3)[0] == "card" and len(calls) == 2
    assert turn.final("I'll cover the snacks next time.", 3, 0.3) == ("no card", None)
    assert turn.final(spoken.BONUS, 3, 0.3) == ("review confidence", None)


def test_gm_edits_dismisses_and_silences(monkeypatch):
    session = spoken.Review(lambda _: spoken.cover_source())
    commands = iter([f"edit {spoken.WALL}", "", "dismiss", "silence"])
    monkeypatch.setattr("builtins.input", lambda: next(commands))

    def review(text, at, confidence=None):
        return spoken.review_final(session.turn(), text, at, confidence, interactive=True)[0]

    edited = review("what did the wall add", 1, 0.32)
    assert edited["text"] == spoken.WALL and edited["card"]["rules"]["answer"] == spoken.CLARIFY
    assert review(spoken.BONUS, 2)["status"] == "dismissed"
    assert session.turn().final(spoken.BONUS, 3) == ("repeat suppressed", None)
    assert review(spoken.WALL, 40)["status"] == "silenced"
    assert not session.turn().interim("half cover")
    assert review(spoken.WALL, 42)["status"] == "silenced"


def test_only_audited_top_hit_with_an_exact_file_page_can_support_a_card():
    hit = {"id": "c19", "page": {"pageStart": 6, "pageEnd": 6}, "text": "# Cover\n\n" + spoken.PASSAGE}
    for unsupported in ({**hit, "id": "c18"}, {**hit, "page": {"pageStart": 6, "pageEnd": 7}},
                        {**hit, "text": "A low wall can grant cover."}):
        rows = [{"question": spoken.BONUS, "hits": [unsupported, hit]}, {"question": spoken.WALL, "hits": [hit]}]
        sources = spoken.recorded_lookup(rows)
        assert list(sources) == [spoken.WALL]
        assert sources[spoken.WALL].page == 96
        assert spoken.Review(sources.get).turn().final(spoken.BONUS, 2) == ("no card", None)


@pytest.mark.parametrize("events", [
    [{"seconds": 0.1, "final": False, "text": "half cover"}],
    [{"seconds": 1, "final": True, "text": "what"}, {"seconds": 2, "final": True, "text": spoken.BONUS}],
    [{"seconds": 0.7, "final": False, "text": "half cover"}, {"seconds": 0.5, "final": True, "text": spoken.BONUS}],
    [{"seconds": 0.7, "final": True, "text": "half cover", "confidence": 1.7}],
])
def test_malformed_single_clip_stream_fails_closed(events):
    with pytest.raises(ValueError):
        spoken.stream_events("\n".join(map(json.dumps, events)).encode())


def test_paced_clip_uses_its_audio_binding_and_times_the_first_automatic_card(tmp_path, monkeypatch):
    audio = tmp_path / "clip.wav"
    with wave.open(str(audio), "wb") as clip:
        clip.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        clip.writeframes(b"\0" * 32000)
    digest = hashlib.sha256(audio.read_bytes()).hexdigest()
    monkeypatch.setattr(spoken, "SYNTHETIC_WAV", digest)
    binding = tmp_path / "input.sha256"
    binding.write_text(digest + "  clip.wav\n")
    events = tmp_path / "events.jsonl"
    events.write_text('{"seconds":0.8,"text":" half cover","final":false}\n'
                      '{"seconds":1.1,"text":"What does half cover add to AC?","final":true}\n')
    monkeypatch.setattr(spoken, "STT_EVENTS", hashlib.sha256(events.read_bytes()).hexdigest())
    now = [100.0]
    monkeypatch.setattr(spoken.time, "perf_counter", lambda: now[0])
    monkeypatch.setattr(spoken.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    session = spoken.Review(lambda _: spoken.cover_source())
    report = spoken.recorded_clip(audio, events, session, interactive=False)
    assert report["first_candidate_arrival_s"] == 0.8 and report["result"]["status"] == "card"
    assert report["end_of_clip_to_card_ready_ms"] == 100 and report["end_of_speech_to_card_ms"] is None
    events.write_text('{"seconds":1.1,"text":"unrelated stream","final":true}')
    with pytest.raises(ValueError, match="original workbook STT events"):
        spoken.recorded_clip(audio, events, session, interactive=False)
    binding.write_text("00  clip.wav\n")
    with pytest.raises(ValueError, match="STT run"):
        spoken.recorded_clip(audio, events, session, interactive=False)
    binding.write_text(digest + "  clip.wav\n")
    audio.write_bytes(b"different WAV")
    with pytest.raises(ValueError, match="synthetic turn-2"):
        spoken.recorded_clip(audio, events, session, interactive=False)


def test_original_workbook_evidence_cannot_be_substituted(tmp_path, capsys):
    events = tmp_path / "events.jsonl"
    events.write_text('{"seconds":1.1,"text":"half cover","final":true}')
    ranking = tmp_path / "ranking.json"
    ranking.write_text('{"queries":[]}')
    with pytest.raises(SystemExit):
        spoken.main(["--ranking", str(ranking), "--events", str(events), "--wav", "unused.wav"])
    output = capsys.readouterr()
    assert "original workbook Vertex ranking" in output.err and not output.out


@pytest.mark.parametrize("mute", [True, False])
def test_recorded_review_mute_spans_command_but_scene_has_its_own_repeat_clock(tmp_path, monkeypatch, capsys, mute):
    ranking = tmp_path / "ranking.json"
    hit = {"id": "c19", "page": {"pageStart": 6, "pageEnd": 6}, "text": spoken.PASSAGE}
    ranking.write_text(json.dumps({"queries": [{"question": spoken.BONUS, "hits": [hit]}]}))
    monkeypatch.setattr(spoken, "VERTEX_RANKING", hashlib.sha256(ranking.read_bytes()).hexdigest())

    def recorded(wav_path, events_path, session, *, interactive):
        return spoken.review_final(session.turn(), spoken.BONUS, 2.8, None, interactive=interactive)[0]

    monkeypatch.setattr(spoken, "recorded_clip", recorded)
    commands = iter(["silence"] if mute else [""] * 15)
    monkeypatch.setattr("builtins.input", lambda: next(commands))
    spoken.main(["--wav", "unused.wav", "--events", "unused.jsonl", "--ranking", str(ranking), "--review"])
    turns = json.loads(capsys.readouterr().out)["scripted_scene"]["turns"]
    if mute:
        assert all(row["status"] == "silenced" and not row["card"] for row in turns)
    else:
        assert next(row for row in turns if row["case"] == "Q11")["card"]
