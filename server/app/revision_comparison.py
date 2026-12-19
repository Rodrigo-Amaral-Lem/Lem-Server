# SPDX-License-Identifier: GPL-3.0-only
"""Read-only, directional comparison of two saved report documents."""
from collections import defaultdict, deque
from dataclasses import dataclass, field

from .checklist import display_code
from .maintenance_migration import upgrade_checkpoint
from .maintenance_rules import untouched


@dataclass
class Question:
    code: str
    item: dict = field(default_factory=dict)
    section: str = ""
    archived: bool = False
    answer: dict = field(default_factory=dict)
    evidence: list = field(default_factory=list)


def _index(document, other_version):
    """Match saved keys, never display numbers. Only apply known historical ID moves."""
    template = document["template"]
    version = template.get("version") or 0
    payload = document["payload"]
    answers = payload.get("answers") or {}
    items = {item["id"]: (section, item) for section in template.get("sections", [])
             for item in section["items"]}
    photos = document.get("photos", [])
    keys = dict.fromkeys([*items, *answers, *(photo["checkpoint"] for photo in photos)])
    questions = {}
    by_checkpoint = {}
    for key in keys:
        section, item = items.get(key, ({}, {"id": key}))
        answer = answers.get(key) or {}
        archived = section.get("id") == "ANT" or item.get("archived", False)
        code = display_code(item)
        identity = upgrade_checkpoint(key, version)

        if version < 6:
            # Even identical numbers on very old and current forms can mean different things.
            identity = (version, key)
        elif archived and "original_item" in item and (item.get("archive_version") or 0) < 6:
            # legacy_correction.project split each answer into up to two historical notes.
            if key.endswith(".OBS"):
                continue
            identity = (item.get("archive_version") or 0, item["original_code"])
            item = item["original_item"]
            answer = dict(answer.get("legacy_metadata") or {}, value=answer.get("notes"),
                          notes=(answers.get(key + ".OBS") or {}).get("notes"))
        elif version == 6 and (key == "EST.10" or (key == "MAN.21" and "MAN.22" in keys)):
            # A merged answer has its own preserved copy. Do not overwrite the destination.
            identity = ("retired", key)

        question = Question(code, item, section.get("title") or section.get("id", ""), archived, answer)
        questions[identity] = by_checkpoint[key] = question

    for key, answer in (payload.get("retired_answers") or {}).items():
        questions["retired", key] = Question(key, archived=True, answer=answer or {})

    signatures = {sig["photo_id"]: sig for name in ("signatures", "legacy_signatures")
                  for sig in (payload.get(name) or {}).values() if isinstance(sig, dict) and sig.get("photo_id")}
    for photo in photos:
        signature = signatures.get(photo["id"])
        checkpoint = photo["checkpoint"]
        if checkpoint not in by_checkpoint and checkpoint.endswith(".OBS"):
            checkpoint = checkpoint[:-4]
        question = by_checkpoint[checkpoint]
        if version == 6 and other_version >= 7:
            # The retired answer stays separate, but its photos joined the
            # destination's evidence. Keep both checkpoints distinct within v6.
            question = questions.get(upgrade_checkpoint(checkpoint, version), question)
        question.evidence.append(_attachment(photo, signature))
    return questions


@dataclass(frozen=True)
class Attachment:
    kind: str
    content: str
    filename: str
    mime: str
    size: int
    signer: str
    signed_at: str

    def describe(self):
        parts = [self.filename, self.mime, f"{self.size} bytes", self.content, self.signer, self.signed_at]
        return " · ".join(part for part in parts if part)


def _attachment(photo, signature):
    mime = photo.get("mime") or ""
    kind = "Vídeo" if mime.startswith("video/") else "Fotografia"
    if signature:
        kind = "Assinatura"
    signature = signature or {}
    # Some old metadata has no hash. Do not claim identical bytes based on a filename.
    content = "SHA-256 " + photo["digest"] if photo.get("digest") else "ID " + photo["id"]
    return Attachment(kind, content, photo.get("filename", ""), mime, photo.get("size", 0),
                      signature.get("signed_by", ""), signature.get("signed_at", ""))


def _evidence_changes(left, right):
    """Cancel exact copies first, retaining multiplicity even for repeated uploads.

    Corrections allocate new photo UUIDs. Pair remaining renames by digest,
    then replacements by filename within the same checkpoint and media type.
    """
    for match in (lambda file: file, lambda file: (file.kind, file.content),
                  lambda file: (file.kind, file.filename)):
        candidates = defaultdict(deque)
        for index, file in enumerate(right):
            candidates[match(file)].append(index)
        unmatched = []
        used = set()
        for old in left:
            matches = candidates[match(old)]
            if not matches:
                unmatched.append(old)
                continue
            index = matches.popleft()
            used.add(index)
            new = right[index]
            if new != old:
                yield old.kind, old.describe(), new.describe()
        left = unmatched
        right = [file for index, file in enumerate(right) if index not in used]
    for old in left:
        yield old.kind, old.describe(), ""
    for new in right:
        yield new.kind, "", new.describe()


# Only include user-facing form properties. Internal migration markers and
# generated copy groups are not changes to a question.
_RULES = {
    "kind": "Tipo", "help": "Ajuda", "measurement_unit": "Unidade",
    "measurement_digits": "Algarismos", "measurement_decimals": "Casas decimais",
    "optional": "Opcional", "reading_required": "Leitura obrigatória",
    "assessment_required": "Avaliação obrigatória", "allow_status": "Permite estado",
    "photo_required": "Fotografia obrigatória", "photo_always": "Fotografia sempre obrigatória",
    "media_disabled": "Anexos desativados", "supports_signature": "Permite assinatura",
    "signature_required": "Assinatura obrigatória", "na_notes_required": "Observação N/A obrigatória",
    "na_notes_default": "Sugestão N/A", "nok_notes_default": "Sugestão NOK",
    "notes_visible": "Observação visível", "notes_button_hidden": "Botão de observação oculto",
    "instantaneous_default": "Instantâneo por defeito", "trip_modes": "Modos de disparo",
}


def _text(value):
    if isinstance(value, bool):
        return "Sim" if value else "Não"
    return "" if value is None else str(value)


def _positions(questions, other):
    """Count only rows common to the same section so a single insertion does not shift every row."""
    positions = {}
    counts = defaultdict(int)
    for key, question in questions.items():
        if key in other and question.section == other[key].section:
            counts[question.section] += 1
            positions[key] = counts[question.section]
    return positions


def _note_origin(answer):
    if answer.get("notes"):
        return "Sugestão automática" if untouched(answer) else "Manual"
    return ""


def compare_documents(before, after):
    """Return display-ready changes in the selected direction, without reading any media bytes."""
    changes = []

    def add(category, field, old, new, change=None, code="", label=""):
        old, new = _text(old), _text(new)
        if not change:
            if old == new:
                return
            change = "added" if not old else "removed" if not new else "changed"
        changes.append(dict(category=category, field=field, change=change, code=code,
                            label=label, before=old, after=new))

    left = _index(before, after["template"].get("version") or 0)
    right = _index(after, before["template"].get("version") or 0)
    old_positions, new_positions = _positions(left, right), _positions(right, left)
    for key in dict.fromkeys([*left, *right]):
        old, new = left.get(key, Question("")), right.get(key, Question(""))
        code = " → ".join(dict.fromkeys(filter(None, (old.code, new.code))))
        old_label = old.item.get("label") or old.code
        new_label = new.item.get("label") or new.code
        label = new_label or old_label

        if key not in left or key not in right:
            add("question", "Pergunta", old_label, new_label, code=code)
        elif old.archived != new.archived:
            action = "archived" if new.archived else "reactivated"
            add("question", "Pergunta", old_label, new_label, action, code)
        else:
            add("question", "Pergunta", old_label, new_label, code=code)
            add("question", "Numeração", old.code, new.code, code=code, label=label)
            add("question", "Secção", old.section, new.section, code=code, label=label)
            add("question", "Ordem entre perguntas comuns", old_positions.get(key),
                new_positions.get(key), code=code, label=label)
            for name, title in _RULES.items():
                a, b = old.item.get(name), new.item.get(name)
                if isinstance(a, bool) or isinstance(b, bool):
                    a, b = bool(a), bool(b)
                add("question", title, a, b, code=code, label=label)

        for name, title in (("value", "Resposta"), ("assessment", "Avaliação"),
                            ("previous_value", "Leitura anterior")):
            add("answer", title, old.answer.get(name), new.answer.get(name), code=code, label=label)
        add("notes", "Observação", old.answer.get("notes"), new.answer.get("notes"), code=code, label=label)
        if old.answer.get("notes") and new.answer.get("notes"):
            add("notes", "Origem da observação", _note_origin(old.answer), _note_origin(new.answer),
                code=code, label=label)
        for kind, a, b in _evidence_changes(old.evidence, new.evidence):
            add("evidence", kind, a, b, code=code, label=label)

    for name, title in (("started", "Início"), ("finished", "Fim")):
        add("report", title, before.get(name), after.get(name))
    add("report", "Versão da checklist", before["template"].get("version"), after["template"].get("version"))
    return changes
