"""Property-based tests for citation numbers in generated context.

The LLM is handed numbered source blocks and told to cite them inline as [1],
[2], ...; the reader's source list is deduplicated and numbered by position.
Every number the model can copy must therefore point at the same source the
reader sees at that position, and the attachment must follow the deduplicated
sources rather than the raw chunk count.
"""

from __future__ import annotations

import re

from hypothesis import example, given
from hypothesis import strategies as st

from ingestion.retrieval import RetrievalResult, RetrievedChunk
from service.generate import assemble_context, build_context, build_sources, context_texts

_ENTITIES = st.one_of(st.none(), st.sampled_from(["Froghemoth", "Basilisk", "Fireball", "fireball"]))
_SECTIONS = st.one_of(st.none(), st.sampled_from(["Combat", "Resting"]))
_TEXTS = st.from_regex(r"[A-Za-z]{1,12}", fullmatch=True)

_FROGHEMOTH_EXAMPLE_SPECS: list[tuple[str | None, str | None, str]] = [
    ("Froghemoth", None, "frog one"),
    ("Froghemoth", None, "frog two"),
    ("Basilisk", None, "basilisk one"),
]


@st.composite
def _chunk_specs(draw):
    count = draw(st.integers(0, 8))
    return [
        (draw(_ENTITIES), draw(_SECTIONS), draw(_TEXTS))
        for _ in range(count)
    ]


def _make_result(specs: list[tuple[str | None, str | None, str]]) -> RetrievalResult:
    chunks: list[RetrievedChunk] = []
    full_texts: dict[str, str] = {}
    book_by_id: dict[str, str] = {}
    for i, (entity, section, text) in enumerate(specs):
        cid = f"c{i}"
        chunks.append(RetrievedChunk(
            chunk_id=cid, content_type="monster", entity_name=entity, class_name=None,
            feature_name=None, chapter=None, section=section, page_start=1,
            text_preview="preview", cosine_distance=0.3,
        ))
        full_texts[cid] = text
        book_by_id[cid] = "mm-5e"
    return RetrievalResult(
        chunks=chunks, full_texts=full_texts, top1_distance=0.3, answerable=True,
        book_by_id=book_by_id,
    )


def _block_numbers(ctx: str) -> list[int]:
    return [int(n) for n in re.findall(r"(?m)^\[(\d+)\] \(", ctx)]


@given(specs=_chunk_specs(), top_n=st.integers(1, 6))
@example(specs=_FROGHEMOTH_EXAMPLE_SPECS, top_n=3)
def test_every_context_number_is_citable(
    specs: list[tuple[str | None, str | None, str]], top_n: int,
) -> None:
    result = _make_result(specs)
    numbers = _block_numbers(build_context(result, top_n=top_n))
    source_count = len(build_sources(result, top_n=top_n))
    for n in numbers:
        assert 1 <= n <= source_count


@given(specs=_chunk_specs(), top_n=st.integers(1, 6))
@example(specs=_FROGHEMOTH_EXAMPLE_SPECS, top_n=3)
def test_context_number_names_the_matching_source(
    specs: list[tuple[str | None, str | None, str]], top_n: int,
) -> None:
    result = _make_result(specs)
    numbers = _block_numbers(build_context(result, top_n=top_n))
    sources = build_sources(result, top_n=top_n)
    chunks = result.chunks[:top_n]
    assert len(numbers) == len(chunks)
    for chunk, n in zip(chunks, numbers, strict=True):
        source = sources[n - 1]
        key_label = chunk.entity_name or chunk.section
        if key_label is not None:
            assert (source.entity or source.section) == key_label
        else:
            assert source.snippet.startswith(result.text_for(chunk).strip())


@given(specs=_chunk_specs(), top_n=st.integers(1, 6))
@example(specs=_FROGHEMOTH_EXAMPLE_SPECS, top_n=3)
def test_source_numbers_appear_in_order_without_gaps(
    specs: list[tuple[str | None, str | None, str]], top_n: int,
) -> None:
    result = _make_result(specs)
    numbers = _block_numbers(build_context(result, top_n=top_n))
    first_appearances: list[int] = []
    for n in numbers:
        if n not in first_appearances:
            first_appearances.append(n)
    assert first_appearances == list(range(1, len(build_sources(result, top_n=top_n)) + 1))


@given(specs=_chunk_specs(), top_n=st.integers(1, 6))
@example(specs=_FROGHEMOTH_EXAMPLE_SPECS, top_n=3)
def test_attachment_number_follows_deduplicated_sources(
    specs: list[tuple[str | None, str | None, str]], top_n: int,
) -> None:
    result = _make_result(specs)
    ctx = assemble_context(
        result, attachment_context="note", attachment_label="notes.txt", top_n=top_n,
    )
    attachment_numbers = [
        int(n) for n in re.findall(r"(?m)^\[(\d+)\] \(Attachment", ctx)
    ]
    assert len(attachment_numbers) == 1
    assert attachment_numbers[0] == len(build_sources(result, top_n=top_n)) + 1


@given(specs=_chunk_specs(), top_n=st.integers(1, 6))
@example(specs=_FROGHEMOTH_EXAMPLE_SPECS, top_n=3)
def test_all_chunk_texts_remain_in_context_in_order(
    specs: list[tuple[str | None, str | None, str]], top_n: int,
) -> None:
    result = _make_result(specs)
    ctx = build_context(result, top_n=top_n)
    pos = 0
    for text in context_texts(result, top_n=top_n):
        found = ctx.find(text, pos)
        assert found != -1
        pos = found + len(text)


def test_duplicate_entity_chunks_share_a_source_number() -> None:
    result = _make_result(_FROGHEMOTH_EXAMPLE_SPECS)
    blocks = build_context(result, top_n=3).split("\n\n")
    assert [b.split(" ", 1)[0] for b in blocks] == ["[1]", "[1]", "[2]"]
    assert len(build_sources(result, top_n=3)) == 2
    ctx = assemble_context(
        result, attachment_context="note", attachment_label="notes.txt", top_n=3,
    )
    assert "\n\n[3] (Attachment — notes.txt): note" in ctx
