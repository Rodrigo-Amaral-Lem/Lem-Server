# SPDX-License-Identifier: GPL-3.0-only
"""Compare frozen documents independently of the current form and file storage."""
from copy import deepcopy

from app.legacy_correction import project
from app.revision_comparison import compare_documents


def document(*keys, version=10):
    items = [dict(id=key, label="Verificação / Check " + key) for key in keys]
    template = dict(version=version, sections=[dict(id="SEG", title="Segurança", items=items)])
    return dict(template=template, payload=dict(answers={}), photos=[])


def photo(pid, digest, name="Inspeção.jpg", checkpoint="old"):
    return dict(id=pid, checkpoint=checkpoint, mime="image/jpeg", filename=name, digest=digest * 64, size=507)


def test_same_number_different_keys_and_changed_rules():
    first = document("old", "blank", "other")
    second = document("new", "old", "other")
    first["template"]["sections"][0]["items"][0]["display_code"] = "SEG.01"
    new, old, other = second["template"]["sections"][0]["items"]
    new.update(display_code="SEG.01")
    old.update(display_code="SEG.02", label="Ângulo / Angle", photo_required=True)
    first["payload"]["answers"]["old"] = dict(value="OK", notes="á" * 32000)
    second["payload"]["answers"]["old"] = dict(value="NOK", notes="ç" * 32000, assessment="NOK")
    original = deepcopy(first)
    changes = compare_documents(first, second)
    assert first == original
    assert {row["field"] for row in changes} == {
        "Pergunta", "Numeração", "Fotografia obrigatória", "Resposta", "Avaliação", "Observação"}
    assert [(row["code"], row["change"]) for row in changes if row["field"] == "Pergunta"] == [
        ("SEG.01 → SEG.02", "changed"), ("blank", "removed"), ("SEG.01", "added")]
    note, = (row for row in changes if row["category"] == "notes")
    assert note["before"] == "á" * 32000 and note["after"] == "ç" * 32000
    assert note["label"] == "Ângulo / Angle"
    assert compare_documents(first, second) == changes


def test_reorder_and_observation_provenance():
    first = document("a", "b")
    second = document("b", "a")
    note = "Ângela — inspeção João / Field"
    first["payload"]["answers"]["a"] = dict(notes=note, suggested_notes=note)
    second["payload"]["answers"]["a"] = dict(notes=note)
    changes = compare_documents(first, second)
    assert sum(row["field"] == "Ordem entre perguntas comuns" for row in changes) == 2
    origin, = (row for row in changes if row["category"] == "notes")
    assert origin["before"] == "Sugestão automática" and origin["after"] == "Manual"


def test_repeated_files_renames_replacements_and_new_ids():
    first = document("old")
    first["photos"] = [photo("a", "1"), photo("b", "1"), photo("c", "2", "Área.jpg")]
    second = document("old")
    second["photos"] = [photo("d", "2", "Área / Field.jpg"), photo("e", "3"), photo("f", "1")]
    changes = compare_documents(first, second)
    assert len(changes) == 2 and all(row["change"] == "changed" for row in changes)
    assert changes[0]["before"].startswith("Área.jpg") and "Field" in changes[0]["after"]
    assert "1" * 64 in changes[1]["before"] and "3" * 64 in changes[1]["after"]
    first["photos"].reverse()
    assert compare_documents(first, second) == changes

    second = deepcopy(first)
    second["photos"].pop()
    removed, = compare_documents(first, second)
    assert removed["change"] == "removed"
    second["photos"].append(photo("new", "1", checkpoint="other"))
    media = [row for row in compare_documents(first, second) if row["category"] == "evidence"]
    assert [(row["code"], row["change"]) for row in media] == [("old", "removed"), ("other", "added")]


def test_signatures_survive_correction_ids_and_detect_new_signer():
    first = document("old")
    first["photos"] = [photo("a", "1", "Assinatura.png")]
    first["payload"]["signatures"] = dict(old=dict(photo_id="a", signed_by="João", signed_at="2026-03-01"))
    second = deepcopy(first)
    second["photos"][0]["id"] = "b"
    signature = second["payload"]["signatures"]["old"]
    signature["photo_id"] = "b"
    assert compare_documents(first, second) == []
    signature["signed_by"] = "Ângela"
    row, = compare_documents(first, second)
    assert row["field"] == "Assinatura" and "João" in row["before"] and "Ângela" in row["after"]


def test_old_number_changes_do_not_move_answer_to_new_question():
    first = document("MAN.12", "MAN.21", "EST.10", version=6)
    first["payload"]["answers"] = {"MAN.12": {"value": "30 mA"}, "MAN.21": {"notes": "Check"},
                                   "EST.10": {"notes": "Ângulo"}}
    first["photos"] = [photo("a", "1", checkpoint="MAN.12")]
    second = document("MAN.12", "MAN.13", "MAN.24")
    second["payload"]["answers"] = {"MAN.13": {"value": "30 mA"}, "MAN.24": {"notes": "Check"}}
    second["payload"]["retired_answers"] = {"EST.10": {"notes": "Ângulo"}}
    second["photos"] = [photo("b", "1", checkpoint="MAN.13")]
    rows = compare_documents(first, second)
    assert all(row["category"] in ("report", "question") for row in rows)
    assert any(row["code"] == "MAN.12" and row["change"] == "added" for row in rows)
    assert any(row["code"] == "MAN.12 → MAN.13" for row in rows)
    assert any(row["code"] == "EST.10" and row["change"] == "archived" for row in rows)


def test_v6_merged_photos_keep_multiplicity_and_separate_retired_answers():
    first = document("EST.10", "EST.18", "MAN.21", "MAN.22", version=6)
    note = {"notes": "Ângela — inspeção João / Field"}
    first["payload"]["answers"] = {"EST.10": note, "MAN.21": note, "MAN.22": {"notes": "Outro"}}
    first["photos"] = [
        photo("a", "1", checkpoint="EST.10"), photo("b", "1", checkpoint="EST.18"),
        photo("c", "2", checkpoint="MAN.21"), photo("d", "2", checkpoint="MAN.22"),
    ]
    second = document("EST.18", "MAN.24")
    second["payload"]["retired_answers"] = {"EST.10": note, "MAN.21": note}
    second["photos"] = [
        photo("e", "1", checkpoint="EST.18"), photo("f", "1", checkpoint="EST.18"),
        photo("g", "2", checkpoint="MAN.24"), photo("h", "2", checkpoint="MAN.24"),
    ]

    def evidence(before, after):
        return [row for row in compare_documents(before, after) if row["category"] == "evidence"]

    assert evidence(first, second) == evidence(second, first) == []
    archived = [row["code"] for row in compare_documents(first, second) if row["change"] == "archived"]
    assert archived == ["EST.10", "MAN.21"]

    # A second device added a third equipment photo and edited one of the
    # identical maintenance files. Report each real change exactly once.
    second["photos"].append(photo("i", "1", checkpoint="EST.18"))
    second["photos"][2] = photo("j", "3", checkpoint="MAN.24")
    forward = evidence(first, second)
    reverse = evidence(second, first)
    assert [(row["code"], row["change"]) for row in forward] == [
        ("EST.18", "added"), ("MAN.22 → MAN.24", "changed")]
    assert [(row["code"], row["change"]) for row in reverse] == [
        ("EST.18", "removed"), ("MAN.24 → MAN.22", "changed")]
    assert forward[1]["before"] == reverse[1]["after"]
    assert forward[1]["after"] == reverse[1]["before"]

    moved = deepcopy(first)
    moved["photos"][0]["checkpoint"] = "EST.18"
    assert [(row["code"], row["change"]) for row in evidence(first, moved)] == [
        ("EST.10", "removed"), ("EST.18", "added")]


def test_pre_v6_distinguishes_reused_numbers_and_recombines_legacy_notes():
    first = document("EST.02", version=5)
    first["payload"]["answers"]["EST.02"] = dict(value="Serial", assessment="OK", notes="Inspeção")
    first["photos"] = [photo("a", "1", checkpoint="EST.02")]
    new = document("EST.02")
    new["template"], new["payload"], mapping = project(
        first["template"], first["payload"], first["photos"], {}, new["template"])
    new["photos"] = [photo("b", "1", checkpoint=mapping["EST.02"])]
    rows = compare_documents(first, new)
    assert [(row["code"], row["change"]) for row in rows if row["category"] != "report"] == [
        ("EST.02 → ANT.001", "archived"), ("EST.02", "added")]
