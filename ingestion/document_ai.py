"""Prepare saved Document AI rulebook passages for indexing with printed-page citations."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ingestion.extract_scan import DndChunk
from ingestion.qa_chunks import run_qa


def adapt_chunks(
    response: object, *, book_slug: str, edition: str, source_file: str,
    printed_pages: list[int], license_name: str | None = None,
) -> list[dict[str, Any]]:
    """Keep file-page coordinates for QA and attach exact printed pages for citation checks."""
    if not all(value.strip() for value in (book_slug, edition, source_file)):
        raise ValueError("book slug, edition and source filename must be nonempty")
    if not printed_pages or any(type(page) is not int or not 1 <= page <= 2_147_483_647 for page in printed_pages):
        raise ValueError("supply a printed page from 1 through 2147483647 for each PDF page")
    document = response.get("document") if isinstance(response, dict) else None
    chunked = document.get("chunkedDocument") if isinstance(document, dict) else None
    chunks = chunked.get("chunks") if isinstance(chunked, dict) else None
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("expected a nonempty document.chunkedDocument.chunks array")

    rows = []
    occurrences: Counter[tuple[int, int, str]] = Counter()
    provider_ids: set[str] = set()
    for index, chunk in enumerate(chunks, 1):
        if not isinstance(chunk, dict):
            raise ValueError(f"chunk {index}: expected an object")
        provider_id = chunk.get("chunkId")
        if not isinstance(provider_id, str) or not provider_id.strip() or provider_id in provider_ids:
            raise ValueError(f"chunk {index}: expected a unique nonempty chunkId")
        provider_ids.add(provider_id)
        content = chunk.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"chunk {index}: missing text content")
        span = chunk.get("pageSpan")
        start = span.get("pageStart") if isinstance(span, dict) else None
        end = span.get("pageEnd") if isinstance(span, dict) else None
        if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(printed_pages):
            raise ValueError(f"chunk {index}: expected an inclusive file-page span within the printed-page map")

        # Provider IDs are run-local. Distinguish repeated, identical passages on
        # the same pages without tying every other passage to its list position.
        key = (start, end, content)
        occurrences[key] += 1
        identity = ["document-ai", book_slug, edition, source_file, *key, occurrences[key]]
        chunk_id = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:20]
        row = asdict(DndChunk(
            chunk_id=chunk_id, book_slug=book_slug, source_file=source_file,
            page_start=start, page_end=end, part=None, chapter=None, section=None,
            content_type="rule", entity_name=None, class_name=None, feature_name=None,
            text=content, license=license_name,
        ))
        rows.append({
            **row, "edition": edition, "printed_pages": printed_pages[start - 1:end],
            "document_ai_chunk_id": provider_id,
        })
    return rows


def _write_rows(path: Path, rows: list[dict]) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")


def prepare_index(rows: list[dict], directory: Path) -> dict:
    """Retain ambiguous passages for review and run the usual text QA on exact citations."""
    candidates = []
    page_review = []
    for row in rows:
        if row["page_start"] != row["page_end"]:
            page_review.append(row)
            continue
        printed, = row["printed_pages"]
        candidates.append({
            **row, "file_page_start": row["page_start"], "file_page_end": row["page_end"],
            "page_start": printed, "page_end": printed,
        })
    directory.mkdir(mode=0o700)
    try:
        raw = directory / "candidates.jsonl"
        _write_rows(raw, candidates)
        _write_rows(directory / "page-review.jsonl", page_review)
        report = run_qa(raw, directory / "rules.clean.jsonl", directory / "rules.quarantine.jsonl")
        report.update(source_chunks=len(rows), page_review=len(page_review))
        (directory / "rules.qa.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(directory)
        raise
    return report


def main(argv: list[str] | None = None, *, raw_only: bool = False) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("response", type=Path, help="saved processorVersions.process JSON response")
    parser.add_argument("output", type=Path, help="new JSONL file" if raw_only else "new output directory")
    parser.add_argument("--book-slug", required=True)
    parser.add_argument("--edition", required=True)
    parser.add_argument("--source-file", required=True, help="original excerpt PDF filename")
    parser.add_argument("--printed-pages", required=True, help="printed page numbers in PDF order, comma-separated")
    parser.add_argument("--license", dest="license_name", help="source license, when known")
    args = parser.parse_args(argv)
    try:
        pages = [int(page) for page in args.printed_pages.split(",")]
        response = json.loads(args.response.read_text(encoding="utf-8"))
        rows = adapt_chunks(
            response, book_slug=args.book_slug, edition=args.edition, source_file=args.source_file,
            printed_pages=pages, license_name=args.license_name,
        )
        if raw_only:
            _write_rows(args.output, rows)
            print(f"Wrote {len(rows)} chunks to {args.output}")
        else:
            report = prepare_index(rows, args.output)
            print(f"{report['clean']} indexable, {report['quarantined']} failed QA, "
                  f"{report['page_review']} need page review. Output: {args.output}")
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Document AI replay: {exc}\n")


if __name__ == "__main__":
    main()
