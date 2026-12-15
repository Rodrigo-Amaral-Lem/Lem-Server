# SPDX-License-Identifier: GPL-3.0-only
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from io import BytesIO
import json
import uuid
from zipfile import ZipFile
import pytest
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import select, func, event
from test_workflow import setup, add_signature, answers, upload, TEMPLATE
from test_export_resources import make_report
from test_report_delete import evidence_digest, technician
from app.models import Audit, Report, Photo, ReportCorrection, DeletedReport


@pytest.fixture
def correction_case(setup):
    c, headers, contract, app = setup
    h = {**headers, 'X-Lem-Client-Platform': 'windows'}
    rid = make_report(c, h, contract, closed=True)
    original = c.get(f'/api/reports/{rid}', headers=h).json()
    return c, h, contract, app, original


def start(case, headers=None, new_id=None):
    c, h, contract, app, original = case
    result = c.post(f'/api/reports/{original["id"]}/corrections', headers=headers or h,
                    json={'id': new_id or str(uuid.uuid4()), 'base_revision': original['revision']})
    assert result.status_code == 200, result.text
    return result.json()


def body(report):
    payload = deepcopy(report['payload'])
    payload.update(started='2026-10-01T09:00:00+01:00', finished='2026-10-01T11:30:12+01:00')
    payload['answers']['FIN.03']['notes'] = 'Correção validada'
    return {'charger_id': report['charger_id'], 'checklist_version': report['template']['version'],
            'base_revision': report['revision'], 'status': 'closed', 'payload': payload}


@pytest.mark.parametrize('platform',['windows','linux'])
def test_atomic_replacement_preserves_evidence_owner_and_retry(correction_case,platform):
    c,h,contract,app,original = correction_case
    h['X-Lem-Client-Platform']=platform
    draft = start(correction_case)
    assert start(correction_case, new_id=draft['id'])['id'] == draft['id']
    assert c.get(f'/api/reports/{original["id"]}',headers=h).json() == original
    assert draft['photos'][0]['id'] != original['photos'][0]['id']
    assert draft['payload']['signatures']['FIN.02']['photo_id'] == draft['photos'][0]['id']
    first = c.get(f'/api/reports/{original["id"]}/photos/{original["photos"][0]["id"]}',headers=h).content
    url = f'/api/reports/{draft["id"]}/correction/commit'
    data = body(draft)
    result = c.post(url,headers=h,json=data)
    assert result.status_code == 200, result.text
    saved = result.json()
    assert saved['owner_id'] == original['owner_id'] and saved['status']=='closed'
    assert saved['id'] != original['id'] and saved['identifier'] == original['identifier']
    assert saved['payload']['finished'] == data['payload']['finished']
    assert c.post(url,headers=h,json=data).json() == saved  # Lost response is safe.
    altered = deepcopy(data); altered['payload']['answers']['FIN.03']['notes']='different'
    assert c.post(url,headers=h,json=altered).status_code == 409
    gone = c.get(f'/api/reports/{original["id"]}',headers=h)
    assert gone.status_code == 410 and gone.json()['detail']['replacement_id']==draft['id']
    new_bytes = c.get(f'/api/reports/{draft["id"]}/photos/{draft["photos"][0]["id"]}',headers=h).content
    assert new_bytes == first
    with app.state.factory() as db:
        assert db.get(Report, original['id']) is None
        assert db.scalar(select(func.count()).select_from(Photo).where(Photo.report_id==original['id']))==0
        assert db.get(DeletedReport, original['id'])
        changes = list(db.scalars(select(Audit.action).where(
            Audit.target == draft['id'], Audit.action.in_(('report.correction.begin', 'report.correction.commit'))
        )))
        assert sorted(changes) == ['report.correction.begin', 'report.correction.commit']
    rows = c.get(f'/api/contracts/{contract["id"]}/chargers',headers=h).json()
    row = next(r for r in rows if r['id']==draft['charger_id'])
    assert [r['id'] for r in row['reports']]==[draft['id']]
    assert row['report_replacements']=={original['id']:draft['id']}


def test_rotating_first_photo_keeps_before_after_order_in_correction_and_export(setup):
    client, admin, contract, app = setup
    admin = {**admin, "X-Lem-Client-Platform": "windows"}
    cid = contract["id"]
    upload(client, admin, cid, True).raise_for_status()
    tech = technician(client, admin, cid, "photos@example.test")
    charger = client.get(f"/api/contracts/{cid}/chargers", headers=tech).json()[0]
    rid = str(uuid.uuid4())
    path = f"/api/reports/{rid}"
    payload = {"answers": answers()}
    note = "Ligação na Âncora / 1 antes, 2 depois"
    payload["answers"]["EST.18"] = {"value": "", "notes": note}
    draft = {"status": "draft", "base_revision": 0, "charger_id": charger["id"],
             "checklist_version": TEMPLATE["version"], "payload": payload}
    client.put(path, headers=tech, json=draft).raise_for_status()

    def attach(url, headers, name, size, color, replaces=None):
        image = BytesIO()
        Image.new("RGB", size, color).save(image, "PNG")
        data = {"base_revision": 1, "checkpoint": "EST.18"}
        if replaces:
            data["replaces_id"] = replaces
        response = client.put(f"{url}/photos/{uuid.uuid4()}", headers=headers, data=data,
                              files={"file": (name, image.getvalue(), "image/png")})
        response.raise_for_status()
        return response.json()["id"]

    first = attach(path, tech, "Árvore-before.png", (61, 43), "red")
    attach(path, tech, "Visão-after.png", (73, 41), "blue")
    add_signature(client, tech, rid, payload)
    closed = client.put(path, headers=tech, json={**draft, "status": "closed", "base_revision": 1})
    closed.raise_for_status()
    copy = start((client, admin, contract, app, closed.json()))
    url = f"/api/reports/{copy['id']}"
    attach(url, admin, "Árvore-rodada.png", (43, 61), "red", copy["correction"]["photo_map"][first])
    edited = client.get(url, headers=admin).json()
    client.post(url + "/correction/commit", headers=admin, json=body(edited)).raise_for_status()
    saved = client.get(url, headers=tech).json()
    bundle = client.get(url + "/bundle", headers=tech)
    bundle.raise_for_status()
    with ZipFile(BytesIO(bundle.content)) as archive:
        manifest = json.loads(archive.read(saved["identifier"] + ".json"))
        pdf = PdfReader(BytesIO(archive.read(saved["identifier"] + ".pdf")))

    # Follow the drawing commands, since PDF resources alone have no display order.
    drawn = []
    def record_image(operator, operands, *_):
        if operator == b"Do":
            image = page["/Resources"]["/XObject"][operands[0]]
            if image["/Width"] in (43, 73):
                drawn.append((image["/Width"], image["/Height"]))

    pages = []
    for page in pdf.pages:
        pages.append(page.extract_text(visitor_operand_before=record_image))
    assert note in " ".join(pages)
    assert drawn == [(43, 61), (73, 41)]
    for report in (edited, saved, manifest):
        names = [p["filename"] for p in report["photos"] if p["checkpoint"] == "EST.18"]
        assert names == ["Árvore-rodada.png", "Visão-after.png"]


def test_changing_only_start_keeps_public_filename_and_replaces_uuid(correction_case):
    from datetime import datetime,timedelta
    c,h,contract,app,original=correction_case
    draft=start(correction_case); data=body(draft)
    data['payload']['finished']=original['finished']
    data['payload']['started']=(datetime.fromisoformat(original['finished'])-timedelta(hours=1)).isoformat()
    result=c.post(f'/api/reports/{draft["id"]}/correction/commit',headers=h,json=data)
    assert result.status_code==200,result.text
    assert result.json()['id']!=original['id']
    assert result.json()['identifier']==original['identifier']


def test_remove_cloned_evidence_without_reading_its_bytes(correction_case):
    c, headers, _, app, original = correction_case
    draft = start(correction_case)
    photo_id = draft['photos'][0]['id']
    engine = app.state.factory.kw['bind']
    queries = []

    def record(connection, cursor, statement, params, context, many):
        if statement.lstrip().lower().startswith('select'):
            queries.append(statement.lower())

    event.listen(engine, 'before_cursor_execute', record)
    try:
        result = c.delete(f'/api/reports/{draft["id"]}/photos/{photo_id}',
                          headers=headers, params={'base_revision': draft['revision']})
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    assert result.status_code == 200, result.text
    assert not any('photos.data' in query for query in queries)
    saved = c.get(f'/api/reports/{draft["id"]}', headers=headers).json()
    assert saved['photos'] == [] and saved['payload']['signatures'] == {}
    assert c.get(f'/api/reports/{original["id"]}', headers=headers).json() == original


@pytest.mark.parametrize('platform', ['', 'android', 'macos', 'ios', 'web'])
def test_desktop_only_gate_for_all_staging_operations(correction_case, platform):
    c,h,contract,app,original = correction_case
    draft = start(correction_case)
    blocked = {**h, 'X-Lem-Client-Platform': platform}
    base = f'/api/reports/{draft["id"]}'
    assert c.post(f'/api/reports/{original["id"]}/corrections',headers=blocked,
        json={'id':str(uuid.uuid4()),'base_revision':original['revision']}).status_code==403
    for method,path,data in [('GET',base,None),('PUT',base,body(draft)),
            ('POST',base+'/correction/commit',body(draft)),('DELETE',base+'?base_revision=1',None),
            ('GET',base+'/photos/'+draft['photos'][0]['id'],None)]:
        assert c.request(method,path,headers=blocked,json=data).status_code==403
    rows=c.get(f'/api/contracts/{contract["id"]}/chargers',headers=blocked).json()
    assert draft['id'] not in [r['id'] for row in rows for r in row['reports']]


@pytest.mark.parametrize('bad', ['missing_answer','missing_signature','invalid_dates','timezone_missing','missing_photo','oversized'])
def test_failed_validation_never_loses_original(correction_case,bad):
    c,h,contract,app,original=correction_case
    draft=start(correction_case); data=body(draft)
    if bad=='missing_answer': data['payload']['answers'].pop('EST.03')
    if bad=='missing_signature': data['payload'].pop('signatures')
    if bad=='invalid_dates': data['payload']['started']='2027-01-01T00:00:00Z'
    if bad=='timezone_missing': data['payload']['finished']='2026-10-01T11:30:12'
    if bad=='oversized': data['payload']['extra']='x'*300001
    if bad=='missing_photo':
        pid=draft['photos'][0]['id']
        assert c.delete(f'/api/reports/{draft["id"]}/photos/{pid}?base_revision=1',headers=h).status_code==200
        data['base_revision']=2
    result=c.post(f'/api/reports/{draft["id"]}/correction/commit',headers=h,json=data)
    assert result.status_code in (422,413),result.text
    assert c.get(f'/api/reports/{original["id"]}',headers=h).json()==original
    assert c.get(f'/api/reports/{draft["id"]}',headers=h).json()['status']=='draft'


def test_two_concurrent_corrections_only_one_replaces_and_loser_survives(correction_case):
    c,h,contract,app,original=correction_case
    drafts=[start(correction_case),start(correction_case)]
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda r:c.post(f'/api/reports/{r["id"]}/correction/commit',headers=h,json=body(r)),drafts))
    assert sorted(r.status_code for r in results)==[200,409], [r.text for r in results]
    loser=drafts[next(i for i,r in enumerate(results) if r.status_code==409)]
    preserved=c.get(f'/api/reports/{loser["id"]}',headers=h).json()
    assert preserved['status']=='draft' and preserved['photos']==loser['photos']
    with app.state.factory() as db:
        assert len(list(db.scalars(select(Report))))==2
        assert db.scalar(select(func.count()).select_from(ReportCorrection).where(ReportCorrection.state=='committed'))==1


def test_cancel_retention_stale_revision_and_ordinary_close(correction_case):
    c,h,contract,app,original=correction_case
    draft=start(correction_case); rid=draft['id']
    assert c.put(f'/api/reports/{rid}',headers=h,json=body(draft)).status_code==409
    stale=body(draft); stale['base_revision']=99
    assert c.post(f'/api/reports/{rid}/correction/commit',headers=h,json=stale).status_code==409
    assert c.delete(f'/api/reports/{original["id"]}?base_revision={original["revision"]}',headers=h).status_code==409
    assert c.post(f'/api/contracts/{contract["id"]}/trash',headers=h,json={'confirmation':'APAGAR'}).status_code==200
    assert c.post(f'/api/reports/{rid}/correction/commit',headers=h,json=body(draft)).status_code==423
    assert c.post(f'/api/contracts/{contract["id"]}/restore',headers=h).status_code==200
    assert c.delete(f'/api/reports/{rid}', headers=h,
                    params={"base_revision": 1, "evidence_digest": evidence_digest(draft)}).status_code == 200
    assert c.delete(f'/api/reports/{rid}?base_revision=1',headers=h).status_code==200
    assert c.get(f'/api/reports/{original["id"]}',headers=h).json()==original


def test_other_administrator_and_technician_cannot_edit_working_copy(correction_case):
    c,h,contract,app,original=correction_case
    draft=start(correction_case)
    for role in ('admin','tech'):
        email=role+'-correction@example.test'
        user=c.post('/api/users',headers=h,json={'email':email,'name':role,'role':role,'password':'OtherPassword123!'}).json()
        c.put(f'/api/contracts/{contract["id"]}/users/{user["id"]}',headers=h)
        token=c.post('/api/login',json={'email':email,'password':'OtherPassword123!'}).json()['token']
        other={'Authorization':'Bearer '+token,'X-Lem-Client-Platform':'linux'}
        assert c.get(f'/api/reports/{draft["id"]}',headers=other).status_code==403
        assert c.post(f'/api/reports/{draft["id"]}/correction/commit',headers=other,json=body(draft)).status_code==403
        if role=='tech':
            assert c.post(f'/api/reports/{original["id"]}/corrections',headers=other,
                json={'id':str(uuid.uuid4()),'base_revision':original['revision']}).status_code==403


def test_failure_after_deleting_original_rolls_back_everything(correction_case):
    c,h,contract,app,original=correction_case
    draft=start(correction_case)
    engine=app.state.factory.kw['bind']
    def fail(connection,cursor,statement,params,context,many):
        if statement.lstrip().lower().startswith('insert into deleted_reports'):
            raise OSError('simulated storage failure after original deletion')
    event.listen(engine,'before_cursor_execute',fail)
    try:
        with pytest.raises(OSError):
            c.post(f'/api/reports/{draft["id"]}/correction/commit',headers=h,json=body(draft))
    finally:
        event.remove(engine,'before_cursor_execute',fail)
    assert c.get(f'/api/reports/{original["id"]}',headers=h).json()==original
    assert c.get(f'/api/reports/{draft["id"]}',headers=h).json()==draft
    assert c.post(f'/api/reports/{draft["id"]}/correction/commit',headers=h,json=body(draft)).status_code==200


@pytest.mark.parametrize("winner", ["cancel", "commit"])
def test_cancel_racing_commit_never_removes_both_reports(correction_case, winner):
    client, headers, _, app, original = correction_case
    draft = start(correction_case)
    original_url = f"/api/reports/{original['id']}"
    draft_url = f"/api/reports/{draft['id']}"
    signature_id = original["payload"]["signatures"]["FIN.02"]["photo_id"]
    signature = client.get(f"{original_url}/photos/{signature_id}", headers=headers)
    signature.raise_for_status()
    changes = body(draft)

    def cancel():
        return client.delete(draft_url, headers=headers, params={
            "base_revision": draft["revision"], "correction_only": True,
            "evidence_digest": evidence_digest(draft),
        })

    def commit():
        return client.post(draft_url + "/correction/commit", headers=headers, json=changes)

    # Hold the first transaction after it writes its tombstone. Let the second
    # request enter the database before the first can publish its changes.
    tombstone_written = Event()
    competing_read = Event()

    def wait_for_competitor(connection, cursor, statement, params, context, many):
        if statement.lower().lstrip().startswith("insert into deleted_reports"):
            tombstone_written.set()
            assert competing_read.wait(10), "Second request did not read the correction"

    def notice_read(connection, cursor, statement, params, context, many):
        if tombstone_written.is_set() and "FROM reports" in statement and "WHERE reports.id =" in statement:
            competing_read.set()

    engine = app.state.factory.kw["bind"]
    first, second = (cancel, commit) if winner == "cancel" else (commit, cancel)
    event.listen(engine, "after_cursor_execute", wait_for_competitor)
    event.listen(engine, "before_cursor_execute", notice_read)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(first)
            try:
                assert tombstone_written.wait(10), "First request did not reach its write"
                rejected = second()
            finally:
                competing_read.set()
            accepted = pending.result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", notice_read)
        event.remove(engine, "after_cursor_execute", wait_for_competitor)

    assert accepted.status_code == 200, accepted.text
    assert rejected.status_code in (409, 410), rejected.text
    if winner == "cancel":
        saved = client.get(original_url, headers=headers).json()
        assert saved == original
        assert client.get(draft_url, headers=headers).status_code == 410
    else:
        saved = client.get(draft_url, headers=headers).json()
        assert saved == accepted.json()
        assert saved["id"] == draft["id"] and saved["identifier"] == original["identifier"]
        assert saved["owner_id"] == original["owner_id"]
        assert saved["payload"]["answers"]["FIN.03"] == changes["payload"]["answers"]["FIN.03"]
        gone = client.get(original_url, headers=headers)
        assert gone.status_code == 410 and gone.json()["detail"]["replacement_id"] == draft["id"]
    assert saved["status"] == "closed"
    saved_signature = saved["payload"]["signatures"]["FIN.02"]["photo_id"]
    fetched = client.get(f"/api/reports/{saved['id']}/photos/{saved_signature}", headers=headers)
    assert fetched.status_code == 200 and fetched.content == signature.content
    with app.state.factory() as db:
        assert db.scalars(select(Report.id)).all() == [saved["id"]]
        assert db.scalar(select(func.count()).select_from(Photo)) == len(original["photos"])


def test_begin_racing_original_deletion_has_recoverable_outcome(correction_case):
    c,h,contract,app,original=correction_case
    new_id=str(uuid.uuid4())
    with ThreadPoolExecutor(2) as pool:
        opening=pool.submit(c.post,f'/api/reports/{original["id"]}/corrections',headers=h,
            json={'id':new_id,'base_revision':original['revision']})
        deleting=pool.submit(c.delete,f'/api/reports/{original["id"]}?base_revision={original["revision"]}',headers=h)
        results=[opening.result(),deleting.result()]
    assert sorted(r.status_code for r in results) in ([200,409],[200,410]),[r.text for r in results]
    with app.state.factory() as db:
        if db.get(Report,new_id):
            assert db.get(Report,original['id']) is not None
        else:
            assert db.get(DeletedReport,original['id']) is not None


def test_contract_purge_cleans_working_copy_and_replacement_history(correction_case):
    from datetime import timedelta
    from app.contract_trash import utc_now
    c,h,contract,app,original=correction_case
    draft=start(correction_case)
    assert c.post(f'/api/contracts/{contract["id"]}/trash',headers=h,json={'confirmation':'APAGAR'}).status_code==200
    assert app.state.purge_expired_contracts(utc_now()+timedelta(days=31))==1
    with app.state.factory() as db:
        for model in (Report,Photo,ReportCorrection,DeletedReport):
            assert db.scalar(select(func.count()).select_from(model))==0


def test_console_cancels_orphaned_copy_without_deleting_original(correction_case,monkeypatch):
    from test_admin_cli import command
    c,h,contract,app,original=correction_case
    draft=start(correction_case)
    monkeypatch.setattr('builtins.input',lambda _: 'APAGAR')
    with pytest.raises(ValueError,match='correção'):
        command(app,['reports','owner',draft['id'],original['owner_id']])
    with pytest.raises(ValueError,match='correção'):
        command(app,['reports','delete',original['id']])
    assert command(app,['reports','delete',draft['id']])['deleted']
    assert c.get(f'/api/reports/{original["id"]}',headers=h).json()==original
    with app.state.factory() as db:
        assert db.get(ReportCorrection,draft['id']).state=='cancelled'
