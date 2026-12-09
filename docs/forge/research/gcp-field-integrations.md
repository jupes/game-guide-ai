# GCP field report integrations

The field report and lab debrief cover a nine-page licensed rules excerpt, a
scripted speech clip, controlled maps and operator-owned art. The first two
integrations replay saved results. Original images, audio, provider requests
and responses stay with the operator.

| Service and app surface | Evidence and decision | Next check |
| --- | --- | --- |
| Cloud Vision and Vertex Gemini, GM Campaign Library (`qjjf.1`) | Adopt Vision word rectangles for private review. Vision found two of three selected names exactly on the original map. Gemini found all three, but also changed a different printed name. Use Gemini for suggested spellings. | Have a GM check the crop for each pin. Measure confirmed pin locations on more maps. |
| Document AI, cited rules retrieval (`qjjf.2`) | Adopt saved Layout Parser passages with verified printed-page anchors for an isolated import. The trial's Cover rule was on file page 6, printed page 96. | Check the QA and citation trail for each new book. Review ambiguous source spans before indexing them. |
| Vertex AI embeddings, rules retrieval (`2mfw.3`) | Iterate. Both the original query and its paraphrase ranked the Cover passage first among five candidates. | Compare the full corpus in a separate evaluation index with the same judged questions before choosing an embedding model. |
| Gemini contextual art tags, GM media search (`2mfw.7`, `2mfw.11`) | Iterate on GM-reviewed aliases. The GM accepted seven portrait tags and ten environment tags across two assets. | Compare search usefulness on additional owned art. Require GM approval before saving aliases. |
| Speech-to-Text, GM rules cards (`2mfw.5`, `2mfw.10`) | Iterate. The streaming trial recognized the cue at 1.172 seconds and finalized all nine words at 2.878 seconds. Use interim text for candidate lookup and final text for the card. | Test corrections, interruptions and background noise with synthetic audio. Confirm consent and retention before using table recordings. |
| Text-to-Speech, private read-aloud (`2mfw.4`) | [Prepare one Ash Gate turn or cited Cover excerpt](gcp-private-read-aloud.md). The operator preferred the neutral Kore voice in the comparison. | Check pronunciation, playback interruption and per-excerpt spend before accepting a provider. |

In the rules dialogue, both GenerateContent and Interactions withdrew the
half-cover bonus after the player clarified how much of the target was
obscured. Keep conversation state with the app and ask for the target's cover
relative to the attacker before assigning a bonus. The Live trial also revised
its spoken answer after an interruption. It remains a separate conversational
experiment from the streaming transcript used for rules-card lookup.

## Review a map in the GM Campaign Library

From the repository root, use the original map, both provider responses, the
Vision summary containing its image digest, and the Gemini request containing
the same image bytes and the lab transcription prompt. Keep each response with
its own run records. Choose a new private output path.

```sh
uv run --frozen python -m scripts.gcp.map_review replay \
  --image "$VISION/map.jpg" --vision-response "$VISION/response.json" \
  --vision-summary "$VISION/summary.json" --gemini-response "$GEMINI/response.json" \
  --gemini-request "$GEMINI/request.json" --output "$PRIVATE/map-review.json"
```

Build the isolated staging UI with `VITE_GCP_MAP_REVIEW=true bun run build`
from `ui/`, or pass `--build-arg VITE_GCP_MAP_REVIEW=true` when building
`Dockerfile.cloud` or `ui/Dockerfile`. Serve the build over HTTPS or on
localhost so the browser can verify the original image fingerprint. Sign in as
the active campaign GM, open **Campaign Library**, and choose **Map review**.
Select the image and review JSON. Compare a proposed spelling with the original
pixels, select its Vision words, edit the name if needed, and confirm it. The
download contains the confirmed names and their source rectangles. Treat the
download as private campaign material. Closing the review discards its working
copy. To remove the staging feature, serve a build using the default flag.

The isolated acceptance run replayed 77 Vision words and 20 Gemini suggestions
from the original 4096 × 4096 map. A signed-in headless browser corrected one
suggestion, downloaded the confirmed spelling and both original word rectangles,
and verified the review reopened empty. The map and review files stayed local.

## Import a rulebook excerpt

Use the [Document AI ingestion guide](gcp-document-ai-chunks.md) to prepare
saved passages and inspect QA decisions. Use a separate staging book and
database for index validation. Keep the staging dataset disposable so its
rollback does not affect established citations.

## Replay a spoken rules question privately

From the repository root with the project environment installed, run
`uv run --offline --frozen python -m scripts.gcp.spoken_rules`.
The local pilot feeds scripted interim prefixes and final text from the 12 Ash Gate
turns, a low-wall paraphrase and a low-confidence example into a private GM
preview. Interim matches prepare a candidate. A matching final can produce a
Workbench rules card with the SRD 5.1 citation. A low wall prompts the GM to
clarify how much it blocks from the attacker's side. The conditional bonus
and the clarification are separate cards. Repeats of the same card within
30 seconds are suppressed. A supplied confidence below 0.7 holds a recognized
trigger for review. The workbook capture did not include confidence.

Add `--review` to inspect each final in your terminal. Use `edit TEXT` to
correct the transcript and rerun lookup, `dismiss` to discard the proposal, or
`silence` to mute the rest of that replay. Enter keeps the current result.
The process writes its GM report to standard output. It has no microphone,
network, player channel or persistent session. Keep redirected reports private.

To replay the workbook's saved synthetic clip, point these paths at the
extracted results. Keep the STT run's `input.sha256` beside its event file.

```sh
uv run --offline --frozen python -m scripts.gcp.spoken_rules \
  --wav "$RESULTS/turn-2.wav" --events "$STT_RUN/events.jsonl" \
  --ranking "$RESULTS/vertex-cover/ranking-150796179cb4.json"
```

This mode verifies SHA-256 fingerprints for the original WAV, STT events and
five-candidate ranking, paces the saved STT arrivals, and
looks up the audited top result for each of the two evaluated questions.
Only `c19` on file page 6 with the supporting passage can supply printed page
96. The default fixture uses the same licensed sentences. Neither mode makes
a new search request. The recorded cue arrived at 1.172 s and the final at
2.878 s. Two local replays had the card ready 84 ms and 132 ms after the
2.795375 s clip ended. The clock ends at card construction. The recording has no timestamp
for the last spoken word or browser display.

The unedited scripted score was two correct cards for six intended triggers.
The four missed questions (long range, darkvision, death saves and Nimble
Escape) are listed for review. The pilot has two evaluated lookup wordings
and one supporting passage. Three chatter turns produced zero prompts, the
repeat produced zero duplicate cards, and the low-confidence example was
held. These scripted turns have no measured speech or card latency.

This work includes material taken from the System Reference Document 5.1
by Wizards of the Coast LLC. [SRD 5.1](https://dnd.wizards.com/resources/systems-reference-document)
· [Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/legalcode)

## Cloud rollout

Replay and local GM review need no Google credentials. The separate map CLI
live mode uses an explicitly named development quota project and sends the
selected image to both Google services. Use only approved assets in that
project. Run `python -m scripts.gcp.map_review live --help` for the operator
options. Budget for one Vision OCR feature and one model request per invocation.
The live CLI checks the 10 MB Vision JSON limit before either request. The
saved market JPEG fits the replay limit but exceeds the live inline request
limit after Base64 encoding. The application UI never initiates either call.
[Vision request limits](https://docs.cloud.google.com/vision/quotas)

The project billing budget covers aggregate spend. Record the provider usage
and measured cost per feature, set a feature cap, verify the least-privilege
identity, and demonstrate the approved workflow in staging before promoting a
service. The lab tracks these checks in `2mfw.8` and `qjjf`. Operator consent,
vendor approval and retention decisions apply before sending campaign material
or table audio.
