# SPDX-License-Identifier: GPL-3.0-only
"""Administrative actions never transfer ownership or replace a report."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import sqlite3
from uuid import uuid4

from sqlalchemy import select

from app.checklist import FROZEN_TEMPLATES
from app.models import Audit, Report, WorkItem, database
from test_postgres_branding import postgres_setup
from test_report_corrections import correction_case, start
from test_stations_055 import draft
from test_visit_sync_integrity import backend, membership, plan, report as visit_report
from test_work_orders import account
from test_workflow import add_signature, setup


def field_report(backend):
    client, admin, contract, app = backend
    charger = membership(client, admin, contract)
    owner, tech = account(client, admin, "field")
    client.put(f"/api/contracts/{contract['id']}/users/{owner}", headers=admin).raise_for_status()
    rid, body, _ = draft(client, tech, {"id": charger})
    return f"/api/reports/{rid}", owner, tech, body


def test_close_synchronized_report_as_admin(backend):
    client, admin, _, app = backend
    url, owner, tech, body = field_report(backend)
    close = url + "/admin-close"
    first = {"base_revision": 1}
    assert client.post(close, headers=tech, json=first).status_code == 403
    assert client.post(close, headers=admin, json={**first, "finished": "2022"}).status_code == 422
    assert client.post(close, headers=admin, json=first).status_code == 422
    assert client.put(url, headers=admin, json=body).status_code == 403
    rid = url.split("/")[-1]
    add_signature(client, tech, rid, body["payload"])
    body["payload"]["answers"]["MAN.16"] = {"value": "501", "assessment": "OK", "notes": "Âncora · North"}
    client.put(url, headers=tech, json=body).raise_for_status()
    assert client.post(close, headers=admin, json=first).status_code == 409
    missing = client.post(close, headers=admin, json={"base_revision": 2})
    assert missing.status_code == 422 and "falta fotografia" in missing.text
    body["base_revision"] = 2
    body["payload"]["answers"]["MAN.16"] = {"value": "NA", "notes": "Sem ligação · Offline"}
    saved = client.put(url, headers=tech, json=body)
    saved.raise_for_status()
    revision = {"base_revision": saved.json()["revision"]}
    before = datetime.now(timezone.utc)
    response = client.post(close, headers=admin, json=revision)
    response.raise_for_status()
    closed = response.json()
    assert before <= datetime.fromisoformat(closed["finished"]) <= datetime.now(timezone.utc)
    assert closed["payload"]["finished"] == closed["finished"]
    assert closed["status"] == "closed" and closed["revision"] == 4
    for key in ("id", "owner_id", "technician", "started", "photos"):
        assert closed[key] == saved.json()[key]
    # Closure formats N/A measurement values as "Não Aplicável".
    for key, answer in saved.json()["payload"]["answers"].items():
        actual = closed["payload"]["answers"][key]
        assert actual == answer or (answer["value"] == "NA" and actual == {**answer, "value": "Não Aplicável"})
    assert client.post(close, headers=admin, json=revision).status_code == 409
    assert client.put(url, headers=tech, json={**body, **revision}).status_code == 409
    with app.state.factory() as db:
        log = db.scalars(select(Audit).where(Audit.target == rid, Audit.action == "report.admin-close")).one()
        assert log.user_id != owner and log.details["owner_id"] == owner
        assert db.get(Report, rid).owner_id == owner


def test_admin_close_uses_the_projected_draft_after_handoff(backend):
    client, admin, contract, app = backend
    target = membership(client, admin, contract)
    outgoing_id, outgoing = account(client, admin, "outgoing")
    incoming_id, incoming = account(client, admin, "incoming")
    _, item, _ = plan(client, admin, [outgoing_id, incoming_id], target)
    rid = str(uuid4())
    url = "/api/reports/" + rid
    body = {**visit_report(target), "work_item_id": item}
    body["payload"].pop("started")
    client.put(url, headers=outgoing, json=body).raise_for_status()
    add_signature(client, outgoing, rid, body["payload"])
    client.put(url, headers=outgoing, json={**body, "base_revision": 1}).raise_for_status()

    # Simulate an older device storing a null value beside a written observation.
    note = "Ângela / Field — inspeção"
    with app.state.factory() as db:
        report = db.get(Report, rid)
        report.template = FROZEN_TEMPLATES[8]
        answers = {**report.payload["answers"], "SEG.07": {"value": None, "notes": note}}
        report.payload = {**report.payload, "answers": answers}
        db.commit()

    client.post(url + "/owner", headers=admin, json={
        "base_revision": 2, "owner_id": incoming_id,
    }).raise_for_status()
    projected = client.get(url, headers=incoming).json()
    assert projected["payload"]["answers"]["SEG.07"] == {"value": "", "notes": note}
    assert client.put(url, headers=outgoing, json={**body, "base_revision": 2}).status_code == 403
    action = url + "/admin-close"
    assert client.post(action, headers=admin, json={"base_revision": 2}).status_code == 409
    assert client.get(url, headers=incoming).json() == projected
    saved = client.post(action, headers=admin, json={"base_revision": projected["revision"]})
    saved.raise_for_status()
    closed = saved.json()
    assert closed["status"] == "closed" and closed["work_item_id"] == item
    assert closed["owner_id"] == incoming_id and closed["photos"] == projected["photos"]
    assert closed["template"] == projected["template"]
    assert closed["payload"]["answers"]["SEG.07"] == projected["payload"]["answers"]["SEG.07"]


def test_closed_times_are_atomic_and_audited(backend):
    client, admin, _, app = backend
    url, owner, tech, body = field_report(backend)
    rid = url.split("/")[-1]
    times = {"started": "2026-07-14T08:30:01+01:00", "finished": "2026-07-14T12:15:00+01:00"}
    edit = url + "/times"
    assert client.post(edit, headers=admin, json={**times, "base_revision": 1}).status_code == 409
    add_signature(client, tech, rid, body["payload"])
    original = client.put(url, headers=tech, json={**body, "status": "closed"})
    original.raise_for_status()
    old = original.json()
    request = {**times, "base_revision": old["revision"]}
    assert client.post(edit, headers=tech, json=request).status_code == 403
    for invalid in ({"started": ""}, {"finished": "2026-07-14T04:05:00Z"},
                    {"started": "2026-07-14T07:00"}, {"owner_id": owner}, {"payload": {}}):
        assert client.post(edit, headers=admin, json={**request, **invalid}).status_code == 422
    assert client.get(url, headers=tech).json() == old
    result = client.post(edit, headers=admin, json=request)
    result.raise_for_status()
    changed = result.json()
    assert client.post(edit, headers=admin, json=request).status_code == 409
    assert changed["revision"] == old["revision"] + 1
    assert changed["started"] == "2026-07-14T07:30:01+00:00"
    assert changed["finished"] == "2026-07-14T11:15:00+00:00"
    for key in ("id", "owner_id", "technician", "status", "photos", "snapshot", "template"):
        assert changed[key] == old[key]
    corrected = {key: changed[key] for key in times}
    assert changed["payload"] == {**old["payload"], **corrected}
    assert client.get(url, headers=tech).json() == changed
    with app.state.factory() as db:
        report = db.get(Report, rid)
        assert report.owner_id == owner and report.status == "closed"
        assert report.started == changed["started"] and report.finished == changed["finished"]
        log = db.scalars(select(Audit).where(Audit.target == rid, Audit.action == "report.times")).one()
        assert log.user_id != owner and log.details["owner_id"] == owner
        assert log.details["before"] == {key: old[key] for key in times}
        assert log.details["after"] == corrected


def test_admin_actions_do_not_invalidate_pending_correction(correction_case):
    client, admin, _, _, original = correction_case
    copy = start(correction_case)
    url = "/api/reports/" + original["id"]
    changes = {"base_revision": original["revision"], "started": "2026-07-14T08:30:01Z",
               "finished": "2026-07-14T12:15:00Z"}
    assert client.post(url + "/times", headers=admin, json=changes).status_code == 409
    action = "/api/reports/" + copy["id"] + "/admin-close"
    assert client.post(action, headers=admin, json={"base_revision": copy["revision"]}).status_code == 409
    assert client.get(url, headers=admin).json() == original


def test_planned_visit_and_concurrent_date_edits(backend):
    client, admin, contract, app = backend
    target = membership(client, admin, contract)
    owner, tech = account(client, admin, "field")
    _, item, _ = plan(client, admin, [owner], target)
    rid = str(uuid4())
    url = "/api/reports/" + rid
    body = {**visit_report(target), "work_item_id": item}
    body["payload"].pop("started")
    client.put(url, headers=tech, json=body).raise_for_status()
    add_signature(client, tech, rid, body["payload"])
    client.put(url, headers=tech, json={**body, "base_revision": 1}).raise_for_status()
    closed = client.post(url + "/admin-close", headers=admin, json={"base_revision": 2})
    closed.raise_for_status()
    assert closed.json()["work_item_id"] == item and closed.json()["owner_id"] == owner
    with app.state.factory() as db:
        visit = db.get(WorkItem, item)
        assert visit.state == "closed" and visit.report_id == rid and visit.resolved_by != owner
        resolved_at = visit.resolved_at

    def correct(hour):
        return client.post(url + "/times", headers=admin, json={
            "base_revision": 3, "started": "2026-07-14T08:30:01Z", "finished": f"2026-07-14T{hour}:15:00Z",
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(correct, [11, 12]))
    assert sorted(result.status_code for result in results) == [200, 409]
    saved = next(result.json() for result in results if result.is_success)
    with app.state.factory() as db:
        visit = db.get(WorkItem, item)
        assert visit.resolved_at == resolved_at and visit.report_id == rid
        log = db.scalars(select(Audit).where(Audit.target == rid, Audit.action == "report.times")).one()
        assert visit.resolved_by == log.user_id
        assert db.get(Report, rid).finished == saved["finished"] == log.details["after"]["finished"]

    desktop = {**admin, "X-Lem-Client-Platform": "windows"}
    restored = client.post(url + "/revisions/1/restore", headers=desktop,
                           json={"base_revision": saved["revision"]})
    assert restored.status_code == 200, restored.text
    assert restored.json()["owner_id"] == owner
    assert restored.json()["finished"] == closed.json()["finished"]
    assert client.get(url, headers=tech).json()["work_item_id"] == item
    with app.state.factory() as db:
        visit = db.get(WorkItem, item)
        assert visit.state == "closed" and visit.report_id == rid and visit.resolved_at == resolved_at


def test_existing_audit_history_survives_upgrade(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as old:
        old.execute("CREATE TABLE audit (id TEXT PRIMARY KEY, user_id TEXT, action TEXT, target TEXT, created TEXT)")
        old.execute("INSERT INTO audit VALUES ('previous','user','report.closed','report','2025-01-01')")
    old.close()
    for _ in range(2):
        engine, factory = database("sqlite:///" + str(path))
        with factory() as db:
            previous = db.get(Audit, "previous")
            assert previous.action == "report.closed" and previous.details is None
        engine.dispose()
