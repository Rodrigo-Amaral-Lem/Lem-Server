# SPDX-License-Identifier: GPL-3.0-only
"""Permanent question keys, archive protection and report-family snapshots."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from hashlib import sha256
from uuid import uuid4
from zipfile import ZipFile
import json
import sqlite3

from PIL import Image
from pypdf import PdfReader
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError

from app.checklist import TEMPLATE, correction_layout, for_charger
from app.models import Audit, Photo, ReportMedia, ReportRevision, database
from test_admin_cli import command
from test_export_resources import make_report
from test_report_corrections import start, body, correction_case
from test_report_delete import technician, evidence_digest
from test_workflow import setup, add_signature


def upload_image(client, headers, path, key, color="blue", revision=1):
    image = BytesIO()
    Image.new("RGB", (43, 61), color).save(image, "PNG")
    pid = str(uuid4())
    result = client.put(path + "/photos/" + pid, headers=headers,
                        data={"checkpoint": key, "base_revision": str(revision)},
                        files={"file": ("Inspeção.png", image.getvalue(), "image/png")})
    assert result.status_code == 200, result.text
    return pid, image.getvalue()


def series_counts(app):
    with app.state.factory() as db:
        return tuple(db.scalar(select(func.count()).select_from(model))
                     for model in (ReportRevision, ReportMedia))


def test_retire_keep_media_reuse_code_repeat_and_export(setup, monkeypatch, tmp_path):
    c, h, contract, app = setup
    h = {**h, "X-Lem-Client-Platform": "windows"}
    rid = make_report(c, h, contract)
    original_path = "/api/reports/" + rid
    pid, binary = upload_image(c, h, original_path, "SEG.01")
    report = c.get(original_path, headers=h).json()
    payload = report["payload"]
    note = "Ângela — inspeção João / Field"
    payload["answers"]["SEG.01"] = {"value": "OK", "notes": note}
    payload["answers"].pop("SEG.07", None)
    add_signature(c, h, rid, payload)
    result = c.put(original_path, headers=h, json={
        "base_revision": 1, "status": "closed", "checklist_version": TEMPLATE["version"],
        "charger_id": report["charger_id"], "payload": payload})
    assert result.status_code == 200, result.text
    original = result.json()
    assert series_counts(app) == (1, 2)
    revised = deepcopy(TEMPLATE["sections"])
    rows = revised[0]["items"]
    removed = rows.pop(0)
    assert rows.pop()["id"] == "SEG.07"
    rows.insert(0, dict(id="q_fresh", display_code="SEG.01", kind="status", photo_required=True,
                        label="Verificação nova / New inspection"))
    monkeypatch.setitem(TEMPLATE, "sections", revised)
    working = start((c, h, contract, app, original))
    path = "/api/reports/" + working["id"]
    archive = working["template"]["sections"][-1]
    assert archive["id"] == "ANT"
    item, blank = archive["items"]
    assert item["id"] == "SEG.01" and item["label"] == removed["label"]
    assert item["original_code"] == "SEG.01" and item["archive_version"] == TEMPLATE["version"]
    assert item["display_code"] == "ANT.001" and blank["id"] == "SEG.07"
    assert "SEG.07" not in working["payload"]["answers"]
    assert "q_fresh" not in working["payload"]["answers"]
    clone = working["correction"]["photo_map"][pid]
    assert c.get(path + "/photos/" + clone, headers=h).content == binary
    assert series_counts(app) == (1, 2)
    with app.state.factory() as db:
        # Original, editing copy and revision all reference the same bytes.
        assert db.get(Photo, pid).media_id == db.get(Photo, clone).media_id
        assert db.get(Photo, pid).inline_data == db.get(Photo, clone).inline_data == b""

    request = body(working)
    request["payload"]["answers"]["q_fresh"] = {"value": "OK", "notes": ""}
    failure = c.post(path + "/correction/commit", headers=h, json=request)
    assert failure.status_code == 422 and failure.json()["detail"]["items"] == ["SEG.01: falta fotografia"]
    for field in ("value", "notes"):
        altered = deepcopy(request)
        altered["payload"]["answers"]["SEG.01"][field] = "NOK"
        assert c.put(path, headers=h, json={**altered, "status": "draft"}).status_code == 422
    altered = deepcopy(request)
    del altered["payload"]["answers"]["SEG.01"]
    assert c.post(path + "/correction/commit", headers=h, json=altered).status_code == 422
    assert c.delete(path + "/photos/" + clone, headers=h, params={"base_revision": 1}).status_code == 409
    for extra in ({}, {"replaces_id": clone}):
        assert c.put(path + "/photos/" + str(uuid4()), headers=h, files={"file": ("imagem.png", binary)},
                     data={"checkpoint": "SEG.01", "base_revision": 1, **extra}).status_code == 409
    assert c.get(original_path, headers=h).json() == original
    assert series_counts(app) == (1, 2)
    request["payload"]["answers"]["q_fresh"]["value"] = "NA"
    accepted = c.post(path + "/correction/commit", headers=h, json=request)
    assert accepted.status_code == 200, accepted.text
    assert c.post(path + "/correction/commit", headers=h, json=request).json() == accepted.json()
    assert series_counts(app) == (2, 2)
    original_snapshot = c.get(path + "/revisions/1", headers=h).json()
    assert original_snapshot["payload"] == original["payload"]
    assert original_snapshot["template"] == original["template"]
    assert original_snapshot["photos"] == original["photos"]
    assert c.get(original_path, headers=h).status_code == 410
    again = start((c, h, contract, app, accepted.json()))
    assert again["template"]["sections"][-1] == archive
    last = "/api/reports/" + again["id"]
    second = c.post(last + "/correction/commit", headers=h, json=body(again))
    assert second.status_code == 200, second.text
    assert series_counts(app) == (3, 2)
    assert c.get(last + "/revisions/1", headers=h).json() == original_snapshot
    preview = c.get(last + "/revisions/1/compare/3", headers=h)
    assert preview.status_code == 200, preview.text
    rows = preview.json()["changes"]
    assert [(row["code"], row["change"]) for row in rows if row["category"] == "question"] == [
        ("SEG.01 → ANT.001", "archived"), ("SEG.07 → ANT.002", "archived"), ("SEG.01", "added")]
    assert not any(row["category"] == "evidence" or row["before"] == note for row in rows)
    assert any(row["field"] == "Resposta" and row["after"] == "NA" and row["code"] == "SEG.01"
               for row in rows)
    reverse = c.get(last + "/revisions/3/compare/1", headers=h).json()["changes"]
    assert sum(row["change"] == "reactivated" for row in reverse) == 2
    assert any(row["change"] == "removed" and row["before"] == "Verificação nova / New inspection"
               for row in reverse)
    for n in (1, 2, 3):
        prefix = last + f"/revisions/{n}"
        exported = c.get(prefix + "/bundle", headers=h)
        assert exported.status_code == 200, exported.text
        with ZipFile(BytesIO(exported.content)) as bundle:
            doc = json.loads(bundle.read(next(k for k in bundle.namelist() if k.endswith(".json"))))
            assert doc["payload"]["answers"]["SEG.01"]["notes"] == note
            assert bundle.read(next(k for k in bundle.namelist() if "/SEG.01/" in k)) == binary
            pdf = bundle.read(doc["identifier"] + ".pdf")
            text = " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
            assert note in text
            if n > 1:
                assert "ANT - Registos anteriores" in text and f"Checklist v{TEMPLATE['version']}" in text
                assert "Evidência ANT.001" in text and "SEG.01 · Verificação nova" in text
                (tmp_path / "archived.pdf").write_bytes(pdf)
            else:
                assert "ANT - Registos anteriores" not in text

    # Restoring a closure never runs the editable correction projection.
    # An administrator can switch both ways across a question retirement.
    before_retirement = c.post(last + "/revisions/1/restore", headers=h,
                               json={"base_revision": second.json()["revision"]})
    assert before_retirement.status_code == 200, before_retirement.text
    restored = before_retirement.json()
    assert restored["template"] == original["template"]
    assert restored["payload"] == original["payload"]
    assert c.get(last + "/photos/" + pid, headers=h).content == binary
    after_retirement = c.post(last + "/revisions/2/restore", headers=h,
                              json={"base_revision": restored["revision"]})
    assert after_retirement.status_code == 200, after_retirement.text
    assert after_retirement.json()["template"] == accepted.json()["template"]
    assert after_retirement.json()["payload"] == accepted.json()["payload"]
    assert c.get(last + "/photos/" + clone, headers=h).content == binary
    assert series_counts(app) == (5, 2)
    assert c.get(last + "/revisions/1", headers=h).json() == original_snapshot


def test_history_change_dates_cancel_permissions_and_purge(correction_case):
    c, h, contract, app, original = correction_case
    path = "/api/reports/" + original["id"]
    tech = technician(c, h, contract["id"], "history@example.test")
    for suffix in ("", "/1", "/1/pdf", "/1/bundle"):
        assert c.get(path + "/revisions" + suffix, headers=tech).status_code == 403
    assert c.get(path + "/revisions/2", headers=h).status_code == 404
    before = c.get(path + "/revisions/1", headers=h).json()
    working = start(correction_case)
    assert c.delete("/api/reports/" + working["id"], headers=h, params={
        "base_revision": working["revision"], "evidence_digest": evidence_digest(working)}).status_code == 200
    assert series_counts(app) == (1, 1)
    times = dict(base_revision=original["revision"], started="2026-10-01T10:00:00Z",
                 finished="2026-10-01T11:00:00Z")
    changed = c.post(path + "/times", headers=h, json=times)
    assert changed.status_code == 200, changed.text
    assert c.post(path + "/times", headers=h, json=times).status_code == 409
    times["base_revision"] = changed.json()["revision"]
    assert c.post(path + "/times", headers=h, json=times).status_code == 200
    assert c.get(path + "/revisions/1", headers=h).json() == before
    assert c.get(path + "/revisions/2", headers=h).json()["started"] == changed.json()["started"]
    assert [row["kind"] for row in c.get(path + "/revisions", headers=h).json()] == ["times", "closed"]
    assert series_counts(app) == (2, 1)
    for statement in (update(ReportRevision).values(kind="rewrite"), update(ReportMedia).values(data=b"lost")):
        with app.state.factory() as db, pytest.raises(DBAPIError, match="Immutable report history"):
            db.execute(statement)
    assert c.get(path + "/revisions/1/pdf", headers=h).content.startswith(b"%PDF")
    assert c.delete(path, headers=h, params={"base_revision": changed.json()["revision"]}).status_code == 200
    assert series_counts(app) == (0, 0)


def test_compare_revision_permissions_and_dates(correction_case):
    c, h, contract, app, original = correction_case
    path = "/api/reports/" + original["id"]
    root = path + "/revisions/"
    url = root + "1/compare/2"
    assert c.get(url, headers=h).status_code == 404
    for pair in ("1/compare/1", "0/compare/1", "2/compare/9999999999"):
        assert c.get(root + pair, headers=h).status_code == 422
    times = dict(base_revision=original["revision"], started="2026-10-01T10:00:00Z",
                 finished="2026-10-01T11:00:00Z")
    response = c.post(path + "/times", headers=h, json=times)
    assert response.status_code == 200, response.text
    tech = technician(c, h, contract["id"], "comparison@example.test")
    assert c.get(url, headers=tech).status_code == 403
    assert c.get(url, headers={**h, "X-Lem-Client-Platform": "android"}).status_code == 403
    comparison = c.get(url, headers={**h, "X-Lem-Client-Platform": "linux"})
    assert comparison.status_code == 200, comparison.text
    preview = comparison.json()
    assert preview["before"] == 1 and preview["after"] == 2
    assert preview["revision"] == response.json()["revision"]
    assert [(row["category"], row["field"]) for row in preview["changes"]] == [
        ("report", "Início"), ("report", "Fim")]
    assert series_counts(app) == (2, 1)
    assert c.get(path, headers=h).json() == response.json()
    draft = start((c, h, contract, app, response.json()))
    assert c.get("/api/reports/" + draft["id"] + "/revisions/1/compare/2", headers=h).status_code == 409


def test_upgrade_pre_revision_database_twice(tmp_path):
    # Reproduce the old table itself so create_all cannot hide a missing ALTER.
    path = tmp_path / "old.db"
    original = b"\x00\xffold inline evidence"
    connection = sqlite3.connect(path)
    try:
        connection.execute("""
            CREATE TABLE photos (
                id TEXT PRIMARY KEY, report_id TEXT NOT NULL, checkpoint TEXT NOT NULL,
                filename TEXT NOT NULL, mime TEXT NOT NULL, digest TEXT NOT NULL,
                data BLOB NOT NULL, created TEXT NOT NULL
            )
        """)
        connection.execute("INSERT INTO photos VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
            "old-photo", "old-report", "SEG.01", "Ângela — inspeção / Field",
            "image/png", sha256(original).hexdigest(), original, "2026-01-01"))
        connection.commit()
    finally:
        connection.close()

    for _ in range(2):
        engine, factory = database("sqlite:///" + path.as_posix())
        try:
            with factory() as db:
                photo = db.get(Photo, "old-photo")
                assert photo.filename == "Ângela — inspeção / Field"
                assert photo.media_id is None and photo.data == original
                assert photo.replacement_receipt is None
                assert db.scalar(select(Photo.data)) == original
                assert db.scalar(select(ReportMedia.id)) is None
                assert db.scalar(select(ReportRevision.series_id)) is None
        finally:
            engine.dispose()


def test_old_inline_report_and_changed_attachment(correction_case):
    c, h, contract, app, original = correction_case
    path = "/api/reports/" + original["id"]
    pid = original["photos"][0]["id"]
    old = c.get(path + "/photos/" + pid, headers=h).content
    # Recreate an installed database with pre-feature inline attachments.
    with app.state.factory.begin() as db:
        db.execute(update(Photo).values(data=old))
        db.query(ReportRevision).delete()
        db.query(ReportMedia).delete()
    assert c.get(path + "/revisions", headers=h).json()[0]["kind"] == "baseline"
    assert series_counts(app) == (0, 0)
    working = start(correction_case)
    target = "/api/reports/" + working["id"]
    new_id, added = upload_image(c, h, target, "SEG.01", color="green")
    upload_image(c, h, target, "SEG.02", color="green")
    assert c.post(target + "/correction/commit", headers=h, json=body(working)).status_code == 200
    assert series_counts(app) == (2, 2)
    assert c.get(target + "/photos/" + new_id, headers=h).content == added
    assert c.get(target + "/revisions/1", headers=h).json()["photos"] == original["photos"]
    assert len(c.get(target + "/revisions/2", headers=h).json()["photos"]) == 3
    with ZipFile(BytesIO(c.get(target + "/revisions/1/bundle", headers=h).content)) as archive:
        assert archive.read(next(k for k in archive.namelist() if "/FIN.02/" in k)) == old


def test_retired_connector_and_reused_id_guard():
    saved = for_charger(TEMPLATE, {"connectors": "2x CCS2"})
    current = deepcopy(TEMPLATE)
    current["version"] += 1
    assert correction_layout(saved, current) == saved
    current["layout_from_versions"] = [saved["version"]]
    unversioned = {**saved, "version": None}
    assert correction_layout(unversioned, current) == unversioned
    section = next(row for row in current["sections"] if row["id"] == "CARG")
    section["items"] = [item for item in section["items"] if item["id"] != "CARG.01.01"]
    converted = correction_layout(saved, current)
    archive = converted["sections"][-1]
    assert [row["id"] for row in archive["items"]] == ["CARG.01.01", "CARG.01.02"]
    assert archive["items"][0]["label"] != archive["items"][1]["label"]
    assert correction_layout(converted, current) == converted
    with pytest.raises(ValueError, match="reutilize"):
        correction_layout(converted, {**TEMPLATE, "version": current["version"]})


def test_video_only_question_and_signature_retirement(setup, monkeypatch):
    c, h, contract, app = setup
    h = {**h, "X-Lem-Client-Platform": "windows"}
    rid = make_report(c, h, contract)
    path = "/api/reports/" + rid
    video = (Path(__file__).parent / "fixtures" / "evidence-clip.mp4").read_bytes()
    # Seed a real MP4 already accepted on an older server. No encoder or
    # ffprobe is required to preserve its bytes through migration.
    with app.state.factory.begin() as db:
        db.add(Photo(id=str(uuid4()), report_id=rid, checkpoint="SEG.07",
                     filename="Ângela.mp4", mime="video/mp4", digest=sha256(video).hexdigest(), data=video))
    report = c.get(path, headers=h).json()
    payload = report["payload"]
    payload["answers"].pop("SEG.07", None)
    add_signature(c, h, rid, payload)
    result = c.put(path, headers=h, json={"base_revision": 1, "status": "closed",
                   "checklist_version": TEMPLATE["version"], "charger_id": report["charger_id"], "payload": payload})
    assert result.status_code == 200, result.text
    revised = deepcopy(TEMPLATE["sections"])
    for section in revised:
        section["items"] = [item for item in section["items"] if item["id"] not in ("SEG.07", "FIN.02")]
    monkeypatch.setitem(TEMPLATE, "sections", revised)
    working = start((c, h, contract, app, result.json()))
    archived = working["template"]["sections"][-1]
    assert [item["id"] for item in archived["items"]] == ["SEG.07", "FIN.02"]
    target = "/api/reports/" + working["id"]
    forged = body(working)
    forged["payload"]["signatures"].clear()
    assert c.post(target + "/correction/commit", headers=h, json=forged).status_code == 422
    saved = c.post(target + "/correction/commit", headers=h, json=body(working))
    assert saved.status_code == 200, saved.text
    assert "SEG.07" not in saved.json()["payload"]["answers"]
    for number in (1, 2):
        saved = c.post(target + f"/revisions/{number}/restore", headers=h,
                       json={"base_revision": saved.json()["revision"]})
        assert saved.status_code == 200, saved.text
        expected = c.get(target + f"/revisions/{number}", headers=h).json()
        assert saved.json()["payload"] == expected["payload"]
        assert saved.json()["photos"] == expected["photos"]
    for number in range(1, 5):
        data = c.get(target + f"/revisions/{number}/bundle", headers=h)
        assert data.status_code == 200, data.text
        with ZipFile(BytesIO(data.content)) as bundle:
            assert bundle.read(next(k for k in bundle.namelist() if k.endswith(".mp4"))) == video
    preview = c.get(target + "/revisions/3/compare/4", headers=h).json()["changes"]
    assert sum(row["change"] == "archived" for row in preview) == 2
    assert not any(row["category"] == "evidence" for row in preview)
    assert series_counts(app) == (4, 2)


def test_failed_snapshot_rolls_back_original_and_candidate(correction_case, monkeypatch):
    from app import revisions

    c, h, _, app, original = correction_case
    working = start(correction_case)
    target = "/api/reports/" + working["id"]
    original_path = "/api/reports/" + original["id"]
    record = revisions.record

    def fail_after_snapshot(*args, **kwargs):
        record(*args, **kwargs)
        raise OSError("history storage unavailable")

    monkeypatch.setattr(revisions, "record", fail_after_snapshot)
    with pytest.raises(OSError, match="history storage"):
        c.post(target + "/correction/commit", headers=h, json=body(working))
    assert series_counts(app) == (1, 1)
    assert c.get(original_path, headers=h).json() == original
    assert c.get(target, headers=h).json() == working
    monkeypatch.setattr(revisions, "record", record)
    assert c.post(target + "/correction/commit", headers=h, json=body(working)).status_code == 200
    assert series_counts(app) == (2, 1)


def test_restore_across_correction_keeps_intervening_versions_and_media(correction_case):
    c, h, _, app, original = correction_case
    working = start(correction_case)
    path = "/api/reports/" + working["id"]
    added_id, added_bytes = upload_image(c, h, path, "SEG.01", color="green")
    request = body(working)
    request["payload"]["answers"]["FIN.03"]["notes"] = "Ângela — inspeção João / Field"
    accepted = c.post(path + "/correction/commit", headers=h, json=request)
    assert accepted.status_code == 200, accepted.text
    current = accepted.json()
    assert c.post(path + "/correction/commit", headers=h, json=request).json() == current
    root = path + "/revisions/"
    first = c.get(root + "1", headers=h).json()
    second = c.get(root + "2", headers=h).json()
    assert first["id"] != current["id"]
    assert c.get("/api/reports/" + first["id"] + "/revisions/1/compare/2", headers=h).status_code == 410
    preview = c.get(root + "1/compare/2", headers=h).json()
    media = [row for row in preview["changes"] if row["category"] == "evidence"]
    assert len(media) == 1 and media[0]["change"] == "added"
    assert media[0]["code"] == "SEG.01" and sha256(added_bytes).hexdigest() in media[0]["after"]
    assert any(row["category"] == "notes" and row["after"] == "Ângela — inspeção João / Field"
               for row in preview["changes"])
    assert series_counts(app) == (2, 2)
    with app.state.factory() as db:
        originals = dict(db.execute(select(ReportMedia.id, ReportMedia.data)).all())

    base = {"base_revision": current["revision"]}
    response = c.post(root + "1/restore", headers=h, json=base)
    assert response.status_code == 200, response.text
    restored = response.json()
    for field in ("payload", "template", "snapshot", "photos", "started", "finished"):
        assert restored[field] == original[field]
    for field in ("id", "status", "owner_id", "charger_id", "station_update", "work_item_id"):
        assert restored[field] == current[field]
    assert restored["revision"] == current["revision"] + 1
    assert c.post(path + "/correction/commit", headers=h, json=request).status_code == 409
    assert c.get(path, headers=h).json() == restored
    assert c.get("/api/reports/" + first["id"], headers=h).status_code == 410
    assert c.get(path + "/photos/" + added_id, headers=h).status_code == 404
    # A lost acknowledgement must not append twice.
    assert c.post(root + "1/restore", headers=h, json=base).json() == restored
    assert c.post(root + "2/restore", headers=h, json=base).status_code == 409
    rows = c.get(path + "/revisions", headers=h).json()
    assert [row["number"] for row in rows] == [3, 2, 1]
    assert rows[0]["kind"] == "restore" and rows[0]["restored_from"] == 1
    assert c.get(root + "3", headers=h).json()["photos"] == first["photos"]
    with ZipFile(BytesIO(c.get(root + "2/bundle", headers=h).content)) as archive:
        assert archive.read(next(name for name in archive.namelist() if "/SEG.01/" in name)) == added_bytes

    # Restore the intervening correction too. Its added attachment reappears
    # under the original UUID with no copy of either binary.
    result = c.post(root + "2/restore", headers=h, json={"base_revision": restored["revision"]})
    assert result.status_code == 200, result.text
    assert result.json()["payload"] == current["payload"]
    assert result.json()["photos"] == current["photos"]
    assert c.get(path + "/photos/" + added_id, headers=h).content == added_bytes
    assert c.get(root + "1", headers=h).json() == first
    assert c.get(root + "2", headers=h).json() == second
    assert c.post(root + "1/restore", headers=h, json=base).status_code == 409
    assert c.get(root + "1/compare/3", headers=h).json()["changes"] == []
    assert c.get(root + "4/compare/2", headers=h).json()["changes"] == []
    assert c.get(root + "3/compare/4", headers=h).json()["changes"] == preview["changes"]
    assert series_counts(app) == (4, 2)
    with app.state.factory() as db:
        assert dict(db.execute(select(ReportMedia.id, ReportMedia.data)).all()) == originals
        assert all(not inline and key in originals for inline, key in
                   db.execute(select(Photo.inline_data, Photo.media_id)))
        events = db.scalars(select(Audit.details).where(Audit.action == "report.restore")).all()
        assert {event["number"]: event["restored_from"] for event in events} == {3: 1, 4: 2}

    # A subsequent editable correction upgrades normally, including signatures.
    followup = start((c, h, None, app, result.json()))
    commit = c.post("/api/reports/" + followup["id"] + "/correction/commit", headers=h, json=body(followup))
    assert commit.status_code == 200, commit.text
    assert series_counts(app) == (5, 2)


def test_restore_guards_rollback_and_concurrent_retry(correction_case, monkeypatch):
    from app import revisions

    c, h, contract, app, original = correction_case
    path = "/api/reports/" + original["id"]
    target = path + "/revisions/1/restore"
    tech = technician(c, h, contract["id"], "restore@example.test")
    times = dict(base_revision=original["revision"], started="2026-10-01T10:00:00Z",
                 finished="2026-10-01T11:00:00Z")
    current = c.post(path + "/times", headers=h, json=times).json()
    base = {"base_revision": current["revision"]}
    assert c.post(target, headers=tech, json=base).status_code == 403
    assert c.post(target, headers={**h, "X-Lem-Client-Platform": "android"}, json=base).status_code == 403
    assert c.post(target, headers=h, json={**base, "payload": {}}).status_code == 422
    assert c.post(path + "/revisions/2/restore", headers=h, json=base).status_code == 409
    assert c.post(path + "/revisions/99/restore", headers=h, json=base).status_code == 404
    working = start((c, h, contract, app, current))
    copy_path = "/api/reports/" + working["id"]
    assert c.post(target, headers=h, json=base).status_code == 409
    assert c.post(copy_path + "/revisions/1/restore", headers=h, json=base).status_code == 409
    assert c.delete(copy_path, headers=h, params={
        "base_revision": working["revision"], "evidence_digest": evidence_digest(working)}).status_code == 200

    record = revisions.record

    def fail_after_snapshot(*args, **kwargs):
        record(*args, **kwargs)
        raise OSError("history storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(revisions, "record", fail_after_snapshot)
        with pytest.raises(OSError, match="history storage"):
            c.post(target, headers=h, json=base)
    assert c.get(path, headers=h).json() == current
    assert series_counts(app) == (2, 1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: c.post(target, headers=h, json=base), range(2)))
    assert [result.status_code for result in results] == [200, 200]
    assert results[0].json() == results[1].json()
    assert results[0].json()["started"] == original["started"]
    assert series_counts(app) == (3, 1)


def test_multiple_missed_corrections_and_final_deletion(correction_case):
    client, headers, contract, app, original = correction_case
    offline = {**headers, "X-Lem-Client-Platform": "linux"}
    previous = original
    replaced = {}
    for notes in ("Revisão Ângela / Field", "Alimentação elétrica / Verified"):
        draft = start((client, headers, contract, app, previous))
        request = body(draft)
        request["payload"]["answers"]["FIN.03"]["notes"] = notes
        commit = f"/api/reports/{draft['id']}/correction/commit"
        response = client.post(commit, headers=headers, json=request)
        response.raise_for_status()
        assert client.post(commit, headers=headers, json=request).json() == response.json()
        replaced[previous["id"]] = previous["revision"]
        previous = response.json()

    def catalogue():
        rows = client.get(f"/api/contracts/{contract['id']}/chargers", headers=offline).json()
        return next(row for row in rows if row["id"] == original["charger_id"])

    row = catalogue()
    assert [report["id"] for report in row["reports"]] == [previous["id"]]
    for rid in replaced:
        gone = client.get(f"/api/reports/{rid}", headers=offline)
        assert gone.status_code == 410
        assert gone.json()["detail"]["replacement_id"] == previous["id"]
        # An offline DELETE can arrive after either replacement. The
        # technician's copy still exists under a new ID, even on retry.
        for _ in range(2):
            delayed = client.delete(f"/api/reports/{rid}", headers=offline,
                                    params={"base_revision": replaced[rid]})
            assert delayed.status_code == 410 and delayed.json() == gone.json()
    assert row["report_replacements"] == {rid: previous["id"] for rid in replaced}

    client.delete(f"/api/reports/{previous['id']}", headers=headers,
                  params={"base_revision": previous["revision"]}).raise_for_status()
    row = catalogue()
    assert not row["reports"] and not row["report_replacements"]
    assert set(row["deleted_reports"]) == {*replaced, previous["id"]}
    for rid in row["deleted_reports"]:
        gone = client.get(f"/api/reports/{rid}", headers=offline)
        assert gone.status_code == 410
        assert gone.json()["detail"] == "Report apagado definitivamente"
        revision = replaced.get(rid, previous["revision"])
        retry = client.delete(f"/api/reports/{rid}", headers=offline, params={"base_revision": revision})
        assert retry.json() == {"id": rid, "deleted": True}


def test_restore_retry_after_opening_another_copy(correction_case):
    c, h, contract, app, original = correction_case
    path = "/api/reports/" + original["id"]
    target = path + "/revisions/1/restore"
    times = dict(base_revision=original["revision"], started="2026-10-01T10:00:00Z",
                 finished="2026-10-01T11:00:00Z")
    current = c.post(path + "/times", headers=h, json=times).json()
    base = {"base_revision": current["revision"]}
    restored = c.post(target, headers=h, json=base).json()
    other = {**h, "X-Lem-Client-Platform": "linux"}
    working = start((c, other, contract, app, restored))
    recurrence = c.post(target, headers=h, json=base)
    assert recurrence.status_code == 200, recurrence.text
    assert recurrence.json() == restored
    assert c.post(target, headers=h, json={"base_revision": restored["revision"]}).status_code == 409
    assert c.get("/api/reports/" + working["id"], headers=other).json() == working
    assert len(c.get(path + "/revisions", headers=h).json()) == 3

    # Cancelling the private copy permits a real update. The original
    # acknowledgement must never advance to this newer revision.
    client_path = "/api/reports/" + working["id"]
    c.delete(client_path, headers=other, params={
        "base_revision": working["revision"], "evidence_digest": evidence_digest(working)
    }).raise_for_status()
    changed = c.post(path + "/times", headers=other, json={
        **times, "base_revision": restored["revision"]
    })
    changed.raise_for_status()
    assert c.post(target, headers=h, json=base).status_code == 409
    assert c.get(path, headers=h).json() == changed.json()


def test_console_cancel_detects_a_photo_uploaded_during_confirmation(correction_case, monkeypatch):
    client, headers, _, app, original = correction_case
    working = start(correction_case)
    path = "/api/reports/" + working["id"]
    editor = {**headers, "X-Lem-Client-Platform": "linux"}
    uploaded = {}

    def reconnect(_):
        pid, data = upload_image(client, editor, path, "SEG.01", "red")
        uploaded[pid] = data
        return "APAGAR"

    monkeypatch.setattr("builtins.input", reconnect)
    with pytest.raises(ValueError, match="alterad"):
        command(app, ["reports", "delete", working["id"]])
    pending = client.get(path, headers=editor).json()
    assert len(uploaded) == 1
    assert pending["revision"] == working["revision"]
    assert pending["payload"] == working["payload"]
    for pid, data in uploaded.items():
        assert client.get(path + "/photos/" + pid, headers=editor).content == data
    assert client.get("/api/reports/" + original["id"], headers=headers).json() == original
    monkeypatch.setattr("builtins.input", lambda _: "APAGAR")
    assert command(app, ["reports", "delete", working["id"]])["deleted"]


def test_console_delete_after_competing_correction(correction_case, monkeypatch):
    client, first, contract, app, original = correction_case
    credentials = {"email": "second@example.test", "password": "OtherPassword123!"}
    client.post("/api/users", headers=first, json={
        **credentials, "name": "Ângela — Field", "role": "admin",
    }).raise_for_status()
    token = client.post("/api/login", json=credentials).json()["token"]
    second = {**first, "Authorization": "Bearer " + token, "X-Lem-Client-Platform": "linux"}
    pending = start(correction_case)
    accepted_copy = start((client, second, contract, app, original))
    local = "/api/reports/" + pending["id"]
    winner = "/api/reports/" + accepted_copy["id"]
    accepted = client.post(winner + "/correction/commit", headers=second, json=body(accepted_copy))
    accepted.raise_for_status()
    pid, data = upload_image(client, first, local, "SEG.01", "green")
    request = body(pending)
    request["payload"]["answers"]["FIN.03"]["notes"] = "Ângela — inspeção João / pending"
    saved = client.put(local, headers=first, json={**request, "status": "draft"})
    saved.raise_for_status()
    request["base_revision"] = saved.json()["revision"]
    assert client.post(local + "/correction/commit", headers=first, json=request).status_code == 409
    restore = client.post(winner + "/revisions/1/restore", headers=second,
                          json={"base_revision": accepted.json()["revision"]})
    restore.raise_for_status()
    monkeypatch.setattr("builtins.input", lambda _: "APAGAR")
    with pytest.raises(ValueError, match="correção"):
        command(app, ["reports", "delete", accepted_copy["id"]])
    assert client.get(winner, headers=second).json() == restore.json()
    assert client.get(local, headers=first).json() == saved.json()
    assert client.get(local + "/photos/" + pid, headers=first).content == data
    signature = saved.json()["payload"]["signatures"]["FIN.02"]["photo_id"]
    assert client.get(local + "/photos/" + signature, headers=first).status_code == 200
    assert client.get(local, headers=second).status_code == 403
    client.delete(local, headers=first, params={
        "base_revision": saved.json()["revision"], "correction_only": True,
        "evidence_digest": evidence_digest(saved.json()),
    }).raise_for_status()
    assert command(app, ["reports", "delete", accepted_copy["id"]])["deleted"]


def test_existing_revision_schema_upgrades_without_rewriting_history(tmp_path):
    path = tmp_path / "history.db"
    previous = {"payload": {"notes": "Ângela — inspeção João / Field"}}
    connection = sqlite3.connect(path)
    try:
        connection.execute("""
            CREATE TABLE report_revisions (
                series_id TEXT NOT NULL, number INTEGER NOT NULL, report_id TEXT NOT NULL,
                charger_id TEXT NOT NULL, sync_revision INTEGER NOT NULL, kind TEXT NOT NULL,
                created TEXT NOT NULL, actor_id TEXT, form_version INTEGER NOT NULL,
                document JSON NOT NULL, PRIMARY KEY (series_id, number)
            )
        """)
        connection.execute("INSERT INTO report_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
            "series", 1, "report", "charger", 2, "closed", "2026-01-01", None, 9,
            json.dumps(previous, ensure_ascii=False)))
        connection.commit()
    finally:
        connection.close()
    for _ in range(2):
        engine, factory = database("sqlite:///" + path.as_posix())
        try:
            with factory() as db:
                row = db.get(ReportRevision, ("series", 1))
                assert row.restored_from is None and row.document == previous
        finally:
            engine.dispose()


def test_missing_historical_original_cannot_partially_restore(correction_case):
    c, h, _, app, original = correction_case
    working = start(correction_case)
    path = "/api/reports/" + working["id"]
    added_id, _ = upload_image(c, h, path, "SEG.01", color="green")
    accepted = c.post(path + "/correction/commit", headers=h, json=body(working))
    assert accepted.status_code == 200, accepted.text
    base = {"base_revision": accepted.json()["revision"]}
    recovered = c.post(path + "/revisions/1/restore", headers=h, json=base)
    assert recovered.status_code == 200, recovered.text
    preserved = recovered.json()

    # Simulate damage to a media object referenced only by an older revision.
    from app.revisions import media_key
    digest = next(row["digest"] for row in accepted.json()["photos"] if row["id"] == added_id)
    with app.state.factory.begin() as db:
        db.delete(db.get(ReportMedia, media_key(original["id"], digest)))
    failed = c.post(path + "/revisions/2/restore", headers=h, json={"base_revision": preserved["revision"]})
    assert failed.status_code == 409
    assert c.get(path, headers=h).json() == preserved
    assert series_counts(app) == (3, 1)
    assert c.get(path + "/revisions/3/pdf", headers=h).content.startswith(b"%PDF")
