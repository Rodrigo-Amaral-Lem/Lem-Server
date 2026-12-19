# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""Contract retention and physical deletion. Never load photo BLOBs to purge.

Purge lock order: catalogue -> contract -> charger/report -> photograph. API access takes a shared
contract lock; trash/restore/purge take an exclusive lock. PostgreSQL therefore
finishes an accepted operation before hiding/deleting its contract.
"""

from datetime import datetime, timedelta, timezone
import uuid

from fastapi import HTTPException
from sqlalchemy import select, delete, literal
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from .models import (
    Contract,
    ContractBranding,
    ContractReportStyle,
    ContractTrash,
    CoverageTrashLink,
    Assignment,
    Charger,
    Report,
    ReportCorrection,
    DeletedReport,
    OwnershipTransfer,
    Photo,
    ImportBatch,
    Audit,
    Intervention,
    DeletedIntervention,
    RemovedCharger,
    RemovedCoverage,
    MembershipRevision,
    WorkItemDraft,
    DetachedCharger,
)

RETENTION = timedelta(days=30)
MEMBERSHIP_RETENTION = timedelta(days=14)
INTERVENTION_RETENTION = timedelta(hours=48)


def check_membership_revision(db, kind, contract_id, member_id, expected):
    entry = db.get(MembershipRevision, (kind, contract_id, member_id))
    if expected != (entry.revision if entry else 0):
        raise HTTPException(409, "A associação do PCVE mudou. Atualize a lista antes de o retirar.")


def advance_membership_revision(db, kind, contract_id, member_id):
    # Called with the catalogue lock by every path that reattaches a membership.
    entry = db.get(MembershipRevision, (kind, contract_id, member_id))
    if entry:
        entry.revision += 1
    else:
        db.add(MembershipRevision(kind=kind, contract_id=contract_id, member_id=member_id, revision=1))


def purge_charger_reports(db, charger_id):
    """Caller holds the contract write lock. Preserve tombstones against delayed sync."""
    reports = select(Report.id).where(Report.charger_id == charger_id)
    db.execute(DeletedReport.__table__.insert().from_select(
        ["id", "charger_id", "owner_id", "status"],
        select(Report.id, Report.charger_id, Report.owner_id, Report.status).where(Report.charger_id == charger_id)))
    deleted = select(DeletedReport.id).where(DeletedReport.charger_id == charger_id)
    operations = (
        delete(ReportCorrection).where(ReportCorrection.id.in_(deleted) | ReportCorrection.source_id.in_(deleted)),
        delete(WorkItemDraft).where(WorkItemDraft.report_id.in_(reports)),
        delete(OwnershipTransfer).where(OwnershipTransfer.report_id.in_(deleted)),
        delete(Photo).where(Photo.report_id.in_(reports)),
        delete(Report).where(Report.charger_id == charger_id),
    )
    for operation in operations:
        db.execute(operation.execution_options(synchronize_session=False))
    from .revisions import purge_chargers
    purge_chargers(db, [charger_id])


def reattach_charger(db, charger, *, restore=False):
    """Reimporting after expiry starts a fresh membership without resurrecting reports."""
    charger_id = charger.id
    entry = db.get(RemovedCharger, charger_id)
    if entry is not None:
        if entry.purge_after <= utc_now().isoformat():
            if restore:
                return False
            purge_charger_reports(db, charger_id)
        db.delete(entry)
    detached = db.get(DetachedCharger, charger_id)
    if detached:
        advance_membership_revision(db, "preventive", charger.contract_id, charger_id)
        db.delete(detached)
    return True


def expire_coverage(db, cutoff, link=None):
    """Advance exactly the generations whose removal markers we discard under the catalogue lock."""
    criteria = [RemovedCoverage.purge_after <= cutoff]
    if link is not None:
        criteria.extend([RemovedCoverage.contract_id == link.contract_id,
                         RemovedCoverage.station_id == link.station_id])
    # A linked job may be purged before the membership sweep, or several jobs
    # may share one removal. Only the transaction that still sees the marker
    # can advance the generation. Use a single upsert even for large imports.
    due = select(literal("corrective"), RemovedCoverage.contract_id,
                 RemovedCoverage.station_id, literal(1)).where(*criteria)
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    revisions = insert(MembershipRevision).from_select(["kind", "contract_id", "member_id", "revision"], due)
    db.execute(revisions.on_conflict_do_update(
        index_elements=["kind", "contract_id", "member_id"],
        set_={"revision": MembershipRevision.revision + 1},
    ))
    db.execute(delete(RemovedCoverage).where(*criteria))


def purge_memberships(factory, instant=None):
    from .stations import lock_catalogue
    cutoff = (instant or utc_now()).isoformat()
    with factory() as db:
        due = list(db.scalars(select(RemovedCharger.charger_id).where(RemovedCharger.purge_after <= cutoff)))
        coverage_due = db.scalar(select(RemovedCoverage.contract_id).where(RemovedCoverage.purge_after <= cutoff).limit(1))
    for key in due:
        with factory.begin() as db:
            lock_catalogue(db)
            cid = db.scalar(select(Charger.contract_id).where(Charger.id == key))
            db.scalar(select(Contract.id).where(Contract.id == cid).with_for_update())
            entry = db.get(RemovedCharger, key)
            if entry and entry.purge_after <= cutoff:
                purge_charger_reports(db, key)
                db.delete(entry)
    if coverage_due:
        with factory.begin() as db:
            lock_catalogue(db)
            expire_coverage(db, cutoff)


def purge_contract(db, contract, entry, instant):
    """Caller holds the catalogue and contract locks throughout the purge."""
    from .work_orders import expire_contract_items

    cid = contract.id
    chargers = select(Charger.id).where(Charger.contract_id == cid)
    reports = select(Report.id).where(Report.charger_id.in_(chargers))
    removed_reports = select(DeletedReport.id).where(DeletedReport.charger_id.in_(chargers))
    # Freeze route points while the original chargers are still available.
    expire_contract_items(db, cid, entry.deleted_by, instant.isoformat())
    job = db.get(Intervention, cid)
    if job is not None:
        link = db.get(CoverageTrashLink, cid)
        if link:
            expire_coverage(db, instant.isoformat(), link)
        db.add(DeletedIntervention(id=cid, reference=contract.name))
        db.delete(job)
        db.flush()
    operations = [
        delete(WorkItemDraft).where(WorkItemDraft.report_id.in_(reports)),
        delete(ReportCorrection).where(ReportCorrection.contract_id == cid),
        delete(Photo).where(Photo.report_id.in_(reports)),
        delete(OwnershipTransfer).where(
            OwnershipTransfer.report_id.in_(reports)
            | OwnershipTransfer.report_id.in_(removed_reports)
        ),
        delete(Report).where(Report.charger_id.in_(chargers)),
        delete(DeletedReport).where(DeletedReport.charger_id.in_(chargers)),
        delete(ImportBatch).where(ImportBatch.contract_id == cid),
        delete(ContractBranding).where(ContractBranding.contract_id == cid),
        delete(ContractReportStyle).where(ContractReportStyle.contract_id == cid),
        delete(MembershipRevision).where(MembershipRevision.kind == "preventive", MembershipRevision.contract_id == cid),
        delete(Assignment).where(Assignment.contract_id == cid),
        delete(Charger).where(Charger.contract_id == cid),
    ]
    # Delete working attachments before shared originals, then remove chargers.
    from .revisions import purge_chargers
    for operation in operations:
        if operation.table.name == "chargers":
            purge_chargers(db, chargers)
        db.execute(operation.execution_options(synchronize_session=False))
    db.add(
        Audit(id=str(uuid.uuid4()), user_id=entry.deleted_by, action="contract.purge", target=cid)
    )
    db.delete(entry)
    db.flush()
    db.delete(contract)


def utc_now():
    return datetime.now(timezone.utc)


def purge_expired(factory, instant=None, only_contract=None):
    from .stations import lock_catalogue

    instant = instant or utc_now()
    # Keep each contract in its own transaction. SKIP LOCKED makes multiple API
    # workers safe, and a busy contract can be retried on the next minute's sweep.
    with factory() as db:
        query = select(ContractTrash.contract_id).where(ContractTrash.purge_after <= instant.isoformat())
        if only_contract is not None:
            query = query.where(ContractTrash.contract_id == only_contract)
        scopes = db.scalars(query).all()
    count = 0
    for cid in scopes:
        with factory() as db:
            # Use the same lock order as planning, closure and coverage recovery.
            lock_catalogue(db)
            contract = db.scalar(
                select(Contract)
                .where(Contract.id == cid)
                .with_for_update(skip_locked=only_contract is None)
            )
            if contract is None:
                continue
            entry = db.get(ContractTrash, cid)
            if entry is None or entry.purge_after > instant.isoformat():
                continue  # Another admin restored it while this sweep was queued.
            purge_contract(db, contract, entry, instant)
            db.commit()
            count += 1
    return count
