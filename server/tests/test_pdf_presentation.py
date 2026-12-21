# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""Customer-facing PDF text excludes implementation metadata and original filenames."""

from io import BytesIO
from types import SimpleNamespace
import pytest
from pypdf import PdfReader
from app.pdf_report import build_pdf
from test_bug_regressions import _report, _png


@pytest.mark.parametrize("value,limit", [
    ("94", "94 kVA"), ("94 kVA", 0), (94, None), ("94 kW", "94KW"), ("94 kW kVA", "94kW"),
])
def test_pdf_power_units_and_clean_evidence_labels(value, limit):
    report = _report()
    report["snapshot"]["charger"].update(
        power=value, power_unit="kVA", power_limit=limit, import_profile="lem-stations-v1"
    )
    pdf = build_pdf(
        report, [SimpleNamespace(checkpoint="EST.01", filename="private-upload.png", data=_png())]
    )
    text = " ".join(" ".join(page.extract_text().split()) for page in PdfReader(BytesIO(pdf)).pages)
    assert "Potência 94 kVA" in text
    assert "kVA kVA" not in text and "kW" not in text and "Unidade" not in text
    if limit is not None:
        expected = "0 kVA" if limit == 0 else "94 kVA"
        assert "Limitação de potência " + expected in text
    assert "import_profile" not in text and "lem-stations-v1" not in text
    assert "Exportado a partir" not in text
    assert "Evidência EST.01" in text and "private-upload.png" not in text


@pytest.mark.parametrize("long_address", [False, True])
def test_cover_precedes_first_question_and_keeps_all_identification(long_address):
    report = _report()
    address = "Rua da Estação / Field Road " * (160 if long_address else 1) + "Âncora"
    report["snapshot"]["charger"]["address"] = address
    reader = PdfReader(BytesIO(build_pdf(report, [])))
    pages = [" ".join(page.extract_text().split()) for page in reader.pages]
    question = report["template"]["sections"][0]["items"][0]["id"]
    assert "RELATÓRIO DE MANUTENÇÃO" in pages[0] and "ID do carregador TEST" in pages[0]
    assert question not in pages[0] and question in pages[1]
    assert "Página 1" in pages[0] and "Página 2" in pages[1]
    assert "Âncora" in (pages[-1] if long_address else pages[0])


@pytest.mark.parametrize("value", [None, "", "0 ms", "000", "50 ms", "NA", "Seletivo"])
def test_configured_trip_time_spelling_is_scoped_to_the_current_form(value):
    from app.checklist import TEMPLATE, FROZEN_TEMPLATES
    for template in (FROZEN_TEMPLATES[8], FROZEN_TEMPLATES[9], TEMPLATE):
        item = next(i for s in template["sections"] for i in s["items"] if i["id"] == "MAN.12")
        report = _report()
        report["template"] = {"version": template["version"], "sections": [{"title":"MAN", "items":[item]}]}
        report["payload"]["answers"] = {} if value is None else {"MAN.12": {"value": value}}
        pdf = PdfReader(BytesIO(build_pdf(report, [])))
        output = " ".join(pdf.pages[1].extract_text().split())
        assert ("Resposta: Instantâneo" in output) == (template["version"] >= 9 and value in (None, "", "0 ms", "000"))
        if value == "Seletivo" and template["version"] >= 10:
            assert "Resposta: Seletivo" in output
        if value == "50 ms":
            assert "Resposta: 50 ms" in output
        if value == "NA":
            assert "Resposta: Não Aplicável" in output


def test_damaged_evidence_retains_checkpoint_warning_without_filename():
    data = build_pdf(
        _report(),
        [SimpleNamespace(checkpoint="EST.01", filename="private-upload.png", data=b"invalid")],
    )
    text = " ".join(p.extract_text() for p in PdfReader(BytesIO(data)).pages)
    assert "Evidência EST.01" in text and "imagem ilegível" in text
    assert "private-upload.png" not in text


@pytest.mark.parametrize("copied", [False, True])
def test_section_heading_stays_with_first_question(copied):
    report = _report()
    report["template"] = {"sections": [
        {"id": "EST", "title": "Equipamento", "items": [
            {"id": "EST.18", "label": "Notas", "kind": "notes"}]},
        {"id": "QVE", "title": "Quadro de ensaio", "items": [
            {"id": "QVE.01", "label": "Verificar o quadro", "kind": "status"}]},
    ]}
    # Leave space for the heading alone, or for the heading and a question
    # without accounting for the intervening copied-measurements line.
    lines = 39 if copied else 41
    report["payload"] = {"answers": {"EST.18": {"notes": "\n".join(["Linha"] * lines)}}}
    if copied:
        report["payload"]["qve_copy"] = {"source_station_id": "Estação A", "copied_at": "2026-12-04T10:00:00Z"}
    pages = [p.extract_text() for p in PdfReader(BytesIO(build_pdf(report, []))).pages]
    section_page, = [page for page in pages if "Quadro de ensaio" in page]
    assert "QVE.01" in section_page
    if copied:
        assert "QVE copiado de" in section_page


@pytest.mark.parametrize("image", ["valid", "damaged", "absent"])
def test_current_signature_caption_appears_once(image):
    report = _report()
    report["template"] = {"sections": [{"id": "FIN", "title": "Final", "items": [
        {"id": "FIN.02", "label": "Assinatura", "kind": "text"}]}]}
    report["payload"] = {"signatures": {"FIN.02": {
        "photo_id": "ink", "signed_by": "João Ângelo", "signed_at": "2026-12-04T10:00:00Z"}}}
    photos = [] if image == "absent" else [SimpleNamespace(
        id="ink", checkpoint="FIN.02", mime="image/png", data=_png() if image == "valid" else b"invalid")]
    text = " ".join(page.extract_text() for page in PdfReader(BytesIO(build_pdf(report, photos))).pages)
    text = " ".join(text.split())
    assert text.count("Assinatura de João Ângelo · 04-12-2026 10:00:00") == 1
    assert ("imagem ilegível" in text) == (image == "damaged")


def test_corrected_report_labels_original_signature_by_photo_id(tmp_path):
    report = _report()
    report["template"] = {"sections": [{"id": "ANT", "title": "Registos anteriores", "items": [
        {"id": "ANT.001", "label": "FIN.02 — Resposta anterior", "kind": "notes"}]}]}
    report["payload"] = {"answers": {}, "legacy_signatures": {"FIN.02": {
        "photo_id": "original-signature", "signed_by": "João Ângelo / Field team",
        "signed_at": "2026-11-15T10:00:00Z"}}}
    photos = [SimpleNamespace(id=identifier, checkpoint="ANT.001", mime="image/png", data=_png())
              for identifier in ("other-photo", "original-signature")]
    pdf = build_pdf(report, photos)
    (tmp_path / "historical-signature.pdf").write_bytes(pdf)
    text = " ".join(" ".join(page.extract_text().split()) for page in PdfReader(BytesIO(pdf)).pages)
    assert text.count("Evidência ANT.001") == 1
    assert "Assinatura histórica de João Ângelo / Field team · 15-11-2026 10:00:00" in text


def test_correction_pdf_keeps_copy_sources_and_retired_time_and_signature():
    from app.checklist import TEMPLATE, correction_layout, for_charger

    saved = for_charger(TEMPLATE, {"connectors": "2x T2"})
    original = {item["id"]: item for section in saved["sections"] for item in section["items"]}
    # Retain permanent IDs while moving both copy groups into one section.
    # An unrelated new question takes the old trip-time display number.
    saved["sections"] = [{"id": "MAN", "title": "Manutenção", "items": [
        original[key] for key in ("MAN.04", "MAN.12", "QVE.01", "FIN.02")]}]
    current = {
        "id": saved["id"], "version": saved["version"] + 1, "layout_from_versions": [saved["version"]],
        "sections": [
            {"id": "MAN", "title": "Manutenção", "items": [
                {"id": "q_new", "display_code": "MAN.12", "kind": "status", "label": "Novo / New"}]},
            {"id": "READ", "title": "Leituras / Readings", "items": [
                dict(original["MAN.04"], display_code="READ.01"), original["QVE.01"]]},
        ],
    }
    report = _report()
    report["template"] = correction_layout(saved, current)
    timestamp = "2026-12-01T10:00:00Z"
    report["payload"] = {
        "answers": {"q_new": {"value": "OK"}, "MAN.04": {"value": "380 V"}, "FIN.02": {"value": "Ana Ângela"}},
        "measurement_copy": {"source_station_id": "Âncora-A", "copied_at": timestamp},
        "qve_copy": {"source_station_id": "Estação-B", "copied_at": timestamp},
        "signatures": {"FIN.02": {"photo_id": "ink", "signed_by": "Ana Ângela", "signed_at": timestamp}},
    }
    signature = SimpleNamespace(id="ink", checkpoint="FIN.02", mime="image/png", data=_png())
    pdf = PdfReader(BytesIO(build_pdf(report, [signature])))
    text = " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)
    moved = text.split("Leituras / Readings", 1)[1].split("READ.01", 1)[0]
    for caption in ("Medições copiadas de Âncora-A", "QVE copiado de Estação-B"):
        assert caption in moved and text.count(caption) == 1
    assert "MAN.12 · Novo / New Resposta: OK" in text
    history = text.split("ANT - Registos anteriores", 1)[1]
    assert "Resposta: Instantâneo" in history
    assert history.count("Assinatura histórica de Ana Ângela") == 1
    assert "Assinatura de Ana Ângela" not in text
