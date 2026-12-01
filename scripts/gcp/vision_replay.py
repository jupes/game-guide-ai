"""Replay Cloud Vision labels and OCR against one synthetic tabletop map."""

from __future__ import annotations

import argparse
import base64
import json
import re
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import Path
from time import perf_counter
from typing import Any

import google.auth
import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from PIL import Image, ImageDraw, ImageFont

ENDPOINT = "https://vision.googleapis.com/v1/images:annotate"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
SIZE = (640, 400)
LANDMARKS = {"Ash Gate": (24, 25), "North Watch": (324, 78), "Old Well": (160, 258)}
FIXTURE = Path(__file__).with_name("fixtures") / "vision-map-response.json"
FEATURES = ({"type": "LABEL_DETECTION", "maxResults": 10}, {"type": "TEXT_DETECTION"})


class ReplayError(ValueError):
    """A CLI-safe failure that omits credential and provider response details."""


@dataclass(frozen=True)
class Box:
    left: int
    top: int
    right: int
    bottom: int


def synthetic_map() -> Image.Image:
    image = Image.new("RGB", SIZE, "#f7eed9")
    drawing = ImageDraw.Draw(image)
    drawing.polygon([(452, 0), (540, 0), (400, 400), (334, 400)], fill="#a9c8ce")
    drawing.line([(64, 101), (111, 205), (217, 222), (344, 139)], fill="#b28b62", width=10)
    drawing.rectangle((30, 66, 138, 99), outline="#695345", width=4)
    drawing.rectangle((325, 123, 379, 162), outline="#695345", width=4)
    drawing.ellipse((190, 295, 232, 337), outline="#695345", width=4)
    font = ImageFont.load_default(size=28)
    for label, point in LANDMARKS.items():
        drawing.text(point, label, fill="#2d251d", font=font)
    return image


def annotate(client: httpx.Client, image: Image.Image, headers: dict[str, str]) -> dict[str, Any]:
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    request = {"requests": [{
        "image": {"content": base64.b64encode(buffer.getvalue()).decode("ascii")},
        "features": FEATURES,
    }]}
    response = client.post(ENDPOINT, headers=headers, json=request)
    if response.status_code != 200:
        raise ReplayError(f"Cloud Vision returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        raise ReplayError("Cloud Vision returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise ReplayError("expected a Cloud Vision response object")
    return payload


def pixel_box(annotation: dict[str, Any], size: tuple[int, int] = SIZE) -> Box | None:
    polygon = annotation.get("boundingPoly")
    vertices = polygon.get("vertices") if isinstance(polygon, dict) else None
    if not isinstance(vertices, list) or len(vertices) != 4:
        return None
    points = []
    for vertex in vertices:
        if not isinstance(vertex, dict):
            return None
        # Protobuf JSON omits a coordinate when its value is zero.
        x, y = vertex.get("x", 0), vertex.get("y", 0)
        if type(x) is not int or type(y) is not int or not (0 <= x <= size[0] and 0 <= y <= size[1]):
            return None
        points.append((x, y))
    # A collapsed polygon can have a large enclosing rectangle. Require four
    # distinct corners and nonzero signed area before scoring its bounds.
    edges = zip(points, points[1:] + points[:1], strict=True)
    if len(set(points)) != 4 or sum(x * y2 - x2 * y for (x, y), (x2, y2) in edges) == 0:
        return None
    xs, ys = zip(*points, strict=True)
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    return Box(left, top, right, bottom) if left < right and top < bottom else None


def locate(words: list[tuple[str, Box] | None], query: str) -> list[Box]:
    terms = query.casefold().split()
    if not terms:
        return []
    hits = []
    for start in range(len(words) - len(terms) + 1):
        bounds: list[Box] = []
        for term, word in zip(terms, words[start:start + len(terms)], strict=True):
            if word is None or word[0].casefold() != term:
                break
            box = word[1]
            if bounds and (
                box.left <= bounds[-1].left
                or max(box.top, bounds[-1].top) >= min(box.bottom, bounds[-1].bottom)
            ):
                break
            bounds.append(box)
        if len(bounds) == len(terms):
            hits.append(Box(
                min(box.left for box in bounds), min(box.top for box in bounds),
                max(box.right for box in bounds), max(box.bottom for box in bounds),
            ))
    return hits


def report(payload: object, query: str) -> dict[str, Any]:
    responses = payload.get("responses") if isinstance(payload, dict) else None
    if not isinstance(responses, list) or len(responses) != 1 or not isinstance(responses[0], dict):
        raise ReplayError("expected exactly one Cloud Vision image response")
    response = responses[0]
    if response.get("error"):
        raise ReplayError("Cloud Vision did not complete the image annotation")
    tags = []
    annotations = response.get("labelAnnotations", [])
    text = response.get("textAnnotations", [])
    if not isinstance(annotations, list) or not isinstance(text, list):
        raise ReplayError("expected Cloud Vision annotation lists")
    for annotation in annotations[:10]:
        if not isinstance(annotation, dict):
            continue
        name, score = annotation.get("description"), annotation.get("score")
        if (
            isinstance(name, str) and name.strip()
            and isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= 1
        ):
            tags.append({"label": name, "score": score})
    # The first entry is the full text, which would otherwise count as a word.
    words: list[tuple[str, Box] | None] = []
    for annotation in text[1:257]:
        word = annotation.get("description") if isinstance(annotation, dict) else None
        if isinstance(word, str) and word.strip() and (box := pixel_box(annotation)) is not None:
            words.append((word.strip(), box))
        else:
            words.append(None)
    return {
        "fixture": "synthetic-tabletop-map",
        "width_px": SIZE[0],
        "height_px": SIZE[1],
        "review_status": "unreviewed",
        "tag_candidates": tags,
        "reference_tags": ["Map"],
        "labels_found": [name for name in LANDMARKS if locate(words, name)],
        "labels_expected": list(LANDMARKS),
        "query": query,
        "match_boxes_px": [asdict(box) for box in locate(words, query)],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", default="Ash Gate", help="Search the detected words locally")
    parser.add_argument("--live-project", help="Run a billable request on this development quota project using ADC")
    parser.add_argument("--overlay", type=Path, help="Write a new PNG showing the matches")
    args = parser.parse_args()
    if args.live_project and re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", args.live_project) is None:
        parser.error("--live-project must be a Google Cloud project ID")

    try:
        image = synthetic_map()
        if args.live_project:
            credentials, _ = google.auth.default(scopes=[SCOPE], quota_project_id=args.live_project)
            headers: dict[str, str] = {"x-goog-user-project": args.live_project}
            credentials.before_request(Request(), "POST", ENDPOINT, headers)
            with httpx.Client(timeout=httpx.Timeout(20, connect=5)) as client:
                started = perf_counter()
                payload = annotate(client, image, headers)
                latency = round(perf_counter() - started, 3)
            result = report(payload, args.query)
            result.update(mode="live", elapsed_seconds=latency, requested_feature_units=len(FEATURES))
        else:
            result = report(json.loads(FIXTURE.read_text(encoding="utf-8")), args.query)
            result.update(mode="simulated", requested_feature_units=0)
        if args.overlay is not None:
            drawing = ImageDraw.Draw(image)
            for box in result["match_boxes_px"]:
                drawing.rectangle(
                    (box["left"], box["top"], box["right"], box["bottom"]), outline="#b63b28", width=3,
                )
            with args.overlay.open("xb") as output:
                image.save(output, format="PNG")
    except GoogleAuthError:
        parser.exit(1, "Cloud Vision authentication failed for the selected project.\n")
    except httpx.HTTPError:
        parser.exit(1, "Cloud Vision request failed before a usable response.\n")
    except OSError:
        parser.exit(1, "Could not read the replay fixture or write a new overlay.\n")
    except json.JSONDecodeError:
        parser.exit(1, "The bundled Vision replay fixture is invalid JSON.\n")
    except ReplayError as exc:
        parser.exit(1, f"Could not create the Vision report. {exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
