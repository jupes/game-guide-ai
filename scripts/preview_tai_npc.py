"""Offline preview of one tightly bounded TavernAI JSON card as an NPC draft."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from service.workbench_contracts import DocumentTypeId, check_fields

MAX_BYTES = 64 * 1024


def preview(raw: bytes) -> dict[str, object]:
    if len(raw) > MAX_BYTES:
        raise ValueError(f"input exceeds {MAX_BYTES} bytes")
    try:
        root = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("expected valid UTF-8 JSON") from None
    format_name = root.get("format") if isinstance(root, dict) else None
    if not isinstance(format_name, str) or format_name.lower() != "tavernai":
        raise ValueError("expected a TavernAI JSON pack")
    version = root.get("version")
    if not isinstance(version, str) or re.fullmatch(r"1(?:\.\d+)+", version) is None:
        raise ValueError("only TavernAI format major version 1 is supported")
    cards = root.get("cards")
    if not isinstance(cards, list) or len(cards) != 1 or not isinstance(cards[0], dict):
        raise ValueError("exactly one card is required")
    card = cards[0]
    name = card.get("name")
    # The native schema validates the one field in this mapping's allowlist.
    fields = check_fields(DocumentTypeId.NPC, 1, {"name": name}, whole=True)
    return {
        "preview_version": 1,
        "document_type": "npc",
        "type_version": 1,
        "fields": fields,
        "omitted": ["description", "avatarImage", "avatarMimeType", "uid", "assetId", "metadata", "other pack content"],
        "identity_and_sharing": "ignored",
    }


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: python -m scripts.preview_tai_npc CARD.json", file=sys.stderr)
        return 2
    try:
        with Path(sys.argv[1]).open("rb") as source:
            result = preview(source.read(MAX_BYTES + 1))
    except OSError:
        print("could not open or read the card file", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"unsupported input: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
