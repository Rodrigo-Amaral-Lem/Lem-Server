# SPDX-License-Identifier: GPL-3.0-only
"""Closed report snapshots and family-scoped immutable evidence.

The caller holds the same charger and report locks used for correction or closure.
Never commit here. A failed operation must roll back snapshots and byte moves too.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib

from fastapi import HTTPException
from sqlalchemy import delete, literal, select, update
from sqlalchemy.exc import IntegrityError

from .models import Photo, Report, ReportMedia, ReportRevision, now


def latest(db, report_id):
    return db.scalar(select(ReportRevision).where(ReportRevision.report_id == report_id)
                     .order_by(ReportRevision.number.desc()).limit(1))


def media_key(series_id, digest):
    return hashlib.sha256(f"{series_id}/{digest}".encode("utf-8")).hexdigest()


def read_photo(db, photo_id, report_id=None):
    """Read an inline draft or a shared original in one round trip."""
    query = (select(Photo.inline_data.label("inline_data"), ReportMedia.data.label("original"))
             .outerjoin(ReportMedia, Photo.media_id == ReportMedia.id).where(Photo.id == photo_id))
    if report_id is not None:
        query = query.where(Photo.report_id == report_id)
    row = db.execute(query).one_or_none()
    if row is None:
        return None
    return row.original if row.original is not None else row.inline_data


def share_originals(db, report, series_id):
    """Move inline originals within the database, without buffering a report in Python."""
    photos = db.execute(select(Photo.id, Photo.digest, Photo.media_id)
                        .where(Photo.report_id == report.id)).all()
    for pid, digest, shared in photos:
        key = media_key(series_id, digest)
        if shared:
            if shared != key or db.get(ReportMedia, shared) is None:
                raise HTTPException(409, "Referência de evidência inválida. Original conservado.")
            continue
        if db.get(ReportMedia, key) is None:
            db.execute(ReportMedia.__table__.insert().from_select(
                ["id", "series_id", "charger_id", "data"],
                select(literal(key), literal(series_id), literal(report.charger_id), Photo.inline_data)
                .where(Photo.id == pid)))
        else:
            # Even a corrupted historical digest must never alias different bytes.
            same = db.scalar(select(ReportMedia.id).join(Photo, Photo.inline_data == ReportMedia.data)
                             .where(ReportMedia.id == key, Photo.id == pid))
            if not same:
                raise HTTPException(409, "O conteúdo da evidência diverge. Original conservado.")
        db.execute(update(Photo).where(Photo.id == pid).values(inline_data=b"", media_id=key)
                   .execution_options(synchronize_session=False))


def record(db, report, document, actor_id, kind, prior=None, *, restored_from=None):
    """Freeze the report as served at acceptance, excluding live station and sync hints."""
    if report.status != "closed":
        raise ValueError("A revision requires a closed report")
    series_id = prior.series_id if prior else report.id
    share_originals(db, report, series_id)
    frozen = deepcopy(document)
    frozen.pop("station_update", None)
    frozen.update(snapshot=deepcopy(report.snapshot), payload=deepcopy(report.payload),
                  template=deepcopy(report.template))
    revision = ReportRevision(
        series_id=series_id, number=prior.number + 1 if prior else 1,
        report_id=report.id, charger_id=report.charger_id, sync_revision=report.revision,
        kind=kind, restored_from=restored_from, created=report.updated if kind == "baseline" else now(),
        actor_id=actor_id, form_version=report.template.get("version", 0), document=frozen)
    db.add(revision)
    db.flush()
    return revision


def baseline(db, report, serialize):
    """Old installations have no snapshots until their first accepted change."""
    return latest(db, report.id) or record(db, report, serialize(db, report), None, "baseline")


def summary(row):
    result = dict(number=row.number, created=row.created, kind=row.kind,
                  form_version=row.form_version, report_id=row.report_id, revision=row.sync_revision)
    if row.restored_from is not None:
        result["restored_from"] = row.restored_from
    return result


def restore(db, report, head, number):
    """Restore a frozen closed document under the current report lock.

    The caller appends the new revision in this same transaction. Keep the
    live UUID, owner and work order. Never replay a station catalogue edit.
    """
    if not head or number == head.number:
        raise HTTPException(409, "Selecione uma revisão anterior.")
    if number < 1 or number > head.number:
        raise HTTPException(404, "Revisão inexistente")
    source = db.get(ReportRevision, (head.series_id, number))
    if not source or source.charger_id != report.charger_id:
        raise HTTPException(404, "Revisão inexistente")
    saved = source.document
    # A closed version can use an older checklist. Only an editable correction
    # upgrades it. In particular, keep the exact saved signature references.
    updated = db.execute(update(Report).where(
        Report.id == report.id, Report.status == "closed", Report.revision == report.revision
    ).values(template=saved["template"], snapshot=saved["snapshot"], payload=saved["payload"],
             started=saved["started"], finished=saved["finished"], revision=report.revision + 1,
             updated=now()).execution_options(synchronize_session=False))
    if updated.rowcount != 1:
        raise HTTPException(409, "O report mudou. Atualize antes de restaurar.")

    # Only replace the live attachment metadata. The frozen documents and
    # originals remain independent of Photo rows, even for discarded edits.
    # Preserve the order in the snapshot when rebuilding the live index.
    created = datetime.now(timezone.utc)
    attachments = []
    for index, photo in enumerate(saved["photos"]):
        key = media_key(head.series_id, photo["digest"])
        attachments.append(dict(
            id=photo["id"], report_id=report.id, checkpoint=photo["checkpoint"],
            filename=photo["filename"], mime=photo["mime"], digest=photo["digest"],
            media_id=key, data=b"", created=(created + timedelta(microseconds=index)).isoformat()))
    db.execute(delete(Photo).where(Photo.report_id == report.id))
    if attachments:
        try:
            db.execute(Photo.__table__.insert(), attachments)
        except IntegrityError as error:
            # Missing original or reused attachment UUID. Roll back the entire
            # operation instead of returning a partial report or stealing a file.
            raise HTTPException(409, "Não foi possível recuperar todas as evidências. Report conservado.") from error
    db.refresh(report)


def purge_report(db, report):
    """An explicit permanent deletion is distinct from replacing a closed report."""
    if report.status != "closed":
        return
    head = latest(db, report.id)
    series_id = head.series_id if head else report.id
    # Another administrator may still have a stale working copy. A deletion
    # must not break its attachments, even if the original UUID has changed.
    keys = select(ReportMedia.id).where(ReportMedia.series_id == series_id)
    if db.scalar(select(Photo.id).where(Photo.media_id.in_(keys)).limit(1)):
        raise HTTPException(409, "Cancele primeiro as cópias de correção desta série.")
    db.execute(delete(ReportRevision).where(ReportRevision.series_id == series_id))
    db.execute(delete(ReportMedia).where(ReportMedia.series_id == series_id))


def purge_chargers(db, chargers):
    """Called after attachment rows and before their owning chargers are removed."""
    for model in (ReportRevision, ReportMedia):
        db.execute(delete(model).where(model.charger_id.in_(chargers))
                   .execution_options(synchronize_session=False))
