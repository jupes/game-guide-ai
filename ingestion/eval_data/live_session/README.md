# Synthetic tabletop transcript corpus

These three English campaign scripts provide labeled input for the Live Session
Assistant's Phase 1–3 evaluations. Each label identifies the words that support
it or the tabletop event that produced it. All dialogue, campaign facts and
speaker roles are synthetic. The offline renderer below turns each script into
a two-voice WAV with labeled turn boundaries.

| Campaign | What to look for |
| --- | --- |
| Ash Gate | The 12 spoken turns reproduce the GCP lab's `scene.json` in order. `lab_case` retains its question IDs, repeat and chatter labels. Nera and the bridge watcher are known NPCs in this fixture. “Cover the snacks” is chatter. The rules question about a natural twenty asks about a rule. A separate button event follows the final spoken turn. |
| Lantern Archive | “Copper Quill” resolves to Qivren Aul. “Quill” alone is shared with Yel. The surveyor's portrait, the atlas clue, the keeper's identity and the wall seam each have a campaign reference. Two speakers overlap during the ribbon question and the recovery of the atlas. The last utterance invokes a spoken safety tool. |
| Mirror Orchard | A spell question, condition, initiative call and request to share private notes have separate labels. Personal information is represented by an invented address on the reserved `.invalid` domain. The last line raises a consent concern. |

Run the structural checks from the repository root with the project dependencies
installed. The command prints campaign, speech and button counts.

```sh
python -m ingestion.live_session_corpus
```

## Reading the labels

- `start_ms` and `end_ms` are planned offsets. The overlapping Lantern Archive
  intervals direct the renderer to mix the two speakers. Use the generated
  manifest's frame offsets to locate the turns in the audio.
- In `speech` events, each `quote` occurs verbatim in that turn's `text`.
  An empty list is a negative example for the scoped triggers. `lab_case`
  identifies the original exercise separately from the Assistant trigger
  labels. For example, turn 3 repeats Q11 and remains a rule-question trigger
  even if a cooldown would suppress a second card.
- An `entity` or `fact` key resolves within the same campaign. For T13 the
  fact identifies the established account against which to compare the line.
  T03 annotates the same spoken turn as the NPC mention (T01) or introduction
  (T02) that makes the eligible portrait relevant. The fact identifies the
  portrait. A later mention gets both labels even during a display cooldown.
  For T14 the protected fact supplies the GM-only context. Each private fact
  carries a distinct synthetic canary for disclosure checks.
- T01–T09 and T11–T20 are spoken or speech-associated triggers in these
  phases. T24 is an anonymous button action with a timestamp. It carries no
  transcript or speaker. T10, T21 and T22 first appear in Phase 5. The plan
  removed T23. [Trigger taxonomy](../../../docs/forge/plans/live-session-assistant.md#6-trigger-taxonomy)

## Render speech offline

Use a private Linux directory outside the repository, the project Python
environment, and FFmpeg built with the Flite filter and its stock `rms` and
`slt` voices. The command prints the path of a new owner-only directory
(mode 0700) containing three mono 16 kHz PCM16 WAVs and `manifest.json`.
Each run creates its own directory. Synthesis uses local voices and writes to
files without an audio device.

```sh
python -m ingestion.live_session_audio /tmp
```

The GM uses `rms` and the player uses `slt`. The renderer trims each synthesized
line to its first and last sample with absolute PCM16 amplitude of at least 64,
keeps its natural recording length and inserts the scripted gap or overlap.
Both voices run at half gain. In the manifest, divide `start_frame` and the
exclusive `end_frame` by `sample_rate_hz` to recover clip times. These are
trimmed clip boundaries. The anonymous button has only a `start_frame` and
adds no sound. The manifest preserves the turn text and trigger annotations and
records each WAV's frame count and SHA-256. To reproduce the same bytes, use
the same scripts, renderer, FFmpeg build and Flite voices.

Two renders using FFmpeg 6.1.1-3ubuntu5 produced identical hashes. The measured
durations include the pauses in each scene.

| Campaign | Turns | WAV frames | Seconds |
| --- | ---: | ---: | ---: |
| Ash Gate | 12 | 678,062 | 42.379 |
| Lantern Archive | 11 | 650,855 | 40.678 |
| Mirror Orchard | 8 | 431,406 | 26.963 |

The player’s ribbon question and the GM’s Tide Atlas line share 6,400 frames
(400 ms) in Lantern Archive. These three scenes total 110.020 seconds.
Ash Gate comes from the November GCP lab (`2mfw.1` and `2mfw.4`). The other
dialogue, context and labels were written for this evaluation.

### Compare clean speech with simulated room audio

```sh
python -m ingestion.live_session_audio --room /tmp
```

Each campaign now includes a `room_variant` with its own WAV filename and
SHA-256. For paired STT evaluation, use the campaign’s single event list and
frame count for both files. The direct signal starts at the same sample in
both. Reflections can continue past a labeled turn and stop at the WAV boundary.
Both conditions together still represent 31 utterances and 110.020 seconds of
distinct scene material. The three-hour corpus remains open under `1ir.7.1`.

The far-field approximation uses a quarter-strength direct signal with two
reflections at 29 and 53 ms. Seeded, decaying noise bursts stand in for two
dice rolls, and a short original six-note melody plays once. This models a
repeatable source of interference. Room dimensions, microphone response and
spatial differences between speakers are outside the simulation. In the render
above, the three room WAVs had absolute PCM16 peaks of 4,673, 4,909 and 5,642
respectively, all below full scale.
