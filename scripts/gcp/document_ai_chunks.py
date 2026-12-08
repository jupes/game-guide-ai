"""Replay saved Layout Parser responses with original input-file page coordinates."""

from ingestion.document_ai import adapt_chunks as adapt_chunks
from ingestion.document_ai import main as prepare


def main(argv: list[str] | None = None) -> None:
    prepare(argv, raw_only=True)


if __name__ == "__main__":
    main()
