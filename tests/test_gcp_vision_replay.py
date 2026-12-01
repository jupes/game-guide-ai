"""Cloud Vision's request and candidate contract, verified with synthetic data."""

import base64
import json
import sys
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image

from scripts.gcp import vision_replay as replay


def test_default_replay_highlights_match_without_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    auth = Mock(side_effect=AssertionError("replay cannot resolve credentials"))
    monkeypatch.setattr(replay.google.auth, "default", auth)
    overlay = tmp_path / "ash-gate.png"
    monkeypatch.setattr(sys, "argv", ["vision_replay", "--query", "ASH  Gate", "--overlay", str(overlay)])

    assert replay.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "simulated"
    assert result["requested_feature_units"] == 0
    assert result["labels_found"] == result["labels_expected"] == ["Ash Gate", "North Watch", "Old Well"]
    assert result["match_boxes_px"] == [{"left": 24, "top": 29, "right": 136, "bottom": 54}]
    assert result["tag_candidates"] == [{"label": "Map", "score": 0.98}, {"label": "Skiing", "score": 0.12}]
    assert result["review_status"] == "unreviewed"
    with Image.open(overlay) as image:
        assert image.size == replay.SIZE
        assert image.getpixel((24, 29)) == (182, 59, 40)
    auth.assert_not_called()


def test_live_sends_one_synthetic_image_to_the_vision_api(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    credentials = Mock()
    auth = Mock(return_value=(credentials, "different-discovered-project"))
    monkeypatch.setattr(replay.google.auth, "default", auth)
    monkeypatch.setattr(sys, "argv", ["vision_replay", "--live-project", "example-dev-vision"])
    requests = []

    def endpoint(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "POST"
        assert str(request.url) == replay.ENDPOINT
        assert request.headers["x-goog-user-project"] == "example-dev-vision"
        (image,) = json.loads(request.content)["requests"]
        assert image["features"] == [{"type": "LABEL_DETECTION", "maxResults": 10}, {"type": "TEXT_DETECTION"}]
        assert set(image["image"]) == {"content"}
        with Image.open(BytesIO(base64.b64decode(image["image"]["content"], validate=True))) as uploaded:
            assert uploaded.size == replay.SIZE
            assert uploaded.tobytes() == replay.synthetic_map().tobytes()
        return httpx.Response(200, json={"responses": [{}]})

    client = httpx.Client(transport=httpx.MockTransport(endpoint))
    monkeypatch.setattr(replay.httpx, "Client", Mock(return_value=client))
    assert replay.main() == 0
    auth.assert_called_once_with(scopes=[replay.SCOPE], quota_project_id="example-dev-vision")
    credentials.before_request.assert_called_once()
    assert len(requests) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "live"
    assert result["requested_feature_units"] == 2
    assert result["labels_found"] == result["match_boxes_px"] == []


def test_zero_coordinates_and_adjacent_lines() -> None:
    annotation = {"boundingPoly": {"vertices": [{}, {"x": 45}, {"x": 45, "y": 20}, {"y": 20}]}}
    assert replay.pixel_box(annotation) == replay.Box(0, 0, 45, 20)
    words = [("Ash", replay.Box(0, 0, 45, 20)), ("Gate", replay.Box(50, 30, 100, 45))]
    assert replay.locate(words, "Ash Gate") == []
    assert replay.locate([words[0], None, ("Gate", replay.Box(50, 0, 100, 20))], "Ash Gate") == []


def test_provider_error_is_a_failure_even_with_partial_annotations() -> None:
    with pytest.raises(replay.ReplayError, match=r"^Cloud Vision did not complete the image annotation$"):
        replay.report({"responses": [{
            "error": {"code": 7, "message": "vendor detail"}, "textAnnotations": [{"description": "partial"}],
        }]}, "Ash Gate")


@pytest.mark.parametrize("status", [302, 403, 429, 503])
def test_http_failures_do_not_redirect_or_expose_response_content(status: int) -> None:
    def endpoint(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == replay.ENDPOINT
        return httpx.Response(status, text="vendor detail", headers={"location": "https://elsewhere.invalid"})

    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        with pytest.raises(replay.ReplayError, match=rf"^Cloud Vision returned HTTP {status}$"):
            replay.annotate(client, replay.synthetic_map(), {})
