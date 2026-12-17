"""Property-based tests for split_paragraph_chunks in extract_scan.py."""

from __future__ import annotations

from hypothesis import example, given
from hypothesis import strategies as st

from ingestion.extract_scan import split_paragraph_chunks


def _greedy_reference(lines: list[str], max_chars: int) -> list[str]:
    chunks: list[str] = []
    buf: list[str] = []
    n = 0
    for ln in lines:
        if n + len(ln) > max_chars and buf:
            chunks.append("\n".join(buf))
            buf, n = [], 0
        buf.append(ln)
        n += len(ln) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks


LINES = st.lists(
    st.text(
        alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\n"),
        max_size=60,
    ),
    max_size=20,
)
MAX_CHARS = st.integers(1, 80)


@given(lines=LINES, max_chars=MAX_CHARS)
@example(lines=["a" * 1200], max_chars=1000)
@example(lines=["00"], max_chars=1)
def test_split_paragraph_chunks_respects_cap(lines: list[str], max_chars: int) -> None:
    chunks = split_paragraph_chunks(lines, max_chars)
    assert all(len(chunk) <= max_chars for chunk in chunks)


@given(lines=LINES, max_chars=MAX_CHARS)
@example(lines=["a" * 1200], max_chars=1000)
@example(lines=["00"], max_chars=1)
def test_split_paragraph_chunks_preserves_non_whitespace_text(
    lines: list[str], max_chars: int,
) -> None:
    chunks = split_paragraph_chunks(lines, max_chars)
    assert "".join("".join(chunks).split()) == "".join("".join(lines).split())


@given(lines=LINES, max_chars=MAX_CHARS)
@example(lines=["a" * 1200], max_chars=1000)
@example(lines=["00"], max_chars=1)
def test_split_paragraph_chunks_matches_greedy_when_lines_fit(
    lines: list[str], max_chars: int,
) -> None:
    if all(len(ln) <= max_chars for ln in lines):
        chunks = split_paragraph_chunks(lines, max_chars)
        assert chunks == _greedy_reference(lines, max_chars)
        if lines:
            assert "\n".join(chunks) == "\n".join(lines)


@given(lines=LINES, max_chars=MAX_CHARS)
@example(lines=["a" * 1200], max_chars=1000)
@example(lines=["00"], max_chars=1)
def test_split_paragraph_chunks_emits_no_empty_chunks_for_nonempty_lines(
    lines: list[str], max_chars: int,
) -> None:
    if all(ln.strip() for ln in lines):
        chunks = split_paragraph_chunks(lines, max_chars)
        assert all(chunk for chunk in chunks)
