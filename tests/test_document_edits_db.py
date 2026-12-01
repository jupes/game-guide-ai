"""PostgreSQL checks for AI edit admission, completion and permanent document deletion."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from threading import Barrier, Event
from unittest.mock import Mock

import httpx
import openai
import pytest
from _pg import connect, needs_db, throwaway_database
from fastapi import HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from test_tool_invocation_db import PATIENT, _someone_waits_on_a_lock

import config
import service.app as appmod
from service import (
    document_edits,
    document_edits_api,
    document_lifecycle_api,
    generate,
    migrations,
    ratelimit,
    tool_invocations,
    tool_invocations_api,
)
from service.auth_store import PostgresAuthStore
from service.campaign_store import PostgresCampaignStore
from service.conversation_store import PostgresConversationStore
from service.db import AdvisoryLock, Database, PgTransaction, PoolSettings
from service.document_edit_store import PostgresDocumentEditStore
from service.document_editing import EditProposal
from service.document_store import PostgresDocumentStore
from service.providers import ProviderClientFactory
from service.session import SessionData, encode_session
from service.timeline_store import PostgresTimelineStore
from service.usage_ledger import PostgresUsageLedgerStore, UsageDay
from service.workbench_api import NOT_FOUND_DETAIL
from service.workbench_contracts import (
    Author,
    DocumentTypeId,
    EditEntry,
    EditInvocation,
    EditRequest,
    ErrorCode,
    ErrorInfo,
    SelectionScope,
    ToolId,
    ToolInvocationRequest,
)
from service.workbench_load import PostgresWorkbenchLoad

pytestmark = needs_db
NOW = datetime(2026, 11, 19, tzinfo=UTC)


@dataclass(frozen=True)
class World:
    db: Database
    stores: document_edits.EditStores
    user: SessionData
    request: EditRequest
    dsn: str = field(repr=False)

    def submit(self, request: EditRequest | None = None) -> document_edits.EditAdmission | EditInvocation:
        return document_edits.submit(
            self.db, self.stores, self.user, request or self.request, enabled=True,
            clock=lambda: NOW, chat_turns_today=0,
        )

    def submit_tool(self, invocation_id: str) -> tool_invocations.Admission | tool_invocations.Replay:
        request = ToolInvocationRequest.model_validate({
            "schema_version": 1, "invocation_id": invocation_id, "tool_id": "npc", "brief": "A smith",
            "campaign_id": self.request.campaign_id, "conversation_id": self.request.conversation_id,
        })
        return tool_invocations.submit(
            self.db, tool_invocations_api.get_invocation_stores(), tool_invocations_api.get_tool_executors(),
            tool_invocations.ToolSettings(frozenset({ToolId.NPC})), self.user, request, now=NOW, chat_turns_today=0,
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setattr(ratelimit, "check_chat_request", lambda owner: None)
    with throwaway_database("edits") as dsn:
        migrations.migrate(dsn)
        with connect(dsn) as conn:
            owner = int(conn.execute(
                "INSERT INTO auth.users (email, password_hash) VALUES ('gm@example.com', 'x') RETURNING id",
            ).fetchone()[0])
        db = Database(dsn, PoolSettings(sync_max=4, async_max=0, acquire_timeout_s=10), PATIENT)
        stores = document_edits.EditStores(
            PostgresDocumentEditStore(), PostgresCampaignStore(), PostgresConversationStore(),
            PostgresDocumentStore(), PostgresTimelineStore(), PostgresWorkbenchLoad(),
        )
        with db.transaction() as unit:
            campaign = stores.campaigns.create(unit, owner_id=owner, name="Lantern Road", now=NOW).id
            conversation = stores.conversations.create(unit, owner_id=owner, campaign_id=campaign,
                                                       title=None, started_mode=None).id
            document = stores.documents.create(
                unit, campaign, doc_type=DocumentTypeId.NPC, type_version=1, author=Author.GM,
                data={"name": "Maren", "wants": "An honest bargain", "voice": "Quiet"}, now=NOW,
            ).id
        request = EditRequest.model_validate({
            "schema_version": 1, "invocation_id": "inv_db_edits_000000001", "campaign_id": campaign,
            "conversation_id": conversation, "document_id": document, "base_write_revision": 1,
            "scope": {"kind": "field", "field": "wants"},
            "instruction": {"kind": "text", "text": "Shorten the goal"},
        })
        try:
            yield World(db, stores, SessionData(user_id=owner, role="dm"), request, dsn)
        finally:
            db.close()


def test_chat_pilot_day_counts_pending_tool_and_edit_admissions_once(world: World) -> None:
    day = UsageDay(PostgresUsageLedgerStore(), world.db, world.stores.load)
    key = "inv_db_pilot_day_00001"
    assert isinstance(world.submit_tool(key), tool_invocations.Admission)
    assert isinstance(world.submit(), document_edits.EditAdmission)
    assert isinstance(world.submit_tool(key), tool_invocations.Replay)
    assert isinstance(world.submit(), EditInvocation)

    counts = day.for_account(world.user.user_id, now=NOW)
    assert counts.pilot_operations == 2
    assert counts.account_operations == 0  # Neither admission has reached a provider.
    assert day.for_account(world.user.user_id, now=NOW + timedelta(days=1)).pilot_operations == 0


def test_parallel_submissions_share_one_attempt_and_its_working_status(world: World) -> None:
    ready = Barrier(2, timeout=10)

    def submit() -> document_edits.EditAdmission | EditInvocation:
        ready.wait()
        return world.submit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit)
        second = pool.submit(submit)
        outcomes = [first.result(timeout=20), second.result(timeout=20)]
    assert sum(isinstance(value, document_edits.EditAdmission) for value in outcomes) == 1
    [replay] = [value for value in outcomes if isinstance(value, EditInvocation)]
    assert (replay.status.value, replay.attempt) == ("working", 1)
    request = world.request
    with world.db.transaction() as unit:
        attempts = world.stores.edits.attempts(unit, world.user.user_id, request.campaign_id, request.invocation_id)
    assert len(attempts) == 1


def _race_at_admission(
    world: World, monkeypatch: pytest.MonkeyPatch, first: Callable[[], object], second: Callable[[], object],
) -> tool_invocations.Refused:
    """Hold the winner after its cap checks and let PostgreSQL confirm the contender is blocked."""
    inside, release = Event(), Event()
    spent: list[int] = []

    def spend(owner: int) -> None:
        spent.append(owner)
        inside.set()
        assert release.wait(timeout=15)

    monkeypatch.setattr(ratelimit, "check_chat_request", spend)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(first)
        try:
            assert inside.wait(timeout=15)
            contender = pool.submit(second)
            assert _someone_waits_on_a_lock(world.dsn)
        finally:
            release.set()
        assert isinstance(winner.result(timeout=15), tool_invocations.Admission | document_edits.EditAdmission)
        with pytest.raises(tool_invocations.Refused) as rejected:
            contender.result(timeout=15)
    assert spent == [world.user.user_id]
    assert (rejected.value.status, rejected.value.info.code, rejected.value.info.retryable) == (
        409, ErrorCode.CAP_REACHED, True,
    )
    return rejected.value


def _assert_admitted(world: World, expected: dict[str, str]) -> None:
    with world.db.transaction() as unit:
        assert dict(world.stores.load.in_flight(unit, world.user.user_id, now=NOW)) == expected
        assert world.stores.load.attempts_since(unit, NOW) == len(expected)
        entries = world.stores.timeline.entry_window(unit, world.request.conversation_id, before=None, limit=10)
        assert sorted((e.payload["invocation"]["invocation_id"], e.payload["entry_kind"]) for e in entries) == sorted(
            expected.items(),
        )


def test_distinct_simultaneous_edit_ids_for_one_document_admit_only_one(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = world.request
    second = first.model_copy(update={"invocation_id": "inv_db_competing_edit_02"})
    refusal = _race_at_admission(world, monkeypatch, world.submit, partial(world.submit, second))
    assert refusal.info.in_flight == [first.invocation_id]
    _assert_admitted(world, {first.invocation_id: "edit"})


@pytest.mark.parametrize("first", ["tool", "edit"])
def test_a_tool_and_an_edit_competing_for_the_last_slot(
    world: World, monkeypatch: pytest.MonkeyPatch, first: str,
) -> None:
    held, tool, edit = "inv_db_occupied_slot_01", "inv_db_competing_tool_02", world.request.invocation_id
    assert isinstance(world.submit_tool(held), tool_invocations.Admission)
    submit_tool = partial(world.submit_tool, tool)
    winner, contender = (submit_tool, world.submit) if first == "tool" else (world.submit, submit_tool)
    refusal = _race_at_admission(world, monkeypatch, winner, contender)
    expected = {held: "tool", (tool if first == "tool" else edit): first}
    assert sorted(refusal.info.in_flight or []) == sorted(expected)
    _assert_admitted(world, expected)


@pytest.mark.parametrize("changed_key", ["voice", "wants"])
def test_a_concurrent_gm_save_is_preserved_at_completion(world: World, changed_key: str) -> None:
    admitted = world.submit()
    assert isinstance(admitted, document_edits.EditAdmission)
    request = world.request
    with world.db.transaction() as unit:
        world.stores.documents.write_fields(
            unit, request.campaign_id, request.document_id, fields={changed_key: "The GM's newer text"},
            author=Author.GM, base_write_revision=1, now=NOW + timedelta(seconds=1),
        )
    result = document_edits.complete(
        world.db, world.stores, admitted, EditProposal({"wants": "The assistant's suggestion"}, ("wants",)),
        clock=lambda: NOW + timedelta(seconds=2),
    )
    with world.db.transaction() as unit:
        document = world.stores.documents.get(unit, request.campaign_id, request.document_id)
    assert document is not None
    assert document.data[changed_key] == "The GM's newer text"
    if changed_key == "wants":
        assert result.status.value == "failed"
        assert result.error is not None and result.error.code.value == "conflict"
        assert document.write_revision == 2
    else:
        assert result.status.value == "done"
        assert document.data["wants"] == "The assistant's suggestion"
        assert document.write_revision == 3 and document.version.is_sealed


def test_edit_exceeding_the_account_byte_quota_is_settled_without_a_version_or_paid_retry(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted = world.submit()
    assert isinstance(admitted, document_edits.EditAdmission)
    request = world.request
    owner = world.user.user_id
    with world.db.transaction() as unit:
        before = world.stores.documents.get(unit, request.campaign_id, request.document_id)
        used = world.stores.documents.stored_bytes(unit, owner)
    assert before is not None and before.version.is_sealed and used > 0
    # Storage is full when the provider returns its proposal. The version write
    # and the invocation result must agree even though admission succeeded.
    monkeypatch.setattr(config, "WORKBENCH_DOCUMENT_BYTES_PER_ACCOUNT_MAX", used)
    result = document_edits.complete(
        world.db, world.stores, admitted, EditProposal({"wants": "A larger, more detailed bargain"}, ("wants",)),
        clock=lambda: NOW + timedelta(seconds=1),
    )
    assert result.status.value == "failed" and result.error is not None
    assert (result.error.code, result.error.retryable) == (ErrorCode.ACCOUNT_LIMIT_REACHED, False)
    assert world.submit() == result
    with world.db.transaction() as unit:
        assert world.stores.documents.get(unit, request.campaign_id, request.document_id) == before
        assert world.stores.documents.stored_bytes(unit, owner) == used
        assert world.stores.load.attempts_since(unit, NOW) == 1
        [entry] = world.stores.timeline.entry_window(unit, request.conversation_id, before=None, limit=10)
        assert EditInvocation.model_validate(entry.payload["invocation"]) == result


def test_proposal_waiting_for_the_account_storage_lock_cannot_write_past_its_deadline(world: World) -> None:
    admitted = world.submit()
    assert isinstance(admitted, document_edits.EditAdmission)
    request = world.request
    elapsed = Event()

    def clock() -> datetime:
        return admitted.row.attempt_deadline if elapsed.is_set() else NOW + timedelta(seconds=1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with world.db.transaction() as holder:
            holder.lock(AdvisoryLock.ACCOUNT_STORAGE, str(world.user.user_id))
            before = world.stores.documents.get(holder, request.campaign_id, request.document_id)
            assert before is not None
            pending = pool.submit(document_edits.complete, world.db, world.stores, admitted,
                                  EditProposal({"wants": "A late change"}, ("wants",)), clock=clock)
            assert _someone_waits_on_a_lock(world.dsn)
            elapsed.set()
        result = pending.result(timeout=15)
    assert result.status.value == "failed" and result.error is not None
    assert result.error.code is ErrorCode.ATTEMPT_EXPIRED
    with world.db.transaction() as unit:
        assert world.stores.documents.get(unit, request.campaign_id, request.document_id) == before
        [attempt] = world.stores.edits.attempts(unit, world.user.user_id, request.campaign_id, request.invocation_id)
        assert attempt.outcome == "expired"
        [entry] = world.stores.timeline.entry_window(unit, request.conversation_id, before=None, limit=10)
        assert EditInvocation.model_validate(entry.payload["invocation"]) == result


@pytest.mark.parametrize("cancel", [False, True], ids=["status", "cancel"])
def test_status_and_cancel_judge_expiry_after_acquiring_the_invocation_row(world: World, cancel: bool) -> None:
    admitted = world.submit()
    assert isinstance(admitted, document_edits.EditAdmission)
    request = world.request
    identity = (world.user.user_id, request.campaign_id, request.invocation_id)
    elapsed = Event()

    def clock() -> datetime:
        return admitted.row.attempt_deadline if elapsed.is_set() else NOW + timedelta(seconds=1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with world.db.transaction() as holder:
            held = world.stores.edits.get_for_update(holder, *identity)
            assert held is not None and held.status == "working" and not held.cancel_requested
            pending = pool.submit(
                document_edits.read, world.db, world.stores, world.user.user_id, request.campaign_id,
                request.document_id, request.invocation_id, clock=clock, cancel=cancel,
            )
            assert _someone_waits_on_a_lock(world.dsn)
            elapsed.set()
        result = pending.result(timeout=15)

    assert result.status.value == "failed" and result.error is not None and not result.cancel_requested
    assert result.error.code is ErrorCode.ATTEMPT_EXPIRED
    with world.db.transaction() as unit:
        stored = world.stores.edits.get_for_update(unit, *identity)
        assert stored is not None and document_edits.to_wire(stored) == result
        [attempt] = world.stores.edits.attempts(unit, *identity)
        assert (attempt.outcome, attempt.ended_at) == ("expired", admitted.row.attempt_deadline)
        [entry] = world.stores.timeline.entry_window(unit, request.conversation_id, before=None, limit=10)
        assert EditInvocation.model_validate(entry.payload["invocation"]) == result


@pytest.fixture
def selection(world: World) -> World:
    scope = SelectionScope(kind="selection", field="wants", start=3, end=9, text="honest")
    return replace(world, request=world.request.model_copy(update={"scope": scope}))


def _lifecycle(world: World, operation, *, stores=None, owner: int | None = None) -> None:
    operation(
        world.db, stores or document_lifecycle_api.get_lifecycle_stores(), campaign_id=world.request.campaign_id,
        document_id=world.request.document_id, owner_id=world.user.user_id if owner is None else owner, now=NOW,
    )


def _admit_selection(world: World) -> document_edits.EditAdmission:
    admitted = world.submit()
    assert isinstance(admitted, document_edits.EditAdmission)
    return admitted


def _retained(world: World) -> dict[str, str | None]:
    with connect(world.dsn) as conn:
        return dict(conn.execute(
            "SELECT invocation_id, selection_text FROM campaign.document_edits "
            "WHERE owner_id = %s AND campaign_id = %s AND document_id = %s",
            (world.user.user_id, world.request.campaign_id, world.request.document_id),
        ).fetchall())


def _neighbor(world: World, *, other_owner: bool) -> World:
    owner, campaign, conversation = world.user.user_id, world.request.campaign_id, world.request.conversation_id
    if other_owner:
        with connect(world.dsn) as conn:
            owner = conn.execute(
                "INSERT INTO auth.users (email, password_hash) VALUES ('neighbor@example.com', 'x') RETURNING id",
            ).fetchone()[0]
    with world.db.transaction() as unit:
        if other_owner:
            campaign = world.stores.campaigns.create(unit, owner_id=owner, name="Other table", now=NOW).id
            conversation = world.stores.conversations.create(
                unit, owner_id=owner, campaign_id=campaign, title=None, started_mode=None,
            ).id
        document = world.stores.documents.create(
            unit, campaign, doc_type=DocumentTypeId.NPC, type_version=1, author=Author.GM,
            data={"name": "Neighbor", "wants": "An honest trade"}, now=NOW,
        ).id
    request = world.request.model_copy(update={
        "campaign_id": campaign, "conversation_id": conversation, "document_id": document,
        "invocation_id": "neighbor_selection_id",
    })
    return replace(world, user=SessionData(user_id=owner, role="dm"), request=request)


def test_hard_delete_clears_running_and_retryable_selection_only_for_the_owned_document(selection: World) -> None:
    failed = _admit_selection(selection)
    failure = document_edits.complete(
        selection.db, selection.stores, failed,
        ErrorInfo(code=ErrorCode.PROVIDER_FAILED, message="Try again.", retryable=True), clock=lambda: NOW,
    )
    assert failure.error is not None and failure.error.retryable
    running = replace(selection, request=selection.request.model_copy(update={"invocation_id": "another_running_edit"}))
    _admit_selection(running)
    adjacent = _neighbor(selection, other_owner=False)
    foreign = _neighbor(selection, other_owner=True)
    for neighbor in (adjacent, foreign):
        _admit_selection(neighbor)
    ids = {selection.request.invocation_id, running.request.invocation_id}
    assert _retained(selection) == dict.fromkeys(ids, "honest")

    with pytest.raises(HTTPException) as live:
        _lifecycle(selection, document_lifecycle_api.delete_document)
    assert live.value.status_code == 409
    _lifecycle(selection, document_lifecycle_api.archive_document)
    with pytest.raises(HTTPException) as unauthorized:
        _lifecycle(selection, document_lifecycle_api.delete_document, owner=foreign.user.user_id)
    assert unauthorized.value.status_code == 404
    assert _retained(selection) == dict.fromkeys(ids, "honest")
    _lifecycle(selection, document_lifecycle_api.delete_document)

    assert _retained(selection) == dict.fromkeys(ids)
    for neighbor in (adjacent, foreign):
        assert _retained(neighbor) == {neighbor.request.invocation_id: "honest"}
    with pytest.raises(HTTPException) as repeated:
        _lifecycle(selection, document_lifecycle_api.delete_document)
    assert repeated.value.status_code == 404
    with pytest.raises(tool_invocations.NotFound):
        selection.submit()
    request = selection.request
    with selection.db.transaction() as unit:
        assert selection.stores.documents.get(unit, request.campaign_id, request.document_id) is None
        [attempt] = selection.stores.edits.attempts(
            unit, selection.user.user_id, request.campaign_id, request.invocation_id,
        )
        assert attempt.attempt == 1
        rows = selection.stores.timeline.entry_window(unit, request.conversation_id, before=None, limit=10)
    history = [EditEntry.model_validate(row.payload) for row in rows
               if row.payload["document"]["document_id"] == selection.request.document_id]
    assert {entry.invocation.invocation_id: entry.invocation.status.value for entry in history} == {
        selection.request.invocation_id: "failed", running.request.invocation_id: "working",
    }
    for entry in history:
        assert entry.scope.model_dump() == {"kind": "selection", "field": "wants"}
        assert all(body not in entry.model_dump_json() for body in ("honest", "bargain", "Quiet"))


def test_hard_delete_repeats_its_transaction_when_admission_inserts_after_the_first_clear(
    selection: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lifecycle(selection, document_lifecycle_api.archive_document)
    stores = document_lifecycle_api.get_lifecycle_stores()
    original_hold = stores.documents.hold
    delete_transactions: list[str] = []
    entered, resume = Event(), Event()

    def observe_hold(unit: PgTransaction, campaign: str, document: str):
        delete_transactions.append(unit.conn.execute("SELECT pg_current_xact_id()::text").fetchone()[0])
        return original_hold(unit, campaign, document)

    def before_insert(owner: int) -> None:
        # T1 already holds the document row but its private edit row does not exist yet.
        entered.set()
        assert resume.wait(timeout=15)

    monkeypatch.setattr(stores.documents, "hold", observe_hold)
    monkeypatch.setattr(ratelimit, "check_chat_request", before_insert)
    with ThreadPoolExecutor(max_workers=2) as pool:
        admission = pool.submit(_admit_selection, selection)
        try:
            assert entered.wait(timeout=15)
            deletion = pool.submit(_lifecycle, selection, document_lifecycle_api.delete_document, stores=stores)
            assert _someone_waits_on_a_lock(selection.dsn)
            assert len(delete_transactions) == 1 and _retained(selection) == {}
        finally:
            resume.set()
        admission.result(timeout=15)
        deletion.result(timeout=15)
    assert len(set(delete_transactions)) == 2
    assert _retained(selection) == {selection.request.invocation_id: None}
    with pytest.raises(tool_invocations.NotFound):
        selection.submit()


@pytest.mark.parametrize("retry", [False, True], ids=["new", "retry"])
def test_admission_waiting_on_a_hard_delete_cannot_recreate_a_selection(
    selection: World, monkeypatch: pytest.MonkeyPatch, retry: bool,
) -> None:
    if retry:
        admitted = _admit_selection(selection)
        document_edits.complete(
            selection.db, selection.stores, admitted,
            ErrorInfo(code=ErrorCode.PROVIDER_FAILED, message="Try again.", retryable=True), clock=lambda: NOW,
        )
    _lifecycle(selection, document_lifecycle_api.archive_document)
    stores = document_lifecycle_api.get_lifecycle_stores()
    original_delete = stores.documents.delete
    entered, resume = Event(), Event()

    def before_delete(unit, campaign: str, document: str):
        # The edit rows have been cleared and the live document row is held.
        entered.set()
        assert resume.wait(timeout=15)
        return original_delete(unit, campaign, document)

    monkeypatch.setattr(stores.documents, "delete", before_delete)
    with ThreadPoolExecutor(max_workers=2) as pool:
        deletion = pool.submit(_lifecycle, selection, document_lifecycle_api.delete_document, stores=stores)
        try:
            assert entered.wait(timeout=15)
            contender = pool.submit(selection.submit)
            assert _someone_waits_on_a_lock(selection.dsn)
        finally:
            resume.set()
        deletion.result(timeout=15)
        with pytest.raises(tool_invocations.NotFound):
            contender.result(timeout=15)
    assert _retained(selection) == ({selection.request.invocation_id: None} if retry else {})
    with selection.db.transaction() as unit:
        assert selection.stores.load.attempts_since(unit, NOW) == int(retry)


@pytest.mark.parametrize("first", ["completion", "delete"])
def test_hard_delete_and_completion_serialize_without_restoring_the_document_or_selection(
    selection: World, monkeypatch: pytest.MonkeyPatch, first: str,
) -> None:
    admitted = _admit_selection(selection)
    _lifecycle(selection, document_lifecycle_api.archive_document)
    stores = document_lifecycle_api.get_lifecycle_stores()
    documents = selection.stores.documents if first == "completion" else stores.documents
    original_hold = documents.hold
    entered, resume = Event(), Event()

    def before_document_hold(unit, campaign: str, document: str):
        # T2's fence or delete's clear already holds the private edit row.
        entered.set()
        assert resume.wait(timeout=15)
        return original_hold(unit, campaign, document)

    monkeypatch.setattr(documents, "hold", before_document_hold)
    complete = partial(
        document_edits.complete, selection.db, selection.stores, admitted,
        EditProposal({"wants": "An even bargain"}, ("wants",)), clock=lambda: NOW,
    )
    delete = partial(_lifecycle, selection, document_lifecycle_api.delete_document, stores=stores)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leading = pool.submit(complete if first == "completion" else delete)
        try:
            assert entered.wait(timeout=15)
            following = pool.submit(delete if first == "completion" else complete)
            assert _someone_waits_on_a_lock(selection.dsn)
        finally:
            resume.set()
        first_result, second_result = leading.result(timeout=15), following.result(timeout=15)
    outcome = first_result if first == "completion" else second_result
    assert isinstance(outcome, EditInvocation)
    if first == "completion":
        assert outcome.status.value == "done" and outcome.result is not None and outcome.result.outcome == "changed"
    else:
        assert outcome.status.value == "failed" and outcome.error is not None
        assert (outcome.error.code, outcome.error.retryable) == (ErrorCode.NOT_FOUND, False)
    assert _retained(selection) == {selection.request.invocation_id: None}
    request = selection.request
    with selection.db.transaction() as unit:
        assert selection.stores.documents.get(unit, request.campaign_id, request.document_id) is None
        [row] = selection.stores.timeline.entry_window(unit, request.conversation_id, before=None, limit=10)
        assert EditEntry.model_validate(row.payload).invocation == outcome


@pytest.mark.parametrize("when", ["before_dispatch", "between_transport_attempts", "before_retried_dispatch"])
def test_hard_delete_stops_provider_calls_for_a_previously_admitted_selection(
    selection: World, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    admitted = _admit_selection(selection)
    _lifecycle(selection, document_lifecycle_api.archive_document)
    client = Mock(spec_set=["invoke"])
    factory = ProviderClientFactory(client_builders={admitted.alias: client})

    def run(admission: document_edits.EditAdmission) -> EditInvocation:
        outcome = document_edits.execute_edit(selection.db, selection.stores, admission, factory, lambda: NOW)
        return document_edits.complete(selection.db, selection.stores, admission, outcome, clock=lambda: NOW)

    if when == "before_retried_dispatch":
        # A malformed response ends the first attempt. The GM then explicitly retries.
        client.invoke.return_value = AIMessage(content="invalid response")
        invalid = run(admitted)
        assert invalid.error is not None and (invalid.error.code, invalid.error.retryable) == (
            ErrorCode.PROVIDER_FAILED, True,
        )
        assert client.invoke.call_count == 1
        admitted = _admit_selection(selection)
        assert admitted.row.attempt == 2

    valid = AIMessage(content='{"replacement":"even"}')
    if when == "between_transport_attempts":
        # The first transport call fails. Permanently delete during its retry backoff.
        client.invoke.side_effect = [openai.APIConnectionError(request=httpx.Request("POST", "https://invalid")), valid]

        def delete_during_backoff(delay: float) -> None:
            _lifecycle(selection, document_lifecycle_api.delete_document)

        monkeypatch.setattr(generate, "generate_result", partial(generate.generate_result, sleep=delete_during_backoff))
    else:
        _lifecycle(selection, document_lifecycle_api.delete_document)
        client.invoke.return_value = valid

    result = run(admitted)
    assert result.status.value == "failed" and result.error is not None
    assert (result.error.code, result.error.retryable) == (ErrorCode.NOT_FOUND, False)
    assert client.invoke.call_count == (0 if when == "before_dispatch" else 1)
    assert _retained(selection) == {selection.request.invocation_id: None}
    with selection.db.transaction() as unit:
        rows = selection.stores.timeline.entry_window(unit, selection.request.conversation_id, before=None, limit=10)
        [entry] = [EditEntry.model_validate(row.payload) for row in rows]
        assert entry.invocation == result
        assert "honest" not in entry.model_dump_json()


@pytest.mark.parametrize("during_call", ["no_change", "transport_timeout", "cancel", "expire"])
def test_selection_deleted_while_the_provider_call_is_in_flight_keeps_the_terminal_outcome(
    selection: World, during_call: str,
) -> None:
    admitted = _admit_selection(selection)
    _lifecycle(selection, document_lifecycle_api.archive_document)
    request = selection.request
    now = NOW

    def clock() -> datetime:
        return now

    def invoke(*args, **kwargs) -> AIMessage:
        nonlocal now
        _lifecycle(selection, document_lifecycle_api.delete_document)
        if during_call == "cancel":
            document_edits.read(
                selection.db, selection.stores, selection.user.user_id, request.campaign_id,
                request.document_id, request.invocation_id, clock=clock, cancel=True,
            )
        if during_call == "expire":
            now = admitted.row.attempt_deadline
        if during_call == "transport_timeout":
            raise openai.APITimeoutError(request=httpx.Request("POST", "https://provider.invalid"))
        return AIMessage(content='{"replacement":"honest"}')

    client = Mock(spec_set=["invoke"])
    client.invoke.side_effect = invoke
    factory = ProviderClientFactory(client_builders={admitted.alias: client})
    outcome = document_edits.execute_edit(selection.db, selection.stores, admitted, factory, clock)
    result = document_edits.complete(selection.db, selection.stores, admitted, outcome, clock=clock)
    assert client.invoke.call_count == 1 and result.result is None
    if during_call == "cancel":
        assert result.status.value == "cancelled" and result.cancel_requested and result.error is None
    elif during_call == "expire":
        assert result.status.value == "failed" and result.error is not None
        assert result.error.code is ErrorCode.ATTEMPT_EXPIRED
    else:
        assert result.status.value == "failed" and result.error is not None
        assert (result.error.code, result.error.retryable) == (ErrorCode.NOT_FOUND, False)
    assert _retained(selection) == {request.invocation_id: None}
    with selection.db.transaction() as unit:
        [entry] = selection.stores.timeline.entry_window(unit, request.conversation_id, before=None, limit=10)
        assert EditEntry.model_validate(entry.payload).invocation == result


@pytest.mark.parametrize("state", ["working", "failed"])
def test_signed_tool_and_edit_attempts_hide_foreign_receipts(
    world: World, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """T-2 through the mounted APIs with two signed GM accounts and durable attempts."""
    with connect(world.dsn) as connection:
        connection.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (world.user.user_id,))
        other_id = connection.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('other@example.com', 'x', 'dm') RETURNING id"
        ).fetchone()[0]
    with world.db.transaction() as unit:
        campaign = world.stores.campaigns.create(unit, owner_id=other_id, name="Distant Harbour", now=NOW).id
        conversation = world.stores.conversations.create(
            unit, owner_id=other_id, campaign_id=campaign, title=None, started_mode="gm",
        ).id
        document = world.stores.documents.create(
            unit, campaign, doc_type=DocumentTypeId.NPC, type_version=1, author=Author.GM,
            data={"name": "Iona", "wants": "A safe passage"}, now=NOW,
        ).id
    other = replace(
        world, user=SessionData(other_id, "dm"),
        request=world.request.model_copy(update={
            "campaign_id": campaign, "conversation_id": conversation, "document_id": document,
            "invocation_id": "inv_foreign_edit_000002",
        }),
    )
    tool_stores = tool_invocations_api.get_invocation_stores()
    executors = tool_invocations_api.get_tool_executors()
    settings = tool_invocations.ToolSettings(frozenset({ToolId.NPC}))
    secret = "signed-attempt-ownership-local-test"
    clock = lambda: NOW  # noqa: E731 - the routes and fixtures use the same instant
    blocked_execution = Mock(side_effect=AssertionError("a refused request reached provider work"))
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
    overrides = {
        appmod.get_auth_store: lambda: PostgresAuthStore(db=world.db),
        appmod.get_timeline_database: lambda: world.db,
        appmod.get_usage_day: lambda: UsageDay(PostgresUsageLedgerStore(), world.db, world.stores.load),
        tool_invocations_api.get_tool_settings: lambda: settings,
        tool_invocations_api.get_clock: lambda: clock,
        document_edits_api.get_edit_settings: lambda: True,
        document_edits_api.get_clock: lambda: clock,
    }
    for dependency, override in overrides.items():
        monkeypatch.setitem(appmod.app.dependency_overrides, dependency, override)
    monkeypatch.setattr(tool_invocations_api, "execute", blocked_execution)
    monkeypatch.setattr(document_edits, "execute_edit", blocked_execution)

    def canary(scope: World) -> str:
        return f"Private fixture receipt {scope.user.user_id}"

    def seed(scope: World) -> ToolInvocationRequest:
        tool = ToolInvocationRequest(
            schema_version=1, invocation_id=f"inv_foreign_tool_{scope.user.user_id:06d}",
            tool_id=ToolId.NPC, brief=canary(scope),
            campaign_id=scope.request.campaign_id, conversation_id=scope.request.conversation_id,
        )
        tool_attempt = tool_invocations.submit(
            world.db, tool_stores, executors, settings, scope.user, tool, now=NOW, chat_turns_today=0,
        )
        edit_attempt = scope.submit()
        assert isinstance(tool_attempt, tool_invocations.Admission)
        assert isinstance(edit_attempt, document_edits.EditAdmission)
        if state == "failed":
            error = ErrorInfo(code=ErrorCode.PROVIDER_TIMEOUT, message=canary(scope), retryable=True)
            context = tool_invocations.ExecutionContext(
                tool_attempt, clock=clock, factory=ProviderClientFactory(client_builders={}), probe=lambda: None,
            )
            tool_invocations.complete(
                world.db, tool_stores, executors[ToolId.NPC], tool_attempt, tool_invocations.Outcome(error=error),
                context, now=NOW,
            )
            document_edits.complete(world.db, scope.stores, edit_attempt, error, clock=clock)
        return tool

    def route(scope: World, *, edit: bool) -> str:
        request = scope.request
        campaign_path = f"/campaigns/{request.campaign_id}"
        return f"{campaign_path}/documents/{request.document_id}/edits" if edit else f"{campaign_path}/tool-invocations"

    def durable_state(scope: World, tool: ToolInvocationRequest):
        with world.db.transaction() as unit:
            owner = scope.user.user_id
            campaign_id = scope.request.campaign_id
            return (
                tool_stores.invocations.attempts(unit, owner, campaign_id, tool.invocation_id),
                scope.stores.edits.attempts(unit, owner, campaign_id, scope.request.invocation_id),
                scope.stores.timeline.entry_window(unit, scope.request.conversation_id, before=None, limit=10),
            )

    scopes = (world, other)
    tools = {scope.user.user_id: seed(scope) for scope in scopes}
    initial = [durable_state(scope, tools[scope.user.user_id]) for scope in scopes]
    missing = "missing_attempt_000001"
    with closing(TestClient(appmod.app, base_url="https://testserver")) as client:
        def send(scope: World, method: str, path: str, body=None) -> httpx.Response:
            token = encode_session(scope.user, secret)
            return client.request(method, path, json=body, headers={
                "Cookie": f"{config.SESSION_COOKIE_NAME}={token}", "Origin": "https://testserver",
            })

        def denied(foreign: httpx.Response, absent: httpx.Response, victim: World) -> None:
            assert (absent.status_code, absent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
            assert (foreign.status_code, foreign.content) == (absent.status_code, absent.content)
            assert sorted(foreign.headers.multi_items()) == sorted(absent.headers.multi_items())
            assert foreign.headers["Cache-Control"] == "no-store"
            assert canary(victim) not in foreign.text + repr(foreign.headers.multi_items())

        for caller, victim in ((world, other), (other, world)):
            tool = tools[victim.user.user_id]
            for edit, key in ((False, tool.invocation_id), (True, victim.request.invocation_id)):
                path = route(victim, edit=edit)
                caller_path = route(caller, edit=edit)
                owner_response = send(victim, "GET", f"{path}/{key}")
                assert owner_response.status_code == 200
                assert owner_response.json()["status"] == state
                assert owner_response.json()["attempt"] == 1
                if state == "failed":
                    assert owner_response.json()["error"]["retryable"] is True
                    assert canary(victim) in owner_response.text
                for method, suffix in (("GET", ""), ("POST", "/cancel")):
                    for base in (path, caller_path):
                        denied(
                            send(caller, method, f"{base}/{key}{suffix}"),
                            send(caller, method, f"{base}/{missing}{suffix}"),
                            victim,
                        )
                if edit:
                    for base, scope in ((path, victim), (caller_path, caller)):
                        retry = {"schema_version": 1, "conversation_id": scope.request.conversation_id, "attempt": 1}
                        denied(send(caller, "POST", f"{base}/{key}/retry", retry),
                               send(caller, "POST", f"{base}/{missing}/retry", retry), victim)
                else:
                    # Resubmitting the same tool ID is the retry path. Keep the same foreign campaign and thread.
                    retry = tool.model_dump(mode="json")
                    denied(send(caller, "POST", path, retry),
                           send(caller, "POST", path, {**retry, "invocation_id": missing}), victim)
                assert send(victim, "GET", f"{path}/{key}").content == owner_response.content
    assert [durable_state(scope, tools[scope.user.user_id]) for scope in scopes] == initial
    blocked_execution.assert_not_called()
