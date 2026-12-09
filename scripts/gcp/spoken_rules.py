"""Replay the Ash Gate speech/lookup lab locally into GM-only Workbench rules cards."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ingestion.live_session_corpus import CORPUS
from service.workbench_contracts import CitedSource, RulesCard, RulesCitation, RulesContent

BONUS = "What does half cover add to AC?"
WALL = "I'm crouching behind a low wall. Does that make me harder to hit?"
BOOK = "System Reference Document 5.1"
# Excerpt from the SRD 5.1, printed p. 96, by Wizards of the Coast LLC (CC BY 4.0).
PASSAGE = ("A target with half cover has a +2 bonus to AC and Dexterity saving throws. "
           "A target has half cover if an obstacle blocks at least half of its body.")
CLARIFY = "How much of the target does the wall block from this attacker's side? [1]"
SYNTHETIC_WAV = "5f3350299a116e9c39c36a7b0d3253e8ad6fcd937902942d42a8be6c1161f3b3"
STT_EVENTS = "e0574eb79d911576cccde7e826df45d7d803411641d09b91583c96726fa405d2"
VERTEX_RANKING = "81e5520de418b94575ab3a30dda8900c9f7cbc1d826f1db1331f669e3d38a267"
GOLD_PAGES = {"Q09": 95, "Q11": 96, "Q17": 98, "Q18": 315, "Q19": 315, "low wall": 96}
# Anchors from the workbook's judged questions. Additional topics remain measurable misses.
GOLD_ANSWERS = {"Q09": ("beyond", "long range", "cannot"), "Q11": ("+2", "at least half"),
                "Q17": ("one hit point",), "Q18": ("disengage", "hide", "bonus action"), "Q19": ("120 feet",),
                "low wall": ("how much", "attacker", "?")}


def cover_source() -> CitedSource:
    return CitedSource(book=BOOK, chapter=None, section="Cover", entity=None, page=96, snippet=PASSAGE)


def recorded_bytes(path: Path, fingerprint: str, label: str) -> bytes:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != fingerprint:
        raise ValueError(f"expected the original workbook {label} (SHA-256 mismatch)")
    return data


def recorded_lookup(rows: list[dict]) -> dict[str, CitedSource]:
    """Accept only the audited top hit from each evaluated query. Never promote a lower-ranked hit."""
    sources = {}
    seen = set()
    for row in rows:
        query = row["question"]
        if query not in (BONUS, WALL):
            continue
        if query in seen:
            raise ValueError("recorded ranking has duplicate query rows")
        seen.add(query)
        hits = row["hits"]
        if not isinstance(hits, list):
            raise ValueError("expected ranked hits")
        if hits:
            hit = hits[0]
            if (hit["id"] == "c19" and hit["page"] == {"pageStart": 6, "pageEnd": 6}
                    and PASSAGE in hit["text"]):
                sources[query] = cover_source()
    return sources


def cue(text: str, *, final: bool) -> str | None:
    words = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    if re.search(r"\blow wall\b", words) and (not final or "harder to hit" in words):
        return WALL
    asks_bonus = words.startswith("what ") and re.search(r"\b(armor class|ac|bonus)\b", words)
    if re.search(r"\bhalf cover\b", words) and (not final or asks_bonus or "half cover bonus again" in words):
        return BONUS
    return None


@dataclass
class Review:
    lookup: Callable[[str], CitedSource | None]
    shown: dict[str, float] = field(default_factory=dict)
    silenced: bool = False

    def turn(self) -> Turn:
        return Turn(self)


@dataclass
class Turn:
    session: Review
    candidates: dict[str, CitedSource | None] = field(default_factory=dict)

    def candidate(self, query: str) -> CitedSource | None:
        if query not in self.candidates:
            self.candidates[query] = self.session.lookup(query)
        return self.candidates[query]

    def interim(self, text: str) -> bool:
        query = cue(text, final=False)
        return bool(query and not self.session.silenced and self.candidate(query))

    def final(self, text: str, at: float, confidence: float | None = None) -> tuple[str, RulesCard | None]:
        if self.session.silenced:
            return "silenced", None
        query = cue(text, final=True)
        if not query:
            return "no card", None
        if confidence is not None and confidence < 0.7:
            return "review confidence", None
        if not (source := self.candidate(query)):
            return "no card", None
        if at - self.session.shown.get(query, -math.inf) <= 30:
            return "repeat suppressed", None
        answer = CLARIFY if query == WALL else source.snippet + " [1]"
        content = RulesContent(title="Cover", answer=answer, citations=[RulesCitation(n=1, source=source)])
        return "card", RulesCard(card_kind="rules", rules=content)


def review_final(
    turn: Turn, text: str, at: float, confidence: float | None, *, interactive: bool,
) -> tuple[dict, float | None]:
    """Measure the first automatic proposal before the GM edits the text or dismisses it."""
    first = True
    ready = None
    while True:
        status, card = turn.final(text, at, confidence)
        if first and card:
            ready = time.perf_counter()
        first = False
        if interactive and not turn.session.silenced:
            print(f"\nGM transcript: {text}\n{status}", file=sys.stderr)
            if card:
                source = card.rules.citations[0].source
                print(f"{card.rules.answer}\n[1] {source.book}, p. {source.page}", file=sys.stderr)
            print("Enter to keep/continue, edit TEXT, dismiss, or silence the rest of this replay:", file=sys.stderr)
            command = input().strip()
            if command.startswith("edit ") and command[5:].strip():
                text, confidence = command[5:].strip(), None
                continue
            if command == "silence":
                turn.session.silenced = True
                status, card = "silenced", None
            elif command == "dismiss":
                if card:
                    turn.session.shown[cue(text, final=True)] = at
                status, card = "dismissed", None
            elif command:
                continue
        if card:
            turn.session.shown[cue(text, final=True)] = at
        return {"text": text, "status": status, "card": card.model_dump() if card else None}, ready


def stream_events(data: bytes) -> list[dict]:
    events = [json.loads(line) for line in data.splitlines()]
    previous = 0.0
    for event in events:
        seconds = event["seconds"]
        if (type(seconds) not in (int, float) or not previous <= seconds <= 10
                or type(event["final"]) is not bool or not isinstance(event["text"], str)
                or not event["text"].strip()):
            raise ValueError("invalid synthetic clip event or arrival time")
        confidence = event.get("confidence")
        if confidence is not None and (type(confidence) not in (int, float) or not 0 <= confidence <= 1):
            raise ValueError("expected confidence between 0 and 1")
        previous = seconds
    if not events or not events[-1]["final"] or any(event["final"] for event in events[:-1]):
        raise ValueError("expected exactly one final transcript at the end of this single-turn capture")
    return events


def recorded_clip(wav_path: Path, events_path: Path, session: Review, *, interactive: bool) -> dict:
    binding = (events_path.parent / "input.sha256").read_text(encoding="utf-8").split()
    if not binding or binding[0] != SYNTHETIC_WAV:
        raise ValueError("STT run does not identify the synthetic turn-2.wav")
    with wav_path.open("rb") as audio:
        if hashlib.file_digest(audio, "sha256").hexdigest() != SYNTHETIC_WAV:
            raise ValueError("expected the workbook's synthetic turn-2.wav")
    with wave.open(str(wav_path), "rb") as clip:
        clip_seconds = clip.getnframes() / clip.getframerate()
    events = stream_events(recorded_bytes(events_path, STT_EVENTS, "STT events"))
    turn = session.turn()
    first_candidate = None
    start = time.perf_counter()
    for event in events:
        time.sleep(max(0, start + event["seconds"] - time.perf_counter()))
        if not event["final"] and turn.interim(event["text"]) and first_candidate is None:
            first_candidate = event["seconds"]
    final = events[-1]
    # Measure card readiness before any human review time. The recorded WAV includes trailing silence.
    result, ready = review_final(turn, final["text"], final["seconds"], final.get("confidence"),
                                 interactive=interactive)
    return {"clock": "paced saved STT arrivals and local card construction", "clip_duration_s": clip_seconds,
            "first_candidate_arrival_s": first_candidate, "final_arrival_s": final["seconds"],
            "end_of_clip_to_card_ready_ms": round((ready - start - clip_seconds) * 1000, 2) if ready else None,
            "end_of_speech_to_card_ms": None, "result": result}


def fixture(session: Review, *, interactive: bool) -> dict:
    scene = json.loads((CORPUS / "ash-gate.json").read_text(encoding="utf-8"))
    turns = [(event["lab_case"], event["text"], event["end_ms"] / 1000, None)
             for event in scene["events"] if event["kind"] == "speech"]
    turns.extend([("low wall", WALL, 50.0, None), ("low confidence", BONUS, 55.0, 0.32)])
    results = []
    for case, text, at, confidence in turns:
        turn = session.turn()
        words = text.split()
        # A scripted prefix exercises prefetch even without the optional recorded STT trace.
        candidate = turn.interim(" ".join(words[:(len(words) + 1) // 2]))
        result, _ = review_final(turn, text, at, confidence, interactive=interactive)
        results.append({"case": case, "interim_candidate": candidate, **result})
    return score(results)


def score(results: list[dict]) -> dict:
    correct = 0
    missed = []
    for row in results:
        case = row["case"]
        if case not in GOLD_PAGES:
            continue
        card = row["card"]
        rules = card["rules"] if card else None
        if (rules and rules["citations"][0]["source"]["book"] == BOOK
                and rules["citations"][0]["source"]["page"] == GOLD_PAGES[case]
                and all(anchor in rules["answer"].lower() for anchor in GOLD_ANSWERS[case])
                and (case != "low wall" or "+2" not in rules["answer"])):
            correct += 1
        else:
            missed.append({"case": case, "text": row["text"]})
    return {"correct_cards": correct, "intended_triggers": correct + len(missed), "missed": missed,
            "false_prompts_on_chatter": sum(bool(r["card"]) or r["status"] == "review confidence"
                                            for r in results if r["case"] == "chatter"),
            "duplicate_cards": sum(bool(r["card"]) for r in results if r["case"] == "repeat Q11"),
            "held_low_confidence": sum(r["status"] == "review confidence" for r in results),
            "turns": results}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wav", type=Path, help="original synthetic turn-2.wav")
    parser.add_argument("--events", type=Path, help="matching single-turn STT events.jsonl")
    parser.add_argument("--ranking", type=Path, help="five-candidate Vertex ranking JSON for the workbook")
    parser.add_argument("--review", action="store_true", help="review each final privately in this terminal")
    args = parser.parse_args(argv)
    if any((args.wav, args.events, args.ranking)) and not all((args.wav, args.events, args.ranking)):
        parser.error("supply --wav, --events and --ranking together")
    try:
        report = {}
        if args.wav:
            ranking = recorded_bytes(args.ranking, VERTEX_RANKING, "Vertex ranking")
            sources = recorded_lookup(json.loads(ranking)["queries"])
            session = Review(sources.get)
            report["recorded_synthetic_clip"] = recorded_clip(
                args.wav, args.events, session, interactive=args.review)
            # The scripted clock restarts for a separate score. The GM's mute spans the command.
            session.shown.clear()
        else:
            sources = {q: cover_source() for q in (BONUS, WALL)}
            session = Review(sources.get)
        report["scripted_scene"] = fixture(session, interactive=args.review)
        report["lookup"] = "saved five-candidate ranking" if args.ranking else "audited cover fixture"
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, KeyError, TypeError, EOFError) as exc:
        parser.exit(1, f"Replay could not complete: {exc}\n")


if __name__ == "__main__":
    main()
