# SPDX-License-Identifier: GPL-3.0-only
"""Reopen the database after real workbook round trips, including failed writes."""

from io import BytesIO
import json
from uuid import uuid4

import openpyxl
from sqlalchemy import select

from app.import_profiles import STATIONS_COLUMNS
from app.importer import contract_workbook, parse
from app.models import Charger, ContractChargerNote, CorrectiveCoverage, Intervention, Photo, Report, Station
from test_contract_edits import stored_rows
from test_interventions import sheet, today
from test_postgres_branding import postgres_setup
from test_stations_055 import close, draft
from test_visit_sync_integrity import backend
from test_work_orders import account
from test_workflow import setup, upload, xlsx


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
