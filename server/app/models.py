# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

# Persistent schema shared by SQLite development/tests and PostgreSQL deployment.
# create_all creates missing tables; it is not an automatic column-migration system.
# Keep storage identifiers stable across app branding changes. See docs/architecture-and-api.md in the Server repository.

import os, json, uuid
from datetime import datetime, timezone
from sqlalchemy import (
    create_engine,
    case,
    func,
    String,
    Integer,
    Text,
    JSON,
    LargeBinary,
    ForeignKey,
    UniqueConstraint,
    Index,
    text,
    inspect,
    select,
)
from .import_profiles import clean_station_details, is_contract_notes, normalize_contract_notes, normalize_station_power
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker, relationship


def now():
    return datetime.now(timezone.utc).isoformat()


class Base(DeclarativeBase):
    pass


class AccountAdminLock(Base):
    """Singleton serializes console account changes, revocation and last-admin checks.

    Login shares this lock when issuing a token. Authenticated requests lock
    only their User rows, allowing unrelated normal work.
    """

    __tablename__ = "account_admin_lock"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)


# Login roles are admin/tech. Console-only system and anonymized deleted UUIDs
# retain audit/ownership foreign keys but are denied login and active listings.
# password contains a salted scrypt representation, never recoverable plaintext.
class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    password: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(10), default="tech")


# Store the SHA-256 token digest and UTC expiry; never the raw bearer token.
class SessionToken(Base):
    __tablename__ = "sessions"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    expires: Mapped[str] = mapped_column(String(50))


class EntraIdentity(Base):
    __tablename__ = "entra_identities"
    __table_args__ = (UniqueConstraint("tenant_id", "object_id"),)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    object_id: Mapped[str] = mapped_column(String(36))


class AuthInstallation(Base):
    __tablename__ = "auth_installation"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(Text)


class ClientPublication(Base):
    """An operator publishes one closed revision to the assigned contract clients."""
    __tablename__ = "client_publications"
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), primary_key=True)
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)


class Contract(Base):
    __tablename__ = "contracts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    company: Mapped[str] = mapped_column(String(120))
    year: Mapped[int] = mapped_column(Integer)
    semester: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(240), unique=True)


class CorrectiveContract(Base):
    __tablename__ = "corrective_contracts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    company: Mapped[str] = mapped_column(String(120))
    name: Mapped[str] = mapped_column(String(240), unique=True)
    start: Mapped[str] = mapped_column(String(10))
    end: Mapped[str] = mapped_column(String(10))


class CorrectiveCreationReceipt(Base):
    """Keep the original request identity independent of later catalogue edits."""
    __tablename__ = "corrective_creation_receipts"
    contract_id: Mapped[str] = mapped_column(ForeignKey("corrective_contracts.id", ondelete="CASCADE"),
                                             primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))


class CorrectiveCoverage(Base):
    __tablename__ = "corrective_coverage"
    contract_id: Mapped[str] = mapped_column(ForeignKey("corrective_contracts.id"), primary_key=True)
    station_id: Mapped[str] = mapped_column(ForeignKey("stations.id"), primary_key=True, index=True)


class Intervention(Base):
    """One job, one report scope, independent of coverage and other visits to the station.

    The scope and its sole Charger use the job UUID so existing report storage,
    permissions, offline uploads and corrections can address the visit directly.
    Only corrective_contract_id represents a commercial contract for this job.
    """
    __tablename__ = "interventions"
    id: Mapped[str] = mapped_column(ForeignKey("contracts.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    corrective_contract_id: Mapped[str | None] = mapped_column(ForeignKey("corrective_contracts.id"))
    created: Mapped[str] = mapped_column(String(50), default=now)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    request_digest: Mapped[str] = mapped_column(String(64))


# Separate table permits a non-destructive upgrade of existing installations.
# Brand artwork is retained independently of future catalogue updates.
class ContractBranding(Base):
    __tablename__ = "contract_branding"
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id"), primary_key=True)
    logos: Mapped[list] = mapped_column(JSON)


class ContractReportStyle(Base):
    """Presentation settings have their own revision, independent of report answers."""
    __tablename__ = "contract_report_styles"
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id"), primary_key=True)
    issuer: Mapped[str] = mapped_column(String(20), default="Lem")
    revision: Mapped[int] = mapped_column(Integer, default=1)


# Active contracts have no row here. All dependent data stays in place until expiry.
class ContractTrash(Base):
    __tablename__ = "contract_trash"
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id"), primary_key=True)
    deleted_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    deleted_at: Mapped[str] = mapped_column(String(50))
    purge_after: Mapped[str] = mapped_column(String(50), index=True)


# Composite key grants one technician access to one contract.
class Assignment(Base):
    __tablename__ = "assignments"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id"), primary_key=True)


# One independent physical station can be maintained under several contracts.
class Station(Base):
    __tablename__ = "stations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(200), unique=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    verified_fields: Mapped[dict] = mapped_column(JSON, default=dict)
    updated: Mapped[str] = mapped_column(String(50), default=now)


class StationCatalogueLock(Base):
    __tablename__ = "station_catalogue_lock"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)


# Historical table name/UUIDs are retained as contract memberships, so reports
# and permissions stay scoped to their original contract during upgrades.
class Charger(Base):
    __tablename__ = "chargers"
    __table_args__ = (UniqueConstraint("contract_id", "external_id"),
                      Index("ix_chargers_contract_station", "contract_id", "station_id", unique=True),
                      Index("ix_chargers_station", "station_id"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id"))
    station_id: Mapped[str | None] = mapped_column(ForeignKey("stations.id"), nullable=True)
    external_id: Mapped[str] = mapped_column(String(200))
    # Kept only to retain the exact legacy import during migration/recovery.
    legacy_details: Mapped[dict] = mapped_column("details", JSON, default=dict, deferred=True)
    station: Mapped[Station | None] = relationship(lazy="selectin")
    contract_note: Mapped["ContractChargerNote | None"] = relationship(cascade="all, delete-orphan")

    @property
    def details(self):
        return self.station.details if self.station is not None else self.legacy_details

    @details.setter
    def details(self, value):
        if self.station is not None:
            self.station.details = value
            self.station.updated = now()
        else:
            self.legacy_details = value


class ContractChargerNote(Base):
    """One instruction per contract membership. A missing row means empty revision zero."""
    __tablename__ = "contract_charger_notes"
    charger_id: Mapped[str] = mapped_column(ForeignKey("chargers.id", ondelete="CASCADE"), primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)


def set_contract_notes(charger, value):
    note = charger.contract_note
    if value == (note.text if note else ""):
        return False
    if note is None:
        charger.contract_note = ContractChargerNote(text=value, revision=1)
    else:
        # Clearing also advances the revision, protecting against stale editors.
        note.text = value
        note.revision += 1
    return True


class DetachedCharger(Base):
    """Keep membership UUIDs for existing reports after removal from a contract."""
    __tablename__ = "detached_chargers"
    charger_id: Mapped[str] = mapped_column(ForeignKey("chargers.id", ondelete="CASCADE"), primary_key=True)


def attached_charger():
    return ~select(DetachedCharger.charger_id).where(DetachedCharger.charger_id == Charger.id).exists()


class RemovedCharger(Base):
    """Only explicit removals made under the 14-day policy have a deadline."""
    __tablename__ = "removed_charger_deadlines"
    charger_id: Mapped[str] = mapped_column(ForeignKey("chargers.id", ondelete="CASCADE"), primary_key=True)
    purge_after: Mapped[str] = mapped_column(String(50), index=True)


class RemovedCoverage(Base):
    __tablename__ = "removed_corrective_coverage"
    contract_id: Mapped[str] = mapped_column(ForeignKey("corrective_contracts.id"), primary_key=True)
    station_id: Mapped[str] = mapped_column(ForeignKey("stations.id"), primary_key=True)
    purge_after: Mapped[str] = mapped_column(String(50), index=True)


class MembershipRevision(Base):
    """Restoring or expiring a membership invalidates removal retries from its previous generation."""
    __tablename__ = "membership_revisions"
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    contract_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    member_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)


class CoverageTrashLink(Base):
    """Identify exactly the intervention scopes removed with a commercial membership."""
    __tablename__ = "coverage_trash_links"
    job_id: Mapped[str] = mapped_column(ForeignKey("contract_trash.contract_id", ondelete="CASCADE"), primary_key=True)
    contract_id: Mapped[str] = mapped_column(ForeignKey("corrective_contracts.id"), index=True)
    station_id: Mapped[str] = mapped_column(ForeignKey("stations.id"))


class DeletedIntervention(Base):
    __tablename__ = "deleted_interventions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    reference: Mapped[str] = mapped_column(String(240), unique=True)


class DataMigration(Base):
    __tablename__ = "completed_data_migrations"
    name: Mapped[str] = mapped_column(String(80), primary_key=True)


def clean_existing_station_data(engine):
    # The marker and both updates commit together. Concurrent startup waits
    # for the first transaction; an interrupted cleanup is retried.
    with engine.begin() as connection:
        claimed = connection.execute(text(
            "INSERT INTO completed_data_migrations (name) VALUES ('pcve-contract-notes-v1') "
            "ON CONFLICT (name) DO NOTHING RETURNING name"
        )).first()
        if claimed is None:
            return
        for model in (Station, Charger):
            table = model.__table__
            for key, data in connection.execute(select(table.c.id, table.c.details)):
                # Only a legacy membership's own import can establish a contract
                # of origin. Never fan a shared station's raw source out to its contracts.
                if model is Charger and data:
                    source = data.get("source")
                    fields = {**source, **data} if isinstance(source, dict) else data
                    raw = next((v for k, v in fields.items() if is_contract_notes(k) and v), "")
                    value = normalize_contract_notes(raw)
                    if value:
                        connection.execute(text(
                            "INSERT INTO contract_charger_notes (charger_id, text, revision) "
                            "VALUES (:id, :value, 1) ON CONFLICT (charger_id) DO NOTHING"
                        ), {"id": key, "value": value})
                clean = clean_station_details(data, repair_legacy_cedillas=True)
                if data and clean != data:
                    values = {"details": clean}
                    if model is Station:
                        values["updated"] = now()
                    connection.execute(table.update().where(table.c.id == key).values(**values))


def migrate_station_power(engine):
    """Relabel existing catalogue values once, without changing their magnitude."""
    with engine.begin() as connection:
        claimed = connection.execute(text(
            "INSERT INTO completed_data_migrations (name) VALUES ('station-power-kva-v1') "
            "ON CONFLICT (name) DO NOTHING RETURNING name"
        )).first()
        if claimed is None:
            return
        # SQLite already holds the write lock from claiming the marker. In
        # PostgreSQL serialize against edits and Excel imports during startup.
        connection.execute(select(StationCatalogueLock.id).with_for_update())
        table = Station.__table__
        rows = select(table.c.id, table.c.details).order_by(table.c.id)
        for key, details in connection.execute(rows.execution_options(yield_per=500)):
            normalized = normalize_station_power(details or {})
            if normalized != details:
                connection.execute(table.update().where(table.c.id == key).values(
                    details=normalized, updated=now()))


# Mutable owner-controlled draft or immutable closed report. snapshot/template freeze
# context at creation; payload contains answers/notes and optional source-report lineage.
class Report(Base):
    __tablename__ = "reports"
    __table_args__ = (Index("ix_reports_charger_updated", "charger_id", "updated"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    charger_id: Mapped[str] = mapped_column(ForeignKey("chargers.id"))
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(10), default="draft")
    payload: Mapped[dict] = mapped_column(JSON)
    snapshot: Mapped[dict] = mapped_column(JSON)
    template: Mapped[dict] = mapped_column(JSON)
    started: Mapped[str] = mapped_column(String(50), default=now)
    updated: Mapped[str] = mapped_column(String(50), default=now)
    finished: Mapped[str | None] = mapped_column(String(50), nullable=True)


class WorkOrder(Base):
    __tablename__ = "work_orders"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True)
    start: Mapped[str] = mapped_column(String(10))
    due: Mapped[str] = mapped_column(String(10))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    completed: Mapped[str | None] = mapped_column(String(50))
    followers: Mapped[list] = mapped_column(JSON)
    items: Mapped[list["WorkItem"]] = relationship(order_by="WorkItem.position",
                                                    cascade="all, delete-orphan")


class WorkOrderHours(Base):
    __tablename__ = "work_order_hours"
    order_id: Mapped[str] = mapped_column(ForeignKey("work_orders.id", ondelete="CASCADE"), primary_key=True)
    start: Mapped[str] = mapped_column(String(5))
    due: Mapped[str] = mapped_column(String(5))


class RoutePlaceRevision(Base):
    __tablename__ = "route_place_revisions"
    place_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)


class WorkRoute(Base):
    __tablename__ = "work_routes"
    order_id: Mapped[str] = mapped_column(ForeignKey("work_orders.id", ondelete="CASCADE"), primary_key=True)
    plan: Mapped[dict] = mapped_column(JSON)
    reviewed: Mapped[str] = mapped_column(String(64), default="")
    # Keep LEM's own snapshots and actual times separate from provider forecasts.
    history: Mapped[dict] = mapped_column(JSON, default=dict)
    closed: Mapped[str | None] = mapped_column(String(50))


class RouteEventCorrection(Base):
    """Append-only changes to a technician's confirmation, ordered by order revision."""
    __tablename__ = "route_event_corrections"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("work_routes.order_id", ondelete="CASCADE"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSON)


class RemovedRouteHistory(Base):
    __tablename__ = "removed_work_route_history"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("work_orders.id", ondelete="CASCADE"), index=True)
    snapshot: Mapped[dict] = mapped_column(JSON)
    removed: Mapped[str] = mapped_column(String(50))


class RoutePreview(Base):
    """Short-lived proof of a server calculation, without storing travel estimates."""
    __tablename__ = "route_previews"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(36), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    expires: Mapped[str] = mapped_column(String(50), index=True)


class WorkItem(Base):
    __tablename__ = "work_order_items"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("work_orders.id"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    # Stable target references and display snapshots survive contract retention/purge.
    # Later maintenance kinds can address a station directly without a contract.
    target: Mapped[str] = mapped_column(String(36), index=True)
    contract_id: Mapped[str | None] = mapped_column(String(36), index=True)
    contract_name: Mapped[str | None] = mapped_column(String(240))
    station_id: Mapped[str | None] = mapped_column(String(36))
    client: Mapped[str] = mapped_column(String(120))
    external_id: Mapped[str] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(12), default="pending")
    report_id: Mapped[str | None] = mapped_column(String(36), index=True)
    note: Mapped[str] = mapped_column(Text, default="")
    resolved_by: Mapped[str | None] = mapped_column(String(36))
    resolved_at: Mapped[str | None] = mapped_column(String(50))
    resolved_before_start: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


class WorkOrderCancellation(Base):
    __tablename__ = "work_order_cancellations"
    order_id: Mapped[str] = mapped_column(ForeignKey("work_orders.id"), primary_key=True)
    cancelled_at: Mapped[str] = mapped_column(String(50))
    actor_id: Mapped[str] = mapped_column(String(36))


class DeletedWorkOrder(Base):
    """Keep allocated identities so a delayed creation retry cannot resurrect an order."""
    __tablename__ = "deleted_work_order_ids"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True)


class ExpiredVisitDraft(Base):
    """An existing report retains its original visit when that order expires."""
    __tablename__ = "expired_visit_drafts"
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(36))


class WorkItemDraft(Base):
    # Snapshot competing drafts at resolution. Replanning the ID must not
    # make drafts created on a later visit part of the earlier order.
    __tablename__ = "work_order_recovery_drafts"
    item_id: Mapped[str] = mapped_column(ForeignKey("work_order_items.id", ondelete="CASCADE"), primary_key=True)
    report_id: Mapped[str] = mapped_column(String(36), primary_key=True, index=True)


class WorkAssignee(Base):
    __tablename__ = "work_order_assignees"
    order_id: Mapped[str] = mapped_column(ForeignKey("work_orders.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True, index=True)


class WorkNotice(Base):
    __tablename__ = "work_order_notices"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("work_orders.id"), index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text)
    created: Mapped[str] = mapped_column(String(50), default=now)
    day: Mapped[str | None] = mapped_column(String(10))


class NoticeReceipt(Base):
    __tablename__ = "work_order_notice_receipts"
    notice_id: Mapped[str] = mapped_column(ForeignKey("work_order_notices.id", ondelete="CASCADE"), primary_key=True)
    device: Mapped[str] = mapped_column(String(36), primary_key=True)


# Independent correction history survives source deletion and records replacement links.
class ReportCorrection(Base):
    __tablename__ = "report_corrections"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id"), index=True)
    source_id: Mapped[str] = mapped_column(String(36), index=True)
    source_revision: Mapped[int] = mapped_column(Integer)
    editor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    original_owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    state: Mapped[str] = mapped_column(String(12), default="editing")
    photo_map: Mapped[dict] = mapped_column(JSON)
    identity_baseline: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    commit_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created: Mapped[str] = mapped_column(String(50), default=now)
    committed: Mapped[str | None] = mapped_column(String(50), nullable=True)


# Permanent deletion tombstone prevents a stale device from recreating this UUID.
class DeletedReport(Base):
    __tablename__ = "deleted_reports"
    __table_args__ = (Index("ix_deleted_reports_charger", "charger_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    charger_id: Mapped[str] = mapped_column(ForeignKey("chargers.id"))
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(10))
    deleted: Mapped[str] = mapped_column(String(50), default=now)


# Independent audit history survives report deletion, so report_id is not a foreign key.
class OwnershipTransfer(Base):
    __tablename__ = "report_ownership_transfers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    report_id: Mapped[str] = mapped_column(String(36), index=True)
    old_owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    new_owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created: Mapped[str] = mapped_column(String(50), default=now)


class ReportRevision(Base):
    """Append-only closed documents. The sequence is independent of draft sync retries."""
    __tablename__ = "report_revisions"
    __table_args__ = (
        UniqueConstraint("report_id", "sync_revision"),
        Index("ix_report_revisions_charger", "charger_id"),
    )
    series_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_id: Mapped[str] = mapped_column(String(36))
    charger_id: Mapped[str] = mapped_column(ForeignKey("chargers.id"))
    sync_revision: Mapped[int] = mapped_column(Integer)
    restored_from: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    created: Mapped[str] = mapped_column(String(50))
    actor_id: Mapped[str | None] = mapped_column(String(36))
    form_version: Mapped[int] = mapped_column(Integer)
    document: Mapped[dict] = mapped_column(JSON, deferred=True)


class ReportMedia(Base):
    """One immutable binary per SHA-256 in a report family, including superseded copies."""
    __tablename__ = "report_media"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    series_id: Mapped[str] = mapped_column(String(36), index=True)
    charger_id: Mapped[str] = mapped_column(ForeignKey("chargers.id"), index=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)


# Existing drafts retain inline bytes. A closed document or correction can
# reference the shared original without changing any public attachment ID.
class Photo(Base):
    __tablename__ = "photos"
    __table_args__ = (Index("ix_photos_report", "report_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"))
    checkpoint: Mapped[str] = mapped_column(String(30))
    filename: Mapped[str] = mapped_column(String(250))
    mime: Mapped[str] = mapped_column(String(80))
    digest: Mapped[str] = mapped_column(String(64))
    inline_data: Mapped[bytes] = mapped_column("data", LargeBinary)
    media_id: Mapped[str | None] = mapped_column(ForeignKey("report_media.id"))
    # Only the uploaded attachment owns its receipt. A correction or restore
    # creates fresh metadata and must not acknowledge an earlier upload.
    replacement_receipt: Mapped[dict | None] = mapped_column(JSON)
    shared: Mapped[ReportMedia | None] = relationship(viewonly=True)
    created: Mapped[str] = mapped_column(String(50), default=now)

    @hybrid_property
    def data(self):
        return self.shared.data if self.media_id else self.inline_data

    @data.setter
    def data(self, value):
        self.inline_data = value
        self.media_id = None

    @data.expression
    def data(cls):
        original = select(ReportMedia.data).where(ReportMedia.id == cls.media_id).correlate(cls)
        return case((cls.media_id.is_(None), cls.inline_data), else_=original.scalar_subquery())

    @data.update_expression
    def data(cls, value):
        return [(cls.inline_data, value), (cls.media_id, None)]

    @classmethod
    def byte_size(cls):
        size = select(func.length(ReportMedia.data)).where(ReportMedia.id == cls.media_id).correlate(cls)
        return case((cls.media_id.is_(None), func.length(cls.inline_data)), else_=size.scalar_subquery())


class ImportBatch(Base):
    __tablename__ = "imports"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contract_id: Mapped[str] = mapped_column(ForeignKey("contracts.id"))
    mapping: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)
    created: Mapped[str] = mapped_column(String(50), default=now)


class StationImportBatch(Base):
    """Receipt for an import into the catalogue shared by all contracts."""
    __tablename__ = "station_imports"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    mapping: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)


# Last committed mapping per company; source layouts also have versioned built-in profiles.
class ImportProfile(Base):
    __tablename__ = "import_profiles"
    company: Mapped[str] = mapped_column(String(120), primary_key=True)
    mapping: Mapped[dict] = mapped_column(JSON)


# General action trail. OwnershipTransfer stores the additional old/new-owner details.
class Audit(Base):
    __tablename__ = "audit"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(80))
    target: Mapped[str] = mapped_column(String(100))
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created: Mapped[str] = mapped_column(String(50), default=now)


def add_schema_column(engine, table, column, definition):
    """Add a column to an existing installation while other workers can start."""
    with engine.begin() as connection:
        if any(c["name"] == column for c in inspect(connection).get_columns(table)):
            return
        if connection.dialect.name == "postgresql":
            # A second worker may have added the column after our schema read.
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
        else:
            # SQLite lacks ADD COLUMN IF NOT EXISTS. Recheck under its writer lock.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if not any(c["name"] == column for c in inspect(connection).get_columns(table)):
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def protect_report_history(engine):
    """Only inserts and the existing explicit retention purge may change history."""
    with engine.begin() as connection:
        if engine.dialect.name == "postgresql":
            # Serialize repeated startup of multiple API workers.
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(174923615)")
            connection.exec_driver_sql("""
                CREATE OR REPLACE FUNCTION lem_reject_history_update() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION 'Immutable report history';
                END;
                $$
            """)
        for table in ("report_revisions", "report_media"):
            name = f"immutable_{table}"
            if engine.dialect.name == "sqlite":
                connection.exec_driver_sql(f"""
                    CREATE TRIGGER IF NOT EXISTS {name} BEFORE UPDATE ON {table}
                    BEGIN SELECT RAISE(ABORT, 'Immutable report history'); END
                """)
            elif engine.dialect.name == "postgresql":
                connection.exec_driver_sql(f"""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_trigger
                                       WHERE tgrelid = '{table}'::regclass AND tgname = '{name}') THEN
                            CREATE TRIGGER {name} BEFORE UPDATE ON {table}
                                FOR EACH ROW EXECUTE FUNCTION lem_reject_history_update();
                        END IF;
                    END;
                    $$
                """)


def migrate_correction_identity(engine):
    """Add the private conflict baseline without rewriting existing corrections."""
    add_schema_column(engine, ReportCorrection.__tablename__, "identity_baseline", "JSON")


def migrate_stations(engine):
    with engine.begin() as connection:
        columns = {c["name"] for c in inspect(connection).get_columns("chargers")}
        if "station_id" not in columns:
            connection.execute(text("ALTER TABLE chargers ADD COLUMN station_id VARCHAR(36) REFERENCES stations(id)"))
        connection.execute(text("INSERT INTO station_catalogue_lock (id) VALUES (1) ON CONFLICT (id) DO NOTHING"))
        # Serialize parallel startup migrations on PostgreSQL.
        connection.execute(select(StationCatalogueLock).with_for_update())
        rows = connection.execute(text(
            "SELECT c.id, c.external_id, c.details FROM chargers c JOIN contracts ct ON ct.id=c.contract_id "
            "WHERE c.station_id IS NULL ORDER BY ct.year, ct.semester, ct.id, c.id"
        )).all()
        if not rows:
            return
        existing = {r.external_id: dict(r._mapping) for r in connection.execute(Station.__table__.select())}
        for row in rows:
            details = json.loads(row.details) if isinstance(row.details, str) else (row.details or {})
            station = existing.get(row.external_id)
            if station is None:
                station = dict(id=str(uuid.uuid4()), external_id=row.external_id, details=details,
                               verified_fields={}, updated=now())
                connection.execute(Station.__table__.insert().values(**station))
                existing[row.external_id] = station
            else:
                merged = {**station["details"], **{k:v for k,v in details.items() if k not in station["verified_fields"]}}
                connection.execute(Station.__table__.update().where(Station.id == station["id"]).values(details=merged))
                station["details"] = merged
            connection.execute(Charger.__table__.update().where(Charger.id == row.id).values(station_id=station["id"]))


# Create missing tables and return a request-session factory. SQLite enables foreign keys
# explicitly; PostgreSQL supplies row locking used by mutation endpoints.
def database(url=None):
    url = url or os.getenv("DATABASE_URL", "sqlite:///./lem.db")
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False} if url.startswith("sqlite") else {},
        pool_pre_ping=True,
    )
    if url.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(engine, "connect")
        def pragmas(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    add_schema_column(engine, Audit.__tablename__, "details", "JSON")
    migrate_correction_identity(engine)
    add_schema_column(engine, "photos", "media_id", "VARCHAR(64) REFERENCES report_media(id)")
    add_schema_column(engine, "photos", "replacement_receipt", "JSON")
    add_schema_column(engine, "report_revisions", "restored_from", "INTEGER")
    protect_report_history(engine)
    # Old results retain the started-order interpretation used by earlier releases.
    add_schema_column(engine, WorkItem.__tablename__, "resolved_before_start", "BOOLEAN NOT NULL DEFAULT FALSE")
    migrate_stations(engine)
    clean_existing_station_data(engine)
    migrate_station_power(engine)
    with engine.begin() as connection:
        claimed = connection.execute(text(
            "INSERT INTO completed_data_migrations (name) VALUES ('work-order-recovery-drafts-v1') "
            "ON CONFLICT (name) DO NOTHING RETURNING name"
        )).first()
        if claimed:
            # Earlier orders have no draft snapshot. Prefer the first server save
            # over a field device's clock. Older imports may only have a start date.
            connection.execute(text("""
                INSERT INTO work_order_recovery_drafts (item_id, report_id)
                SELECT i.id, r.id FROM work_order_items i JOIN reports r ON r.charger_id = i.target
                LEFT JOIN (
                    SELECT target, MIN(created) AS first_saved FROM audit
                    WHERE action = 'report.draft' GROUP BY target
                ) saved ON saved.target = r.id
                WHERE i.kind = 'preventive' AND i.state IN ('closed', 'invalid')
                  AND r.status = 'draft' AND COALESCE(saved.first_saved, r.started) <= i.resolved_at
                  AND NOT EXISTS (SELECT 1 FROM report_corrections c WHERE c.id = r.id)
                ON CONFLICT (item_id, report_id) DO NOTHING
            """))
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO account_admin_lock (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
        )
    # create_all skips indexes on tables that already exist. Add only these
    # explicitly versioned indexes on prototype upgrades; no data reset needed.
    for table_name, index_name in (
        ("chargers", "ix_chargers_contract_station"),
        ("chargers", "ix_chargers_station"),
        ("reports", "ix_reports_charger_updated"),
        ("deleted_reports", "ix_deleted_reports_charger"),
        ("photos", "ix_photos_report"),
    ):
        index = next(i for i in Base.metadata.tables[table_name].indexes if i.name == index_name)
        index.create(engine, checkfirst=True)
    return engine, sessionmaker(engine, expire_on_commit=False)
