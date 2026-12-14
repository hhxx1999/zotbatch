"""Convert echemDB CSV/YAML entries to LSV diagnosis inputs."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

META_FIELDS = (
    "reference_electrode", "reference_fill", "ph_measured", "ph_method",
    "temperature_k", "electrolyte", "scan_rate_mv_s", "scan_direction",
    "cycle_index", "normalization_basis", "loading_mg_cm2", "area_cm2",
    "ir_corrected", "rs_ohm", "rs_method", "ecsa_cm2", "ecsa_method",
    "ecsa_uncertainty_pct", "substrate", "counter_electrode", "rotation_rpm",
    "current_convention",
)


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


def _unit(value: Any) -> str:
    return "".join(str(value).lower().split()).replace("²", "2").replace("^", "")


def _electrode(electrodes: Any, name: str) -> dict[str, Any]:
    if isinstance(electrodes, list):
        for electrode in electrodes:
            if isinstance(electrode, dict) and electrode.get("name") == name:
                return electrode
    return {}


def _field_unit(fields: Any, name: str) -> dict[str, Any]:
    if isinstance(fields, list):
        for field in fields:
            if isinstance(field, dict) and field.get("name") == name:
                return field
    raise ValueError(f"dataDescription.fieldUnits missing {name}")


def _electrolyte(components: Any) -> str | None:
    if not isinstance(components, list):
        return None
    parts = []
    for component in components:
        if not isinstance(component, dict) or component.get("type") == "solvent":
            continue
        name = component.get("name")
        if not name:
            continue
        concentration = component.get("concentration")
        if (isinstance(concentration, dict) and concentration.get("value") is not None
                and _unit(concentration.get("unit")) in {"mol/l", "m"}):
            parts.append(f"{concentration['value']} M {name}")
            continue
        parts.append(str(name))
    return ", ".join(parts) or None


def _scan_rate(figure: dict[str, Any]) -> float | None:
    scan = figure.get("scanRate")
    if scan is None:
        return None
    scan = _mapping(scan, "figureDescription.scanRate")
    factors = {"mv/s": 1.0, "v/s": 1000.0, "uv/s": 0.001}
    unit = _unit(scan.get("unit"))
    if unit not in factors:
        raise ValueError(f"unsupported scan rate unit: {scan.get('unit')}")
    result = _number(scan.get("value"), "scanRate.value") * factors[unit]
    if result <= 0:
        raise ValueError("scan rate must be positive")
    return result


def _read_rows(csv_path: Path, description: dict[str, Any], area: float | None) -> list[tuple[float, float]]:
    dialect = _mapping(description.get("dialect"), "dataDescription.dialect")
    field_mapping = _mapping(description.get("fieldMapping"), "dataDescription.fieldMapping")
    fields = description.get("fieldUnits")
    delimiter = dialect.get("delimiter", ",")
    decimal = dialect.get("decimal", ".")
    header_lines = dialect.get("headerLines", 0)
    column_lines = dialect.get("columnHeaderLines", 1)
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        raise ValueError("delimiter must be one character")
    if decimal not in (".", ",") or not isinstance(header_lines, int) or header_lines < 0:
        raise ValueError("invalid CSV dialect")
    if not isinstance(column_lines, int) or column_lines < 1:
        raise ValueError("columnHeaderLines must be at least 1")
    columns_by_field = {field: column for column, field in field_mapping.items()
                        if field in {"E", "j", "I"}}
    if "E" not in columns_by_field or not ({"j", "I"} & columns_by_field.keys()):
        raise ValueError("fieldMapping must include E and j or I")
    potential_unit = _unit(_field_unit(fields, "E").get("unit"))
    potential_factors = {"v": 1.0, "mv": 0.001}
    if potential_unit not in potential_factors:
        raise ValueError(f"unsupported E unit: {potential_unit}")
    current_field = "j" if "j" in columns_by_field else "I"
    current_unit = _unit(_field_unit(fields, current_field).get("unit"))
    if current_field == "j":
        current_factors = {"ma/cm2": 1.0, "a/cm2": 1000.0,
                           "a/m2": 0.1, "ma/m2": 0.0001}
    else:
        if area is None or area <= 0:
            raise ValueError("I requires a positive WE area in cm2")
        current_factors = {"ma": 1.0 / area, "a": 1000.0 / area}
    if current_unit not in current_factors:
        raise ValueError(f"unsupported {current_field} unit: {current_unit}")
    with csv_path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, delimiter=delimiter)
        try:
            for _ in range(header_lines):
                next(reader)
            header = [next(reader) for _ in range(column_lines)]
        except StopIteration as exc:
            raise ValueError("CSV is shorter than declared header") from exc
        if len({len(row) for row in header}) != 1:
            raise ValueError("CSV header lines have different column counts")
        columns = [" / ".join(part.strip() for part in items if part.strip())
                   for items in zip(*header, strict=False)]
        try:
            potential_index = columns.index(columns_by_field["E"])
            current_index = columns.index(columns_by_field[current_field])
        except ValueError as exc:
            raise ValueError("CSV headers do not match dataDescription.fieldMapping") from exc
        rows = []
        for line_number, row in enumerate(reader, start=header_lines + column_lines + 1):
            if len(row) != len(columns):
                raise ValueError(f"CSV line {line_number}: column count mismatch")
            potential = _number(row[potential_index].replace(decimal, "."),
                                f"CSV line {line_number} E")
            current = _number(row[current_index].replace(decimal, "."),
                              f"CSV line {line_number} {current_field}")
            rows.append((potential * potential_factors[potential_unit],
                         current * current_factors[current_unit]))
    if not rows:
        raise ValueError("CSV has no data rows")
    return rows


def _load(yaml_path: Path, csv_path: Path) -> tuple[list[tuple[float, float]], dict[str, Any], dict[str, Any]]:
    data = _mapping(yaml.safe_load(yaml_path.read_text(encoding="utf-8-sig")), "YAML root")
    figure = _mapping(data.get("figureDescription"), "figureDescription")
    description = _mapping(data.get("dataDescription"), "dataDescription")
    system = _mapping(data.get("system"), "system")
    electrolyte = _mapping(system.get("electrolyte"), "system.electrolyte")
    experimental = _mapping(data.get("experimental"), "experimental")
    operation = _mapping(experimental.get("operationParameters"), "operationParameters")
    electrodes = system.get("electrodes")
    reference_electrode = _electrode(electrodes, "REF")
    working_electrode = _electrode(electrodes, "WE")
    counter_electrode = _electrode(electrodes, "CE")
    reference = _field_unit(description.get("fieldUnits"), "E").get("reference")
    if not isinstance(reference, str) or not reference or reference != reference_electrode.get("type"):
        raise ValueError("E fieldUnits.reference must match the REF electrode type")
    area_record = working_electrode.get("geometricElectrolyteContactArea")
    area = None
    if area_record is not None:
        area_record = _mapping(area_record, "WE.geometricElectrolyteContactArea")
        if _unit(area_record.get("unit")) != "cm2":
            raise ValueError("unsupported WE area unit; expected cm2")
        area = _number(area_record.get("value"), "WE area")
        if area <= 0:
            raise ValueError("WE area must be positive")
    temperature_record = operation.get("temperature")
    temperature = None
    if temperature_record is not None:
        temperature_record = _mapping(temperature_record, "temperature")
        if _unit(temperature_record.get("unit")) != "k":
            raise ValueError("unsupported temperature unit; expected K")
        temperature = _number(temperature_record.get("value"), "temperature")
    ph_record = electrolyte.get("ph")
    ph = _number(_mapping(ph_record, "electrolyte.ph").get("value"), "pH") if ph_record is not None else None
    meta = dict.fromkeys(META_FIELDS)
    meta.update({
        "reference_electrode": reference,
        "ph_measured": ph,
        "temperature_k": temperature,
        "electrolyte": _electrolyte(electrolyte.get("components")),
        "scan_rate_mv_s": _scan_rate(figure),
        "area_cm2": area,
        "counter_electrode": counter_electrode.get("material"),
        "normalization_basis": "geometric",
        "current_convention": "anodic_positive",
    })
    source = _mapping(data.get("source"), "source")
    manifest = {
        "citationKey": source.get("citationKey"),
        "figure": source.get("figure"),
        "curve": source.get("curve"),
        "echemdbSchemaVersion": data.get("echemdbSchemaVersion"),
        "yaml_sha256": hashlib.sha256(yaml_path.read_bytes()).hexdigest(),
        "csv_sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
    }
    return _read_rows(csv_path, description, area), meta, manifest


def _csv_text(rows: list[tuple[float, float]]) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(("potential_v", "current_density_ma_cm2"))
    writer.writerows(rows)
    return stream.getvalue()


def _json_text(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def convert(yaml_path: Path, csv_path: Path, out_dir: Path, *,
            b_yaml_path: Path | None = None, b_csv_path: Path | None = None) -> list[Path]:
    """Validate all entries, then write new artifacts without replacing files."""
    if (b_yaml_path is None) != (b_csv_path is None):
        raise ValueError("both B YAML and CSV are required for a pair")
    a_rows, a_meta, a_manifest = _load(yaml_path, csv_path)
    b_rows = None
    b_meta = None
    b_manifest = None
    if b_yaml_path is not None and b_csv_path is not None:
        b_rows, b_meta, b_manifest = _load(b_yaml_path, b_csv_path)
    manifest: dict[str, Any] = {
        "license": "CC-BY-4.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if b_manifest is None:
        manifest.update(a_manifest)
    else:
        manifest.update({"a": a_manifest, "b": b_manifest})
    outputs = {
        "A.csv": _csv_text(a_rows),
        "meta.json": _json_text({"a": a_meta, "b": b_meta}),
        "manifest.json": _json_text(manifest),
    }
    if b_rows is not None:
        outputs["B.csv"] = _csv_text(b_rows)
    if out_dir.exists() and not out_dir.is_dir():
        raise FileExistsError(f"output path is not a directory: {out_dir}")
    conflicts = [out_dir / name for name in outputs if (out_dir / name).exists()]
    if conflicts:
        raise FileExistsError(f"output already exists: {conflicts[0]}")
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, content in outputs.items():
        path = out_dir / name
        with path.open("x", encoding="utf-8", newline="") as stream:
            stream.write(content)
        paths.append(path)
    return paths