"""
RagService — thin invoke wrapper around the pipeline graph (service/graph.py).

The whole request pipeline — pre-flight, retrieval stages, grounding gate,
generation, citations — runs as the LangGraph graph; `answer()` builds the
trace config, invokes it, and maps the final state to a ChatResponse.
Stateless per call. The retriever (vocab loaded once), optional reranker,
LLM client, and secondary retriever are injected so the FastAPI app can build
them at startup and tests can fake them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol, overload

from ingestion.retrieval import RagRetriever, RetrievalResult, RetrievedChunk

from .evidence import EvidenceAttempt
from .generate import DEFAULT_MODEL, LLMClient
from .memory import MemoryEnvelope

# Canonical home is service/models.py (response-contract constant); re-exported
# here so existing importers (ingestion/eval_answers.py, tests) keep resolving.
from .models import REFUSAL as REFUSAL  # noqa: F401
from .models import ChatMode, ChatResponse, ResponsePreferences
from .providers import ProviderClientFactory

log = logging.getLogger(__name__)

# Mode → retrieval scope mapping lives in the canonical leaf module
# `ingestion/scope.py` (`scope_for_mode`); the retriever applies it. The service
# does not scope directly, so it no longer carries its own copy.

# ---------------------------------------------------------------------------
# Secondary retriever seam (stubbed now; drop-in for a future world corpus)
# ---------------------------------------------------------------------------

@dataclass
class SecondaryResult:
    """Minimal result type returned by a secondary retriever."""
    chunks: list[RetrievedChunk] = field(default_factory=list)
    full_texts: dict[str, str] = field(default_factory=dict)
    book_by_id: dict[str, str] = field(default_factory=dict)
    answerable: bool = False


class SecondaryRetriever(Protocol):
    """Protocol for a secondary (world/campaign) corpus retriever."""
    def retrieve(self, prompt: str, k: int = 5) -> SecondaryResult: ...  # pragma: no cover


class StubSecondaryRetriever:
    """No-op stub — always returns empty results.

    Replace with a real SecondaryRetriever when the world corpus is built.
    """

    def retrieve(self, prompt: str, k: int = 5) -> SecondaryResult:
        return SecondaryResult()


@dataclass(frozen=True)
class AnswerOutcome:
    """One turn's response, the full chunk texts the LLM saw, and the
    retrieval stages that degraded on the way (internal; never serialized)."""
    response: ChatResponse
    contexts: list[str]
    attempts: tuple[EvidenceAttempt, ...]


# ---------------------------------------------------------------------------
# RagService
# ---------------------------------------------------------------------------

class RagService:
    def __init__(
        self, retriever=None, *, reranker=None, dsn: str | None = None,
        model: str = DEFAULT_MODEL, llm_client: LLMClient | None = None,
        factory: ProviderClientFactory | None = None,
        secondary_retriever=None,
        connect=None,
        additive_evidence: bool = False,
    ):
        # `connect`: the service's gated connection factory (service/db.py).
        self.retriever = retriever or RagRetriever(dsn, connect=connect)
        self.reranker = reranker
        self.model = model
        # ProviderClientFactory is the only path generation reads a client
        # through (b8o.1) — `llm_client` is a convenience that seeds the
        # factory for this one alias; there is deliberately no `self.llm_client`
        # attribute left for a caller to read directly (see
        # service/tests/test_service.py::test_llm_client_is_not_a_readable_attribute).
        self.factory = factory or ProviderClientFactory(
            client_builders={model: llm_client} if llm_client is not None else None,
        )
        self.secondary = secondary_retriever or StubSecondaryRetriever()
        self.additive_evidence = additive_evidence
        self._graph: Any = None  # compiled LangGraph pipeline (lazy; see _compiled_graph)

    def _merge_results(
        self, primary: RetrievalResult, secondary: SecondaryResult,
    ) -> RetrievalResult:
        """Merge primary + secondary chunks; primary chunks take precedence.

        Deduplication by chunk_id. When secondary is empty (stub), primary is
        returned unchanged.
        """
        if not secondary.chunks:
            return primary

        primary_ids = {c.chunk_id for c in primary.chunks}
        extra_chunks = [c for c in secondary.chunks if c.chunk_id not in primary_ids]
        merged_chunks = primary.chunks + extra_chunks
        # Primary wins on key collision
        merged_texts = {**secondary.full_texts, **primary.full_texts}
        merged_books = {**secondary.book_by_id, **primary.book_by_id}
        return RetrievalResult(
            chunks=merged_chunks,
            full_texts=merged_texts,
            top1_distance=primary.top1_distance,
            answerable=primary.answerable or secondary.answerable,
            book_by_id=merged_books,
            matched_classes=primary.matched_classes,
            matched_entities=primary.matched_entities,
            matched_content_types=primary.matched_content_types,
        )

    @overload
    def answer(
        self, prompt: str, mode: str = "sage", conversation_id: str | None = None,
        attachment_context: str | None = None, attachment_label: str | None = None,
        *, preferences: ResponsePreferences | None = None,
    ) -> ChatResponse: ...

    @overload
    def answer(
        self, prompt: str, mode: str = "sage", conversation_id: str | None = None,
        attachment_context: str | None = None, attachment_label: str | None = None,
        *, preferences: ResponsePreferences | None = None,
        memory: MemoryEnvelope | None = None,
        retrieval_query: str | None = None,
    ) -> ChatResponse: ...

    def answer(
        self, prompt: str, mode: str = "sage", conversation_id: str | None = None,
        attachment_context: str | None = None, attachment_label: str | None = None,
        *, preferences: ResponsePreferences | None = None,
        memory: MemoryEnvelope | None = None,
        retrieval_query: str | None = None,
    ) -> ChatResponse:
        from .tracing import local_evaluation_tracing

        # The ordinary chat entry stays private even inside an embedding caller's eval scope.
        with local_evaluation_tracing(has_score_client=False):
            resp, _ = self.answer_with_contexts(
                prompt, mode=mode, conversation_id=conversation_id,
                attachment_context=attachment_context, attachment_label=attachment_label,
                preferences=preferences,
                memory=memory, retrieval_query=retrieval_query,
            )
        return resp

    def answer_with_contexts(
        self, prompt: str, mode: str = "sage", conversation_id: str | None = None,
        attachment_context: str | None = None, attachment_label: str | None = None,
        *, preferences: ResponsePreferences | None = None,
        memory: MemoryEnvelope | None = None,
        retrieval_query: str | None = None,
    ) -> tuple[ChatResponse, list[str]]:
        """`answer_with_evidence`'s response and contexts (the eval consumers' pair)."""
        outcome = self.answer_with_evidence(
            prompt, mode=mode, conversation_id=conversation_id,
            attachment_context=attachment_context, attachment_label=attachment_label,
            preferences=preferences,
            memory=memory, retrieval_query=retrieval_query,
        )
        return outcome.response, outcome.contexts

    def answer_with_evidence(
        self, prompt: str, mode: str = "sage", conversation_id: str | None = None,
        attachment_context: str | None = None, attachment_label: str | None = None,
        *, preferences: ResponsePreferences | None = None,
        memory: MemoryEnvelope | None = None,
        retrieval_query: str | None = None,
    ) -> AnswerOutcome:
        """Like `answer`, but also returns the full retrieved chunk texts the
        generation context was built from (empty on any refuse path — the LLM
        saw nothing). Eval consumers (Ragas `contexts`, zgm) need the full
        texts, not the truncated display snippets on `ChatResponse.sources`.

        The WHOLE pipeline runs as the LangGraph graph — pre-flight included
        (1em.2): the graph's preflight node raises ValueError on an unknown
        mode before retrieval and routes empty prompts to refuse. This method
        is invoke + response mapping only. Content tracing requires an explicitly
        opted-in local evaluation (see tracing.py).

        `attempts` are the retrieval stages that degraded (xiu.2.3), each
        logged here once, content-free: the class, never the message.
        """
        from . import usage_capture
        from .generate import context_texts
        from .tracing import build_trace_config, private_model_tracing

        config = build_trace_config(model=self.model, mode=mode) or None
        # yje.5.1.1: hand the live turn's usage-capture operation to the graph
        # through the run config — the same channel the Langfuse callbacks
        # already use, and explicit rather than relying on LangGraph's executor
        # to copy a context variable across the GM fan-out. Returns `config`
        # untouched when no turn is in flight, so an untraced direct call still
        # invokes with `config=None` exactly as before.
        config = usage_capture.run_config_with_operation(config)
        graph_input: dict[str, Any] = {
            "prompt": prompt, "mode": mode,
            "attachment_context": attachment_context, "attachment_label": attachment_label,
            "additive_evidence": self.additive_evidence,
            "preferences": preferences,
        }
        # Only set when present so the default stateless invoke dict (and every
        # fake graph that asserts on it) stays byte-identical.
        if memory is not None:
            graph_input["memory"] = memory
        if retrieval_query is not None:
            graph_input["retrieval_query"] = retrieval_query
        with private_model_tracing():
            final = self._compiled_graph().invoke(graph_input, config=config)
        # Past a successful invoke the mode is guaranteed valid.
        resp = ChatResponse(
            answer=final["answer"], sources=final["sources"],
            answerable=final["answerable"],
            mode=ChatMode(mode), conversation_id=conversation_id,
            suggestions=final.get("suggestions"),
            spell_content=final.get("spell_content"),
            stat_block=final.get("stat_block"),
        )
        # Only the generate route built an LLM context; the preflight refuse
        # path never even produced a retrieval result.
        contexts: list[str] = []
        if final.get("route") == "generate" and final.get("result") is not None:
            contexts = context_texts(final["result"])
        attempts = tuple(final.get("attempts") or ())
        for attempt in attempts:
            log.warning(
                "retrieval stage degraded (mode=%s, source=%s, stage=%s, outcome=%s, error=%s)",
                mode, attempt.source_kind, attempt.stage, attempt.outcome, attempt.error_class,
            )
        return AnswerOutcome(resp, contexts, attempts)

    def _compiled_graph(self):
        """Lazily build + cache the pipeline graph (langgraph imported on first use
        so constructing a RagService stays cheap)."""
        if self._graph is None:
            from .graph import build_rag_graph

            self._graph = build_rag_graph(self)
        return self._graph
