"""Graph/RagService wiring tests for conversation memory and retrieval query.

Reuse the existing stage fakes from test_graph.py / test_service.py, extended
only to record the prompt each stage received. Pin that retrieval stages read
the enriched retrieval query, generation reads the raw prompt plus the memory
envelope, structured spell calls never receive memory, and the default stateless
path is unchanged (including the invoke dict handed to the compiled graph).
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from service.graph import build_rag_graph
from service.memory import MEMORY_POLICY, MemoryEnvelope, MemoryTurn, render_memory_block
from service.models import REFUSAL
from service.rag import RagService
from service.tests.test_graph import (
    _SPELL_ANSWER,
    _SPELL_CONTENT_JSON,
    _SUGG_JSON,
    _FakeRetriever,
    _FakeSecondary,
    _result,
    _result_with_ctypes,
    _ReversingReranker,
)


class _RecordingLLM:
    """Existing LangChain-shaped fake contract, recording every call's messages."""

    def __init__(self, texts: list[str]):
        self.texts = list(texts)
        self.calls: list[list[Any]] = []

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        self.calls.append(list(input))
        index = min(len(self.calls) - 1, len(self.texts) - 1)
        return AIMessage(content=self.texts[index])


class _RecordingRetriever(_FakeRetriever):
    def __init__(self, result: Any):
        super().__init__(result)
        self.embed_prompts: list[str] = []
        self.analyze_prompts: list[str] = []
        self.search_prompts: list[str] = []

    def embed(self, prompt: str) -> list[float]:
        self.embed_prompts.append(prompt)
        return super().embed(prompt)

    def analyze(self, prompt: str) -> tuple[set[str], set[str], set[str]]:
        self.analyze_prompts.append(prompt)
        return super().analyze(prompt)

    def search(self, emb, prompt, k, classes, entities, content_types, book_slugs):
        self.search_prompts.append(prompt)
        return super().search(emb, prompt, k, classes, entities, content_types, book_slugs)


class _RecordingReranker(_ReversingReranker):
    def __init__(self) -> None:
        super().__init__()
        self.queries: list[str] = []

    def rerank(self, query: str, texts: list[str]) -> list[int]:
        self.queries.append(query)
        return super().rerank(query, texts)


class _RecordingSecondary(_FakeSecondary):
    def __init__(self, result: Any = None) -> None:
        super().__init__(result)
        self.prompts: list[str] = []

    def retrieve(self, prompt: str, k: int = 5) -> Any:
        self.prompts.append(prompt)
        return super().retrieve(prompt, k)


class _SpyGraph:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.inputs: list[dict[str, Any]] = []

    def invoke(self, graph_input: dict[str, Any], config: Any = None) -> Any:
        self.inputs.append(dict(graph_input))
        return self.inner.invoke(graph_input, config=config)


def _envelope() -> MemoryEnvelope:
    return MemoryEnvelope(
        recent_turns=(
            MemoryTurn(
                user_text="What is Fireball?",
                assistant_text="Fireball is a 3rd-level spell dealing 8d6 fire damage [1].",
                mode="sage",
            ),
        ),
        estimated_tokens=30,
    )


_PROMPT = "What about its range?"
_HINT = "Fireball is a 3rd-level spell dealing 8d6 fire damage."
_QUERY = f"{_PROMPT}\n\nEarlier in this conversation: {_HINT}"


def test_sage_retrieval_uses_query_but_generation_uses_raw_prompt_and_memory() -> None:
    retriever = _RecordingRetriever(_result(answerable=True))
    llm = _RecordingLLM(["It has a range of 150 feet [1]."])
    svc = RagService(retriever=retriever, llm_client=llm)
    memory = _envelope()
    svc.answer(_PROMPT, mode="sage", retrieval_query=_QUERY, memory=memory)

    assert retriever.embed_prompts == [_QUERY]
    assert retriever.analyze_prompts == [_QUERY]
    assert retriever.search_prompts == [_QUERY]
    assert len(llm.calls) == 1
    messages = llm.calls[0]
    assert [type(m) for m in messages] == [SystemMessage, HumanMessage, HumanMessage]
    assert messages[0].content.endswith(MEMORY_POLICY)
    assert messages[1].content == render_memory_block(memory)
    assert f"Question: {_PROMPT}" in messages[2].content
    assert _HINT not in messages[2].content


def test_gm_secondary_and_rerank_also_use_retrieval_query() -> None:
    retriever = _RecordingRetriever(_result_with_ctypes({"rule"}))
    llm = _RecordingLLM(["A tavern brews trouble [1]."])
    secondary = _RecordingSecondary()
    reranker = _RecordingReranker()
    svc = RagService(
        retriever=retriever, llm_client=llm,
        secondary_retriever=secondary, reranker=reranker,
    )
    memory = _envelope()
    svc.answer(_PROMPT, mode="gm", retrieval_query=_QUERY, memory=memory)

    assert retriever.embed_prompts == [_QUERY]
    assert retriever.analyze_prompts == [_QUERY]
    assert retriever.search_prompts == [_QUERY]
    assert secondary.prompts == [_QUERY]
    assert reranker.queries == [_QUERY]
    messages = llm.calls[-1]
    assert f"Question: {_PROMPT}" in messages[-1].content
    assert _HINT not in messages[-1].content
    assert messages[1].content == render_memory_block(memory)


def test_default_call_is_stateless_and_invoke_dict_has_no_memory_keys() -> None:
    prompt = "What is a Froghemoth?"
    retriever = _RecordingRetriever(_result(answerable=True))
    llm = _RecordingLLM(["Froghemoths lurk in swamps [1]."])
    svc = RagService(retriever=retriever, llm_client=llm)
    spy = _SpyGraph(build_rag_graph(svc))
    svc._graph = spy

    svc.answer(prompt, mode="sage")

    assert retriever.embed_prompts == [prompt]
    assert retriever.analyze_prompts == [prompt]
    assert retriever.search_prompts == [prompt]
    assert len(llm.calls) == 1
    assert [type(m) for m in llm.calls[0]] == [SystemMessage, HumanMessage]
    assert MEMORY_POLICY not in llm.calls[0][0].content
    assert len(spy.inputs) == 1
    assert "memory" not in spy.inputs[0]
    assert "retrieval_query" not in spy.inputs[0]


def test_spell_suggestions_and_structuring_calls_receive_no_memory() -> None:
    retriever = _RecordingRetriever(_result(answerable=True))
    llm = _RecordingLLM([_SPELL_ANSWER, _SUGG_JSON, _SPELL_CONTENT_JSON])
    svc = RagService(retriever=retriever, llm_client=llm)
    memory = MemoryEnvelope(
        recent_turns=(
            MemoryTurn(user_text="Tell me about Fireball", assistant_text="It is a spell [1].", mode="spell"),
        ),
        estimated_tokens=20,
    )
    svc.answer("What does Fireball do?", mode="spell", memory=memory)

    assert len(llm.calls) == 3
    answer_messages = llm.calls[0]
    assert answer_messages[1].content == render_memory_block(memory)
    for call in llm.calls[1:]:
        for message in call:
            assert "memory_context" not in message.content
            assert MEMORY_POLICY not in message.content
            assert render_memory_block(memory) not in message.content


def test_empty_prompt_with_retrieval_query_still_refuses_without_calls() -> None:
    retriever = _RecordingRetriever(_result(answerable=True))
    llm = _RecordingLLM(["should not run"])
    svc = RagService(retriever=retriever, llm_client=llm)

    resp = svc.answer("   ", mode="sage", retrieval_query=_QUERY, memory=_envelope())

    assert resp.answer == REFUSAL
    assert retriever.calls == 0
    assert llm.calls == []
