# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote
from zipfile import ZipFile
import json
import uuid
from copy import deepcopy

import pytest
from pypdf import PdfReader
from app.main import TEMPLATE
from app.models import Charger, Report, User
from app.report_naming import EVIDENCE_EXTENSIONS, report_identifier, component, content_disposition
from test_workflow import setup, upload, answers, add_signature

CASES = json.loads((Path(__file__).parents[2] / "shared/report-naming-cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_shared_report_names(case):
    assert report_identifier(case["report"]) == case["expected"]


def test_bounded_unicode_names_and_header():
    assert component("🚗" * 100, "fallback", 73) == "🚗" * 18
    report = {"status": "closed", "finished": "2026-11-16T17:35:08Z", "snapshot": {
        "charger": {"external_id": "🚗" * 100}, "contract": {"name": "á" * 200}}}
    name = report_identifier(report)
    assert len((name + ".pdf").encode("utf-8")) < 255
    header = content_disposition(name, "pdf")
    assert header.isascii() and "\r" not in header and "\n" not in header
    assert unquote(header.split("filename*=UTF-8''")[1]) == name + ".pdf"


def test_current_exports_refresh_identity_without_rewriting_closed_report(setup):
    client, headers, contract, app = setup
    assert upload(client, headers, contract["id"], True).status_code == 200
    catalogue_url = f'/api/contracts/{contract["id"]}/chargers'
    charger = client.get(catalogue_url, headers=headers).json()[0]
    rid = str(uuid.uuid4())
    url = f"/api/reports/{rid}"
    payload = {"answers": answers(), "started": "2026-07-01T22:05:06Z", "finished": "2026-07-01T23:05:06Z"}
    payload["answers"]["EST.15"] = {"value": "NA", "notes": "Sem POS", "suggested_notes": "Sem POS"}
    payload["answers"]["EST.18"] = {"value": "", "notes": "POS referido pelo técnico"}
    body = {"checklist_version": TEMPLATE["version"], "charger_id": charger["id"],
            "status": "draft", "base_revision": 0, "payload": payload}
    draft = client.put(url, headers=headers, json=body)
    assert draft.status_code == 200, draft.text
    expected = charger["external_id"] + "_" + component(contract["name"], "Contrato", 112)
    assert draft.json()["identifier"] == expected
    add_signature(client, headers, rid, payload)
    closed = client.put(url, headers=headers, json={**body, "base_revision": 1, "status": "closed"})
    assert closed.status_code == 200, closed.text
    document = closed.json()
    assert document["identifier"] == expected and document["id"] == rid
    # Edit the catalogue after closure. The original, its links and numbered
    # revisions must remain available even when both public names change.
    root = f'/api/contracts/{contract["id"]}'
    previous = dict(company="Galp", year=2026, semester=1, kind="TRE")
    change = dict(company="Âncora", year=2027, semester=2, kind="Field", previous=previous)
    renamed = client.put(root + "/details", headers=headers, json=change)
    renamed.raise_for_status()
    name = renamed.json()["name"]
    client.put(root + "/presentation", headers=headers, json={
        "base_revision": 0, "issuer": "CSMTEC", "client_logos": [],
    }).raise_for_status()
    details = dict(address="Praça São João / Field Road", postal_code="4400-321", manufacturer="Fábrica",
                   model="Fast 90", serial="DC-003", power="90", power_limit=0, connectors="CCS2",
                   latitude="40.223806", longitude="-8.057222", region="Centro", energy_supply="Rede")
    with app.state.factory() as db:
        member = db.get(Charger, charger["id"])
        member.external_id = member.station.external_id = "NEW-002"
        member.details = details  # CPE was cleared and must not reappear.
        saved = db.get(Report, rid)
        db.get(User, saved.owner_id).name = "José / Field team"
        schema = deepcopy(saved.template)
        old_item = next(item for section in schema["sections"] for item in section["items"] if item["id"] == "EST.15")
        old_item["label"] = old_item["label"].replace("(TPM)", "(POS)")
        saved.template = schema
        db.commit()
    members = client.get(catalogue_url, headers=headers).json()
    summary = next(row for row in members if row["id"] == charger["id"])["reports"][0]
    assert summary["id"] == rid and summary["identifier"] == expected
    assert summary["finished"] == document["finished"]
    saved_doc = client.get(url, headers=headers).json()
    assert saved_doc["identifier"] == expected and saved_doc["template"] == schema
    assert saved_doc["payload"]["answers"]["EST.15"] == payload["answers"]["EST.15"]
    photo = document["photos"][0]
    ext = EVIDENCE_EXTENSIONS[photo["mime"]]
    evidence = client.get(f'{url}/photos/{photo["id"]}', headers=headers)
    evidence_name = f'{expected}_{photo["id"]}.{ext}'
    assert evidence.status_code == 200 and evidence.headers["content-disposition"].startswith("inline;")
    assert unquote(evidence.headers["content-disposition"].split("filename*=UTF-8''")[1]) == evidence_name
    assert saved_doc["snapshot"] == document["snapshot"]
    original = client.get(url + "/revisions/1/pdf", headers=headers)
    original.raise_for_status()
    assert PdfReader(BytesIO(original.content)).metadata.title == expected

    expected = "NEW-002_" + name
    evidence_name = f'{expected}_{photo["id"]}.{ext}'
    for kind, extension in (("pdf", "pdf"), ("bundle", "zip")):
        result = client.get(url + "/" + kind, headers=headers)
        assert result.status_code == 200, result.text[:100]
        assert unquote(result.headers["content-disposition"].split("filename*=UTF-8''")[1]) == expected + "." + extension
        if kind == "bundle":
            with ZipFile(BytesIO(result.content)) as archive:
                assert [name for name in archive.namelist() if name.endswith(".pdf")] == [expected + ".pdf"]
                exported = json.loads(archive.read(expected + ".json"))
                assert exported["identifier"] == expected and exported["id"] == rid
                assert exported["revision"] == document["revision"]
                assert exported["payload"] == document["payload"]
                assert exported["snapshot"]["contract"]["name"] == name
                assert exported["snapshot"]["charger"] == {
                    **details, "power_unit": "kVA", "external_id": "NEW-002", "station_id": charger["station_id"],
                }
                assert archive.read(f'fotografias/{photo["checkpoint"]}/{evidence_name}') == evidence.content
                pdf = archive.read(expected + ".pdf")
        else:
            pdf = result.content
        reader = PdfReader(BytesIO(pdf))
        assert reader.metadata.title == expected
        text = " ".join(page.extract_text() for page in reader.pages)
        assert expected in text.replace("\n", "")
        cover = " ".join(reader.pages[0].extract_text().split())
        for value in ("CSMTEC", name, "Cliente Âncora", "NEW-002", "José / Field team", "FECHADO",
                      "90 kVA", "0 kVA", "01-07-2026 23:05:06", "02-07-2026 00:05:06",
                      f'{expected} / {document["revision"]}', *details.values()):
            assert str(value) in cover
        assert contract["name"] not in cover and "PT0002000000000000AA" not in cover
        assert "(TPM)" in text and "Sem TPM" in text
        assert "POS referido pelo técnico" in text
    assert client.get(url, headers=headers).json()["snapshot"] == document["snapshot"]
    identity = client.get(url + "?include_identity=true", headers=headers).json()["export_identity"]
    assert identity["contract"]["name"] == name
    assert identity["charger"] == exported["snapshot"]["charger"]
    pending = client.get(root + "/presentation", headers=headers, params={
        "include_identity": True, "charger_id": charger["id"],
    }).json()
    assert pending["export_identity"] == identity
    other = client.post("/api/contracts", headers=headers, json=previous).json()
    denied = client.get(f'/api/contracts/{other["id"]}/presentation', headers=headers,
                        params={"include_identity": True, "charger_id": charger["id"]})
    assert denied.status_code == 404
