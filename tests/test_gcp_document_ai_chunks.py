"""Offline contract between saved Layout Parser output and the ingestion QA gate."""

import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from ingestion import embed
from ingestion.document_ai import main as prepare
from ingestion.qa_chunks import run_qa
from scripts.gcp.document_ai_chunks import adapt_chunks, main

RESPONSE = Path(__file__).resolve().parents[1] / "scripts/gcp/fixtures/document-ai-layout-response.json"
METADATA = {
    "book_slug": "marsh-almanac", "edition": "first", "source_file": "excerpt.pdf",
    "printed_pages": [7, 8, 21], "license_name": "test fixture",
}


def response(*chunks):
    return {"document": {"chunkedDocument": {"chunks": list(chunks)}}}


def test_replay_keeps_parser_text_and_exact_citations_through_qa(tmp_path):
    output = tmp_path / "layout.jsonl"
    argv = [str(RESPONSE), str(output), "--book-slug", "marsh-almanac", "--source-file", "excerpt.pdf",
            "--edition", "first", "--printed-pages", "7,8,21", "--license", "test fixture"]
    main(argv)
    stored = output.read_bytes()
    main([str(RESPONSE), str(tmp_path / "second.jsonl"), *argv[2:]])
    assert stored == (tmp_path / "second.jsonl").read_bytes()
    # Accidentally reusing an input or an existing result path preserves its contents.
    with pytest.raises(SystemExit):
        main(argv)
    assert output.read_bytes() == stored

    clean = tmp_path / "clean.jsonl"
    report = run_qa(output, clean, tmp_path / "quarantine.jsonl")
    assert (report["total"], report["clean"], report["quarantined"]) == (3, 3, 0)
    rows = [json.loads(line) for line in clean.read_text(encoding="utf-8").splitlines()]
    raw = json.loads(RESPONSE.read_text(encoding="utf-8"))["document"]["chunkedDocument"]["chunks"]
    assert [r["text"] for r in rows] == [c["content"] for c in raw]
    assert [r["document_ai_chunk_id"] for r in rows] == ["c0", "c1", "c2"]
    table = rows[1]
    assert (table["page_start"], table["page_end"], table["printed_pages"]) == (2, 3, [8, 21])
    assert (table["book_slug"], table["edition"], table["source_file"], table["source_type"], table["license"]) == (
        "marsh-almanac", "first", "excerpt.pdf", "pdf", "test fixture",
    )


def test_unicode_line_separators_survive_qa_and_embedding_input(tmp_path, monkeypatch):
    passage = "Open the east gate.\u2028The ferryman waits here.\u2029One lantern is lit."
    raw = response({"chunkId": "c0", "content": passage, "pageSpan": {"pageStart": 1, "pageEnd": 1}})
    saved = tmp_path / "response.json"
    saved.write_text(json.dumps(raw), encoding="utf-8")
    output = tmp_path / "chunks.jsonl"
    main([str(saved), str(output), "--book-slug", "marsh", "--edition", "first",
          "--source-file", "ferry.pdf", "--printed-pages", "7"])
    clean = tmp_path / "clean.jsonl"
    assert run_qa(output, clean, tmp_path / "quarantine.jsonl")["clean"] == 1
    assert json.loads(clean.read_text(encoding="utf-8"))["text"] == passage
    embedding = Mock(return_value=[[0.5]])
    monkeypatch.setattr(embed.psycopg, "connect", lambda dsn: nullcontext(Mock()))
    monkeypatch.setattr(embed, "_embed_openai", embedding)
    monkeypatch.setattr(embed, "_upsert_batch", Mock())
    embed.embed_and_upsert(clean, "", "openai", "fixture", "")
    embedding.assert_called_once_with([passage], "fixture")


def test_ids_follow_passages_across_reordering_and_renumbering():
    first, second, third = json.loads(RESPONSE.read_text(encoding="utf-8"))["document"]["chunkedDocument"]["chunks"]
    original = adapt_chunks(response(first, second, third, {**third, "chunkId": "c3"}), **METADATA)
    reordered = adapt_chunks(response({**third, "chunkId": "new"}, first, second), **METADATA)
    assert [r["chunk_id"] for r in reordered] == [original[i]["chunk_id"] for i in (2, 0, 1)]
    assert len({r["chunk_id"] for r in original}) == 4
    for field in ("edition", "source_file", "book_slug"):
        assert adapt_chunks(response(first), **{**METADATA, field: "other"})[0]["chunk_id"] != original[0]["chunk_id"]


@pytest.mark.parametrize("span", [
    {}, {"pageStart": 0, "pageEnd": 1}, {"pageStart": 2, "pageEnd": 1},
    {"pageStart": 1, "pageEnd": 4}, {"pageStart": True, "pageEnd": 1}, {"pageStart": 1, "pageEnd": "1"},
])
def test_invalid_late_span_fails_without_leaving_a_partial_result(span, tmp_path):
    raw = json.loads(RESPONSE.read_text(encoding="utf-8"))
    raw["document"]["chunkedDocument"]["chunks"][-1]["pageSpan"] = span
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    output = tmp_path / "bad.jsonl"
    with pytest.raises(SystemExit) as error:
        main([str(path), str(output), "--book-slug", "b", "--edition", "1", "--source-file", "p.pdf",
              "--printed-pages", "7,8,21"])
    assert error.value.code == 1 and not output.exists()


def test_failed_or_ambiguous_responses_are_rejected():
    first = json.loads(RESPONSE.read_text(encoding="utf-8"))["document"]["chunkedDocument"]["chunks"][0]
    for payload in ({"error": {"code": 429}}, response(), response(first, first), response({**first, "content": ""})):
        with pytest.raises(ValueError):
            adapt_chunks(payload, **METADATA)


def test_prepare_rulebook_separates_exact_citations_from_page_review_and_text_quarantine(tmp_path):
    raw = json.loads(RESPONSE.read_text(encoding="utf-8"))
    raw["document"]["chunkedDocument"]["chunks"][2]["content"] = "Tiny."
    saved = tmp_path / "response.json"
    saved.write_text(json.dumps(raw), encoding="utf-8")
    out = tmp_path / "prepared"
    args = [str(saved), str(out), "--book-slug", "fixture", "--edition", "first", "--source-file", "excerpt.pdf",
            "--printed-pages", "7,8,21"]
    prepare(args)
    clean = json.loads((out / "rules.clean.jsonl").read_text(encoding="utf-8"))
    assert (clean["file_page_start"], clean["file_page_end"], clean["page_start"], clean["page_end"]) == (1, 1, 7, 7)
    review = json.loads((out / "page-review.jsonl").read_text(encoding="utf-8"))
    assert (review["document_ai_chunk_id"], review["printed_pages"]) == ("c1", [8, 21])
    assert json.loads((out / "rules.quarantine.jsonl").read_text(encoding="utf-8"))["document_ai_chunk_id"] == "c2"
    report = json.loads((out / "rules.qa.json").read_text(encoding="utf-8"))
    assert (report["source_chunks"], report["clean"], report["quarantined"], report["page_review"]) == (3, 1, 1, 1)
    with pytest.raises(SystemExit):
        prepare(args)
    assert clean == json.loads((out / "rules.clean.jsonl").read_text(encoding="utf-8"))


def test_embed_refuses_ambiguous_legacy_rows_before_connecting_or_requesting_vectors(tmp_path, monkeypatch):
    rows = adapt_chunks(json.loads(RESPONSE.read_text(encoding="utf-8")), **METADATA)
    raw = tmp_path / "legacy.jsonl"
    raw.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    connect = Mock()
    embedding = Mock()
    monkeypatch.setattr(embed.psycopg, "connect", connect)
    monkeypatch.setattr(embed, "_embed_openai", embedding)
    with pytest.raises(ValueError, match="one known printed page"):
        embed.embed_and_upsert(raw, "", "openai", "fixture", "", replace_book=True)
    connect.assert_not_called()
    embedding.assert_not_called()


def test_postgres_printed_page_bounds_apply_to_preparation_and_existing_jsonl(tmp_path, monkeypatch):
    chunk = {"chunkId": "c1", "content": "The silver oak gives travelers shelter.",
             "pageSpan": {"pageStart": 1, "pageEnd": 1}}
    source = response(chunk)
    with pytest.raises(ValueError, match="2147483647"):
        adapt_chunks(source, **{**METADATA, "printed_pages": [2**31]})
    row, = adapt_chunks(source, **{**METADATA, "printed_pages": [2**31 - 1]})
    assert embed._index_page(row) == 2**31 - 1
    row["printed_pages"] = [2**31]
    raw = tmp_path / "legacy.jsonl"
    raw.write_text(json.dumps(row) + "\n", encoding="utf-8")
    connect = Mock()
    monkeypatch.setattr(embed.psycopg, "connect", connect)
    with pytest.raises(ValueError, match="one known printed page"):
        embed.embed_and_upsert(raw, "", "openai", "fixture", "", replace_book=True)
    connect.assert_not_called()
