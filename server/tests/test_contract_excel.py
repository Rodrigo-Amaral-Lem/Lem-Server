# SPDX-License-Identifier: GPL-3.0-only
"""Reopen the database after real workbook round trips, including failed writes."""

from datetime import timedelta
from io import BytesIO
import json
from urllib.parse import quote
from uuid import UUID, uuid4

import openpyxl
import pytest
from sqlalchemy import select

from app import contract_trash
from app.import_profiles import STATIONS_COLUMNS
from app.importer import analyse, contract_workbook, parse
from app.models import (
    Charger, ContractChargerNote, CorrectiveCoverage, CorrectiveCreationReceipt,
    DataMigration, ImportBatch, Intervention, Photo, Report, Station, StationImportBatch,
    migrate_station_power,
)
from test_contract_edits import stored_rows
from test_interventions import import_contract, sheet, today
from test_postgres_branding import postgres_setup
from test_stations_055 import close, draft
from test_visit_sync_integrity import backend
from test_work_orders import account
from test_workflow import MAPPING, setup, upload, xlsx


def save(book):
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def read(client, headers, root):
    response = client.get(root + "/ids.xlsx", headers=headers)
    response.raise_for_status()
    assert response.headers["content-disposition"].endswith('.xlsx"')
    return openpyxl.load_workbook(BytesIO(response.content))


def send(client, headers, root, data, *, commit=False, operation=None, **options):
    fields = {"commit": commit, "mapping": json.dumps({"sheet": "Stations", **options})}
    if operation:
        fields["operation_id"] = operation
    return client.post(root + "/import", headers=headers, data=fields, files={"file": ("São João.xlsx", data)})


def catalogue(app):
    with app.state.factory() as db:
        return {s.external_id: (s.id, s.details, s.updated) for s in db.scalars(select(Station))}


def test_import_profile_with_slash_in_company_name(setup):
    client, admin, _, _ = setup
    company = "Âncora / North & Ação"
    created = client.post("/api/contracts", headers=admin, json={
        "company": company, "year": 2026, "semester": 2, "kind": "TRE",
    })
    created.raise_for_status()
    # The client requests this profile after analysing a workbook, even on first import.
    path = f"/api/companies/{quote(company, safe='')}/import-profile"
    assert client.get(path, headers=admin).json() == {}
    upload(client, admin, created.json()["id"], True).raise_for_status()
    assert client.get(path, headers=admin).json() == MAPPING
    assert client.get("/api/companies/North/import-profile", headers=admin).json() == {}
    _, tech = account(client, admin, "field")
    assert client.get(path, headers=tech).status_code == 403


def test_analysis_keeps_all_headers_for_custom_and_sparse_workbooks():
    # The desktop builds custom mappings from the first row of the sample.
    book = openpyxl.Workbook()
    labels = ["ID", *(f"Campo {i}" for i in range(254)), "Área"]
    book.active.append(labels)
    assert analyse(save(book))["sheets"][0]["sample"][0] == labels

    # The ID manager instead sends the recommended mapping for a sparse export.
    fields = {f"extra.Field {i}": str(i) for i in range(239)}
    fields["extra.Área"] = "São João · North gate"
    data = contract_workbook([("0001", fields, "")], include_notes=True)
    mapping = analyse(data)["sheets"][0]["recommended_mapping"]
    result = parse(data, mapping)
    assert not result["errors"]
    row, = result["records"]
    assert row["details"]["extra.Área"] == fields["extra.Área"]


def test_streaming_export_round_trips_more_than_7812_rows():
    # Counting 256 padded cells per row used to reject a narrow table at this size.
    rows = [(f"{index:05}", {"operator": "Âncora · North"}, "") for index in range(8000)]
    data = contract_workbook(rows, include_notes=True)
    parsed = parse(data, {"sheet": "Stations"})
    assert parsed["errors"] == [] and parsed["count"] == len(rows)
    assert parsed["records"][-1]["external_id"] == "07999"


def test_stations_export_edit_partial_reimport_preserves_work(backend):
    client, admin, contract, app = backend
    root = "/api/contracts/" + contract["id"]
    user, tech = account(client, admin, "field")
    client.put(f"{root}/users/{user}", headers=admin).raise_for_status()
    book = openpyxl.Workbook()
    book.active.title = "Stations"
    labels = [label for _, _, label, _ in STATIONS_COLUMNS] + ["Operador atual", "Notas"]
    book.active.append(labels)
    for identifier in ("0001", "0002", "0003"):
        book.active.append([identifier, "Praça Âncora North", "001", "40,2", "-8.2", "Centro", "00007",
                            "", "00049", "Marca", "AC", "22", "0", "CCS2", "Antes", "Ação\nCheck access"])
    send(client, admin, root, save(book), commit=True).raise_for_status()
    first, second, _ = client.get(root + "/chargers", headers=admin).json()
    rid, body, _ = draft(client, tech, first)
    close(client, tech, rid, body).raise_for_status()
    draft(client, tech, second)
    linked = Charger, ContractChargerNote, Photo, Report
    original = stored_rows(app, *linked)
    assert all(original.values())
    before = catalogue(app)
    assert client.get(root + "/ids.xlsx", headers=tech).status_code == 403
    exported = read(client, admin, root)
    tab = exported.active
    assert [cell.value for cell in tab[1]] == labels
    assert tab["A2"].value == "0001" and tab["I2"].value == "00049"
    assert tab["P2"].value == "Ação\nCheck access"
    tab["B2"] = "Estação Sul · South"
    tab["O3"] = "Other operator"
    tab.delete_rows(4)
    edited = save(exported)
    operator = "Âncora Charging · São João"
    preview = send(client, admin, root, edited, current_operator=operator).json()
    assert [row["details"]["operator"] for row in preview["records"]] == [operator] * 2
    assert catalogue(app) == before
    for _ in range(2):
        response = send(client, admin, root, edited, current_operator=operator, commit=True,
                        operation=preview["operation_id"])
        assert response.json() == {"created": 0, "updated": 2}
    after = catalogue(app)
    assert after["0001"][1]["address"] == "Estação Sul · South"
    assert all(after[k][0] == before[k][0] and after[k][1]["operator"] == operator for k in ("0001", "0002"))
    assert after["0003"] == before["0003"]
    assert stored_rows(app, *linked) == original
    assert "current_operator" not in client.get("/api/companies/Galp/import-profile", headers=admin).json()
    assert send(client, admin, root, edited, commit=True, current_operator="Other",
                operation=preview["operation_id"]).status_code == 409


def test_corrective_partial_import_and_original_id_list(backend, today):
    client, admin, contract, app = backend
    upload(client, admin, contract["id"], True, xlsx(("007", "Ação", "Sul", "West"))).raise_for_status()
    user, tech = account(client, admin, "field")
    cid = str(uuid4())
    root = "/api/corrective-contracts/" + cid
    fields = dict(company="Âncora", name="Field", start=today.isoformat(), end="2028-12-31",
                  current_operator="Inicial")
    client.put(root, headers=admin, data=fields, files={"file": ("ids.xlsx", sheet([7, "Ação", "Sul"]))}).raise_for_status()
    before = catalogue(app)
    assert all(before[key][1]["operator"] == "Inicial" for key in ("007", "Ação", "Sul"))
    assert "operator" not in before["West"][1]
    job = str(uuid4())
    client.put(f"/api/interventions/{job}", headers=admin, json={
        "kind": "corrective", "station_id": before["007"][0], "contract_id": cid, "technician": user,
    }).raise_for_status()
    draft(client, tech, {"id": job})
    linked = CorrectiveCoverage, Intervention, Charger, Report
    original = stored_rows(app, *linked)
    assert client.get(root + "/ids.xlsx", headers=tech).status_code == 403
    book = read(client, admin, root)
    tab = book.active
    assert tab["A1"].value == "ID" and tab["A2"].value == "007"
    assert "Notas" not in [cell.value for cell in tab[1]]
    tab["B2"] = "Rua São João · North"
    tab.delete_rows(4)
    edited = save(book)
    assert send(client, tech, root, edited, commit=True).status_code == 403
    operator = "Âncora · Charging"
    preview = send(client, admin, root, edited, current_operator=operator).json()
    assert preview["count"] == 2 and not preview["errors"]
    assert catalogue(app) == before
    op = preview["operation_id"]
    response = send(client, admin, root, edited, current_operator=operator, commit=True, operation=op)
    assert response.json() == {"created": 0, "updated": 2}
    after = catalogue(app)
    assert after["Sul"] == before["Sul"]
    assert after["007"][1]["address"] == "Rua São João · North"
    assert after["007"][1]["operator"] == after["Ação"][1]["operator"] == operator
    assert stored_rows(app, *linked) == original
    bad = send(client, admin, root, sheet(["007", "Unknown"]), ids_only=True, commit=True, current_operator="Bad")
    assert bad.status_code == 422 and catalogue(app) == after
    added = send(client, admin, root, sheet([7, "West"]), ids_only=True, commit=True, current_operator="Novo")
    assert added.json() == {"created": 1, "updated": 1}
    send(client, admin, root, edited, current_operator=operator, commit=True, operation=op).raise_for_status()
    assert catalogue(app)["007"][1]["operator"] == catalogue(app)["West"][1]["operator"] == "Novo"
    assert len(client.get(root + "/members", headers=admin).json()) == 4


def test_literal_cells_invalid_rows_and_new_ids(backend):
    client, admin, contract, app = backend
    root = "/api/contracts/" + contract["id"]
    upload(client, admin, contract["id"], True, xlsx(("001", "002"))).raise_for_status()
    with app.state.factory() as db:
        station = db.scalar(select(Station).where(Station.external_id == "001"))
        station.details = {**station.details, "extra.Access": "=1+2", "operator": "Âncora"}
        db.commit()
    book = read(client, admin, root)
    tab = book.active
    assert tab["Q2"].value == "=1+2" and tab["Q2"].data_type == "s"
    before = catalogue(app)
    tab["A3"] = "001"
    assert send(client, admin, root, save(book), commit=True, current_operator="Other").status_code == 422
    assert catalogue(app) == before
    tab["A3"] = "003"
    result = send(client, admin, root, save(book), commit=True, current_operator="  ")
    assert result.json() == {"created": 1, "updated": 1}
    after = catalogue(app)
    assert after["001"][1]["operator"] == "Âncora" and after["001"][1]["extra.Access"] == "=1+2"
    assert after["002"] == before["002"] and "003" in after


@pytest.mark.parametrize("target", ["address", "notes", "catalogue", "corrective"])
def test_preview_rejects_later_edits_before_writing_any_row(backend, today, target):
    client, admin, contract, app = backend
    desktop = {**admin, "X-Lem-Client-Platform": "windows"}
    upload(client, admin, contract["id"], True, xlsx(("001", "002"))).raise_for_status()
    root = "/api/contracts/" + contract["id"]
    _, second = client.get(root + "/chargers", headers=admin).json()
    data = save(read(client, admin, root))
    if target == "catalogue":
        root = "/api/stations"
    elif target == "corrective":
        created = import_contract(client, admin, ["001"])
        root = "/api/corrective-contracts/" + created.json()["id"]
    options = dict(current_operator="Âncora · North")
    op = send(client, desktop, root, data, **options).json()["operation_id"]
    assert UUID(op).version == 8
    assert send(client, desktop, root, data, **options).json()["operation_id"] != op
    if target == "notes":
        client.put(f"{root}/chargers/{second['id']}/notes", headers=admin, json={
            "base_revision": 0, "notes": "Atenção, portão B · South",
        }).raise_for_status()
    else:
        client.patch("/api/stations/" + second["station_id"], headers=desktop, json={
            "base_updated": second["station_updated"], "fields": {"address": "Praça Nova · South"},
        }).raise_for_status()
    tables = Station, Charger, ContractChargerNote, CorrectiveCoverage, ImportBatch, StationImportBatch
    before = stored_rows(app, *tables)
    stale = send(client, desktop, root, data, commit=True, operation=op, **options)
    assert stale.status_code == 409 and "pré-visualização" in stale.json()["detail"]
    assert stored_rows(app, *tables) == before
    fresh = send(client, desktop, root, data, **options).json()["operation_id"]
    send(client, desktop, root, data, commit=True, operation=fresh, **options).raise_for_status()
    assert catalogue(app)["002"][1]["operator"] == options["current_operator"]


def test_preview_allows_unmapped_edits_and_rejects_changed_input(backend):
    client, admin, contract, app = backend
    root = "/api/contracts/" + contract["id"]
    upload(client, admin, contract["id"], True, xlsx(("001",))).raise_for_status()
    charger, = client.get(root + "/chargers", headers=admin).json()
    book = openpyxl.Workbook()
    book.active.title = "Stations"
    book.active.append(["ID", "Operador"])
    book.active.append(["001", "Âncora · North"])
    data = save(book)
    columns = {"external_id": "ID", "operator": "Operador"}
    op = send(client, admin, root, data, columns=columns).json()["operation_id"]
    notes = root + "/chargers/" + charger["id"] + "/notes"
    client.put(notes, headers=admin, json={"base_revision": 0, "notes": "Entrada B"}).raise_for_status()
    desktop = {**admin, "X-Lem-Client-Platform": "windows"}
    client.patch("/api/stations/" + charger["station_id"], headers=desktop, json={
        "base_updated": charger["station_updated"], "fields": {"address": "Praça Nova"},
    }).raise_for_status()
    fields = dict(columns=columns, operation=op, commit=True)
    assert send(client, admin, root, data, current_operator="Other", **fields).status_code == 409
    book.active["B2"] = "Other"
    assert send(client, admin, root, save(book), **fields).status_code == 409
    send(client, admin, root, data, **fields).raise_for_status()
    details = catalogue(app)["001"][1]
    assert details["address"] == "Praça Nova" and details["operator"] == "Âncora · North"
    assert client.get(notes, headers=admin).json()["contract_notes"] == "Entrada B"
    # Pre-upgrade previews and direct clients supplied ordinary UUIDs.
    send(client, admin, root, data, **{**fields, "operation": str(uuid4())}).raise_for_status()


def test_corrective_creation_receipt_uses_original_excel_and_operator(backend, today):
    client, admin, contract, app = backend
    upload(client, admin, contract["id"], True, xlsx(("001",))).raise_for_status()
    book = read(client, admin, "/api/contracts/" + contract["id"])
    book.active["B2"] = "Praça · South"
    data = save(book)
    cid = str(uuid4())
    root = "/api/corrective-contracts/" + cid

    def create(content, operator="A"):
        fields = dict(company="Âncora", name="Field", start=today.isoformat(), end="2028-12-31",
                      current_operator=operator)
        return client.put(root, headers=admin, data=fields, files={"file": ("IDs.xlsx", content)})

    first = create(data)
    first.raise_for_status()
    send(client, admin, root, sheet(["001"]), ids_only=True, current_operator="B", commit=True).raise_for_status()
    before = catalogue(app)
    assert before["001"][1]["operator"] == "B"
    assert create(save(book)).json() == first.json()
    assert create(data, "B").status_code == 409
    book.active["B2"] = "Praça · North"
    assert create(save(book)).status_code == 409
    assert catalogue(app) == before
    # Existing deployments have no record of the operator or workbook.
    with app.state.factory.begin() as db:
        db.delete(db.get(CorrectiveCreationReceipt, cid))
    assert create(data).status_code == 409
    assert create(sheet(["001"]), "").json() == first.json()
    assert catalogue(app) == before


@pytest.mark.parametrize("linked_job", [False, True])
def test_expired_coverage_reimport_invalidates_old_removal(backend, today, linked_job):
    client, admin, contract, app = backend
    upload(client, admin, contract["id"], True, xlsx(("001", "002"))).raise_for_status()
    cid = import_contract(client, admin, ["002"]).json()["id"]
    root = "/api/corrective-contracts/" + cid
    member, = client.get(root + "/members", headers=admin).json()
    path = root + "/members/" + member["id"]
    user, tech = account(client, admin, "field")

    def assign():
        job = str(uuid4())
        client.put("/api/interventions/" + job, headers=admin, json={
            "kind": "corrective", "station_id": member["id"], "contract_id": cid, "technician": user,
        }).raise_for_status()
        return job

    if linked_job:
        assign()
    data = sheet(["001", None, "002"])
    old_preview = send(client, admin, root, data, ids_only=True).json()["operation_id"]
    previous = {"membership_revision": member["membership_revision"]}
    client.delete(path, headers=admin, params=previous).raise_for_status()
    preview = send(client, admin, root, data, ids_only=True).json()
    assert preview["count"] == 1 and preview["records"][0]["external_id"] == "001"
    error, = preview["errors"]
    assert error["row"] == 3 and error["id"] == "002" and "Recuperar" in error["error"]
    assert send(client, admin, root, data, ids_only=True, commit=True, operation=old_preview).status_code == 409
    assert send(client, admin, root, data, ids_only=True, commit=True).status_code == 409
    assert len(client.get(root + "/members", headers=admin).json()) == 1
    exported = read(client, admin, "/api/contracts/" + contract["id"])
    exported.active.insert_rows(3)
    preview = send(client, admin, root, save(exported)).json()
    assert preview["errors"][0]["row"] == 4 and preview["count"] == 1
    exported.active["D2"] = "Invalid latitude"
    mixed = send(client, admin, root, save(exported)).json()
    assert mixed["count"] == 0 and {err["row"] for err in mixed["errors"]} == {2, 4}

    after = contract_trash.utc_now() + timedelta(days=15)
    assert contract_trash.purge_expired(app.state.factory, after) == int(linked_job)
    contract_trash.purge_memberships(app.state.factory, after)
    new_data = sheet(["002"])
    fresh = send(client, admin, root, new_data, ids_only=True).json()
    send(client, admin, root, new_data, ids_only=True, commit=True, operation=fresh["operation_id"]).raise_for_status()
    current, = client.get(root + "/members", headers=admin).json()
    assert current["membership_revision"] == previous["membership_revision"] + 1
    job = assign()
    assert client.delete(path, headers=admin, params=previous).status_code == 409
    assert job in {entry["id"] for entry in client.get("/api/contracts", headers=tech).json()}


def test_legacy_power_keeps_the_number_and_original_report(backend):
    client, admin, contract, app = backend
    upload(client, admin, contract["id"], True, xlsx(["Âncora North"])).raise_for_status()
    root = "/api/contracts/" + contract["id"]
    member, = client.get(root + "/chargers", headers=admin).json()
    factory = app.state.factory
    with factory.begin() as db:
        station = db.get(Station, member["station_id"])
        station.details = {**station.details, "power": "41,5 KW", "power_limit": "0kW",
                           "extra.Potência (kW)": "60 KW", "extra.Potência (kVA)": "70",
                           "extra.Power limit (kW)": "30,5", "extra.Model": "Âncora AC 80 kW",
                           "power_unit": "kW", "model": "Âncora AC · Field"}
        db.delete(db.get(DataMigration, "station-power-kva-v1"))

    rid, body, _ = draft(client, admin, member)
    close(client, admin, rid, body).raise_for_status()
    original = stored_rows(app, Report, Photo)
    with factory() as db:
        assert db.get(Report, rid).snapshot["charger"]["power_unit"] == "kW"
        previous = db.get(Station, member["station_id"]).updated

    migrate_station_power(factory.kw["bind"])
    corrected = stored_rows(app, Station)
    migrate_station_power(factory.kw["bind"])
    assert stored_rows(app, Station) == corrected
    assert stored_rows(app, Report, Photo) == original

    updated, = client.get(root + "/chargers", headers=admin).json()
    assert updated["station_updated"] != previous
    report = client.get("/api/reports/" + rid, headers=admin).json()
    for data in (updated["details"], report["snapshot"]["charger"]):
        assert data["power"] == "41,5" and data["power_limit"] == "0"
        assert data["power_unit"] == "kVA"
        assert data["model"] == "Âncora AC · Field"
        assert data["extra.Model"] == "Âncora AC 80 kW"
        assert data["extra.Potência (kVA)"] == "70" and data["extra.Potência (kVA) · 2"] == "60"
        assert data["extra.Power limit (kVA)"] == "30,5"
        assert "extra.Potência (kW)" not in data
    exported = read(client, admin, root)
    assert exported.active["L2"].value == "41,5"
    assert exported.active["M2"].value == "0"
    headers, values = exported.active.values
    cells = dict(zip(headers, values, strict=True))
    assert not any("kW" in header for header in headers)
    assert cells["extra.Potência (kVA) · 2"] == "60"
    assert cells["extra.Potência (kVA)"] == "70" and cells["extra.Power limit (kVA)"] == "30,5"
    assert stored_rows(app, Report, Photo) == original
