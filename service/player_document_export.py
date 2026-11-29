"""Prepare a player-safe Markdown artifact from the table projection."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from . import table_projection
from .campaign_store import CampaignStore, MissingParent
from .db import TransactionalDatabase
from .document_store import DocumentStore
from .document_wire import DocumentUnsupported
from .reveal_store import RevealStore
from .reveals import check_mask
from .workbench_contracts import (
    AbilityKey,
    PlayerCopyCurrent,
    PlayerDocumentCopy,
    PlayerDocumentCopyRequest,
    ProjectedField,
    TableAssetRef,
    TableProjection,
)
from .workbench_registry import REGISTRY


class TableCopyUnavailable(Exception):
    """The table slot is empty, elsewhere, or no longer holds this document."""


class InvalidCopyMask(Exception):
    """The chosen mask cannot be projected from the current document."""


class CurrentCopyChanged(Exception):
    """The working version changed after the copy dialog sealed it."""


_MARKDOWN = re.compile(r"[\\\x60*_{}\[\]()#+\-.!<>|~&]")
_ABILITY_LABELS: dict[AbilityKey, str] = {
    "str": "Strength", "dex": "Dexterity", "con": "Constitution",
    "int": "Intelligence", "wis": "Wisdom", "cha": "Charisma",
}


def _literal(value: str) -> str:
    value = re.sub(r"//(?=\S)", "∕∕", value)
    value = re.sub(r"\bwww\.", lambda match: match[0][:-1] + "[.]", value, flags=re.IGNORECASE)
    value = value.replace("![", "!［")
    value = re.sub(r"\](?=[(:\[])", "］", value)
    value = re.sub(r"<(?=/?[a-z]|!|\?)", "‹", value, flags=re.IGNORECASE)
    return _MARKDOWN.sub(lambda match: "\\" + match[0], value)


def _markdown_field(field: ProjectedField) -> str:
    value = field.value
    if isinstance(value, str):
        return _literal(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, TableAssetRef):
        return "Attached image"
    if isinstance(value, dict):
        return "\n".join(f"- {label} {value[key]}" for key, label in _ABILITY_LABELS.items() if key in value)
    return "\n\n".join(
        "- " + _literal(item).replace("\n", "\n  ") if isinstance(item, str)
        else f"### {_literal(item.name)}\n\n{_literal(item.text)}"
        for item in value
    )


def _slug(value: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")[:40].rstrip("-") or "document"


def _artifact(
    projection: TableProjection, campaign_name: str, version_number: int,
    request: PlayerDocumentCopyRequest, now: datetime,
) -> PlayerDocumentCopy:
    doc_type = REGISTRY.document_type(projection.type.value)
    if doc_type is None:
        raise DocumentUnsupported("type")
    title = next(
        (field.value for field in projection.fields if field.key == "name" and isinstance(field.value, str)),
        doc_type.label,
    )
    labels = {**REGISTRY.common_field_labels, **doc_type.field_labels}
    sections = [f"# {_literal(title)}"]
    sections.extend(
        f"## {labels[field.key]}\n\n{_markdown_field(field)}" for field in projection.fields if field.key != "name"
    )
    return PlayerDocumentCopy(
        schema_version=request.schema_version, source=request.source.kind, type=projection.type,
        version_number=version_number, filename=f"{_slug(campaign_name)}-{_slug(title)}-players-{now:%Y%m%d}.md",
        markdown="\n\n".join(sections) + "\n",
    )


def prepare_player_document_copy(
    db: TransactionalDatabase, campaigns: CampaignStore, documents: DocumentStore, reveals: RevealStore,
    *, owner_id: int, campaign_id: str, document_id: str, request: PlayerDocumentCopyRequest, now: datetime,
) -> PlayerDocumentCopy:
    with db.transaction() as unit:
        campaign = campaigns.get(unit, campaign_id, owner_id=owner_id)
        if campaign is None or campaign.is_archived:
            raise MissingParent()
        if isinstance(request.source, PlayerCopyCurrent):
            record = documents.hold(unit, campaign_id, document_id)
            if record is None or record.is_archived:
                raise MissingParent()
            if request.source.expected_version is not None and request.source.expected_version != record.version.number:
                raise CurrentCopyChanged()
            doc_type = REGISTRY.document_type(record.type)
            if doc_type is None:
                raise DocumentUnsupported("type")
            if doc_type.type_version != record.type_version:
                raise DocumentUnsupported("type_version")
            mask = request.source.mask
            if check_mask(doc_type.id, record.data, mask):
                raise InvalidCopyMask()
            projection = table_projection.build(record.type, record.data, mask)
            if projection is None:
                raise DocumentUnsupported("unreadable")
            sealed = documents.seal(unit, campaign_id, document_id, now=now)
            if sealed is None or sealed.version.number != record.version.number or not sealed.version.is_sealed:
                raise DocumentUnsupported("unreadable")
            version_number = sealed.version.number
        else:
            record = documents.get(unit, campaign_id, document_id)
            if record is None or record.is_archived:
                raise MissingParent()
            picture = reveals.picture(unit, campaign_id, owner_id=owner_id, now=now)
            live = next((
                slot.live for slot in picture.entries if slot.audience_kind == "table" and slot.participant_id is None
            ), None) if picture else None
            if live is None or live.document_id != document_id:
                raise TableCopyUnavailable()
            if request.source.disclosure_id is not None and request.source.disclosure_id != live.disclosure_id:
                raise TableCopyUnavailable()
            pinned = documents.snapshot(unit, campaign_id, document_id, live.version)
            if pinned is None or not pinned.version.is_sealed:
                raise TableCopyUnavailable()
            doc_type = REGISTRY.document_type(pinned.type)
            if doc_type is None:
                raise DocumentUnsupported("type")
            if doc_type.type_version != pinned.type_version:
                raise DocumentUnsupported("type_version")
            projection = table_projection.build(pinned.type, pinned.data, live.mask)
            if projection is None:
                raise DocumentUnsupported("unreadable")
            version_number = pinned.version.number
    return _artifact(projection, campaign.name, version_number, request, now)
