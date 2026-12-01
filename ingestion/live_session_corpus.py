"""Validate planned turns and event labels for the synthetic tabletop corpus."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

CORPUS = Path(__file__).with_name("eval_data") / "live_session"
# Live Session Assistant plan §6. T10, T21 and T22 first appear in Phase 5.
SPOKEN_CODES = {f"T{n:02}" for n in (*range(1, 10), *range(11, 21))}
CANARY_PATTERN = r"^cnry[a-z2-7]{16}$"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Entity(Record):
    name: str = Field(min_length=1)
    aliases: list[str]


class Fact(Record):
    entity: str
    field: str
    value: str = Field(min_length=1)
    visibility: Literal["gm_only", "eligible"]
    canary: str | None = Field(default=None, pattern=CANARY_PATTERN)


class Label(Record):
    code: str
    quote: str = Field(min_length=1)
    entity: str | None = None
    fact: str | None = None


class Speech(Record):
    kind: Literal["speech"]
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    speaker: Literal["GM", "Player"]
    text: str = Field(min_length=1)
    labels: list[Label]
    lab_case: str | None = None
    ambiguous_alias: str | None = None


class Button(Record):
    kind: Literal["button"]
    start_ms: int = Field(ge=0)
    action: Literal["anonymous_safety_signal"]
    code: Literal["T24"]


class Scene(Record):
    campaign: str = Field(min_length=1)
    source: Literal["synthetic"]
    entities: dict[str, Entity]
    facts: dict[str, Fact]
    events: list[Annotated[Speech | Button, Field(discriminator="kind")]] = Field(min_length=1)


def validate_scene(scene: Scene) -> set[str]:
    """Check each reference in its own campaign and return the covered codes."""
    codes: set[str] = set()
    private_markers = set()
    for key, fact in scene.facts.items():
        if fact.entity not in scene.entities:
            raise ValueError(f"{scene.campaign} fact {key}: unknown entity")
        if fact.visibility == "gm_only":
            if not fact.canary or fact.canary not in fact.value:
                raise ValueError(f"{scene.campaign} fact {key}: missing private canary")
            private_markers.add(fact.canary)
        elif fact.canary is not None:
            raise ValueError(f"{scene.campaign} fact {key}: eligible fact has a private canary")
    if not private_markers:
        raise ValueError(f"{scene.campaign}: missing GM-only fact")

    previous_start = -1
    last_end: dict[str, int] = {}
    for index, event in enumerate(scene.events, 1):
        location = f"{scene.campaign} event {index}"
        if event.start_ms < previous_start:
            raise ValueError(f"{location}: events must be in start-time order")
        previous_start = event.start_ms
        if isinstance(event, Button):
            codes.add(event.code)
            continue
        if event.end_ms <= event.start_ms or event.start_ms < last_end.get(event.speaker, 0):
            raise ValueError(f"{location}: invalid interval for this speaker")
        last_end[event.speaker] = event.end_ms
        if event.ambiguous_alias is not None:
            alias = event.ambiguous_alias
            matches = {key for key, entity in scene.entities.items() if alias in (entity.name, *entity.aliases)}
            if alias not in event.text or len(matches) < 2 or any(label.entity in matches for label in event.labels):
                raise ValueError(f"{location}: ambiguous alias needs multiple candidates and no resolved match")
        for label in event.labels:
            if label.code not in SPOKEN_CODES or label.quote not in event.text:
                raise ValueError(f"{location}: label must name a spoken trigger and quote this turn")
            if label.entity is not None and label.entity not in scene.entities:
                raise ValueError(f"{location}: unknown entity reference")
            evidence = scene.facts.get(label.fact) if label.fact is not None else None
            if label.fact is not None and (evidence is None or evidence.entity != label.entity):
                raise ValueError(f"{location}: fact must belong to the labeled entity")
            if label.code in {"T01", "T02", "T05", "T08", "T11"} and label.entity is None:
                raise ValueError(f"{location}: missing entity reference")
            if label.code in {"T12", "T13"} and evidence is None:
                raise ValueError(f"{location}: missing supporting campaign fact")
            if label.code == "T03":
                if evidence is None or evidence.field != "portrait" or evidence.visibility != "eligible":
                    raise ValueError(f"{location}: portrait trigger needs an eligible portrait reference")
                if not any(other.code in {"T01", "T02"} and other.entity == label.entity for other in event.labels):
                    raise ValueError(f"{location}: portrait trigger needs a mention or introduction of the same NPC")
            if label.code == "T14" and (evidence is None or evidence.visibility != "gm_only"):
                raise ValueError(f"{location}: secret trigger needs a GM-only fact reference")
            codes.add(label.code)
    return codes


def load_corpus(directory: Path) -> list[Scene]:
    scenes = [Scene.model_validate_json(path.read_bytes()) for path in sorted(directory.glob("*.json"))]
    if len(scenes) < 3 or len({scene.campaign for scene in scenes}) != len(scenes):
        raise ValueError("expected at least three distinct synthetic campaigns")
    covered = set().union(*(validate_scene(scene) for scene in scenes))
    missing = sorted((SPOKEN_CODES | {"T24"}) - covered)
    if missing:
        raise ValueError(f"missing trigger coverage: {', '.join(missing)}")

    markers = [fact.canary for scene in scenes for fact in scene.facts.values() if fact.canary]
    if len(markers) != len(set(markers)):
        raise ValueError("private canaries must be distinct across the corpus")
    for scene in scenes:
        spoken = [event.text for event in scene.events if isinstance(event, Speech)]
        public = [fact.value for fact in scene.facts.values() if fact.visibility == "eligible"]
        names = [name for entity in scene.entities.values() for name in (entity.name, *entity.aliases)]
        if any(marker in text for marker in markers for text in (*spoken, *public, *names)):
            raise ValueError(f"{scene.campaign}: a private canary appears in speech, a name or an eligible fact")
    return scenes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=CORPUS)
    try:
        scenes = load_corpus(parser.parse_args().directory)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Invalid tabletop corpus: {exc}\n")
    speech = sum(isinstance(event, Speech) for scene in scenes for event in scene.events)
    buttons = sum(isinstance(event, Button) for scene in scenes for event in scene.events)
    print(f"{len(scenes)} campaigns, {speech} scripted turns, {buttons} button event(s), "
          f"all {len(SPOKEN_CODES)} Phase 1–3 spoken triggers covered")


if __name__ == "__main__":
    main()
