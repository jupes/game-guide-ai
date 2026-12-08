"""Offline coverage of the original-image review adapter and its bounded live requests."""

import base64
import hashlib
import json
import os
import stat
from io import BytesIO

import httpx
import pytest
from PIL import Image

from scripts.gcp import map_review as review


def original(color="navy", fmt="PNG", orientation=1):
    stream = BytesIO()
    exif = Image.Exif()
    exif[274] = orientation
    Image.new("RGB", (24, 16), color).save(stream, format=fmt, exif=exif)
    return stream.getvalue()


def vision_result():
    return {"responses": [{"textAnnotations": [
        {"description": "Complete page transcript"},
        {"description": "Gate", "boundingPoly": {"vertices": [{}, {"x": 11}, {"x": 10, "y": 5}, {"y": 4}]}},
    ]}]}


def gemini_result():
    return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [
        {"text": "hidden reasoning", "thought": True}, {"text": "Gate\nEast [?]\n"},
    ]}}]}


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def evidence(tmp_path, *, use_summary=True, fmt="PNG"):
    data = original(fmt=fmt)
    encoded = base64.b64encode(data).decode("ascii")
    mime = "image/png" if fmt == "PNG" else "image/jpeg"
    (tmp_path / "map").write_bytes(data)
    summary = {"sha256": hashlib.sha256(data).hexdigest(), "pixels": [24, 16],
               "words": [{"text": "Gate", "vertices": [[0, 0], [11, 0], [10, 5], [0, 4]]}]}
    request = {"requests": [{"image": {"content": encoded}, "features": [{"type": "TEXT_DETECTION"}]}]}
    turn = {"role": "user", "parts": [{"text": review.PROMPT}, {"inlineData": {"mimeType": mime, "data": encoded}}]}
    return [
        "replay", "--image", str(tmp_path / "map"), "--output", str(tmp_path / "review"),
        "--vision-summary" if use_summary else "--vision-request",
        write_json(tmp_path / "vision-input", summary if use_summary else request),
        "--vision-response", write_json(tmp_path / "vision-response", vision_result()),
        "--gemini-request", write_json(tmp_path / "gemini-input", {"contents": [turn]}),
        "--gemini-response", write_json(tmp_path / "gemini-response", gemini_result()),
    ]


@pytest.mark.parametrize(("use_summary", "fmt"), [(True, "JPEG"), (False, "PNG")])
def test_replay_original_bytes_geometry_and_visible_text(tmp_path, monkeypatch, capsys, use_summary, fmt):
    monkeypatch.setattr(review.google.auth, "default", lambda **kw: pytest.fail("replay tried to authenticate"))
    monkeypatch.setattr(review.httpx, "Client", lambda **kw: pytest.fail("replay tried to make a request"))
    args = evidence(tmp_path, use_summary=use_summary, fmt=fmt)
    assert review.main(args) == 0
    destination = tmp_path / "review"
    assert json.loads(destination.read_bytes()) == {
        "schema_version": 1, "image_sha256": hashlib.sha256((tmp_path / "map").read_bytes()).hexdigest(),
        "width": 24, "height": 16, "words": [{"text": "Gate", "box": [0, 0, 11, 5]}],
        "suggestions": ["Gate", "East [?]"],
    }
    if os.name == "posix":
        assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert "Gate" not in capsys.readouterr().out
    before = destination.read_bytes()
    with pytest.raises(SystemExit):
        review.main(args)
    assert destination.read_bytes() == before


@pytest.mark.parametrize(("name", "path", "replacement"), [
    ("vision-input", ["sha256"], "0" * 64),
    ("vision-input", ["words", 0, "text"], "private detail"),
    ("vision-input", ["words", 0, "vertices", 2, 1], 4),
    ("vision-input", ["requests", 0, "image", "content"], base64.b64encode(original("red")).decode("ascii")),
    ("gemini-input", ["contents", 0, "parts", 1, "inlineData", "data"],
     base64.b64encode(original("red")).decode("ascii")),
    ("gemini-input", ["cachedContent"], "an additional input"),
    ("gemini-input", ["contents", 0, "parts", 1], {"fileData": {"fileUri": "gs://private-detail"}}),
    ("gemini-input", ["contents", 0, "parts", 0, "text"], "Invent some place names."),
    ("gemini-response", ["candidates"], gemini_result()["candidates"] * 2),
    ("gemini-response", ["candidates", 0, "finishReason"], "MAX_TOKENS"),
    ("gemini-response", ["candidates", 0, "content", "parts"], [{"text": "private detail", "thought": True}]),
    ("gemini-response", ["candidates", 0, "content", "parts"], [{"text": " "}]),
    ("gemini-response", ["candidates", 0, "content", "parts"], [{"text": "Gate\n" * 1001}]),
    ("gemini-response", ["candidates", 0, "content", "parts"], [{"text": "x" * 257}]),
    ("vision-response", ["responses", 0, "textAnnotations", 1, "boundingPoly", "vertices", 0, "x"], 25),
    ("vision-response", ["responses", 0, "error"], {"message": "private detail"}),
])
def test_broken_pair_or_partial_result_never_writes_review(tmp_path, capsys, name, path, replacement):
    args = evidence(tmp_path, use_summary=path[0] != "requests")
    payload = json.loads((tmp_path / name).read_bytes())
    item = payload
    for key in path[:-1]:
        item = item[key]
    item[path[-1]] = replacement
    write_json(tmp_path / name, payload)
    with pytest.raises(SystemExit) as failure:
        review.main(args)
    assert failure.value.code == 1
    assert not (tmp_path / "review").exists()
    assert "private detail" not in capsys.readouterr().err


def test_exif_orientation_and_review_size_limit(tmp_path, monkeypatch):
    for fmt in ("JPEG", "PNG"):
        with pytest.raises(review.ReplayError, match="orientation"):
            review.image_info(original(fmt=fmt, orientation=3))
    monkeypatch.setattr(review, "MAX_REVIEW", 1)
    with pytest.raises(SystemExit):
        review.main(evidence(tmp_path))
    assert not (tmp_path / "review").exists()


@pytest.mark.parametrize(("failure", "expected_calls"), [
    ("", 2), ("vision_redirect", 1), ("vision_error", 1), ("gemini_quota", 2), ("gemini_partial", 2),
])
def test_live_single_request_per_provider_with_explicit_project(tmp_path, monkeypatch, capsys, failure, expected_calls):
    data = original()
    (tmp_path / "map").write_bytes(data)
    project = "test-map-project"
    urls = []
    client_class = httpx.Client

    class Credentials:
        def before_request(self, transport, method, url, headers):
            assert method == "POST"
            headers["authorization"] = "Bearer fake-private-token"
            headers["x-goog-user-project"] = "default-must-be-overridden"

    def credentials(*, scopes, quota_project_id):
        assert scopes == [review.SCOPE] and quota_project_id == project
        return Credentials(), None

    def handler(request):
        urls.append(str(request.url))
        assert request.method == "POST"
        assert request.headers["x-goog-user-project"] == project
        assert request.headers["authorization"] == "Bearer fake-private-token"
        body = json.loads(request.content)
        if len(urls) == 1:
            assert urls[-1] == "https://vision.googleapis.com/v1/images:annotate"
            item, = body["requests"]
            assert item["features"] == [{"type": "TEXT_DETECTION"}]
            assert base64.b64decode(item["image"]["content"]) == data
            if failure == "vision_redirect":
                return httpx.Response(307, headers={"location": "https://example.invalid/private"})
            if failure == "vision_error":
                return httpx.Response(200, json={"responses": [{"error": {"message": "private detail"}}]})
            return httpx.Response(200, json=vision_result())
        assert urls[-1] == (f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/"
                            "publishers/google/models/gemini-3.5-flash:generateContent")
        assert body["generationConfig"] == {"candidateCount": 1, "maxOutputTokens": 2048}
        turn, = body["contents"]
        image_part, prompt_part = turn["parts"]
        assert image_part["inlineData"]["mimeType"] == "image/png"
        assert base64.b64decode(image_part["inlineData"]["data"]) == data
        assert prompt_part == {"text": review.PROMPT}
        if failure == "gemini_quota":
            return httpx.Response(429, text="private detail")
        result = gemini_result()
        if failure == "gemini_partial":
            result["candidates"][0]["finishReason"] = "SAFETY"
        return httpx.Response(200, json=result)

    monkeypatch.setattr(review.google.auth, "default", credentials)
    monkeypatch.setattr(review.httpx, "Client", lambda **kw: client_class(transport=httpx.MockTransport(handler), **kw))
    args = ["live", "--image", str(tmp_path / "map"), "--output", str(tmp_path / "review"),
            "--development-project", project]
    if failure:
        with pytest.raises(SystemExit):
            review.main(args)
        assert not (tmp_path / "review").exists()
        error = capsys.readouterr().err
        assert "private" not in error and "token" not in error
        if failure.startswith("gemini"):
            assert "Vision completed" in error
    else:
        assert review.main(args) == 0
        assert json.loads((tmp_path / "review").read_bytes())["suggestions"] == ["Gate", "East [?]"]
    assert len(urls) == expected_calls


@pytest.mark.parametrize("problem", ["endpoint_injection", "vision_request_too_large", "output_exists"])
def test_live_validates_before_authenticating(tmp_path, monkeypatch, problem):
    (tmp_path / "map").write_bytes(original())
    project = "test-map-project"
    if problem == "vision_request_too_large":
        monkeypatch.setattr(review, "VISION_REQUEST_LIMIT", 10)
    elif problem == "endpoint_injection":
        project += "/../other"
    else:
        (tmp_path / "review").write_bytes(b"previous")
    monkeypatch.setattr(review.google.auth, "default", lambda **kw: pytest.fail("attempted authentication"))
    with pytest.raises(SystemExit):
        review.main(["live", "--development-project", project, "--image", str(tmp_path / "map"),
                     "--output", str(tmp_path / "review")])
    assert (tmp_path / "review").exists() == (problem == "output_exists")
