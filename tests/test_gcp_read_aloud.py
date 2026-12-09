import base64
import json
import os
import stat
import struct
import wave
from io import BytesIO

import httpx
import pytest

from scripts.gcp import read_aloud as tts


def wav(*, rate=24000):
    stream = BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x12\x00" * 240)
    return stream.getvalue()


def test_all_turns_and_cited_sample_prepare_without_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(tts.google.auth, "default", lambda **kw: pytest.fail("accessed credentials offline"))
    for turn in range(1, 13):
        directory = tmp_path / str(turn)
        tts.main(["prepare", "--turn", str(turn), "--out", str(directory)])
        req = json.loads((directory / "request.json").read_bytes())
        manifest = json.loads((directory / "manifest.json").read_bytes())
        assert list(sorted(p.name for p in directory.iterdir())) == ["manifest.json", "request.json"]
        assert manifest["turn"] == turn and manifest["text"] == req["input"]["text"]
        assert manifest["request_seconds"] is None and manifest["status"] == "prepared"
        assert manifest["text_characters"] == len(manifest["text"])
        assert manifest["planned_end_ms"] > manifest["planned_start_ms"] and manifest["citation"] is None
        assert req["voice"]["name"] == "Kore" and req["audioConfig"]["sampleRateHertz"] == 24000
        if os.name == "posix":
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            assert stat.S_IMODE((directory / "request.json").stat().st_mode) == 0o600
    cover = tmp_path / "cover"
    tts.main(["prepare", "--cover", "--out", str(cover), "--voice", "Charon"])
    manifest = json.loads((cover / "manifest.json").read_bytes())
    assert (manifest["voice"], manifest["citation"]["printed_page"], manifest["citation"]["license"]) == (
        "Charon", 96, "CC BY 4.0")
    assert manifest["citation"]["author"] == "Wizards of the Coast LLC" and "+2" in manifest["text"]


@pytest.mark.parametrize("status", [200, 307, 429, 503, "invalid audio"])
def test_live_makes_one_quota_scoped_request_and_preserves_private_evidence(tmp_path, monkeypatch, capsys, status):
    project = "development-test"
    output = tmp_path / "run"
    calls = []
    audio = wav()
    client = httpx.Client

    class Credentials:
        def before_request(self, adapter, method, url, headers):
            assert method == "POST" and url == tts.ENDPOINT
            headers["authorization"] = "Bearer offline-fixture"

    def credentials(*, scopes, quota_project_id):
        assert scopes == [tts.SCOPE] and quota_project_id == project
        return Credentials(), "ignored-ambient-project"

    def handle(request):
        calls.append(str(request.url))
        assert request.headers["x-goog-user-project"] == project
        assert (output / "request.json").read_bytes() == request.content
        manifest = json.loads((output / "manifest.json").read_bytes())
        assert manifest["status"] == "request_started"
        if status == "invalid audio":
            return httpx.Response(200, json={"audioContent": "%%%"})
        if status != 200:
            return httpx.Response(status, headers={"location": "https://example.invalid"}, text="private detail")
        return httpx.Response(200, json={"audioContent": base64.b64encode(audio).decode()})

    monkeypatch.setattr(tts.google.auth, "default", credentials)
    monkeypatch.setattr(tts.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    args = ["live", "--cover", "--out", str(output), "--development-project", project]
    if status == 200:
        tts.main(args)
    else:
        with pytest.raises(SystemExit):
            tts.main(args)
        assert not (output / "audio.wav").exists()
    assert calls == [tts.ENDPOINT]
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["request_seconds"] >= 0 and manifest["actual_cost_usd"] is None
    assert "private detail" not in json.dumps(manifest) + capsys.readouterr().err
    if status == 200:
        assert manifest["audio_seconds"] == 0.01 and manifest["status"] == "complete"
        assert (output / "audio.wav").read_bytes() == audio
    else:
        assert manifest["status"] == "failed"
    # Even a failed run cannot be overwritten or charged again under the same path.
    with pytest.raises(SystemExit):
        tts.main(args)
    assert calls == [tts.ENDPOINT]


@pytest.mark.parametrize("args", [["--turn", "13", "--development-project", "valid-project"],
                                  ["--cover", "--development-project", ""], ["--turn", "1"]])
def test_invalid_live_selection_precedes_output_and_auth(tmp_path, monkeypatch, args):
    monkeypatch.setattr(tts.google.auth, "default", lambda **kw: pytest.fail("accessed credentials"))
    directory = tmp_path / "untouched"
    with pytest.raises(SystemExit):
        tts.main(["live", "--out", str(directory), *args])
    assert not directory.exists()


@pytest.mark.parametrize("response", [
    {"error": {"message": "private"}, "audioContent": "aaaa"}, {"audioContent": "☂"}, {"audioContent": "%%%"},
    {"audioContent": base64.b64encode(wav(rate=16000)).decode()},
    {"audioContent": base64.b64encode(wav()[:-1]).decode()},
])
def test_malformed_or_wrong_format_synthesis_never_becomes_a_clip(response):
    with pytest.raises(tts.ReplayError):
        tts.wav_content(response)


def chunk(kind, payload):
    return struct.pack("<4sI", kind, len(payload)) + payload + b"\0" * (len(payload) % 2)


def riff(*chunks):
    wave_data = b"WAVE" + b"".join(chunks)
    return struct.pack("<4sI", b"RIFF", len(wave_data)) + wave_data


def decode(data):
    return tts.wav_content({"audioContent": base64.b64encode(data).decode()})


PCM = struct.pack("<HHIIHH", 1, 1, 24000, 48000, 2, 16)
FMT = chunk(b"fmt ", PCM)
DATA = chunk(b"data", b"\x01\x00" * 3)


@pytest.mark.parametrize("chunks", [
    [chunk(b"fmt ", PCM[:14] + struct.pack("<H", 9)), DATA],
    [chunk(b"fmt ", PCM[:12] + struct.pack("<HH", 1, 16)), DATA],
    [chunk(b"fmt ", PCM[:8] + struct.pack("<I", 24000) + PCM[12:]), DATA],
    [FMT, FMT, DATA], [FMT, DATA, FMT], [FMT, DATA, DATA], [DATA, FMT], [FMT, chunk(b"data", b"abc")],
    [FMT, DATA, b"JUNK\x08\x00\x00\x00xx"], [FMT, DATA, b"JUNK"],
    [FMT, DATA, b"JUNK\x01\x00\x00\x00x"],
    [FMT, DATA, b"JUNK\x01\x00\x00\x00xy"], [FMT, DATA, chunk(b"LIST", b"INFO" + b"INAM\xa0\0\0\0x")],
])
def test_invalid_pcm_fields_and_riff_chunk_boundaries(chunks):
    with pytest.raises(tts.ReplayError):
        decode(riff(*chunks))


def test_valid_padded_metadata_before_and_after_audio_and_extensible_pcm():
    # GUID on the wire for KSDATAFORMAT_SUBTYPE_PCM.
    guid = bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
    extended = b"\xfe\xff" + PCM[2:] + struct.pack("<HHI", 22, 16, 1) + guid
    metadata = chunk(b"LIST", b"INFO" + chunk(b"INAM", b"Fixture\0"))
    for fmt in (PCM, PCM + b"\0\0", extended):
        data = riff(chunk(b"JUNK", b"a"), chunk(b"fmt ", fmt), DATA, metadata, chunk(b"JUNK", b"odd"))
        assert decode(data) == (data, 3)
    for malformed in (extended[:16], extended[:-1], extended[:18] + b"\x0c\0" + extended[20:],
                      extended[:-1] + b"x"):
        with pytest.raises(tts.ReplayError):
            decode(riff(chunk(b"fmt ", malformed), DATA))
