# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

from app.main import TEMPLATE
"""Evidence completeness and resource admission under overlapping requests."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import importlib
import uuid
import pytest
from PIL import Image
from app.exports import MissingEvidence, write_bundle
from app.images import inspect_image
from app.models import Photo
from app.pdf_report import build_pdf
from test_workflow import setup, upload, answers, add_signature
from test_bug_regressions import _report, _jpeg, _png


def test_missing_original_aborts_archive_and_pdf():
    photo = SimpleNamespace(
        id="gone", checkpoint="EST.01", mime="image/jpeg", filename="missing.jpg", data=None
    )
    with pytest.raises(MissingEvidence):
        write_bundle(BytesIO(), {"photos": [{"id": "gone"}]}, [photo], b"%PDF-test")
    with pytest.raises(MissingEvidence):
        build_pdf(_report(), [photo])


def test_database_failure_is_not_mislabeled_as_image_damage():
    class Broken:
        checkpoint, filename = "EST.01", "original.jpg"

        @property
        def data(self):
            raise RuntimeError("database failure")

    with pytest.raises(RuntimeError, match="database failure"):
        build_pdf(_report(), [Broken()])


def test_memory_failure_is_not_invalid_input(monkeypatch):
    def fail(*args, **kwargs):
        raise MemoryError("resource exhausted")

    monkeypatch.setattr("app.images.Image.open", fail)
    with pytest.raises(MemoryError):
        inspect_image(b"test")


def make_report(client, headers, contract, closed=False):
    upload(client, headers, contract["id"], True)
    charger = client.get(f'/api/contracts/{contract["id"]}/chargers', headers=headers).json()[0]
    rid = str(uuid.uuid4())
    payload = {"answers": answers()}
    result = client.put(
        f"/api/reports/{rid}",
        headers=headers,
        json={
            "checklist_version": TEMPLATE["version"], "charger_id": charger["id"],
            "base_revision": 0,
            "status": "draft",
            "payload": payload,
        },
    )
    assert result.status_code == 200, result.text
    if closed:
        add_signature(client, headers, rid, payload)
        result = client.put(f"/api/reports/{rid}", headers=headers, json={
            "checklist_version": TEMPLATE["version"], "charger_id": charger["id"],
            "base_revision": 1, "status": "closed", "payload": payload})
        assert result.status_code == 200, result.text
    return rid


def test_partial_camera_jpeg_does_not_claim_the_photo_id(setup):
    client, headers, contract, app = setup
    rid = make_report(client, headers, contract)
    photo_id = str(uuid.uuid4())
    path = f"/api/reports/{rid}/photos/{photo_id}"

    def send(data):
        return client.put(
            path, headers=headers,
            data={"checkpoint": "SEG.01", "base_revision": "1"},
            files={"file": ("São João — Field.jpg", data, "image/jpeg")},
        )

    # A partially restored file can retain its size and decode in Pillow.
    # An embedded preview has an end marker of its own.
    image = Image.new("RGB", (320, 240), "#aaccee")
    stream = BytesIO()
    image.save(stream, format="JPEG")
    original = stream.getvalue()
    legacy = original[:-2] + b"\x00\x00"
    preview = _jpeg((16, 16))
    segment = b"\xff\xe2" + (len(preview) + 2).to_bytes(2, "big") + preview
    for damaged in (original[:-2], legacy, legacy[:2] + segment + legacy[2:]):
        assert send(damaged).status_code == 422

    # Progressive scans, previews and trailing camera metadata are valid.
    stream = BytesIO()
    image.save(stream, format="JPEG", progressive=True)
    progressive = stream.getvalue()
    complete = progressive[:2] + segment + progressive[2:] + b"\x00\x00"
    accepted = send(complete)
    assert accepted.status_code == 200
    assert send(complete).json() == accepted.json()
    assert client.get(path, headers=headers).content == complete

    # A retry of bytes already accepted by an older server must still work.
    with app.state.factory() as db:
        photo = db.get(Photo, photo_id)
        photo.data = legacy
        photo.digest = sha256(legacy).hexdigest()
        db.commit()
    assert send(legacy).status_code == 200
    assert client.get(path, headers=headers).content == legacy


def test_interrupted_final_replacement_field_does_not_create_an_extra_photo(setup):
    client, headers, contract, app = setup
    report = f"/api/reports/{make_report(client, headers, contract)}"
    original = str(uuid.uuid4())
    replacement = str(uuid.uuid4())
    fields = {"checkpoint": "EST.01", "base_revision": "1"}
    assert client.put(
        f"{report}/photos/{original}", headers=headers, data=fields,
        files={"file": ("original.jpg", _jpeg((8, 8)), "image/jpeg")},
    ).status_code == 200

    # A transport can terminate cleanly even though the multipart producer
    # never wrote the closing delimiter after the last, optional field.
    request = client.build_request(
        "PUT", f"{report}/photos/{replacement}", headers=headers, data=fields,
        files=[("file", ("new.jpg", _jpeg((16, 16)), "image/jpeg")),
               ("replaces_id", (None, original))],
    )
    body = request.read()
    partial = body.rsplit(b"\r\n--", 1)[0]
    invalid = {**headers, "Content-Type": "multipart/form-data; boundary="}
    assert client.put(request.url, headers=invalid, content=body).status_code == 400
    content_headers = {**headers, "Content-Type": request.headers["Content-Type"]}
    assert client.put(request.url, headers=content_headers, content=partial).status_code == 400
    current = client.get(report, headers=headers).json()
    assert current["revision"] == 1
    assert [photo["id"] for photo in current["photos"]] == [original]

    assert client.send(request).status_code == 200
    current = client.get(report, headers=headers).json()
    assert current["revision"] == 2
    assert [photo["id"] for photo in current["photos"]] == [replacement]


def test_partial_png_does_not_claim_the_photo_id(setup):
    client, headers, contract, app = setup
    rid = make_report(client, headers, contract)
    report = f"/api/reports/{rid}"
    photo_id = str(uuid.uuid4())
    path = f"{report}/photos/{photo_id}"
    original = _png()

    def send(data):
        return client.put(
            path, headers=headers,
            data={"checkpoint": "EST.01", "base_revision": "1"},
            files={"file": ("Inspeção Ângela - Field.png", data, "image/png")},
        )

    # A complete multipart request can contain an interrupted local file.
    for damaged in (original[:-4], original[:-1], original[:-1] + b"\x00"):
        assert send(damaged).status_code == 422
    assert client.get(report, headers=headers).json()["photos"] == []

    # Trailing padding is allowed. Replaying a lost acknowledgement keeps
    # a single attachment with the exact original bytes.
    padded = original + b"\x00\x00"
    accepted = send(padded)
    assert accepted.status_code == 200
    assert send(padded).json() == accepted.json()
    assert client.get(path, headers=headers).content == padded
    assert len(client.get(report, headers=headers).json()["photos"]) == 1

    # An older server may already have accepted a PNG without its final CRC.
    legacy = original[:-4]
    with app.state.factory() as db:
        photo = db.get(Photo, photo_id)
        photo.data = legacy
        photo.digest = sha256(legacy).hexdigest()
        db.commit()
    assert send(legacy).status_code == 200
    assert client.get(path, headers=headers).content == legacy


@pytest.mark.parametrize("operation", ["export", "image"])
def test_busy_admission_does_not_acquire_another_connection(tmp_path, monkeypatch, operation):
    monkeypatch.setenv("LEM_EXPORT_CONCURRENCY", "1")
    monkeypatch.setenv("LEM_IMAGE_CONCURRENCY", "1")
    client, headers, contract, app = setup.__wrapped__(tmp_path, monkeypatch)
    rid = make_report(client, headers, contract, closed=operation == "export")
    entered, release = Event(), Event()
    engine = app.state.factory.kw["bind"]

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return b"%PDF-test" if operation == "export" else "image/jpeg"

    if operation == "export":
        monkeypatch.setattr("app.pdf_report.build_pdf", slow)

        def request():
            return client.get(f"/api/reports/{rid}/pdf", headers=headers)

    else:
        monkeypatch.setattr("app.main.inspect_evidence", slow)
        original = _jpeg((8, 8))

        def request():
            return client.put(
                f"/api/reports/{rid}/photos/{uuid.uuid4()}",
                headers=headers,
                data={"checkpoint": "EST.01", "base_revision": "1"},
                files={"file": ("photo.jpg", original)},
            )

    with client, ThreadPoolExecutor(1) as pool:
        active = pool.submit(request)
        try:
            assert entered.wait(5)
            busy = request()
            assert busy.status_code == 503 and busy.headers["retry-after"] == "15"
            # Rendering owns a detached snapshot; photo validation still owns
            # its write transaction until the accepted upload is committed.
            assert engine.pool.checkedout() == (0 if operation == "export" else 1)
        finally:
            release.set()
        assert active.result(timeout=10).status_code == 200
    assert engine.pool.checkedout() == 0


def test_generated_archive_streams_without_database_connection(setup, monkeypatch):
    client, headers, contract, app = setup
    rid = make_report(client, headers, contract, closed=True)
    main = importlib.import_module("app.main")
    original = main.file_chunks
    checked = []

    def check(source):
        for chunk in original(source):
            checked.append(app.state.factory.kw["bind"].pool.checkedout())
            yield chunk

    monkeypatch.setattr(main, "file_chunks", check)
    result = client.get(f"/api/reports/{rid}/bundle", headers=headers)
    assert result.status_code == 200 and result.content.startswith(b"PK")
    assert checked and set(checked) == {0}


def test_spool_closes_when_stream_fails_before_first_chunk(setup, monkeypatch):
    client, headers, contract, app = setup
    rid = make_report(client, headers, contract, closed=True)
    main = importlib.import_module("app.main")
    factory = main.SpooledTemporaryFile
    files = []

    def capture(*args, **kwargs):
        source = factory(*args, **kwargs)
        files.append(source)
        return source

    async def disconnect(*args, **kwargs):
        raise OSError("disconnected before headers")

    monkeypatch.setattr(main, "SpooledTemporaryFile", capture)
    monkeypatch.setattr(main.StreamingResponse, "stream_response", disconnect)
    with pytest.raises(Exception):
        client.get(f"/api/reports/{rid}/bundle", headers=headers)
    assert files and all(source.closed for source in files)
    assert app.state.factory.kw["bind"].pool.checkedout() == 0
