"""
Message-history tests (channel-chats CP-A) — TestClient with a fake RagService
and the in-memory MessageStore; no DB, no LLM.

Pins the persistence contract: POST /chat with a conversation_id stores the
user and assistant turns; GET /conversations/{id}/messages returns the most
recent HISTORY_LIMIT of them oldest-first; persistence failures never fail the
chat answer.

Run from repo root:
    uv run --with '.[test]' python -m pytest service/tests/test_history.py -q
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from service.app import app, get_message_store, get_service
from service.history import ConversationUnavailable, InMemoryMessageStore
from service.models import ChatMode, ChatResponse, Source

_GROUNDED = ChatResponse(
    answer="A basilisk petrifies with its gaze [1].",
    sources=[Source(book="mm-5e", section="Stat Block", entity="Basilisk", page=12,
                    snippet="Armor Class 15 ...")],
    answerable=True,
    mode=ChatMode.sage,
    conversation_id=None,
)


class _FakeService:
    def __init__(self, response): self._r = response
    def answer(self, prompt, mode="sage", conversation_id=None,
               attachment_context=None, attachment_label=None):
        return ChatResponse(
            answer=self._r.answer, sources=self._r.sources,
            answerable=self._r.answerable, mode=ChatMode(mode),
            conversation_id=conversation_id, suggestions=self._r.suggestions,
        )


def _client(store, response=_GROUNDED):
    app.dependency_overrides[get_service] = lambda: _FakeService(response)
    app.dependency_overrides[get_message_store] = lambda: store
    return TestClient(app)


class _ExplodingStore:
    """MessageStore whose PERSISTENCE always raises — writes/reads of content are
    best-effort and must never fail an answer.

    Authorization (`owner_of` / `claim_conversation`) deliberately still works
    here: that path is NOT best-effort — it fails closed with a 503 — and is
    covered by test_conversation_ownership.py. Mixing the two into one fake would
    make this test assert the wrong thing. `claim_conversation_strategy` (b8o.2)
    joins this group for the same reason: it's a fail-closed pre-generation
    gate (409 on mismatch), not best-effort persistence.
    """

    def __init__(self):
        self._owners: dict[str, int] = {}
        self._strategies: dict[str, tuple[str, str | None]] = {}

    def append(self, conversation_id, mode, role, content, suggestions=None):
        raise RuntimeError("disk on fire")

    def recent(self, conversation_id, limit):
        return []

    def attachments_for(self, conversation_id):
        raise RuntimeError("disk on fire")

    def owner_of(self, conversation_id):
        return self._owners.get(conversation_id)

    def claim_conversation(self, conversation_id, user_id):
        return self._owners.setdefault(conversation_id, user_id)

    def claim_conversation_strategy(self, conversation_id, *, strategy, manual_alias, catalog_revision):
        del catalog_revision
        return self._strategies.setdefault(conversation_id, (strategy, manual_alias))

    def conversation_strategy(self, conversation_id):
        return self._strategies.get(conversation_id)

    def conversation_binding(self, conversation_id):
        bound = self._strategies.get(conversation_id)
        return None if bound is None else (*bound, None)

    def rebind_conversation_strategy(
        self, conversation_id, *, strategy, manual_alias, catalog_revision, require_existing=False,
    ):
        del catalog_revision
        if require_existing and conversation_id not in self._owners:
            raise ConversationUnavailable
        self._strategies[conversation_id] = (strategy, manual_alias)

    def has_content(self, conversation_id):
        return False


def test_history_limit_caps_get_keeping_most_recent(monkeypatch):
    """GET returns at most HISTORY_LIMIT messages — the most recent, oldest-first."""
    import config

    store = InMemoryMessageStore()
    for i in range(7):
        store.append("conv-1", "sage", "user", f"msg-{i}")
    monkeypatch.setattr(config, "HISTORY_LIMIT", 4)
    c = _client(store)
    try:
        msgs = c.get("/conversations/conv-1/messages").json()["messages"]
        assert [m["content"] for m in msgs] == ["msg-3", "msg-4", "msg-5", "msg-6"]
    finally:
        app.dependency_overrides.clear()


def test_client_limit_param_honored_but_capped(monkeypatch):
    """?limit= may shrink the window, never grow it past HISTORY_LIMIT."""
    import config

    store = InMemoryMessageStore()
    for i in range(7):
        store.append("conv-1", "sage", "user", f"msg-{i}")
    monkeypatch.setattr(config, "HISTORY_LIMIT", 4)
    c = _client(store)
    try:
        msgs = c.get("/conversations/conv-1/messages?limit=2").json()["messages"]
        assert [m["content"] for m in msgs] == ["msg-5", "msg-6"]
        msgs = c.get("/conversations/conv-1/messages?limit=999").json()["messages"]
        assert len(msgs) == 4
    finally:
        app.dependency_overrides.clear()


def test_chat_without_conversation_id_now_mints_one_and_stores_under_it():
    """INVERTED by x5bz.3.2 — this used to assert "stores nothing".

    That was right while conversation_id was a pass-through stub: with no
    conversation there was nothing to store under. But persistence, ownership
    and the daily cap all came to read a `None` as "skip me", and a turn nobody
    persists is a turn the cap (x5bz.3.3) cannot count — so omitting one field
    bought an authenticated caller uncounted LLM calls.

    The server mints an id now. Storing nothing is no longer the contract;
    storing under a server-supplied conversation is.
    """
    store = InMemoryMessageStore()
    c = _client(store)
    try:
        r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert r.status_code == 200

        minted = r.json()["conversation_id"]
        assert minted, "the server must return the id it minted"
        assert [m.role for m in store.recent(minted, 50)] == ["user", "assistant"]
        assert store.recent("conv-1", 50) == [], "and not under some other id"
    finally:
        app.dependency_overrides.clear()


def test_store_failure_never_fails_the_answer():
    """Behavior 3: append raising still yields 200 with the answer."""
    c = _client(_ExplodingStore())
    try:
        r = c.post("/chat", json={
            "prompt": "What is a Basilisk?", "conversation_id": "conv-1",
        })
        assert r.status_code == 200
        assert "basilisk" in r.json()["answer"].lower()
    finally:
        app.dependency_overrides.clear()


def test_get_messages_without_store_503():
    """History endpoint hard-fails when the store is down; /chat does not."""
    c = _client(None)
    try:
        assert c.get("/conversations/conv-1/messages").status_code == 503
        assert c.post("/chat", json={"prompt": "x", "conversation_id": "c"}).status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_conversations_are_isolated():
    store = InMemoryMessageStore()
    c = _client(store)
    try:
        c.post("/chat", json={"prompt": "about spells", "mode": "spell", "conversation_id": "conv-a"})
        c.post("/chat", json={"prompt": "about rules", "mode": "rules", "conversation_id": "conv-b"})
        a = c.get("/conversations/conv-a/messages").json()["messages"]
        b = c.get("/conversations/conv-b/messages").json()["messages"]
        assert [m["content"] for m in a][0] == "about spells"
        assert [m["content"] for m in b][0] == "about rules"
        assert all(m["mode"] == "spell" for m in a)
        assert all(m["mode"] == "rules" for m in b)
    finally:
        app.dependency_overrides.clear()


def test_chat_persists_turns_and_get_returns_them_oldest_first():
    """Tracer bullet: one exchange round-trips through POST /chat + GET."""
    store = InMemoryMessageStore()
    c = _client(store)
    try:
        r = c.post("/chat", json={
            "prompt": "What is a Basilisk?", "mode": "sage",
            "conversation_id": "conv-1",
        })
        assert r.status_code == 200

        r = c.get("/conversations/conv-1/messages")
        assert r.status_code == 200
        body = r.json()
        assert body["conversation_id"] == "conv-1"
        msgs = body["messages"]
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        assert msgs[0]["content"] == "What is a Basilisk?"
        assert "basilisk" in msgs[1]["content"].lower()
        assert all(m["mode"] == "sage" for m in msgs)
    finally:
        app.dependency_overrides.clear()


def test_assistant_suggestions_persist_and_recall():
    """Spell-mode suggestions ride along with the assistant turn (CP-C)."""
    from service.models import Suggestion, SuggestionStyle

    suggestions = [
        Suggestion(style=SuggestionStyle.practical, text="Clear a room."),
        Suggestion(style=SuggestionStyle.roleplay, text="Light the beacon."),
        Suggestion(style=SuggestionStyle.wacky, text="Roast a feast."),
    ]
    spell_response = ChatResponse(
        answer="Fireball: 8d6 fire damage [1].", sources=[], answerable=True,
        mode=ChatMode.spell, conversation_id=None, suggestions=suggestions,
    )
    store = InMemoryMessageStore()
    c = _client(store, response=spell_response)
    try:
        r = c.post("/chat", json={
            "prompt": "What does Fireball do?", "mode": "spell",
            "conversation_id": "conv-1",
        })
        assert r.status_code == 200
        assert [s["style"] for s in r.json()["suggestions"]] == ["practical", "roleplay", "wacky"]

        msgs = c.get("/conversations/conv-1/messages").json()["messages"]
        assert msgs[0]["suggestions"] is None                       # user turn
        assert [s["style"] for s in msgs[1]["suggestions"]] == [    # assistant turn
            "practical", "roleplay", "wacky",
        ]
    finally:
        app.dependency_overrides.clear()


def test_no_message_store_counts_the_day() -> None:
    """The pilot day's count moved to the usage ledger (agent-forge-harness-u2uj):
    `MessageStore` no longer has a way to count anything, on the Protocol or on
    either implementation, so a reintroduced `calls_today` fails here."""
    from service.history import InMemoryMessageStore as _InMemory
    from service.history import MessageStore as _Protocol
    from service.history import PostgresMessageStore as _Postgres

    for cls in (_Protocol, _InMemory, _Postgres):
        assert not hasattr(cls, "calls_today"), cls


def test_memory_store_deletion_is_owner_scoped_and_rejects_delayed_writes() -> None:
    store = InMemoryMessageStore()
    store.claim_conversation("erased", 1)
    store.claim_conversation("kept", 2)
    message_id = store.append("erased", "sage", "user", "private text")
    attachment = store.append_attachment("erased", "private.txt", "text/plain", "private text")
    store.claim_conversation_strategy("erased", strategy="auto", manual_alias=None, catalog_revision="current")
    store.delete_owned("erased", 2)
    assert store.owner_of("erased") == 1
    store.delete_owned("erased", 1)
    store.delete_owned("erased", 1)
    assert (store.owner_of("erased"), store.owner_of("kept")) == (None, 2)
    assert (store.recent("erased", 10), store.attachments_for("erased"), store.conversation_binding("erased")) == (
        [], [], None,
    )
    with pytest.raises(ConversationUnavailable):
        store.claim_conversation("erased", 1)
    with pytest.raises(ConversationUnavailable):
        store.append_exchange("erased", "sage", "old prompt", "late reply")
    with pytest.raises(ConversationUnavailable):
        store.append_attachment("erased", "late.txt", "text/plain", "private text")
    kept_message_id = store.append("kept", "sage", "user", "kept")
    assert message_id is not None and kept_message_id is not None and kept_message_id > message_id
    assert store.append_attachment("kept", "kept.txt", "text/plain", "kept").id > attachment.id
