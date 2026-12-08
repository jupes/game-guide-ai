"""Render the bundled synthetic campaigns with FFmpeg's offline Flite voices."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import subprocess
import sys
import tempfile
import wave
from array import array
from pathlib import Path

from ingestion.live_session_corpus import CORPUS, Button, Scene, load_corpus

RATE = 16000
VOICES = {"GM": "rms", "Player": "slt"}


def synthesize(text: str, voice: str, scratch: Path) -> array:
    # The fixed filename keeps dialogue punctuation out of FFmpeg filter syntax.
    (scratch / "line.txt").write_text(text, encoding="utf-8")
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"flite=textfile=line.txt:voice={voice}",
        "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1",
    ]
    result = subprocess.run(command, cwd=scratch, capture_output=True, check=True)
    samples = array("h")
    samples.frombytes(result.stdout)
    if sys.byteorder != "little":
        samples.byteswap()
    # Exclude the synthesizer's leading and trailing silence from clip annotations.
    first = next((i for i, value in enumerate(samples) if abs(value) >= 64), None)
    if first is None:
        raise ValueError(f"Flite returned no speech for voice {voice}")
    last = next(i for i in range(len(samples) - 1, first - 1, -1) if abs(samples[i]) >= 64)
    return samples[first:last + 1]


def room_mix(clean: array) -> array:
    # The direct signal stays at frame zero. Two early reflections end with the source WAV.
    room = array("h", (sample // 4 for sample in clean))
    for delay_ms, divisor in ((29, 8), (53, 16)):
        delay = delay_ms * RATE // 1000
        for frame in range(delay, len(room)):
            room[frame] += clean[frame - delay] // divisor

    # Two dice rolls, each a cluster of short, decaying broadband impacts.
    rng = random.Random(1947)
    impact_frames = RATE // 50
    for roll in (3, 17):
        for tap, offset_ms in enumerate((0, 49, 86, 143, 208, 282), 1):
            start = roll * RATE + offset_ms * RATE // 1000
            for i in range(min(impact_frames, len(room) - start)):
                noise = rng.randint(-4800, 4800)
                room[start + i] += noise * (impact_frames - i) // (tap * impact_frames)

    # An original six-note triangle-wave figure, played once with short fades.
    beat = RATE * 3 // 8
    fade = RATE // 50
    for note, hz in enumerate((220, 330, 262, 294, 247, 196)):
        start = 6 * RATE + note * beat
        duration = beat * 7 // 8
        for i in range(min(duration, len(room) - start)):
            phase = i * hz % RATE
            triangle = RATE - 4 * abs(phase - RATE // 2)
            envelope = min(i, duration - 1 - i, fade)
            room[start + i] += 600 * triangle * envelope // (RATE * fade)
    return room


def write_wav(path: Path, samples: array) -> str:
    if sys.byteorder != "little":
        samples = samples[:]
        samples.byteswap()
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(samples.tobytes())
    return hashlib.sha256(path.read_bytes()).hexdigest()


def render_scene(scene: Scene, wav_path: Path, scratch: Path, *, room: bool = False) -> dict:
    track = array("h")
    events = []
    prior_speech: list[tuple[int, int]] = []  # planned end in ms, rendered end in frames
    previous_start = 0
    for index, event in enumerate(scene.events, 1):
        row = {"event": index, **event.model_dump(exclude_none=True)}
        # Keep the scripted pause or overlap relative to the prior spoken line.
        prior_plan, prior_end = prior_speech[-1] if prior_speech else (0, 0)
        offset = prior_end + (event.start_ms - prior_plan) * RATE // 1000
        # A shorter synthesized turn may move an overlap earlier. Preserve event
        # order and finish every earlier line the script marks as nonoverlapping.
        completed = (end for plan, end in prior_speech if plan <= event.start_ms)
        start = max(offset, previous_start, max(completed, default=0))
        previous_start = start
        row["start_frame"] = start
        if isinstance(event, Button):
            # Keep the instant addressable even when the last event follows speech.
            if start >= len(track):
                track.extend(array("h", [0]) * (start + 1 - len(track)))
        else:
            voice = VOICES[event.speaker]
            clip = synthesize(event.text, voice, scratch)
            end = start + len(clip)
            prior_speech.append((event.end_ms, end))
            if end > len(track):
                track.extend(array("h", [0]) * (end - len(track)))
            # Two voices at half gain leave enough headroom during overlap.
            for i, value in enumerate(clip, start):
                track[i] += value // 2
            row.update(voice=voice, end_frame=end)
        events.append(row)

    recording = {
        "campaign": scene.campaign,
        "wav": wav_path.name,
        "frames": len(track),
        "sha256": write_wav(wav_path, track),
        "events": events,
    }
    if room:
        variant = wav_path.with_suffix(".room.wav")
        recording["room_variant"] = {"wav": variant.name, "sha256": write_wav(variant, room_mix(track))}
    return recording


def render(parent: Path, *, room: bool = False) -> Path:
    scenes = load_corpus(CORPUS)
    version = subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True, text=True)
    output = Path(tempfile.mkdtemp(prefix="tabletop-audio-", dir=parent))
    try:
        with tempfile.TemporaryDirectory(dir=output) as scratch:
            recordings = [
                render_scene(scene, output / f"{i:02}.wav", Path(scratch), room=room)
                for i, scene in enumerate(scenes, 1)
            ]
        manifest = {
            "source": "synthetic",
            "ffmpeg": version.stdout.splitlines()[0],
            "synthesizer": "flite",
            "sample_rate_hz": RATE,
            "campaigns": recordings,
        }
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(output)
        raise
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parent", type=Path, help="existing directory in which to create a private fixture run")
    parser.add_argument("--room", action="store_true", help="also mix a paired room, dice and music condition")
    args = parser.parse_args()
    try:
        print(render(args.parent, room=args.room))
    except subprocess.CalledProcessError as exc:
        error = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        parser.exit(1, f"FFmpeg failed. Check that Flite and the rms/slt voices are available.\n{error or ''}")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Cannot render tabletop fixtures: {exc}\n")


if __name__ == "__main__":
    main()
