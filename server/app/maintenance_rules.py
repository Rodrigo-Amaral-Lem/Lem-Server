# SPDX-License-Identifier: GPL-3.0-only
"""Mirror the client rules with exact integer comparisons and explicit note provenance."""
from copy import deepcopy
from decimal import Decimal

from .measurements import format_value, not_applicable

TRIP_NOTE = "Valor de intensidade de disparo diferencial fora do calibre configurado"
EARTH_FAIL_NOTE = "Valor de terra de proteção elevado e acima do limite para o calibre da proteção diferencial configurada"
EARTH_HIGH_NOTE = "Valor de terra de proteção elevado mas dentro de limites para o calibre da proteção diferencial configurada"


def untouched(answer):
    return bool(answer.get("suggested_notes")) and answer.get("suggested_notes") == answer.get("notes")


def clear_suggestion(answer):
    if untouched(answer):
        answer["notes"] = ""
    answer.pop("suggested_notes", None)


def reading(answers, key, scale=1, measurement_key=None):
    answer = answers.get(key, {})
    if not isinstance(answer, dict) or "previous_value" in answer:
        return None
    try:
        value = format_value(measurement_key or key, answer.get("value", ""))
        if not_applicable(value) or value in ("OK", "NOK"):
            return None
        return int(Decimal(value.split()[0].replace(",", ".")) * scale)
    except (ValueError, ArithmeticError, IndexError):
        return None


def instantaneous_trip(answers):
    setting = answers.get("MAN.12") or {}
    if not isinstance(setting, dict) or "previous_value" in setting:
        return False
    value = setting.get("value", "")
    return isinstance(value, str) and (not value.strip() or reading(answers, "MAN.12", measurement_key="ms") == 0)


def selective_trip(answers):
    setting = answers.get("MAN.12")
    return isinstance(setting, dict) and "previous_value" not in setting and setting.get("value") == "Seletivo"


def custom_trip_basis(answers):
    """Tie an operator override to the two numeric readings, independent of formatting."""
    limit = reading(answers, "MAN.12", measurement_key="ms")
    measured = reading(answers, "MAN.14", measurement_key="ms")
    return f"{limit}:{measured}" if limit is not None and limit > 0 and measured is not None else ""


def calculate(answers, version=7):
    configured_ma = reading(answers, "MAN.11")
    result = {}
    if version >= 9 and instantaneous_trip(answers):
        measured_ms = reading(answers, "MAN.14", measurement_key="ms")
        if measured_ms is not None:
            result["MAN.14"] = ("OK", "") if measured_ms <= 300 else ("NOK", "Tempo de disparo superior a 300 ms")
    elif version >= 10:
        measured_ms = reading(answers, "MAN.14", measurement_key="ms")
        limit = reading(answers, "MAN.12", measurement_key="ms")
        if measured_ms is not None:
            if selective_trip(answers):
                result["MAN.14"] = (("OK", "") if 130 <= measured_ms <= 500 else
                                    ("NOK", "Tempo de disparo fora do intervalo de 130 a 500 ms"))
            elif limit is not None and limit > 0:
                result["MAN.14"] = (("OK", "") if measured_ms <= limit else
                                    ("NOK", "Tempo de disparo superior ao valor configurado"))
    if configured_ma is None or configured_ma <= 0:
        return result

    trip_key = "MAN.13" if version >= 8 else "MAN.12"
    earth_key = "MAN.20" if version >= 8 else "MAN.18"
    trip_ma = reading(answers, trip_key, measurement_key="MAN.12")
    if trip_ma is not None:
        # Both endpoints fail. Cross-multiplication keeps 50% and 105% exact.
        outside_trip_band = trip_ma * 100 >= configured_ma * 105 or trip_ma * 2 <= configured_ma
        failure_note = "Proteção diferencial não dispara" if version >= 8 else TRIP_NOTE
        result[trip_key] = ("NOK", failure_note) if outside_trip_band else ("OK", "")

    hundredths_per_ohm = 100
    earth_hundredths = reading(answers, earth_key, hundredths_per_ohm, "MAN.18")
    if earth_hundredths is not None:
        # Scale the form's temporary 50 V limit to hundredths of an ohm × mA.
        # Common/docs/report-contract.md describes the 25 V outdoor exception.
        scaled_voltage_limit = 50 * hundredths_per_ohm * 1000
        if earth_hundredths * configured_ma > scaled_voltage_limit:
            result[earth_key] = ("NOK", EARTH_FAIL_NOTE)
        elif earth_hundredths > 50 * hundredths_per_ohm:
            result[earth_key] = ("OK", EARTH_HIGH_NOTE)
        else:
            result[earth_key] = ("OK", "")
    return result


def apply_assessments(answers, offer_suggestions=False, version=7, *, trip_time_only=False):
    result = deepcopy(answers)
    calculated = calculate(answers, version)
    keys = ("MAN.13", "MAN.20") if version >= 8 else ("MAN.12", "MAN.18")
    if version >= 9:
        keys = ("MAN.14",) if trip_time_only else (*keys, "MAN.14")
    for key in keys:
        if not isinstance(result.get(key), dict):
            continue
        answer = result[key]
        if version >= 10 and key == "MAN.14":
            basis = custom_trip_basis(answers)
            # Editable v8/v9 reports may already contain an operator's explicit verdict.
            if trip_time_only and basis and "auto_assessment" not in answer and answer.get("assessment") in ("OK", "NOK"):
                answer["trip_override"] = basis
            if basis and answer.get("trip_override") == basis and answer.get("assessment") in ("OK", "NOK"):
                answer.pop("auto_assessment", None)
                continue
            if "trip_override" in answer:
                answer.pop("trip_override")
                answer.pop("assessment", None)
                clear_suggestion(answer)
        if key in calculated:
            state, note = calculated[key]
            if answer.get("assessment") != state or (
                untouched(answer) and answer.get("suggested_notes") != note
            ):
                clear_suggestion(answer)
            answer.update(assessment=state, auto_assessment=state)
            if offer_suggestions and note and not answer.get("notes", "").strip():
                answer.update(notes=note, suggested_notes=note)
        elif "auto_assessment" in answer:
            # A reading disappeared. Keep any assessment the technician has since changed.
            if answer.get("assessment") == answer["auto_assessment"]:
                answer.pop("assessment", None)
            answer.pop("auto_assessment", None)
            clear_suggestion(answer)
        if (version >= 9 and key == "MAN.14" and key not in calculated
                and answer.get("assessment") == "OK"
                and (instantaneous_trip(answers) or (version >= 10 and selective_trip(answers)))):
            answer.pop("assessment")
            clear_suggestion(answer)
    return result
