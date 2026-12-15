"""
LangGraph orchestration of the RAG pipeline (ziw.2 foundation; 1em unification).

Models the FULL request pipeline as a graph — pre-flight checks and every
retrieval stage included, so `RagService.answer` is just invoke + response
mapping. Each stage can be traced during a synthetic local evaluation:

    START -> preflight --(empty prompt)---------------------------> refuse -> END
                | (valid)
                v
             embed -> extract_hints -> scope -> search -> fetch_texts
                                          |                   |
                                (gm) secondary      (reranker ∧ prose)? rerank
                                          :                   v
                                          :.....(by state)> merge
                                                              v
                                          gate --(refuse)--> refuse -> END
                                             \\--(generate)--> generate -> cite -> END

`preflight` validates the mode (raises ValueError for unknown modes, matching
the old service-layer contract) and routes empty/whitespace prompts straight to
`refuse` without spending retrieval or an LLM call. The retrieval stages call
`RagRetriever`'s granular stage methods (1em.3); `rerank` runs only when a
reranker is configured AND the query's content types are prose-like
(`should_rerank`, the bo4 gate). In GM mode, `scope` FANS OUT to the secondary
(world/campaign) corpus in parallel with the primary search branch (1em.4);
the branches join BY STATE at `merge` (primary chunks first, deduped — the
stub secondary is a no-op). `gate` is the grounding gate as a first-class
node; `cite` builds the Sources list apart from `generate` so answer
generation and citation assembly trace separately. The LLM flows through
`generate_answer` (`langchain-openai` `ChatOpenAI` or an injected fake);
The evaluation-only Langfuse callback attaches via the run config passed to
`invoke`. Authenticated chat uses bounded metrics and provider-attempt accounting.
Retrieval stages read `state["retrieval_query"]` when set (a follow-up's query
enriched with a bounded prior-turn hint) and fall back to `state["prompt"]`;
generation and the empty-prompt check always use the raw prompt. `state["memory"]`
carries the budgeted recent-turn envelope into answer generation only — never into
spell suggestions, structuring calls, or retrieval evidence.
"""

from __future__ import annotations

import logging
import operator
from collections.abc import Hashable
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

# Runtime import (not TYPE_CHECKING): `add_node` resolves each node's type hints.
from langchain_core.runnables import RunnableConfig

from config import CONTEXT_TOP_N, SNIPPET_MAX, TOP_K
from ingestion.rerank import should_rerank
from ingestion.retrieval import RetrievalResult, RetrievedChunk, assemble_result
from ingestion.scope import scope_for_mode

from . import usage_capture
from .attachments import cap_text

# Runtime imports (not TYPE_CHECKING): GraphState's `attempts` annotation is
# resolved when LangGraph builds the state schema, reducer included.
from .evidence import (
    CORPUS_DB_FAULTS,
    EMBED_FAULTS,
    SECONDARY_FAULTS,
    SECONDARY_NEVER_TYPED,
    SHARED_INFRA_FAULTS,
    EvidenceAttempt,
    RerankOrderInvalid,
    RetrievalStage,
    RetrievalStageError,
    attempt_for_fault,
    first_lost_evidence,
)
from .generate import (
    _looks_like_statblock,
    assemble_context,
    build_context,
    build_sources,
    generate_answer,
    generate_spell_content,
    generate_stat_block,
    generate_suggestions,
)
from .memory import MemoryEnvelope
from .models import REFUSAL, ChatMode, ResponsePreferences, Source, SpellContent, StatBlockContent, Suggestion

log = logging.getLogger(__name__)

# Runtime import (not TYPE_CHECKING): LangGraph resolves GraphState's
# annotations when building the state schema. No cycle — service.rag imports
# this module lazily (inside _compiled_graph), never at module load.
from .rag import SecondaryResult  # noqa: E402 — placement is the point, see above

if TYPE_CHECKING:
    from .rag import RagService


class GraphState(TypedDict, total=False):
    """State threaded through the graph (last-value-wins per key)."""
    prompt: str
    retrieval_query: str | None
    memory: MemoryEnvelope | None
    mode: str
    additive_evidence: bool
    preferences: ResponsePreferences | None
    # retrieval stages
    emb: list[float]
    classes: set[str]
    entities: set[str]
    ctypes: set[str]                      # query-derived (drives the rerank gate)
    effective_ctypes: set[str] | None     # post-scope filters (None = unscoped)
    allowed_books: set[str] | None
    chunks: list[RetrievedChunk]
    result: RetrievalResult
    secondary_result: SecondaryResult     # GM parallel branch output (gm only)
    # Degraded retrieval stages (xiu.2.3; internal, content-free). A list
    # reducer, not last-value-wins: in GM both fan-out branches may write in
    # one superstep.
    attempts: Annotated[list[EvidenceAttempt], operator.add]
    # File attachments (swe1.6) — a conversation's uploaded-file text, injected
    # as a sibling context source. Present ⇒ the gate relaxes (an off-corpus
    # "ask about my file" question must still generate, not refuse).
    attachment_context: str | None
    attachment_label: str | None
    # gate + output
    route: Literal["generate", "refuse"]  # the gate node's decision
    answer: str
    sources: list[Source]
    answerable: bool
    suggestions: list[Suggestion] | None   # spell mode only; None on failure
    spell_content: SpellContent | None     # spell mode only; None on failure
    stat_block: StatBlockContent | None    # sage/gm only; None on failure/no-match


def build_rag_graph(svc: RagService) -> Any:
    """Compile the full pipeline graph, closing over the service's injected
    dependencies (retriever, reranker, model, llm_client, secondary). Returns a
    compiled LangGraph runnable; invoke with `{"prompt": ..., "mode": ...}` and
    read `answer` / `sources` / `answerable`."""
    from langgraph.graph import END, START, StateGraph

    def stage_fault(state: GraphState, stage: RetrievalStage, exc: BaseException) -> EvidenceAttempt:
        attempt = attempt_for_fault(stage, exc)
        if not state.get("additive_evidence") or isinstance(exc, SHARED_INFRA_FAULTS + SECONDARY_NEVER_TYPED):
            raise RetrievalStageError.from_attempt(attempt) from exc
        return attempt

    def retrieval_text(state: GraphState) -> str:
        # Follow-up retrieval uses the hint-enriched query; every other stage
        # (empty-prompt check, generation question, suggestions) keeps the raw prompt.
        return state.get("retrieval_query") or state["prompt"]

    def preflight_node(state: GraphState) -> GraphState:
        # Unknown mode fails fast with a clear error (direct callers only; the
        # API layer already 422s real users via the ChatMode enum).
        try:
            ChatMode(state["mode"])
        except ValueError:
            raise ValueError(f"unknown mode: {state['mode']!r}") from None
        return {}

    def preflight_route(state: GraphState) -> Literal["embed", "refuse"]:
        # Empty/whitespace prompt refuses without retrieval or an LLM call.
        return "embed" if state["prompt"].strip() else "refuse"

    def embed_node(state: GraphState, config: RunnableConfig) -> GraphState:
        # The `config` annotation is load-bearing here for the same reason it is
        # on the three LLM nodes below — see the comment on generate_node.
        # yje.5.1.1: the query embedding is a paid provider call, so the usage
        # sink is installed AROUND the embed and torn down in a finally. Scoped
        # rather than passed: RagRetriever.embed takes one positional argument
        # in every fake in the suite.
        token = usage_capture.begin_embedding_scope(config)
        try:
            return {"emb": svc.retriever.embed(retrieval_text(state))}
        except EMBED_FAULTS as exc:
            # xiu.2.3: an embeddings fault is a retrieval-stage fault, never
            # the generation branch's D4 category.
            return {"attempts": [stage_fault(state, "embed", exc)]}
        finally:
            usage_capture.end_embedding_scope(token)

    def extract_hints_node(state: GraphState) -> GraphState:
        classes, entities, ctypes = svc.retriever.analyze(retrieval_text(state))
        return {"classes": classes, "entities": entities, "ctypes": ctypes}

    def scope_node(state: GraphState) -> GraphState:
        effective_ctypes, allowed_books = scope_for_mode(state["mode"], state["ctypes"])
        return {"effective_ctypes": effective_ctypes, "allowed_books": allowed_books}

    # list[Hashable], not list[str]: LangGraph's add_conditional_edges is typed
    # for Hashable node keys and list is invariant, so list[str] does not satisfy
    # it. The values are still the node-name strings below.
    def scope_route(state: GraphState) -> list[Hashable]:
        # GM fans out to the secondary (world/campaign) corpus IN PARALLEL with
        # the primary search branch; other modes run the primary branch only.
        if state["mode"] == "gm":
            return ["search", "secondary"]
        return ["search"]

    def secondary_node(state: GraphState) -> GraphState:
        try:
            return {"secondary_result": svc.secondary.retrieve(retrieval_text(state))}
        except SECONDARY_NEVER_TYPED:
            raise  # an authorization denial is never an outage (see evidence.py)
        except SECONDARY_FAULTS as exc:
            return {"secondary_result": SecondaryResult(), "attempts": [stage_fault(state, "secondary", exc)]}

    def search_node(state: GraphState) -> GraphState:
        if "emb" not in state:
            return {"chunks": []}
        try:
            chunks = svc.retriever.search(
                state["emb"], retrieval_text(state), TOP_K,
                state["classes"], state["entities"],
                state["effective_ctypes"], state["allowed_books"],
            )
        except CORPUS_DB_FAULTS as exc:
            return {"chunks": [], "attempts": [stage_fault(state, "vector_search", exc)]}
        return {"chunks": chunks}

    def empty_primary(state: GraphState) -> RetrievalResult:
        return assemble_result([], {}, {}, state["classes"], state["entities"], state["ctypes"])

    def fetch_texts_node(state: GraphState) -> GraphState:
        if any(attempt.loses_evidence and attempt.source_kind == "local" for attempt in state.get("attempts", [])):
            return {"result": empty_primary(state)}
        try:
            full, book_by_id = svc.retriever.fetch(state["chunks"])
        except CORPUS_DB_FAULTS as exc:
            attempt = stage_fault(state, "fetch", exc)
            return {"result": empty_primary(state), "attempts": [attempt]}
        result = assemble_result(
            state["chunks"], full, book_by_id,
            state["classes"], state["entities"], state["ctypes"],
        )
        return {"result": result}

    def rerank_route(state: GraphState) -> Literal["rerank", "merge"]:
        # bo4 gate: rerank only prose-like queries, and only when configured.
        if (
            svc.reranker is not None
            and state["result"].chunks
            and should_rerank(state["ctypes"])
        ):
            return "rerank"
        return "merge"

    def rerank_node(state: GraphState) -> GraphState:
        # top1/answerable stay pre-rerank (parity with the composed retrieve()).
        # xiu.2.3: ranking is garnish. A reranker fault, or an order that is not
        # a permutation of the texts (which would drop or repeat evidence), is
        # recorded and the vector order kept; the chunks are only reordered
        # after the order is known to be valid.
        result = state["result"]
        texts = [result.text_for(c) for c in result.chunks]
        try:
            order = list(svc.reranker.rerank(retrieval_text(state), texts))
            if sorted(order) != list(range(len(texts))):
                raise RerankOrderInvalid("the reranker did not return a permutation of the texts")
        except Exception as exc:
            return {"attempts": [attempt_for_fault("rerank", exc)]}
        result.chunks = [result.chunks[i] for i in order]
        return {"result": result}

    def merge_node(state: GraphState) -> GraphState:
        # Join point of the parallel branches. The secondary branch (one hop,
        # gm only) finishes in an earlier superstep than the primary chain and
        # joins by state: its secondary_result is visible here. Merge keeps
        # primary chunks first and dedupes by chunk_id; the stub secondary is
        # a no-op. Runs post-rerank, matching the pre-split order.
        result = state["result"]
        secondary = state.get("secondary_result")
        if secondary is not None:
            result = svc._merge_results(result, secondary)
        return {"result": result}

    def gate_node(state: GraphState) -> GraphState:
        result = state["result"]
        if state.get("attachment_context"):
            # swe1.6: an attachment can ground the answer even when the D&D
            # corpus can't — e.g. "what does my homebrew doc say?" is entirely
            # off-corpus. Route to generate regardless of corpus answerability;
            # generate_node (not here) sets the final `answerable` flag.
            route: Literal["generate", "refuse"] = "generate"
        elif state["mode"] == "gm":
            # GM: proceed when any chunks exist; answerable=False is allowed
            # (marks creative/partly-inventive output for the client).
            route = "generate" if result.chunks else "refuse"
        else:
            # sage / spell / rules: strict koz gate — need answerable AND chunks.
            route = "generate" if (result.answerable and result.chunks) else "refuse"
        if route == "refuse":
            attempts = tuple(state.get("attempts", ()))
            lost = first_lost_evidence(attempts)
            if lost is not None:
                raise RetrievalStageError.from_attempt(lost, attempts)
        return {"route": route}

    def gate_route(state: GraphState) -> Literal["generate", "refuse"]:
        return state["route"]

    def generate_node(state: GraphState, config: RunnableConfig) -> GraphState:
        # The injected run config carries the usage operation. Only a local
        # synthetic evaluation can also include the content-tracing callback.
        #
        # The annotation is load-bearing, here and on the two nodes below. Since
        # LangGraph 1.0 `config` is injected ONLY when it is annotated as
        # `RunnableConfig`; anything else is warned about and skipped, so the node
        # gets None. A LangChain chat model handed None can still recover the
        # callbacks from a context variable, which is why that fails quietly — but
        # an `LLMClient` that is not a LangChain runnable sees only what it is
        # handed. This module has `from __future__ import annotations`, so
        # LangGraph compares the annotation as a STRING: it accepts
        # "RunnableConfig" and "Optional[RunnableConfig]", and does NOT accept
        # "RunnableConfig | None".
        result = state["result"]
        # D2 (agent-forge-harness-b8o.1): assembly extracted into
        # service/generate.py so the eval capture harness (Checkpoint 3) can
        # build the identical string the LLM saw, instead of drifting from a
        # reimplementation. Capped inside assemble_context (not upstream) so
        # the limit is observable through RagService.answer regardless of who
        # set attachment_context.
        context = assemble_context(
            result,
            attachment_context=state.get("attachment_context"),
            attachment_label=state.get("attachment_label"),
            top_n=CONTEXT_TOP_N,
        )
        observer = usage_capture.observer_for(
            config, purpose=usage_capture.PURPOSE_ANSWER, alias=svc.model,
        )
        answer = generate_answer(
            state["prompt"], context, mode=state["mode"],
            model=svc.model, client=svc.factory.client_for(svc.model), config=config,
            observer=observer, preferences=state.get("preferences"),
            memory=state.get("memory"),
        )
        # An attachment can ground an answer the corpus alone couldn't — treat
        # the response as answerable even when corpus retrieval wasn't.
        answerable = result.answerable or bool(state.get("attachment_context"))
        return {"answer": answer, "answerable": answerable}

    def generate_route(state: GraphState) -> Literal["suggest", "structure", "cite"]:
        # Spell mode detours through suggestions (then structure, via the
        # unconditional suggest -> structure edge below). GM/Sage detour
        # straight through structure (stat-block only, cost-gated inside the
        # node). Rules never structures anything — straight to cite.
        mode = state["mode"]
        if mode == "spell":
            return "suggest"
        if mode in ("sage", "gm"):
            return "structure"
        return "cite"

    def suggest_node(state: GraphState, config: RunnableConfig) -> GraphState:
        # Best-effort garnish: any LLM/parse failure degrades to no suggestions
        # rather than failing an answer that already generated.
        context = build_context(state["result"], top_n=CONTEXT_TOP_N)
        # Built BEFORE the try: a failure here must never be swallowed by the
        # degrade-to-None below, which would drop the suggestions, return 200
        # and pass any test that only checks a status code. It cannot fail —
        # observer_for owns its own isolation — and this placement is what
        # makes that provable rather than assumed.
        observer = usage_capture.observer_for(
            config, purpose=usage_capture.PURPOSE_SUGGESTIONS, alias=svc.model,
        )
        try:
            suggestions = generate_suggestions(
                state["prompt"], context,
                model=svc.model, client=svc.factory.client_for(svc.model), config=config,
                observer=observer,
            )
        except Exception as exc:
            log.warning("spell suggestions failed (error=%s)", type(exc).__name__)
            # Ours (parse_failure) vs the provider's (none): one classification,
            # shared by every structuring branch and tested directly.
            usage_capture.record_structuring_outcome(
                config, purpose=usage_capture.PURPOSE_SUGGESTIONS,
                outcome=usage_capture.outcome_for_failure(exc),
            )
            return {"suggestions": None}
        usage_capture.record_structuring_outcome(
            config, purpose=usage_capture.PURPOSE_SUGGESTIONS, outcome=usage_capture.OUTCOME_PRODUCED,
        )
        return {"suggestions": suggestions}

    def structure_node(state: GraphState, config: RunnableConfig) -> GraphState:
        # Best-effort structuring: any LLM/parse failure degrades to None
        # rather than failing an answer that already generated.
        if state["mode"] == "spell":
            # Before the try, for the reason spelled out in suggest_node.
            observer = usage_capture.observer_for(
                config, purpose=usage_capture.PURPOSE_SPELL_STRUCTURING, alias=svc.model,
            )
            try:
                spell_content = generate_spell_content(
                    state["answer"], model=svc.model, client=svc.factory.client_for(svc.model), config=config,
                    observer=observer,
                )
            except Exception as exc:
                log.warning("spell content structuring failed (error=%s)", type(exc).__name__)
                usage_capture.record_structuring_outcome(
                    config, purpose=usage_capture.PURPOSE_SPELL_STRUCTURING,
                    outcome=usage_capture.outcome_for_failure(exc),
                )
                return {"spell_content": None}
            usage_capture.record_structuring_outcome(
                config, purpose=usage_capture.PURPOSE_SPELL_STRUCTURING, outcome=usage_capture.OUTCOME_PRODUCED,
            )
            return {"spell_content": spell_content}
        # sage/gm: cost-gated on a cheap text heuristic (z7fl.1 Checkpoint B)
        # -- most GM/Sage turns are plain narrative, not a creature
        # presentation, and firing a paid structuring call on every one of
        # them would waste the majority of calls. Skip entirely when the
        # heuristic doesn't match: no LLM call at all.
        if not _looks_like_statblock(state["answer"]):
            usage_capture.record_structuring_outcome(
                config, purpose=usage_capture.PURPOSE_STATBLOCK_STRUCTURING,
                outcome=usage_capture.OUTCOME_SKIPPED_BY_GATE,
            )
            return {"stat_block": None}
        # Before the try, for the reason spelled out in suggest_node. Also
        # after the cost guard above, so a skipped structuring call stays a
        # call that was never made rather than an attempt that was.
        observer = usage_capture.observer_for(
            config, purpose=usage_capture.PURPOSE_STATBLOCK_STRUCTURING, alias=svc.model,
        )
        try:
            stat_block = generate_stat_block(
                state["answer"], model=svc.model, client=svc.factory.client_for(svc.model), config=config,
                observer=observer,
            )
        except Exception as exc:
            log.warning("stat block structuring failed (error=%s)", type(exc).__name__)
            usage_capture.record_structuring_outcome(
                config, purpose=usage_capture.PURPOSE_STATBLOCK_STRUCTURING,
                outcome=usage_capture.outcome_for_failure(exc),
            )
            return {"stat_block": None}
        usage_capture.record_structuring_outcome(
            config, purpose=usage_capture.PURPOSE_STATBLOCK_STRUCTURING, outcome=usage_capture.OUTCOME_PRODUCED,
        )
        return {"stat_block": stat_block}

    def cite_node(state: GraphState) -> GraphState:
        sources = build_sources(state["result"], top_n=CONTEXT_TOP_N)
        attachment_context = state.get("attachment_context")
        if attachment_context:
            label = state.get("attachment_label") or "your attachment"
            snippet = cap_text(attachment_context, SNIPPET_MAX)
            sources.append(Source(
                book=label, section="Attachment", snippet=snippet,
            ))
        return {"sources": sources}

    def refuse_node(state: GraphState) -> GraphState:
        return {"answer": REFUSAL, "sources": [], "answerable": False}

    g = StateGraph(GraphState)
    g.add_node("preflight", preflight_node)
    g.add_node("embed", embed_node)
    g.add_node("extract_hints", extract_hints_node)
    g.add_node("scope", scope_node)
    g.add_node("search", search_node)
    g.add_node("fetch_texts", fetch_texts_node)
    g.add_node("secondary", secondary_node)
    g.add_node("rerank", rerank_node)
    g.add_node("merge", merge_node)
    g.add_node("gate", gate_node)
    g.add_node("generate", generate_node)
    g.add_node("suggest", suggest_node)
    g.add_node("structure", structure_node)
    g.add_node("cite", cite_node)
    g.add_node("refuse", refuse_node)

    g.add_edge(START, "preflight")
    g.add_conditional_edges(
        "preflight", preflight_route, {"embed": "embed", "refuse": "refuse"},
    )
    g.add_edge("embed", "extract_hints")
    g.add_edge("extract_hints", "scope")
    g.add_conditional_edges(
        "scope", scope_route, {"search": "search", "secondary": "secondary"},
    )
    g.add_edge("search", "fetch_texts")
    g.add_conditional_edges(
        "fetch_texts", rerank_route, {"rerank": "rerank", "merge": "merge"},
    )
    g.add_edge("rerank", "merge")
    # NOTE deliberate: no secondary -> merge edge. The branches join BY STATE —
    # `secondary` runs in the same superstep as `search` (true fan-out) and
    # ends after writing secondary_result; `merge` on the primary chain reads
    # it. An explicit edge would double-trigger merge on the shorter branch
    # (langgraph <0.4 has no defer= to barrier unequal-length branches).
    g.add_edge("merge", "gate")
    g.add_conditional_edges(
        "gate", gate_route, {"generate": "generate", "refuse": "refuse"},
    )
    g.add_conditional_edges(
        "generate", generate_route,
        {"suggest": "suggest", "structure": "structure", "cite": "cite"},
    )
    g.add_edge("suggest", "structure")
    g.add_edge("structure", "cite")
    g.add_edge("cite", END)
    g.add_edge("refuse", END)
    # Debug streams print complete graph updates, including prompts and retrieved text.
    return g.compile(debug=False)
