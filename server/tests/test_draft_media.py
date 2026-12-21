# SPDX-License-Identifier: GPL-3.0-only
"""Regression coverage for attachment-only migration, limits and correction retries."""

from copy import deepcopy
import hashlib
from io import BytesIO
import json
from uuid import uuid4

import pytest
from PIL import Image

from app.checklist import V10_TEMPLATE, for_charger
from app.models import Photo, Report, ReportCorrection, ReportMedia
from test_report_corrections import body, correction_case, start
from test_workflow import add_signature, answers, setup, upload


def png():
    output = BytesIO()
    Image.new("RGB", (37, 45), "blue").save(output, "PNG")
    return output.getvalue()


def attach(client, headers, path, pid, key, revision, contents):
    return client.put(path + "/photos/" + pid, headers=headers,
                      data={"base_revision": revision, "checkpoint": key},
                      files={"file": ("Estação.png", contents, "image/png")})


def signed_draft(setup):
    client, headers, contract, app = setup
    upload(client, headers, contract["id"], True).raise_for_status()
    charger = client.get(f"/api/contracts/{contract['id']}/chargers", headers=headers).json()[0]
    rid = str(uuid4())
    path = "/api/reports/" + rid
    payload = {"answers": answers()}
    draft = dict(charger_id=charger["id"], checklist_version=11, status="draft",
                 base_revision=0, payload=payload)
    client.put(path, headers=headers, json=draft).raise_for_status()
    add_signature(client, headers, rid, payload)
    with app.state.factory() as db:
        row = db.get(Report, rid)
        row.template = for_charger(V10_TEMPLATE, charger["details"])
        row.payload = payload
        db.commit()
    draft["base_revision"] = 1
    draft["payload"] = client.get(path, headers=headers).json()["payload"]
    return path, draft


def test_photo_first_keeps_only_the_initial_draft_import_open(setup):
    client, headers, _, _ = setup
    path, draft = signed_draft(setup)
    first_id, pid = str(uuid4()), str(uuid4())
    image = png()
    for _ in range(2):
        attach(client, headers, path, first_id, "EST.01", 1, image).raise_for_status()
    before = client.get(path, headers=headers).json()
    assert before["revision"] == 1 and "_v10_import" not in before["template"]

    draft["payload"]["answers"]["EST.06"] = {"value": "NOK", "notes": "Inspeção Ângela / Field"}
    request = {**draft, "v10_draft_media": {pid: "CARG.05"}, "v10_draft_media_sizes": {pid: len(image)}}
    invalid = {**request, "v10_draft_media": {pid: "SEG.01"}}
    assert client.put(path, headers=headers, json=invalid).status_code == 422
    assert client.get(path, headers=headers).json() == before
    saved = client.put(path, headers=headers, json=request)
    saved.raise_for_status()
    assert saved.json()["template"]["pending_v10_media"] == {pid: "CARG.05"}
    assert saved.json()["template"]["pending_v10_media_sizes"] == {pid: len(image)}
    assert saved.json()["revision"] == 2

    # Later writes may repeat a manifest or omit it, never silently extend or revoke it.
    assert client.put(path, headers=headers, json=request).status_code == 409
    repeat = {**request, "base_revision": 2}
    forged = {**repeat, "v10_draft_media": {pid: "CARG.05", str(uuid4()): "EST.06"}}
    assert client.put(path, headers=headers, json=forged).status_code == 409
    assert client.put(path, headers=headers, json={**repeat, "v10_draft_media_sizes": {pid: 1}}).status_code == 409
    client.put(path, headers=headers, json=repeat).raise_for_status()
    omitted = client.put(path, headers=headers, json={**draft, "base_revision": 3})
    assert omitted.json()["template"]["pending_v10_media"] == {pid: "CARG.05"}
    close = path + "/admin-close"
    assert client.post(close, headers=headers, json={"base_revision": 4}).status_code == 409
    assert attach(client, headers, path, pid, "EST.01", 4, image).status_code == 409
    assert attach(client, headers, path, pid, "CARG.05", 3, image).status_code == 409
    assert client.get(path, headers=headers).json() == omitted.json()

    for _ in range(2):
        attach(client, headers, path, pid, "CARG.05", 4, image).raise_for_status()
    # The last upload reply may be lost before the next PUT.
    acknowledged = client.put(path, headers=headers, json={**request, "base_revision": 4})
    acknowledged.raise_for_status()
    assert "pending_v10_media" not in acknowledged.json()["template"]
    assert "pending_v10_media_sizes" not in acknowledged.json()["template"]
    closed = client.post(close, headers=headers, json={"base_revision": 5})
    closed.raise_for_status()
    assert any(p["id"] == pid and p["checkpoint"] == "CARG.05" for p in closed.json()["photos"])
    assert closed.json()["payload"]["answers"]["EST.06"] == request["payload"]["answers"]["EST.06"]


def test_late_declaration_after_saved_migration_conflicts_without_writing(setup):
    client, headers, _, _ = setup
    path, draft = signed_draft(setup)
    first = client.put(path, headers=headers, json=draft)
    first.raise_for_status()
    pid = str(uuid4())
    late = {**draft, "base_revision": 2, "v10_draft_media": {pid: "EST.06"}}
    assert client.put(path, headers=headers, json=late).status_code == 409
    assert client.get(path, headers=headers).json() == first.json()


def stored_photo(rid, contents, *, media_id=None):
    photo = Photo(id=str(uuid4()), report_id=rid, checkpoint="EST.06", filename="Original.png",
                  mime="image/png", digest=hashlib.sha256(contents).hexdigest(),
                  inline_data=b"" if media_id else contents, media_id=media_id)
    return photo


@pytest.mark.parametrize("historical_count", [198, 199])
def test_preflight_reserves_the_last_slot_for_an_offline_rotation(setup, historical_count):
    client, headers, _, app = setup
    path, draft = signed_draft(setup)
    rid = path.rsplit("/", 1)[1]
    pid, image = str(uuid4()), png()
    with app.state.factory() as db:
        db.add_all(stored_photo(rid, image) for _ in range(historical_count))
        db.commit()

    before = client.get(path, headers=headers).json()
    assert len(before["photos"]) == historical_count + 1  # Includes the signature.
    # An older client can declare IDs without lengths.
    request = {**draft, "v10_draft_media": {pid: "EST.06"}}
    saved = client.put(path, headers=headers, json=request)
    if historical_count == 199:
        assert saved.status_code == 409
        assert client.get(path, headers=headers).json() == before
        with app.state.factory() as db:
            assert db.get(Report, rid).template["version"] == 10
        return
    saved.raise_for_status()
    assert attach(client, headers, path, str(uuid4()), "SEG.01", 2, image).status_code == 409
    attach(client, headers, path, pid, "EST.06", 2, image).raise_for_status()
    closed = client.post(path + "/admin-close", headers=headers, json={"base_revision": 2})
    closed.raise_for_status()
    assert len(closed.json()["photos"]) == 200


def padded_png(size):
    # A private ancillary chunk keeps this a valid PNG of the exact test size.
    from PIL.PngImagePlugin import PngInfo

    info = PngInfo()
    info.add(b"leMt", bytes(size - len(png()) - 12))
    output = BytesIO()
    Image.new("RGB", (37, 45), "blue").save(output, "PNG", pnginfo=info)
    assert len(output.getvalue()) == size
    return output.getvalue()


def test_reserve_the_last_bytes_without_counting_a_lost_ack_twice(setup):
    client, headers, _, app = setup
    path, draft = signed_draft(setup)
    rid = path.rsplit("/", 1)[1]
    pid, image = str(uuid4()), png()
    signature_size = client.get(path, headers=headers).json()["photos"][0]["size"]
    # Reuse a single four-MiB original, as correction copies do. The report
    # contains exactly 400 MiB minus one small PNG, with only 8 MiB on disk.
    unit = 4 * 1024 * 1024
    contents = padded_png(unit)
    media_id = hashlib.sha256(contents).hexdigest()
    with app.state.factory() as db:
        charger = db.get(Report, rid).charger_id
        db.add(ReportMedia(id=media_id, series_id=rid, charger_id=charger, data=contents))
        db.flush()
        db.add_all(stored_photo(rid, contents, media_id=media_id) for _ in range(99))
        original = stored_photo(rid, padded_png(unit - signature_size - len(image)))
        db.add(original)
        db.commit()

    before = client.get(path, headers=headers).json()
    assert sum(p["size"] for p in before["photos"]) == 400 * 1024 * 1024 - len(image)
    request = {**draft, "v10_draft_media": {pid: "EST.06", original.id: "EST.06"}}
    oversized = {**request, "v10_draft_media_sizes": {pid: len(image) + 1}}
    assert client.put(path, headers=headers, json=oversized).status_code == 409
    assert client.get(path, headers=headers).json() == before
    for size in (0, -1, True, 60 * 1024 * 1024 + 1):
        bad = {**request, "v10_draft_media_sizes": {pid: size}}
        assert client.put(path, headers=headers, json=bad).status_code == 422
    exact = {**request, "v10_draft_media_sizes": {pid: len(image), original.id: len(original.inline_data)}}
    saved = client.put(path, headers=headers, json=exact)
    saved.raise_for_status()
    assert saved.json()["template"]["pending_v10_media_sizes"] == {pid: len(image)}
    assert attach(client, headers, path, str(uuid4()), "SEG.01", 2, image).status_code == 409
    assert attach(client, headers, path, pid, "EST.06", 2, padded_png(len(image) + 20)).status_code == 409
    assert client.get(path, headers=headers).json() == saved.json()
    attach(client, headers, path, pid, "EST.06", 2, image).raise_for_status()
    final = client.get(path, headers=headers).json()
    assert sum(p["size"] for p in final["photos"]) == 400 * 1024 * 1024
    assert "pending_v10_media_sizes" not in final["template"]
    assert "pending_v10_media" not in final["template"]


def test_correction_rejects_draft_manifest_and_accepts_both_receipt_formats(correction_case):
    client, headers, _, app, original = correction_case
    working = start(correction_case)
    target = "/api/reports/" + working["id"] + "/correction/commit"
    request = body(working)
    pid = str(uuid4())
    for field, value in (("v10_draft_media", {pid: "EST.06"}), ("v10_draft_media_sizes", {pid: 100})):
        response = client.post(target, headers=headers, json={**request, field: value})
        assert response.status_code == 422
        assert client.get("/api/reports/" + original["id"], headers=headers).json() == original
    first = client.post(target, headers=headers, json=request)
    first.raise_for_status()
    assert client.post(target, headers=headers, json=request).json() == first.json()

    # Build old receipts independently of today's request model.
    fields = dict(request, station_identity_at_start=None, frozen_history=False, load_test_connectors=None)
    for previous in (fields, {**fields, "v10_draft_media": None}):
        with app.state.factory() as db:
            correction = db.get(ReportCorrection, working["id"])
            encoded = json.dumps(previous, sort_keys=True, ensure_ascii=True).encode()
            correction.commit_digest = hashlib.sha256(encoded).hexdigest()
            db.commit()
        assert client.post(target, headers=headers, json=request).json() == first.json()
        changed = deepcopy(request)
        changed["payload"]["answers"]["FIN.03"]["notes"] = "Diferente"
        assert client.post(target, headers=headers, json=changed).status_code == 409
