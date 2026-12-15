# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

# Built-in layouts describe field meaning, exact headers and which source cells are required.
# Profile IDs are persisted data and deliberately retain their original spelling.

"""Versioned source layouts; required columns are enforced by the server."""

import re
import unicodedata
from decimal import Decimal

STATIONS_PROFILE = "lem-stations-v1"
# column, field, source header, required
STATIONS_COLUMNS = [
    ("A", "external_id", "Station ID", True),
    ("B", "address", "Morada", True),
    ("C", "postal_code", "Código Postal", False),
    ("D", "latitude", "Latitude", False),
    ("E", "longitude", "Longitude", False),
    ("F", "region", "CCDR", True),
    ("G", "cpe", "CPE Associado", False),
    ("H", "energy_supply", "Fornecimento de Energia", False),
    ("I", "serial", "Nº(s) Série", False),
    ("J", "manufacturer", "Fabricante", True),
    ("K", "model", "Modelo", False),
    ("L", "power", "Potência (kVA)", False),
    ("M", "power_limit", "Limitação de Potência (kVA)", False),
    ("N", "connectors", "Tomadas / Fichas", True),
]
FIELDS = [
    "external_id",
    "operator",
    "manufacturer",
    "model",
    "serial",
    "address",
    "cpe",
    "power",
    "postal_code",
    "latitude",
    "longitude",
    "region",
    "energy_supply",
    "power_limit",
    "connectors",
]

COORDINATE_LIMITS = {"latitude": 90, "longitude": 180}


def station_coordinate_text(field, value):
    """Validate a station coordinate and preserve the operator's decimal spelling."""
    if value is None:
        return ""
    # A numeric Excel cell can be close enough to zero that Python prints an
    # exponent. The station editor and map accept plain decimal text.
    text = format(Decimal(str(value)), "f") if isinstance(value, float) else str(value).strip()
    if text:
        number = text.replace(",", ".")
        if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", number):
            raise ValueError("Coordenada inválida: " + field)
        if Decimal(number).copy_abs() > COORDINATE_LIMITS[field]:
            raise ValueError("Coordenada inválida: " + field)
    return text


def is_operator_header(label):
    return " ".join(str(label).casefold().split()) in {"operator", "current operator", "operador", "operador atual"}


EXTRA_POWER = re.compile(
    r"extra\.(pot[eê]ncia|limita[cç][aã]o\s+de\s+pot[eê]ncia|power(?:\s+limit)?)\s*\(\s*(kw|kva)\s*\)",
    re.I,
)


def normalize_station_power(details):
    """Keep the supplied numbers as written and label both power fields in kVA.

    The historical kW label is corrected without converting the numeric value.
    Raw Excel cells and unrelated text, including model names, retain their spelling.
    """
    result = dict(details or {})
    for field in sorted(result):
        target = field
        if field.startswith("extra."):
            match = EXTRA_POWER.fullmatch(field)
            if not match:
                continue
            if match[2].casefold() == "kw":
                # Preserve both values when an older partial import stored
                # separate kW and kVA columns alongside the official field.
                base = f"extra.{match[1]} (kVA)"
                target = base
                number = 2
                while target in result:
                    target = f"{base} · {number}"
                    number += 1
        elif field not in ("power", "power_limit"):
            continue
        value = result.get(field)
        if isinstance(value, str):
            value = re.sub(r"(\d)(?:\s*k(?:w|va))+\s*$", r"\1", value, flags=re.I)
        if target != field:
            del result[field]
        result[target] = value
    if "power" in result or "power_limit" in result or "power_unit" in result:
        result["power_unit"] = "kVA"
    return result


def is_contract_notes(key):
    return str(key).removeprefix("extra.").strip().casefold() in {"notas", "contract_notes"}


def normalize_contract_notes(value):
    """Preserve multiline text verbatim unless the whole cell is visually empty."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if not any(c.isprintable() and not c.isspace() and unicodedata.category(c) not in {"Mn", "Me"}
               and c not in "\u115f\u1160\u2800\u3164\uffa0" for c in text):
        return ""
    if "\x00" in text or len(text) > 32767:
        raise ValueError("Notas inválidas: máximo de 32767 caracteres e sem caracteres nulos.")
    return text


# Older import profiles and old catalogues may contain both mapped fields
# and arbitrary Excel headers. Keep the postal address and coordinates.
def obsolete_station_field(key):
    extra = str(key).startswith("extra.")
    key = str(key).removeprefix("extra.").casefold().replace("_", " ")
    if extra and key in {"id", "external id", "station id", "id do pcve", "id de pcve", "identificador"}:
        return True
    return " ".join(key.split()) in {
        "location", "localização", "localizacao", "local", "nome do local",
        "site name", "localização / nome do local", "localizacao / nome do local",
        "site id", "id do site",
    }


def clean_station_details(details, *, repair_legacy_cedillas=False):
    result = {k: v for k, v in (details or {}).items()
              if not obsolete_station_field(k) and not is_contract_notes(k)}
    # Some Portuguese workbook exports contain Ý/ý where a cedilla precedes
    # a/o/u. Identifiers, serials and technical model codes are left verbatim.
    if repair_legacy_cedillas:
        for field in ("address", "region", "manufacturer", "energy_supply"):
            value = result.get(field)
            if isinstance(value, str) and ("Ý" in value or "ý" in value):
                value = re.sub(r"(?<=[a-zà-öø-ÿ])Ý(?=[aouãõáàâóôú])", "ç", value)
                result[field] = re.sub(r"([Ýý])(?=[aouãõáàâóôú])",
                                       lambda match: "Ç" if match[1] == "Ý" else "ç", value, flags=re.I)
    if isinstance(result.get("source"), dict):
        result["source"] = {k: v for k, v in result["source"].items()
                            if not obsolete_station_field(k) and not is_contract_notes(k)}
    return normalize_station_power(result)


def is_stations_header(header):
    return any(str(h).strip().casefold() == "station id" for h in header)


def station_headers(header):
    """Accept historical unit labels only in their original Stations columns."""
    columns = {field: label for _, field, label, _ in STATIONS_COLUMNS}
    for index, (_, field, label, _) in enumerate(STATIONS_COLUMNS):
        if field not in ("power", "power_limit") or index >= len(header):
            continue
        actual = header[index].strip()
        normalized = re.sub(r"\s*\(\s*k(?:w|va)\s*\)$", " (kVA)", actual, flags=re.I)
        if normalized.casefold() == label.casefold():
            columns[field] = actual
    return columns


def recommended(header, sheet, row):
    # A legacy PCVE may have only an ID. Its export uses the flexible ID
    # layout, leaving mandatory Stations validation unchanged.
    columns = station_headers(header)
    sparse = list(header[:len(STATIONS_COLUMNS)]) == ["ID", *list(columns.values())[1:]]
    if not sparse and not is_stations_header(header):
        return None
    if sparse:
        columns["external_id"] = "ID"
    for label in header:
        if is_contract_notes(label):
            columns["contract_notes"] = label
        elif is_operator_header(label):
            columns["operator"] = label
        elif label.startswith("extra."):
            columns[label] = label
    return {
        "profile": None if sparse else STATIONS_PROFILE,
        "sheet": sheet,
        "header_row": row,
        "columns": columns,
        "required_fields": ["external_id"] if sparse else [
            field for _, field, _, required in STATIONS_COLUMNS if required
        ],
    }
