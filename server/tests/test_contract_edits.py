# SPDX-License-Identifier: GPL-3.0-only
"""Contract edits must keep the same database identity and the work attached to it."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.main import PreventiveContractEdit
from app.models import (
    Assignment, Audit, Charger, Contract, ContractBranding, ContractChargerNote,
    ContractReportStyle, ContractTrash, CorrectiveContract, CorrectiveCoverage,
    DetachedCharger, ImportBatch, Intervention, Photo, RemovedCharger, Report,
    Station, WorkAssignee, WorkItem, WorkOrder,
)
from test_contract_trash import trash
from test_interventions import import_contract, today
from test_postgres_branding import postgres_setup
from test_report_styles import put as set_presentation
from test_stations_055 import close, draft, shared
from test_visit_sync_integrity import backend
from test_work_orders import account
from test_workflow import setup, upload, xlsx


def test_name_fields_preserve_accents_and_punctuation_after_trimming():
    previous = dict(company="Galp", year=2026, semester=2, kind="TRE_Lidl")
    edit = PreventiveContractEdit(
        company="  Âncora São João North  ", year=2026, semester=2,
        kind=" O&M_SLA_Lidl ", previous=previous,
    )
    assert edit.company == "Âncora São João North"
    assert edit.kind == "O&M_SLA_Lidl"
    assert edit.previous.model_dump() == previous


@pytest.mark.parametrize("missing", ["company", "year", "semester", "kind"])
def test_edit_requires_all_original_fields_for_conflict_detection(missing):
    values = dict(company="Galp", year=2026, semester=2, kind="TRE_Lidl")
    previous = {key: value for key, value in values.items() if key != missing}
    with pytest.raises(ValidationError) as error:
        PreventiveContractEdit(**values, previous=previous)
    assert error.value.errors()[0]["loc"] == ("previous", missing)


def catalogue_entry(client, headers, cid):
    response = client.get("/api/contracts", headers=headers)
    response.raise_for_status()
    entry, = [row for row in response.json() if row["id"] == cid]
    return entry


def details(entry):
    return {key: entry[key] for key in ("company", "year", "semester", "kind")}


def stored_rows(app, *models):
    # Reopen the session after the request so uncommitted ORM values cannot pass.
    # Each test has a private database or schema, including the other contract.
    with app.state.factory() as db:
        return {
            model.__tablename__: db.execute(
                select(model.__table__).order_by(*model.__table__.primary_key)
            ).mappings().all()
            for model in models
        }


def test_rename_keeps_reports_evidence_and_planned_work(backend, today):
    client, admin, _, app = backend
    previous = dict(company="Galp", year=2026, semester=2, kind="TRE_Lidl")
    created = client.post("/api/contracts", headers=admin, json=previous)
    created.raise_for_status()
    cid = created.json()["id"]
    root = f"/api/contracts/{cid}"
    uid, tech = account(client, admin, "field")
    client.put(f"{root}/users/{uid}", headers=admin).raise_for_status()
    upload(client, admin, cid, True, xlsx(("A-01", "B-02", "C-03"))).raise_for_status()
    set_presentation(client, admin, cid, logos=["Galp"]).raise_for_status()
    first, second, third = client.get(root + "/chargers", headers=admin).json()
    client.put(f"{root}/chargers/{first['id']}/notes", headers=admin, json={
        "base_revision": 0, "notes": "Âncora, ligação à rede. Check access.",
    }).raise_for_status()
    closed_id, body, _ = draft(client, tech, first)
    close(client, tech, closed_id, body).raise_for_status()
    draft_id, _, _ = draft(client, tech, second)
    oid = str(uuid4())
    client.put(f"/api/work-orders/{oid}", headers=admin, json={
        "id": oid, "revision": 0, "start": today.isoformat(), "due": today.isoformat(),
        "technicians": [uid], "targets": [third["id"]],
    }).raise_for_status()

    linked = (Assignment, Charger, Station, ContractChargerNote, ImportBatch, ContractBranding,
              ContractReportStyle, Report, Photo, WorkOrder, WorkItem, WorkAssignee)
    before = stored_rows(app, *linked)
    for table, rows in before.items():
        assert rows, f"Missing test data in {table}"
    original = catalogue_entry(client, tech, cid)
    assert original["name"] == "2026_2ºS_Galp_TRE_Lidl"
    change = {**previous, "kind": "O&M_SLA_Lidl", "previous": previous}
    expected = "2026_2ºS_Galp_O&M_SLA_Lidl"
    for _ in range(2):  # The first response may have been lost.
        saved = client.put(root + "/details", headers=admin, json=change)
        saved.raise_for_status()
        assert saved.json() == {"id": cid, "name": expected}
        assert catalogue_entry(client, tech, cid) == {**original, "name": expected, "kind": change["kind"]}
        assert stored_rows(app, *linked) == before

    with app.state.factory() as db:
        assert db.get(Contract, cid).name == expected
        assert db.get(Report, closed_id).status == "closed"
        assert db.get(Report, draft_id).status == "draft"
        assert db.scalars(select(Audit.id).where(
            Audit.target == cid, Audit.action == "contract.edit"
        )).one()
    order, = client.get("/api/work-orders", headers=tech).json()["orders"]
    assert order["id"] == oid and order["items"][0]["target"] == third["id"]


def test_rejected_edits_are_atomic_and_a_fresh_edit_still_works(backend):
    client, admin, first, app = backend
    cid = first["id"]
    root = f"/api/contracts/{cid}"
    uid, tech = account(client, admin, "assigned")
    client.put(f"{root}/users/{uid}", headers=admin).raise_for_status()
    upload(client, admin, cid, True).raise_for_status()
    charger = client.get(root + "/chargers", headers=admin).json()[0]
    draft(client, tech, charger)
    previous = details(catalogue_entry(client, admin, cid))
    duplicate = {**previous, "semester": 2}
    client.post("/api/contracts", headers=admin, json=duplicate).raise_for_status()
    valid = dict(company="Âncora São João North", kind="Manutenção & Repair", year=2027, semester=2)
    url = root + "/details"
    linked = (Assignment, Charger, Station, Report, ImportBatch)
    tables = (Contract, Audit, *linked)
    before = stored_rows(app, *tables)
    for headers, values, status in (
        (tech, valid, 403),
        (admin, {**valid, "company": "   "}, 422),
        (admin, {**valid, "kind": "x" * 41}, 422),
        (admin, {**valid, "semester": 3}, 422),
        (admin, duplicate, 409),
    ):
        result = client.put(url, headers=headers, json={**values, "previous": previous})
        assert result.status_code == status, result.text
        assert stored_rows(app, *tables) == before

    trash(client, admin, cid).raise_for_status()
    held = stored_rows(app, *tables, ContractTrash)
    edit = {**valid, "previous": previous}
    assert client.put(url, headers=admin, json=edit).status_code == 423
    assert stored_rows(app, *tables, ContractTrash) == held
    client.post(root + "/restore", headers=admin).raise_for_status()
    client.put(url, headers=admin, json=edit).raise_for_status()
    updated = catalogue_entry(client, tech, cid)
    assert details(updated) == valid
    assert updated["name"] == "2027_2ºS_Âncora São João North_Manutenção & Repair"
    assert stored_rows(app, *linked) == {
        model.__tablename__: before[model.__tablename__] for model in linked
    }


def test_two_editors_cannot_overwrite_each_other(backend):
    client, admin, contract, app = backend
    cid = contract["id"]
    previous = details(catalogue_entry(client, admin, cid))
    url = f"/api/contracts/{cid}/details"
    ready = Barrier(2)

    def save(kind):
        ready.wait(timeout=10)
        return client.put(url, headers=admin, json={**previous, "kind": kind, "previous": previous})

    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(save, ["Edição Norte", "South"]))
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(response.json() for response in responses if response.status_code == 200)
    with app.state.factory() as db:
        row = db.get(Contract, cid)
        assert row.name == winner["name"] == f"2026_1ºS_Galp_{row.kind}"
        assert row.kind in ("Edição Norte", "South")


@pytest.mark.parametrize("recovery", ["restore", "reimport"])
def test_rename_between_removal_and_recovery_of_a_shared_id(backend, recovery):
    client, admin, first, other, member, neighbour, app = shared(backend)
    cid = first["id"]
    root = f"/api/contracts/{cid}"
    path = f"{root}/chargers/{member['id']}"
    other_path = f"/api/contracts/{other['id']}/chargers"
    client.put(path + "/notes", headers=admin, json={
        "base_revision": 0, "notes": "Atenção à saída. West gate.",
    }).raise_for_status()
    rid, _, _ = draft(client, admin, member)
    draft(client, admin, neighbour)
    protected = (Report, ContractChargerNote)
    before = stored_rows(app, *protected)
    previous = details(catalogue_entry(client, admin, cid))
    old = {"membership_revision": member["membership_revision"]}
    assert client.delete(f"{root}/chargers/{neighbour['id']}", headers=admin).status_code == 404
    client.delete(path, headers=admin, params=old).raise_for_status()
    removed, = client.get(root + "/removed-chargers", headers=admin).json()
    assert removed["id"] == member["id"]
    client.put(root + "/details", headers=admin, json={
        **previous, "previous": previous, "kind": "Edição North",
    }).raise_for_status()
    assert client.get(root + "/chargers", headers=admin).json() == []
    assert client.get(root + "/removed-chargers", headers=admin).json() == [removed]
    assert stored_rows(app, *protected) == before

    if recovery == "restore":
        for _ in range(2):
            client.post(path + "/restore", headers=admin).raise_for_status()
    else:
        invalid = xlsx(("NEW-01", "SHARED-001", "NEW-01"))
        assert upload(client, admin, cid, True, invalid).status_code == 422
        assert client.get(root + "/removed-chargers", headers=admin).json() == [removed]
        assert client.get(root + "/chargers", headers=admin).json() == []
        imported = upload(client, admin, cid, True, xlsx(("NEW-01", "SHARED-001")))
        assert imported.json() == {"created": 1, "updated": 1}

    # An offline removal queued before recovery must not undo the newer decision.
    assert client.delete(path, headers=admin, params=old).status_code == 409
    active = client.get(root + "/chargers", headers=admin).json()
    expected_ids = ["NEW-01", "SHARED-001"] if recovery == "reimport" else ["SHARED-001"]
    assert [row["external_id"] for row in active] == expected_ids
    restored, = [row for row in active if row["external_id"] == "SHARED-001"]
    assert restored["id"] == member["id"] and restored["station_id"] == neighbour["station_id"]
    assert restored["membership_revision"] == member["membership_revision"] + 1
    assert restored["reports"][0]["id"] == rid
    adjacent, = client.get(other_path, headers=admin).json()
    assert adjacent["id"] == neighbour["id"] and not adjacent["contract_notes"]
    assert stored_rows(app, *protected) == before
    with app.state.factory() as db:
        assert db.get(Contract, cid).name == "2026_1ºS_Galp_Edição North"
        assert db.get(Contract, other["id"]).name == other["name"]
        assert db.get(DetachedCharger, member["id"]) is None
        assert db.get(RemovedCharger, member["id"]) is None


def test_corrective_rename_preserves_removed_id_and_its_intervention(backend, today):
    client, admin, preventive, app = backend
    labels = ["A-01", "B-02"]
    upload(client, admin, preventive["id"], True, xlsx(labels)).raise_for_status()
    response = import_contract(client, admin, labels)
    response.raise_for_status()
    original, = client.get("/api/corrective-contracts", headers=admin).json()
    cid = original["id"]
    root = f"/api/corrective-contracts/{cid}"
    first, second = client.get(root + "/members", headers=admin).json()
    sid = first["id"]
    job = str(uuid4())
    client.put(f"/api/interventions/{job}", headers=admin, json={
        "kind": "corrective", "station_id": sid, "contract_id": cid, "notes": "Inspeção North",
    }).raise_for_status()
    headers = {**admin, "X-Lem-Work-Orders": "1"}
    initial = catalogue_entry(client, headers, job)["intervention"]
    path = f"{root}/members/{sid}"
    client.delete(path, headers=admin).raise_for_status()
    removed, active = client.get(root + "/members", headers=admin).json()
    assert "purge_after" in removed and active == second
    edit = {**original, "name": "Assistência & Repair", "end": "2029-01-31", "previous": original}
    expected = {**original, "name": "2028_Âncora_Assistência & Repair", "end": edit["end"]}
    for _ in range(2):
        result = client.put(root + "/details", headers=admin, json=edit)
        assert result.json() == expected
    assert client.put(root + "/details", headers=admin, json={**edit, "name": "Stale"}).status_code == 409
    assert client.get(root + "/members", headers=admin).json() == [removed, second]
    with app.state.factory() as db:
        assert db.get(ContractTrash, job) is not None
        assert db.get(CorrectiveCoverage, (cid, sid)) is None

    client.post(path + "/restore", headers=admin).raise_for_status()
    assert client.delete(path, headers=admin).status_code == 409
    assert client.get(root + "/members", headers=admin).json() == [
        {**first, "membership_revision": 1}, second,
    ]
    assert catalogue_entry(client, headers, job)["intervention"] == {**initial, "contract": expected}
    with app.state.factory() as db:
        assert db.get(CorrectiveContract, cid).name == expected["name"]
        assert db.get(Intervention, job).corrective_contract_id == cid
        assert db.get(ContractTrash, job) is None
        assert db.get(CorrectiveCoverage, (cid, sid)) is not None
