# SPDX-License-Identifier: GPL-3.0-only
"""Storage identities survive presentation changes and mixed-version clients."""
from copy import deepcopy
from io import BytesIO
import json
import re
import uuid
from zipfile import ZipFile

from PIL import Image
from pypdf import PdfReader
import pytest

from app.checklist import (
    TEMPLATE, V10_TEMPLATE, corrected_draft_template, correction_layout, for_charger, validate_identities,
)
from app.models import Report
from test_export_resources import make_report
from test_report_corrections import start, body
from test_workflow import add_signature, setup


def rows(form):
    return {item["id"]: item for section in form["sections"] for item in section["items"]}


def test_published_storage_keys_and_legacy_rules():
    validate_identities(TEMPLATE)
    old = rows(V10_TEMPLATE)
    current = rows(TEMPLATE)
    assert all(item.get("display_code") for item in current.values())
    # New keys must never be allocated by recycling a visible number, even a
    # retired one like EST.10. A new meaning or unit needs an explicit migration.
    for key, item in current.items():
        if key not in old:
            assert re.fullmatch(r"q_[a-z0-9_]+", key), key
            continue
        for field in ("kind", "measurement_unit", "measurement_key", "supports_signature"):
            assert item.get(field) == old[key].get(field), (key, field)
    assert old.keys() - current.keys() == {"CARG.05", "EST.06"}
    assert TEMPLATE["layout_from_versions"] == [10]
    assert corrected_draft_template(V10_TEMPLATE, "draft") == correction_layout(V10_TEMPLATE, TEMPLATE)
    assert corrected_draft_template(V10_TEMPLATE, "closed") == V10_TEMPLATE
    assert all("display_code" not in item for item in old.values())
    measurements = {key for key, item in current.items() if item.get("copy_group") == "MAN"}
    assert measurements == {f"MAN.{n:02}" for n in (*range(4, 11), 20)}
    for number in range(16, 20):
        assert current[f"MAN.{number}"]["na_notes_default"] == "Não realizado"


@pytest.mark.parametrize("collision", ["id", "display_code", "connector"])
def test_duplicate_questions_rejected_before_answers_can_alias(collision):
    form = deepcopy(TEMPLATE)
    first, second = form["sections"][0]["items"][:2]
    if collision == "connector":
        first["display_code"] = "CARG.01.02"
    else:
        first[collision] = second[collision]
    with pytest.raises(ValueError, match="repetido"):
        for_charger(form, {"connectors": "2x CCS2"})


@pytest.mark.parametrize("key, field, value", [
    ("MAN.04", "measurement_unit", "kV"),
    ("SEG.01", "photo_required", False),
    ("SEG.01", "photo_always", True),
    ("SEG.01", "media_disabled", True),
    ("FIN.02", "signature_required", False),
])
def test_layout_only_upgrade_rejects_changed_unit_or_evidence(key, field, value):
    saved = for_charger(TEMPLATE, {})
    current = deepcopy(TEMPLATE)
    current["version"] += 1
    current["layout_from_versions"] = [saved["version"]]
    rows(current)[key][field] = value
    with pytest.raises(ValueError, match="migração"):
        correction_layout(saved, current)


def test_added_optional_notes_without_photo_flag_survive_repeat_correction(setup, monkeypatch):
    client, headers, contract, app = setup
    headers = {**headers, "X-Lem-Client-Platform": "windows"}
    rid = make_report(client, headers, contract, closed=True)
    original = client.get("/api/reports/" + rid, headers=headers).json()
    revised = deepcopy(TEMPLATE["sections"])
    revised[0]["items"].append({
        "id": "q_remark", "display_code": "SEG.08", "kind": "notes", "optional": True,
        "label": "Observações adicionais / Additional notes",
    })
    monkeypatch.setitem(TEMPLATE, "sections", revised)
    working = start((client, headers, contract, app, original))
    request = body(working)
    note = "Ângela — inspeção João / Field"
    request["payload"]["answers"]["q_remark"] = {"value": "", "notes": note}
    path = "/api/reports/" + working["id"]
    saved = client.post(path + "/correction/commit", headers=headers, json=request)
    assert saved.status_code == 200, saved.text
    revised[0]["items"][-1]["photo_required"] = False
    again = start((client, headers, contract, app, saved.json()))
    assert again["payload"]["answers"]["q_remark"]["notes"] == note


def test_versioned_layout_normalizes_only_retained_editable_answers(setup, monkeypatch):
    client, headers, contract, app = setup
    headers = {**headers, "X-Lem-Client-Platform": "windows"}
    rid = make_report(client, headers, contract, closed=True)
    note = "Ângela / Field — Inspeção"
    archived = {"value": None, "notes": note}
    with app.state.factory() as db:
        source = db.get(Report, rid)
        payload = deepcopy(source.payload)
        payload["answers"]["SEG.07"] = {"value": None, "notes": note}
        payload["answers"]["SITE.06"] = archived
        source.payload = payload
        db.commit()

    path = "/api/reports/" + rid
    original = client.get(path, headers=headers).json()
    sections = deepcopy(TEMPLATE["sections"])
    for section in sections:
        section["items"] = [item for item in section["items"] if item["id"] != "SITE.06"]
    monkeypatch.setitem(TEMPLATE, "sections", sections)
    version = TEMPLATE["version"]
    monkeypatch.setitem(TEMPLATE, "layout_from_versions", [version])
    monkeypatch.setitem(TEMPLATE, "version", version + 1)
    working = start((client, headers, contract, app, original))
    assert working["template"]["version"] == version + 1
    answers = working["payload"]["answers"]
    assert answers["SEG.07"] == {"value": "", "notes": note}
    assert answers["SITE.06"] == archived
    assert client.get(path, headers=headers).json() == original
    target = "/api/reports/" + working["id"]
    saved = client.post(target + "/correction/commit", headers=headers, json=body(working))
    assert saved.status_code == 200, saved.text
    again = start((client, headers, contract, app, saved.json()))
    assert again["payload"]["answers"]["SEG.07"] == answers["SEG.07"]
    assert again["payload"]["answers"]["SITE.06"] == archived


def test_old_v10_correction_is_opt_in_and_keeps_signature(setup):
    client, headers, contract, app = setup
    headers = {**headers, "X-Lem-Client-Platform": "windows"}
    rid = make_report(client, headers, contract, closed=True)
    with app.state.factory() as db:
        db.get(Report, rid).template = deepcopy(V10_TEMPLATE)
        db.commit()
    path = "/api/reports/" + rid
    original = client.get(path, headers=headers).json()
    assert original["template"] == V10_TEMPLATE
    working = start((client, headers, contract, app, original))
    assert working["template"] == correction_layout(V10_TEMPLATE, TEMPLATE)
    assert working["payload"]["answers"] == original["payload"]["answers"]
    assert client.get(path, headers=headers).json() == original
    target = "/api/reports/" + working["id"]
    saved = client.post(target + "/correction/commit", headers=headers, json=body(working))
    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert result["template"] == working["template"]
    assert result["photos"][0]["digest"] == original["photos"][0]["digest"]
    assert result["payload"]["signatures"]["FIN.02"]["photo_id"] == result["photos"][0]["id"]


def test_new_correction_adopts_layout_once_without_relabeling_history(setup, monkeypatch):
    client, headers, contract, app = setup
    headers = {**headers, "X-Lem-Client-Platform": "windows"}
    rid = make_report(client, headers, contract, closed=True)
    path = "/api/reports/" + rid
    original = client.get(path, headers=headers).json()
    revised = deepcopy(TEMPLATE["sections"])
    moved = revised[0]["items"].pop(0)
    moved["display_code"] = "SITE.42"
    revised[1]["items"].append(moved)
    monkeypatch.setitem(TEMPLATE, "sections", revised)
    working = start((client, headers, contract, app, original))
    assert working["template"]["sections"][1]["items"][-1] == moved
    assert working["payload"]["answers"] == original["payload"]["answers"]
    assert client.get(path, headers=headers).json() == original

    moved["display_code"] = "SITE.43"
    retry = start((client, headers, contract, app, original), new_id=working["id"])
    assert retry["template"] == working["template"]
    assert client.get(path, headers=headers).json() == original


def test_reorder_and_reuse_display_number_preserves_answers_and_media(setup, tmp_path):
    client, headers, contract, app = setup
    rid = make_report(client, headers, contract)
    path = "/api/reports/" + rid
    with app.state.factory() as db:
        stored = db.get(Report, rid)
        stored.template = deepcopy(V10_TEMPLATE)
        db.commit()
    initial = client.get(path, headers=headers).json()
    assert initial["template"] == correction_layout(V10_TEMPLATE, TEMPLATE)
    with app.state.factory() as db:
        assert db.get(Report, rid).template == V10_TEMPLATE  # GET is read-only.

    image = BytesIO()
    Image.new("RGB", (43, 61), "blue").save(image, "PNG")
    pid = str(uuid.uuid4())
    upload = client.put(path + "/photos/" + pid, headers=headers,
                        data={"checkpoint": "SEG.01", "base_revision": "1"},
                        files={"file": ("antes.png", image.getvalue(), "image/png")})
    assert upload.status_code == 200, upload.text
    with app.state.factory() as db:
        stored = db.get(Report, rid)
        # Only the server remembers that this revision has not received its first answers PUT.
        assert stored.template == {
            **initial["template"], "_v10_import": {"revision": 1, "keys": ["CARG.05", "EST.06"]},
        }
        assert client.get(path, headers=headers).json()["template"] == initial["template"]
        # Simulate a published reorganisation. The original question now appears
        # in another section. A different question occupies the former number.
        form = deepcopy(stored.template)
        moved = form["sections"][0]["items"].pop(0)
        assert moved["id"] == "SEG.01"
        moved["display_code"] = "SITE.42"
        form["sections"][1]["items"].append(moved)
        form["sections"][0]["items"].insert(0, {
            "id": "q_000127", "display_code": "SEG.01", "label": "Novo item / New item",
            "kind": "status", "photo_required": True,
        })
        stored.template = form
        db.commit()

    report = client.get(path, headers=headers).json()
    payload = report["payload"]
    note = "Ângela — inspeção João / Field"
    payload["answers"]["SEG.01"] = {"value": "OK", "notes": note}
    payload["answers"]["q_000127"] = {"value": "OK", "notes": "New question"}
    request = {"status": "draft", "payload": payload, "charger_id": report["charger_id"],
               "base_revision": 1, "checklist_version": TEMPLATE["version"]}
    saved = client.put(path, headers=headers, json=request)
    assert saved.status_code == 200, saved.text
    assert client.put(path, headers=headers, json=request).status_code == 409
    assert client.get(path + "/photos/" + pid, headers=headers).content == image.getvalue()
    assert saved.json()["photos"][0]["checkpoint"] == "SEG.01"
    add_signature(client, headers, rid, payload, revision=2)
    request.update(status="closed", base_revision=2)
    rejected = client.put(path, headers=headers, json=request)
    assert rejected.status_code == 422
    assert rejected.json()["detail"]["items"] == ["SEG.01: falta fotografia"]
    payload["answers"]["q_000127"]["value"] = "NA"
    closed = client.put(path, headers=headers, json=request)
    assert closed.status_code == 200, closed.text
    exported = client.get(path + "/bundle", headers=headers)
    assert exported.status_code == 200
    with ZipFile(BytesIO(exported.content)) as archive:
        manifest = json.loads(archive.read(next(n for n in archive.namelist() if n.endswith(".json"))))
        assert rows(manifest["template"])["SEG.01"]["display_code"] == "SITE.42"
        assert manifest["payload"]["answers"]["SEG.01"]["notes"] == note
        assert manifest["payload"]["answers"]["q_000127"]["notes"] == "New question"
        name = manifest["identifier"]
        assert archive.read(f"fotografias/SEG.01/{name}_{pid}.png") == image.getvalue()
        pdf = archive.read(name + ".pdf")
        (tmp_path / "renumbered.pdf").write_bytes(pdf)
        text = " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
        assert "SEG.01 · Novo item / New item" in text
        assert "SITE.42 · Área delimitada de segurança" in text
        assert "Evidência SITE.42" in text and "q_000127" not in text
        assert note in text
