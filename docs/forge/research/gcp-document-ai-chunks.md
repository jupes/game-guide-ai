# Replay Document AI rulebook chunks

## Prepare a rulebook for citation

Use the ingestion command with a saved response, a new output directory and
the printed page number of each input PDF page in order. Set `LAB` to the
directory containing the saved response under `results/`. Preparation runs
locally and needs neither cloud credentials nor an embedding service.

```sh
out=$(mktemp -d)
python -m ingestion.document_ai "$LAB/results/doc-headings.json" "$out/rules" \
  --book-slug srd-5.1 --edition "5e (2014)" --source-file srd51-lab.pdf \
  --printed-pages 1,92,93,94,95,96,97,98,315 --license "CC BY 4.0"
```

`rules.clean.jsonl` contains passages that passed the normal text QA and
that the app can cite to one printed page. The original PDF start and end
survive in the JSONL as `file_page_start` and `file_page_end`. The SRD Cover
passage (`c19`) is on PDF page 6. Its indexed page and the page the chat
source displays are both 96.

`page-review.jsonl` contains multi-page passages and their exact lists of printed
pages. A passage spanning pages 8 and 21 gives no attribution for individual
sentences. Re-extract the passage with page-level evidence before indexing it.
`rules.quarantine.jsonl` contains passages rejected for text quality.
`rules.qa.json` reports both groups and the number ready to index. Replaying
the saved SRD headings-on response produced 22 clean passages, 10 for page
review and zero text-quality quarantines.

To index the clean file in a chosen database, explicitly run the existing
embedder with that index's embedding model. This example calls OpenAI.

```sh
python -m ingestion.embed --chunks "$out/rules/rules.clean.jsonl" --dsn "$DATABASE_URL" \
  --backend openai --model text-embedding-3-small
```

Reindexing a matching chunk corrects a previously stored PDF file page.
When reusing a lab database that already contains ambiguous rows, use a fresh
index or deliberately replace a book slug dedicated to that exact source.
Book replacement commits after every embedding and database batch succeeds.
A failure preserves the previously indexed book.

## Compare the parser output

Use a saved Layout Parser process response to compare its passages with the
local PDF extractor in `2mfw.2`. The adapter reads the ordered
`document.chunkedDocument.chunks` array and writes ingestion JSONL. It runs
offline with Python 3.12 and the repository checkout.
[Document AI chunk fields](https://docs.cloud.google.com/document-ai/docs/reference/rest/v1beta3/Document#Chunk)

## Run the synthetic example

Run from the repository root. Choose an empty working directory for the output.

```sh
out=$(mktemp -d)
python -m scripts.gcp.document_ai_chunks \
  scripts/gcp/fixtures/document-ai-layout-response.json "$out/layout.jsonl" \
  --book-slug marsh-almanac --edition first --source-file excerpt.pdf --printed-pages 7,8,21
python ingestion/qa_chunks.py "$out/layout.jsonl"
```

The three invented passages represent a rule, a ferry table and a creature
ability. QA accepts all three. The ferry table spans PDF pages 2–3, which
correspond to printed pages 8 and 21. The `printed_pages` list preserves that
gap. These cases test the converter. Assess parser accuracy on the actual PDF
and saved provider response.

## Compare the nine-page SRD trial

Use the lab's saved headings-on response and local extractor output. Set
`LAB` to the directory containing the lab files and `out` to a fresh directory.

```sh
python -m scripts.gcp.document_ai_chunks "$LAB/results/doc-headings.json" "$out/docai.jsonl" \
  --book-slug srd-5.1 --edition "5e (2014)" --source-file srd51-lab.pdf \
  --printed-pages 1,92,93,94,95,96,97,98,315 --license "CC BY 4.0"
cp "$LAB/local-chunks.jsonl" "$out/local.jsonl"
python ingestion/qa_chunks.py "$out/docai.jsonl"
python ingestion/qa_chunks.py "$out/local.jsonl"
```

The rows retain the original Markdown, including headings and table text.
`page_start` and `page_end` use inclusive one-based file pages in both parsers.
Use the exact printed pages when scoring a citation. The adapter uses the
extractor's generic `rule` category and leaves inferred entity and hierarchy
fields empty. Only the input PDF, book and edition identify the source.
The local baseline's `phb-basic-v0.2` slug identifies its extractor profile
for this trial. Both inputs must refer to the same excerpt.

`document_ai_chunk_id` points back to the saved response. The 20-hex
`chunk_id` hashes a Document AI namespace, source identity, file span,
verbatim passage and occurrence among identical passages on that span. Replay
into a second output and use `cmp` to check identical JSONL. When comparing
different processor runs, a changed provider ID alone leaves `chunk_id`
stable. Changed text or boundaries produce a new ID.

For the labeled trial, inspect the size-table row (file page 2), the Cover
condition and bonus (6), and the owner of Nimble Escape (9) alongside their
local counterparts. Score the 20 labeled answers against the printed pages.
Keep the processor version and chunking settings with the original response.
Report processing time and cost per page from the original request and billing
evidence. Offline conversion time measures only the adapter.
