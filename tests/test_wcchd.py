"""WCCHD (Williamson County): parsing the published ZIP and transforming it (pure, no database)."""

from datetime import date

import pytest

from afs import wcchd
from afs.transform import RejectedRow
from factories import wc_business, wc_envelope, wc_inspection, wc_zip


# --- parse --------------------------------------------------------------------------------------

def test_parse_reads_bom_csvs_and_keeps_only_referenced_businesses():
    data = wc_zip(
        [wc_business("RR-1"), wc_business("RR-2", name="Never Inspected")],
        [wc_inspection("RR-1"), wc_inspection("GONE-9")],
    )
    rows, businesses = wcchd.parse(data)

    assert [r["business_id"] for r in rows] == ["RR-1", "GONE-9"]  # untouched, orphans included
    assert set(businesses) == {"RR-1"}                              # only what rows reference
    assert "﻿" not in next(iter(rows[0]))                       # BOM stripped from the header


def test_parse_rejects_an_unexpected_file():
    with pytest.raises(ValueError):
        wcchd.parse(wc_zip([wc_business()], []))


def test_inspected_addresses_skip_blank_streets_and_tidy_city():
    addresses = wcchd.inspected_addresses({
        "A": wc_business("A", address="  1  MAIN ST ", city="TAYLOR,"),
        "B": wc_business("B", address=""),
    })
    assert addresses == {"A": ("1 MAIN ST", "Taylor")}


# --- small converters ----------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("ROUND ROCK", "Round Rock"), ("cedar park", "Cedar Park"), ("TAYLOR,", "Taylor"), ("", None), (None, None),
])
def test_city_name(raw, expected):
    assert wcchd.city_name(raw) == expected


@pytest.mark.parametrize("raw, expected", [("92", 92), ("100", 100), ("0", None), ("-532", None), ("", None)])
def test_to_score(raw, expected):
    assert wcchd.to_score(raw) == expected


@pytest.mark.parametrize("raw", ["92.5", "101", "abc"])
def test_to_score_rejects(raw):
    with pytest.raises(RejectedRow):
        wcchd.to_score(raw)


def test_to_date():
    assert wcchd.to_date("20261120") == date(2026, 11, 20)
    with pytest.raises(RejectedRow):
        wcchd.to_date("2026-11-20")


@pytest.mark.parametrize("street, city, zip5, expected", [
    ("1 MAIN ST", "Round Rock", "78664", "1 MAIN ST, Round Rock, TX 78664"),
    ("1 MAIN ST, Suite C", "Leander", None, "1 MAIN ST, Suite C, Leander, TX"),
    ("", "Leander", None, None),
])
def test_address(street, city, zip5, expected):
    assert wcchd.address(street, city, zip5) == expected


# --- transform ------------------------------------------------------------------------------------

def test_transform_builds_prefixed_records_with_geocode():
    env = wc_envelope(
        [wc_inspection(day="20260601", score="92", result="Pass"),
         wc_inspection(day="20260615", score="65", result="Fail", type_="Followup")],
        [wc_business()],
        geocodes={"RR-1": {"lat": 30.51, "lon": -97.68, "zip5": "78664", "by": "census"}},
    )
    result = wcchd.transform(env)

    assert result.rejects == []
    est = result.establishments["wc-RR-1"]
    assert (est.source, est.name, est.zip5, est.lat) == ("wcchd", "Alcove Cantina", "78664", 30.51)
    assert est.address == "201 E MAIN ST, Round Rock, TX 78664"
    by_id = {i.id: i for i in result.inspections}
    assert set(by_id) == {"wc-RR-1-20260601-R-1", "wc-RR-1-20260615-F-1"}
    follow = by_id["wc-RR-1-20260615-F-1"]
    assert (follow.score, follow.result, follow.process) == (65, "fail", "Follow-Up Inspection")
    assert by_id["wc-RR-1-20260601-R-1"].process == "Routine Inspection"


def test_transform_without_geocode_leaves_coords_empty():
    est = wcchd.transform(wc_envelope([wc_inspection()], [wc_business()])).establishments["wc-RR-1"]
    assert est.lat is None and est.zip5 is None
    assert est.address == "201 E MAIN ST, Round Rock, TX"


def test_ihh_is_kept_as_a_result_not_a_score():
    insp = wcchd.transform(wc_envelope([wc_inspection(score="78", result="IHH")], [wc_business()])).inspections[0]
    assert (insp.score, insp.result) == (78, "ihh")


def test_same_day_same_type_ids_do_not_depend_on_row_order():
    a = wc_inspection(score="100")
    b = wc_inspection(score="58", result="Fail")
    for rows in ([a, b], [b, a]):
        ids = {i.id: i.score for i in wcchd.transform(wc_envelope(rows, [wc_business()])).inspections}
        assert ids == {"wc-RR-1-20260601-R-1": 58, "wc-RR-1-20260601-R-2": 100}


@pytest.mark.parametrize("row, reason", [
    (wc_inspection("GONE-9"), "not in businesses.csv"),
    (wc_inspection("RR 1"), "invalid business_id"),
    (wc_inspection(type_="Complaint"), "unknown type"),
    (wc_inspection(result="Closed"), "unknown result"),
    (wc_inspection(day="2026-06-01"), "invalid date"),
    (wc_inspection(score="92.5"), "invalid score"),
])
def test_unusable_rows_are_rejected(row, reason):
    result = wcchd.transform(wc_envelope([row], [wc_business(), wc_business("RR 1")]))
    assert result.inspections == []
    assert reason in result.rejects[0][1]


def test_business_without_name_is_rejected():
    result = wcchd.transform(wc_envelope([wc_inspection()], [wc_business(name=" ")]))
    assert "missing name" in result.rejects[0][1]
