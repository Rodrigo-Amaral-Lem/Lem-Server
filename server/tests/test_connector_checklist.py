# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""Per-connector load tests use the same frozen IDs in validation and PDF exports."""

import json, uuid
from pathlib import Path
from io import BytesIO
import pytest
from pypdf import PdfReader
from app.checklist import for_charger, connector_names
from app.main import TEMPLATE
from app.models import Charger
from test_admin_cli import command
from test_station_catalogue import station_import, station_sheet
from test_workflow import setup, upload, answers, add_signature

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "shared/connector-cases.json").read_text()
)


@pytest.mark.parametrize("case", CASES)
def test_shared_connector_cases(case):
    if case.get("error"):
        with pytest.raises(ValueError):
            connector_names(case["input"])
        return
    generated = for_charger(TEMPLATE, {"connectors": case["input"]})
    assert generated["load_test_connectors"] == case["names"]
    items = next(s["items"] for s in generated["sections"] if s["id"] == "CARG")
    count = max(1, len(case["names"]))
    assert [i["id"] for i in items[count:]] == ["CARG.04", "CARG.05", "CARG.06", "CARG.07"]
    assert [i["id"] for i in items[:count]] == [f"CARG.01.{n:02d}" for n in range(1, count + 1)]
    if "labels" in case:
        assert [i["label"] for i in items[:count]] == case["labels"]


@pytest.mark.parametrize("configuration", ["2 x CCS2 x 2", "2×3x T2", "CCS2 x3 ×2"])
def test_repeated_connector_counts_rejected_on_write_only(configuration):
    assert connector_names(configuration)
    with pytest.raises(ValueError, match="uma só vez"):
        connector_names(configuration, reject_ambiguous=True)


def test_ambiguous_connector_upload_and_legacy_draft(setup):
    client, admin, contract, app = setup
    desktop = {**admin, "X-Lem-Client-Platform": "windows"}
    cid = contract["id"]
    upload(client, admin, cid, True).raise_for_status()
    charger = client.get(f"/api/contracts/{cid}/chargers", headers=admin).json()[0]
    path = f"/api/stations/{charger['station_id']}"
    ambiguous = "2 x CCS2 x 2"
    data = station_sheet(["ID", "Tomadas"], [charger["external_id"], ambiguous])
    mapping = {"sheet": "Stations", "columns": {"external_id": "ID", "connectors": "Tomadas"}}
    preview = station_import(client, desktop, data, mapping=mapping).json()
    assert preview["count"] == 0
    error, = preview["errors"]
    assert error["cell"] == "B2" and "uma só vez" in error["error"]
    assert station_import(client, desktop, data, mapping=mapping, commit=True).status_code == 422
    rejected = client.patch(path, headers=desktop, json={
        "base_updated": charger["station_updated"], "fields": {"connectors": ambiguous},
    })
    assert rejected.status_code == 422 and "uma só vez" in rejected.text
    with pytest.raises(ValueError, match="uma só vez"):
        command(app, ["chargers", "update", cid, charger["id"], "--set", "connectors=" + ambiguous])

    # The historical client expands the prefix once. Each emitted name is already
    # one physical connector, even if its suffix resembles another multiplier.
    with app.state.factory() as db:
        row = db.get(Charger, charger["id"])
        assert row.details == charger["details"]
        row.details = {**row.details, "connectors": ambiguous}
        db.commit()
    rid = str(uuid.uuid4())
    body = {"checklist_version": TEMPLATE["version"], "charger_id": charger["id"], "base_revision": 0,
            "status": "draft", "payload": {"answers": {}}, "load_test_connectors": ["CCS2 x 2"] * 2}
    saved = client.put("/api/reports/" + rid, headers=admin, json=body)
    saved.raise_for_status()
    frozen = saved.json()["template"]
    assert frozen["load_test_connectors"] == body["load_test_connectors"]
    assert [i["id"] for s in frozen["sections"] for i in s["items"] if i["id"].startswith("CARG.01.")] == [
        "CARG.01.01", "CARG.01.02"]
    current = client.get(f"/api/contracts/{cid}/chargers", headers=admin).json()[0]
    client.patch(path, headers=desktop, json={
        "base_updated": current["station_updated"], "fields": {"connectors": "2 x CCS2"},
    }).raise_for_status()
    assert client.get("/api/reports/" + rid, headers=admin).json()["template"] == frozen
    assert client.put("/api/reports/" + str(uuid.uuid4()), headers=admin, json=body).status_code == 409
    body["load_test_connectors"] = ["CCS", "CCS2"]
    client.put("/api/reports/" + str(uuid.uuid4()), headers=admin, json=body).raise_for_status()


def test_connector_tests_validate_independently_and_export_frozen_labels(setup):
    c, h, contract, app = setup
    upload(c, h, contract["id"], True)
    charger = c.get(f"/api/contracts/{contract['id']}/chargers", headers=h).json()[0]
    with app.state.factory() as db:
        row = db.get(Charger, charger["id"])
        row.details = {**row.details, "connectors": "CCS, CCS2", "postal_code": "1000-001 Lisboa"}
        db.commit()
    rid = str(uuid.uuid4())
    path = "/api/reports/" + rid
    payload = answers()
    payload.pop("CARG.01.01")
    payload["CARG.01.01"] = {"value": "OK", "notes": ""}
    body = dict(checklist_version=TEMPLATE["version"],
        charger_id=charger["id"],
        base_revision=0,
        status="draft",
        payload={"answers": payload},
        load_test_connectors=["CCS", "CCS2"],
    )
    r = c.put(path, headers=h, json=body)
    assert r.status_code == 200, r.text
    frozen = r.json()["template"]
    assert frozen["load_test_connectors"] == ["CCS2", "CCS2"]
    add_signature(c, h, rid, body["payload"])
    rejected = c.put(path, headers=h, json={**body, "base_revision": 1, "status": "closed"})
    assert rejected.status_code == 422 and "CARG.01.02" in rejected.text
    payload["CARG.01.02"] = {"value": "NOK", "notes": ""}
    assert (
        c.put(path, headers=h, json={**body, "base_revision": 1, "status": "closed"}).status_code
        == 422
    )
    payload["CARG.01.02"]["notes"] = "Segundo conector sem iniciar carga."
    from PIL import Image
    buf = BytesIO(); Image.new("RGB", (40, 30), "cyan").save(buf, format="PNG")
    for checkpoint in ("CARG.01.01", "CARG.01.02"):
        photo = c.put(path + "/photos/" + str(uuid.uuid4()), headers=h,
            data={"checkpoint":checkpoint, "base_revision":"1"},
            files={"file":("connector.png",buf.getvalue(),"image/png")})
        assert photo.status_code == 200, photo.text
    closed = c.put(path, headers=h, json={**body, "base_revision": 1, "status": "closed"})
    assert closed.status_code == 200, closed.text
    data = c.get(path + "/pdf", headers=h).content
    text = " ".join(p.extract_text() for p in PdfReader(BytesIO(data)).pages)
    assert "CCS2 #1" in text and "CCS2 #2" in text and "Segundo conector" in text
    assert "Código postal" in text and "1000-001 Lisboa" in text
    with app.state.factory() as db:
        row = db.get(Charger, charger["id"])
        row.details = {**row.details, "connectors": "Mennekes Type 2"}
        db.commit()
    assert c.get(path, headers=h).json()["template"] == frozen
    mismatch = c.put("/api/reports/" + str(uuid.uuid4()), headers=h, json=body)
    assert mismatch.status_code == 409
    body["load_test_connectors"] = ["Mennekes Type 2"]
    body["payload"] = {"answers": {"CARG.01.01": {"value": "OK"}}}
    single = c.put("/api/reports/" + str(uuid.uuid4()), headers=h, json=body)
    assert single.status_code == 200, single.text
    group = next(s for s in single.json()["template"]["sections"] if s["id"] == "CARG")
    assert group["items"][0]["label"] == "Teste de carga do conector AC Type 2"
    # Removed fixed AC/CCS/CHAdeMO checkpoint IDs are no longer accepted.
    bad = {**body, "payload": {"answers": {"CARG.02": {"value": "OK"}}}}
    assert c.put("/api/reports/" + str(uuid.uuid4()), headers=h, json=bad).status_code == 422


@pytest.mark.parametrize('name', ['Mennekes Type 2', 'AC Type 2'])
def test_import_connector_name_and_old_client_alias_remain_compatible(setup, name):
    import openpyxl
    c, h, contract, app = setup
    workbook = openpyxl.Workbook()
    workbook.active.append(['ID', 'Conectores'])
    workbook.active.append(['AC-001', '2x ' + name])
    data = BytesIO(); workbook.save(data)
    mapping = {'sheet': workbook.active.title, 'header_row': 1,
               'columns': {'external_id': 'ID', 'connectors': 'Conectores'}}
    for commit in ('false', 'true'):
        response = c.post(f'/api/contracts/{contract["id"]}/import', headers=h,
                          files={'file': ('connectors.xlsx', data.getvalue())},
                          data={'mapping': json.dumps(mapping), 'commit': commit})
        assert response.status_code == 200, response.text
    charger = c.get(f'/api/contracts/{contract["id"]}/chargers', headers=h).json()[0]
    assert charger['details']['connectors'] == '2x AC Type 2'
    assert charger['details']['source']['Conectores'] == '2x ' + name
    for client_name in ('Mennekes Type 2', 'AC Type 2'):
        response = c.put('/api/reports/' + str(uuid.uuid4()), headers=h, json={
            'charger_id': charger['id'], 'base_revision': 0, 'checklist_version': TEMPLATE['version'],
            'status': 'draft', 'payload': {'answers': {}}, 'load_test_connectors': [client_name] * 2})
        assert response.status_code == 200, response.text
        assert response.json()['template']['load_test_connectors'] == ['AC Type 2'] * 2
