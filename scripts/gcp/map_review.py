"""Build a private GM map review from one original image and its provider responses.

Replay requires a paired request for each response. For the market lab's Vision
run, its summary with source digest, dimensions and word vertices also works.
Provider responses do not attest their source digest. Keep each response with
its corresponding run evidence. Gemini replay accepts the lab's single-image
transcription prompt, whose answer is one printed name per line.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import unicodedata
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any

import google.auth
import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from PIL import Image

from scripts.gcp.vision_replay import ENDPOINT, SCOPE, ReplayError, pixel_box

MIB = 1024 * 1024
MAX_IMAGE = 16 * MIB
MAX_RESPONSE = 24 * MIB
MAX_REVIEW = 2 * MIB
# Vision limits an entire JSON request (including Base64 expansion) to 10 MB.
VISION_REQUEST_LIMIT = 10_000_000
MODEL = "gemini-3.5-flash"
PROMPT = ("Transcribe every visible place name on this illustrated map. Give one name per line, "
          "with no bullets or commentary. Preserve the printed spelling. Use [?] for any unreadable "
          "portion. Do not complete a name from context.")


def read_file(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ReplayError("expected a regular input file")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ReplayError("input exceeds the file size limit")
    return data


def json_object(data: bytes) -> dict:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise ReplayError("expected valid JSON") from None
    if not isinstance(value, dict):
        raise ReplayError("expected a JSON object")
    return value


def image_info(data: bytes) -> tuple[tuple[int, int], str]:
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in {"JPEG", "PNG"} or getattr(image, "n_frames", 1) != 1:
                raise ReplayError("use a single-frame JPEG or PNG")
            width, height = image.size
            if max(width, height) > 8192 or width * height > 25_000_000:
                raise ReplayError("map dimensions exceed the review limit")
            image.load()
            if image.getexif().get(274, 1) != 1:
                raise ReplayError("normalize the image orientation before collecting provider evidence")
            return image.size, Image.MIME[image.format]
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise ReplayError("invalid or oversized map image") from None


def one_object(items: object, error: str) -> dict:
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise ReplayError(error)
    return items[0]


def label(value: object) -> str:
    if not isinstance(value, str):
        raise ReplayError("invalid label in a provider response")
    value = value.strip()
    if not value or len(value) > 256 or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value):
        raise ReplayError("empty, nonprintable or oversized label in a provider response")
    return value


def vision_words(payload: dict, size: tuple[int, int], summary: dict | None = None) -> list[dict]:
    result = one_object(payload.get("responses"), "expected exactly one Vision image response")
    if "error" in payload or "error" in result:
        raise ReplayError("Vision image annotation failed")
    annotations = result.get("textAnnotations", [])
    if not isinstance(annotations, list) or len(annotations) > 10_001:
        raise ReplayError("invalid or oversized Vision annotation list")
    if annotations and (not isinstance(annotations[0], dict) or not isinstance(annotations[0].get("description"), str)):
        raise ReplayError("expected a Vision page transcript before its words")
    words = []
    # Entry zero contains the full-page transcript. Only individual words have review boxes.
    recorded = summary.get("words") if summary is not None else None
    if summary is not None and (not isinstance(recorded, list) or len(recorded) != max(0, len(annotations) - 1)):
        raise ReplayError("Vision response differs from the recorded summary")
    for index, annotation in enumerate(annotations[1:]):
        box = pixel_box(annotation, size) if isinstance(annotation, dict) else None
        if box is None:
            raise ReplayError("Vision word has invalid original-image geometry")
        text = label(annotation.get("description"))
        if recorded is not None:
            vertices = [[v.get("x", 0), v.get("y", 0)] for v in annotation["boundingPoly"]["vertices"]]
            if recorded[index] != {"text": annotation["description"], "vertices": vertices}:
                raise ReplayError("Vision response differs from the recorded summary")
        words.append({"text": text, "box": [box.left, box.top, box.right, box.bottom]})
    return words


def gemini_names(payload: dict) -> list[str]:
    candidate = one_object(payload.get("candidates"), "expected exactly one Gemini candidate")
    if "error" in payload or candidate.get("finishReason") != "STOP":
        raise ReplayError("Gemini did not finish the transcription")
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        raise ReplayError("expected Gemini transcription parts")
    visible = []
    for part in parts:
        if not isinstance(part, dict):
            raise ReplayError("invalid Gemini transcription part")
        if "thought" in part and not isinstance(part["thought"], bool):
            raise ReplayError("invalid Gemini thought marker")
        if part.get("thought") is True:
            continue
        if not isinstance(part.get("text"), str):
            raise ReplayError("expected visible Gemini transcription text")
        visible.append(part["text"])
    lines = []
    for line in StringIO("".join(visible), newline=None):
        if line.strip():
            lines.append(label(line))
            if len(lines) > 1000:
                raise ReplayError("too many Gemini names")
    if not lines:
        raise ReplayError("no visible Gemini transcription")
    return lines


def check_request_image(encoded: object, original: bytes) -> None:
    try:
        matches = isinstance(encoded, str) and base64.b64decode(encoded, validate=True) == original
    except ValueError:
        matches = False
    if not matches:
        raise ReplayError("saved request does not contain the original map bytes")


def replay(args: argparse.Namespace, data: bytes, size: tuple[int, int], mime: str, digest: str) -> tuple[list, list]:
    summary = None
    if args.vision_summary:
        summary = json_object(read_file(args.vision_summary, MAX_RESPONSE))
        if summary.get("sha256") != digest or summary.get("pixels") != list(size):
            raise ReplayError("Vision summary does not identify this original map")
    else:
        request = json_object(read_file(args.vision_request, MAX_RESPONSE))
        item = one_object(request.get("requests"), "expected one image in the saved Vision request")
        image = item.get("image")
        features = item.get("features")
        if not isinstance(features, list) or not any(
            isinstance(f, dict) and f.get("type") == "TEXT_DETECTION" for f in features
        ):
            raise ReplayError("saved Vision request must include text detection")
        if not isinstance(image, dict) or set(image) != {"content"}:
            raise ReplayError("expected one inline image in the saved Vision request")
        check_request_image(image["content"], data)
    request = json_object(read_file(args.gemini_request, MAX_RESPONSE))
    turn = one_object(request.get("contents"), "expected a single Gemini request turn")
    parts = turn.get("parts")
    if (request.keys() - {"contents", "generationConfig"} or turn.get("role", "user") != "user"
            or not isinstance(parts, list) or len(parts) != 2 or {"text": PROMPT} not in parts):
        raise ReplayError("expected the single-image Gemini map transcription request")
    inline_parts = [p["inlineData"] for p in parts if isinstance(p, dict) and set(p) == {"inlineData"}]
    inline = one_object(inline_parts, "expected one inline Gemini image")
    if set(inline) != {"mimeType", "data"} or inline.get("mimeType") != mime:
        raise ReplayError("Gemini request image type differs from the original")
    check_request_image(inline.get("data"), data)
    words = vision_words(json_object(read_file(args.vision_response, MAX_RESPONSE)), size, summary)
    names = gemini_names(json_object(read_file(args.gemini_response, MAX_RESPONSE)))
    return words, names


def post(client: httpx.Client, credentials: Any, project: str, url: str, body: bytes, provider: str) -> dict:
    headers = {"Content-Type": "application/json"}
    try:
        credentials.before_request(Request(), "POST", url, headers)
        headers["x-goog-user-project"] = project
        with client.stream("POST", url, content=body, headers=headers) as response:
            if response.status_code != 200:
                raise ReplayError(f"{provider} returned HTTP {response.status_code}")
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise ReplayError(f"{provider} response exceeded the size limit")
        return json_object(bytes(data))
    except GoogleAuthError:
        raise ReplayError(f"{provider} authentication failed") from None
    except httpx.HTTPError:
        raise ReplayError(f"{provider} request failed; check the run before retrying") from None


def live(project: str, data: bytes, size: tuple[int, int], mime: str) -> tuple[list, list]:
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise ReplayError("provide a valid development quota project ID")
    encoded = base64.b64encode(data).decode("ascii")
    item = {"image": {"content": encoded}, "features": [{"type": "TEXT_DETECTION"}]}
    vision = json.dumps({"requests": [item]}).encode()
    if len(vision) > VISION_REQUEST_LIMIT:
        raise ReplayError("the encoded map exceeds Vision's 10 MB JSON request limit")
    parts = [{"inlineData": {"mimeType": mime, "data": encoded}}, {"text": PROMPT}]
    gemini = json.dumps({
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"candidateCount": 1, "maxOutputTokens": 2048},
    }).encode()
    vertex = (f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/"
              f"publishers/google/models/{MODEL}:generateContent")
    credentials, _ = google.auth.default(scopes=[SCOPE], quota_project_id=project)
    with httpx.Client(timeout=httpx.Timeout(60, connect=5), follow_redirects=False) as client:
        words = vision_words(post(client, credentials, project, ENDPOINT, vision, "Vision"), size)
        try:
            names = gemini_names(post(client, credentials, project, vertex, gemini, "Gemini"))
        except ReplayError as exc:
            raise ReplayError(f"Vision completed. {exc}") from None
    return words, names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    offline = commands.add_parser("replay", help="read paired original evidence without network access")
    online = commands.add_parser("live", help="send one local map to Vision and Gemini in a billed development project")
    for command in (offline, online):
        command.add_argument("--image", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True, help="new private review JSON path")
    offline.add_argument("--vision-response", type=Path, required=True)
    evidence = offline.add_mutually_exclusive_group(required=True)
    evidence.add_argument("--vision-summary", type=Path, help="market lab summary with sha256, pixels and words")
    evidence.add_argument("--vision-request", type=Path, help="paired images.annotate request with original bytes")
    offline.add_argument("--gemini-request", type=Path, required=True)
    offline.add_argument("--gemini-response", type=Path, required=True)
    online.add_argument("--development-project", required=True, help="explicit project billed for both requests (ADC)")
    args = parser.parse_args(argv)
    try:
        data = read_file(args.image, MAX_IMAGE)
        size, mime = image_info(data)
        digest = hashlib.sha256(data).hexdigest()
        # Reserve a private, exclusive destination before any billable request.
        with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as handle:
            try:
                if args.mode == "live":
                    words, names = live(args.development_project, data, size, mime)
                else:
                    words, names = replay(args, data, size, mime, digest)
                review = {"schema_version": 1, "image_sha256": digest, "width": size[0], "height": size[1],
                          "words": words, "suggestions": names}
                document = (json.dumps(review, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
                if len(document) > MAX_REVIEW:
                    raise ReplayError("review JSON exceeds the 2 MiB import limit")
                handle.write(document)
                handle.flush()
            except BaseException:
                handle.close()
                args.output.unlink()
                raise
    except ReplayError as exc:
        parser.exit(1, f"Map review: {exc}.\n")
    except GoogleAuthError:
        parser.exit(1, "Map review: development project authentication failed.\n")
    except OSError:
        parser.exit(1, "Map review: could not read the input files or write a new private output file.\n")
    print(f"Review written: {len(words)} located words and {len(names)} suggested names.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
