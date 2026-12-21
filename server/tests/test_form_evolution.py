# SPDX-License-Identifier: GPL-3.0-only
"""Cross-language migration contracts; keep future form changes lossless/retryable."""
from copy import deepcopy
import json
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile
import os
from pathlib import Path
import random
import re
import subprocess

import pytest
from PIL import Image
from pypdf import PdfReader
from app.checklist import (
    V10_TEMPLATE, corrected_draft_template, corrected_draft_payload, for_charger,
    intervention_template, is_commissioning, historical_keys, with_display_codes,
)
from app.main import TEMPLATE, LEGACY_TEMPLATE, FROZEN_TEMPLATES
from app.maintenance_migration import upgrade_checkpoint
from app.models import Report
from test_workflow import add_signature, answers, setup, upload
from test_maintenance_v7 import legacy_fixture


def project(report):
    result = deepcopy(report)
    schema = result['template']
    if result['status'] != 'draft' or schema.get('frozen_upload') or schema['version'] not in (6, 7, 8, 9, 10, 11):
        return result
    target = corrected_draft_template(
        schema, 'draft', commissioning=is_commissioning(report.get("snapshot", {}))
    )
    for key in ('payload', '_inflight_payload'):
        if key in result:
            result[key] = corrected_draft_payload(result[key], schema, 'draft', target_template=target)
    if 'photos' in result:
        result['photos'] = [dict(photo, checkpoint=upgrade_checkpoint(photo['checkpoint'], schema['version'])) for photo in result['photos']]
    result['template'] = target
    return result


def cases():
    rng = random.Random(20261117)
    result = []
    for n in range(48):
        schema = deepcopy(LEGACY_TEMPLATE if n % 2 == 0 else FROZEN_TEMPLATES[7])
        answers = {'FIN.03': {'value': 'Texto anterior '+str(n), 'notes': 'Nota atual '+str(n)},
                   'EST.10': {'value': 'NOK', 'notes': 'Limpeza '+str(n)},
                   'EST.18': {'value': '', 'notes': 'Observações '+str(n)},
                   'MAN.11': {'value': rng.choice(['0,03 A', '1 A', '30 mA', '30', 'NA'])},
                   'MAN.12': {'value': rng.choice(['15 mA', '30 mA', '31,5 mA', '30', 'NA'])},
                   'MAN.21': {'value': '', 'notes': 'Manutenção '+str(n)}}
        if schema['version'] == 7:
            answers.pop('EST.10')
            answers['MAN.22'] = answers.pop('MAN.21')
        payload = {'answers': answers}
        report = {'status': 'draft', 'template': schema, 'payload': deepcopy(payload),
                  '_inflight_payload': deepcopy(payload),
                  'photos': [{'id': 'unchanged', 'checkpoint': 'MAN.21', 'digest': 'unchanged-bytes'}]}
        if n % 12 in (2, 3):
            report['status'] = 'closed'
        if n % 12 in (4, 5):
            schema['frozen_upload'] = True
        result.append(report)
    # The first v10 release had no display_code. Exercise a frozen connector
    # list, a pending write and a photo whose human code is later reassigned.
    for schema in (V10_TEMPLATE, TEMPLATE):
        form = for_charger(schema, {"connectors": "2x CCS2; AC Type 2"})
        for section in form["sections"]:
            for item in section["items"]:
                if "display_code" in item and item["id"] == "MAN.13":
                    item["display_code"] = "DIF.02"
        payload = {"answers": {"MAN.13": {"value": "30 mA", "notes": "Ângela / Field — medição"},
                               "CARG.01.02": {"value": "OK", "notes": "Second connector"}}}
        for status in ("draft", "closed"):
            result.append({"status": status, "template": form, "payload": payload,
                           "_inflight_payload": deepcopy(payload),
                           "photos": [{"id": "unchanged", "checkpoint": "MAN.13"}]})
    # An archived row must bypass normalisation on both the editable copy
    # and its pending acknowledgement. Its frozen value is deliberately raw.
    from app.checklist import correction_layout
    changed = deepcopy(TEMPLATE)
    for section in changed["sections"]:
        section["items"] = [row for row in section["items"] if row["id"] != "FIN.03"]
    archived = correction_layout(for_charger(TEMPLATE, {}), changed)
    payload = {"answers": {"FIN.03": {"value": "Âmbito / Field", "notes": "Inspeção João"}}}
    result.append({"status": "draft", "template": archived, "payload": payload,
                   "_inflight_payload": deepcopy(payload),
                   "photos": [{"id": "history", "checkpoint": "FIN.03"}]})
    for kind in ("preventive", "corrective", "commissioning"):
        for answers in ({}, {"CARG.05": {"value": "NOK", "notes": "Âmbito / Field — João"},
                             "EST.06": {"value": None, "notes": "çã", "suggested_notes": "çã"}}):
            saved = for_charger(with_display_codes(V10_TEMPLATE), {"connectors": "2x CCS2"})
            payload = {"answers": answers}
            result.append({"status": "draft", "snapshot": {"intervention": {"kind": kind}},
                           "template": saved, "payload": payload, "_inflight_payload": deepcopy(payload),
                           "photos": [{"id": "photo", "checkpoint": "CARG.05"}]})
    # Future/ancient versions cannot be reinterpreted by assuming that an ID or
    # unit still has today's meaning. New migrations need an explicit contract.
    for version in (3, TEMPLATE["version"] + 1, 99):
        for status in ('draft', 'closed'):
            other = deepcopy(result[0])
            other['template']['version'] = version
            other['status'] = status
            result.append(other)
    collision = deepcopy(result[0])
    for payload_key in ('payload', '_inflight_payload'):
        collision[payload_key]['answers']['MAN.21'] = {'value': 'V'*8000, 'notes': 'N'*8000}
        collision[payload_key]['answers']['MAN.22'] = {'value': '', 'notes': 'G'*8000}
    result.append(collision)
    # Adjacent v7 checkpoints must move as a group, with the same map for
    # answers, signatures and original evidence. An authored NOK note may
    # have exactly the old suggested wording without being a suggestion.
    from app.maintenance_rules import TRIP_NOTE
    for generated in (True, False):
        old = deepcopy(result[1])
        keys = [f'MAN.{n}' for n in range(11, 23)]
        payload = {'answers': {key: {'value': 'NA', 'notes': key} for key in keys},
                   'signatures': {'FIN.02': {'photo_id': 'signed', 'signed_by': 'Ângela'}}}
        payload['answers']['MAN.12'] = {'value': '500 mA', 'assessment': 'NOK', 'notes': TRIP_NOTE}
        if generated:
            payload['answers']['MAN.12']['suggested_notes'] = TRIP_NOTE
        old.update(payload=payload, _inflight_payload=deepcopy(payload),
                   photos=[{'id': 'unchanged' if n == 0 else key, 'checkpoint': key} for n, key in enumerate(keys)])
        result.append(old)
    for configured in (None, {}, {"value": ""}, {"value": "0 ms"}, {"value": "200 ms"}, {"value": "NA"}):
        old = deepcopy(result[0])
        old["template"] = deepcopy(FROZEN_TEMPLATES[8])
        payload = {"answers": {"MAN.14": {"value": "301 ms", "assessment": "OK", "notes": "Medição / Field"}}}
        if configured is not None:
            payload["answers"]["MAN.12"] = configured
        old.update(payload=payload, _inflight_payload=deepcopy(payload))
        result.append(old)
    for prior in ("OK", "NOK"):
        old = deepcopy(result[-1])
        old["template"] = deepcopy(FROZEN_TEMPLATES[9])
        payload = {"answers": {"MAN.12": {"value": "200 ms"},
                               "MAN.14": {"value": "301 ms", "assessment": prior, "notes": "Medição / Field"}}}
        old.update(payload=payload, _inflight_payload=deepcopy(payload))
        result.append(old)
    dismissed = deepcopy(result[-1])
    payload = {"answers": {"MAN.14": {"value": "301 ms", "assessment": "NOK", "auto_assessment": "NOK", "notes": ""}}}
    dismissed.update(payload=payload, _inflight_payload=deepcopy(payload))
    assert corrected_draft_payload(payload, dismissed["template"], "draft") == payload
    result.append(dismissed)
    unavailable = deepcopy(result[-1])
    unavailable["payload"]["answers"]["MAN.12"] = {"value": "0 ms"}
    unavailable["payload"]["answers"]["MAN.14"] = {"value": "NA", "assessment": "OK", "notes": "Sem leitura / Field"}
    unavailable["_inflight_payload"] = deepcopy(unavailable["payload"])
    result.append(unavailable)
    return result


def native_projection(tmp_path, reports):
    binary = os.getenv('LEM_MIGRATION_BINARY')
    if not binary:
        pytest.skip('Set LEM_MIGRATION_BINARY to the native Lem-migration-projection executable')
    source, output = tmp_path/'input.json', tmp_path/'output.json'
    source.write_text(json.dumps(reports, ensure_ascii=False), encoding='utf-8')
    subprocess.run([str(Path(binary).resolve()), str(source), str(output)], check=True, timeout=20)
    return json.loads(output.read_text(encoding='utf-8'))


def test_v11_retirement_depends_on_intervention_and_keeps_permanent_keys(tmp_path):
    details = {"connectors": "2x CCS2, T2"}
    kinds = ("preventive", "corrective", "commissioning")
    requests = [dict(operation="connectors", template=TEMPLATE, details=details, kind=k) for k in kinds]
    generated = native_projection(tmp_path, requests)
    saved = for_charger(with_display_codes(V10_TEMPLATE), details)
    retired = {"EST.06", "CARG.05"}
    for kind, form in zip(kinds, generated, strict=True):
        assert form == for_charger(intervention_template(kind), details)
        commissioning = kind == "commissioning"
        assert not historical_keys(form)
        keys = {row["id"] for group in form["sections"] for row in group["items"]}
        assert retired & keys == (retired if commissioning else set())
        assert {"EST.07", "CARG.06", "CARG.01.03"} <= keys
        migrated = corrected_draft_template(saved, "draft", commissioning=commissioning)
        assert historical_keys(migrated) == (set() if commissioning else retired)
        assert [s for s in migrated["sections"] if s["id"] != "ANT"] == form["sections"]
        assert migrated["load_test_connectors"] == saved["load_test_connectors"]
        assert corrected_draft_template(saved, "closed") == saved


def test_maintained_migration_reaches_the_canonical_form():
    # Bumping shared/checklist-v1.json alone must fail the release checks. The
    # migration chain and native/server cases need to advance together.
    migrated = corrected_draft_template(LEGACY_TEMPLATE, 'draft')
    assert migrated['version'] == TEMPLATE['version']
    assert corrected_draft_template(migrated, 'draft') == migrated


def test_native_and_server_migrate_payload_and_lost_ack_identically(tmp_path):
    reports = cases()
    projected = native_projection(tmp_path, reports)
    for n, (original, actual) in enumerate(zip(reports, projected)):
        expected = project(original)
        assert actual == expected, f'Native/server projection differs in case {n}'
        assert actual['payload'] == actual['_inflight_payload'], f'Lost ACK becomes a false conflict in case {n}'
        assert project(expected) == expected, f'Migration is not idempotent in case {n}'
        assert [row['id'] for row in actual['photos']] == [row['id'] for row in original['photos']]
        ids = [item['id'] for section in actual['template']['sections'] for item in section['items']]
        assert len(ids) == len(set(ids)), f'Migration produced duplicate item IDs in case {n}'
    assert native_projection(tmp_path, projected) == projected


def test_nullable_old_draft_matches_pending_operations_and_round_trips(setup, tmp_path):
    client, headers, _, app, rid, _, _ = legacy_fixture(setup)
    path = "/api/reports/" + rid
    with app.state.factory() as db:
        stored = db.get(Report, rid)
        payload = deepcopy(stored.payload)
        payload["answers"].update({
            "EST.10": {"value": "NOK", "notes": None},
            "EST.18": {},
            "MAN.11": {"value": "0,03\u00a0A"},
            "MAN.12": {"value": "29\u202fmA", "notes": None},
            "MAN.21": {"value": "", "notes": "Medição / Field"},
            "MAN.22": None,
            "FIN.03": {"value": "Ângela — inspeção João / Field", "notes": None},
        })
        stored.payload = payload
        db.commit()

    report = {
        "status": "draft", "template": LEGACY_TEMPLATE, "payload": payload,
        "_inflight_payload": payload, "_inflight_delete_payload": payload,
        "_inflight_photo_replacement": {"payload": payload, "operation": "unchanged"},
    }
    projected = client.get(path, headers=headers).json()
    expected = projected["payload"]
    assert expected["retired_answers"]["EST.10"] == payload["answers"]["EST.10"]
    assert expected["answers"]["MAN.11"]["value"] == "30 mA"
    assert expected["answers"]["MAN.13"]["value"] == "29 mA"
    assert expected["answers"]["FIN.03"]["notes"] == payload["answers"]["FIN.03"]["value"]
    assert expected["answers"]["MAN.24"]["notes"] == "Medição / Field"
    assert "photos" not in report
    native, = native_projection(tmp_path, [report])
    assert "photos" not in native
    for field in ("payload", "_inflight_payload", "_inflight_delete_payload"):
        assert native[field] == expected
    assert native["_inflight_photo_replacement"] == {"payload": expected, "operation": "unchanged"}
    assert native_projection(tmp_path, [native]) == [native]
    saved = client.put(path, headers=headers, json={
        "status": "draft", "payload": expected, "charger_id": projected["charger_id"],
        "checklist_version": TEMPLATE["version"], "base_revision": projected["revision"],
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["payload"] == expected


def test_generated_connector_questions_inherit_all_template_rules(tmp_path):
    schema = deepcopy(TEMPLATE)
    prototype = next(i for s in schema['sections'] for i in s['items'] if i['id'].startswith('CARG.01.'))
    # A future rule/help addition must survive expansion to physical connectors.
    # Move the prototype, keeping its ID but renumbering it and all its slots.
    group = next(group for group in schema["sections"] if group["id"] == "CARG")
    group["items"].remove(prototype)
    schema["sections"][0]["items"].insert(2, prototype)
    prototype.update(display_code="TEST.17.01", photo_always=True, help='Instrução do formulário', future_rule={'revision': 2})
    details = {'connectors': '2x AC Type 2; CCS2'}
    expected = for_charger(schema, details)
    generated = [i for s in expected['sections'] for i in s['items'] if i['id'].startswith('CARG.01.')]
    assert len(generated) == 3
    assert expected["sections"][0]["items"][2:5] == generated
    assert [item["display_code"] for item in generated] == ["TEST.17.01", "TEST.17.02", "TEST.17.03"]
    for item in generated:
        for key, value in prototype.items():
            if key not in ('id', 'label', 'display_code'):
                assert item.get(key) == value, f'Connector expansion dropped {key}'
    actual = native_projection(tmp_path, [{'operation': 'connectors', 'template': schema, 'details': details}])
    assert actual == [expected]


def test_maximum_legacy_notes_survive_merge_save_reload_and_export(setup, tmp_path):
    from io import BytesIO
    from pypdf import PdfReader
    from zipfile import ZipFile
    from test_workflow import add_signature
    c, h, _, app, rid, _, _ = legacy_fixture(setup)
    path = '/api/reports/'+rid
    # Each source field satisfied the former 8000-character limit. Their
    # concatenation is valid historical work, not newly oversized input.
    notes = {key: (key+' texto ') * 500 for key in ('FINAL-V', 'FINAL-N', 'CLEAN', 'GENERAL')}
    notes.update({key: (key+' texto ') * 500 for key in ('MAN-OLD-V', 'MAN-OLD-N', 'MAN-CUR-N')})
    assert all(len(text) <= 8000 for text in notes.values())
    with app.state.factory() as db:
        stored = db.get(Report, rid)
        payload = deepcopy(stored.payload)
        payload['answers']['FIN.03'] = {'value': notes['FINAL-V'], 'notes': notes['FINAL-N']}
        payload['answers']['EST.10']['notes'] = notes['CLEAN']
        payload['answers']['EST.18'] = {'value': '', 'notes': notes['GENERAL']}
        payload['answers']['MAN.21'] = {'value': notes['MAN-OLD-V'], 'notes': notes['MAN-OLD-N']}
        payload['answers']['MAN.22'] = {'value': '', 'notes': notes['MAN-CUR-N']}
        stored.payload = payload
        db.commit()
    projected = c.get(path, headers=h).json()
    final_text = notes['FINAL-V']+'\n'+notes['FINAL-N']
    equipment_text = notes['GENERAL']+'\n'+notes['CLEAN']
    assert len(final_text) > 8000 and len(equipment_text) > 8000
    assert projected['payload']['answers']['FIN.03']['notes'] == final_text
    maintenance_text = '\n'.join(notes[key] for key in ('MAN-CUR-N', 'MAN-OLD-V', 'MAN-OLD-N'))
    assert len(maintenance_text) == 24002
    assert projected['payload']['answers']['MAN.24']['notes'] == maintenance_text
    data = {'charger_id': projected['charger_id'], 'base_revision': projected['revision'],
            'checklist_version': TEMPLATE["version"], 'status': 'draft', 'payload': projected['payload']}
    saved = c.put(path, headers=h, json=data)
    assert saved.status_code == 200, saved.text
    assert c.get(path, headers=h).json()['payload'] == saved.json()['payload']
    data['payload']['answers']['MAN.23'] = {'value': 'NA', 'notes': 'Ensaio não aplicável'}
    data['payload']['answers']['MAN.12'] = {'value': '750 ms'}
    data['payload']['answers']['MAN.14'] = {'value': 'NA', 'notes': 'Não testado'}
    add_signature(c, h, rid, data['payload'], revision=saved.json()['revision'])
    data.update(status='closed', base_revision=saved.json()['revision'])
    closed = c.put(path, headers=h, json=data)
    assert closed.status_code == 200, closed.text
    export = c.get(path+'/bundle', headers=h)
    assert export.status_code == 200, export.text[:100]
    with ZipFile(BytesIO(export.content)) as archive:
        document = json.loads(archive.read(next(name for name in archive.namelist() if name.endswith(".json"))))
        assert document['payload']['answers']['FIN.03']['notes'] == final_text
        assert document['payload']['answers']['EST.18']['notes'] == equipment_text
        assert document['payload']['answers']['MAN.24']['notes'] == maintenance_text
        pdf = archive.read(document['identifier']+'.pdf')
        (tmp_path/'merged-notes.pdf').write_bytes(pdf)
        # Qt can wrap at hyphens, including across a page boundary. Remove only
        # this fixture's repeated headers/footers before counting complete markers;
        # a raw substring count would mistake normal pagination for lost content.
        decoration = {'Lem · Relatório de manutenção PCVE',
                      'Lem · '+document['snapshot']['charger']['external_id']}
        lines = [line for page in PdfReader(BytesIO(pdf)).pages for line in page.extract_text().splitlines()
                 if line not in decoration and not re.fullmatch(r'Página \d+', line)]
        text = re.sub(r'\s+', '', ''.join(lines))
        for marker in notes:
            assert text.count(marker) == 500, f'PDF lost some {marker} text across page breaks'


def test_rejected_frozen_upload_can_reopen_as_current_draft_atomically(setup):
    c, h, _, app, rid, pids, png = legacy_fixture(setup)
    with app.state.factory() as db:
        stored = db.get(Report, rid)
        stored.template = {**stored.template, 'frozen_upload': True}
        db.commit()
    path = '/api/reports/'+rid
    frozen = c.get(path, headers=h).json()
    ordinary = deepcopy(frozen)
    ordinary['template'].pop('frozen_upload')
    upgraded = project(ordinary)
    data = {'charger_id': frozen['charger_id'], 'base_revision': frozen['revision'],
            'checklist_version': TEMPLATE["version"], 'status': 'draft', 'payload': upgraded['payload']}
    # Stale and malformed reopen requests must not even remove the marker.
    stale = c.put(path, headers=h, json={**data, 'base_revision': 99})
    assert stale.status_code == 409
    invalid = deepcopy(data); invalid['payload']['answers']['MAN.01'] = 123
    assert c.put(path, headers=h, json=invalid).status_code == 422
    assert c.get(path, headers=h).json() == frozen
    saved = c.put(path, headers=h, json=data)
    assert saved.status_code == 200, saved.text
    assert saved.json()['template']['version'] == 11
    assert 'frozen_upload' not in saved.json()['template']
    assert c.get(path, headers=h).json()['payload'] == upgraded['payload']
    assert {p['checkpoint'] for p in saved.json()['photos']} == {'MAN.24', 'EST.18'}
    for pid in pids:
        assert c.get(path+'/photos/'+pid, headers=h).content == png


@pytest.mark.parametrize('bad_answers', [[], {'FIN.03': {'value': 123, 'notes': 'Text'}},
    {'FIN.03': {'value': 'Text', 'notes': []}}, {'FIN.03': {'value': '', 'notes': 'x'*32001}}])
def test_projection_still_rejects_malformed_or_oversized_input(setup, bad_answers):
    from test_export_resources import make_report
    c, h, contract, _ = setup
    rid = make_report(c, h, contract)
    path = '/api/reports/'+rid
    before = c.get(path, headers=h).json()
    result = c.put(path, headers=h, json={'charger_id': before['charger_id'],
        'base_revision': before['revision'], 'checklist_version': TEMPLATE["version"], 'status': 'draft',
        'payload': {'answers': bad_answers}})
    assert result.status_code == 422, result.text
    assert c.get(path, headers=h).json() == before


@pytest.mark.parametrize("already_synced", [False, True])
def test_v11_offline_history_is_imported_once_and_media_survive_retry(setup, already_synced):
    client, headers, contract, app = setup
    upload(client, headers, contract["id"], True).raise_for_status()
    charger = client.get(f"/api/contracts/{contract['id']}/chargers", headers=headers).json()[0]
    rid, pid = str(uuid4()), str(uuid4())
    path = "/api/reports/" + rid
    contents = BytesIO()
    Image.new("RGB", (37, 45), "blue").save(contents, "PNG")
    photo = ("Estação.png", contents.getvalue(), "image/png")
    note = "Ângela — inspeção João / Field"
    payload = {"answers": answers()}
    payload["answers"]["EST.06"] = {"value": "NOK", "notes": note}
    # CARG.05 only has a photo. Its transfer can finish after a lost draft ACK.
    request = dict(charger_id=charger["id"], checklist_version=11, status="draft",
                   base_revision=0, payload=payload, v10_draft_media={pid: "CARG.05"})
    if already_synced:
        original = {**request, "payload": {"answers": {}}}
        del original["v10_draft_media"]
        client.put(path, headers=headers, json=original).raise_for_status()
        with app.state.factory() as db:
            stored = db.get(Report, rid)
            stored.template = for_charger(V10_TEMPLATE, charger["details"])
            stored.payload = {"answers": {"EST.06": {"value": "OK", "notes": "Original"}}}
            db.commit()
        projected = client.get(path, headers=headers).json()
        assert historical_keys(projected["template"]) == {"EST.06", "CARG.05"}
        request["base_revision"] = 1
        omitted = deepcopy(request)
        del omitted["payload"]["answers"]["EST.06"]
        assert client.put(path, headers=headers, json=omitted).status_code == 422

    invalid = {**request, "v10_draft_media": {pid: "SEG.01"}}
    assert client.put(path, headers=headers, json=invalid).status_code == 422
    saved = client.put(path, headers=headers, json=request)
    assert saved.status_code == 200, saved.text
    revision = saved.json()["revision"]
    assert client.put(path, headers=headers, json=request).status_code == 409
    recovered = client.get(path, headers=headers).json()
    assert recovered["payload"] == saved.json()["payload"]
    assert recovered["template"]["pending_v10_media"] == {pid: "CARG.05"}
    assert historical_keys(recovered["template"]) == {"EST.06", "CARG.05"}
    altered = deepcopy(request)
    altered["base_revision"] = revision
    altered["payload"]["answers"]["EST.06"]["notes"] = "Changed"
    assert client.put(path, headers=headers, json=altered).status_code == 422

    add_signature(client, headers, rid, payload, revision=revision)
    close = {**request, "base_revision": revision, "status": "closed"}
    assert client.put(path, headers=headers, json=close).status_code == 409
    data = {"base_revision": revision, "checkpoint": "CARG.05"}
    route = path + "/photos/"
    assert client.put(route + str(uuid4()), headers=headers, files={"file": photo}, data=data).status_code == 409
    for _ in range(2):
        client.put(route + pid, headers=headers, files={"file": photo}, data=data).raise_for_status()
    assert client.delete(route + pid, headers=headers, params={"base_revision": revision}).status_code == 409
    final = client.put(path, headers=headers, json=close)
    assert final.status_code == 200, final.text
    assert "pending_v10_media" not in final.json()["template"]
    bundle = client.get(path + "/bundle", headers=headers)
    bundle.raise_for_status()
    with ZipFile(BytesIO(bundle.content)) as archive:
        assert contents.getvalue() in [archive.read(f) for f in archive.namelist() if pid in f]
        pdf = PdfReader(BytesIO(archive.read(next(f for f in archive.namelist() if f.endswith(".pdf")))))
        text = " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)
        assert note in text and "EST.06" in text and "CARG.05" in text


def test_v10_frozen_closure_then_correction_keeps_original_until_commit(setup):
    from test_report_corrections import body, start
    from test_report_delete import evidence_digest

    client, auth, contract, app = setup
    headers = {**auth, "X-Lem-Client-Platform": "windows"}
    upload(client, headers, contract["id"], True).raise_for_status()
    charger = client.get(f"/api/contracts/{contract['id']}/chargers", headers=headers).json()[0]
    rid = str(uuid4())
    path = "/api/reports/" + rid
    payload = {"answers": answers(), "started": "2026-11-01T09:00:00Z", "finished": "2026-11-01T10:00:00Z"}
    for key in ("EST.06", "CARG.05"):
        payload["answers"][key] = {"value": "NA", "notes": "Inspeção Ângela / Not available"}
    staged = dict(charger_id=charger["id"], checklist_version=10, frozen_history=True,
                  base_revision=0, status="draft", payload=payload)
    client.put(path, headers=headers, json=staged).raise_for_status()
    assert client.get(path, headers=headers).json()["template"]["version"] == 10
    add_signature(client, headers, rid, payload)
    result = client.put(path, headers=headers, json={**staged, "status": "closed", "base_revision": 1})
    result.raise_for_status()
    original = client.get(path, headers=headers).json()
    assert original["template"]["version"] == 10
    case = (client, headers, contract, app, original)
    working = start(case)
    assert working["template"]["version"] == 11
    assert historical_keys(working["template"]) == {"EST.06", "CARG.05"}
    target = "/api/reports/" + working["id"]
    request = body(working)
    rejected = deepcopy(request)
    del rejected["payload"]["answers"]["CARG.05"]
    assert client.post(target + "/correction/commit", headers=headers, json=rejected).status_code == 422
    assert client.get(path, headers=headers).json() == original
    client.delete(target, headers=headers, params={
        "base_revision": working["revision"], "evidence_digest": evidence_digest(working)
    }).raise_for_status()
    assert client.get(path, headers=headers).json() == original
    replacement = start(case)
    commit = "/api/reports/" + replacement["id"] + "/correction/commit"
    for _ in range(2):
        saved = client.post(commit, headers=headers, json=body(replacement))
        assert saved.status_code == 200, saved.text
        assert saved.json()["payload"]["answers"]["CARG.05"] == payload["answers"]["CARG.05"]
        assert saved.json()["photos"][0]["digest"] == original["photos"][0]["digest"]
    assert client.get(path, headers=headers).status_code == 410
