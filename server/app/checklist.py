# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""Freeze one load-test question per physical connector when creating an intervention."""

from copy import deepcopy
from collections import Counter
import re
import json
import os
from pathlib import Path

SHARED = Path(__file__).resolve().parents[2] / "shared"
TEMPLATE = json.loads(Path(os.getenv("CHECKLIST_FILE", SHARED / "checklist-v1.json")).read_text(encoding="utf-8"))
# Pin the last numbered form. A future template must never redefine the
# intermediate steps used to read v6-v9 drafts or corrections.
V10_TEMPLATE = json.loads((SHARED / "checklist-v10.json").read_text(encoding="utf-8"))
# Closed offline uploads retain the exact form that signed off their evidence.
FROZEN_TEMPLATES = {version: json.loads((SHARED / f"checklist-v{version}.json").read_text(encoding="utf-8"))
                    for version in (6, 7, 8, 9)}
FROZEN_TEMPLATES[10] = V10_TEMPLATE
RETIRED_IN_V11 = frozenset({"EST.06", "CARG.05"})


ALIASES = {
    "AC": "AC (tipo não indicado)",
    "T2": "AC Type 2",
    "ACTYPE2": "AC Type 2",
    "ACTIPO2": "AC Type 2",
    "TYPE2": "AC Type 2",
    "TIPO2": "AC Type 2",
    "MENNEKES": "AC Type 2",
    "MENNEKESTYPE2": "AC Type 2",
    "MENNEKESTIPO2": "AC Type 2",
    "CCS": "CCS2",
    "CCS2": "CCS2",
    "CCSTYPE2": "CCS2",
    "CCSCOMBO2": "CCS2",
    "COMBO2": "CCS2",
    "CCS1": "CCS1",
    "CHADEMO": "CHAdeMO",
    "MASTHOOD": "MastHood",
}


def connector_text(value):
    """Rename stored connector terminology without changing counts or other text."""
    return re.sub(r"\bMennekes\s+(?:Type|Tipo)\s*2\b", "AC Type 2", value, flags=re.I)


def connector_alias(text):
    """Normalize one expanded name without interpreting any counts a second time."""
    name = " ".join(text.split())
    key = re.sub(r"[^A-Z0-9]", "", name.upper())
    return ALIASES.get(key, name)


_PREFIX = re.compile(r"(\d+)\s*[x×]\s*(.+)", re.I)
_SUFFIX = re.compile(r"(.+?)\s*[x×]\s*(\d+)", re.I)


def connector_names(value, *, reject_ambiguous=False):
    """Expand once to match the client, including on historical station records.

    New catalogue writes must reject a second multiplier, even on the same side.
    """
    raw = value if isinstance(value, list) else [value]
    result = []
    for entry in raw:
        if not isinstance(entry, str) or entry.strip().upper() == "N/A":
            continue
        # Missing-value markers must not become fictional connectors N and A.
        entry = re.sub(r"\bN\s*/\s*A\b", "NA", entry, flags=re.I)
        for token in re.split(r"[,;|/\n]+", entry):
            text = " ".join(token.split())
            if not text or text.upper() in ("NA", "N/A", "NÃO INDICADO", "-"):
                continue
            count = 1
            prefix = _PREFIX.fullmatch(text)
            suffix = _SUFFIX.fullmatch(text)
            if prefix:
                count, text = int(prefix[1]), prefix[2].strip()
            elif suffix:
                text, count = suffix[1].strip(), int(suffix[2])
            if reject_ambiguous and (prefix or suffix) and (_PREFIX.fullmatch(text) or _SUFFIX.fullmatch(text)):
                raise ValueError("Indique a quantidade uma só vez por conector, por exemplo 2 x CCS2.")
            if text.upper() in ("NA", "N/A", "NÃO INDICADO", "-"):
                continue
            if not 1 <= count <= 64 or len(result) + count > 64 or len(text) > 80:
                raise ValueError("Configuração de conectores inválida (máximo 64 conectores).")
            if not re.search(r"[A-Za-z]", text):
                raise ValueError("Tipo de conector inválido.")
            text = connector_alias(text)
            # Repeated unknown types use the spelling of their first occurrence.
            text = next((x for x in result if x.casefold() == text.casefold()), text)
            result.extend([text] * count)
    return result


def display_code(item):
    """The saved human-readable code is never an answer or evidence key."""
    return item.get("display_code", item["id"])


def validate_identities(template):
    """Reject ambiguous forms before indexing by ID or storing any evidence."""
    ids, codes = set(), set()
    for section in template["sections"]:
        for item in section["items"]:
            key, code = item["id"], display_code(item)
            if (not isinstance(key, str) or len(key) > 30
                    or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", key)
                    or key in ids):
                raise ValueError("Identificador de pergunta inválido ou repetido")
            if not isinstance(code, str) or not code.strip() or code in codes:
                raise ValueError("Código de pergunta inválido ou repetido")
            ids.add(key)
            codes.add(code)


def with_display_codes(template):
    """Backfill metadata only after all legacy ID remaps, using the saved form."""
    if template.get("version") != 10 or all(
        "display_code" in item for section in template["sections"] for item in section["items"]
    ):
        return template
    result = deepcopy(template)
    for section in result["sections"]:
        for item in section["items"]:
            if "display_code" in item:
                continue
            key = item["id"]
            item["display_code"] = key
            if key.startswith("QVE."):
                item.setdefault("copy_group", "QVE")
            elif re.fullmatch(r"MAN\.(0[4-9]|10|20)", key):
                item.setdefault("copy_group", "MAN")
            if section["id"] != "ANT" and key in ("MAN.16", "MAN.17", "MAN.18", "MAN.19"):
                item.setdefault("na_notes_default", "Não realizado")
    return result


def for_charger(template, details):
    return _expand_connectors(template, connector_names(details.get("connectors")))


def _expand_connectors(template, names):
    """Expand an already parsed physical list exactly once, in its saved order."""
    source = deepcopy(template)
    counts = Counter(names)
    seen = Counter()
    validate_identities(source)
    source["load_test_connectors"] = names
    prototype = next((item for section in source["sections"] for item in section["items"]
                      if item["id"] in ("CARG.01.01", "PC03.01.01")), None)
    if prototype is None:
        return source
    # Slot IDs follow the frozen connector list, even if the question moves.
    prefix = prototype["id"][:-2]
    first_code = display_code(prototype)
    code_prefix = first_code[:-2] if first_code.endswith(".01") else first_code + "."
    items = []
    for index, name in enumerate(names or ["tipo não indicado"], 1):
        seen[name] += 1
        suffix = f" #{seen[name]}" if counts[name] > 1 else ""
        # Inherit the complete prototype: newly added rules/help must apply to
        # every physical connector, without maintaining a second field allowlist.
        item = deepcopy(prototype)
        item.update(
            id=f"{prefix}{index:02d}",
            label="Teste de carga do conector " + name + suffix,
            kind=prototype.get("kind", "status"),
            photo_required=prototype.get("photo_required", False),
            na_notes_required=prototype.get("na_notes_required", False),
            na_notes_default=prototype.get("na_notes_default", ""),
        )
        if "display_code" in prototype:
            item["display_code"] = f"{code_prefix}{index:02d}"
        items.append(item)
    for section in source["sections"]:
        expanded = []
        for original in section["items"]:
            if original is prototype:
                expanded.extend(items)
            else:
                expanded.append(original)
        section["items"] = expanded
    validate_identities(source)
    return source


def historical_keys(template):
    return {item["id"] for section in template["sections"] if section["id"] == "ANT"
            for item in section["items"]}


def _append_history(layout, archived):
    if archived:
        used = {display_code(item) for section in layout["sections"] for item in section["items"]}
        serial = 1
        for item in archived:
            # Only the display code changes. Answers, assessments and every media
            # checkpoint retain their immutable key, including evidence-only rows.
            if not item.get("archived") or display_code(item) in used or not display_code(item).startswith("ANT."):
                while f"ANT.{serial:03d}" in used:
                    serial += 1
                item["display_code"] = f"ANT.{serial:03d}"
            used.add(display_code(item))
            item["archived"] = True
            item.pop("copy_group", None)
        layout["sections"].append(dict(id="ANT", title="ANT - Registos anteriores", items=archived))


def is_commissioning(snapshot):
    return (snapshot.get("intervention") or {}).get("kind") == "commissioning"


def v11_template(saved, *, commissioning=False):
    """Move only the two retired keys, retaining the exact saved connector slots."""
    result = deepcopy(with_display_codes(saved))
    result.update(version=11, layout_from_versions=[10])
    if commissioning:
        return result

    archived = [item for section in result["sections"] if section["id"] == "ANT"
                for item in section["items"]]
    result["sections"] = [section for section in result["sections"] if section["id"] != "ANT"]
    for section in result["sections"]:
        active = []
        for item in section["items"]:
            if item["id"] in RETIRED_IN_V11:
                archived.append(dict(item, archived=True, archive_version=10,
                                     original_code=display_code(item),
                                     original_section=section.get("title") or section["id"]))
            else:
                active.append(item)
        section["items"] = active
    _append_history(result, archived)
    return result


def intervention_template(kind):
    """Commissioning keeps the full v10 question set under the v11 protocol."""
    if kind == "commissioning" and TEMPLATE["version"] == 11:
        return v11_template(V10_TEMPLATE, commissioning=True)
    return TEMPLATE


def template_for_snapshot(snapshot):
    return intervention_template((snapshot.get("intervention") or {}).get("kind"))


def correction_layout(saved, current):
    """Reconcile a *new* editing copy by permanent key, never by position.

    Finish all known semantic migrations first. Only versions explicitly
    declared layout-compatible can skip a dedicated migration. Keep physical
    connector slots frozen, even if the live charger has since changed.
    """
    if not current or saved.get("id") != current["id"]:
        return saved
    version = saved.get("version")
    if type(version) is not int:
        return saved
    if version != current["version"] and not (
            version < current["version"] and version in current.get("layout_from_versions", [])):
        return saved
    layout = _expand_connectors(current, saved.get("load_test_connectors", []))
    validate_identities(saved)
    if any(section["id"] == "ANT" for section in layout["sections"]):
        raise ValueError("A secção ANT está reservada para o histórico")

    old = {item["id"]: (section, item) for section in saved["sections"]
           if section["id"] != "ANT" for item in section["items"]}
    archived = [deepcopy(item) for section in saved["sections"]
                if section["id"] == "ANT" for item in section["items"]]
    active = {item["id"] for section in layout["sections"] for item in section["items"]}
    if active.intersection(historical_keys(saved)):
        raise ValueError("Não reutilize o identificador de uma pergunta arquivada")

    # New rows start blank. Retained rows keep their data and connector names.
    # Changes to evidence requirements also need an explicit migration. An
    # omitted boolean flag and an explicit false have the same default.
    evidence_flags = ("photo_required", "photo_always", "media_disabled", "signature_required")
    for section in layout["sections"]:
        for item in section["items"]:
            if item["id"] not in old:
                continue
            _, previous = old[item["id"]]
            definition_changed = any(
                item.get(field) != previous.get(field)
                for field in ("kind", "measurement_key", "measurement_unit", "supports_signature")
            )
            evidence_changed = any(
                item.get(flag, False) != previous.get(flag, False) for flag in evidence_flags
            )
            if definition_changed or evidence_changed:
                raise ValueError("Esta alteração de pergunta exige uma migração de dados")
            if item["id"].startswith("CARG.01."):
                item["label"] = previous["label"]

    for key, (section, item) in old.items():
        if key in active:
            continue
        archived.append(dict(deepcopy(item), archived=True, archive_version=version,
                             original_code=display_code(item), original_section=section.get("title") or section["id"]))
    _append_history(layout, archived)
    # A template from before connector expansion may omit this list entirely.
    if "load_test_connectors" not in saved:
        layout.pop("load_test_connectors", None)
    result = {**saved, **layout}
    validate_identities(result)
    return result


def corrected_draft_template(template, status, *, upgrade=True, commissioning=False):
    """Apply current v6 draft rules/order and optional notes, preserving closed history."""
    if status != "draft" or (upgrade and template.get("frozen_upload")):
        return template
    if template.get("version") == 10 and upgrade:
        return v11_template(template, commissioning=commissioning)
    if template.get("version") in (8, 9) and upgrade:
        from .maintenance_migration import trip_mode_template
        return v11_template(trip_mode_template(template), commissioning=commissioning)
    if template.get("version") not in (6, 7):
        return template
    result = deepcopy(template)
    for section in result["sections"]:
        if section["id"] == "SITE":
            section["title"] = "SITE - Posto de carregamento"
        for item in section["items"]:
            if item["id"] in ("MAN.12", "MAN.18"):
                item["reading_required"] = True
            # Also remove the retired hint from templates already saved as v7.
            if item["id"] == "MAN.18":
                item.pop("help", None)
            if item["id"] == "MAN.12":
                item.update(photo_required=True, photo_always=False)
            if item["id"] == "SEG.01":
                item["na_notes_required"] = True
            if item["id"] == "MAN.02":
                item.update(kind="status", na_notes_required=False)
            if item["id"] == "MAN.19":
                item["kind"] = "status"
    current_rules = {'SITE.01': {'label': 'Verifique a limpeza geral do posto de carregamento'},
     'SITE.05': {'label': 'Verifique possíveis sinais de vandalismo (cabos cortados, fechadura forçada, carregador danificado, etc.)'},
     'SITE.02': {'na_notes_required': True, 'na_notes_default': 'Sem sinalização horizontal'},
     'SITE.03': {'na_notes_required': True, 'na_notes_default': 'Sem sinalética vertical'},
     'SITE.04': {'na_notes_required': True, 'na_notes_default': 'Sem proteção mecânica'},
     'QVE.02': {'na_notes_required': True,
                'na_notes_default': 'Não testado devido a veículo em carga',
                'label': 'Botoneira de emergência - Verifique o correto funcionamento'},
     'QVE.04': {'na_notes_required': True},
     'QVE.09': {'na_notes_required': True,
                'na_notes_default': 'Apertos não verificados devido a veículo em carga'},
     'QVE.10': {'na_notes_required': True, 'na_notes_default': 'QVE sem sinalética'},
     'QVE.11': {'na_notes_required': True, 'na_notes_default': 'Não testado devido a veículo em carga'},
     'QVE.12': {'na_notes_required': True, 'na_notes_default': 'Não testado devido a veículo em carga'},
     'EST.01': {'na_notes_required': True},
     'EST.16': {'na_notes_required': True},
     'EST.17': {'na_notes_required': True},
     'MAN.12': {'na_notes_required': True,
                'na_notes_default': 'Não testado devido a veículo em carga',
                'photo_always': False},
     'MAN.13': {'na_notes_required': True, 'na_notes_default': 'Não testado devido a veículo em carga'},
     'MAN.18': {'na_notes_required': True},
     'MAN.20': {'na_notes_required': True,
                'na_notes_default': 'Apertos não verificados devido a veículo em carga'},
     'MAN.02': {'na_notes_required': False},
     'FIN.03': {'kind': 'notes', 'optional': True, 'label': 'Observações gerais finais'},
     'FIN.02': {'signature_required': True, 'media_disabled': True, 'notes_visible': True},
     'QVE.01': {'label': 'Botoneira de emergência - Verifique integridade'},
     'QVE.03': {'na_notes_default': 'Botoneira sem dupla sinalização', 'label': 'Botoneira de emergência - Verifique a dupla sinalização'}}
    for section in result["sections"]:
        for item in section["items"]:
            item.update(current_rules.get(item["id"], {}))
            if item["id"] == "EST.15" and result["version"] == 7:
                item["label"] = item["label"].replace("(POS)", "(TPM)")
                if item.get("na_notes_default") == "Sem POS":
                    item["na_notes_default"] = "Sem TPM"
            # Apply to editable v6 drafts only; closed history keeps its saved rules.
            if "MAN.14" <= item["id"] <= "MAN.18":
                item.update(photo_required=True, photo_always=False, na_notes_required=True)
            if item["id"] in ("MAN.11", "MAN.12"):
                item["label"] = item["label"].replace("corrente", "intensidade")
            if item["id"].startswith("CARG.01."):
                item["na_notes_default"] = "Veículo usado não compatível"
    order = ['SEG','SITE','QVE','EST','MAN','CARG','FIN']
    result['sections'].sort(key=lambda s: order.index(s['id']) if s['id'] in order else len(order))
    for section in result['sections']:
        if section['id'] == 'SEG':
            for item in section['items']:
                if item['id'] in {f'SEG.{n:02d}' for n in range(2,7)}:
                    item.pop("notes_disabled", None)
                    item.update(notes_button_hidden=True, media_disabled=True)
                    if item["id"] in ("SEG.02", "SEG.04"):
                        item["na_notes_required"] = True
            if not any(i['id']=='SEG.07' for i in section['items']):
                section['items'].append(dict(id='SEG.07',label='Observações gerais de segurança',kind='notes',photo_required=False,optional=True))
    for group, key, label in [('CARG','CARG.07','Observações gerais dos ensaios de carregamento'), ('EST','EST.18','Observações gerais do equipamento'), ('SITE','SITE.06','Observações gerais do local'), ('QVE','QVE.14','QVE - Observações gerais'), ('MAN','MAN.22' if result.get('version') == 7 else 'MAN.21','Observações gerais da manutenção')]:
        for section in result['sections']:
            if section['id']==group and not any(i['id']==key for i in section['items']):
                section['items'].append(dict(id=key,label=label,kind='notes',photo_required=False,optional=True))
    from .maintenance_migration import upgrade_template
    if upgrade:
        from .maintenance_migration import trip_mode_template
        return v11_template(trip_mode_template(upgrade_template(result)), commissioning=commissioning)
    return result


def corrected_draft_payload(payload, template, status, *, upgrade=True, target_template=None):
    """Migrate editable legacy content; call with its ORIGINAL template/version."""
    if status != "draft" or (upgrade and template.get("frozen_upload")):
        return payload
    if template.get("version") not in (6, 7, 8, 9, 10, 11):
        return payload
    result = deepcopy(payload)
    answers = result.get("answers", {})
    if not isinstance(answers, dict):
        return result  # HTTP validation reports malformed input, not a migration error.
    archived = historical_keys(target_template or template)
    if upgrade and target_template is None and template["version"] <= 10:
        archived.update(RETIRED_IN_V11)
    if upgrade:
        # Older drafts can store untouched text as null. Normalize only the
        # editable copy, preserving the original v6 entries for retired_answers.
        for key, entry in answers.items():
            retiring = template["version"] == 6 and (
                key == "EST.10" or (key == "MAN.21" and "MAN.22" in answers)
            )
            if key in archived or retiring:
                continue
            if entry is None:
                answers[key] = {}
            elif isinstance(entry, dict):
                for field in ("value", "notes"):
                    if field in entry and entry[field] is None:
                        entry[field] = ""
    answer = {} if "FIN.03" in archived else answers.get("FIN.03", {})
    value = answer.get("value", "") if isinstance(answer, dict) else ""
    if isinstance(value, str) and value and isinstance(answer.get("notes", ""), str):
        notes = answer.get("notes", "")
        answer["notes"] = value if not notes or notes == value else value + "\n" + notes
        answer["value"] = ""
    if upgrade and template.get("version") == 6:
        from .maintenance_migration import upgrade_payload
        result = upgrade_payload(result)
    if upgrade and template.get("version") in (6, 7):
        from .maintenance_migration import trip_time_payload
        result = trip_time_payload(result)
    if upgrade and template.get("version") in (6, 7, 8, 9) and isinstance(result.get("answers"), dict):
        from .maintenance_rules import apply_assessments, instantaneous_trip
        previous = result["answers"].get("MAN.14")
        # A v9 technician could already have dismissed the automatic instantaneous-trip note.
        keep_note = (template["version"] == 9 and instantaneous_trip(result["answers"])
                     and isinstance(previous, dict) and previous.get("auto_assessment") == "NOK")
        result["answers"] = apply_assessments(result["answers"], offer_suggestions=not keep_note,
                                              version=10, trip_time_only=True)
    return result
