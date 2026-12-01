# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""Customer-facing PDF text excludes implementation metadata and original filenames."""

from io import BytesIO
from types import SimpleNamespace
import pytest
from pypdf import PdfReader
from app.pdf_report import build_pdf
from test_bug_regressions import _report, _png


@pytest.mark.parametrize("value,limit", [("94", "94 kVA"), ("94 kVA", 0), (94, None)])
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
    assert "kVA kVA" not in text and "Unidade" not in text
    if limit is not None:
        expected = "0 kVA" if limit == 0 else "94 kVA"
        assert "Limitação de potência " + expected in text
    assert "import_profile" not in text and "lem-stations-v1" not in text
    assert "Exportado a partir" not in text
    assert "Evidência EST.01" in text and "private-upload.png" not in text


def test_damaged_evidence_retains_checkpoint_warning_without_filename():
    data = build_pdf(
        _report(),
        [SimpleNamespace(checkpoint="EST.01", filename="private-upload.png", data=b"invalid")],
    )
    text = " ".join(p.extract_text() for p in PdfReader(BytesIO(data)).pages)
    assert "Evidência EST.01" in text and "imagem ilegível" in text
    assert "private-upload.png" not in text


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
