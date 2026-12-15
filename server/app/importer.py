# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

# Import pipeline: bounded workbook -> sheet/header preview -> validated records.
# No macro execution or formula calculation; data_only reads cached cell values.

"""Deterministic, explicit XLSX mappings. No macros or formula evaluation."""

from io import BytesIO
import re
from zipfile import ZipFile, BadZipFile
import openpyxl
from openpyxl.cell import WriteOnlyCell
from fastapi import HTTPException
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse as safe_iterparse
from xml.etree.ElementTree import ParseError
from openpyxl.xml import DEFUSEDXML
from .checklist import connector_names, connector_text

if not DEFUSEDXML:
    raise RuntimeError("Excel imports require defusedxml protection")

from .import_profiles import (
    COORDINATE_LIMITS,
    FIELDS,
    obsolete_station_field,
    clean_station_details,
    is_contract_notes,
    is_operator_header,
    normalize_contract_notes,
    normalize_station_power,
    station_headers,
    STATIONS_COLUMNS,
    STATIONS_PROFILE,
    is_stations_header,
    recommended,
    station_coordinate_text,
)


# Bound archive expansion and row counts before reading cell data.
def workbook(data, *, data_only=True):
    try:
        with ZipFile(BytesIO(data)) as z:
            if sum(x.file_size for x in z.infolist()) > 100 * 1024 * 1024:
                raise ValueError("Ficheiro descomprimido demasiado grande")
            if len(z.infolist()) > 2000:
                raise ValueError("Demasiadas entradas no Excel")
            # Validate OOXML before openpyxl chooses lxml/ElementTree internally.
            # Streaming + clear avoids constructing a second full XML tree.
            for entry in z.infolist():
                if entry.filename.lower().endswith((".xml", ".rels")):
                    with z.open(entry) as part:
                        for _, element in safe_iterparse(part, events=("end",), forbid_dtd=True):
                            element.clear()
        w = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=data_only)
        if sum(s.max_row or 0 for s in w) > 100000:
            w.close()
            raise ValueError("Máximo 100000 linhas")
        if (
            any((s.max_column or 0) > 256 for s in w)
            or sum((s.max_row or 0) * (s.max_column or 0) for s in w) > 2000000
        ):
            w.close()
            raise ValueError("Máximo 256 colunas e 2000000 células")
        return w
    except (BadZipFile, ValueError, KeyError, OSError, DefusedXmlException, ParseError) as e:
        raise HTTPException(422, f"Excel inválido: {e}")


def contract_workbook(rows, *, include_notes):
    """Write current catalogue values as literal text, never executable formulas."""
    columns = {field: label for _, field, label, _ in STATIONS_COLUMNS}
    required = [field for _, field, _, mandatory in STATIONS_COLUMNS
                if mandatory and field != "external_id"]
    if any(not str(details.get(field) or "").strip() for _, details, _ in rows for field in required):
        columns["external_id"] = "ID"
    columns["operator"] = "Operador atual"
    if include_notes:
        columns["contract_notes"] = "Notas"
    extra_headers = {key for _, details, _ in rows for key in normalize_station_power(details)
                     if key.startswith("extra.")}
    for key in sorted(extra_headers):
        if not obsolete_station_field(key) and not is_contract_notes(key):
            columns[key] = key
    if len(columns) > 256 or len(rows) >= 100000 or (len(rows) + 1) * len(columns) > 2000000:
        raise HTTPException(422, "Os dados deste contrato excedem os limites da importação Excel.")

    book = openpyxl.Workbook(write_only=True)
    sheet = book.create_sheet("Stations")
    sheet.freeze_panes = "B2"
    for index, label in enumerate(columns.values(), 1):
        sheet.column_dimensions[openpyxl.utils.get_column_letter(index)].width = max(20, len(label) + 4)

    def literal(value):
        text = "" if value is None else str(value)
        if len(text) > 32767 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
            raise HTTPException(422, "Um valor do contrato não pode ser representado no Excel.")
        cell = WriteOnlyCell(sheet, value=text)
        cell.data_type = "s"
        cell.number_format = "@"
        return cell

    sheet.append([literal(label) for label in columns.values()])
    for identifier, details, notes in rows:
        values = {**normalize_station_power(details), "external_id": identifier, "contract_notes": notes}
        sheet.append([literal(values.get(key)) for key in columns])
    output = BytesIO()
    book.save(output)
    if output.tell() > 20 * 1024 * 1024:
        raise HTTPException(422, "A folha excede o limite de importação de 20 MB.")
    with ZipFile(output) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 100 * 1024 * 1024:
            raise HTTPException(422, "A folha excede o limite de importação de 100 MB descomprimidos.")
    return output.getvalue()


def current_operator(raw):
    if not isinstance(raw, str) or len(raw) > 32767 or re.search(r"[\x00-\x1f]", raw):
        raise HTTPException(422, "Operador atual inválido.")
    return raw.strip()


def analyse(data):
    w = workbook(data)
    try:
        sheets = []
        for s in w:
            # Workbooks not written by Excel may omit <dimension>; max_row/max_column
            # are then None. Read the normal preview window, not a single cell.
            rows = s.iter_rows(
                min_row=1,
                max_row=min(12, s.max_row or 12),
                max_col=s.max_column or 256,
                values_only=True,
            )
            sample = []
            profile = None
            for row, values in enumerate(rows, 1):
                cells = [str(c) if c is not None else "" for c in values]
                if profile is None:
                    profile = recommended(cells, s.title, row)
                # The client maps a custom sheet from row one or uses the
                # recommended header. Only sample data may omit later columns.
                is_header = row == 1 or (profile and profile["header_row"] == row)
                sample.append(cells if is_header else cells[:60])
            if s.max_row is None or s.max_column is None:
                # Without declared bounds rows are padded: trim the unused tail.
                width = max((i + 1 for row in sample for i, c in enumerate(row) if c), default=1)
                sample = [row[:width] for row in sample]
                while len(sample) > 1 and not any(sample[-1]):
                    sample.pop()
            sheets.append(
                {
                    "name": s.title,
                    "rows": s.max_row,
                    "sample": sample,
                    "recommended_mapping": profile,
                }
            )
        return {"sheets": sheets, "fields": [*FIELDS, "contract_notes"]}
    except (DefusedXmlException, ParseError, ValueError, TypeError) as e:
        raise HTTPException(422, "Excel inválido") from e
    finally:
        w.close()


# Preserve leading zeroes for numeric identifiers with simple Excel zero masks.
def cell_text(cell, identifier=False):
    value = cell.value
    if value is None:
        return ""
    if identifier and isinstance(value, (int, float)) and not isinstance(value, bool):
        mask = cell.number_format or ""
        if set(mask) == {"0"} and len(mask) <= 32 and float(value).is_integer():
            return str(int(value)).zfill(len(mask))
        if float(value).is_integer():
            return str(int(value))
    return str(value).strip()


def mapped_cell_text(field, cell, formula_cell):
    # The cached view alone cannot distinguish an uncalculated formula from an
    # intentionally cleared field. An import can replace existing station data.
    if formula_cell.data_type == "f" and (cell.value is None or cell.data_type == "e"):
        raise ValueError("recalcule a fórmula e guarde o Excel.")
    if cell.data_type == "e":
        raise ValueError(f"corrija o erro do Excel ({cell.value}).")
    if field in COORDINATE_LIMITS:
        return station_coordinate_text(field, cell.value)
    if field == "contract_notes":
        return normalize_contract_notes("" if cell.value is None else str(cell.value))
    return cell_text(cell, identifier=field in ("external_id", "serial", "cpe"))


# Resolve explicit headers, collect row/cell errors, and return records without writing the DB.
def parse(data, mapping, *, contract_notes=True):
    operator = current_operator(mapping.get("current_operator", ""))
    w = workbook(data)
    formulas = None
    try:
        sheet = mapping.get("sheet")
        if sheet not in w.sheetnames:
            raise HTTPException(422, "Folha não encontrada")
        raw_row = mapping.get("header_row", 1)
        # Do not silently truncate fractions or accept booleans as row numbers.
        if isinstance(raw_row, bool) or not isinstance(raw_row, (int, str)):
            raise HTTPException(422, "Linha de cabeçalho deve ser um número inteiro de 1 a 100")
        row = int(raw_row)
        if not 1 <= row <= 100:
            raise HTTPException(422, "Linha de cabeçalho deve ser 1 a 100")
        s = w[sheet]
        header = [
            str(c).strip() if c is not None else ""
            for c in next(
                s.iter_rows(
                    min_row=row,
                    max_row=row,
                    max_col=min(s.max_column or 256, 256),
                    values_only=True,
                ),
                (),
            )
        ]
        if not header or not any(header):
            raise HTTPException(422, "Linha de cabeçalho vazia ou fora dos dados da folha")
        # Check the worksheet itself before an inferred or explicit mapping
        # can silently select the last of two competing operator columns.
        operator_headers = [label for label in header if is_operator_header(label)]
        if len(operator_headers) > 1:
            raise HTTPException(422, "Cabeçalho de operador repetido")
        standard = is_stations_header(header) or mapping.get("profile") == STATIONS_PROFILE
        columns = mapping.get("columns", {})
        if not isinstance(columns, dict):
            raise HTTPException(422, "Mapeamento de colunas inválido")
        layout = recommended(header, sheet, row)
        if layout and not columns:
            columns = layout["columns"]
        # Reserve the optional membership field before the Stations profile
        # rebuilds its fixed A–N mapping. Global imports must exclude it too.
        note_headers = {label for label in header if is_contract_notes(label)}
        for key, label in columns.items():
            if is_contract_notes(key) and label:
                if not isinstance(label, str) or label not in header:
                    raise HTTPException(422, f"Cabeçalho de Notas inexistente: {label}")
                note_headers.add(label)
        if standard:
            # Validate the supplied layout, including optional column headers.
            # The caller cannot bypass mandatory checks by hiding/remapping a field.
            expected = station_headers(header)
            for col, field, label, required in STATIONS_COLUMNS:
                index = ord(col) - ord("A")
                if index >= len(header) or header[index] != expected[field]:
                    raise HTTPException(
                        422, f'Formato Stations: a coluna {col} deve ter o cabeçalho "{label}"'
                    )
                if columns.get(field) and columns[field] not in (label, expected[field]):
                    raise HTTPException(422, f"Formato Stations: {label} deve usar a coluna {col}")
            # A standard template has a deterministic mapping; import every field,
            # while only the fields marked required need populated cells.
            columns = expected
            columns.update({label: label for label in header if label.startswith("extra.")})
            if operator_headers:
                columns["operator"] = operator_headers[0]

        if not columns.get("external_id"):
            raise HTTPException(422, "Mapeie external_id")
        # Reserve the notes column even for a legacy custom mapping such as
        # extra.Notas. Its contents must never enter the physical station or source JSON.
        note_indexes = [i for i, label in enumerate(header) if label in note_headers]
        if len(note_indexes) > 1:
            raise HTTPException(422, "Cabeçalho de Notas ambíguo")
        note_index = next(iter(note_indexes), None)
        indexes = {}
        ignored_headers = {label for key, label in columns.items() if obsolete_station_field(key) and isinstance(label, str)}
        for key, label in columns.items():
            if is_contract_notes(key):
                continue
            if label and label in note_headers:
                raise HTTPException(422, "A coluna de Notas é exclusiva do ID no contrato")
            if not label or obsolete_station_field(key) or obsolete_station_field(label):
                continue
            if header.count(label) != 1:
                raise HTTPException(422, f"Cabeçalho inexistente ou ambíguo: {label}")
            if key not in FIELDS and not key.startswith("extra."):
                raise HTTPException(422, f"Atributo não permitido: {key}")
            indexes[key] = header.index(label)
        imported_cells = dict(indexes)
        if contract_notes and note_index is not None:
            imported_cells["contract_notes"] = note_index
        records = []
        seen = set()
        errors = []
        formulas = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=False)
        # Streaming exports have no worksheet dimension. Bound both iterators
        # by the last named column instead of padding every row to 256 cells.
        width = s.max_column or max(i + 1 for i, label in enumerate(header) if label)
        row_bounds = {"min_row": row + 1, "max_row": min(s.max_row or 100001, 100001),
                      "max_col": width}
        rows = zip(s.iter_rows(**row_bounds), formulas[sheet].iter_rows(**row_bounds), strict=True)
        for num, (values, formula_cells) in enumerate(rows, row + 1):
            if num > 100000 or num * width > 2000000:
                raise HTTPException(422, "Excel excede limites de linhas/células")
            # Ignore formatted but empty rows and annotations outside the data table.
            relevant = values[:14] if standard else values
            rec = {}
            row_errors = []
            for field, column in imported_cells.items():
                try:
                    rec[field] = mapped_cell_text(field, values[column], formula_cells[column])
                except ValueError as error:
                    cell = f"{openpyxl.utils.get_column_letter(column + 1)}{num}"
                    row_errors.append({"row": num, "cell": cell, "field": field, "error": f"{cell}: {error}"})
            if row_errors:
                errors.extend(row_errors)
                continue
            note = rec.pop("contract_notes", "")
            if not note and not any(c.value is not None and str(c.value).strip()
                                    for i, c in enumerate(relevant) if i != note_index):
                continue
            ext = rec.pop("external_id", "")
            # Canonical display terminology; source below retains the original cell.
            if "connectors" in rec:
                rec["connectors"] = connector_text(rec["connectors"])
                try:
                    connector_names(rec["connectors"], reject_ambiguous=True)
                except ValueError as error:
                    column = openpyxl.utils.get_column_letter(indexes["connectors"] + 1)
                    cell = f"{column}{num}"
                    errors.append({"row": num, "column": column, "cell": cell, "field": "connectors",
                                   "id": ext, "error": f"{cell}: {error}"})
                    continue
            missing = []
            if standard:
                for col, field, label, required in STATIONS_COLUMNS:
                    value = ext if field == "external_id" else rec.get(field, "")
                    if required and not value.strip():
                        cell = f"{col}{num}"
                        missing.append(
                            {
                                "row": num,
                                "column": col,
                                "cell": cell,
                                "field": field,
                                "label": label,
                                "id": ext,
                                "error": f"Atributo obrigatório vazio: {label} ({cell})",
                            }
                        )
                errors.extend(missing)
                if missing:
                    continue
                rec["import_profile"] = STATIONS_PROFILE
            if not ext or len(ext) > 200 or ext in seen:
                errors.append(
                    {"row": num, "error": "ID vazio, demasiado longo ou duplicado", "id": ext}
                )
                continue
            seen.add(ext)
            rec["source"] = {
                label: cell_text(values[i]) if i < len(values) else ""
                for i, label in enumerate(header)
                if label and label not in ignored_headers and label not in note_headers and not obsolete_station_field(label)
            }
            rec = clean_station_details(rec, repair_legacy_cedillas=mapping.get("repair_legacy_cedillas") is True)
            # Use the displayed identifiers (including Excel zero masks) and the
            # cleaned address fields for the corresponding source labels in the preview.
            rec["source"][header[indexes["external_id"]]] = ext
            for field in ("serial", "cpe", "address", "region", "manufacturer", "energy_supply"):
                if field in indexes:
                    rec["source"][header[indexes[field]]] = rec[field]
            if operator:
                rec["operator"] = operator
            record = {"external_id": ext, "details": rec, "line": num}
            if contract_notes and note_index is not None:
                record["contract_notes"] = note
            records.append(record)
        return {
            "records": records,
            "errors": errors,
            "count": len(records),
            "profile": STATIONS_PROFILE if standard else None,
        }
    except (DefusedXmlException, ParseError, ValueError, TypeError) as e:
        raise HTTPException(422, "Excel inválido") from e
    finally:
        if formulas is not None:
            formulas.close()
        w.close()
