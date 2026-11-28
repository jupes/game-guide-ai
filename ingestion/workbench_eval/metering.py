"""Apply a qualification policy to captured Workbench attempt records."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from service.usage_capture import PURPOSES
from service.usage_ledger import MAX_RATE, Outcome, Rates, price_attempt

Count = Annotated[int, Field(ge=0, le=2**31 - 1, strict=True)]
Milliseconds = Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)]
Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Rate = Annotated[Decimal, Field(ge=0, le=MAX_RATE, decimal_places=6, allow_inf_nan=False)]
Identifier = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_.:/@-]+$")]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Price(InputModel):
    input: Rate
    cached_input: Rate | None
    output: Rate | None


class Limits(InputModel):
    generation_provider: Identifier
    generation_alias: Identifier
    generation_model: Identifier
    min_quality: Annotated[float, Field(gt=0, le=1, strict=True)]
    max_p95_ms: Milliseconds
    max_attempts_per_case: Count
    max_usd_per_case: Money


class Policy(InputModel):
    tools: dict[str, Limits]
    # Each lookup requires a provider, model alias and price revision.
    prices: dict[str, dict[str, dict[str, Price]]]


class Attempt(InputModel):
    attempt_index: Count
    purpose: str
    status: Literal["ok", "error"]
    provider: Identifier
    alias: Identifier
    model: Identifier
    price_revision: str | None
    latency_ms: Milliseconds
    input_tokens: Count | None
    cached_input_tokens: Count | None
    output_tokens: Count | None


class CapturedReply(InputModel):
    id: str
    context_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    # Production parses raw response text, including duplicate-key and envelope checks.
    output: str | None
    finish_reason: str | None
    elapsed_ms: Milliseconds
    observed_attempt_count: Count
    attempts: list[Attempt]


def measure(
    capture: CapturedReply, *, generation_purpose: str, rules: bool, abstained: bool, policy: Policy, limits: Limits,
) -> tuple[set[str], Decimal | None, Counter[str]]:
    """Count and price every attempt, including unsuccessful retries and structuring."""
    failures: set[str] = set()
    rows = capture.attempts
    if (len(rows) != capture.observed_attempt_count
            or sorted(row.attempt_index for row in rows) != list(range(len(rows)))):
        failures.add("incomplete_attempts")
    # Retrieval and provider attempts in a Workbench invocation run serially.
    # Allow one millisecond for a wall clock exported at coarser precision.
    if max((row.latency_ms for row in rows), default=0) > capture.elapsed_ms or (
        sum(row.latency_ms for row in rows) > capture.elapsed_ms + 1
    ):
        failures.add("invalid_latency")
    ordered = sorted(rows, key=lambda row: row.attempt_index)
    embeddings = [row for row in ordered if row.purpose == "embedding"]
    if rules and (not embeddings or embeddings[-1].status != "ok"):
        failures.add("missing_retrieval_attempt")
    if abstained:
        if any(row.purpose != "embedding" for row in rows):
            failures.add("unexpected_generation_attempt")
    else:
        generations = [row for row in ordered if row.purpose == generation_purpose]
        if not generations or generations[-1].status != "ok":
            failures.add("missing_generation_attempt")
        elif rules and embeddings and embeddings[-1].attempt_index >= generations[0].attempt_index:
            failures.add("missing_retrieval_attempt")

    total = Decimal(0)
    counts: Counter[str] = Counter()
    for row in rows:
        if row.purpose == generation_purpose and (row.provider, row.alias, row.model) != (
            limits.generation_provider, limits.generation_alias, limits.generation_model,
        ):
            failures.add("wrong_generation_model")
        if row.purpose not in PURPOSES:
            failures.add("unknown_attempt_purpose")
        else:
            counts[row.purpose] += 1
        if row.cached_input_tokens is not None and (
            row.input_tokens is None or row.cached_input_tokens > row.input_tokens
        ):
            failures.add("invalid_token_counts")
        if row.purpose == "embedding" and row.output_tokens not in (None, 0):
            failures.add("invalid_token_counts")
        revisions = policy.prices.get(row.provider, {}).get(row.alias, {})
        price = revisions.get(row.price_revision) if row.price_revision is not None else None
        outcome, cost = price_attempt(
            purpose=row.purpose, input_tokens=row.input_tokens, cached_input_tokens=row.cached_input_tokens,
            output_tokens=row.output_tokens,
            rates=Rates(price.input, price.cached_input, price.output) if price else None,
        )
        if outcome is not Outcome.PRICED:
            failures.add(outcome.value)
        total += cost
    # An incomplete record has no trustworthy total, even if the observed rows are priced.
    return failures, None if failures else total, counts
