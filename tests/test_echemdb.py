"""echemDB source conversion regression tests."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import yaml

from zotbatch.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "echemdb"
SOURCE_CSV = FIXTURES / "engstfeld_2018_f4b_1.csv"
SOURCE_YAML = FIXTURES / "engstfeld_2018_f4b_1.yaml"


def _call(out: Path, yaml_path: Path = SOURCE_YAML, csv_path: Path = SOURCE_CSV) -> int:
    return main(["echemdb", "convert", "--yaml", str(yaml_path),
                 "--csv", str(csv_path), "--out", str(out)])


def test_convert_real_entry(tmp_path: Path) -> None:
    out = tmp_path / "converted"
    assert _call(out) == 0
    assert {path.name for path in out.iterdir()} == {"A.csv", "meta.json", "manifest.json"}
    with SOURCE_CSV.open(encoding="utf-8", newline="") as stream:
        original = list(csv.reader(stream))
    with (out / "A.csv").open(encoding="utf-8", newline="") as stream:
        converted = list(csv.reader(stream))
    assert converted[0] == ["potential_v", "current_density_ma_cm2"]
    assert len(converted) - 1 == len(original) - 2
    assert float(converted[1][0]) == float(original[2][0])
    assert float(converted[1][1]) == float(original[2][4])
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    assert meta["b"] is None
    assert meta["a"]["scan_rate_mv_s"] == 50
    assert meta["a"]["area_cm2"] == 0.2827
    assert meta["a"]["ph_measured"] == 13
    assert meta["a"]["reference_electrode"] == "RHE"
    assert "KOH" in meta["a"]["electrolyte"]
    assert meta["a"]["reference_fill"] is None
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["citationKey"] == "engstfeld_2018_polycrystalline_17743"
    assert manifest["license"] == "CC-BY-4.0"
    assert manifest["yaml_sha256"] == hashlib.sha256(SOURCE_YAML.read_bytes()).hexdigest()
    assert manifest["csv_sha256"] == hashlib.sha256(SOURCE_CSV.read_bytes()).hexdigest()
    for path in out.iterdir():
        assert not path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_pair_and_scan_rate_unit_conversion(tmp_path: Path) -> None:
    changed = yaml.safe_load(SOURCE_YAML.read_text(encoding="utf-8"))
    changed["figureDescription"]["scanRate"] = {"value": 0.05, "unit": "V / s"}
    changed["source"]["curve"] = "2"
    b_yaml = tmp_path / "b.yaml"
    b_yaml.write_text(yaml.safe_dump(changed), encoding="utf-8")
    out = tmp_path / "pair"
    assert main([
        "echemdb", "pair", "--a-yaml", str(SOURCE_YAML), "--a-csv", str(SOURCE_CSV),
        "--b-yaml", str(b_yaml), "--b-csv", str(SOURCE_CSV), "--out", str(out),
    ]) == 0
    assert (out / "A.csv").read_bytes() == (out / "B.csv").read_bytes()
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    assert meta["a"]["scan_rate_mv_s"] == meta["b"]["scan_rate_mv_s"] == 50
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["a"]["curve"] == "1"
    assert manifest["b"]["curve"] == "2"


def test_current_column_is_normalized_by_recorded_area(tmp_path: Path) -> None:
    changed = yaml.safe_load(SOURCE_YAML.read_text(encoding="utf-8"))
    changed["dataDescription"]["fieldMapping"] = {
        "E / V vs. RHE": "E", "<I> / mA": "I",
    }
    yaml_path = tmp_path / "current.yaml"
    yaml_path.write_text(yaml.safe_dump(changed), encoding="utf-8")
    out = tmp_path / "from-current"
    assert _call(out, yaml_path) == 0
    with (out / "A.csv").open(encoding="utf-8", newline="") as stream:
        converted = list(csv.reader(stream))
    with SOURCE_CSV.open(encoding="utf-8", newline="") as stream:
        original = list(csv.reader(stream))
    assert abs(float(converted[1][1]) - float(original[2][1]) / 0.2827) < 1e-12

def test_bad_reference_fails_closed(tmp_path: Path, capsys) -> None:
    changed = yaml.safe_load(SOURCE_YAML.read_text(encoding="utf-8"))
    changed["dataDescription"]["fieldUnits"][0]["reference"] = "INVALID"
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(yaml.safe_dump(changed), encoding="utf-8")
    out = tmp_path / "bad-output"
    assert _call(out, bad_yaml) == 1
    assert "fieldUnits.reference" in capsys.readouterr().err
    assert not out.exists()


def test_existing_output_is_not_replaced(tmp_path: Path) -> None:
    out = tmp_path / "existing"
    assert _call(out) == 0
    before = (out / "A.csv").read_bytes()
    assert _call(out) == 1
    assert (out / "A.csv").read_bytes() == before