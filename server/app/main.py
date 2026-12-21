# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

from .report_extras import validate_extras
from . import revisions
from .revision_comparison import compare_documents
from .models import ReportRevision, ReportMedia
from sqlalchemy.orm import joinedload, load_only
from .stations import (
    close_identity, edit_station, get_or_create_station, lock_catalogue,
    opening_identity, station_record, stations_for_import, StationConflict,
)
# FastAPI composition root: dependencies, authorization and transactional endpoints.
# All handlers are registered inside create_app so tests can supply an isolated DB.
# Read docs/architecture-and-api.md alongside this file; models.py owns the schema.
# Comments explain current behavior, including deletion and conflict exceptions.

import errno
import json, os, secrets, hashlib, uuid, threading, asyncio, logging
from contextlib import asynccontextmanager
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from pathlib import Path
from typing import Annotated
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, Request, Header, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import select, update, delete, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from .models import (
    database,
    User,
    AccountAdminLock,
    SessionToken,
    Contract,
    CorrectiveContract,
    CorrectiveCoverage,
    ContractTrash,
    Assignment,
    Charger,
    set_contract_notes,
    DetachedCharger, RemovedCharger, CoverageTrashLink, RemovedCoverage, MembershipRevision,
    attached_charger,
    Station,
    Report,
    ReportCorrection,
    DeletedReport,
    OwnershipTransfer,
    Photo,
    ImportProfile,
    ImportBatch,
    StationImportBatch,
    Audit,
    now,
)
from . import account_identity
from .security import hash_password, verify, digest, LoginLimiter
from .request_limits import EVIDENCE_UPLOAD, RequestBodyLimit
from .compatibility import ClientPolicy, VERSION
from .branding import selection, contract_logos, contract_presentation, save_presentation, ISSUERS
from .importer import analyse, parse, contract_workbook
from .import_confirmation import check_preview, preview_id
from .import_profiles import normalize_contract_notes, normalize_station_power
from .images import InvalidImage, complete_jpeg_end, complete_png_end
from .media import MAX_BYTES as MAX_UPLOAD_BYTES, inspect_evidence
from .checklist import (
    TEMPLATE, FROZEN_TEMPLATES, for_charger, corrected_draft_template, corrected_draft_payload,
    connector_alias, display_code, validate_identities, historical_keys,
    intervention_template, template_for_snapshot, is_commissioning,
)
from .measurements import digits as measurement_digits, format_value, not_applicable, canonical, milliamp
from .maintenance_rules import apply_assessments, reading as maintenance_reading
from .maintenance_migration import upgrade_checkpoint, persist_upgrade
from .exports import write_bundle, file_chunks, MissingEvidence
from .report_naming import EVIDENCE_EXTENSIONS, content_disposition, evidence_stem, report_identifier
from .contract_trash import (RETENTION, MEMBERSHIP_RETENTION, INTERVENTION_RETENTION, reattach_charger,
                             check_membership_revision, utc_now, purge_expired, purge_memberships)
from .work_order_retention import purge_cancelled_orders
from . import corrections, draft_media, interventions, work_orders

SESSION_LIFETIME = timedelta(days=365)
from .evidence_cache import EvidenceCache, EvidenceResponse

LEGACY_TEMPLATE = FROZEN_TEMPLATES[6]


class Login(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


class NewUser(Login):
    name: str = Field(min_length=1, max_length=200)
    role: str = "tech"


class ResetTechnicianPassword(BaseModel):
    # Do not echo a password in a length-validation response or model repr.
    password: SecretStr


class OwnPasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr
    new_password: SecretStr
    confirmation: SecretStr


class StationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_updated: str = Field(min_length=1, max_length=50)
    fields: dict[str, str] = Field(min_length=1, max_length=256)


class ContractNotesEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(ge=0, strict=True)
    notes: str = Field(max_length=32767)


class NewContract(BaseModel):
    company: str = Field(min_length=1, max_length=120)
    year: int = Field(ge=2020, le=2100)
    semester: int = Field(ge=1, le=2)
    kind: str = Field(min_length=1, max_length=40)

    @field_validator("company", "kind", mode="before")
    @classmethod
    def trim_required_text(cls, value):
        # Apply length constraints after trimming, not before accepting whitespace.
        return value.strip() if isinstance(value, str) else value


class TransferInput(BaseModel):
    owner_id: str
    base_revision: int = Field(ge=1)


class PreventiveContractEdit(NewContract):
    previous: NewContract


class TrashContractInput(BaseModel):
    confirmation: str = Field(max_length=20)


class OpeningStationIdentity(BaseModel):
    manufacturer: str = Field(max_length=32767)
    model: str = Field(max_length=32767)
    serial: str = Field(max_length=32767)


REPORT_LIMITS = json.loads((Path(__file__).resolve().parents[2] / "shared/report-limits.json").read_text(encoding="utf-8"))


def check_payload_size(payload):
    size = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    if size > REPORT_LIMITS["payload_utf8_bytes"]:
        raise HTTPException(413, "Report demasiado grande. Reduza o texto das observações.")


class ReportFields(BaseModel):
    work_item_id: uuid.UUID | None = None
    station_identity_at_start: OpeningStationIdentity | None = None
    # A v6 report already closed offline still uploads photos in a draft staging phase.
    frozen_history: bool = Field(default=False, strict=True)
    checklist_version: int = Field(ge=1, strict=True)
    load_test_connectors: list[str] | None = Field(default=None, max_length=64)
    charger_id: str
    base_revision: int = Field(ge=0)
    status: str = "draft"
    payload: dict


class CorrectionCommitInput(ReportFields):
    # The migration manifest belongs to the preceding draft PUT only.
    model_config = ConfigDict(extra="forbid")


class ReportInput(ReportFields):
    v10_draft_media: dict[uuid.UUID, str] | None = Field(default=None, max_length=draft_media.MAX_FILES)
    v10_draft_media_sizes: dict[uuid.UUID, Annotated[int, Field(strict=True, gt=0, le=MAX_UPLOAD_BYTES)]] | None = (
        Field(default=None, max_length=draft_media.MAX_FILES)
    )


class AdminReportRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(ge=1, strict=True)


class ReportTimes(AdminReportRevision):
    started: str = Field(min_length=1, max_length=50)
    finished: str = Field(min_length=1, max_length=50)


class CorrectionInput(BaseModel):
    id: str
    base_revision: int = Field(ge=1)


def uid():
    return str(uuid.uuid4())


def uuid_check(value):
    try:
        uuid.UUID(value)
    except ValueError:
        raise HTTPException(422, "UUID inválido")


# Create an engine/session factory, bootstrap only an empty installation, and register routes.
LEGACY_TEMPLATE = FROZEN_TEMPLATES[6]


class DetachedMembership(Exception):
    """Return the existing offline-sync conflict for an unavailable contract member."""


def create_app(url=None, bootstrap=True):
    mode = account_identity.auth_mode()
    scope = account_identity.session_scope(mode)
    engine, Factory = database(url)
    work_orders.recover_purged_work_items(Factory)
    policy = ClientPolicy(mode)
    federation_keys = None

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()

        async def sweep():
            while not stop.is_set():
                for cleanup in (purge_expired, purge_memberships, purge_cancelled_orders):
                    try:
                        await asyncio.to_thread(cleanup, Factory)
                    except Exception:
                        logging.getLogger(__name__).exception("Retention sweep %s failed; retrying", cleanup.__name__)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=60)
                except asyncio.TimeoutError:
                    pass

        tasks = [asyncio.create_task(sweep())]
        if federation_keys is not None:
            tasks.append(asyncio.create_task(federation_keys.maintain(stop)))
        try:
            yield
        finally:
            stop.set()
            await asyncio.gather(*tasks)
            evidence_cache.close()

    def compatible_client(
        request: Request, x_lem_client_version: str | None = Header(default=None)
    ):
        if not request.url.path.startswith("/api/") or request.url.path in (
            "/api/health",
            "/api/client-compatibility",
        ):
            return
        result = policy.evaluate(x_lem_client_version)
        if not result["compatible"]:
            raise HTTPException(426, detail=result)

    # The interactive documentation/schema is public when enabled: keep it for development only.
    api_docs = os.getenv("LEM_API_DOCS", "") == "1"
    app = FastAPI(
        title="Lem API",
        lifespan=lifespan,
        version=VERSION,
        dependencies=[Depends(compatible_client)],
        docs_url="/docs" if api_docs else None,
        redoc_url="/redoc" if api_docs else None,
        openapi_url="/openapi.json" if api_docs else None,
    )
    app.state.client_policy = policy
    @app.exception_handler(DetachedMembership)
    async def detached_membership(request, exc):
        return JSONResponse(status_code=409, content={
            "reason": "pcve_membership_detached",
            "detail": "Este PCVE foi retirado do contrato. O rascunho local foi conservado.",
        })

    @app.exception_handler(400)
    async def bad_request(request, exc):
        # FastAPI wraps multipart spool errors in a 400 before the endpoint
        # runs. A full volume is temporary and the client can retry the same ID.
        cause = exc.__cause__
        if (isinstance(cause, OSError)
                and cause.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
                and request.method == "PUT" and EVIDENCE_UPLOAD.fullmatch(request.scope["path"])):
            return JSONResponse(
                {"detail": "Espaço temporário insuficiente no servidor. Tente novamente."},
                status_code=503,
                headers={"Retry-After": "15"},
            )
        return await http_exception_handler(request, exc)

    # Missing/ill-typed fields can make Pydantic include the original input in
    # its errors. A credential form must never send that input back to a client.
    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        if request.url.path == "/api/account/password":
            return JSONResponse({"detail": "Campos de password inválidos"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    app.state.factory = Factory
    evidence_cache = EvidenceCache()
    app.state.evidence_cache = evidence_cache
    app.state.purge_expired_contracts = lambda instant=None: purge_expired(Factory, instant)
    bearer = HTTPBearer()
    limiter = LoginLimiter()
    password_change_limiter = LoginLimiter()
    # Use the same scrypt work for unknown users, avoiding the cheap early exit.
    dummy_password = hash_password(secrets.token_urlsafe(32))

    def resource_limit(name, default, maximum):
        try:
            return max(1, min(maximum, int(os.getenv(name, str(default)))))
        except ValueError:
            return default

    export_slots = threading.BoundedSemaphore(resource_limit("LEM_EXPORT_CONCURRENCY", 2, 4))
    image_slots = threading.BoundedSemaphore(resource_limit("LEM_IMAGE_CONCURRENCY", 1, 2))
    download_slots = threading.BoundedSemaphore(resource_limit("LEM_DOWNLOAD_CONCURRENCY", 8, 16))
    app.add_middleware(RequestBodyLimit, upload_slots=image_slots, client_policy=policy)

    def admission(slots, operation, retry_after=15):
        # Fail fast BEFORE authentication opens a DB transaction. Waiting while
        # holding that connection can starve login/sync under concurrent exports.
        if not slots.acquire(blocking=False):
            raise HTTPException(
                503,
                f"Servidor ocupado: {operation}; tente novamente",
                headers={"Retry-After": str(retry_after)},
            )
        try:
            yield
        finally:
            slots.release()

    def export_admission():
        yield from admission(export_slots, "exportação")

    def download_admission():
        yield from admission(download_slots, "transferência de evidências", 2)

    # One SQLAlchemy session per request; endpoint handlers explicitly commit accepted writes.
    def db_dep():
        with Factory() as db:
            yield db

    def begin_credential_write(db):
        # SQLite ignores FOR UPDATE. Take its writer reservation before a login
        # or password change reads the hash and decides which sessions may live.
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")

    def authenticated_user(request, auth, db, *, changing_password=False):
        if changing_password:
            begin_credential_write(db)
        db.info["client_platform"] = request.headers.get("X-Lem-Client-Platform", "")
        db.info["order_catalogue"] = request.headers.get("X-Lem-Work-Orders") == "1"
        token = account_identity.lookup_session(db, scope, auth.credentials)
        if not token or token.expires <= now():
            raise HTTPException(401, "Sessão expirada; entre novamente")
        # Take the required lock immediately. Two simultaneous changes must
        # never both hold a shared lock and then wait for each other to upgrade.
        lookup = select(User).where(User.id == token.user_id)
        lookup = lookup.with_for_update(key_share=True) if changing_password else lookup.with_for_update(read=True)
        user = db.scalar(lookup.execution_options(populate_existing=True))
        if not user or user.role not in ("admin", "tech"):
            raise HTTPException(401, "Utilizador inexistente")
        # If a credential change won while this request waited for the User lock,
        # the token read above may already have been revoked. Recheck afterwards.
        token = db.scalar(select(SessionToken).where(SessionToken.digest == token.digest)
                          .execution_options(populate_existing=True))
        if not token or token.expires <= now():
            raise HTTPException(401, "Sessão expirada; entre novamente")
        return user

    def user_dep(request: Request, auth: HTTPAuthorizationCredentials = Depends(bearer), db=Depends(db_dep)):
        return authenticated_user(request, auth, db)

    # Administrative access is not an implicit right to edit another owner's draft.
    def admin(user=Depends(user_dep)):
        if user.role != "admin":
            raise HTTPException(403, "Apenas administrador")
        return user

    def station_admin(user=Depends(admin), db=Depends(db_dep)):
        if db.info.get("client_platform") not in ("windows", "linux", "macos"):
            raise HTTPException(403, "A gestão dos IDs de PCVEs exige a app desktop")
        return user

    # Contract scope is checked independently from report ownership. Administrators see all contracts.
    def accessible(db, user, contract_id, write=False, *, target=None, scoped_listing=False, working=False, report_id=None):
        c = db.scalar(select(Contract).where(Contract.id == contract_id).with_for_update(read=not write))
        if not c:
            raise HTTPException(404, "Contrato inexistente")
        if user.role != "admin" and not db.get(Assignment, (user.id, c.id)):
            allowed = work_orders.assigned_items(user.id, writable=working, report_id=report_id)
            query = select(Charger.id).where(Charger.contract_id == c.id, Charger.id.in_(allowed))
            if target:
                query = query.where(Charger.id == target)
            if (not target and not scoped_listing) or db.scalar(query.limit(1)) is None:
                raise HTTPException(403, "Contrato ou tarefa não atribuídos para esta operação.")
        # Read the marker AFTER obtaining the lock, with a fresh statement
        # snapshot if we waited for a concurrent trash transaction to commit.
        if db.get(ContractTrash, c.id):
            # A trashed contract is unavailable, not a permanently deleted report.
            # Do not send report HTTP 410: older clients erase local copies for it.
            raise HTTPException(423, "Contrato apagado; aguarda recuperação pelo administrador. Dados locais conservados.")
        if target and db.get(RemovedCharger, target):
            raise DetachedMembership()
        return c

    def raise_deleted_report(db, user, tombstone):
        charger = db.get(Charger, tombstone.charger_id)
        # A correction moves the exact work-item result to its new UUID.
        visible_id, detail = corrections.replaced_detail(db, tombstone.id)
        accessible(db, user, charger.contract_id, target=charger.id, report_id=visible_id)
        raise HTTPException(410, detail)

    # Common read/write gate, including permanent deletion markers.
    # Write access requires the current owner even when the caller is an administrator.
    def report_access(db, user, rid, write=False):
        r = db.get(Report, rid)
        if not r:
            tombstone = db.get(DeletedReport, rid)
            if tombstone:
                raise_deleted_report(db, user, tombstone)
            raise HTTPException(404, "Report inexistente")
        charger = db.get(Charger, r.charger_id)
        accessible(db, user, charger.contract_id, target=charger.id, report_id=rid, working=write)
        if write and r.status == "draft":
            work_orders.require_editable_visit(db, rid)
        corrections.gate(db, user, rid)
        if write and r.owner_id != user.id:
            raise HTTPException(
                403,
                "Só o proprietário atual pode editar ou concluir; um administrador deve transferir a propriedade primeiro",
            )
        return r

    def audit(db, u, action, target, details=None):
        db.add(Audit(id=uid(), user_id=u.id, action=action, target=target, details=details))

    # Project columns only: catalogue/report reads must not load binary image blobs.
    def photo_metadata(db, rid):
        return [
            {
                "id": p.id,
                "checkpoint": p.checkpoint,
                "filename": p.filename,
                "mime": p.mime,
                "digest": p.digest,
                "size": p.size,
            }
            for p in db.execute(
                select(
                    Photo.id,
                    Photo.checkpoint,
                    Photo.filename,
                    Photo.mime,
                    Photo.digest,
                    Photo.byte_size().label("size"),
                ).where(Photo.report_id == rid)
                .order_by(Photo.created, Photo.id)
            )
        ]

    # Serialize one report, including its frozen context/checklist and photograph metadata.
    def export_identity(db, contract, charger=None):
        """Read current identification without changing the saved visit or its checklist."""
        job = db.get(interventions.Intervention, contract.id)
        if job:
            # The internal scope names the intervention, not its commercial contract.
            current = interventions.report_context(db, job, contract.name)["contract"]
        else:
            current = {"name": contract.name, "company": contract.company, "year": contract.year,
                       "semester": contract.semester, "kind": contract.kind}
        identity = {"contract": current}
        if charger is not None:
            # A cleared field must stay empty. Do not merge old station details back in.
            identity["charger"] = {**normalize_station_power(charger.details),
                                   "external_id": charger.external_id, "station_id": charger.station_id}
        return identity

    def report_export_identity(db, document):
        contract = db.get(Contract, document["contract_id"])
        charger = db.get(Charger, document["charger_id"])
        return export_identity(db, contract, charger)

    def report_json(db, r):
        owner = db.get(User, r.owner_id)
        projection_status = "closed" if r.template.get("frozen_upload") else r.status
        correction = db.get(ReportCorrection, r.id)
        schema, payload = r.template, r.payload
        photos = photo_metadata(db, r.id)
        if (correction and correction.state == "editing" and r.status == "draft"
                and schema.get("version", 0) < 6):
            # Existing correction copies also receive the current form on GET;
            # the matching write projection persists under the report lock.
            from .legacy_correction import project
            schema, payload, mapping = project(schema, payload, photos, r.snapshot, template_for_snapshot(r.snapshot))
            photos = [dict(photo, checkpoint=mapping[photo["checkpoint"]]) for photo in photos]
        projected_form = corrected_draft_template(
            schema, projection_status, commissioning=is_commissioning(r.snapshot)
        )
        technician = db.get(User, correction.original_owner_id) if correction and correction.state == "editing" else owner
        charger = db.get(Charger, r.charger_id)
        contract_id = charger.contract_id
        # Return current station data on both commit and GET recovery after a lost
        # acknowledgement. Historical snapshots must never revert a newer model.
        station_update = ({"station_update": {"station_id": charger.station_id,
                           "external_id": charger.external_id, "details": charger.details,
                           "updated": charger.station.updated if charger.station is not None else None}}
                          if r.status == "closed" else {})
        if r.status == "closed":
            # The completed item follows replacements, including corrections saved by older servers.
            item = db.scalar(select(work_orders.WorkItem).where(work_orders.WorkItem.report_id == r.id))
        else:
            item = work_orders.bound_item(db, r.id)
        expired = db.get(work_orders.ExpiredVisitDraft, r.id) if not item and r.status == "draft" else None
        recovery = r.status == "draft" and (expired or (item and item.state != "pending"))
        # Project the corrected unit for older drafts, closed reports and exports.
        # Keep the original signed snapshot and the station values at that visit.
        snapshot = r.snapshot
        if isinstance(snapshot.get("charger"), dict):
            snapshot = {**snapshot, "charger": normalize_station_power(snapshot["charger"])}
        return {
            "id": r.id,
            "contract_id": contract_id,
            "work_item_id": item.id if item else expired.item_id if expired else None,
            **({"work_item_expired": True} if expired else {}),
            **({"work_item_recovery": True} if recovery else {}),
            "station_id": charger.station_id,
            "presentation": contract_presentation(db, contract_id),
            "identifier": report_identifier({"snapshot": r.snapshot}),
            "charger_id": r.charger_id,
            "owner_id": r.owner_id if owner and owner.role in ("admin", "tech") else "",
            "technician": technician.name if technician and technician.role in ("admin", "tech") else "Sem proprietário",
            **({"correction": corrections.metadata(correction)} if correction else {}),
            **station_update,
            "revision": r.revision,
            "status": r.status,
            "payload": corrected_draft_payload(payload, schema, projection_status, target_template=projected_form),
            "snapshot": snapshot,
            "template": draft_media.public_template(projected_form),
            "started": r.started,
            "updated": r.updated,
            "finished": r.finished,
            "photos": [dict(p, checkpoint=upgrade_checkpoint(p["checkpoint"], schema["version"]))
                       if projection_status == "draft" and schema.get("version") in (6, 7) else p
                       for p in photos],
        }

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": VERSION}

    @app.get("/api/client-compatibility")
    def client_compatibility(request: Request, response: Response):
        # Public and cheap: a client can check this before transmitting a password.
        response.headers["Cache-Control"] = "no-store"
        return policy.evaluate(request.headers.get("X-Lem-Client-Version"))

    # Normalize identity before all rate limits and run scrypt even for absent users.
    def legacy_route(decorator):
        return decorator if mode == "legacy" else lambda function: function

    @legacy_route(app.post("/api/login"))
    def login(body: Login, request: Request, response: Response, db=Depends(db_dep)):
        email = body.email.strip().lower()
        limiter.consume(request.client.host if request.client else "", email)
        begin_credential_write(db)
        # Console revocation takes this guard exclusively. Order it before the
        # User lock so an issued token lands wholly before or after revocation.
        db.scalar(select(AccountAdminLock.id).where(AccountAdminLock.id == 1)
                  .with_for_update(read=True))
        account_identity.check_active(db, scope)
        user = db.scalar(select(User).where(User.email == email).with_for_update(read=True))
        valid = verify(body.password, user.password if user else dummy_password)
        if not user or user.role not in ("admin", "tech") or not valid:
            raise HTTPException(401, "Credenciais inválidas")
        token = secrets.token_urlsafe(32)
        issued = datetime.now(timezone.utc)
        db.execute(delete(SessionToken).where(SessionToken.expires <= issued.isoformat()))
        db.add(
            SessionToken(
                digest=digest(token),
                user_id=user.id,
                expires=(issued + SESSION_LIFETIME).isoformat(),
            )
        )
        db.commit()
        response.headers["Cache-Control"] = "no-store"
        return {
            "token": token,
            "user": {"id": user.id, "name": user.name, "email": user.email, "role": user.role},
        }

    @app.post("/api/logout")
    def logout(
        auth: HTTPAuthorizationCredentials = Depends(bearer),
        u=Depends(user_dep),
        db=Depends(db_dep),
    ):
        db.execute(delete(SessionToken).where(SessionToken.digest == account_identity.token_digest(scope, auth.credentials)))
        db.commit()
        return {"ok": True}

    @legacy_route(app.put("/api/account/password"))
    def change_own_password(body: OwnPasswordChange, request: Request,
                            auth: HTTPAuthorizationCredentials = Depends(bearer), db=Depends(db_dep)):
        user = authenticated_user(request, auth, db, changing_password=True)
        current = body.current_password.get_secret_value()
        new = body.new_password.get_secret_value()
        if not 1 <= len(current) <= 200 or not 12 <= len(new) <= 200:
            raise HTTPException(422, "Verifique o comprimento das passwords")
        if new != body.confirmation.get_secret_value():
            raise HTTPException(422, "As passwords não coincidem")
        password_change_limiter.consume(request.client.host if request.client else "", user.email)
        if not verify(current, user.password):
            # A wrong current password does not invalidate an authenticated session.
            raise HTTPException(403, "Password atual incorreta")
        user.password = hash_password(new)
        db.execute(delete(SessionToken).where(SessionToken.user_id == user.id,
                                              SessionToken.digest != digest(auth.credentials)))
        audit(db, user, "user.password.change", user.id)
        db.commit()
        return {"ok": True, "user_id": user.id}

    @app.get("/api/template")
    def template(u=Depends(user_dep)):
        return TEMPLATE

    @app.get("/api/users")
    def users(u=Depends(admin), db=Depends(db_dep)):
        return [
            {"id": x.id, "email": x.email, "name": x.name, "role": x.role}
            for x in db.scalars(select(User).where(User.role.in_(("admin", "tech"))))
        ]

    @legacy_route(app.post("/api/users"))
    def add_user(body: NewUser, u=Depends(admin), db=Depends(db_dep)):
        if body.role not in ["admin", "tech"]:
            raise HTTPException(422, "Perfil inválido")
        if db.scalar(select(User).where(User.email == body.email.lower().strip())):
            raise HTTPException(409, "Email já existe")
        v = User(
            id=uid(),
            email=body.email.strip().lower(),
            name=body.name,
            password=hash_password(body.password),
            role=body.role,
        )
        db.add(v)
        audit(db, u, "user.create", v.id)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Email já existe") from None
        return {"id": v.id}

    @legacy_route(app.put("/api/users/{user_id}/password"))
    def reset_technician_password(user_id: str, body: ResetTechnicianPassword,
                                  u=Depends(admin), db=Depends(db_dep)):
        password = body.password.get_secret_value()
        if not 12 <= len(password) <= 200:
            raise HTTPException(422, "Password entre 12 e 200 caracteres")
        encoded = hash_password(password)
        # Filter BEFORE locking: administrators cannot target each other and
        # deadlock while each request already holds its caller's shared User lock.
        # NO KEY UPDATE also serializes against login, console changes and resets.
        technician = db.scalar(select(User).where(User.id == user_id, User.role == "tech")
                               .with_for_update(key_share=True)
                               .execution_options(populate_existing=True))
        if technician is None:
            if db.get(User, user_id) is None:
                raise HTTPException(404, "Técnico inexistente")
            raise HTTPException(403, "Só é possível repor passwords de técnicos")
        technician.password = encoded
        db.execute(delete(SessionToken).where(SessionToken.user_id == technician.id))
        audit(db, u, "user.password.reset", technician.id)
        db.commit()
        return {"ok": True, "user_id": technician.id}

    @app.get("/api/contracts")
    def contracts(u=Depends(user_dep), db=Depends(db_dep)):
        query = select(Contract).where(~Contract.id.in_(select(ContractTrash.contract_id))).order_by(Contract.year.desc(), Contract.company, Contract.semester)
        if not db.info.get("order_catalogue"):
            query = query.where(~Contract.id.in_(select(interventions.Intervention.id)))
        if u.role != "admin":
            full = set(db.scalars(select(Assignment.contract_id).where(Assignment.user_id == u.id)))
            scoped_targets = {}
            if db.info.get("order_catalogue"):
                for cid, target in db.execute(select(Charger.contract_id, Charger.id).where(
                        Charger.id.in_(work_orders.assigned_items(u.id)), ~Charger.contract_id.in_(full))
                        .order_by(Charger.id)):
                    scoped_targets.setdefault(cid, []).append(target)
            query = query.where(Contract.id.in_(full | scoped_targets.keys()))
        scopes = list(db.scalars(query))
        jobs = interventions.catalogue_jobs(db, [c.id for c in scopes if c.kind in ("corrective", "commissioning")], u)
        # A corrective scope stores the customer at creation. Its commercial contract can change later.
        current_customers = {key: job["contract"]["company"] for key, job in jobs.items() if job["contract"]}
        return [
            {
                "id": c.id,
                **({"intervention": jobs[c.id]} if c.id in jobs else {}),
                **({"order_only": True, "order_targets": scoped_targets[c.id]} if u.role != "admin" and c.id not in full else {}),
                "company": current_customers.get(c.id, c.company),
                "year": c.year,
                "semester": c.semester,
                "kind": c.kind,
                "name": c.name,
                "report_logos": contract_logos(db, c.id),
                "presentation": contract_presentation(db, c.id),
            }
            for c in scopes
        ]

    class ReportPresentationInput(BaseModel):
        issuer: str
        client_logos: list[str] = Field(default_factory=list, max_length=2)
        base_revision: int = Field(ge=0)

    @app.get("/api/contracts/{cid}/presentation")
    def current_presentation(cid: str, response: Response, include_identity: bool = False,
                             charger_id: str | None = None, u=Depends(user_dep), db=Depends(db_dep)):
        contract = accessible(db, u, cid, target=charger_id, scoped_listing=db.info.get("order_catalogue"))
        response.headers["Cache-Control"] = "no-store"
        style = contract_presentation(db, cid)
        if include_identity:
            # A pending local closure may not have a server report UUID yet.
            charger = contract_charger(db, cid, charger_id) if charger_id else None
            style["export_identity"] = export_identity(db, contract, charger)
        return style

    @app.put("/api/contracts/{cid}/presentation")
    def update_presentation(cid: str, body: ReportPresentationInput, u=Depends(admin), db=Depends(db_dep)):
        accessible(db, u, cid, write=True)
        if any(logo in ISSUERS for logo in body.client_logos):
            raise HTTPException(422, "Os logótipos do cliente são adicionais à entidade do report")
        result = save_presentation(db, cid, body.issuer, body.client_logos, body.base_revision)
        audit(db, u, "contract.presentation", cid)
        db.commit()
        return result

    @app.get("/api/admin/deleted-contracts")
    def deleted_contracts(u=Depends(admin), db=Depends(db_dep)):
        # Expired entries cannot be recovered, even if the next physical sweep
        # has not run yet (or the server was stopped at their exact deadline).
        return [dict(id=c.id, name=c.name, kind=c.kind, deleted_at=t.deleted_at,
                     purge_after=t.purge_after, deleted_by=t.deleted_by)
                for c, t in db.execute(select(Contract, ContractTrash)
                    .join(ContractTrash, ContractTrash.contract_id == Contract.id)
                    .where(ContractTrash.purge_after > now(), ~Contract.id.in_(select(CoverageTrashLink.job_id)))
                    .order_by(ContractTrash.deleted_at.desc()))]

    @app.post("/api/contracts/{cid}/trash")
    def trash_contract(cid: str, body: TrashContractInput, u=Depends(admin), db=Depends(db_dep)):
        interventions.require_preventive_scope(db, cid)
        return trash_scope(cid, body, u, db)

    @app.post("/api/interventions/{cid}/trash")
    def trash_intervention(cid: str, body: TrashContractInput, u=Depends(admin), db=Depends(db_dep)):
        if not db.get(interventions.Intervention, cid):
            raise HTTPException(404, "Intervenção inexistente.")
        return trash_scope(cid, body, u, db)

    def trash_scope(cid, body, u, db):
        lock_catalogue(db)
        if body.confirmation != "APAGAR":
            raise HTTPException(422, 'Escreva exatamente "APAGAR" para confirmar')
        c = db.scalar(select(Contract).where(Contract.id == cid).with_for_update())
        if c is None:
            raise HTTPException(404, "Contrato inexistente")
        t = db.get(ContractTrash, cid)
        if t is None:
            instant = utc_now()
            job = db.get(interventions.Intervention, cid)
            if job and db.scalar(select(Report.id).where(Report.charger_id == cid, Report.status == "closed").limit(1)):
                raise HTTPException(409, "A intervenção já tem um relatório fechado.")
            duration = INTERVENTION_RETENTION if job else RETENTION
            t = ContractTrash(contract_id=cid, deleted_by=u.id,
                              deleted_at=instant.isoformat(),
                              purge_after=(instant + duration).isoformat())
            db.add(t)
            audit(db, u, "contract.trash", cid)
            db.commit()
        # Retrying a lost acknowledgement must never extend the deadline.
        return dict(id=cid, deleted=True, purge_after=t.purge_after)

    @app.post("/api/contracts/{cid}/restore")
    def restore_contract(cid: str, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        c = db.scalar(select(Contract).where(Contract.id == cid).with_for_update())
        if c is None:
            raise HTTPException(404, "Contrato inexistente ou já eliminado definitivamente")
        t = db.get(ContractTrash, cid)
        if t is not None:
            if t.purge_after <= now():
                raise HTTPException(410, "Prazo de recuperação terminado")
            job = db.get(interventions.Intervention, cid)
            charger = db.get(Charger, cid) if job else None
            if db.get(CoverageTrashLink, cid) or (job and job.corrective_contract_id and db.get(
                    RemovedCoverage, (job.corrective_contract_id, charger.station_id))):
                raise HTTPException(409, "Recupere primeiro o ID no contrato de corretivas.")
            db.delete(t)
            audit(db, u, "contract.restore", cid)
            db.commit()
        return dict(id=cid, restored=True, name=c.name)

    @app.post("/api/contracts")
    def add_contract(body: NewContract, u=Depends(admin), db=Depends(db_dep)):
        name = f"{body.year}_{body.semester}ºS_{body.company.strip()}_{body.kind.strip()}"
        if db.scalar(select(Contract).where(Contract.name == name)):
            raise HTTPException(409, "Contrato já existe")
        c = Contract(
            id=uid(),
            company=body.company.strip(),
            year=body.year,
            semester=body.semester,
            kind=body.kind.strip(),
            name=name,
        )
        db.add(c)
        audit(db, u, "contract.create", c.id)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Contrato já existe") from None
        return {"id": c.id, "name": c.name}

    @app.put("/api/contracts/{cid}/details")
    def edit_contract(cid: str, body: PreventiveContractEdit, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        contract = accessible(db, u, cid, write=True)
        interventions.require_preventive_scope(db, cid)
        desired = (body.company, body.year, body.semester, body.kind)
        current = (contract.company, contract.year, contract.semester, contract.kind)
        previous = body.previous
        if current == desired:
            return {"id": cid, "name": contract.name}
        if current != (previous.company, previous.year, previous.semester, previous.kind):
            raise HTTPException(409, "O contrato foi alterado. Atualize os dados antes de editar.")
        contract.company, contract.year, contract.semester, contract.kind = desired
        contract.name = f"{body.year}_{body.semester}ºS_{body.company}_{body.kind}"
        audit(db, u, "contract.edit", cid)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Contrato já existe") from None
        return {"id": cid, "name": contract.name}

    @app.put("/api/contracts/{cid}/users/{user_id}")
    def assign(cid: str, user_id: str, u=Depends(admin), db=Depends(db_dep)):
        interventions.require_preventive_scope(db, cid)
        target = db.scalar(select(User).where(User.id == user_id)
                           .with_for_update(read=True).execution_options(populate_existing=True))
        if not target or target.role not in ("admin", "tech"):
            raise HTTPException(404, "Utilizador inexistente")
        accessible(db, u, cid)
        # PUT is idempotent even when another administrator assigns the same
        # account concurrently after our permission checks.
        insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        db.execute(insert(Assignment).values(user_id=user_id, contract_id=cid)
                   .on_conflict_do_nothing(index_elements=[Assignment.user_id, Assignment.contract_id]))
        audit(db, u, "contract.assign", cid + ":" + user_id)
        db.commit()
        return {"ok": True}

    # Return lightweight report summaries in bulk; avoid loading payloads/photos per charger.
    @app.get("/api/contracts/{cid}/chargers")
    def chargers(cid: str, include_detached: bool = False, u=Depends(user_dep), db=Depends(db_dep)):
        accessible(db, u, cid, scoped_listing=db.info.get("order_catalogue"))
        limited = u.role != "admin" and not db.get(Assignment, (u.id, cid))
        members = (select(Charger, MembershipRevision.revision).where(Charger.contract_id == cid)
                   .outerjoin(MembershipRevision, (MembershipRevision.kind == "preventive")
                              & (MembershipRevision.contract_id == cid)
                              & (MembershipRevision.member_id == Charger.id)))
        if not include_detached:
            members = members.where(attached_charger())
        members = members.where(~Charger.id.in_(select(RemovedCharger.charger_id)))
        visible = (Charger.contract_id == cid) & ~Charger.id.in_(select(RemovedCharger.charger_id))
        if limited:
            granted = work_orders.assigned_items(u.id)
            members = members.where(Charger.id.in_(granted))
            visible = visible & Charger.id.in_(granted)
        # Bulk metadata queries; no answer payloads, templates or photo BLOBs.
        summaries = {}
        rows = db.execute(
            select(Report.charger_id, Report.id, Report.status, Report.owner_id, Report.updated, Report.revision,
                   Report.started, Report.finished, ReportCorrection.state.label("correction_state"),
                   ReportCorrection.editor_id.label("correction_editor"),
                   Report.snapshot["charger"]["external_id"].as_string().label("report_charger"),
                   Report.snapshot["contract"]["name"].as_string().label("report_contract"),
                   Report.snapshot["intervention"]["reference"].as_string().label("reference"),
                   ((Report.status == "draft") & Report.id.in_(work_orders.recovery_draft_ids()))
                   .label("work_item_recovery"))
            .join(Charger, Charger.id == Report.charger_id)
            .outerjoin(ReportCorrection, ReportCorrection.id == Report.id)
            .where(visible, Charger.id.in_(work_orders.assigned_items(u.id, report_id=Report.id)) if limited else True)
            .order_by(Report.updated.desc())
        )
        for row in rows:
            if row.correction_state == "editing" and (u.role != "admin" or row.correction_editor != u.id or
                               db.info.get("client_platform") not in ("windows", "linux")):
                continue
            summaries.setdefault(row.charger_id, []).append(
                {
                    "id": row.id,
                    "identifier": report_identifier({
                        "snapshot": {"charger": {"external_id": row.report_charger},
                                     "contract": {"name": row.report_contract}, "intervention": {"reference": row.reference}}}),
                    "status": row.status,
                    **({"work_item_recovery": True} if row.work_item_recovery else {}),
                    "owner_id": row.owner_id,
                    "updated": row.updated,
                    "started": row.started,
                    "finished": row.finished,
                    "revision": row.revision,
                }
            )
        removed = {}
        predecessor = {}
        for row in db.execute(
            select(DeletedReport.charger_id, DeletedReport.id, ReportCorrection.id.label("replacement_id"))
            .select_from(DeletedReport)
            .join(Charger, Charger.id == DeletedReport.charger_id)
            .outerjoin(ReportCorrection, (ReportCorrection.source_id == DeletedReport.id) &
                       (ReportCorrection.state == "committed"))
            .where(visible)
        ):
            removed.setdefault(row.charger_id, []).append(row.id)
            if row.replacement_id:
                predecessor[row.replacement_id] = row.id

        # Clients consume a single replacement UUID per missing report. Walk
        # backwards from visible reports so no link targets a deleted version.
        replacements = {}
        for reports in summaries.values():
            for report in reports:
                current_id = report["id"]
                source_id = predecessor.get(current_id)
                while source_id and source_id not in replacements:
                    replacements[source_id] = current_id
                    source_id = predecessor.get(source_id)

        return [
            {
                "id": c.id,
                "contract_id": cid,
                "station_id": c.station_id,
                "station_updated": c.station.updated if c.station is not None else None,
                "external_id": c.external_id,
                "details": c.details,
                **note_fields(c),
                "membership_revision": membership_revision or 0,
                "reports": summaries.get(c.id, []),
                "deleted_reports": removed.get(c.id, []),
                "report_replacements": {rid: replacements[rid] for rid in removed.get(c.id, []) if rid in replacements},
            }
            for c, membership_revision in db.execute(
                members.options(joinedload(Charger.station), joinedload(Charger.contract_note)).order_by(Charger.external_id)
            )
        ]

    def note_fields(charger):
        note = charger.contract_note
        return {"contract_notes": note.text if note else "", "notes_revision": note.revision if note else 0}

    def contract_charger(db, cid, charger_id):
        charger = db.get(Charger, charger_id)
        if charger is None or charger.contract_id != cid:
            raise HTTPException(404, "PCVE inexistente neste contrato")
        return charger

    def membership_notes(db, cid, charger_id):
        charger = contract_charger(db, cid, charger_id)
        attached = db.get(DetachedCharger, charger_id) is None
        return charger, attached

    def notes_response(charger, attached):
        return {"id": charger.id, "contract_id": charger.contract_id, "external_id": charger.external_id,
                "attached": attached, **note_fields(charger)}

    @app.get("/api/contracts/{cid}/chargers/{charger_id}/notes")
    def read_notes(cid: str, charger_id: str, u=Depends(user_dep), db=Depends(db_dep)):
        accessible(db, u, cid, target=charger_id)
        return notes_response(*membership_notes(db, cid, charger_id))

    @app.put("/api/contracts/{cid}/chargers/{charger_id}/notes")
    def save_notes(cid: str, charger_id: str, body: ContractNotesEdit, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        accessible(db, u, cid, write=True)
        charger, attached = membership_notes(db, cid, charger_id)
        if not attached:
            raise HTTPException(409, "Este ID foi retirado do contrato")
        try:
            value = normalize_contract_notes(body.notes)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        current = note_fields(charger)
        if current["contract_notes"] != value:
            if current["notes_revision"] != body.base_revision:
                raise HTTPException(409, "As notas foram alteradas. Consulte a versão atual antes de guardar.")
            set_contract_notes(charger, value)
            audit(db, u, "contract.notes", charger_id)
        result = notes_response(charger, attached)
        db.commit()
        return result

    def visible_stations(u):
        query = select(Station).order_by(Station.external_id)
        if u.role != "admin":
            # EXISTS gives one row per physical station even when multiple
            # active, assigned contracts include that station.
            assigned = (select(Charger.id)
                        .join(Assignment, Assignment.contract_id == Charger.contract_id)
                        .where(Charger.station_id == Station.id, Assignment.user_id == u.id, attached_charger(),
                               ~select(ContractTrash.contract_id)
                               .where(ContractTrash.contract_id == Charger.contract_id).exists())
                        .exists())
            query = query.where(assigned)
        return query

    @app.get("/api/stations")
    def station_catalogue(u=Depends(user_dep), db=Depends(db_dep)):
        return [station_record(station) for station in db.scalars(visible_stations(u))]

    @app.delete("/api/contracts/{cid}/chargers/{charger_id}")
    def detach_charger(cid: str, charger_id: str, membership_revision: int = Query(0, ge=0),
                       u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        interventions.require_preventive_scope(db, cid)
        accessible(db, u, cid, write=True)
        charger = db.scalar(select(Charger).where(Charger.id == charger_id, Charger.contract_id == cid)
                            .with_for_update())
        if charger is None:
            raise HTTPException(404, "PCVE inexistente neste contrato")
        check_membership_revision(db, "preventive", cid, charger_id, membership_revision)
        if not db.get(DetachedCharger, charger_id):
            db.add(DetachedCharger(charger_id=charger_id))
            db.add(RemovedCharger(charger_id=charger_id, purge_after=(utc_now() + MEMBERSHIP_RETENTION).isoformat()))
            audit(db, u, "contract.detach-pcve", charger_id)
        db.commit()
        return {"ok": True}

    @app.get("/api/contracts/{cid}/removed-chargers")
    def removed_chargers(cid: str, u=Depends(admin), db=Depends(db_dep)):
        accessible(db, u, cid)
        rows = (select(Charger.id, Charger.external_id, RemovedCharger.purge_after)
                .join(RemovedCharger).where(Charger.contract_id == cid, RemovedCharger.purge_after > now())
                .order_by(Charger.external_id))
        return [dict(row._mapping) for row in db.execute(rows)]

    @app.post("/api/contracts/{cid}/chargers/{charger_id}/restore")
    def restore_charger(cid: str, charger_id: str, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        accessible(db, u, cid, write=True)
        charger = db.get(Charger, charger_id)
        if charger is None or charger.contract_id != cid or db.get(interventions.Intervention, cid):
            raise HTTPException(404, "ID inexistente neste contrato.")
        if db.get(DetachedCharger, charger_id):
            if not db.get(RemovedCharger, charger_id) or not reattach_charger(db, charger, restore=True):
                raise HTTPException(410, "O prazo de recuperação deste ID terminou.")
            audit(db, u, "contract.restore-pcve", charger_id)
            db.commit()
        return {"restored": True}

    @app.get("/api/stations/{sid}/reports")
    def station_reports(sid: str, u=Depends(user_dep), db=Depends(db_dep)):
        if db.scalar(visible_stations(u).where(Station.id == sid)) is None:
            raise HTTPException(404, "PCVE inexistente")
        # Historical memberships remain valid for report history. Contracts in
        # the trash and other users' correction drafts follow the normal gates.
        query = (select(Report.id, Report.charger_id, Report.status, Report.started, Report.finished, Contract.name.label("contract"),
                        Contract.id.label("contract_id"),
                        Report.snapshot["charger"]["external_id"].as_string().label("pcve"),
                        Report.snapshot["contract"]["name"].as_string().label("original_contract"),
                        Report.snapshot["intervention"]["reference"].as_string().label("reference"))
                 .join(Charger, Charger.id == Report.charger_id)
                 .join(Contract, Contract.id == Charger.contract_id)
                 .outerjoin(ReportCorrection, ReportCorrection.id == Report.id)
                 .where(Charger.station_id == sid, ~Charger.id.in_(select(RemovedCharger.charger_id)), ~select(ContractTrash.contract_id)
                        .where(ContractTrash.contract_id == Contract.id).exists())
                 .order_by(Report.started.desc(), Report.id))
        if u.role != "admin":
            direct = select(Assignment.contract_id).where(Assignment.user_id == u.id)
            visit_grants = work_orders.assigned_items(u.id, report_id=Report.id).correlate(Report)
            query = query.where(Contract.id.in_(direct) | Charger.id.in_(visit_grants))
        allow_corrections = u.role == "admin" and db.info.get("client_platform") in ("windows", "linux")
        visible = (ReportCorrection.id.is_(None) | (ReportCorrection.state != "editing"))
        if allow_corrections:
            visible = visible | (ReportCorrection.editor_id == u.id)
        return [{"id": row.id, "charger_id": row.charger_id, "status": row.status, "contract": row.contract,
                 "contract_id": row.contract_id, "started": row.started, "finished": row.finished,
                 "identifier": report_identifier({"snapshot": {"charger": {"external_id": row.pcve},
                                                              "contract": {"name": row.original_contract},
                                                              "intervention": {"reference": row.reference}}})}
                for row in db.execute(query.where(visible))]

    @app.patch("/api/stations/{sid}")
    def save_station(sid: str, body: StationEdit, u=Depends(station_admin), db=Depends(db_dep)):
        lock_catalogue(db)
        station = db.get(Station, sid)
        if station is None:
            raise HTTPException(404, "ID de PCVE inexistente")
        try:
            if edit_station(station, body.base_updated, body.fields, u.id):
                audit(db, u, "stations.edit", sid)
        except StationConflict as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        result = station_record(station)
        db.commit()
        return result

    # ASGI decodes the slash in names such as "North / South" before route matching.
    @app.get("/api/companies/{company:path}/import-profile")
    def profile(company: str, u=Depends(admin), db=Depends(db_dep)):
        p = db.get(ImportProfile, company)
        return p.mapping if p else {}

    # These endpoints use synchronous SQLAlchemy, XML and image processing.
    # Run the complete operation in FastAPI's bounded worker pool, keeping the
    # event loop available for uploads and other clients (including health checks).
    def file_bytes(file, limit=20 * 1024 * 1024):
        data = file.file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, f"Máximo {limit // (1024 * 1024)} MiB por ficheiro")
        return data

    @app.post("/api/imports/analyse")
    def import_analyse(file: UploadFile = File(), u=Depends(admin)):
        return analyse(file_bytes(file))

    def import_mapping(raw):
        try:
            config = json.loads(raw)
        except ValueError:
            raise HTTPException(422, "Mapeamento JSON inválido") from None
        if not isinstance(config, dict):
            raise HTTPException(422, "Mapeamento deve ser objeto")
        return config

    def import_preview(db, kind, cid, digest, config, result):
        records = result["records"]
        if kind == "corrective":
            stations = interventions.coverage_stations(db, records)
            errors = interventions.check_removed_coverage(db, cid, records, stations)
            if errors:
                removed = {error["id"] for error in errors}
                records = [row for row in records if row["external_id"] not in removed]
                result["errors"].extend(errors)
        else:
            stations = stations_for_import(db, records)
        operation = preview_id(db, kind, cid, digest, config, records, stations)
        return {"count": len(records), "errors": result["errors"],
                "sample": records[:10], "records": records,
                "profile": result.get("profile"), "operation_id": str(operation)}

    def import_records(result):
        if result["errors"]:
            raise HTTPException(422, {
                "message": "Importação bloqueada; corrija os IDs", "errors": result["errors"],
            })
        return result["records"]

    def excel_response(rows, *, include_notes):
        return Response(contract_workbook(rows, include_notes=include_notes),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="PCVEs.xlsx"', "Cache-Control": "no-store"})

    @app.get("/api/contracts/{cid}/ids.xlsx")
    def export_contract_ids(cid: str, u=Depends(admin), db=Depends(db_dep)):
        interventions.require_preventive_scope(db, cid)
        accessible(db, u, cid)
        query = (select(Charger).options(joinedload(Charger.station), joinedload(Charger.contract_note))
                 .where(Charger.contract_id == cid, attached_charger()).order_by(Charger.external_id))
        rows = [(c.external_id, c.details, c.contract_note.text if c.contract_note else "")
                for c in db.scalars(query)]
        return excel_response(rows, include_notes=True)

    def require_coverage(db, key):
        if not db.get(CorrectiveContract, key):
            raise HTTPException(404, "Contrato de corretivas inexistente.")

    @app.get("/api/corrective-contracts/{cid}/ids.xlsx")
    def export_coverage_ids(cid: uuid.UUID, u=Depends(admin), db=Depends(db_dep)):
        key = str(cid)
        require_coverage(db, key)
        query = (select(Station).join(CorrectiveCoverage).where(CorrectiveCoverage.contract_id == key)
                 .order_by(Station.external_id))
        return excel_response([(s.external_id, s.details, "") for s in db.scalars(query)], include_notes=False)

    @app.post("/api/corrective-contracts/{cid}/import")
    def import_coverage(cid: uuid.UUID, file: UploadFile = File(), mapping: str = Form(),
                        commit: bool = Form(False), operation_id: uuid.UUID | None = Form(None),
                        u=Depends(admin), db=Depends(db_dep)):
        key = str(cid)
        config = import_mapping(mapping)
        data = file_bytes(file)
        if config.get("ids_only"):
            result = interventions.corrective_sheet(data, config.get("current_operator", ""))
        else:
            result = parse(data, config, contract_notes=False)
        # Scope the receipt to this contract so a retry cannot reapply a stale operator.
        digest = hashlib.sha256(b"corrective:" + cid.bytes + data).hexdigest()
        if not commit:
            require_coverage(db, key)
            return import_preview(db, "corrective", key, digest, config, result)
        records = import_records(result)
        if not records:
            raise HTTPException(422, "O Excel não contém IDs de PCVEs.")
        lock_catalogue(db)
        require_coverage(db, key)
        if operation_id:
            prior = db.get(StationImportBatch, str(operation_id))
            if prior:
                if prior.digest != digest or prior.mapping != config:
                    raise HTTPException(409, "Confirmação inválida. Repita a pré-visualização.")
                return prior.result
        stations = interventions.coverage_stations(db, records)
        check_preview(operation_id, db, "corrective", key, digest, config, records, stations)
        outcome = interventions.merge_coverage(db, key, records, stations)
        if operation_id:
            db.add(StationImportBatch(id=str(operation_id), mapping=config, digest=digest, result=outcome))
        audit(db, u, "corrective-contract.import", key)
        db.commit()
        return outcome

    @app.post("/api/stations/import")
    def import_stations(file: UploadFile = File(), mapping: str = Form(), commit: bool = Form(False),
                        operation_id: uuid.UUID | None = Form(None),
                        u=Depends(station_admin), db=Depends(db_dep)):
        data = file_bytes(file)
        config = import_mapping(mapping)
        result = parse(data, config, contract_notes=False)
        digest = hashlib.sha256(data).hexdigest()
        if not commit:
            return import_preview(db, "catalogue", None, digest, config, result)
        records = import_records(result)
        if not records:
            raise HTTPException(422, "O Excel não contém IDs de PCVEs")
        lock_catalogue(db)
        # A retry may arrive after another administrator's successful import.
        # Check the durable receipt under the same lock that protects station changes.
        if operation_id:
            prior = db.get(StationImportBatch, str(operation_id))
            if prior:
                if prior.digest != digest or prior.mapping != config:
                    raise HTTPException(409, "A confirmação pertence a outra importação. Repita a pré-visualização.")
                return prior.result
        existing = stations_for_import(db, records)
        check_preview(operation_id, db, "catalogue", None, digest, config, records, existing)
        updated = len(existing)
        for record in records:
            get_or_create_station(db, record["external_id"], record["details"], existing)
        outcome = {"created": len(records) - updated, "updated": updated}
        if operation_id:
            db.add(StationImportBatch(id=str(operation_id), mapping=config, digest=digest, result=outcome))
        audit(db, u, "stations.import", digest)
        db.commit()
        return outcome

    # A contract import writes canonical station data and its memberships in
    # one transaction. Its counters still refer to memberships for older apps.
    @app.post("/api/contracts/{cid}/import")
    def import_file(
        cid: str,
        file: UploadFile = File(),
        mapping: str = Form(),
        commit: bool = Form(False),
        operation_id: uuid.UUID | None = Form(None),
        u=Depends(admin),
        db=Depends(db_dep),
    ):
        interventions.require_preventive_scope(db, cid)
        config = import_mapping(mapping)
        logos = selection(config["report_logos"]) if "report_logos" in config else None
        issuer = config.get("report_issuer")
        if issuer is not None and issuer not in ISSUERS:
            raise HTTPException(422, "Escolha Lem ou CSMTEC como entidade do report")
        branding_revision = config.get("branding_revision")
        if branding_revision is not None and (type(branding_revision) is not int or branding_revision < 0):
            raise HTTPException(422, "Revisão do formato inválida")
        data = file_bytes(file)
        result = parse(data, config)
        digest = hashlib.sha256(data).hexdigest()
        # Parsing does not need a contract lock: keep ordinary field requests
        # moving while a large workbook is decoded. Recheck access/retention
        # afterwards, then acquire the final lock directly (never upgrade a
        # shared lock). Only the database commit phase serializes writers.
        if not commit:
            accessible(db, u, cid)
            return import_preview(db, "preventive", cid, digest, config, result)
        records = import_records(result)
        lock_catalogue(db)
        contract = accessible(db, u, cid, write=True)
        batch = str(operation_id) if operation_id else uid()
        prior = db.get(ImportBatch, batch)
        if prior:
            if prior.contract_id != cid or prior.mapping != config or prior.digest != digest:
                raise HTTPException(409, "A confirmação pertence a outra importação. Repita a pré-visualização.")
            return prior.result
        stations = stations_for_import(db, records)
        check_preview(operation_id, db, "preventive", cid, digest, config, records, stations)
        if logos is not None or issuer is not None:
            current_style = contract_presentation(db, cid)
            save_presentation(db, cid, issuer or current_style["issuer"],
                [logo["id"] for logo in (logos if logos is not None else current_style["client_logos"])],
                branding_revision)
        created = changed = 0
        existing = {
            c.external_id: c for c in db.scalars(select(Charger).options(joinedload(Charger.contract_note))
                                                  .where(Charger.contract_id == cid))
        }
        for rec in records:
            station = get_or_create_station(db, rec["external_id"], rec["details"], stations)
            c = existing.get(rec["external_id"])
            if c:
                reattach_charger(db, c)
                c.station = station
                changed += 1
            else:
                c = Charger(id=uid(), contract_id=cid, external_id=rec["external_id"], station=station)
                db.add(c)
                existing[c.external_id] = c
                created += 1
            if "contract_notes" in rec:
                set_contract_notes(c, rec["contract_notes"])
        # Companies can span several contracts. A per-contract lock cannot
        # protect their shared profile key: use one atomic upsert instead of
        # SELECT-then-INSERT. The last committed mapping remains the default.
        insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        profile_mapping = {k: v for k, v in config.items()
                           if k not in ("report_logos", "report_issuer", "branding_revision", "current_operator")}
        profile = insert(ImportProfile).values(company=contract.company, mapping=profile_mapping)
        db.execute(profile.on_conflict_do_update(
            index_elements=[ImportProfile.company], set_={"mapping": profile.excluded.mapping}))
        out = {"created": created, "updated": changed}
        db.add(
            ImportBatch(
                id=batch,
                contract_id=cid,
                mapping=config,
                digest=digest,
                result=out,
            )
        )
        audit(db, u, "import.commit", batch)
        db.commit()
        return out

    # A revision-zero client may be recovering from a lost creation acknowledgement.
    # A tombstone produces 410, not exists=false, so stale clients cannot recreate a deleted report.
    @app.get("/api/reports/{rid}/exists")
    def report_exists(rid: str, u=Depends(user_dep), db=Depends(db_dep)):
        r = db.get(Report, rid)
        if not r:
            if db.get(DeletedReport, rid):
                report_access(db, u, rid)
            return {"exists": False}
        return {"exists": True, **sync_report(db, u, rid)}

    @app.get("/api/reports/{rid}")
    def get_report(rid: str, include_stored_payload: bool = False, include_identity: bool = False,
                   u=Depends(user_dep), db=Depends(db_dep)):
        document = sync_report(db, u, rid, include_stored_payload)
        if include_identity:
            document["export_identity"] = report_export_identity(db, document)
        return document

    def sync_report(db, user, rid, include_stored_payload=False):
        # PostgreSQL READ COMMITTED and SQLite can expose a newer attachment
        # list than the report read by the access check. Recheck the revision
        # after assembling the response instead of locking out uploads.
        for _ in range(2):
            report = report_access(db, user, rid)
            result = sync_report_json(db, report, include_stored_payload)
            current = db.scalar(select(Report.revision).where(Report.id == rid))
            if current == report.revision:
                return result
            db.expire_all()
        raise HTTPException(503, "Report em atualização. Tente novamente.",
                            headers={"Retry-After": "1"})

    def sync_report_json(db, report, include_stored_payload):
        rid = report.id
        result = report_json(db, report)
        if include_stored_payload and result["template"]["version"] != report.template.get("version"):
            # A 0.11.1 client may have migrated its visible draft while retaining
            # an older evidence receipt. Allow comparison with the stored form.
            result["stored_payload"] = report.payload
        if include_stored_payload and report.status == "draft":
            # A replacement removes the old UUID and advances the revision just
            # like a DELETE. A client recovering a lost reply must distinguish
            # the two without receiving other devices' private receipt data.
            replaced = select(Photo.id).where(
                Photo.report_id == rid,
                Photo.replacement_receipt["base_revision"].as_integer() == report.revision - 1,
            ).limit(1)
            result["last_revision_replaced_photo"] = db.scalar(replaced) is not None
        return result

    # Accept timezone-aware ISO dates and normalize to UTC; missing dates use server time.
    def report_time(payload, key):
        raw = payload.get(key)
        if not raw:
            return now()
        if not isinstance(raw, str):
            raise HTTPException(422, "Data inválida")
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if value.tzinfo is None:
                raise ValueError("timezone necessária")
            return value.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            raise HTTPException(422, "Data ISO 8601 inválida")

    def validate_report_payload(db, r, body):
        # Both ordinary closure and direct correction commits must enforce current
        # draft rules. A copied historical template must not bypass photo checks.
        legacy_closure = body.checklist_version in FROZEN_TEMPLATES and (body.frozen_history or body.status == "closed") and r.template.get("version") == body.checklist_version
        if body.frozen_history:
            if not legacy_closure or not body.payload.get("started") or not body.payload.get("finished"):
                raise HTTPException(422, "O envio histórico exige um report anterior já fechado, com início e fim")
            corrections.checked_times(body.payload)
        if r.template.get("frozen_upload") and not legacy_closure:
            if body.status != "draft" or body.checklist_version != TEMPLATE["version"]:
                raise HTTPException(409, "Este report antigo está a terminar a sincronização do fecho")
            # Owner/revision were checked under the write lock by put_report.
            # Explicitly reopening as a current draft abandons a rejected old
            # closure; remove the transfer marker and migrate in this transaction.
            r.template = {key: value for key, value in r.template.items() if key != "frozen_upload"}
        # A media-only upload can persist the projection at the original base.
        # The first answers PUT still owns its one opportunity to import offline edits.
        importing = draft_media.take_import_keys(r)
        if (not isinstance(body, ReportInput) or body.v10_draft_media is None
                or body.checklist_version != 11 or body.status != "draft"):
            importing = set()
        if legacy_closure:
            frozen = dict(r.template)
            if body.status == "draft": frozen["frozen_upload"] = True
            else: frozen.pop("frozen_upload", None)
            r.template = corrected_draft_template(frozen, r.status, upgrade=False)
        else:
            persist_upgrade(db, r, template_for_snapshot(r.snapshot))
        if body.checklist_version != r.template.get("version"):
            raise HTTPException(409, "A checklist mudou. Atualize a app e o report; a cópia local foi conservada")
        # Validate the projected text, not only the shorter inputs from which
        # migration may have merged it. GET and PUT must return the same payload.
        body.payload = corrected_draft_payload(body.payload, r.template, r.status, upgrade=False)
        # The v6 migration retained full answers outside ANT. Keep the saved
        # originals even when a client sends only the merged general notes.
        retired = r.payload.get("retired_answers")
        if retired:
            if body.payload.get("retired_answers", retired) != retired:
                raise HTTPException(422, "Os registos anteriores são apenas de leitura")
            body.payload["retired_answers"] = retired
        check_payload_size(body.payload)
        try:
            validate_identities(r.template)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        items = {i["id"]: i for s in r.template["sections"] for i in s["items"]}
        answers = body.payload.get("answers", {})
        if not isinstance(answers, dict) or any(k not in items for k in answers):
            raise HTTPException(422, "Resposta/checkpoint inválido")
        archived = historical_keys(r.template)
        if isinstance(body, ReportInput):
            draft_media.register(db, r, body.v10_draft_media, body.v10_draft_media_sizes, importing, archived)
        if body.status == "closed" and r.template.get("pending_v10_media"):
            raise HTTPException(409, "Faltam evidências anteriores por enviar")
        if archived:
            # Archived fields are immutable even for an administrator. A missing
            # entry must never silently erase an observation or a signature.
            for field in ("answers", "signatures", "legacy_signatures"):
                submitted = body.payload.get(field, {})
                previous = r.payload.get(field, {})
                if not isinstance(submitted, dict) or not isinstance(previous, dict):
                    raise HTTPException(422, "Histórico inválido")
                protected = archived if field != "legacy_signatures" else previous.keys() | submitted.keys()
                if field == "answers":
                    protected = protected - (importing & submitted.keys())
                if any((key in submitted) != (key in previous) or submitted.get(key) != previous.get(key)
                       for key in protected):
                    if field != "answers":
                        raise HTTPException(422, "A assinatura histórica é apenas de leitura")
                    raise HTTPException(422, "Os registos anteriores são apenas de leitura")
        # Compatibility with clients that inserted null for untouched optional fields.
        # Required answers and non-null invalid data still undergo strict validation.
        answers = {key: a for key, a in answers.items()
                   if key in archived or a is not None or not items[key].get("optional")}
        if "answers" in body.payload:
            body.payload["answers"] = answers
        for key, a in answers.items():
            if key in archived and (key not in importing or a == r.payload.get("answers", {}).get(key)):
                continue
            code = display_code(items[key])
            if (
                not isinstance(a, dict)
                or not isinstance(a.get("value", ""), str)
                or not isinstance(a.get("notes", ""), str)
            ):
                raise HTTPException(422, code + ": resposta deve ter texto e observações")
            # General notes can merge several formerly independent 8000-character
            # fields (up to 24002 in the v6 migration). Keep a bounded allowance
            # for that complete text, plus the unchanged total payload limit.
            notes_limit = REPORT_LIMITS["general_note_characters" if items[key]["kind"] == "notes" else "answer_characters"]
            if len(a.get("value", "")) > REPORT_LIMITS["answer_characters"] or len(a.get("notes", "")) > notes_limit:
                raise HTTPException(422, code + ": texto demasiado longo")
            if "assessment" in a and (not items[key].get("reading_required") or a["assessment"] not in ("OK", "NOK")):
                raise HTTPException(422, "Avaliação inválida")
            if items[key]["kind"] == "status" and a.get("value", "") not in ["", "OK", "NOK", "NA"]:
                raise HTTPException(422, "Estado deve ser OK, NOK ou NA")
        answers = body.payload.get("answers", {})
        if r.template.get("version", 0) >= 7:
            # Recompute independently of the client; never silently refill a note
            # the technician cleared to enter their own observation.
            active = {key: value for key, value in answers.items() if key not in archived}
            answers = {**answers, **apply_assessments(active, version=r.template["version"])}
            body.payload["answers"] = answers
        try:
            validate_extras(body.payload, items)
        except ValueError as error:
            raise HTTPException(422, str(error))
        if body.status == "closed":
            # Drafts retain in-progress typing (e.g. a trailing decimal separator).
            # A closed report must contain complete, formatted measurements.
            for key, answer in answers.items():
                if key in archived:
                    continue
                measurement_key = canonical(key) if r.template.get("version", 0) < 7 and milliamp(key) else items[key].get("measurement_key", key)
                if items[key].get("instantaneous_default") and not answer.get("value", "").strip():
                    continue
                if items[key].get("trip_modes") and answer.get("value") == "Seletivo":
                    continue
                if measurement_digits(measurement_key):
                    try:
                        answer["value"] = format_value(measurement_key, answer.get("value", ""), checkpoint=display_code(items[key]))
                    except ValueError as error:
                        raise HTTPException(422, str(error))
            photos = photo_metadata(db, r.id)
            try:
                validate_extras(body.payload, items, photos)
            except ValueError as error:
                raise HTTPException(422, str(error))
            errors = []
            for key, item in items.items():
                if key in archived:
                    continue
                code = display_code(item)
                if key == "MAN.11" and r.template.get("version", 0) >= 7 and maintenance_reading(answers, key) == 0:
                    errors.append(code + ": o calibre configurado deve ser superior a zero")
                a = answers.get(key, {})
                value = a.get("value", "").strip()
                if not value and not item.get("optional"):
                    errors.append(code + ": falta resposta")
                if item.get("assessment_required") and not not_applicable(value) and a.get("assessment") not in ("OK", "NOK"):
                    errors.append(code + ": escolha OK, NOK ou N/A")
                if item.get("reading_required") and value.upper() in ("OK", "NOK"):
                    errors.append(code + ": falta valor medido")
                if not item.get("notes_disabled") and (value == "NOK" or a.get("assessment") == "NOK") and not a.get("notes", "").strip():
                    errors.append(code + ": NOK precisa de observação")
                test_na = not_applicable(value) and not (item.get("assessment_required") and a.get("assessment"))
                if item.get("na_notes_required") and test_na and not a.get("notes", "").strip():
                    errors.append(code + ": N/A precisa de observação")
                if (
                    item.get("photo_required", False)
                    and (item.get("photo_always") or not test_na)
                    and not any(p["checkpoint"] == key and not p["mime"].startswith("video/") for p in photos)
                ):
                    errors.append(code + ": falta fotografia")
            if errors:
                raise HTTPException(422, {"message": "Checklist incompleta", "items": errors})
        check_payload_size(body.payload)

    # Create or update a report with optimistic concurrency. Ownership/revision conditions
    # are enforced in the final UPDATE, not just in an earlier read. Closure validates all evidence.
    @app.put("/api/reports/{rid}")
    def put_report(rid: str, body: ReportInput, u=Depends(user_dep), db=Depends(db_dep)):
        return write_report(rid, body, u, db)

    @app.post("/api/reports/{rid}/admin-close")
    def admin_close_report(rid: str, body: AdminReportRevision, u=Depends(admin), db=Depends(db_dep)):
        uuid_check(rid)
        lock_catalogue(db)
        report = report_access(db, u, rid)
        # Read the synchronized answers only after checking the locked revision.
        closure = ReportInput(
            charger_id=report.charger_id, base_revision=body.base_revision,
            checklist_version=TEMPLATE["version"], status="closed",
            payload={},
        )
        return write_report(rid, closure, u, db, admin_close=True)

    def write_report(rid, body, u, db, *, admin_close=False):
        uuid_check(rid)
        if body.status not in ["draft", "closed"]:
            raise HTTPException(422, "Estado inválido")
        check_payload_size(body.payload)
        charger = db.get(Charger, body.charger_id)
        if not charger:
            raise HTTPException(404, "Carregador inexistente")
        # Claiming a planned visit and accepting its closure serialize with planning
        # and imports. Acquire the catalogue before the contract and its membership.
        full_grant = u.role == "admin" or db.scalar(select(Assignment.user_id).where(
            Assignment.user_id == u.id, Assignment.contract_id == charger.contract_id))
        if not admin_close and (body.base_revision == 0 or body.status == "closed" or body.work_item_id or not full_grant):
            lock_catalogue(db)
        # A closed visit can still authorize its correction tombstone even
        # though its crew can no longer write new reports for that visit.
        if tombstone := db.get(DeletedReport, rid):
            raise_deleted_report(db, u, tombstone)
        contract = accessible(db, u, charger.contract_id, target=charger.id, report_id=rid, working=True)
        charger = db.scalar(select(Charger).where(Charger.id == body.charger_id).with_for_update())
        if tombstone := db.get(DeletedReport, rid):
            raise_deleted_report(db, u, tombstone)
        # Serialize answer/closure validation with photo writes and ownership changes.
        r = db.scalar(select(Report).where(Report.id == rid).with_for_update()
                      .execution_options(populate_existing=True))
        creating = r is None
        if admin_close and (creating or r.status != "draft" or r.template.get("frozen_upload")):
            raise HTTPException(409, "Só pode fechar um rascunho sincronizado e ainda aberto.")
        bound = work_orders.bound_item(db, rid)
        visit = bound
        if body.work_item_id:
            visit = db.get(work_orders.WorkItem, str(body.work_item_id))
            if (not visit or visit.target != charger.id or visit.state != "pending"
                    or (bound and visit.id != bound.id)):
                raise HTTPException(409, "A visita de origem mudou ou terminou. A cópia local foi conservada.")
        elif not full_grant and not bound:
            # Existing pre-upgrade server drafts can adopt their still-active
            # visit. A new offline UUID must identify its originating item.
            visit = work_orders.pending_item(db, charger.id) if r else None
            if visit is None:
                raise HTTPException(403, "Indique a tarefa de origem para enviar este rascunho.")
        if creating or body.status == "closed":
            planned = visit or work_orders.pending_item(db, charger.id)
            # A directly shared draft can be scheduled after the technician starts it.
            if planned and planned.kind in work_orders.INTERVENTION_KINDS:
                order = db.get(work_orders.WorkOrder, planned.order_id)
                if not work_orders.has_started(order, work_orders.lisbon_now().date().isoformat()):
                    return JSONResponse(status_code=409, content={
                        "reason": "work_order_not_started",
                        "detail": "A ordem desta intervenção ainda não começou.",
                    })
        if r:
            # Authorize and check the revision before migrating. Validation below
            # atomically upgrades editable v6 data and checks the resulting schema.
            if admin_close:
                work_orders.require_editable_visit(db, rid)
            else:
                report_access(db, u, rid, write=True)
            if db.get(ReportCorrection, rid) and body.status == "closed":
                raise HTTPException(409, "Guarde a correção pela operação de substituição do original")
            if r.charger_id != charger.id:
                raise HTTPException(409, "Não pode alterar carregador do report")
            if r.revision != body.base_revision:
                raise HTTPException(
                    409, {"message": "Report alterado noutro dispositivo", "revision": r.revision}
                )
            if r.status == "closed":
                raise HTTPException(409, "Report fechado é imutável; crie nova intervenção")
            if admin_close:
                # Match the owner's GET before validation migrates the stored form.
                # Raw historical answers can have different IDs or null text fields.
                target = corrected_draft_template(
                    r.template, r.status, commissioning=is_commissioning(r.snapshot)
                )
                projected = corrected_draft_payload(r.payload, r.template, r.status, target_template=target)
                body.payload = {**projected, "started": r.started, "finished": now()}
        else:
            # One field draft per planned visit. Keep ordinary unplanned contract
            # work independent. Exact retries still use the existing report above.
            job = db.get(interventions.Intervention, charger.id)
            if job and db.scalar(select(Report.id).where(Report.charger_id == charger.id,
                                                         interventions.active_report()).limit(1)):
                raise HTTPException(409, "Esta intervenção já tem um relatório. Abra o relatório existente.")
            if planned and db.scalar(work_orders.current_drafts(planned).limit(1)):
                raise HTTPException(409, "Este ID já tem um rascunho. Consulte o proprietário na ordem. A cópia local foi conservada.")
            if db.get(DetachedCharger, charger.id):
                raise DetachedMembership()
            legacy_closed = body.checklist_version in FROZEN_TEMPLATES and (body.status == "closed" or body.frozen_history)
            if body.checklist_version != TEMPLATE["version"] and not legacy_closed:
                raise HTTPException(409, "A checklist mudou. Crie um novo report; o rascunho antigo foi conservado para consulta")
            if body.base_revision != 0:
                raise HTTPException(409, "Report inexistente com revisão diferente de zero")
            try:
                form = (FROZEN_TEMPLATES[body.checklist_version] if legacy_closed
                        else intervention_template(job.kind if job else None))
                if (body.v10_draft_media is not None and body.checklist_version == 11
                        and body.status == "draft" and not (job and job.kind == "commissioning")):
                    # An unsent older draft needs its original set of keys before
                    # the ordinary locked migration, including evidence-only rows.
                    form = FROZEN_TEMPLATES[10]
                checklist = for_charger(form, charger.details)
                # Older compatible clients still send the former Type 2 name.
                # Compare physical connector order/count after alias normalization.
                supplied_connectors = ([connector_alias(name) for name in body.load_test_connectors]
                                       if body.load_test_connectors is not None else None)
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            if (
                body.load_test_connectors is not None
                and supplied_connectors != checklist["load_test_connectors"]
            ):
                raise HTTPException(
                    409,
                    "Os conectores do carregador foram alterados. Atualize o catálogo e crie uma nova intervenção; a cópia local é conservada.",
                )
            r = Report(
                id=rid,
                charger_id=charger.id,
                owner_id=u.id,
                revision=0,
                payload={},
                started=report_time(body.payload, "started"),
                snapshot={
                    "charger": {**charger.details, "external_id": charger.external_id, "station_id": charger.station_id},
                    "contract": {
                        "name": contract.name,
                        "report_logos": contract_logos(db, contract.id),
                        "company": contract.company,
                        "year": contract.year,
                        "semester": contract.semester,
                        "kind": contract.kind,
                    },
                    **(interventions.report_context(db, job, contract.name) if job else {}),
                },
                template=checklist,
            )
            db.add(r)
            db.flush()
        if visit and not bound:
            db.add(work_orders.WorkItemDraft(item_id=visit.id, report_id=rid))
            db.flush()
        validate_report_payload(db, r, body)
        if creating and r.template.get("version", 0) >= 4:
            # Freeze the identity once. Subsequent edits and retried uploads cannot
            # replace the reference used to detect a concurrent catalogue change.
            opening = opening_identity(r.snapshot["charger"], body.station_identity_at_start,
                                       body.payload.get("answers", {}))
            r.snapshot = {**r.snapshot, "charger": opening}
        next_snapshot = r.snapshot
        finished = None
        if body.status == "closed":
            finished = report_time(body.payload, "finished")
            corrections.checked_times({"started": r.started, "finished": finished})
            if body.payload.get("started") and report_time(body.payload, "started") != report_time({"started": r.started}, "started"):
                raise HTTPException(422, "O início do report deve coincidir com o rascunho guardado")
            try:
                next_snapshot = close_identity(db, charger, r, body.payload, u.id)
            except StationConflict as error:
                raise HTTPException(409, str(error))
            except ValueError as error:
                raise HTTPException(422, str(error))
        new_revision = body.base_revision + 1
        updated = now()
        owner_id = r.owner_id if admin_close else u.id
        result = db.execute(
            update(Report)
            .where(Report.id == rid, Report.owner_id == owner_id, Report.revision == body.base_revision)
            .values(
                payload=body.payload,
                snapshot=next_snapshot,
                revision=new_revision,
                status=body.status,
                updated=updated,
                finished=finished,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise HTTPException(409, "Conflito de revisão; atualize antes de editar")
        if body.status == "closed":
            work_orders.accept_closure(db, charger, rid, u, updated)
        if admin_close:
            audit(db, u, "report.admin-close", rid, {
                "owner_id": owner_id, "revision": new_revision, "finished": finished,
            })
        else:
            audit(db, u, "report." + body.status, rid)
        db.refresh(r)
        out = report_json(db, r)
        if body.status == "closed":
            revisions.record(db, r, out, u.id, "closed")
        db.commit()
        return out

    def lock_closed_report(db, u, rid):
        """Serialize date edits and restores with correction, closure and deletion."""
        uuid_check(rid)
        lock_catalogue(db)
        source = report_access(db, u, rid)
        corrections.lock_charger(db, source.charger_id)
        report = db.scalar(select(Report).where(Report.id == rid).with_for_update()
                           .execution_options(populate_existing=True))
        if not report or report.status != "closed":
            raise HTTPException(409, "O report mudou ou não está fechado. Atualize antes de editar.")
        return report

    def require_no_open_correction(db, rid):
        if db.scalar(select(ReportCorrection.id).where(
                ReportCorrection.source_id == rid, ReportCorrection.state == "editing").limit(1)):
            raise HTTPException(409, "Conclua ou cancele a correção em curso antes de alterar o report.")

    @app.post("/api/reports/{rid}/times")
    def change_report_times(rid: str, body: ReportTimes, u=Depends(admin), db=Depends(db_dep)):
        """Correct just the instants, keeping the closed report, evidence and visit intact."""
        report = lock_closed_report(db, u, rid)
        require_no_open_correction(db, rid)
        if report.revision != body.base_revision:
            raise HTTPException(409, "O report mudou ou não está fechado. Atualize antes de editar.")
        before = {"started": report.started, "finished": report.finished}
        after = {key: report_time(body.model_dump(), key) for key in before}
        corrections.checked_times(after)
        if before == after:
            return report_json(db, report)
        previous = revisions.baseline(db, report, report_json)
        payload = {**report.payload, **after}
        check_payload_size(payload)
        result = db.execute(
            update(Report)
            .where(Report.id == rid, Report.status == "closed", Report.revision == body.base_revision)
            .values(**after, payload=payload, revision=body.base_revision + 1, updated=now())
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise HTTPException(409, "Conflito de revisão. Atualize antes de editar.")
        audit(db, u, "report.times", rid, {
            "owner_id": report.owner_id, "revision": body.base_revision + 1, "before": before, "after": after,
        })
        db.refresh(report)
        out = report_json(db, report)
        revisions.record(db, report, out, u.id, "times", previous)
        db.commit()
        return out

    @app.post("/api/reports/{rid}/corrections")
    def begin_correction(rid: str, body: CorrectionInput, u=Depends(admin), db=Depends(db_dep)):
        corrections.desktop_admin(db, u)
        corrections.lock_report_users(db, rid)
        source = report_access(db, u, rid)
        report, created = corrections.begin(
            db, u, source, body.id, body.base_revision, template_for_snapshot(source.snapshot)
        )
        if created:
            audit(db, u, "report.correction.begin", report.id)
        result = report_json(db, report)
        db.commit()
        return result

    @app.post("/api/reports/{rid}/correction/commit")
    def commit_correction(rid: str, body: CorrectionCommitInput, u=Depends(admin), db=Depends(db_dep)):
        corrections.desktop_admin(db, u)
        corrections.lock_report_users(db, rid)
        lock_catalogue(db)
        report = report_access(db, u, rid)
        report, previous = corrections.commit(
            db, u, report, body, validate_report_payload, template_for_snapshot(report.snapshot), report_json
        )
        if previous:
            correction = db.get(ReportCorrection, report.id)
            db.execute(update(work_orders.WorkItem).where(work_orders.WorkItem.report_id == correction.source_id)
                       .values(report_id=report.id))
            audit(db, u, "report.correction.commit", report.id)
        result = report_json(db, report)
        if previous:
            revisions.record(db, report, result, u.id, "correction", previous)
        db.commit()
        return result

    def owner_choices(db, report):
        cid = db.get(Charger, report.charger_id).contract_id
        return work_orders.report_owner_choices(db, report, cid)

    @app.get("/api/reports/{rid}/owners")
    def report_owners(rid: str, u=Depends(admin), db=Depends(db_dep)):
        users = db.scalars(owner_choices(db, report_access(db, u, rid)))
        return [
            {"id": x.id, "name": x.name, "label": x.name + " • " + x.email, "role": x.role}
            for x in users
        ]

    def change_draft_owner(db, report, owner_id, actor):
        # Both ownership actions use the same revision advance and history record.
        # Both /owner and an intervention handoff hold the report lock here.
        if blocker := work_orders.handoff_blocker(report):
            raise HTTPException(409, blocker)
        old_owner = report.owner_id
        changed = db.execute(
            update(Report)
            .where(Report.id == report.id, Report.revision == report.revision,
                   Report.owner_id == old_owner, Report.status == "draft")
            .values(owner_id=owner_id, revision=report.revision + 1, updated=now())
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            raise HTTPException(409, "Propriedade ou revisão alterada; tente novamente")
        db.add(OwnershipTransfer(id=uid(), report_id=report.id, old_owner_id=old_owner,
                                 new_owner_id=owner_id, actor_id=actor.id))
        audit(db, actor, "report.transfer", report.id)
        db.refresh(report)

    @app.post("/api/reports/{rid}/owner")
    def transfer_owner(rid: str, body: TransferInput, u=Depends(admin), db=Depends(db_dep)):
        # Lock the recipient before the catalogue. This serializes visit eligibility
        # with planning and prevents transferring to a concurrently removed account.
        target = db.scalar(select(User).where(User.id == body.owner_id)
                           .with_for_update(read=True).execution_options(populate_existing=True))
        if not target or target.role not in ("admin", "tech"):
            raise HTTPException(422, "Proprietário inexistente")
        lock_catalogue(db)
        r = report_access(db, u, rid)
        if db.get(ReportCorrection, rid):
            raise HTTPException(409, "Uma cópia de correção não pode ser transferida")
        # Same lock order as PUT/delete; all photo mutations also lock this report.
        db.scalar(select(Charger).where(Charger.id == r.charger_id).with_for_update())
        r = db.scalar(
            select(Report)
            .where(Report.id == rid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not r:
            raise HTTPException(410, "Report apagado")
        if r.status != "draft":
            raise HTTPException(409, "Só pode transferir rascunhos")
        if r.revision != body.base_revision:
            raise HTTPException(409, "Report alterado; consulte a versão atual antes de transferir")
        if db.scalar(owner_choices(db, r).where(User.id == target.id)) is None:
            raise HTTPException(403, "O técnico não tem acesso a este relatório ou à visita de origem.")
        if r.owner_id == target.id:
            return report_json(db, r)
        change_draft_owner(db, r, target.id, u)
        result = report_json(db, r)
        db.commit()
        return result

    # Administrative deletion is intentionally broader than editing ownership.
    # Delete image rows and create a permanent report tombstone in the same transaction.
    @app.delete("/api/reports/{rid}")
    def delete_report(rid: str, base_revision: int, correction_only: bool = False,
                      evidence_digest: str | None = None, u=Depends(user_dep), db=Depends(db_dep)):
        uuid_check(rid)
        corrections.lock_report_users(db, rid)
        # Serialize technician deletion with planning and resolution of the
        # originating visit. A cached report revision can outlive the visit.
        if u.role != "admin":
            lock_catalogue(db)
        r = db.get(Report, rid) or db.get(DeletedReport, rid)
        if not r:
            raise HTTPException(404, "Report inexistente")
        # Contract -> charger -> report matches retention and console mutations.
        charger = db.get(Charger, r.charger_id)
        accessible(db, u, charger.contract_id, target=charger.id, report_id=rid, working=True)
        charger = corrections.lock_charger(db, r.charger_id)
        r = db.scalar(
            select(Report)
            .where(Report.id == rid)
            .with_for_update()
            .execution_options(populate_existing=True)
        ) or db.get(DeletedReport, rid)
        if not r:
            raise HTTPException(404, "Report inexistente")
        if u.role != "admin" and (r.owner_id != u.id or r.status != "draft"):
            raise HTTPException(
                403, "Só pode apagar os seus rascunhos; reports fechados exigem administrador"
            )
        if isinstance(r, DeletedReport):
            # A correction also retires the old UUID. An offline administrator
            # must see its live successor before confirming a permanent deletion.
            _, detail = corrections.replaced_detail(db, rid)
            if isinstance(detail, dict):
                raise HTTPException(410, detail)
            return {"id": rid, "deleted": True}
        if u.role != "admin":
            work_orders.require_editable_visit(db, rid)
        correction = corrections.gate(db, u, rid)
        if correction_only and (not correction or correction.state != "editing"):
            raise HTTPException(409, "A correção já foi concluída; o report final foi conservado")
        if db.scalar(select(ReportCorrection.id).where(ReportCorrection.source_id == rid,
                ReportCorrection.state == "editing").limit(1)):
            raise HTTPException(409, "Existe uma correção em curso; cancele-a antes de apagar o original")
        if correction and correction.state == "editing":
            correction.state = "cancelled"
        if r.revision != base_revision:
            raise HTTPException(
                409, "Report alterado noutro dispositivo; sincronize ou atualize antes de apagar"
            )
        if r.status == "draft":
            # Uploads do not advance the answers revision. Compare the immutable
            # attachment identities under the report lock used by photo uploads.
            evidence = sorted(db.execute(select(Photo.id, Photo.digest).where(Photo.report_id == rid)))
            if evidence or evidence_digest is not None:
                manifest = "".join(f"{pid} {digest}\n" for pid, digest in evidence)
                if hashlib.sha256(manifest.encode("utf-8")).hexdigest() != evidence_digest:
                    raise HTTPException(409, "As evidências do report mudaram; atualize antes de apagar.")
        claimed = db.execute(update(Report).where(Report.id == rid, Report.revision == base_revision,
            Report.owner_id == r.owner_id, Report.status == r.status).values(revision=base_revision+1)
            .execution_options(synchronize_session=False))
        if claimed.rowcount != 1:
            raise HTTPException(409, "Report alterado durante a remoção; dados conservados")
        db.execute(delete(Photo).where(Photo.report_id == rid))
        revisions.purge_report(db, r)
        db.add(
            DeletedReport(id=r.id, charger_id=r.charger_id, owner_id=r.owner_id, status=r.status)
        )
        db.delete(r)
        audit(db, u, "report.delete", rid)
        db.commit()
        return {"id": rid, "deleted": True}

    # Lock/recheck the owner before mutating photographs. Repeated IDs are accepted only
    # when report/checkpoint/digest match, making a lost upload acknowledgement retryable.
    @app.put("/api/reports/{rid}/photos/{pid}")
    def add_photo(
        rid: str,
        pid: str,
        checkpoint: str = Form(),
        base_revision: int = Form(),
        file: UploadFile = File(),
        replaces_id: str | None = Form(default=None),
        u=Depends(user_dep),
        db=Depends(db_dep),
    ):
        uuid_check(pid)
        if replaces_id is not None:
            uuid_check(replaces_id)
            if replaces_id == pid:
                raise HTTPException(422, "A fotografia editada precisa de um novo ID")
        data = file_bytes(file, limit=60 * 1024 * 1024)
        # Images are fully decoded; video containers and packets are checked.
        # Reject unsupported evidence before committing an immutable attachment.
        try:
            mime = inspect_evidence(data)
        except InvalidImage as error:
            raise HTTPException(422, str(error))
        incomplete_image = (
            (mime == "image/png" and not complete_png_end(data))
            or (mime == "image/jpeg" and not complete_jpeg_end(data))
        )
        sha = hashlib.sha256(data).hexdigest()
        # Inspect bytes before taking the writer reservation. Recheck the grant,
        # revision and draft state under the same lock as closure and planning.
        lock_catalogue(db)
        r = report_access(db, u, rid, write=True)
        # Row lock serializes photos with closure on PostgreSQL.
        # Re-read under the lock: deletion may win after report_access().
        # Refreshing the stale object would raise an internal SQLAlchemy error.
        r = db.scalar(
            select(Report).where(Report.id == rid).with_for_update()
            .execution_options(populate_existing=True)
        )
        if r is None:
            raise HTTPException(410, "Report apagado durante a operação")
        if r.owner_id != u.id:
            raise HTTPException(
                403, "A propriedade do rascunho mudou; cópia local deve ser conservada"
            )
        # GET can expose the upgraded editable form before the next answers PUT.
        # Accept those checkpoints for independent media uploads too, under the
        # same write lock/transaction. Invalid uploads roll the migration back.
        if r.status == "draft" and r.revision == base_revision:
            draft_media.upgrade_before_put(db, r, template_for_snapshot(r.snapshot))
        if checkpoint not in {i["id"] for s in r.template["sections"] for i in s["items"]}:
            raise HTTPException(422, "Checkpoint inválido")
        # Compare identity columns only; do not load the stored image for a retry.
        existing = db.execute(
            select(Photo.report_id, Photo.checkpoint, Photo.digest, Photo.replacement_receipt)
            .where(Photo.id == pid)
        ).first()
        receipt = {"replaces_id": replaces_id, "base_revision": base_revision}
        if existing:
            if (
                existing.report_id != rid
                or existing.checkpoint != checkpoint
                or existing.digest != sha
            ):
                raise HTTPException(409, "ID de fotografia já utilizado")
            if replaces_id is not None:
                # A replacement advances the base once. A later revision may
                # include edits the retrying device has never received.
                if r.revision != base_revision + 1:
                    raise HTTPException(409, "O report mudou após a substituição da fotografia")
                # A separate upload and deletion can leave identical evidence.
                # Require the old ID and base that actually produced this photo.
                if existing.replacement_receipt != receipt:
                    raise HTTPException(409, "A substituição não corresponde à fotografia enviada")
                if db.scalar(select(Photo.id).where(Photo.id == replaces_id)) is not None:
                    raise HTTPException(409, "A substituição da fotografia ainda não foi confirmada")
                return {"id": pid, "digest": sha, "replaced_id": replaces_id, "revision": r.revision}
            db.commit()  # Also retain any migration needed for this exact retry.
            return {"id": pid, "digest": sha}
        # Preserve retries of older accepted files, but never let a truncated
        # image claim a new ID and prevent a subsequent complete upload.
        if incomplete_image:
            raise HTTPException(422, "Imagem inválida")
        draft_media.consume(r, pid, checkpoint, replaces_id, len(data))
        if r.status == "closed":
            raise HTTPException(409, "Report fechado")
        if r.revision != base_revision:
            raise HTTPException(409, "Revisão alterada antes do envio da fotografia")
        count, total = draft_media.usage(db, rid)
        photo = Photo(
            id=pid,
            report_id=rid,
            checkpoint=checkpoint,
            filename=Path(file.filename or "foto").name[:250],
            mime=mime,
            digest=sha,
            data=data,
        )
        if replaces_id is not None:
            original = db.execute(
                select(Photo.checkpoint, Photo.created, Photo.byte_size().label("size")).where(
                    Photo.id == replaces_id, Photo.report_id == rid
                )
            ).first()
            if original is None or original.checkpoint != checkpoint:
                raise HTTPException(409, "A fotografia original já não está disponível neste item")
            if any(
                signature.get("photo_id") == replaces_id
                for field in ("signatures", "legacy_signatures")
                for signature in r.payload.get(field, {}).values()
            ):
                raise HTTPException(409, "A imagem da assinatura deve ser conservada")
            # A crop or rotation replaces the attachment in place. Keep its
            # position in the report and exports even though the bytes get a new ID.
            photo.created = original.created
            photo.replacement_receipt = receipt
            count -= 1
            total -= original.size
        if count >= draft_media.MAX_FILES or total + len(data) > draft_media.MAX_REPORT_BYTES:
            raise HTTPException(413, "Máximo 200 evidências e 400 MiB por report")
        draft_media.check_capacity(r.template, count + 1, total + len(data))
        db.add(photo)
        audit(db, u, "photo.add", pid)
        ack = {"id": pid, "digest": sha}
        if replaces_id is not None:
            # Readers and a new owner see either the original or the edited
            # photograph. The evidence change advances the report revision once.
            db.execute(delete(Photo).where(Photo.id == replaces_id, Photo.report_id == rid))
            r.revision += 1
            r.updated = now()
            audit(db, u, "photo.delete", replaces_id)
            ack.update(replaced_id=replaces_id, revision=r.revision)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "ID de fotografia já utilizado") from None
        return ack

    # A current-base no-op is idempotent; a real removal advances revision once.
    @app.delete("/api/reports/{rid}/photos/{pid}")
    def delete_photo(
        rid: str, pid: str, base_revision: int, u=Depends(user_dep), db=Depends(db_dep)
    ):
        uuid_check(pid)
        lock_catalogue(db)
        r = report_access(db, u, rid, write=True)
        # Re-read under the lock: deletion may win after report_access().
        # Refreshing the stale object would raise an internal SQLAlchemy error.
        r = db.scalar(
            select(Report).where(Report.id == rid).with_for_update()
            .execution_options(populate_existing=True)
        )
        if r is None:
            raise HTTPException(410, "Report apagado durante a operação")
        if r.owner_id != u.id:
            raise HTTPException(
                403, "A propriedade do rascunho mudou; cópia local deve ser conservada"
            )
        if r.status != "draft":
            raise HTTPException(409, "Só é possível remover fotografias de reports em rascunho")
        # Removing an attachment (including an inherited correction copy) needs
        # only its identity and owning report. Keep its binary in the database.
        p = db.get(Photo, pid, options=[load_only(Photo.report_id, Photo.checkpoint)])
        if p and p.report_id != rid:
            raise HTTPException(404, "Fotografia inexistente neste report")
        if r.revision != base_revision:
            raise HTTPException(
                409, "Report alterado noutro dispositivo; atualize antes de remover"
            )
        # Even a no-op must respect the revision check. An absent photo cannot
        # acknowledge newer report answers the client has never received.
        if not p:
            return {"id": pid, "deleted": True, "revision": base_revision}
        # GET projects all pre-v6 correction evidence into ANT before the
        # first write. A pending delete can still carry its old photo ID.
        editing_legacy = False
        if r.template.get("version", 0) < 6:
            correction = db.get(ReportCorrection, rid)
            editing_legacy = correction is not None and correction.state == "editing"
        # A GET can already expose retired rows before the first v11 write.
        projected = corrected_draft_template(
            r.template, r.status, commissioning=is_commissioning(r.snapshot)
        )
        if editing_legacy or p.checkpoint in historical_keys(projected):
            raise HTTPException(409, "As evidências históricas são apenas de leitura")
        # A direct removal from a correction draft can still have a current or
        # historical signature pointing at the cloned PNG. Unlink it in the
        # same revision as the attachment so readers get a consistent draft.
        changes = {"revision": base_revision + 1, "updated": now()}
        signature_changes = {}
        for field in ("signatures", "legacy_signatures"):
            signatures = r.payload.get(field)
            if isinstance(signatures, dict):
                kept = {key: entry for key, entry in signatures.items()
                        if not (isinstance(entry, dict) and entry.get("photo_id") == pid)}
                if len(kept) != len(signatures):
                    signature_changes[field] = kept
        if signature_changes:
            changes["payload"] = {**r.payload, **signature_changes}
        changed = db.execute(
            update(Report)
            .where(
                Report.id == rid,
                Report.owner_id == u.id,
                Report.revision == base_revision,
                Report.status == "draft",
            )
            .values(**changes)
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            raise HTTPException(409, "Conflito de revisão ao remover fotografia")
        db.delete(p)
        audit(db, u, "photo.delete", pid)
        db.commit()
        return {"id": pid, "deleted": True, "revision": base_revision + 1}

    # Return original bytes only after contract access and report/photo association checks.
    @app.get("/api/reports/{rid}/photos/{pid}")
    def get_photo(rid: str, pid: str, request: Request, _slot=Depends(download_admission), u=Depends(user_dep), db=Depends(db_dep)):
        from .downloads import byte_range
        try:
            report = report_access(db, u, rid)
            p = db.execute(select(Photo.mime, Photo.digest, Photo.byte_size().label("size"))
                .where(Photo.id == pid, Photo.report_id == rid)).first()
            if not p:
                raise HTTPException(404, "Fotografia inexistente")
            etag = '"' + p.digest + '"'
            span = byte_range(request.headers.get("range"), p.size, request.headers.get("if-range"), etag)
            headers = {"Accept-Ranges": "bytes", "ETag": etag, "Cache-Control": "private, no-transform"}
            if extension := EVIDENCE_EXTENSIONS.get(p.mime):
                identifier = report_identifier({"snapshot": report.snapshot})
                headers["Content-Disposition"] = content_disposition(
                    evidence_stem(identifier, pid, extension), extension, inline=True)
            start, end = 0, p.size - 1
            if span:
                start, end = span
                headers["Content-Range"] = f"bytes {start}-{end}/{p.size}"
            db.close()
            def load():
                with Factory() as source_db:
                    return revisions.read_photo(source_db, pid, rid)
            try:
                lease = evidence_cache.acquire((rid, pid, p.digest, p.size), p.size, load)
            except FileNotFoundError:
                raise HTTPException(404, "Fotografia inexistente") from None
            return EvidenceResponse(lease, start, end-start+1, p.mime, headers, 206 if span else 200)
        finally:
            # Sending bytes over a slow connection must not occupy the DB pool.
            db.close()

    class ExportFileResponse(StreamingResponse):
        """Close the spool even if sending headers fails before iteration starts."""

        def __init__(self, source, size, identifier):
            self.source = source
            super().__init__(
                file_chunks(source),
                media_type="application/zip",
                headers={"Content-Length": str(size),
                         "Content-Disposition": content_disposition(identifier, "zip")},
            )

        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                self.source.close()

    def closed_export_report(db, user, rid):
        report_access(db, user, rid)
        # Closed reports are immutable. A shared row lock on PostgreSQL prevents
        # administrative deletion until metadata and original bytes are staged.
        # PDF rendering/ZIP assembly use that detached snapshot, without row locks.
        report = db.scalar(
            select(Report)
            .where(Report.id == rid)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if not report:
            raise HTTPException(404, "Report inexistente")
        if report.status != "closed":
            raise HTTPException(409, "Conclua o report antes de exportar PDF ou ZIP.")
        return report

    # Use the current report for permission and series lookup on every call.
    # Superseded UUIDs keep their existing 410 response and cannot grant access.
    @app.get("/api/reports/{rid}/revisions")
    def list_revisions(rid: str, u=Depends(admin), db=Depends(db_dep)):
        report = closed_export_report(db, u, rid)
        head = revisions.latest(db, rid)
        if not head:
            return [dict(number=1, created=report.updated, kind="baseline", report_id=rid,
                         revision=report.revision, form_version=report.template.get("version", 0))]
        rows = db.scalars(select(ReportRevision).where(ReportRevision.series_id == head.series_id)
                          .order_by(ReportRevision.number.desc()))
        return [revisions.summary(row) for row in rows]

    @app.post("/api/reports/{rid}/revisions/{number}/restore")
    def restore_revision(rid: str, number: int, body: AdminReportRevision,
                         u=Depends(admin), db=Depends(db_dep)):
        corrections.desktop_admin(db, u)
        report = lock_closed_report(db, u, rid)
        head = revisions.latest(db, rid)
        if report.revision != body.base_revision:
            # Only acknowledge a lost response while that very restore is
            # still current. A different target or later write is a conflict.
            if (head and head.kind == "restore" and head.actor_id == u.id
                    and head.restored_from == number
                    and report.revision == head.sync_revision == body.base_revision + 1):
                return report_json(db, report)
            raise HTTPException(409, "O report mudou. Atualize antes de restaurar.")
        # A working copy blocks a new write, but does not change the
        # locked revision or prevent recovery of a lost response above.
        require_no_open_correction(db, rid)
        revisions.restore(db, report, head, number)
        result = report_json(db, report)
        restored = revisions.record(db, report, result, u.id, "restore", head, restored_from=number)
        audit(db, u, "report.restore", rid, {"restored_from": number, "number": restored.number,
                                            "revision": report.revision})
        db.commit()
        return result

    def revision_document(db, report, number):
        head = revisions.latest(db, report.id)
        if not head and number == 1:
            return report_json(db, report), None
        row = db.get(ReportRevision, (head.series_id, number)) if head else None
        if not row:
            raise HTTPException(404, "Revisão inexistente")
        return row.document, row.series_id

    @app.get("/api/reports/{rid}/revisions/{before}/compare/{after}")
    def compare_revisions(rid: str, before: int, after: int, u=Depends(admin), db=Depends(db_dep)):
        corrections.desktop_admin(db, u)
        if before == after or min(before, after) < 1 or max(before, after) > 2147483647:
            raise HTTPException(422, "Selecione duas revisões diferentes.")
        report = closed_export_report(db, u, rid)
        left, _ = revision_document(db, report, before)
        right, _ = revision_document(db, report, after)
        return dict(before=before, after=after, revision=report.revision,
                    changes=compare_documents(left, right))

    @app.get("/api/reports/{rid}/revisions/{number}")
    def get_revision(rid: str, number: int, u=Depends(admin), db=Depends(db_dep)):
        report = closed_export_report(db, u, rid)
        document, _ = revision_document(db, report, number)
        return document

    # Stage originals one BLOB at a time, then retain only metadata/private paths
    # while rendering. Never keep every photograph of the report in memory.
    class ExportPhoto:
        def __init__(self, db, row, cache=None, series_id=None):
            self._key = revisions.media_key(series_id, row.digest) if series_id else None
            self._db = db
            self.id = row.id
            self.checkpoint = row.checkpoint
            self.filename = row.filename
            self.mime = row.mime
            self._cached_path = Path(cache) / hashlib.sha256(self.id.encode()).hexdigest() if cache else None

        @property
        def source_path(self):
            if self._cached_path is not None and not self._cached_path.exists():
                if self._db is None:
                    # Never reopen a closed Session after releasing the snapshot
                    # locks: the original may already have been replaced/deleted.
                    raise MissingEvidence("Evidência temporária em falta durante a exportação; tente novamente")
                if self._key:
                    data = self._db.scalar(select(ReportMedia.data).where(ReportMedia.id == self._key))
                else:
                    data = revisions.read_photo(self._db, self.id)
                if data is None:
                    raise MissingEvidence("Fotografia em falta durante a exportação; tente novamente")
                self._cached_path.write_bytes(data)
            return self._cached_path

        @property
        def data(self):
            if self._cached_path is not None:
                return self.source_path.read_bytes()
            return revisions.read_photo(self._db, self.id)

        def detach(self, *, stage_original):
            # A PDF lists videos by metadata. Only stage their bytes for ZIP.
            # Materialize required originals while the source is still locked.
            if stage_original:
                self.source_path
            self._db = None

    def export_photos(db, rid, cache=None):
        return [
            ExportPhoto(db, row, cache)
            for row in db.execute(
                select(Photo.id, Photo.checkpoint, Photo.filename, Photo.mime)
                .where(Photo.report_id == rid)
                .order_by(Photo.created, Photo.id)
            )
        ]

    def export_snapshot(db, user, rid, cache, *, include_video_bytes, number=None):
        """Freeze one consistent export, then release DB locks before rendering."""
        try:
            report = closed_export_report(db, user, rid)
            if number is None:
                document, series_id = report_json(db, report), None
                # Only a current export follows the catalogue. Explicit revision
                # downloads below keep their archived identification and filenames.
                identity = report_export_identity(db, document)
                if identity["contract"] is not None:
                    original = document["snapshot"].get("contract") or {}
                    identity["contract"] = {**original, **identity["contract"]}
                document["snapshot"] = {**document["snapshot"], **identity}
                document["identifier"] = report_identifier(document)
            else:
                document, series_id = revision_document(db, report, number)
            if series_id:
                from types import SimpleNamespace
                photos = [ExportPhoto(db, SimpleNamespace(**row), cache, series_id)
                          for row in document["photos"]]
            else:
                photos = export_photos(db, rid, cache)
            for photo in photos:
                photo.detach(stage_original=include_video_bytes or not photo.mime.startswith("video/"))
            return document, photos
        finally:
            # Corrections, branding changes and account operations must not wait
            # for the renderer, ZIP assembly or a slow device receiving bytes.
            db.close()

    @app.get("/api/reports/{rid}/pdf")
    def pdf(rid: str, _slot=Depends(export_admission), u=Depends(user_dep), db=Depends(db_dep)):
        return render_pdf(rid, u, db)

    @app.get("/api/reports/{rid}/revisions/{number}/pdf")
    def revision_pdf(rid: str, number: int, _slot=Depends(export_admission), u=Depends(admin), db=Depends(db_dep)):
        return render_pdf(rid, u, db, number)

    def render_pdf(rid, u, db, number=None):
        from .pdf_report import build_pdf

        try:
            with TemporaryDirectory(prefix="lem-pdf-") as cache:
                doc, photos = export_snapshot(db, u, rid, cache, include_video_bytes=False, number=number)
                document = build_pdf(doc, photos)
        except MissingEvidence as error:
            raise HTTPException(409, str(error))
        finally:
            db.close()
        return Response(
            document,
            media_type="application/pdf",
            headers={"Content-Disposition": content_disposition(doc["identifier"], "pdf")},
        )

    # ZIP contains PDF, report JSON and original image bytes arranged by checkpoint.
    @app.get("/api/reports/{rid}/bundle")
    def bundle(rid: str, _slot=Depends(export_admission), u=Depends(user_dep), db=Depends(db_dep)):
        return render_bundle(rid, u, db)

    @app.get("/api/reports/{rid}/revisions/{number}/bundle")
    def revision_bundle(rid: str, number: int, _slot=Depends(export_admission), u=Depends(admin), db=Depends(db_dep)):
        return render_bundle(rid, u, db, number)

    def render_bundle(rid, u, db, number=None):
        from .pdf_report import build_pdf

        spool = SpooledTemporaryFile(max_size=16 * 1024 * 1024)
        try:
            # Fetch each original from the DB once; the PDF worker and ZIP reuse
            # the detached snapshot even if a correction replaces the source.
            with TemporaryDirectory(prefix="lem-bundle-") as cache:
                doc, photos = export_snapshot(db, u, rid, cache, include_video_bytes=True, number=number)
                size = write_bundle(spool, doc, photos, build_pdf(doc, photos))
        except MissingEvidence as error:
            spool.close()
            raise HTTPException(409, str(error))
        except BaseException:
            spool.close()
            raise
        finally:
            # The remaining response reads only the generated file. A slow client
            # must not retain a database connection or the report's shared lock.
            db.close()
        return ExportFileResponse(spool, size, doc["identifier"])

    interventions.register(app, db_dep, user_dep, admin, audit, visible_stations, file_bytes, change_draft_owner)
    work_orders.register(app, db_dep, user_dep, admin, audit)
    if mode == "entra":
        from .entra_api import register
        federation_keys = register(app, scope, db_dep, admin, audit, pdf, export_admission)

    account_identity.activate(Factory, scope)
    if bootstrap and mode == 'legacy':
        with Factory() as db:
            if not db.scalar(select(User).limit(1)):
                password = os.getenv("ADMIN_PASSWORD", "")
                if not password:
                    raise RuntimeError(
                        "Defina ADMIN_PASSWORD (mínimo 12 caracteres) para criar o administrador"
                    )
                db.add(
                    User(
                        id=uid(),
                        email=os.getenv("ADMIN_EMAIL", "admin@lem.pt").lower(),
                        name=(os.getenv("ADMIN_NAME", "Administrador").strip() or "Administrador"),
                        password=hash_password(password),
                        role="admin",
                    )
                )
                db.commit()
    return app
