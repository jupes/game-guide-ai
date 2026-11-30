"""The five card tools against a real PostgreSQL (agent-forge-harness-1kg.4.3):
group P of the alignment brief.

The route-level rules run on the twins in `service/tests/test_card_executors.py`.
What only the server can prove is here: that each card kind's `CardResult`, and
a `not_in_sources` failure, round-trip through `complete`, `read` and the
timeline window as identical JSON — and, I-28, that a monster card's ability
is stored under the wire's own key `int`, never Pydantic's `int_`, in the
JSONB column itself.

These tests need DATABASE_URL, which CI sets for this file
(`.github/workflows/ci.yml`, pinned by `service/tests/test_ci_workflow.py`).
From the repo root:

    DATABASE_URL=postgresql://... uv run python -m pytest tests/test_card_tools_db.py -q
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from _pg import connect, needs_db, throwaway_database
from langchain_core.messages import AIMessage

import config
from ingestion.retrieval import RetrievalResult, RetrievedChunk
from service import card_executors as ce
from service import migrations as mig
from service import ratelimit, tool_invocations
from service.campaign_store import PostgresCampaignStore
from service.conversation_store import PostgresConversationStore
from service.db import Database, PoolSettings
from service.document_store import PostgresDocumentStore
from service.documents_api import DocumentStores, promote_entry
from service.history import PostgresMessageStore
from service.model_catalog import DEFAULT_ALIAS
from service.providers import ProviderClientFactory
from service.session import SessionData
from service.tests import card_generation_fixtures as fx
from service.timeline_store import PostgresTimelineStore
from service.tool_invocation_store import PostgresToolInvocationStore
from service.tool_invocations import (
    Admission,
    ExecutionContext,
    InvocationStores,
    Replay,
    ToolSettings,
    cancellation_probe,
    context_reader,
)
from service.workbench_contracts import ToolId, ToolInvocationRequest
from service.workbench_load import PostgresWorkbenchLoad

pytestmark = needs_db

T0 = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
CARD_TOOLS = (ToolId.MONSTER, ToolId.LOOT, ToolId.NAMES, ToolId.HOOKS, ToolId.RULES)


class ScriptedLLM:
    def __init__(self, *script: str) -> None:
        self.script = list(script)
        self.calls = 0

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> AIMessage:
        self.calls += 1
        return AIMessage(content=self.script[min(self.calls, len(self.script)) - 1])


class FakeRetriever:
    def __init__(self, result: RetrievalResult) -> None:
        self._result = result

    def retrieve(self, prompt: str, k: int, reranker: Any, mode: str) -> RetrievalResult:
        return self._result


@dataclass
class FakeRag:
    retriever: FakeRetriever
    reranker: Any = None


def _rules_result(answerable: bool = True) -> RetrievalResult:
    chunk = RetrievedChunk(
        chunk_id="c1", content_type="rule", entity_name=None, class_name=None, feature_name=None,
        chapter="Conditions", section="Held", page_start=12, text_preview="preview", cosine_distance=0.1,
    )
    return RetrievalResult(
        chunks=[chunk] if answerable else [], full_texts={"c1": "A held creature's speed becomes 0."},
        top1_distance=0.1 if answerable else 0.9, answerable=answerable, book_by_id={"c1": "synthetic-5e"},
    )


@dataclass
class World:
    dsn: str
    db: Database
    stores: InvocationStores
    executors: dict[ToolId, Any]
    llm: ScriptedLLM
    owner: int
    campaign: str
    conversation: str

    def count(self, table: str) -> int:
        with connect(self.dsn) as conn:
            return int(conn.execute(f"SELECT count(*) FROM campaign.{table}").fetchone()[0])  # noqa: S608

    def stored_result(self, invocation_id: str) -> Any:
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT result FROM campaign.tool_invocations WHERE invocation_id = %s", (invocation_id,),
            ).fetchone()
            return row[0]


@pytest.fixture(autouse=True)
def _fresh_window() -> Iterator[None]:
    ratelimit.reset_all()
    yield
    ratelimit.reset_all()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    with throwaway_database("cardtools") as dsn:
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
        llm = ScriptedLLM(fx.envelope(fx.MONSTER))
        monkeypatch.setattr(ce, "_provider", lambda: FakeRag(FakeRetriever(_rules_result())))
        yield World(dsn, db, stores, dict(ce.card_executors()), llm, owner, campaign, conversation)


def _admit(world: World, invocation_id: str, tool: ToolId, now: datetime) -> Admission | Replay:
    request = ToolInvocationRequest.model_validate({
        "schema_version": 1, "invocation_id": invocation_id, "tool_id": tool.value, "brief": fx.BRIEFS[tool],
        "campaign_id": world.campaign, "conversation_id": world.conversation,
    })
    return tool_invocations.submit(world.db, world.stores, world.executors, ToolSettings(frozenset(CARD_TOOLS)),
                                   SessionData(user_id=world.owner, role="dm"), request, now=now,
                                   chat_turns_today=0)


def _ctx(world: World, admitted: Admission, now: datetime) -> ExecutionContext:
    def clock() -> datetime:
        return now

    return ExecutionContext(admitted, clock=clock,
                            factory=ProviderClientFactory(client_builders={DEFAULT_ALIAS: world.llm}),
                            probe=cancellation_probe(world.db, world.stores, admitted, clock),
                            reader=context_reader(world.db))


def _attempt(world: World, invocation_id: str, tool: ToolId, now: datetime) -> Any:
    admitted = _admit(world, invocation_id, tool, now)
    if isinstance(admitted, Replay):
        return admitted.invocation
    ctx = _ctx(world, admitted, now)
    outcome = tool_invocations.execute(world.executors[tool], ctx, available=lambda t: True)
    return tool_invocations.complete(world.db, world.stores, world.executors[tool], admitted, outcome, ctx, now=now)


def test_promoting_the_same_completed_monster_card_concurrently_creates_one_document(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = _attempt(world, "inv_carddb_promote", ToolId.MONSTER, T0)
    stores = DocumentStores(world.stores.campaigns, PostgresDocumentStore())

    def save():
        return promote_entry(
            world.db, stores, (PostgresConversationStore(), PostgresTimelineStore()),
            campaign_id=world.campaign, conversation_id=world.conversation, entry_id=done.entry_id,
            owner_id=world.owner, now=T0,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(save)
        second = executor.submit(save)
        a, b = first.result(timeout=10), second.result(timeout=10)
    assert a.document_id == b.document_id
    assert a.model_dump(mode="json")["data"] == fx.MONSTER_FIELDS
    assert a.version.number == 1
    assert world.count("documents") == world.count("document_versions") == 1
    monkeypatch.setattr(config, "WORKBENCH_DOCUMENT_BYTES_PER_ACCOUNT_MAX", 0)
    assert save().document_id == a.document_id
    assert world.llm.calls == 1


@pytest.mark.parametrize("tool", CARD_TOOLS)
def test_p1_each_card_kind_round_trips_identically_through_complete_read_and_the_timeline(
    world: World, tool: ToolId) -> None:
    """Kills a JSONB round-trip loss (a `Source` `null`, a nested entry)."""
    world.llm = ScriptedLLM(fx.envelope(tool))
    invocation_id = f"inv_carddb_{tool.value}".ljust(16, "0")
    done = _attempt(world, invocation_id, tool, T0)
    assert done.status.value == "done"
    read_back = tool_invocations.read(world.db, world.stores, world.owner, world.campaign, invocation_id, now=T0)
    assert read_back.model_dump(mode="json", by_alias=True) == done.model_dump(mode="json", by_alias=True)
    with world.db.transaction() as unit:
        [entry] = world.stores.timeline.entry_window(unit, world.conversation, before=None, limit=50)
    assert entry.payload["invocation"] == done.model_dump(mode="json", by_alias=True)


def test_p1b_a_rules_corpus_miss_stores_not_in_sources_final(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ce, "_provider", lambda: FakeRag(FakeRetriever(_rules_result(answerable=False))))
    invocation_id = "inv_carddb_miss000"
    done = _attempt(world, invocation_id, ToolId.RULES, T0)
    assert (done.status.value, done.error.code.value, done.error.retryable) == ("failed", "not_in_sources", False)
    assert world.llm.calls == 0
    read_back = tool_invocations.read(world.db, world.stores, world.owner, world.campaign, invocation_id, now=T0)
    assert read_back.model_dump(mode="json") == done.model_dump(mode="json")


def test_p1_i28_a_monster_stores_int_never_int_underscore_in_the_jsonb_column(world: World) -> None:
    """1kg.4.3 I-28: the stat block's ability is `int` in the raw stored JSONB,
    not Pydantic's `int_` spelling — checked at the database, not just through
    the Python model that would otherwise mask it."""
    invocation_id = "inv_carddb_int0001"
    done = _attempt(world, invocation_id, ToolId.MONSTER, T0)
    assert done.status.value == "done"
    stored = world.stored_result(invocation_id)
    raw = stored if isinstance(stored, dict) else json.loads(stored)
    abilities = raw["card"]["stat_block"]["abilities"]
    assert "int" in abilities and "int_" not in abilities


def test_signed_document_sources_hide_foreign_cards_threads_and_destinations(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-2 for signed promotion and bibliography through the mounted document routes."""
    from contextlib import closing
    from dataclasses import replace

    import httpx
    from fastapi.testclient import TestClient

    import service.app as appmod
    from service import campaign_identity as ident
    from service import documents_api
    from service.auth_store import PostgresAuthStore
    from service.conversation_store import new_conversation_id
    from service.session import encode_session
    from service.timeline_store import new_entry_id
    from service.workbench_api import NOT_FOUND_DETAIL
    from service.workbench_contracts import Author, Document, DocumentTypeId

    with connect(world.dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (world.owner,))
        other = conn.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('other@example.com', 'x', 'dm') RETURNING id",
        ).fetchone()[0]
    documents = PostgresDocumentStore()
    with world.db.transaction() as unit:
        campaign = world.stores.campaigns.create(unit, owner_id=other, name="Aubade").id
        thread = world.stores.conversations.create(
            unit, owner_id=other, campaign_id=campaign, title=None, started_mode="gm",
        ).id
    PostgresMessageStore(db=world.db).claim_conversation(thread, other)
    peer = replace(world, owner=other, campaign=campaign, conversation=thread)

    monster_entries, rules_entries, replacement_entries, lore = {}, {}, {}, {}
    for source in (world, peer):
        owner = source.owner
        source.llm = ScriptedLLM(
            fx.envelope(ToolId.MONSTER, stat_block={**fx.MONSTER_FIELDS, "name": f"Sentinel {owner}"}),
            fx.envelope(ToolId.RULES),
        )
        retrieved = replace(_rules_result(), book_by_id={"c1": f"Private source {owner}"})
        monkeypatch.setattr(ce, "_provider", lambda result=retrieved: FakeRag(FakeRetriever(result)))
        monster = _attempt(source, f"inv_promote_{owner:08d}", ToolId.MONSTER, T0)
        rules = _attempt(source, f"inv_biblio_{owner:08d}", ToolId.RULES, T0)
        replacement = replace(retrieved, book_by_id={"c1": f"Replacement source {owner}"})
        monkeypatch.setattr(ce, "_provider", lambda result=replacement: FakeRag(FakeRetriever(result)))
        alternate_rules = _attempt(source, f"inv_alternate_{owner:08d}", ToolId.RULES, T0)
        assert monster.status.value == rules.status.value == alternate_rules.status.value == "done"
        monster_entries[owner], rules_entries[owner] = monster.entry_id, rules.entry_id
        replacement_entries[owner] = alternate_rules.entry_id
        with world.db.transaction() as unit:
            lore[owner] = documents.create(
                unit, source.campaign, doc_type=DocumentTypeId.LORE, type_version=1,
                data={"name": f"Private lore {owner}", "rumours": []}, author=Author.GM, now=T0,
            )

    missing_campaign = ident.new_id(ident.CAMPAIGN)
    missing_thread = new_conversation_id()
    missing_entry = new_entry_id()
    missing_document = ident.new_id(ident.DOCUMENT)
    origin, secret = "https://testserver", "local-signed-document-source-test-only"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
    for dependency, substitute in {
        appmod.get_auth_store: lambda: PostgresAuthStore(db=world.db),
        appmod.get_timeline_database: lambda: world.db,
        documents_api.get_clock: lambda: T0,
    }.items():
        monkeypatch.setitem(appmod.app.dependency_overrides, dependency, substitute)

    def promote(campaign: str, thread: str, entry: str) -> str:
        return f"/campaigns/{campaign}/conversations/{thread}/timeline/{entry}/promote"

    def bibliography(campaign: str, document: str) -> str:
        return f"/campaigns/{campaign}/documents/{document}/bibliography"

    def durable_state() -> dict[str, list[tuple[str]]]:
        with connect(world.dsn) as conn:
            return {
                table: conn.execute(f"SELECT to_jsonb(r)::text AS payload FROM {table} r ORDER BY payload").fetchall()
                for table in (
                    "campaign.documents", "campaign.document_versions", "campaign.authz_state",
                    "campaign.tool_invocations", "campaign.tool_attempts", "chat.conversations",
                    "chat.timeline_entries", "audit.events", "app.jobs",
                )
            }

    def same_refusal(foreign: httpx.Response, absent: httpx.Response) -> None:
        assert (absent.status_code, absent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
        assert (foreign.status_code, foreign.content) == (absent.status_code, absent.content)
        assert sorted(foreign.headers.multi_items()) == sorted(absent.headers.multi_items())
        assert foreign.headers["cache-control"] == "no-store"

    with closing(TestClient(appmod.app, base_url=origin)) as client:
        def post(caller: int, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
            signed = encode_session(SessionData(caller, "dm"), secret)
            return client.post(path, json=body, headers={
                "Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin,
            })

        attached, promotions, requests = {}, {}, {}
        for source in (world, peer):
            owner, campaign, thread = source.owner, source.campaign, source.conversation
            promoted = post(owner, promote(campaign, thread, monster_entries[owner]))
            assert promoted.status_code == 200, promoted.text
            card = Document.model_validate_json(promoted.content)
            assert card.type is DocumentTypeId.STATBLOCK and card.data["name"] == f"Sentinel {owner}"
            promotions[owner] = promoted.content

            request = {
                "schema_version": 1, "conversation_id": thread, "entry_id": rules_entries[owner],
                "base_write_revision": lore[owner].write_revision,
            }
            changed = post(owner, bibliography(campaign, lore[owner].id), request)
            assert changed.status_code == 200, changed.text
            result = Document.model_validate_json(changed.content)
            assert result.document_id == lore[owner].id and result.write_revision > lore[owner].write_revision
            assert changed.json()["bibliography"] == [{
                "n": 1, "book": f"Private source {owner}", "chapter": "Conditions", "section": "Held", "page": 12,
            }]
            assert fx.RULES_FIELDS["answer"] not in changed.text
            requests[owner], attached[owner] = request, result

        before = durable_state()
        assert len(before["campaign.documents"]) == 4 and len(before["chat.timeline_entries"]) == 6
        for caller, target in ((world, peer), (peer, world)):
            owner, rival = caller.owner, target.owner
            own, foreign = caller.campaign, target.campaign
            own_thread, foreign_thread = caller.conversation, target.conversation
            own_monster, rival_monster = monster_entries[owner], monster_entries[rival]
            own_bib = bibliography(own, lore[owner].id)
            rival_lore = lore[rival].id
            valid = {**requests[owner], "base_write_revision": attached[owner].write_revision}

            same_refusal(post(owner, promote(foreign, foreign_thread, rival_monster)),
                         post(owner, promote(missing_campaign, foreign_thread, rival_monster)))
            same_refusal(post(owner, promote(own, foreign_thread, rival_monster)),
                         post(owner, promote(own, missing_thread, rival_monster)))
            same_refusal(post(owner, promote(own, own_thread, rival_monster)),
                         post(owner, promote(own, own_thread, missing_entry)))
            assert post(owner, promote(own, own_thread, own_monster)).content == promotions[owner]

            same_refusal(post(owner, bibliography(foreign, rival_lore), requests[rival]),
                         post(owner, bibliography(missing_campaign, rival_lore), requests[rival]))
            same_refusal(post(owner, bibliography(own, rival_lore), valid),
                         post(owner, bibliography(own, missing_document), valid))
            same_refusal(post(owner, own_bib, {
                **valid, "conversation_id": foreign_thread, "entry_id": rules_entries[rival],
            }), post(owner, own_bib, {
                **valid, "conversation_id": missing_thread, "entry_id": rules_entries[rival],
            }))
            same_refusal(post(owner, own_bib, {**valid, "entry_id": rules_entries[rival]}),
                         post(owner, own_bib, {**valid, "entry_id": missing_entry}))

            identical = post(owner, own_bib, requests[owner])
            assert identical.status_code == 200 and Document.model_validate_json(identical.content) == attached[owner]
            stale = post(owner, own_bib, {**requests[owner], "entry_id": replacement_entries[owner]})
            assert stale.status_code == 409 and stale.json()["detail"]["code"] == "conflict"

        assert durable_state() == before
