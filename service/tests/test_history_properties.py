"""Property-based tests for the in-memory message store's ordering and limits.

The in-memory store is the twin the tests and dev/E2E stack use, so its
`recent()` must match the Postgres store's SQL LIMIT semantics, including
the empty result for a zero limit.
"""

from __future__ import annotations

from hypothesis import example, given
from hypothesis import strategies as st

from service.history import InMemoryMessageStore

CONVERSATIONS = ["c1", "c2", "c3"]
ROLES = ["user", "assistant"]


@given(
    events=st.lists(
        st.tuples(
            st.sampled_from(CONVERSATIONS),
            st.sampled_from(ROLES),
            st.text(max_size=12),
        ),
        max_size=12,
    ),
    limit=st.integers(0, 12),
)
@example(events=[("c1", "user", "hello"), ("c1", "assistant", "hi")], limit=0)
@example(events=[("c1", "user", "only")], limit=0)
def test_recent_is_the_suffix_of_the_conversation(
    events: list[tuple[str, str, str]], limit: int,
) -> None:
    store = InMemoryMessageStore()
    model: list[tuple[str, str, str]] = []
    for conversation_id, role, content in events:
        store.append(conversation_id, "sage", role, content)
        model.append((conversation_id, role, content))

    for conversation in CONVERSATIONS:
        conversation_model = [
            (role, content)
            for conv, role, content in model
            if conv == conversation
        ]
        k = min(limit, len(conversation_model))
        expected = conversation_model[len(conversation_model) - k:]
        actual = [
            (message.role, message.content)
            for message in store.recent(conversation, limit)
        ]
        assert actual == expected


@given(
    events=st.lists(
        st.tuples(
            st.sampled_from(CONVERSATIONS),
            st.sampled_from(ROLES),
            st.text(max_size=12),
        ),
        max_size=12,
    ),
    conversation=st.sampled_from(CONVERSATIONS),
    limit=st.integers(0, 12),
)
@example(events=[("c1", "user", "hello")], conversation="c1", limit=0)
def test_recent_is_isolated_and_bounded(
    events: list[tuple[str, str, str]], conversation: str, limit: int,
) -> None:
    store = InMemoryMessageStore()
    ids_by_conversation: dict[str, set[int]] = {conv: set() for conv in CONVERSATIONS}
    for conv, role, content in events:
        message_id = store.append(conv, "sage", role, content)
        assert message_id is not None
        ids_by_conversation[conv].add(message_id)

    messages = store.recent(conversation, limit)
    assert len(messages) <= limit
    for message in messages:
        assert message.id in ids_by_conversation[conversation]


@given(
    events=st.lists(
        st.tuples(
            st.sampled_from(CONVERSATIONS),
            st.sampled_from(ROLES),
            st.text(max_size=12),
        ),
        max_size=12,
    ),
    conversation=st.sampled_from(CONVERSATIONS),
    prompt=st.text(max_size=12),
    answer=st.text(max_size=12),
)
def test_append_exchange_adds_user_then_assistant_with_consecutive_ids(
    events: list[tuple[str, str, str]], conversation: str, prompt: str, answer: str,
) -> None:
    store = InMemoryMessageStore()
    before = 0
    for conv, role, content in events:
        store.append(conv, "sage", role, content)
        if conv == conversation:
            before += 1

    first_id, second_id = store.append_exchange(conversation, "sage", prompt, answer)

    assert second_id == first_id + 1
    messages = store.recent(conversation, 50)
    assert len(messages) == before + 2
    assert [(message.id, message.role, message.content) for message in messages[-2:]] == [
        (first_id, "user", prompt),
        (second_id, "assistant", answer),
    ]
