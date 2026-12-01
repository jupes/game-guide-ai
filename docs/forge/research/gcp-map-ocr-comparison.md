# Compare Vision and GenerateContent on the Ash Gate maps

Both APIs receive the same PNG for each contrast. The original Game Guide AI
lab supplied the two schematic maps and the reference annotation in
`spikes/gcp-lab/vision/manifest.json`. Both images are 600 × 320 pixels.
The label **Ash Gate** occupies `[74, 49, 200, 71]` in left, top, right,
bottom pixel coordinates. The workbook identifies the maps as original lab
art and specifies no separate license for them.

## Score the simulated responses

From the repository root run the following offline command.

```sh
uv run --frozen python -m scripts.gcp.map_ocr_compare demo
```

The simulated Vision response finds the clear label with an intersection over
union (IoU) of 1.0. Gemini's simulated rounded coordinates give a slightly
smaller IoU. On the faint map one response has no text and the other reads
“Ash Gale”. These fixtures exercise the scoring rules. Provider performance
requires saved replies from an actual trial.

## Prepare and score a development trial

Choose a new run directory. This command writes four JSON request bodies and
makes zero API requests.

```sh
uv run --frozen python -m scripts.gcp.map_ocr_compare prepare ash-gate-trial
```

Each contrast supplies the original PNG bytes to both providers. The table
identifies the service endpoints for the prepared requests. Keep the chosen
project, location, model version and endpoint with the run.

| Request suffix | Endpoint | Output |
| --- | --- | --- |
| `.vision.request.json` | `https://vision.googleapis.com/v1/images:annotate` | One `TEXT_DETECTION` feature for one image. The first annotation holds the complete transcription and subsequent entries hold word polygons. |
| `.gemini.request.json` | `https://aiplatform.googleapis.com/v1/projects/PROJECT/locations/global/publishers/google/models/MODEL:generateContent` for a global model | JSON text and a box. The prompt specifies top, left, bottom, right in integers from 0 to 1000 and gives the model no place name. |

For an authorized development trial, submit each prepared body once with the
lab's normal authenticated REST client. Save each successful HTTP response
without editing it next to its request, using the same prefix, for example
`clear.gemini.response.json`. Record HTTP failures separately. To include
latency, write the elapsed seconds for that HTTP request to
`clear.gemini.seconds`, and likewise for the others. Curl's `time_total`
measures from request start through receipt of the complete response.
[Vision OCR](https://docs.cloud.google.com/vision/docs/ocr) ·
[GenerateContent reference](https://cloud.google.com/vertex-ai/generative-ai/docs/model-reference/inference)

```sh
uv run --frozen python -m scripts.gcp.map_ocr_compare score ash-gate-trial
```

Scoring verifies each saved request against the pinned PNG bytes and prompt.
The output identifies the image by its SHA-256. Text comparison folds case
and removes whitespace. `text_match: false` is an OCR miss. For a match, IoU
compares the predicted text box and the annotated box in original image
pixels. A missing box has a null IoU and a disjoint box has IoU zero. A
wrong place name earns no localization credit. A provider error, incomplete
generation or malformed box fails the run.

The report preserves Gemini's reported token usage and model version when
available. Each Vision request specifies one OCR feature unit. Calculate an
estimate using the effective development-project rate for the model or feature
and the relevant usage tier. The dollar field stays null until cost has been
established separately. Keep original requests, replies and billing evidence.
These two maps cover the OCR portion of `2mfw.11`. Tag usefulness on approved
portrait and environment art requires its own annotations and GM review.
