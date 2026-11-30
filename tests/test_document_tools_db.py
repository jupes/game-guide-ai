"""The document tools against a real PostgreSQL (agent-forge-harness-1kg.4.4,
PR 1 of 2): group D of the alignment brief.

The route-level rules run on the twins in `service/tests/test_document_tools_api.py`.
What only the server can prove is here: that the document the executor writes
in `finish` lives and dies with the fenced completion transaction (X-6,
RAIL-27), that a late attempt fenced out writes nothing, and that creation
takes no campaign lock and touches no other campaign table (RQ-2, M-5, X-2).

These tests need DATABASE_URL, which CI sets for this file
(`.github/workflows/ci.yml`, pinned by `service/tests/test_ci_workflow.py`).
From the repo root:

    DATABASE_URL=postgresql://... uv run python -m pytest tests/test_document_tools_db.py -q
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from _pg import connect, needs_db, throwaway_database
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import config
import service.app as appmod
from ingestion.retrieval import RetrievalResult, RetrievedChunk
from service import card_executors, ratelimit, table_session_api, tool_invocations, tool_invocations_api, usage_capture
from service import migrations as mig
from service.campaign_store import PostgresCampaignStore
from service.conversation_store import PostgresConversationStore
from service.db import Database, PoolSettings
from service.document_store import PostgresDocumentStore
from service.document_tools import DocumentToolStores, document_executors
from service.history import PostgresMessageStore
from service.metrics import build_metrics_sink
from service.model_catalog import DEFAULT_ALIAS
from service.providers import ProviderClientFactory
from service.service_runtime import _build_stores
from service.session import SessionData, encode_session
from service.session_divider_store import PostgresSessionDividerStore
from service.session_dividers import divider_entry
from service.tests import card_generation_fixtures as card_fx
from service.tests import document_generation_fixtures as fx
from service.tests.canary.core import Audience, CanarySet, CanaryWorld, Surface
from service.tests.canary.sinks import LeakCapture
from service.tests.test_recap_window import append_chat
from service.timeline_store import PostgresTimelineStore, TimelineStoreError, new_entry_id
from service.tool_invocation_store import PostgresToolInvocationStore
from service.tool_invocations import (
    ATTEMPT_TTL_S,
    Admission,
    ExecutionContext,
    InvocationStores,
    Replay,
    ToolSettings,
    cancellation_probe,
    context_reader,
)
from service.workbench_contracts import SessionBoundary, ToolId, ToolInvocationRequest
from service.workbench_load import PostgresWorkbenchLoad

pytestmark = needs_db

T0 = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
TTL = timedelta(seconds=ATTEMPT_TTL_S)
INV = "inv_docdb_000000000001"
#: What creating a document may write in the campaign schema; nothing else there may change.
WRITTEN = frozenset({"documents", "document_versions", "tool_invocations", "tool_attempts"})
LOCK_QUERY = (
    "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'relation' "
    "AND relation = 'campaign.authz_state'::regclass"
)


class ScriptedLLM:
    def __init__(self, *script: str) -> None:
        self.script = list(script)
        self.calls = 0

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> AIMessage:
        self.calls += 1
        return AIMessage(content=self.script[min(self.calls, len(self.script)) - 1])


@dataclass
class World:
    dsn: str
    db: Database
    stores: InvocationStores
    tools: DocumentToolStores
    executors: dict[ToolId, Any]
    llm: ScriptedLLM
    owner: int
    campaign: str
    conversation: str

    def count(self, table: str) -> int:
        """Every row of that table: the database is this test's alone."""
        with connect(self.dsn) as conn:
            return int(conn.execute(f"SELECT count(*) FROM campaign.{table}").fetchone()[0])  # noqa: S608

    def census(self) -> dict[str, int]:
        """Every base table of the campaign schema, by its row count."""
        with connect(self.dsn) as conn:
            names = [row[0] for row in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'campaign' "
                "AND table_type = 'BASE TABLE' ORDER BY table_name").fetchall()]
            return {name: int(conn.execute(f'SELECT count(*) FROM campaign."{name}"').fetchone()[0])  # noqa: S608
                    for name in names}


@pytest.fixture
def world() -> Iterator[World]:
    with throwaway_database("doctools") as dsn:
        mig.migrate(dsn)
        with connect(dsn) as conn:
            owner = int(conn.execute(
                "INSERT INTO auth.users (email, password_hash) VALUES ('gm@example.com', 'x') RETURNING id",
            ).fetchone()[0])
        db = Database(dsn, PoolSettings(sync_max=4, async_max=0, acquire_timeout_s=5))
        campaigns, conversations = PostgresCampaignStore(), PostgresConversationStore()
        timeline = PostgresTimelineStore()
        with db.transaction() as unit:
            campaign = campaigns.create(unit, owner_id=owner, name="Nocturne").id
            conversation = conversations.create(unit, owner_id=owner, campaign_id=campaign, title=None,
                                                started_mode=None).id
        PostgresMessageStore(db=db).claim_conversation(conversation, owner)
        stores = InvocationStores(
            PostgresToolInvocationStore(), campaigns, conversations, timeline, PostgresWorkbenchLoad(),
        )
        tools = DocumentToolStores(campaigns, conversations, timeline, PostgresDocumentStore())
        yield World(dsn, db, stores, tools, dict(document_executors(tools)), ScriptedLLM(fx.envelope(
            fx.BASE_FIELDS[fx.NPC])), owner, campaign, conversation)


def _admit(world: World, now: datetime, tool: ToolId = ToolId.NPC) -> Admission | Replay:
    request = ToolInvocationRequest.model_validate({
        "schema_version": 1, "invocation_id": INV, "tool_id": tool.value,
        "brief": "" if tool is ToolId.RECAP else "A smith",
        "campaign_id": world.campaign, "conversation_id": world.conversation,
    })
    return tool_invocations.submit(world.db, world.stores, world.executors, ToolSettings(frozenset({tool})),
                                   SessionData(user_id=world.owner, role="dm"), request, now=now,
                                   chat_turns_today=0)


def _ctx(world: World, admitted: Admission, now: datetime) -> ExecutionContext:
    def clock() -> datetime:
        return now

    return ExecutionContext(admitted, clock=clock,
                            factory=ProviderClientFactory(client_builders={DEFAULT_ALIAS: world.llm}),
                            probe=cancellation_probe(world.db, world.stores, admitted, clock),
                            reader=context_reader(world.db))


def _execute(world: World, admitted: Admission, ctx: ExecutionContext) -> tool_invocations.Outcome:
    return tool_invocations.execute(world.executors[admitted.target.tool_id], ctx, available=lambda tool: True)


def _complete(world: World, admitted: Admission, ctx: ExecutionContext, outcome: tool_invocations.Outcome,
              now: datetime) -> Any:
    return tool_invocations.complete(
        world.db, world.stores, world.executors[admitted.target.tool_id], admitted, outcome, ctx, now=now,
    )


def _attempt(world: World, now: datetime, tool: ToolId = ToolId.NPC) -> Any:
    admitted = _admit(world, now, tool)
    if isinstance(admitted, Replay):
        return admitted.invocation
    ctx = _ctx(world, admitted, now + timedelta(seconds=5))
    return _complete(world, admitted, ctx, _execute(world, admitted, ctx), now + timedelta(seconds=5))


def test_d1_one_invocation_writes_one_sealed_assistant_version_and_a_replay_adds_nothing(world: World) -> None:
    done = _attempt(world, T0)
    assert done.status.value == "done"
    with connect(world.dsn) as conn:
        rows = conn.execute(
            "SELECT d.id, v.number, v.author, v.sealed_at IS NOT NULL FROM campaign.documents d "
            "JOIN campaign.document_versions v ON v.document_id = d.id WHERE d.campaign_id = %s",
            (world.campaign,)).fetchall()
    assert [tuple(row) for row in rows] == [(done.result.document.document_id, 1, "assistant", True)]
    assert _attempt(world, T0 + timedelta(seconds=30)) == done
    assert (world.count("documents"), world.llm.calls) == (1, 1)


def test_d2_a_settle_that_fails_after_the_document_was_written_leaves_no_document(world: World) -> None:
    written: list[int] = []

    class _Counting(PostgresDocumentStore):
        def create(self, *args: Any, **kwargs: Any) -> Any:
            made = super().create(*args, **kwargs)
            written.append(1)
            return made

    class _Broken(PostgresTimelineStore):
        def replace_tool_invocation(self, *args: Any, **kwargs: Any) -> Any:
            raise TimelineStoreError("refused")

    world.executors = dict(document_executors(DocumentToolStores(
        world.tools.campaigns, world.tools.conversations, world.tools.timeline, _Counting())))
    admitted = _admit(world, T0)
    assert isinstance(admitted, Admission)
    world.stores = InvocationStores(world.stores.invocations, world.stores.campaigns, world.stores.conversations,
                                    _Broken(), world.stores.load)
    ctx = _ctx(world, admitted, T0)
    outcome = _execute(world, admitted, ctx)
    with pytest.raises(TimelineStoreError):
        _complete(world, admitted, ctx, outcome, T0)
    assert written == [1]
    assert (world.count("documents"), world.count("document_versions")) == (0, 0)


def test_d3_a_late_attempt_fenced_out_writes_nothing_and_its_retry_writes_one(world: World) -> None:
    world.llm.script = [fx.envelope({**fx.BASE_FIELDS[fx.NPC], "name": n}) for n in ("First", "Second")]
    first = _admit(world, T0)
    assert isinstance(first, Admission)
    first_ctx = _ctx(world, first, T0)
    first_outcome = _execute(world, first, first_ctx)
    later = T0 + TTL + timedelta(seconds=1)
    second = _admit(world, later)
    assert isinstance(second, Admission) and second.attempt == 2
    second_ctx = _ctx(world, second, later)
    second_outcome = _execute(world, second, second_ctx)
    assert _complete(world, first, first_ctx, first_outcome, later).status.value == "working"
    assert world.count("documents") == 0
    done = _complete(world, second, second_ctx, second_outcome, later)
    assert (done.status.value, done.result.document.title) == ("done", "Second")
    assert (world.count("documents"), world.count("document_versions")) == (1, 1)


def test_d4_creation_takes_no_campaign_lock_and_changes_no_other_campaign_table(world: World) -> None:
    held: list[list[str]] = []

    class _Watching(PostgresDocumentStore):
        def create(self, unit: Any, *args: Any, **kwargs: Any) -> Any:
            made = super().create(unit, *args, **kwargs)
            held.append([row[0] for row in unit.conn.execute(LOCK_QUERY).fetchall()])
            return made

    with world.db.transaction() as unit:  # the positive control: the query sees a campaign lock
        unit.lock_campaign(world.campaign, shared=True)
        control = [row[0] for row in unit.conn.execute(LOCK_QUERY).fetchall()]
    assert control == ["RowShareLock"]
    world.executors = dict(document_executors(DocumentToolStores(
        world.tools.campaigns, world.tools.conversations, world.tools.timeline, _Watching())))
    before = world.census()
    assert _attempt(world, T0).status.value == "done"
    after = world.census()
    assert held == [[]]
    assert {name for name in after if after[name] != before.get(name)} == {
        "documents", "document_versions", "tool_invocations", "tool_attempts"}
    assert {name: count for name, count in after.items() if name not in WRITTEN} == {
        name: count for name, count in before.items() if name not in WRITTEN}


def test_d5_recap_reads_session_dividers_and_replay_creates_no_extra_notes(world: World) -> None:
    timeline = world.tools.timeline
    dividers = PostgresSessionDividerStore()
    with world.db.transaction() as unit:
        for boundary, minutes in [(SessionBoundary.START, 0), (SessionBoundary.END, 2)]:
            marker = divider_entry(
                entry_id=new_entry_id(), session_id="ses_recap", boundary=boundary, at=T0 + timedelta(minutes=minutes),
            )
            assert dividers.append_divider(unit, world.conversation, marker, owner_id=world.owner,
                                           campaign_id=world.campaign)
        append_chat(timeline, unit, world.conversation, world.owner, T0 + timedelta(minutes=1), "We found the key")
        append_chat(timeline, unit, world.conversation, world.owner, T0 + timedelta(minutes=3), "After End")
    world.llm.script = [fx.envelope(fx.BASE_FIELDS[fx.NOTES])]
    now = T0 + timedelta(minutes=5)
    done = _attempt(world, now, ToolId.RECAP)
    assert (done.status.value, done.result.document.type.value) == ("done", "session-notes")
    assert done.result.prose.startswith("Recap of the last session.")
    assert _attempt(world, now + timedelta(seconds=20), ToolId.RECAP) == done
    assert world.llm.calls == world.count("documents") == world.count("document_versions") == 1


def _tool_reply(tool: ToolId, title: str) -> str:
    documents = {ToolId.NPC: fx.NPC, ToolId.ENCOUNTER: fx.ENCOUNTER, ToolId.RECAP: fx.NOTES}
    if tool in documents:
        return fx.envelope({**fx.BASE_FIELDS[documents[tool]], "name": title})
    key, field = ("stat_block", "name") if tool is ToolId.MONSTER else (tool.value, "title")
    return card_fx.envelope(tool, **{key: {**card_fx.BASE_ENVELOPE[tool][key], field: title}})


def test_signed_tool_observability_keeps_private_content_out_of_telemetry(
    leak_capture: LeakCapture, canary_world: CanaryWorld, world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-12 through every registered executor, with real admission, settlement and storage."""
    tools = tuple(tool_invocations_api.get_tool_executors())
    assert set(tools) == {*card_fx.CARD_TOOLS, ToolId.NPC, ToolId.ENCOUNTER, ToolId.RECAP}
    titles = {tool: canary_world.mint(f"{tool.value}-title", surface=Surface.TITLE) for tool in tools}
    briefs = {tool: canary_world.mint(f"{tool.value}-brief", surface=Surface.PROMPT) for tool in tools}
    passage = canary_world.mint("retrieved-passage")
    campaign_name = canary_world.mint("campaign-name", surface=Surface.CAMPAIGN_NAME)
    invalid = canary_world.mint("malformed-provider-output")
    rejected_brief = canary_world.mint("rejected-brief", surface=Surface.PROMPT)
    llm = leak_capture.llm("model", audience=Audience.GM, replies=[
        *(_tool_reply(tool, titles[tool].value) for tool in tools), f"Malformed {invalid.value}",
    ])
    unexpected_provider = Mock(side_effect=AssertionError("test tried to build a live provider"))
    monkeypatch.setattr(ProviderClientFactory, "_build", unexpected_provider)
    monkeypatch.setattr(ratelimit, "chat_user_limiter", ratelimit.SlidingWindowLimiter(
        config.CHAT_RATE_LIMIT_PER_USER, config.CHAT_RATE_LIMIT_WINDOW_S,
    ))
    leak_capture.tracing()
    monkeypatch.setenv("RAG_TRACE_FULL_CONTENT", "1")
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.setattr(appmod.app.state, "metrics_sink", build_metrics_sink(enabled=True), raising=False)

    chunk = RetrievedChunk(
        chunk_id="synthetic-condition", content_type="rule", entity_name=None, class_name=None,
        feature_name=None, chapter="Conditions", section="Held", page_start=1, text_preview="synthetic",
        cosine_distance=0.1,
    )
    retrieve = Mock(return_value=RetrievalResult(
        chunks=[chunk], full_texts={chunk.chunk_id: passage.value}, top1_distance=0.1,
        answerable=True, book_by_id={chunk.chunk_id: "synthetic-5e"},
    ))
    monkeypatch.setattr(card_executors, "_provider", lambda: SimpleNamespace(
        retriever=SimpleNamespace(retrieve=retrieve), reranker=None,
    ))
    now = T0 + timedelta(minutes=2)
    recap = briefs[ToolId.RECAP].value
    with world.db.transaction() as unit:
        renamed = world.stores.campaigns.rename(unit, world.campaign, owner_id=world.owner, name=campaign_name.value)
        assert renamed is not None and renamed.name == campaign_name.value
        append_chat(world.stores.timeline, unit, world.conversation, world.owner, T0, recap, "The crew searched.")
    with connect(world.dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (world.owner,))

    secret = "local-signed-tool-observability-test"
    stores: dict[str, Any] = {}
    _build_stores(world.db, appmod.app.state, stores)
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.setattr(usage_capture, "_ledger_provider", lambda: stores["ledger"])
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
    for dependency, override in {
        appmod.get_auth_store: lambda: stores["auth"],
        appmod.get_timeline_database: lambda: world.db,
        appmod.get_usage_day: lambda: stores["usage_day"],
        appmod.get_table_sessions: lambda: stores["table_sessions"],
        table_session_api.get_clock: lambda: now,
        tool_invocations_api.get_tool_settings: lambda: ToolSettings(frozenset(tools)),
        tool_invocations_api.get_clock: lambda: lambda: now,
        tool_invocations_api.get_provider_factory: lambda: ProviderClientFactory(client_builders={DEFAULT_ALIAS: llm}),
    }.items():
        monkeypatch.setitem(appmod.app.dependency_overrides, dependency, override)

    origin = "https://testserver"
    signed = encode_session(SessionData(world.owner, "dm"), secret)
    path = f"/campaigns/{world.campaign}/tool-invocations"
    expected = {"model": CanarySet([*briefs.values(), passage, campaign_name, rejected_brief])}
    with closing(TestClient(appmod.app, base_url=origin, headers={
        "Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin,
    })) as client:
        for index, tool in enumerate((*tools, ToolId.LOOT)):
            success = index < len(tools)
            brief = briefs[tool].value if success else rejected_brief.value
            request = {
                "schema_version": 1, "invocation_id": f"inv_tool_telemetry_{index:02d}", "tool_id": tool.value,
                "brief": "" if tool is ToolId.RECAP else brief,
                "campaign_id": world.campaign, "conversation_id": world.conversation,
            }
            response = client.post(path, json=request)
            assert response.status_code == 200, (tool, response.status_code, response.text)
            assert response.json()["status"] == ("done" if success else "failed")
            receipt = client.get(f"{path}/{request['invocation_id']}")
            assert receipt.status_code == 200
            assert receipt.content == response.content
            label = f"{tool.value}-receipt" if success else "refused-receipt"
            leak_capture.http(label, receipt, audience=Audience.GM if success else Audience.TELEMETRY)
            if success:
                expected[label] = CanarySet([titles[tool]])

        # A real Start on the same campaign gives this flow durable audit and
        # outbox records to inspect, even though the tools don't enqueue jobs.
        started = client.post(f"/campaigns/{world.campaign}/table-session", json={
            "schema_version": 1, "action": "start", "command_id": "cmd_tool_observability_00001",
        })
        assert started.status_code == 200, started.text

    with connect(world.dsn) as conn:
        audit = conn.execute("SELECT e.action, to_jsonb(e)::text FROM audit.events e ORDER BY e.id").fetchall()
        outbox = conn.execute("SELECT j.kind, to_jsonb(j)::text FROM app.jobs j ORDER BY j.id").fetchall()
        attempts = conn.execute("SELECT a.operation_id, to_jsonb(a)::text FROM metering.provider_attempts a").fetchall()
    assert [action for action, _ in audit] == ["session.started"]
    assert {kind for kind, _ in outbox} == {"table_session.expire", "timeline.session_divider"}
    assert len({operation_id for operation_id, _ in attempts}) == len(tools) + 1
    assert llm.calls == len(tools) + 1
    unexpected_provider.assert_not_called()
    retrieve.assert_called_once()
    leak_capture.rows("audit", audit)
    leak_capture.rows("outbox", outbox)
    leak_capture.rows("provider-ledger", attempts)
    leak_capture.assert_clean(must_see=expected)

    # The recording model doesn't dispatch LangChain callbacks. Inspect what
    # the adapter was given as well as what the trace recorder received.
    model_configs = [json.loads(event.data) for event in leak_capture.captures("model") if event.facet == "config"]
    assert len(model_configs) == llm.calls
    assert all(not model_config.get("callbacks") for model_config in model_configs)
    trace = leak_capture.captures("trace")
    assert not any(event.facet.startswith("on_") for event in trace)
    spans = [json.loads(event.data)["kwargs"] for event in trace if event.facet == "start_observation"]
    scores = [json.loads(event.data)["kwargs"] for event in trace if event.facet == "create_score"]
    outcome_name = "service.workbench.tool_attempt_outcome"
    duration_name = "service.workbench.tool_attempt_duration_ms"
    transition_name = "service.workbench.table_transition"
    assert Counter(score["name"] for score in scores) == {
        outcome_name: len(tools) + 1, duration_name: len(tools) + 1, transition_name: 1,
    }
    outcomes: Counter[tuple[str, str]] = Counter()
    durations: Counter[str] = Counter()
    for span, score in zip(spans, scores, strict=True):
        name = score["name"]
        labels = score["metadata"]
        assert span == {"name": f"metric:{name}", "as_type": "span", "metadata": {"metric_name": name, **labels}}
        if name == transition_name:
            assert labels == {"unit": "category"}
            assert score["value"] == "session.started"
        elif name == outcome_name:
            tool_id = ToolId(labels["tool_id"]).value
            assert labels == {"unit": "category", "tool_id": tool_id}
            outcomes[tool_id, score["value"]] += 1
        else:
            tool_id = ToolId(labels["tool_id"]).value
            assert labels == {"unit": "ms", "tool_id": tool_id}
            assert score["value"] >= 0
            durations[tool_id] += 1
    assert outcomes == Counter([*((tool.value, "done") for tool in tools), ("loot", "schema_refused")])
    assert durations == Counter(tool.value for tool in (*tools, ToolId.LOOT))
