"""Prepare paired OCR requests and score their saved responses on the Ash Gate controls."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from scripts.gcp.vision_replay import pixel_box

FIXTURES = Path(__file__).with_name("fixtures") / "ash-gate"
HASHES = {
    "clear": "a5e16ddc0974b9b72c1bc02648b5ce322061a8eef5a23f89a7777c3d0a21940a",
    "faint": "c880d01c3b9923fd082b22080969a596b303535d67385364dcb1582fe18fce90",
}
GOLD_TEXT = "Ash Gate"
GOLD_BOX = (74, 49, 200, 71)
PROMPT = (
    'Read the single place name on this map. Return JSON {"text": "...", "box_2d": [ymin,xmin,ymax,xmax]}. '
    "Locate the text itself in whole integers normalized from 0 to 1000 on each original image axis, "
    "with the origin at the upper left. Use null for an unknown box and an empty string for unreadable text."
)


def inputs(contrast: str) -> tuple[tuple[int, int], dict[str, dict]]:
    data = (FIXTURES / f"map-1-{contrast}.png").read_bytes()
    if hashlib.sha256(data).hexdigest() != HASHES[contrast]:
        raise ValueError(f"{contrast}: image differs from the annotated lab fixture")
    with Image.open(BytesIO(data)) as image:
        size = image.size
    encoded = base64.b64encode(data).decode("ascii")
    return size, {
        "vision": {"requests": [{"image": {"content": encoded}, "features": [{"type": "TEXT_DETECTION"}]}]},
        "gemini": {
            "contents": [{"role": "user", "parts": [
                {"inlineData": {"mimeType": "image/png", "data": encoded}}, {"text": PROMPT},
            ]}],
            "generationConfig": {"responseMimeType": "application/json", "candidateCount": 1},
        },
    }


def _normalized(text: str) -> str:
    return "".join(text.casefold().split())


def _vision(payload: dict, size: tuple[int, int]) -> tuple[str, list[int] | None]:
    responses = payload.get("responses")
    if not isinstance(responses, list) or len(responses) != 1 or not isinstance(responses[0], dict):
        raise ValueError("expected one Vision result")
    result = responses[0]
    if "error" in result:
        raise ValueError("Vision image annotation failed")
    annotations = result.get("textAnnotations", [])
    if not isinstance(annotations, list) or any(
        not isinstance(a, dict) or not isinstance(a.get("description"), str) for a in annotations
    ):
        raise ValueError("invalid Vision text annotations")
    if not annotations:
        return "", None
    text = annotations[0]["description"]
    # This control has one place label. Score the full transcript, then locate it
    # only when all its words have geometry in the original image.
    words = annotations[1:]
    bounds = []
    for word in words:
        if "boundingPoly" in word:
            box = pixel_box(word, size)
            if box is None:
                raise ValueError("invalid Vision word polygon")
            bounds.append(box)
    word_text = "".join(w["description"] for w in words)
    if not bounds or len(bounds) != len(words) or _normalized(word_text) != _normalized(text):
        return text, None
    return text, [min(b.left for b in bounds), min(b.top for b in bounds),
                  max(b.right for b in bounds), max(b.bottom for b in bounds)]


def _gemini(payload: dict, size: tuple[int, int]) -> tuple[str, list[float] | None]:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
        raise ValueError("expected one Gemini candidate")
    candidate = candidates[0]
    if candidate.get("finishReason") != "STOP":
        raise ValueError("Gemini candidate did not finish normally")
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list) or any(not isinstance(p, dict) for p in parts):
        raise ValueError("invalid Gemini content parts")
    answer = [p.get("text") for p in parts if not p.get("thought")]
    if not answer or not all(isinstance(t, str) for t in answer):
        raise ValueError("expected Gemini answer text")
    label = json.loads("".join(answer))
    if not isinstance(label, dict) or not isinstance(label.get("text"), str) or "box_2d" not in label:
        raise ValueError("expected Gemini text and box_2d")
    box = label["box_2d"]
    if box is None:
        return label["text"], None
    if not isinstance(box, list) or len(box) != 4 or any(type(v) is not int or not 0 <= v <= 1000 for v in box):
        raise ValueError("expected four normalized integer coordinates")
    top, left, bottom, right = box
    if left >= right or top >= bottom or not label["text"].strip():
        raise ValueError("invalid Gemini box or missing label")
    width, height = size
    return label["text"], [left * width / 1000, top * height / 1000, right * width / 1000, bottom * height / 1000]


def _iou(box: list[float] | list[int]) -> float:
    left, top, right, bottom = box
    x0, y0, x1, y1 = GOLD_BOX
    intersection = max(0, min(right, x1) - max(left, x0)) * max(0, min(bottom, y1) - max(top, y0))
    union = (right - left) * (bottom - top) + (x1 - x0) * (y1 - y0) - intersection
    return round(intersection / union, 6)


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def run(command: str, directory: Path | None) -> list[dict]:
    if command == "prepare" and directory is not None:
        directory.mkdir()
    simulated = _read(FIXTURES / "simulated-responses.json") if command == "demo" else {}
    rows = []
    for contrast in HASHES:
        size, requests = inputs(contrast)
        for provider, request in requests.items():
            prefix = f"{contrast}.{provider}"
            seconds = None
            if directory is not None:
                request_path = directory / f"{prefix}.request.json"
                if command == "prepare":
                    request_path.write_text(json.dumps(request) + "\n", encoding="utf-8")
                    continue
                if _read(request_path) != request:
                    raise ValueError(f"{prefix}: saved request differs from the paired trial")
                payload = _read(directory / f"{prefix}.response.json")
                timing = directory / f"{prefix}.seconds"
                if timing.exists():
                    seconds = float(timing.read_text().strip())
                    if not math.isfinite(seconds) or seconds < 0:
                        raise ValueError(f"{prefix}: invalid elapsed seconds")
            else:
                payload = simulated[contrast][provider]
            if not isinstance(payload, dict) or "error" in payload:
                raise ValueError(f"{prefix}: expected a successful response object")
            try:
                text, box = _vision(payload, size) if provider == "vision" else _gemini(payload, size)
            except ValueError as exc:
                raise ValueError(f"{prefix}: {exc}") from exc
            match = _normalized(text) == _normalized(GOLD_TEXT)
            rows.append({
                "contrast": contrast, "provider": provider, "sha256": HASHES[contrast], "image_size_px": size,
                "text": text, "text_match": match, "box_ltrb_px": box,
                "matched_label_iou": _iou(box) if match and box is not None else None,
                "elapsed_seconds": seconds, "cost_usd": None,
                "vision_ocr_images_in_request": 1 if provider == "vision" else None,
                "model_version": payload.get("modelVersion"), "usage_metadata": payload.get("usageMetadata"),
            })
    return rows


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="score simulated responses")
    for command in ("prepare", "score"):
        commands.add_parser(command).add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    directory = getattr(args, "directory", None)
    try:
        rows = run(args.command, directory)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Map comparison: {exc}\n")
    if args.command == "prepare":
        print(f"Wrote four request bodies to {directory}")
    else:
        print(json.dumps({"mode": "simulated" if args.command == "demo" else "saved_responses",
                          "expected_text": GOLD_TEXT, "expected_box_ltrb_px": GOLD_BOX, "results": rows}, indent=2))


if __name__ == "__main__":
    main()
