"""The offline TavernAI preview maps an allowlisted field into the typed schema."""

import json
import sys
from pathlib import Path

import pytest

from scripts.preview_tai_npc import MAX_BYTES, main, preview

FIXTURE = Path(__file__).resolve().parents[1] / "scripts" / "fixtures" / "tai_npc_synthetic.json"


def test_fixture_yields_only_native_name() -> None:
    result = preview(FIXTURE.read_bytes())
    assert result["preview_version"] == 1
    assert result["document_type"] == "npc"
    assert result["type_version"] == 1
    assert result["fields"] == {"name": "Mira Quill"}
    assert result["identity_and_sharing"] == "ignored"
    assert result["omitted"] == [
        "description", "avatarImage", "avatarMimeType", "uid", "assetId", "metadata", "other pack content",
    ]
    serialized = json.dumps(result)
    for value in ("DoNotKeep123", "incoming-id", "careful archivist", "ignored-base64", "public"):
        assert value not in serialized


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b'{"format":"tavernai","version":"2.0","cards":[{"name":"Mira"}]}', "major version 1"),
        (b'{"format":null}', "expected a TavernAI JSON pack"),
        (b'{"format":42}', "expected a TavernAI JSON pack"),
        (b'{"format":"tavernai","version":"1.0","cards":[{},{}]}', "exactly one card"),
        (b'{"format":"tavernai","version":"1.0","cards":[{"name":"  "}]}', "cannot be blank"),
        (b'{"format":"tavernai","version":"1.0","cards":[{"name":"\\ud800"}]}', "name is not a valid"),
        (b'\xff', "valid UTF-8 JSON"),
        (b'{"format":', "valid UTF-8 JSON"),
        (b"[" * 10_000 + b"]" * 10_000, "valid UTF-8 JSON"),
    ],
)
def test_rejects_unsupported_or_malformed_cards(raw: bytes, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        preview(raw)


def test_cli_rejects_oversized_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fixture = tmp_path / "oversized.json"
    fixture.write_bytes(b" " * (MAX_BYTES + 1))
    monkeypatch.setattr(sys, "argv", ["preview_tai_npc", str(fixture)])
    assert main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"unsupported input: input exceeds {MAX_BYTES} bytes\n"
