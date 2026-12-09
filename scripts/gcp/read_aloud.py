"""Prepare one private Ash Gate or cited SRD request, or explicitly synthesize it in a development project."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import struct
import tempfile
import time
from pathlib import Path

import google.auth
import httpx
from google.auth.exceptions import GoogleAuthError

from ingestion.live_session_corpus import CORPUS, Scene, Speech
from scripts.gcp.map_review import SCOPE, ReplayError, post

ENDPOINT = "https://texttospeech.googleapis.com/v1/text:synthesize"
MODEL = "gemini-2.5-flash-tts"
RATE = 24000
# The workbook's reviewed public passage in c19 (file page 6, printed page 96).
COVER = ("A target with half cover has a +2 bonus to AC and Dexterity saving throws. "
         "A target has half cover if an obstacle blocks at least half of its body.")
CITATION = {"book": "System Reference Document 5.1", "section": "Cover", "printed_page": 96,
            "author": "Wizards of the Coast LLC", "source_url": "https://dnd.wizards.com/resources/systems-reference-document",
            "license": "CC BY 4.0", "license_url": "https://creativecommons.org/licenses/by/4.0/"}


def sample(turn: int | None, voice: str) -> tuple[dict, dict]:
    if turn is None:
        text = COVER
        prompt = "Read this rule in a neutral, clear voice."
        origin = {"sample": "srd-cover", "citation": CITATION}
    else:
        scene = Scene.model_validate_json((CORPUS / "ash-gate.json").read_bytes())
        turns = [event for event in scene.events if isinstance(event, Speech)]
        if not 1 <= turn <= len(turns):
            raise ReplayError(f"choose an Ash Gate turn between 1 and {len(turns)}")
        line = turns[turn - 1]
        text = line.text
        prompt = ("Ask this question in a neutral, conversational voice." if text.endswith("?")
                  else "Say this line in a neutral, conversational voice.")
        origin = {"sample": "ash-gate", "turn": turn, "speaker": line.speaker,
                  "planned_start_ms": line.start_ms, "planned_end_ms": line.end_ms, "citation": None}
    body = {"input": {"text": text, "prompt": prompt},
            "voice": {"languageCode": "en-US", "modelName": MODEL, "name": voice},
            "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": RATE}}
    return body, origin


def riff_chunks(data: bytes, pos: int, limit: int):
    """Walk the child chunks of one RIFF container, including each word-alignment pad."""
    while pos < limit:
        if limit - pos < 8:
            raise ReplayError("incomplete RIFF chunk header")
        kind, size = struct.unpack_from("<4sI", data, pos)
        start = pos + 8
        end = start + size
        pos = end + (size & 1)
        if pos > limit or (size & 1 and data[end] != 0):
            raise ReplayError("invalid RIFF chunk size or padding")
        yield kind, start, end


def check_pcm_format(data: bytes, start: int, end: int) -> None:
    size = end - start
    if size < 16:
        raise ReplayError("incomplete WAV format")
    tag, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", data, start)
    if (channels, rate, byte_rate, align, bits) != (1, RATE, RATE * 2, 2, 16):
        raise ReplayError("expected mono 24 kHz 16-bit PCM with two bytes per frame")
    if size != 16 and (size < 18 or 18 + struct.unpack_from("<H", data, start + 16)[0] != size):
        raise ReplayError("invalid WAV format extension size")
    if tag == 1:  # WAVE_FORMAT_PCM
        return
    # WAVE_FORMAT_EXTENSIBLE carries the valid-bit count and actual subtype in its extension.
    pcm_guid = bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
    if (tag != 0xfffe or size < 40 or struct.unpack_from("<H", data, start + 18)[0] != 16
            or data[start + 24:start + 40] != pcm_guid):
        raise ReplayError("expected a PCM WAV format")


def pcm_frames(data: bytes) -> int:
    if (len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE"
            or 8 + struct.unpack_from("<I", data, 4)[0] != len(data)):
        raise ReplayError("expected a complete RIFF WAV file")
    has_format = False
    frames = 0
    containers = [(12, len(data))]
    while containers:
        start, end = containers.pop()
        for kind, first, last in riff_chunks(data, start, end):
            if kind in (b"LIST", b"RIFF"):
                if last - first < 4 or data[first:first + 4] == b"wavl":
                    raise ReplayError("expected metadata or a single contiguous WAV data chunk")
                containers.append((first + 4, last))
            elif start == 12 and kind == b"fmt ":
                if has_format:
                    raise ReplayError("duplicate WAV format")
                check_pcm_format(data, first, last)
                has_format = True
            elif start == 12 and kind == b"data":
                if not has_format or frames or first == last or (last - first) % 2:
                    raise ReplayError("expected a single nonempty WAV data chunk with whole frames after its format")
                frames = (last - first) // 2
    if not frames:
        raise ReplayError("missing WAV audio")
    return frames


def wav_content(response: dict) -> tuple[bytes, int]:
    encoded = response.get("audioContent")
    if "error" in response or not isinstance(encoded, str) or not 0 < len(encoded) <= 6 * 1024 * 1024:
        raise ReplayError("expected a successful synthesis response with bounded audioContent")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ReplayError("invalid base64-encoded PCM WAV") from None
    return data, pcm_frames(data)


def write_private(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def json_bytes(value: dict) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def run(directory: Path, turn: int | None, voice: str, project: str | None) -> None:
    if project is not None and not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise ReplayError("provide a valid development quota project ID")
    request, origin = sample(turn, voice)
    payload = json_bytes(request)
    # Reserve this run's directory before any credentials are accessed or requests sent.
    directory.mkdir(mode=0o700)
    write_private(directory / "request.json", payload)
    manifest = {**origin, "text": request["input"]["text"], "text_characters": len(request["input"]["text"]),
                "prompt_characters": len(request["input"]["prompt"]), "voice": voice, "model": MODEL,
                "request_sha256": hashlib.sha256(payload).hexdigest(), "development_project": project,
                "status": "prepared", "request_seconds": None, "audio_seconds": None, "audio_sha256": None,
                "actual_cost_usd": None, "listening_notes": None}

    def save() -> None:
        write_private(directory / "manifest.json", json_bytes(manifest))

    save()
    if project is None:
        return
    try:
        credentials, _ = google.auth.default(scopes=[SCOPE], quota_project_id=project)
        with httpx.Client(timeout=httpx.Timeout(120, connect=5), follow_redirects=False) as client:
            manifest["status"] = "request_started"
            save()
            start = time.monotonic()
            try:
                response = post(client, credentials, project, ENDPOINT, payload, "Text-to-Speech")
            finally:
                manifest["request_seconds"] = round(time.monotonic() - start, 4)
        data, frames = wav_content(response)
        write_private(directory / "audio.wav", data)
        manifest.update(status="complete", audio_seconds=frames / RATE, audio_sha256=hashlib.sha256(data).hexdigest())
        save()
    except (GoogleAuthError, OSError, ReplayError):
        manifest["status"] = "failed"
        save()
        raise


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("prepare", "live"):
        action = commands.add_parser(mode)
        select = action.add_mutually_exclusive_group(required=True)
        select.add_argument("--turn", type=int, help="one synthetic Ash Gate utterance (1 through 12)")
        select.add_argument("--cover", action="store_true", help="private SRD 5.1 Cover excerpt, printed p. 96")
        action.add_argument("--voice", choices=("Kore", "Charon"), default="Kore")
        action.add_argument("--out", type=Path, required=True, help="a new directory under a private parent")
        if mode == "live":
            action.add_argument("--development-project", required=True, help="bill one request to this project via ADC")
    args = parser.parse_args(argv)
    try:
        run(args.out, args.turn, args.voice, getattr(args, "development_project", None))
    except FileExistsError:
        parser.exit(1, "Output already exists. Choose a new run directory.\n")
    except ReplayError as exc:
        parser.exit(1, f"{exc}. Check the run before retrying.\n")
    except GoogleAuthError:
        parser.exit(1, "Development-project authentication failed. Check the run before retrying.\n")
    except OSError:
        parser.exit(1, "Could not read the fixture or save the private run. Check the directory before retrying.\n")
    print("Private audio and manifest saved." if args.mode == "live" else "Private request and manifest prepared.")


if __name__ == "__main__":
    main()
