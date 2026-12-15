# SPDX-License-Identifier: GPL-3.0-only
"""Stateless conflict detection for the first confirmation of an Excel preview."""
import hashlib
import json
import secrets
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from .models import (
    Charger, ContractChargerNote, CorrectiveCoverage, DetachedCharger, MembershipRevision,
)


def membership_state(db, kind, cid):
    """Fetch membership generations and note revisions without loading reports or note text."""
    revision = MembershipRevision
    if kind == "preventive":
        rows = (select(Charger.external_id, Charger.id, DetachedCharger.charger_id,
                       revision.revision, ContractChargerNote.revision)
                .outerjoin(DetachedCharger, DetachedCharger.charger_id == Charger.id)
                .outerjoin(ContractChargerNote, ContractChargerNote.charger_id == Charger.id)
                .outerjoin(revision, (revision.kind == kind) & (revision.contract_id == cid)
                           & (revision.member_id == Charger.id))
                .where(Charger.contract_id == cid))
        return {key: (member, detached, generation, note)
                for key, member, detached, generation, note in db.execute(rows)}
    if kind == "corrective":
        rows = (select(CorrectiveCoverage.station_id, revision.revision)
                .outerjoin(revision, (revision.kind == kind) & (revision.contract_id == cid)
                           & (revision.member_id == CorrectiveCoverage.station_id))
                .where(CorrectiveCoverage.contract_id == cid))
        return {station: generation or 0 for station, generation in db.execute(rows)}
    return {}


def row_state(record, station, memberships, kind):
    identifier = record["external_id"]
    if station is None:
        return [identifier, None]
    # Match the merge rules. A change to a column the workbook does not
    # write, or a protected identity value, cannot be lost in this import.
    verified = station.verified_fields or {}
    details = station.details or {}
    writable = {field: details.get(field) for field in record["details"] if field not in verified}
    member = None
    if kind == "preventive" and identifier in memberships:
        member = memberships[identifier]
        if "contract_notes" not in record:
            member = member[:-1]
    elif kind == "corrective":
        member = memberships.get(station.id)
    return [identifier, station.id, writable, member]


def preview_id(db, kind, cid, digest, mapping, records, stations, *, nonce=None):
    """Use a UUIDv8 so existing clients can echo the preview without extra form fields.

    The first 48 bits make equal previews distinct. The remaining 74 payload
    bits identify the request and its write targets across workers and restarts.
    This is a concurrency check, independent of authorization and durable receipts.
    """
    nonce = nonce or secrets.token_bytes(6)
    stamp = hashlib.sha256(nonce)
    stamp.update(json.dumps([kind, cid, digest, mapping], sort_keys=True).encode("utf-8"))
    memberships = membership_state(db, kind, cid)
    for record in records:
        station = stations.get(record["external_id"])
        state = row_state(record, station, memberships, kind)
        stamp.update(json.dumps(state, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    raw = bytearray(nonce + stamp.digest()[:10])
    raw[6] = 0x80 | (raw[6] & 0x0F)  # Version 8, application-defined UUID.
    raw[8] = 0x80 | (raw[8] & 0x3F)  # RFC 9562 variant.
    return UUID(bytes=bytes(raw))


def check_preview(operation_id, db, kind, cid, digest, mapping, records, stations):
    """Call under the catalogue lock, after checking the original commit receipt."""
    if operation_id is None or operation_id.version != 8:
        # Older servers issued random UUIDs. Direct imports may omit the ID.
        return
    current = preview_id(db, kind, cid, digest, mapping, records, stations, nonce=operation_id.bytes[:6])
    if operation_id != current:
        raise HTTPException(409, "Os dados da importação mudaram. Reveja o Excel e repita a pré-visualização.")
