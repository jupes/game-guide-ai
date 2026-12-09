# Private read-aloud lab

Choose one of the 12 synthetic Ash Gate turns or the two-sentence Cover rule
from SRD 5.1, printed page 96. Run from the repository root with the project
environment installed. Use a new output directory under a private parent.
The preparation command writes the exact JSON request and its manifest offline.

```sh
uv run --offline --frozen python -m scripts.gcp.read_aloud prepare \
  --turn 2 --out "$PRIVATE/kore-preview"
```

The default is neutral Kore with `gemini-2.5-flash-tts`. Use `--voice Charon`
for the other neutral voice. Both use the workbook's English single-speaker
request and mono 24 kHz 16-bit PCM WAV format. Turn 2 reproduces the two
neutral requests from the listening lab. Use turn 6 for *svirfneblin* and turn
11 for *Nimble Escape*. Scripted start and end offsets describe the source
scene. Each synthesis produces a separate clip.

In an approved development project with Cloud Text-to-Speech enabled, configure
Application Default Credentials with synthesis and quota-project access. The
following **live** command makes one billable synthesis request to the named
project. The same command accepts `--turn N` in place of `--cover`.

```sh
uv run --offline --frozen python -m scripts.gcp.read_aloud live --cover \
  --development-project "$DEV_PROJECT" --out "$PRIVATE/cover-kore"
```

Inspect `manifest.json` for the selected text, citation, voice, text and prompt
character counts, request and audio fingerprints, synthesis request elapsed
time and WAV duration. Request timing includes authentication refresh if needed
and receiving and decoding the JSON response. A complete run saves `audio.wav`
for private headphone review. The command never starts playback. Enter listening
observations in `listening_notes` and an attributable billing measurement in
`actual_cost_usd` when available. Both fields start at `null`. Character counts
describe the submitted input. The API response does not report the bill.

Each invocation reserves its own output directory. Inspect the manifest and the
development project before repeating a failed or interrupted live run. A timeout
can occur after Google received the request. A deliberate retry requires a new
directory. Keep the request, WAV and manifest together in private storage.

The original workbook compared neutral Kore and Charon on the nine-word turn 2.
The saved clips had durations of 3.611 s and 3.371 s respectively, and the
operator preferred Kore. A complete two-voice scene, pronunciation judgments
for three fantasy terms, overlap, and measured cost are still open.

The Cover excerpt uses material from the System Reference Document 5.1 by
Wizards of the Coast LLC. [SRD 5.1](https://dnd.wizards.com/resources/systems-reference-document)
· [Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/legalcode)
