"""Property-based and race tests for invite redemption (InMemoryAuthStore).

The deterministic race test forces two redemptions of one invite to overlap at
the redeemability check, which is where an unlocked check-then-write lets both
succeed. The stateful test walks the single-threaded lifecycle rules — unknown,
expired, revoked, used, duplicate email — and checks each failed redemption
leaves the store untouched.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from service.auth_store import EmailTaken, InMemoryAuthStore, User
from service.invites import (
    Invite,
    InviteAlreadyUsed,
    InviteExpired,
    InviteNotFound,
    InviteRevoked,
)

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=UTC)
EARLIER = NOW - timedelta(days=1)
LATER = NOW + timedelta(days=1)


def test_concurrent_redemptions_of_one_invite_create_one_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two threads that both pass check_redeemable must still create one user."""
    store = InMemoryAuthStore()
    store.seed_invite("tok")

    barrier = threading.Barrier(2, timeout=2)
    original = Invite.check_redeemable

    def synchronized_check(self: Invite, now: datetime | None = None) -> None:
        original(self, now)
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            # Once the store holds its lock across redemption, the second
            # thread waits at the lock and never reaches the barrier.
            pass

    monkeypatch.setattr(Invite, "check_redeemable", synchronized_check)

    outcomes: dict[int, User | Exception] = {}

    def redeem(index: int) -> None:
        try:
            outcomes[index] = store.redeem_invite("tok", f"u{index}@example.com", "hash")
        except Exception as exc:  # recorded for the assertions below
            outcomes[index] = exc

    threads = [threading.Thread(target=redeem, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    winners = [value for value in outcomes.values() if isinstance(value, User)]
    failures = [value for value in outcomes.values() if isinstance(value, Exception)]
    assert len(winners) == 1, f"expected exactly one redemption to succeed, got {outcomes}"
    assert len(failures) == 1 and isinstance(failures[0], InviteAlreadyUsed), outcomes
    assert len(store._users) == 1
    invite = store.get_invite("tok")
    assert invite is not None
    assert invite.used_by == winners[0].id


TOKENS = ("live", "boundary", "expired")
EXPIRIES = {
    "live": LATER,
    "boundary": NOW,
    "expired": NOW - timedelta(seconds=1),
}
NOWS = (EARLIER, NOW, LATER)
EMAILS = ("a@example.com", "A@example.com", "b@example.com")
UNKNOWN_TOKENS = ("missing-a", "missing-b")


class InviteLifecycle(RuleBasedStateMachine):
    """Model the single-threaded invite lifecycle and compare with the store."""

    def __init__(self) -> None:
        super().__init__()
        self.store = InMemoryAuthStore()
        self.states: dict[str, str] = {}
        self.successes: dict[str, int] = {}
        self.registered: set[str] = set()

    @initialize()
    def seed(self) -> None:
        for token in TOKENS:
            self.store.seed_invite(token, expires_at=EXPIRIES[token])
            self.states[token] = "unused"
            self.successes[token] = 0
        self.registered = set()

    def _snapshot_invites(
        self,
    ) -> tuple[tuple[str, datetime | None, int | None, datetime | None], ...]:
        snapshot = []
        for token in TOKENS:
            invite = self.store.get_invite(token)
            if invite is not None:
                snapshot.append((token, invite.used_at, invite.used_by, invite.revoked_at))
        return tuple(snapshot)

    def _expected_error(
        self, token: str, email: str, now: datetime,
    ) -> type[Exception] | None:
        state = self.states[token]
        if state == "revoked":
            return InviteRevoked
        if state == "used":
            return InviteAlreadyUsed
        if EXPIRIES[token] <= now:
            return InviteExpired
        if email.lower() in self.registered:
            return EmailTaken
        return None

    @rule(
        token=st.sampled_from(TOKENS),
        email=st.sampled_from(EMAILS),
        now=st.sampled_from(NOWS),
    )
    def redeem(self, token: str, email: str, now: datetime) -> None:
        invite = self.store.get_invite(token)
        assert invite is not None
        before_users = len(self.store._users)
        before_fields = (invite.used_at, invite.used_by, invite.revoked_at)
        expected = self._expected_error(token, email, now)
        if expected is not None:
            with pytest.raises(expected):
                self.store.redeem_invite(token, email, "hash", now=now)
            assert len(self.store._users) == before_users
            assert (invite.used_at, invite.used_by, invite.revoked_at) == before_fields
            return

        user = self.store.redeem_invite(token, email, "hash", now=now)
        assert user.id == before_users + 1
        assert invite.used_at == now
        assert invite.used_by == user.id
        self.states[token] = "used"
        self.successes[token] += 1
        assert self.successes[token] == 1
        self.registered.add(email.lower())

        # Once spent, the same token must never redeem again, even for a fresh
        # email, and the failed attempt must not create another account.
        before_users = len(self.store._users)
        before_fields = (invite.used_at, invite.used_by, invite.revoked_at)
        with pytest.raises(InviteAlreadyUsed):
            self.store.redeem_invite(token, "second@example.com", "hash", now=now)
        assert len(self.store._users) == before_users
        assert (invite.used_at, invite.used_by, invite.revoked_at) == before_fields

    @rule(token=st.sampled_from(TOKENS))
    def revoke(self, token: str) -> None:
        invite = self.store.get_invite(token)
        assert invite is not None
        before_users = len(self.store._users)
        before_fields = (invite.used_at, invite.used_by, invite.revoked_at)
        expected = self.states[token] == "unused"
        assert self.store.revoke_invite(token) is expected
        assert len(self.store._users) == before_users
        if not expected:
            assert (invite.used_at, invite.used_by, invite.revoked_at) == before_fields
            return

        assert invite.revoked_at is not None
        assert (invite.used_at, invite.used_by) == before_fields[:2]
        self.states[token] = "revoked"
        after_fields = (invite.used_at, invite.used_by, invite.revoked_at)
        with pytest.raises(InviteRevoked):
            self.store.redeem_invite(token, "probe@example.com", "hash", now=NOW)
        assert (invite.used_at, invite.used_by, invite.revoked_at) == after_fields

    @rule(
        token=st.sampled_from(UNKNOWN_TOKENS),
        email=st.sampled_from(EMAILS),
        now=st.sampled_from(NOWS),
    )
    def redeem_unknown(self, token: str, email: str, now: datetime) -> None:
        before_users = len(self.store._users)
        before_invites = self._snapshot_invites()
        with pytest.raises(InviteNotFound):
            self.store.redeem_invite(token, email, "hash", now=now)
        assert len(self.store._users) == before_users
        assert token not in self.store._invites
        assert self._snapshot_invites() == before_invites

    @invariant()
    def store_matches_model(self) -> None:
        assert len(self.store._users) == len(self.registered)
        folded = [user.email.lower() for user in self.store._users]
        assert len(folded) == len(set(folded))
        for token in TOKENS:
            invite = self.store.get_invite(token)
            assert invite is not None
            state = self.states[token]
            if state == "used":
                assert invite.used_at is not None
                assert invite.used_by is not None
                assert any(user.id == invite.used_by for user in self.store._users)
                assert invite.revoked_at is None
                assert self.successes[token] == 1
            elif state == "revoked":
                assert invite.revoked_at is not None
                assert invite.used_at is None
                assert invite.used_by is None
                assert self.successes[token] == 0
            else:
                assert invite.used_at is None
                assert invite.used_by is None
                assert invite.revoked_at is None
                assert self.successes[token] == 0
        assert all(count <= 1 for count in self.successes.values())


InviteLifecycle.TestCase.settings = settings(
    max_examples=50, stateful_step_count=30, deadline=None,
)

TestInviteLifecycle = InviteLifecycle.TestCase
