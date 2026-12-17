"""
Server-side message history.

`MessageStore` is the seam the app talks to: append a turn, read back the most
recent N of a conversation (served oldest-first for display). Two impls:

- `PostgresMessageStore` — the real one, `chat.*` in the same Postgres instance
  as the RAG corpus. The schema comes from the ordered migrations
  (`service/migrations.py`), which the app runs once at startup;
  `ensure_schema()` only checks that they have been applied.
- `InMemoryMessageStore` — the test/dev fake with identical ordering + limit
  semantics.

The /chat handler saves each exchange atomically and treats a history failure
as best-effort so it can still serve a generated answer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import Any, Protocol, cast

from psycopg import Error as DatabaseError
from psycopg import IsolationLevel

import config

from .attachments import cap_text
from .db import Database, default_dsn
from .migrations import Mode, migrate
from .models import Attachment, ChatMode, MessageRole, StoredMessage, Suggestion

MAX_CONVERSATION_ATTACHMENTS = 10


class AttachmentLimitReached(Exception):
    """The conversation has no room for another attachment."""


class ConversationUnavailable(LookupError):
    """A linked conversation that has been permanently deleted cannot be claimed."""


@dataclass
class StoredAttachment:
    """One stored attachment incl. its extracted text (server-side; the RAG
    injection reads `.extracted_text`, the GET endpoint returns metadata only)."""
    id: int
    conversation_id: str
    filename: str
    content_type: str
    extracted_text: str
    created_at: datetime

    def summary(self) -> Attachment:
        return Attachment(
            id=self.id, filename=self.filename, content_type=self.content_type,
            chars=len(self.extracted_text), created_at=self.created_at,
        )


class MessageStore(Protocol):
    """What the app needs from a history backend."""

    def append(
        self, conversation_id: str, mode: str, role: str, content: str,
        suggestions: list[dict[str, Any]] | None = None,
    ) -> int | None: ...  # pragma: no cover - structural type

    def append_exchange(
        self, conversation_id: str, mode: str, prompt: str, answer: str,
        suggestions: list[dict[str, Any]] | None = None,
    ) -> tuple[int, int]: ...  # pragma: no cover - structural type

    def recent(self, conversation_id: str, limit: int) -> list[StoredMessage]:
        ...  # pragma: no cover - structural type

    def append_attachment(
        self, conversation_id: str, filename: str, content_type: str, extracted_text: str,
    ) -> StoredAttachment: ...  # pragma: no cover - structural type

    def attachments_for(self, conversation_id: str) -> list[StoredAttachment]:
        """Read attachment text for chat, in context order."""
        ...  # pragma: no cover - structural type

    def attachment_summaries(self, conversation_id: str) -> list[Attachment]:
        ...  # pragma: no cover - structural type

    def claim_conversation(self, conversation_id: str, user_id: int) -> int:
        ...  # pragma: no cover - structural type

    def owner_of(self, conversation_id: str) -> int | None:
        ...  # pragma: no cover - structural type

    def delete_owned(self, conversation_id: str, user_id: int) -> None:
        """Delete and retire an owned conversation in one operation."""
        ...  # pragma: no cover - structural type

    def claim_conversation_strategy(
        self, conversation_id: str, *, strategy: str, manual_alias: str | None,
        catalog_revision: str,
    ) -> tuple[str, str | None]:
        ...  # pragma: no cover - structural type

    def conversation_strategy(self, conversation_id: str) -> tuple[str, str | None] | None:
        ...  # pragma: no cover - structural type

    def conversation_binding(
        self, conversation_id: str,
    ) -> tuple[str, str | None, str | None] | None:
        """`conversation_strategy` plus the catalog revision it was bound under."""
        ...  # pragma: no cover - structural type

    def rebind_conversation_strategy(
        self, conversation_id: str, *, strategy: str, manual_alias: str | None,
        catalog_revision: str, require_existing: bool = False,
    ) -> None:
        """Unconditionally overwrite an existing binding.

        A live chat turn requires an existing owner because deletion may have
        committed since it read the binding.

        Unlike `claim_conversation_strategy` this is NOT first-writer-wins — it
        always writes. Used only by the server's own healing of a manual pick
        the catalog has retired (agent-forge-harness-j9w), once the client
        names the successor the server chose: the (strategy, manual_alias)
        written is always the server's, never one a client request picked."""
        ...  # pragma: no cover - structural type

    def has_content(self, conversation_id: str) -> bool:
        ...  # pragma: no cover - structural type


@dataclass
class _Row:
    id: int
    conversation_id: str
    mode: str
    role: str
    content: str
    suggestions: list[dict[str, Any]] | None
    created_at: datetime


@dataclass
class InMemoryMessageStore:
    """Fake with the real store's ordering + limit semantics (tests/dev)."""

    _rows: list[_Row] = field(default_factory=list)
    _attachments: list[StoredAttachment] = field(default_factory=list)
    _owners: dict[str, int] = field(default_factory=dict)
    _strategies: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    _revisions: dict[str, str] = field(default_factory=dict)
    _retired: set[str] = field(default_factory=set, init=False, repr=False)
    _next_message_id: int = field(default=1, init=False, repr=False)
    _next_attachment_id: int = field(default=1, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def _ensure_active(self, conversation_id: str) -> None:
        if conversation_id in self._retired:
            raise ConversationUnavailable

    def append(
        self, conversation_id: str, mode: str, role: str, content: str,
        suggestions: list[dict[str, Any]] | None = None,
    ) -> int | None:
        with self._lock:
            self._ensure_active(conversation_id)
            row = _Row(
                id=self._next_message_id, conversation_id=conversation_id,
                mode=mode, role=role, content=content, suggestions=suggestions,
                created_at=datetime.now(UTC),
            )
            self._rows.append(row)
            self._next_message_id += 1
        return row.id

    def append_exchange(
        self, conversation_id: str, mode: str, prompt: str, answer: str,
        suggestions: list[dict[str, Any]] | None = None,
    ) -> tuple[int, int]:
        with self._lock:
            self._ensure_active(conversation_id)
            first = self._next_message_id
            created = datetime.now(UTC)
            self._rows.extend((
                _Row(first, conversation_id, mode, "user", prompt, None, created),
                _Row(first + 1, conversation_id, mode, "assistant", answer, suggestions, created),
            ))
            self._next_message_id += 2
        return first, first + 1

    def recent(self, conversation_id: str, limit: int) -> list[StoredMessage]:
        with self._lock:
            rows = [r for r in self._rows if r.conversation_id == conversation_id]
        # -0 slices from the start (every row), while SQL LIMIT 0 returns none.
        return [_to_message(r) for r in rows[-limit:]] if limit > 0 else []

    def append_attachment(
        self, conversation_id: str, filename: str, content_type: str, extracted_text: str,
    ) -> StoredAttachment:
        text = cap_text(extracted_text, max(0, config.ATTACHMENT_MAX_CHARS))
        with self._lock:
            self._ensure_active(conversation_id)
            count = sum(a.conversation_id == conversation_id for a in self._attachments)
            if count >= MAX_CONVERSATION_ATTACHMENTS:
                raise AttachmentLimitReached()
            att = StoredAttachment(
                id=self._next_attachment_id, conversation_id=conversation_id,
                filename=filename, content_type=content_type, extracted_text=text,
                created_at=datetime.now(UTC),
            )
            self._attachments.append(att)
            self._next_attachment_id += 1
            return att

    def attachments_for(self, conversation_id: str) -> list[StoredAttachment]:
        with self._lock:
            return [a for a in self._attachments if a.conversation_id == conversation_id]

    def attachment_summaries(self, conversation_id: str) -> list[Attachment]:
        return [attachment.summary() for attachment in self.attachments_for(conversation_id)]

    def claim_conversation(self, conversation_id: str, user_id: int) -> int:
        with self._lock:
            self._ensure_active(conversation_id)
            return self._owners.setdefault(conversation_id, user_id)

    def delete_owned(self, conversation_id: str, user_id: int) -> None:
        with self._lock:
            if self._owners.get(conversation_id) != user_id:
                return
            self._retired.add(conversation_id)
            del self._owners[conversation_id]
            self._strategies.pop(conversation_id, None)
            self._revisions.pop(conversation_id, None)
            self._rows[:] = [row for row in self._rows if row.conversation_id != conversation_id]
            self._attachments[:] = [row for row in self._attachments if row.conversation_id != conversation_id]

    def claim_conversation_strategy(
        self, conversation_id: str, *, strategy: str, manual_alias: str | None,
        catalog_revision: str,
    ) -> tuple[str, str | None]:
        with self._lock:
            self._ensure_active(conversation_id)
            self._revisions.setdefault(conversation_id, catalog_revision)
            return self._strategies.setdefault(conversation_id, (strategy, manual_alias))

    def conversation_strategy(self, conversation_id: str) -> tuple[str, str | None] | None:
        with self._lock:
            return self._strategies.get(conversation_id)

    def conversation_binding(
        self, conversation_id: str,
    ) -> tuple[str, str | None, str | None] | None:
        with self._lock:
            bound = self._strategies.get(conversation_id)
            return None if bound is None else (*bound, self._revisions.get(conversation_id))

    def rebind_conversation_strategy(
        self, conversation_id: str, *, strategy: str, manual_alias: str | None,
        catalog_revision: str, require_existing: bool = False,
    ) -> None:
        with self._lock:
            self._ensure_active(conversation_id)
            if require_existing and conversation_id not in self._owners:
                raise ConversationUnavailable
            self._strategies[conversation_id] = (strategy, manual_alias)
            self._revisions[conversation_id] = catalog_revision

    def owner_of(self, conversation_id: str) -> int | None:
        with self._lock:
            return self._owners.get(conversation_id)

    def has_content(self, conversation_id: str) -> bool:
        with self._lock:
            return any(r.conversation_id == conversation_id for r in self._rows) or any(
                a.conversation_id == conversation_id for a in self._attachments
            )


def _to_message(r: _Row) -> StoredMessage:
    return StoredMessage(
        id=r.id, role=MessageRole(r.role), content=r.content,
        mode=ChatMode(r.mode), created_at=r.created_at,
        # The cast is the honest description of a boundary a type checker can't
        # see through: these are raw JSONB dicts and pydantic validates/coerces
        # them into Suggestion on construction, raising if they don't fit.
        suggestions=cast("list[Suggestion] | None", r.suggestions),
    )


class PostgresMessageStore:
    """`chat.messages` in the corpus Postgres. One short-lived connection per
    operation: through the service's bounded gate when it is given one (`db`,
    1kg.1.5), opened and closed on the spot otherwise (CLIs, tests)."""

    def __init__(self, dsn: str | None = None, *, db: Database | None = None):
        self._given_dsn = dsn
        self._dsn = dsn or default_dsn()
        self._db = db

    def _connect(self):
        if self._db is not None:
            return self._db.connection()
        import psycopg

        return psycopg.connect(self._dsn)

    def ensure_schema(self) -> None:
        """Check — never change — that the database is at this build's schema.

        An operator's checkout is not the deployed image: applying whatever
        migrations it happens to hold, as a side effect of listing invites,
        would put unreviewed DDL into production. Only the service's startup
        and an explicit `python -m service.migrations migrate` change a schema;
        this raises `MigrationsPending` and says so. With no DSN of its own
        the runner chooses one, preferring the schema owner's."""
        migrate(self._given_dsn, mode=Mode.VERIFY)

    def append(
        self, conversation_id: str, mode: str, role: str, content: str,
        suggestions: list[dict[str, Any]] | None = None,
    ) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "INSERT INTO chat.messages (conversation_id, mode, role, content, suggestions) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (conversation_id, mode, role, content,
                 json.dumps(suggestions) if suggestions is not None else None),
            ).fetchone()
        return int(row[0])

    def append_exchange(
        self, conversation_id: str, mode: str, prompt: str, answer: str,
        suggestions: list[dict[str, Any]] | None = None,
    ) -> tuple[int, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "INSERT INTO chat.messages (conversation_id, mode, role, content, suggestions) "
                "VALUES (%s, %s, 'user', %s, NULL), (%s, %s, 'assistant', %s, %s) "
                "RETURNING role, id",
                (conversation_id, mode, prompt, conversation_id, mode, answer,
                 json.dumps(suggestions) if suggestions is not None else None),
            ).fetchall()
            ids = dict(rows)
            return int(ids["user"]), int(ids["assistant"])

    def recent(self, conversation_id: str, limit: int) -> list[StoredMessage]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, mode, role, content, suggestions, created_at FROM chat.messages "
                "WHERE conversation_id = %s ORDER BY created_at DESC, id DESC LIMIT %s",
                (conversation_id, limit),
            ).fetchall()
        # Query grabs the most recent N (DESC); display order is oldest-first.
        # psycopg deserializes jsonb to Python lists/dicts natively.
        return [
            StoredMessage(
                id=row[0], mode=ChatMode(row[1]), role=MessageRole(row[2]),
                content=row[3], suggestions=row[4], created_at=row[5],
            )
            for row in reversed(rows)
        ]

    def append_attachment(
        self, conversation_id: str, filename: str, content_type: str, extracted_text: str,
    ) -> StoredAttachment:
        text = cap_text(extracted_text, max(0, config.ATTACHMENT_MAX_CHARS))
        with self._connect() as conn:
            conn.isolation_level = IsolationLevel.READ_COMMITTED
            # Serialize competing uploads for this conversation. The next
            # statement sees attachments committed by the previous lock holder.
            parent = conn.execute(
                "SELECT 1 FROM chat.conversations WHERE conversation_id = %s FOR NO KEY UPDATE",
                (conversation_id,),
            ).fetchone()
            if parent is None:
                raise ConversationUnavailable
            at_limit = conn.execute(
                "SELECT 1 FROM chat.attachments WHERE conversation_id = %s OFFSET %s LIMIT 1",
                (conversation_id, MAX_CONVERSATION_ATTACHMENTS - 1),
            ).fetchone()
            if at_limit is not None:
                raise AttachmentLimitReached()
            row = conn.execute(
                "INSERT INTO chat.attachments (conversation_id, filename, content_type, extracted_text) "
                "VALUES (%s, %s, %s, %s) RETURNING id, created_at",
                (conversation_id, filename, content_type, text),
            ).fetchone()
        return StoredAttachment(
            id=row[0], conversation_id=conversation_id, filename=filename,
            content_type=content_type, extracted_text=text, created_at=row[1],
        )

    def attachments_for(self, conversation_id: str) -> list[StoredAttachment]:
        # Match the existing prefix of texts joined by two newlines, even for
        # oversized legacy rows. Keep all filenames for the attachment label.
        limit = max(0, config.ATTACHMENT_MAX_CHARS)
        with self._connect() as conn:
            rows = conn.execute(
                """
                WITH ordered AS (
                    SELECT id, filename, content_type, extracted_text, created_at,
                           coalesce(sum(char_length(extracted_text) + 2) OVER (
                               ORDER BY created_at, id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                           ), 0) AS preceding_chars
                    FROM chat.attachments WHERE conversation_id = %s
                )
                SELECT id, filename, content_type,
                       CASE WHEN preceding_chars < %s THEN left(extracted_text, (%s - preceding_chars)::integer)
                            ELSE '' END,
                       created_at
                FROM ordered ORDER BY created_at, id
                """,
                (conversation_id, limit, limit),
            ).fetchall()
        return [
            StoredAttachment(
                id=row[0], conversation_id=conversation_id, filename=row[1],
                content_type=row[2], extracted_text=row[3], created_at=row[4],
            )
            for row in rows
        ]

    def attachment_summaries(self, conversation_id: str) -> list[Attachment]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, filename, content_type, char_length(extracted_text), created_at "
                "FROM chat.attachments WHERE conversation_id = %s ORDER BY created_at, id",
                (conversation_id,),
            ).fetchall()
        return [
            Attachment(id=row[0], filename=row[1], content_type=row[2], chars=row[3], created_at=row[4])
            for row in rows
        ]

    def claim_conversation(self, conversation_id: str, user_id: int) -> int:
        """Record the owner on first use; return the owner (existing or new).
        INSERT ... ON CONFLICT DO NOTHING then SELECT returns whoever won."""
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO chat.conversations (conversation_id, user_id) VALUES (%s, %s) "
                    "ON CONFLICT (conversation_id) DO NOTHING",
                    (conversation_id, user_id),
                )
            except DatabaseError as exc:
                if exc.sqlstate != "GGC01":
                    raise
                raise ConversationUnavailable from None
            row = conn.execute(
                "SELECT user_id FROM chat.conversations WHERE conversation_id = %s",
                (conversation_id,),
            ).fetchone()
        if row is None:  # deletion committed after the ownership conflict
            raise ConversationUnavailable
        return row[0]

    def delete_owned(self, conversation_id: str, user_id: int) -> None:
        # The existing trigger retires campaign-linked rows. An explicit delete
        # retires a personal conversation too, in the transaction that cascades
        # its history, so a claim waiting on the old key cannot win afterward.
        with self._connect() as conn:
            conn.execute("SET LOCAL chat.retire_owned_conversation = 'on'")
            conn.execute(
                "DELETE FROM chat.conversations WHERE conversation_id = %s AND user_id = %s",
                (conversation_id, user_id),
            )

    def claim_conversation_strategy(
        self, conversation_id: str, *, strategy: str, manual_alias: str | None,
        catalog_revision: str,
    ) -> tuple[str, str | None]:
        """Atomically bind (strategy, manual_alias) on first use; return the
        WINNING values (this call's, or an earlier concurrent request's).

        `UPDATE ... WHERE selection_strategy IS NULL` is the first-writer-wins
        gate: only the request that finds it still unbound gets to set it, so
        two concurrent first messages can't each believe they won. Requires
        the conversation's ownership row to already exist (claim_conversation
        runs at authorization, earlier in the request than this). Campaign
        deletion can remove the row between those operations."""
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE chat.conversations "
                "SET selection_strategy = %s, manual_alias = %s, catalog_revision = %s "
                "WHERE conversation_id = %s AND selection_strategy IS NULL "
                "RETURNING selection_strategy, manual_alias",
                (strategy, manual_alias, catalog_revision, conversation_id),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT selection_strategy, manual_alias FROM chat.conversations "
                    "WHERE conversation_id = %s",
                    (conversation_id,),
                ).fetchone()
        if row is None:
            raise ConversationUnavailable
        return (row[0], row[1])

    def conversation_strategy(self, conversation_id: str) -> tuple[str, str | None] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT selection_strategy, manual_alias FROM chat.conversations "
                "WHERE conversation_id = %s",
                (conversation_id,),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return (row[0], row[1])

    def conversation_binding(
        self, conversation_id: str,
    ) -> tuple[str, str | None, str | None] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT selection_strategy, manual_alias, catalog_revision "
                "FROM chat.conversations WHERE conversation_id = %s",
                (conversation_id,),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return (row[0], row[1], row[2])

    def rebind_conversation_strategy(
        self, conversation_id: str, *, strategy: str, manual_alias: str | None,
        catalog_revision: str, require_existing: bool = False,
    ) -> None:
        """Overwrite an existing binding outright — no `WHERE ... IS NULL`
        gate, because the caller (j9w's retirement heal) is deliberately
        replacing a binding that already exists."""
        with self._connect() as conn:
            updated = conn.execute(
                "UPDATE chat.conversations "
                "SET selection_strategy = %s, manual_alias = %s, catalog_revision = %s "
                "WHERE conversation_id = %s",
                (strategy, manual_alias, catalog_revision, conversation_id),
            )
            if require_existing and not updated.rowcount:
                raise ConversationUnavailable

    def owner_of(self, conversation_id: str) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT user_id FROM chat.conversations WHERE conversation_id = %s",
                (conversation_id,),
            ).fetchone()
        return row[0] if row is not None else None

    def has_content(self, conversation_id: str) -> bool:
        """Does this conversation hold any message or attachment?

        Lets a READ decide whether a conversation is worth claiming. An empty id
        has nothing to protect and nothing to leak, so it must NOT get an
        ownership row — otherwise any authenticated caller could fill
        chat.conversations with arbitrary ids just by issuing GETs."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT EXISTS ("
                "  SELECT 1 FROM chat.messages WHERE conversation_id = %s"
                "  UNION ALL"
                "  SELECT 1 FROM chat.attachments WHERE conversation_id = %s"
                ")",
                (conversation_id, conversation_id),
            ).fetchone()
        return bool(row[0])
