"""Run the scheduled expiry and operator paths through the real media jobs."""

from datetime import UTC, datetime, timedelta

import pytest
from _pg import needs_db
from test_asset_db import T0, Jobs, World, _act, _campaign, _jobs, _pg_world
from test_asset_db import dsn as dsn
from test_asset_db import world as world

from service import attachment_cleanup
from service.asset_attachment_intents import ATTACHMENT_GRACE, EXPIRE_ATTACHMENT_JOB, AttachmentIntents
from service.asset_store import DELETE_JOB, AssetRecord
from service.db import InMemoryDatabase


def upload(world: World, campaign: str, *, temporary: bool = True) -> AssetRecord:
    with world.db.transaction() as unit:
        return world.assets.create(
            unit, campaign, owner_id=world.owner, kind="image", media_type="image/png", size_bytes=1000,
            alt="A table map", temporary_attachment=temporary, now=T0,
        )


def ready(world: World, jobs: Jobs, record: AssetRecord) -> None:
    _act(world, record.campaign_id, record.id, "start_processing", now=T0 + timedelta(minutes=1))
    _act(world, record.campaign_id, record.id, "mark_ready", now=T0 + timedelta(minutes=2))
    jobs.put(record.object_key)
    jobs.put(record.object_key + "/preview")


def test_browser_close_after_ready_releases_quota_and_deletes_bytes_only_after_a_full_grace(world: World):
    jobs = _jobs(world)
    campaign = _campaign(world)
    temporary = upload(world, campaign)
    retained = upload(world, campaign, temporary=False)
    ready(world, jobs, temporary)
    ready(world, jobs, retained)
    expires = T0 + timedelta(minutes=2) + ATTACHMENT_GRACE
    assert jobs.run(expires - timedelta(microseconds=1)).failed == 0
    assert world.usage(campaign) == (1800, 2)
    pending, = [job for job in world.jobs() if job[1] == EXPIRE_ATTACHMENT_JOB]
    assert pending[2] == {"asset_id": temporary.id} and pending[4] == expires
    assert jobs.run(expires).failed == 0
    assert jobs.keys() == {retained.object_key, retained.object_key + "/preview"}
    assert temporary.id not in world.rows()
    assert world.usage(campaign) == (900, 1)
    assert jobs.run(expires + ATTACHMENT_GRACE).ran == 0


def test_preview_and_repeated_bounded_apply_share_the_scheduled_cleanup_path(world: World):
    jobs = _jobs(world)
    campaign = _campaign(world)
    for _ in range(3):
        ready(world, jobs, upload(world, campaign))
    intents = AttachmentIntents(world.db.real if isinstance(world.db.real, InMemoryDatabase) else None)
    now = T0 + ATTACHMENT_GRACE + timedelta(minutes=2)

    def batch(*, preview: bool, at=now) -> int:
        return attachment_cleanup.sweep_expired_attachments(
            world.db, world.assets, intents, now=at, limit=2, dry_run=preview,
        )

    before = world.jobs()
    assert batch(preview=True, at=now - timedelta(microseconds=1)) == 0
    assert batch(preview=True) == 2
    assert before == world.jobs() and world.usage(campaign) == (2700, 3)
    assert batch(preview=False) == 2
    assert world.usage(campaign) == (900, 1)
    assert sum(job[1] == DELETE_JOB for job in world.jobs()) == 2
    assert batch(preview=True) == batch(preview=False) == 1
    assert batch(preview=False) == 0
    assert len(jobs.keys()) == 6
    assert jobs.run(now).failed == 0
    assert not jobs.keys() and world.usage(campaign) == (0, 0)


def test_timed_out_temporary_upload_drops_its_private_failure_details_after_the_grace(world: World):
    jobs = _jobs(world)
    campaign = _campaign(world)
    temp = upload(world, campaign)
    retained = upload(world, campaign, temporary=False)
    failed_at = T0 + timedelta(hours=1)
    assert jobs.run(failed_at).failed == 0
    assert world.rows()[temp.id].state == world.rows()[retained.id].state == "failed"
    assert world.usage(campaign) == (0, 0)
    assert jobs.run(failed_at + ATTACHMENT_GRACE - timedelta(seconds=1)).failed == 0
    assert world.rows()[temp.id].alt == "A table map"
    assert jobs.run(failed_at + ATTACHMENT_GRACE).failed == 0
    assert temp.id not in world.rows() and world.rows()[retained.id].alt == "A table map"
    assert world.usage(campaign) == (0, 0)


@pytest.mark.parametrize("limit", ["0", "-1", "1001"])
def test_oversized_or_empty_operator_batches_are_refused_before_connecting(limit: str):
    with pytest.raises(SystemExit) as exc:
        attachment_cleanup.main(["--limit", limit])
    assert exc.value.code == 2


@needs_db
def test_operator_command_previews_and_applies_the_configured_database(dsn, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", dsn)
    test_world = _pg_world(dsn)
    old = datetime.now(UTC) - ATTACHMENT_GRACE - timedelta(hours=1)
    try:
        campaign = _campaign(test_world)
        with test_world.db.transaction() as unit:
            asset = test_world.assets.create(
                unit, campaign, owner_id=test_world.owner, kind="image", media_type="image/png",
                size_bytes=1000, alt="Private fixture", temporary_attachment=True, now=old,
            )
        _act(test_world, campaign, asset.id, "start_processing", now=old)
        _act(test_world, campaign, asset.id, "mark_ready", now=old)
        for args, expected in (
            ([], "Eligible reservations in this batch: 1"),
            (["--dry-run"], "Eligible reservations in this batch: 1"),
            (["--apply"], "Reservations released in this batch: 1"),
            (["--apply"], "Reservations released in this batch: 0"),
        ):
            assert attachment_cleanup.main(args) == 0
            assert capsys.readouterr().out.strip() == expected
    finally:
        test_world.db.real.close()
