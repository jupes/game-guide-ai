# Cloud Vision pilot for tabletop maps

The first integration slice sends one generated map to Cloud Vision and produces
unreviewed tag and text candidates. Local replay runs the same response parser
against a simulated result. The command is separate from the app and only the
generated map can be sent. It writes no campaign records and publishes nothing
to players.

## Replay a map search

From the repository root, run the offline replay with the pinned dependencies.

```sh
uv run --frozen python -m scripts.gcp.vision_replay --query 'Ash Gate' --overlay ash-gate-replay.png
```

The JSON gives image dimensions, suggested tags with their scores, expected and
found place names, and pixel rectangles for the search query. The PNG outlines
the result on the synthetic map. The bundled response contains one useful tag
(`Map`) and one deliberately incorrect tag (`Skiing`). They illustrate why a GM
needs to review suggestions. The response and scores are simulated. They provide
no evidence about recognition accuracy, latency, or real-world tag quality.

## Run a single live development request

Use the development project selected for the lab with Vision enabled. The
command takes the quota project explicitly and requires Application Default
Credentials permitted to consume its quota. [Cloud Vision authentication](https://docs.cloud.google.com/vision/docs/authentication)

```sh
uv run --frozen python -m scripts.gcp.vision_replay --live-project YOUR_DEV_PROJECT_ID --overlay ash-gate-live.png
```

The Vision client sends one image with two features and has no request retries.
It reports request elapsed time and two requested feature units on success. Use
the project's usage to record the actual or estimated cost. Omitting
`--live-project` returns to offline replay. The overlay option creates a new
local file. [Cloud Vision pricing](https://cloud.google.com/vision/pricing)

Google returns the full OCR string ahead of individual words. The adapter uses
the word locations, restores omitted zero coordinates and rejects invalid pixel
boxes. Exact word matches may span adjacent words on the same line. Output is a
rectangle in original image pixels for horizontal map labels. The pilot leaves
rotated text and fuzzy place-name matching for evaluation. [Cloud Vision OCR API](https://docs.cloud.google.com/vision/docs/ocr)

## Staging decisions

| Product | Candidate app use | Current bead |
| --- | --- | --- |
| Cloud Vision | Search map labels and review media tags in the GM library | `2mfw.7` and `2mfw.11` |
| Document AI | Extract a reviewed document and preserve source anchors for cited retrieval | `2mfw.2` and `2mfw.9` |
| Vertex AI | Compare embeddings in a separate evaluation index before considering a retrieval change | `2mfw.3` |
| Speech-to-Text | Transcribe permitted GM capture under the Live Session consent and retention rules | `2mfw.5`, `2mfw.10`, and `1ir.4.3` |
| Text-to-Speech | Render a GM-selected excerpt for private playback | `2mfw.4` |

For Vision, record actual results on the clear and faint lab maps and on owned
art. Compare OCR against the labeled names and manual tags. The candidate app
surface is the owner-authorized GM library. The lab decision in `2mfw.8` and
production pilot bead `qjjf` still cover project permissions, per-feature spend
caps, disabling the feature, and whether any service should advance to staging
with campaign data.
