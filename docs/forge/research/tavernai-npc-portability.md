# TavernAI card to NPC portability preview

TAI is a container format for many entity types, with identity (`uid`, package
`assetId`), embedded files, chats, prompt managers and sharing-oriented pack
metadata. This preview deliberately consumes only a single raw JSON pack and
does not implement PNG extraction or import behavior.

## Version 1 mapping

| TAI card field | NPC draft | Decision |
|---|---|---|
| `name` | `name` | Round-trips as the required native text field. |
| `description` | none | Show as omitted: NPC `notes` is GM advice, not a neutral synonym for imported description. |
| `avatarImage`, `avatarMimeType` | none | Omitted; no asset decoding or creation. |
| `uid`, `assetId`, pack references | none | Ignored; no imported identity or link is trusted. |
| metadata and all other card/pack fields | none | Omitted. |

`voice`, `tell`, `attitude`, `wants`, `leverage`, `if_attacked`, and `notes`
exist in NPC schema v1, but TAI card fields do not provide unambiguous equivalents
for this bounded mapping. A later, owner-reviewed mapping can add fields with
their own explicit version bump. `name` is checked using the production typed
NPC validator. The script accepts TAI major v1, exactly one card and at most
64 KiB of UTF-8 JSON. It makes no network
requests, executes no content, interprets no assets, and writes no database.
Preview output is a draft; campaign retrieval/indexing and owner-authorized save
remain separate future actions.

The upstream TAI v1 spec describes raw JSON and PNG containers, stable resource
UIDs, package-scoped asset IDs, card description/avatar data, and many other
entities: [TavernAI Pack Format](https://github.com/TavernAI/TavernAI/blob/main/TAI-PACK-FORMAT.md).

Run the offline proof from the repository root:

```sh
uv run --frozen python -m scripts.preview_tai_npc scripts/fixtures/tai_npc_synthetic.json
```

The regression tests use synthetic valid, unsupported and oversized fixtures.
The CLI reads at most 64 KiB plus one byte to detect oversized inputs before parsing.
