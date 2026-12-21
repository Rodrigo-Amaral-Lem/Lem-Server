# SPDX-License-Identifier: GPL-3.0-only
"""Retired v10 evidence on editable drafts, under the report's write lock."""

from fastapi import HTTPException
from sqlalchemy import func, select

from .checklist import FROZEN_TEMPLATES, RETIRED_IN_V11, historical_keys, is_commissioning
from .maintenance_migration import persist_upgrade
from .models import Photo

MAX_FILES = 200
MAX_REPORT_BYTES = 400 * 1024 * 1024
_IMPORT = "_v10_import"


def _retiring_keys(report):
    if report.template.get("version") not in FROZEN_TEMPLATES or is_commissioning(report.snapshot):
        return set()
    return {item["id"] for section in report.template["sections"] if section["id"] != "ANT"
            for item in section["items"] if item["id"] in RETIRED_IN_V11}


def upgrade_before_put(db, report, current_template, *, correction=False):
    """A photo or a retry of an open correction can project v11 without saving answers."""
    keys = _retiring_keys(report)
    persist_upgrade(db, report, current_template, correction=correction)
    if keys and report.template.get("version") == 11:
        # This is server state, never copied from a client's representation. Only
        # the same base can finish the first import of formerly editable rows.
        marker = {"revision": report.revision, "keys": sorted(keys)}
        report.template = {**report.template, _IMPORT: marker}


def public_template(template):
    if _IMPORT not in template:
        return template
    return {key: value for key, value in template.items() if key != _IMPORT}


def take_import_keys(report):
    """Consume the window on the first successful report write. Failures roll back."""
    marker = report.template.get(_IMPORT)
    if marker:
        report.template = public_template(report.template)
        if marker["revision"] == report.revision:
            return set(marker["keys"]) & historical_keys(report.template) & RETIRED_IN_V11
    return _retiring_keys(report)


def usage(db, report_id):
    return db.execute(
        select(func.count(Photo.id), func.coalesce(func.sum(Photo.byte_size()), 0))
        .where(Photo.report_id == report_id)
    ).one()


def check_capacity(template, count, total_bytes):
    """Include the slots and known file lengths still promised to this draft."""
    pending = template.get("pending_v10_media", {})
    sizes = template.get("pending_v10_media_sizes", {})
    # Older clients omit lengths. Every upload still needs a non-empty file
    # and goes through the full size check when the actual bytes arrive.
    reserved_bytes = sum(sizes.get(pid, 1) for pid in pending)
    if count + len(pending) > MAX_FILES or total_bytes + reserved_bytes > MAX_REPORT_BYTES:
        raise HTTPException(409, "Não há espaço para conservar todas as evidências anteriores "
                                 "(máximo 200 e 400 MiB). A cópia local foi conservada.")


def register(db, report, manifest, lengths, importing, archived):
    """Acknowledge only stored, previously reserved or newly importable evidence."""
    missing = {str(pid): key for pid, key in (manifest or {}).items()}
    sizes = {str(pid): size for pid, size in (lengths or {}).items()}
    if not sizes.keys() <= missing.keys():
        raise HTTPException(422, "Tamanho sem identificação da evidência anterior")
    if not missing:
        return
    if not set(missing.values()) <= RETIRED_IN_V11 & archived:
        raise HTTPException(422, "Checkpoint histórico inválido")

    # An upload acknowledgement can be lost. Files already stored count only
    # once, but another report's ID cannot be reserved even at the same key.
    stored = select(Photo.id, Photo.report_id, Photo.checkpoint, Photo.byte_size()).where(Photo.id.in_(missing))
    for pid, owner, key, size in db.execute(stored):
        if owner != report.id or missing[pid] != key or sizes.get(pid, size) != size:
            raise HTTPException(409, "ID de fotografia já utilizado")
        missing.pop(pid)
    if not missing:
        return

    pending = dict(report.template.get("pending_v10_media", {}))
    reserved = dict(report.template.get("pending_v10_media_sizes", {}))
    for pid, key in missing.items():
        if pending.get(pid) != key and key not in importing:
            raise HTTPException(409, "O histórico mudou. A evidência anterior não foi registada. "
                                     "A cópia local foi conservada.")
        if pid in sizes:
            if pid in reserved and reserved[pid] != sizes[pid]:
                raise HTTPException(409, "O tamanho da evidência anterior mudou")
            reserved[pid] = sizes[pid]
        pending[pid] = key

    template = {**report.template, "pending_v10_media": pending}
    if reserved:
        template["pending_v10_media_sizes"] = reserved
    check_capacity(template, *usage(db, report.id))
    report.template = template


def consume(report, pid, checkpoint, replaces_id, size_bytes):
    """Release one reservation atomically with the upload, before counting its bytes."""
    pending = dict(report.template.get("pending_v10_media", {}))
    if checkpoint not in historical_keys(report.template):
        if pid in pending:
            raise HTTPException(409, "ID reservado para uma evidência anterior")
        return
    if pending.get(pid) != checkpoint or replaces_id is not None:
        raise HTTPException(409, "As evidências históricas são apenas de leitura")
    sizes = dict(report.template.get("pending_v10_media_sizes", {}))
    if sizes.pop(pid, size_bytes) != size_bytes:
        raise HTTPException(409, "O tamanho da evidência anterior mudou")
    pending.pop(pid)
    template = dict(report.template)
    for field, values in (("pending_v10_media", pending), ("pending_v10_media_sizes", sizes)):
        if values:
            template[field] = values
        else:
            template.pop(field, None)
    report.template = template
