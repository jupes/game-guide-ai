import base64
import hashlib
import json

import pytest

from scripts.gcp import map_ocr_compare as trial


def test_prepare_and_score_use_identical_bytes_and_the_real_map_dimensions(tmp_path, capsys):
    run = tmp_path / "trial"
    trial.main(["prepare", str(run)])
    capsys.readouterr()
    simulated = json.loads((trial.FIXTURES / "simulated-responses.json").read_text())
    for contrast, expected_hash in trial.HASHES.items():
        vision = json.loads((run / f"{contrast}.vision.request.json").read_text())
        gemini = json.loads((run / f"{contrast}.gemini.request.json").read_text())
        parts = gemini["contents"][0]["parts"]
        assert parts[0]["inlineData"]["data"] == vision["requests"][0]["image"]["content"]
        assert hashlib.sha256(base64.b64decode(parts[0]["inlineData"]["data"])).hexdigest() == expected_hash
        assert trial.GOLD_TEXT not in parts[1]["text"]
        assert "ymin,xmin,ymax,xmax" in parts[1]["text"] and "1000" in parts[1]["text"]
        for provider, response in simulated[contrast].items():
            (run / f"{contrast}.{provider}.response.json").write_text(json.dumps(response))
    (run / "clear.gemini.seconds").write_text("2.503")
    trial.main(["score", str(run)])
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "saved_responses"
    vision, gemini, miss, wrong = result["results"]
    assert vision["box_ltrb_px"] == [74, 49, 200, 71]
    assert vision["text_match"] and vision["matched_label_iou"] == 1.0
    assert gemini["image_size_px"] == [600, 320]
    assert gemini["box_ltrb_px"] == pytest.approx([73.8, 48.96, 199.8, 71.04])
    assert gemini["text_match"] and 0.99 < gemini["matched_label_iou"] < 1.0
    assert gemini["elapsed_seconds"] == 2.503 and vision["elapsed_seconds"] is None
    assert all(row["cost_usd"] is None for row in result["results"])
    assert not miss["text_match"] and miss["box_ltrb_px"] is None
    assert wrong["text"] == "Ash Gale" and wrong["matched_label_iou"] is None
    assert wrong["box_ltrb_px"] is not None
    trial.main(["demo"])
    assert json.loads(capsys.readouterr().out)["mode"] == "simulated"

    (run / "clear.vision.request.json").write_bytes((run / "faint.vision.request.json").read_bytes())
    with pytest.raises(ValueError, match="saved request differs"):
        trial.run("score", run)


def test_vision_missing_geometry_is_separate_from_text_match():
    result = {"textAnnotations": [{"description": "AshGate"}, {"description": "Ash"}, {"description": "Gate"}]}
    assert trial._vision({"responses": [result]}, (600, 320)) == ("AshGate", None)
    with pytest.raises(ValueError, match="annotation failed"):
        trial._vision({"responses": [{**result, "error": {"code": 3}}]}, (600, 320))


def test_vision_respects_the_original_map_boundary():
    word = {"description": "word", "boundingPoly": {"vertices": [{}, {"x": 610}, {"x": 610, "y": 10}, {"y": 10}]}}
    with pytest.raises(ValueError, match="polygon"):
        trial._vision({"responses": [{"textAnnotations": [{"description": "word"}, word]}]}, (600, 320))


@pytest.mark.parametrize("points", [
    [(0, 0), (10, 5), (20, 10), (30, 15)],
    [(0, 0), (10, 0), (10, 5), (10, 5)],
])
def test_collapsed_word_polygon_cannot_score_a_localization_hit(points):
    word = {"description": "word", "boundingPoly": {"vertices": [{"x": x, "y": y} for x, y in points]}}
    with pytest.raises(ValueError, match="polygon"):
        trial._vision({"responses": [{"textAnnotations": [{"description": "word"}, word]}]}, (600, 320))


@pytest.mark.parametrize("payload", [
    {"candidates": []},
    {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "{}"}]}}]},
    {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "unstructured reply"}]}}]},
])
def test_unusable_gemini_response_is_an_error(payload):
    with pytest.raises(ValueError):
        trial._gemini(payload, (600, 320))


@pytest.mark.parametrize("box", [[0, 0, 1001, 500], [20, 20, 15, 40], [1, 2, 3], [True, 10, 100, 200]])
def test_gemini_refuses_out_of_range_or_malformed_boxes(box):
    payload = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": json.dumps({"text": "a place", "box_2d": box})},
    ]}}]}
    with pytest.raises(ValueError):
        trial._gemini(payload, (600, 320))
