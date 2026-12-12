"""Synthetic LEG-03/04/15 fixture-contract tests, NOT verified legacy parity.

Only the inventory's literal Typical share % header is source-documented. Other
headers below exercise the adapter's explicitly supported fixture synonyms. No
legacy revision, licensed asset transfer, real CSV reconciliation or consumer
compatibility is established here. Pipeline integration belongs to its owner.
"""
import builtins
import csv
import io
from decimal import Decimal
from pathlib import Path

import pytest

from farmplan_catalog import properties
from farmplan_catalog.adapters import ADAPTERS, get_adapter
from farmplan_catalog.adapters.base import DatasetAdapter, DatasetFormatError, RawRecord, RecordRejected
from farmplan_catalog.adapters.treeline import HEADER_ALIASES, NUMERIC_FIELDS, TreelineAdapter
from farmplan_catalog.datasets import validate_files


def _csv(tmp_path, headers, rows=(), *, delimiter=",", bom=False):
    path = tmp_path / "treeline.csv"
    with path.open("w", encoding="utf-8-sig" if bom else "utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter=delimiter)
        writer.writerow(headers)
        writer.writerows(rows)
    return path


def _records(path, start=0):
    return list(TreelineAdapter().iter_records("records", path, start))


def _plant(path):
    record, = _records(path)
    assert isinstance(record, RawRecord)
    return TreelineAdapter().normalize(record.payload, {})


def _observations(plant):
    assert len({o.code for o in plant.observations}) == len(plant.observations)
    assert all(o.code in properties.PROPERTIES for o in plant.observations)
    return {o.code: o for o in plant.observations}


def test_registration_is_single_role_and_independent_of_source():
    adapter = get_adapter("treeline")
    assert isinstance(adapter, DatasetAdapter)
    assert ADAPTERS["treeline"] is TreelineAdapter
    assert adapter.roles == (adapter.primary_role,) == ("records",)
    assert adapter.link_keys({"source_id": "001"}) == {}
    assert validate_files("treeline", [{"role": "records", "path": "approved/plants.csv"}]) == [
        {"role": "records", "path": "approved/plants.csv"}]
    assert get_adapter("trefle").name == "trefle"
    assert not hasattr(adapter, "allowed_sources")


def test_inventory_fields_bom_whitespace_and_exact_raw_preservation(tmp_path):
    path = _csv(tmp_path, [" Source ID ", " Name (DE) ", "English name", "Latin name", "Category", "Strata",
                           "Purpose", "Hardiness zones", "Mature height (m)", "Lifespan (years)",
                           "Calories (kcal/kg)", "Recommended spacing (m)", "Minimum spacing (m)",
                           "Typical share %", "", " Unnamed: 0 ", "Other source detail"], [
        [" 00Ab-7 ", " Süßkirsche ", " Sweet  cherry ", " Prunus avium ", " Fruit trees ", " High ",
         " Food ; Habitat ", " 6a ; 7B;6a ", " 4,5–7,5 ", " 60—100 ", " 500-700 ", " 4–6 ", " 2,5 ",
         " 10,5–20,5 % ", "unlabeled data", "index data", " keep me "],
    ], bom=True)
    record, = _records(path)
    assert record.position == 0
    assert record.external_id == record.link_key == "00Ab-7"
    assert record.payload["source_id"] == " 00Ab-7 "
    assert record.payload["typical_share"] == " 10,5–20,5 % "
    assert record.payload["other_source_detail"] == " keep me "
    assert record.payload["_unnamed"] == [
        {"header": "", "value": "unlabeled data"}, {"header": " Unnamed: 0 ", "value": "index data"}]
    plant = TreelineAdapter().normalize(record.payload, {})
    assert plant.record_ref == "00Ab-7"
    assert plant.canonical_key == "prunus avium"
    assert plant.scientific_name == "Prunus avium" and plant.common_name == "Süßkirsche"
    assert {(n.name, n.kind, n.language) for n in plant.names} == {
        ("Prunus avium", "scientific", ""), ("Süßkirsche", "common", "de"), ("Sweet cherry", "common", "en")}
    assert [(r.id_type, r.external_id) for r in plant.references] == [("treeline_source_id", "00Ab-7")]
    observations = _observations(plant)
    assert {code: o.value for code, o in observations.items()} == {
        "stratum": "High", "purpose": ("food", "habitat"), "hardiness_zone": "6a; 7b",
        "avg_height_cm": Decimal(600), "min_height_cm": Decimal(450), "max_height_cm": Decimal(750),
        "lifespan_years": Decimal(80), "calories_per_kg": Decimal(600), "plant_spacing_cm": Decimal(500),
        "min_spacing_cm": Decimal(250), "typical_share_pct": Decimal("15.5")}
    assert observations["typical_share_pct"].original == {
        "path": "typical_share", "header": "Typical share %", "value": " 10,5–20,5 % ", "unit": "%"}
    assert observations["avg_height_cm"].unit == "cm"
    assert observations["avg_height_cm"].original["unit"] == "m"
    assert observations["hardiness_zone"].original == {
        "path": "hardiness_zone", "header": "Hardiness zones", "value": " 6a ; 7B;6a ", "unit": None,
        "zones": ["6a", "7b"], "zone_count": 2}
    assert {(i.reason, i.property) for i in plant.issues} == {
        ("unmapped_category", "category"), ("hardiness_list_as_text", "hardiness_zone")}
    assert record.payload["category"] == " Fruit trees "
    assert plant.family is None and plant.genus is None and plant.publication_year is None


# Every declared synonym is exercised, rather than silently accepting fuzzy matches.
@pytest.mark.parametrize("key,alias", [(key, alias) for key, aliases in HEADER_ALIASES.items()
                                       for alias in (key, *aliases)])
def test_declared_header_synonyms(tmp_path, key, alias):
    headers, values = ["Source ID", "Latin name"], ["001", "Malus domestica"]
    sample = {"source_id": "001", "name_latin": "Malus domestica", "height_m": "2", "height_cm": "200",
              "lifespan_years": "10", "calories_kcal_kg": "500", "calories_kcal_100g": "50",
              "recommended_spacing_m": "2", "recommended_spacing_cm": "200", "minimum_spacing_m": "1",
              "minimum_spacing_cm": "100", "typical_share": "20", "name_de": "Apfel", "name_en": "Apple",
              "category": "Fruit", "stratum": "High", "purpose": "Food", "hardiness_zone": "6a"}[key]
    if key in ("source_id", "name_latin"):
        headers[0 if key == "source_id" else 1] = alias
    else:
        headers.append(alias)
        values.append(sample)
    path = _csv(tmp_path, headers, [values])
    record, = _records(path)
    assert record.payload[key] == sample
    assert record.payload["_headers"][key] == alias
    plant = TreelineAdapter().normalize(record.payload, {})
    assert plant.record_ref == "001"
    observations = _observations(plant)
    for numeric_key, code, unit, scale in NUMERIC_FIELDS:
        if key == numeric_key:
            expected = Decimal(sample) * scale * (100 if unit == "m" else 1)
            assert observations[code].value == expected


def test_semicolon_csv_and_multiline_cells_have_logical_record_positions(tmp_path):
    path = _csv(tmp_path, ["ID", "Latin name", "Purpose", "Hardiness"], [
        ["A", "Malus domestica", "Food;\nHabitat", "6a;7a"], ["B", "Prunus avium", "Food", "7b"]], delimiter=";")
    first, second = _records(path)
    assert (first.position, second.position) == (0, 1)
    assert first.payload["purpose"] == "Food;\nHabitat"
    assert _records(path, 1) == [second]
    plant = TreelineAdapter().normalize(first.payload, {})
    assert _observations(plant)["purpose"].value == ("food", "habitat")


@pytest.mark.parametrize("text", ["", "\ufeff", " \n", "Latin name,Category\nMalus domestica,Fruit\n"])
def test_empty_or_missing_id_header_is_structurally_unusable(tmp_path, text):
    path = tmp_path / "empty.csv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DatasetFormatError, match="explicit source_id"):
        _records(path)


def test_header_only_is_valid_empty_dataset(tmp_path):
    assert _records(_csv(tmp_path, ["Source ID", "Latin name"])) == []


@pytest.mark.parametrize("headers", [
    ["ID", "Source ID", "Latin name"], ["ID", "Latin name", "Purpose", " purpose "],
    ["ID", "Latin name", "Typical share %", "typical_share_pct"],
    ["ID", "Latin name", "Height (m)", "Height (cm)"],
    ["ID", "Latin name", "Calories (kcal/kg)", "Calories (kcal/100g)"],
    ["ID", "Latin name", "Recommended spacing (m)", "Spacing (cm)"],
    ["ID", "Latin name", "Min spacing (m)", "Minimum spacing (cm)"],
])
def test_colliding_headers_fail_instead_of_overwriting(tmp_path, headers):
    with pytest.raises(DatasetFormatError, match="duplicate|conflicting"):
        _records(_csv(tmp_path, headers))


def test_missing_id_rows_are_isolated_and_never_derived_from_names_or_position(tmp_path):
    path = _csv(tmp_path, ["ID", "Latin name"], [["", "Malus domestica"], [" ? ", "Prunus avium"],
                                                ["0001", "Pyrus communis"]])
    first, second, third = _records(path)
    for position, error in enumerate((first, second)):
        assert isinstance(error, RecordRejected)
        assert (error.reason, error.position, error.external_id) == ("missing_id", position, None)
    assert third.external_id == "0001" and third.position == 2
    assert _records(path, 2) == [third]


def test_duplicate_ids_are_not_renamed_or_buffered_and_resume_is_stable(tmp_path):
    # Bronze's generic unique-key collision handling owns rejection of repeated IDs.
    path = _csv(tmp_path, ["ID", "Latin name"], [["001", "Malus domestica"], ["001", "Prunus avium"],
                                                ["abc", "Pyrus communis"], ["ABC", "Pyrus pyrifolia"]])
    records = _records(path)
    assert [r.external_id for r in records] == ["001", "001", "abc", "ABC"]
    assert [r.position for r in records] == [0, 1, 2, 3]
    assert _records(path, 1) == records[1:]
    assert [TreelineAdapter().normalize(r.payload, {}).record_ref for r in records] == [
        "001", "001", "abc", "ABC"]


def test_bad_column_counts_are_isolated_and_blank_rows_keep_resume_positions(tmp_path):
    path = tmp_path / "uneven.csv"
    path.write_text("ID,Latin name\n\nshort\nwide,Malus domestica,extra\nA,Malus domestica\n", encoding="utf-8")
    short, wide, valid = _records(path)
    assert [(r.reason, r.position, r.external_id) for r in (short, wide)] == [
        ("column_count", 1, None), ("column_count", 2, None)]
    assert valid.position == 3 and valid.external_id == "A"
    assert _records(path, 3) == [valid]


@pytest.mark.parametrize("data", [b'ID,Latin name\nA,"unterminated', b'ID,Latin name\nA,"x"bad\n',
                                  b"ID,Latin name\nA,\xff\n", b"ID,Latin name\nA," + b"x" * 140000])
def test_invalid_csv_encoding_quotes_and_oversized_fields_fail_structurally(tmp_path, data):
    path = tmp_path / "malformed.csv"
    path.write_bytes(data)
    with pytest.raises(DatasetFormatError, match="malformed|explicit source_id"):
        _records(path)


def test_nul_headers_are_rejected_before_postgres_json_storage(tmp_path):
    path = _csv(tmp_path, ["ID", "Latin name", "Unsafe\x00header"], [["A", "Malus domestica", "value"]])
    with pytest.raises(DatasetFormatError, match="invalid character"):
        _records(path)


def test_nul_cells_are_rejected_before_postgres_json_storage(tmp_path):
    rejected, valid = _records(_csv(tmp_path, ["ID", "Latin name"],
                                    [["A", "Malus\x00domestica"], ["B", "Pyrus communis"]]))
    assert isinstance(rejected, RecordRejected) and rejected.reason == "invalid_character"
    assert valid.external_id == "B"


@pytest.mark.parametrize("missing", [None, "", "  ", "?", "unknown", "N/A", "—"])
def test_unknown_values_never_become_zero_or_invented_scientific_facts(missing):
    plant = TreelineAdapter().normalize({"source_id": "A", "name_latin": "Malus domestica",
                                         "name_de": missing, "name_en": missing, "stratum": missing,
                                         "purpose": missing, "hardiness_zone": missing,
                                         **{key: missing for key, _, _, _ in NUMERIC_FIELDS if key not in (
                                             "height_cm", "calories_kcal_100g", "recommended_spacing_cm",
                                             "minimum_spacing_cm")}}, {})
    assert plant.common_name is None and plant.family is None and plant.genus is None
    assert plant.observations == [] and plant.issues == []
    assert len(plant.names) == 1


@pytest.mark.parametrize("raw,expected", [("1,5", "1.5"), ("10–20", "15"), ("10—20", "15"),
                                          ("10-20", "15"), ("0", "0"), ("10,5 – 20,5 %", "15.5")])
def test_real_typical_share_header_preserves_raw_and_numeric_meaning(tmp_path, raw, expected):
    plant = _plant(_csv(tmp_path, ["Source ID", "Latin name", "Typical share %"],
                        [["A", "Malus domestica", raw]]))
    observation = _observations(plant)["typical_share_pct"]
    assert observation.value == Decimal(expected) and observation.unit == "%"
    assert observation.original["value"] == raw
    assert observation.original["path"] == "typical_share"


@pytest.mark.parametrize("raw,reason", [("NaN", "invalid_number"), ("Infinity", "invalid_number"),
                                        ("about 20", "invalid_number"), ("1,2,3", "invalid_number"),
                                        ("30–10", "reversed_range"), ("-1–10", "out_of_range"),
                                        ("0–200", "out_of_range"), ("101", "out_of_range")])
def test_invalid_numeric_values_leave_property_unknown_and_report_issues(tmp_path, raw, reason):
    plant = _plant(_csv(tmp_path, ["ID", "Latin name", "Typical share %", "Stratum"],
                        [["A", "Malus domestica", raw, "High"]]))
    observations = _observations(plant)
    assert "typical_share_pct" not in observations
    assert observations["stratum"].value == "High"
    assert [(i.reason, i.property) for i in plant.issues] == [(reason, "typical_share_pct")]


def test_energy_conversion_keeps_original_unit_and_scalar_height_has_no_invented_bounds(tmp_path):
    plant = _plant(_csv(tmp_path, ["ID", "Latin name", "Height (cm)", "Calories (kcal/100g)"],
                        [["A", "Malus domestica", "250,5", "40—60"]]))
    observations = _observations(plant)
    assert observations["avg_height_cm"].value == Decimal("250.5")
    assert "min_height_cm" not in observations and "max_height_cm" not in observations
    assert observations["calories_per_kg"].value == 500
    assert observations["calories_per_kg"].original["unit"] == "kcal/100g"
    assert observations["calories_per_kg"].original["value"] == "40—60"


def test_zero_placeholders_are_not_facts_but_explicit_zero_calories_and_share_are(tmp_path):
    plant = _plant(_csv(tmp_path, ["ID", "Latin name", "Height (m)", "Lifespan (years)",
                                 "Recommended spacing (m)", "Minimum spacing (m)",
                                 "Calories (kcal/kg)", "Typical share %"],
                        [["A", "Malus domestica", "0", "0", "0", "0", "0", "0"]]))
    assert {c: o.value for c, o in _observations(plant).items()} == {
        "calories_per_kg": Decimal(0), "typical_share_pct": Decimal(0)}
    assert len(plant.issues) == 4 and all(i.reason == "zero_placeholder" for i in plant.issues)


def test_bare_measurements_are_raw_only_no_assumed_units_or_unrelated_property_mapping(tmp_path):
    record, = _records(_csv(tmp_path, ["ID", "Latin name", "Height", "Calories", "Spacing", "Category"],
                            [["A", "Malus domestica", "5", "500", "3", "Fruit tree"]]))
    plant = TreelineAdapter().normalize(record.payload, {})
    assert plant.observations == []
    assert record.payload["height"] == "5" and record.payload["calories"] == "500"
    assert [(i.reason, i.property) for i in plant.issues] == [("unmapped_category", "category")]


def test_long_hardiness_lists_are_not_truncated_to_first_zone(tmp_path):
    raw = ";".join(f"{zone}{part}" for zone in range(1, 14) for part in ("a", "b"))
    record, = _records(_csv(tmp_path, ["ID", "Latin name", "Hardiness zones"], [["A", "Malus domestica", raw]]))
    plant = TreelineAdapter().normalize(record.payload, {})
    assert "hardiness_zone" not in _observations(plant)  # Scalar registry max_length=40.
    assert record.payload["hardiness_zone"] == raw
    assert {i.reason for i in plant.issues} == {"too_long", "hardiness_list_as_text"}
    assert all(o.code != "abs_min_temp_c" for o in plant.observations)


def test_unknown_member_does_not_disappear_from_hardiness_list(tmp_path):
    plant = _plant(_csv(tmp_path, ["ID", "Latin name", "Hardiness"], [["A", "Malus domestica", "6a; unknown"]]))
    assert plant.observations == []
    assert plant.issues[0].reason == "unknown_hardiness_zone"


def test_missing_german_name_falls_back_to_english_without_rewriting_language():
    plant = TreelineAdapter().normalize({"source_id": "A", "name_latin": "Malus domestica", "name_en": "Apple"}, {})
    assert plant.common_name == "Apple"
    assert [(n.name, n.language) for n in plant.names] == [("Malus domestica", ""), ("Apple", "en")]


@pytest.mark.parametrize("primary,reason", [
    (None, "empty_group"), ({}, "missing_id"), ({"source_id": ""}, "missing_id"),
    ({"source_id": "A", "name_de": "Apfel"}, "missing_scientific_name"),
    ({"source_id": "A", "name_latin": "unknown"}, "missing_scientific_name"),
    ({"source_id": "A", "name_latin": "x" * 301}, "name_too_long"),
    ({"source_id": "A", "name_latin": "Malus domestica", "name_de": "x" * 201}, "name_too_long"),
    ({"source_id": "A", "name_latin": "Malus domestica", "height_m": "1", "height_cm": "100"}, "conflicting_columns"),
])
def test_normalize_rejects_unusable_records_without_inventing_or_truncating_identity(primary, reason):
    with pytest.raises(RecordRejected) as error:
        TreelineAdapter().normalize(primary, {})
    assert error.value.reason == reason


@pytest.mark.parametrize("role,start", [("wrong", 0), ("records", -1), ("records", True), ("records", "1")])
def test_invalid_role_and_resume_position_fail_before_opening_file(role, start):
    with pytest.raises(DatasetFormatError):
        next(TreelineAdapter().iter_records(role, Path("never-opened.csv"), start))


def test_streaming_is_lazy_and_does_not_preload_later_records(monkeypatch):
    class GuardedCSV(io.StringIO):
        def __init__(self):
            super().__init__("ID,Latin name\nA,Malus domestica\nB,Pyrus communis\n")
            self.lines = 0

        def __next__(self):
            self.lines += 1
            if self.lines > 2:
                raise AssertionError("adapter read beyond the first requested record")
            return super().__next__()

        def read(self, *args):
            raise AssertionError("adapter must not read the entire file")

        def readlines(self, *args):
            raise AssertionError("adapter must not collect the file's lines")

    opened = []

    def open_csv(*args, **kwargs):
        opened.append(True)
        assert kwargs["encoding"] == "utf-8-sig"
        return GuardedCSV()

    monkeypatch.setattr(builtins, "open", open_csv)
    iterator = TreelineAdapter().iter_records("records", Path("guarded.csv"))
    assert opened == []
    record = next(iterator)
    assert record.external_id == "A" and opened == [True]
    iterator.close()
