"""Reconcile the offline scorecard with the tool route's observed calls and persisted usage."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from ingestion.retrieval import EMBED_MODEL, RetrievalResult, embed_query
from ingestion.workbench_eval.__main__ import evaluate, load_cases
from ingestion.workbench_eval.common import canonical_messages
from ingestion.workbench_eval.metering import Attempt, CapturedReply, Limits, Policy, Price, measure
from service import card_generation, usage_capture
from service.db import InMemoryDatabase
from service.model_catalog import DEFAULT_ALIAS
from service.tests import test_card_executors as cards
from service.tests.conftest import _fresh_rate_limits as _fresh_rate_limits
from service.usage_ledger import InMemoryUsageLedgerStore, LedgerWriter
from service.workbench_contracts import ToolId

# The ordinary authenticated route and executor wiring, with a synthetic model
# behind the real ProviderClientFactory and a controllable retrieval response.
world = cards.world
client = cards.client
pytestmark = pytest.mark.usefixtures("_fresh_rate_limits")
GENERATION_MODEL = "fixture-generator-v1"


def _policy(db: InMemoryDatabase, ledger: InMemoryUsageLedgerStore) -> Policy:
    prices = {}
    with db.transaction() as unit:
        for alias, incoming, outgoing in [(EMBED_MODEL, "2", None), (DEFAULT_ALIAS, "3", "5")]:
            price = Price(input=Decimal(incoming), cached_input=None, output=Decimal(outgoing) if outgoing else None)
            revision = ledger.add_price_revision(
                unit, provider="openai", alias=alias, effective_from=datetime.now(UTC) - timedelta(seconds=1),
                input_usd_per_mtok=price.input, cached_input_usd_per_mtok=None,
                output_usd_per_mtok=price.output, source="Synthetic test prices",
            )
            prices[alias] = {str(revision.id): price}
    limits = Limits(generation_provider="openai", generation_alias=DEFAULT_ALIAS, generation_model=GENERATION_MODEL,
                    min_quality=1, max_p95_ms=60000, max_attempts_per_case=3, max_usd_per_case=Decimal("0.01"))
    return Policy(prices={"openai": prices}, tools={"rules": limits})


@pytest.mark.parametrize("retry", [False, True], ids=["ordinary", "transient_then_success"])
def test_rules_qualification_matches_real_ledger_and_refuses_missing_attempts(
    world: cards.World, client: TestClient, monkeypatch: pytest.MonkeyPatch, retry: bool,
) -> None:
    case = load_cases()["ct-rules-001"]
    request = case.row["request"]
    passage, = request["passages"]
    source = passage["source"]
    chunk = replace(cards._chunk(1), chapter=source["chapter"], section=source["section"], page_start=source["page"])
    retrieval = RetrievalResult(chunks=[chunk], full_texts={chunk.chunk_id: passage["text"]}, top1_distance=0.1,
                                answerable=True, book_by_id={chunk.chunk_id: source["book"]})
    embedding_call = Mock(return_value=SimpleNamespace(usage=SimpleNamespace(prompt_tokens=7),
                                                       data=[SimpleNamespace(embedding=[0.25])]))

    def retrieve() -> RetrievalResult:
        # Production embed_query fires the scope's observer before/after the actual SDK method.
        assert embed_query(request["brief"], client=SimpleNamespace(embeddings=SimpleNamespace(create=embedding_call)))
        return retrieval

    world.rag = cards.FakeRag(cards.FakeRetriever(retrieve))
    monkeypatch.setattr(card_generation, "_new_nonce", lambda: "9" * 24)
    raw_reply = json.dumps(case.reference)
    world.llm.script = [raw_reply]
    if retry:
        world.llm.script.insert(0, openai.APIConnectionError(request=httpx.Request("POST", "https://fixture.invalid")))
    ledger_db = InMemoryDatabase()
    ledger = InMemoryUsageLedgerStore(ledger_db)
    policy = _policy(ledger_db, ledger)
    monkeypatch.setattr(usage_capture, "_ledger_provider", lambda: LedgerWriter(ledger, ledger_db))
    events: list[dict] = []
    monkeypatch.setattr(usage_capture, "_emit_record", lambda operation, fields: events.append(fields))
    table = world.table()
    invocation_id = "qualified_rules_01"
    start = time.perf_counter()
    finished = cards.post(client, table, invocation_id, tool=ToolId.RULES, brief=request["brief"])
    elapsed_ms = ceil((time.perf_counter() - start) * 1000)
    assert finished.status_code == 200 and finished.json()["status"] == "done"
    assert world.outcomes == ["card_generation:produced"]
    for call in world.llm.calls:
        assert canonical_messages(call["input"]) == case.input()["messages"]
    with world.db.transaction() as unit:
        admission, = world.stores.invocations.attempts(unit, table.owner, table.campaign, invocation_id)
    with ledger_db.transaction() as unit:
        rows = ledger.attempts_for_operation(unit, admission.operation_id)
        since = min(r.occurred_at for r in rows)
        until = max(r.occurred_at for r in rows) + timedelta(microseconds=1)
        cost = ledger.account_cost(unit, table.owner, since=since, until=until)
    expected_events = [("embedding", "ok", 0)]
    if retry:
        expected_events.append(("card_generation", "error", 0))
    expected_events.append(("card_generation", "ok", int(retry)))
    assert [(r.purpose, r.status, r.retry_index) for r in rows] == expected_events
    assert [(e["purpose"], e["status"], e["retry_index"]) for e in events] == expected_events

    # The transport counts independently of the observer/ledger. The synthetic
    # qualification pins the exact generation model alongside the run; the
    # production ledger itself stores an alias and a concrete price revision.
    observed = embedding_call.call_count + len(world.llm.calls)
    assert embedding_call.call_args.kwargs["model"] == EMBED_MODEL
    assert len(rows) == observed == (3 if retry else 2)
    attempts = [
        Attempt(
            attempt_index=r.attempt_index, purpose=r.purpose, status=r.status, provider=r.provider, alias=r.alias,
            model=EMBED_MODEL if r.purpose == "embedding" else GENERATION_MODEL,
            price_revision=str(r.price_revision_id), latency_ms=event["latency_ms"],
            input_tokens=r.input_tokens, cached_input_tokens=r.cached_input_tokens, output_tokens=r.output_tokens,
        )
        for r, event in zip(rows, events, strict=True)
    ]
    capture = CapturedReply(id=case.row["id"], context_sha256=case.digest(), output=raw_reply, finish_reason=None,
                            elapsed_ms=elapsed_ms, observed_attempt_count=observed, attempts=attempts)
    failures, total, counts = measure(capture, generation_purpose="card_generation", rules=True, abstained=False,
                                      policy=policy, limits=policy.tools["rules"])
    assert counts == {"embedding": 1, "card_generation": 1 + int(retry)}
    # 7 embedding input tokens plus 3 input and 5 output generation tokens.
    assert cost.usd == Decimal("0.000048")
    if retry:
        assert failures == {"unknown_tokens"} and total is None and cost.unknown_token_attempts == 1
    else:
        assert not failures and total == cost.usd and cost.unknown_token_attempts == 0

    def report(reply: CapturedReply) -> dict:
        return evaluate({case.row["id"]: case}, {case.row["id"]: reply.model_dump()}, policy)

    assert report(capture)["passed"] is (not retry)
    # Simulate an exporter losing a provider record and renumbering survivors.
    # In the retry case both successful purposes are present and fully priced.
    surviving = [attempts[0], attempts[-1].model_copy(update={"attempt_index": 1})] if retry else attempts[:-1]
    missing = capture.model_copy(update={"attempts": surviving})
    rejected = report(missing)
    assert not rejected["passed"]
    assert "incomplete_attempts" in rejected["tools"]["rules"]["failed_cases"][capture.id]
    assert rejected["tools"]["rules"]["total_usd"] is None

    replay = cards.post(client, table, invocation_id, tool=ToolId.RULES, brief=request["brief"])
    assert replay.json() == finished.json()
    assert embedding_call.call_count + len(world.llm.calls) == len(events) == observed
    with ledger_db.transaction() as unit:
        assert ledger.attempts_for_operation(unit, admission.operation_id) == rows
