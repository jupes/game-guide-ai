# Replay Document AI rulebook chunks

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
