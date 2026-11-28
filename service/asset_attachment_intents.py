"""Sparse, transactional markers for newly reserved, temporary attachment uploads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .campaign_store import Campaign, MissingParent, Staging, fake, pg, shared_rows
from .db import InMemoryDatabase, InMemoryTransaction, UnitOfWork
from .workbench_contracts import AssetKind

if TYPE_CHECKING:
    from .asset_store import AssetRow

ATTACHMENT_GRACE = timedelta(hours=24)
EXPIRE_ATTACHMENT_JOB = "asset.expire_attachment"
MAX_CANDIDATES = 1000

# A legacy cue can refer across campaigns through its unique asset_id FK.
# Purging that asset would cascade to the cue, even when they have different
# owners. Include this point lookup both before paging and under the asset lock.
_WITHOUT_CUE = "NOT EXISTS (SELECT 1 FROM campaign.audio_cues c WHERE c.asset_id = m.asset_id)"


@dataclass(frozen=True)
class AttachmentCandidate:
    asset_id: str
    campaign_id: str
    owner_id: int
    settled_at: datetime | None


def _markers(db: InMemoryDatabase) -> Staging[datetime | None]:
    return shared_rows(db, "asset_attachment_intents")


def claim_twin_attachment(db: InMemoryDatabase, unit: InMemoryTransaction, campaign_id: str, asset_id: str) -> None:
    """Consume the marker in the same transaction as its durable reference."""
    markers = _markers(db)
    if asset_id in markers.visible(unit):
        assets: Staging[AssetRow | None] = shared_rows(db, "assets")
        asset = assets.visible(unit).get(asset_id)
        if asset is not None and asset.campaign_id == campaign_id and asset.kind == AssetKind.IMAGE:
            if asset.state != "ready":
                raise MissingParent("attachment is unavailable")
            markers.remove(unit, asset_id)


class AttachmentIntents:
    def __init__(self, db: InMemoryDatabase | None = None) -> None:
        self._twin = db

    def seed(self, unit: UnitOfWork, asset_id: str) -> None:
        """Called only by the transaction which inserted the new asset."""
        if self._twin is None:
            pg(unit).conn.execute("INSERT INTO campaign.asset_attachment_intents (asset_id) VALUES (%s)", (asset_id,))
        else:
            _markers(self._twin).add(fake(unit), asset_id, None)

    def marker_exists(self, unit: UnitOfWork, asset_id: str) -> bool:
        """An unclaimed upload may temporarily be ineligible while a legacy cue references it."""
        if self._twin is None:
            return pg(unit).conn.execute(
                "SELECT 1 FROM campaign.asset_attachment_intents WHERE asset_id=%s", (asset_id,),
            ).fetchone() is not None
        return asset_id in _markers(self._twin).visible(fake(unit))

    def record_twin_state(self, unit: InMemoryTransaction, asset_id: str, state: str, changed_at: datetime) -> None:
        """Mirror the database trigger for the held asset, including physical parent deletion."""
        if self._twin is None:
            raise TypeError("twin attachment state requires the in-memory store")
        markers = _markers(self._twin)
        visible = markers.visible(unit)
        if asset_id in visible:
            if state in ("ready", "failed") and visible[asset_id] is None:
                markers.replace(unit, asset_id, changed_at)
            elif state == "deleted":
                markers.remove(unit, asset_id)

    def allows_discard(self, unit: UnitOfWork, asset_id: str, *, expired_only: bool, now: datetime) -> bool:
        """Read again after the account and asset locks. A committed claim has removed this row."""
        if self._twin is None:
            row = pg(unit).conn.execute(
                "SELECT m.settled_at FROM campaign.asset_attachment_intents m "
                f"WHERE m.asset_id=%s AND {_WITHOUT_CUE} FOR NO KEY UPDATE OF m",
                (asset_id,),
            ).fetchone()
            if row is None:
                return False
            settled_at = row[0]
        else:
            visible = _markers(self._twin).visible(fake(unit))
            if asset_id not in visible:
                return False
            settled_at = visible[asset_id]
        return not expired_only or (settled_at is not None and settled_at <= now - ATTACHMENT_GRACE)

    def lookup(self, unit: UnitOfWork, asset_id: str) -> AttachmentCandidate | None:
        """Worker lookup by opaque ID. Discard rechecks eligibility under the write locks."""
        if self._twin is None:
            row = pg(unit).conn.execute(
                "SELECT m.asset_id, a.campaign_id, c.owner_id, m.settled_at FROM campaign.asset_attachment_intents m "
                "JOIN campaign.assets a ON a.id=m.asset_id JOIN campaign.campaigns c ON c.id=a.campaign_id "
                f"WHERE m.asset_id=%s AND {_WITHOUT_CUE}", (asset_id,),
            ).fetchone()
            return AttachmentCandidate(*row) if row else None
        twin = fake(unit)
        visible = _markers(self._twin).visible(twin)
        if asset_id not in visible:
            return None
        assets: Staging[AssetRow | None] = shared_rows(self._twin, "assets")
        asset = assets.visible(twin).get(asset_id)
        if asset is None:
            return None
        campaigns: Staging[Campaign] = shared_rows(self._twin, "campaigns")
        campaign = campaigns.visible(twin).get(asset.campaign_id)
        if campaign is None:
            return None
        return AttachmentCandidate(asset_id, asset.campaign_id, campaign.owner_id, visible[asset_id])

    def expired_ids(self, unit: UnitOfWork, *, now: datetime, limit: int) -> list[str]:
        if type(limit) is not int or not 1 <= limit <= MAX_CANDIDATES:
            raise ValueError(f"attachment limit must be between 1 and {MAX_CANDIDATES}")
        cutoff = now - ATTACHMENT_GRACE
        if self._twin is None:
            rows = pg(unit).conn.execute(
                "SELECT m.asset_id FROM campaign.asset_attachment_intents m WHERE m.settled_at <= %s "
                f"AND {_WITHOUT_CUE} ORDER BY m.settled_at, m.asset_id LIMIT %s", (cutoff, limit),
            ).fetchall()
            return [row[0] for row in rows]
        visible = _markers(self._twin).visible(fake(unit))
        due = sorted((stamp, asset_id) for asset_id, stamp in visible.items() if stamp is not None and stamp <= cutoff)
        return [asset_id for _, asset_id in due[:limit]]
