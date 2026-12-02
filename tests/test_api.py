"""API tests: JSON encoding, plus queries and routes against a real (test) database."""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from afs import api
from afs.pipeline import load_snapshot
from factories import envelope, row


def test_to_json_handles_dates_and_decimals():
    from decimal import Decimal
    from datetime import date

    assert api.to_json({"d": date(2026, 1, 2), "n": Decimal("-2.50")}) == '{"d":"2026-01-02","n":-2.5}'


# --- routes against the database ---------------------------------------------------------------

def austin_days_ago(n: int) -> str:
    return (datetime.now(ZoneInfo("America/Chicago")).date() - timedelta(days=n)).isoformat()


@pytest.fixture
def seeded(conn):
    """Three facilities: a central decliner, a green one in 78704, and one with no coordinates."""
    rows = [
        # 100: downtown, 95 -> 92 -> 78 (recent): yellow, declining, a decliner
        row(1, 100, day=austin_days_ago(400), score=95),
        row(2, 100, day=austin_days_ago(200), score=92),
        row(3, 100, day=austin_days_ago(30), score=78),
        # 200: south Austin, stable green
        row(4, 200, day=austin_days_ago(100), score=96, zip_code="78704", lat="30.24", lng="-97.77"),
        # 300: no coordinates
        {k: v for k, v in row(5, 300, day=austin_days_ago(50), score=85).items() if k not in ("lat", "lng")},
    ]
    load_snapshot(conn, envelope(rows, fetched=datetime.now(UTC)), "test")
    return conn


def call(conn, path):
    status, content_type, body = api.route(conn, path)
    return status, json.loads(api.to_json(body))


def test_establishments_geojson(seeded):
    status, body = call(seeded, "/api/establishments")

    assert status == 200
    assert body["type"] == "FeatureCollection"
    assert {f["id"] for f in body["features"]} == {"100", "200"}   # 300 has no coordinates
    f100 = next(f for f in body["features"] if f["id"] == "100")
    assert f100["geometry"] == {"type": "Point", "coordinates": [-97.74, 30.27]}  # GeoJSON is [lon, lat]
    assert f100["properties"]["latest_band"] == "yellow"
    assert f100["properties"]["trend"] == "declining"
    assert "lat" not in f100["properties"]
    # Published weekly, so a day count would go stale; the browser computes it.
    assert "days_since_last" not in f100["properties"]


def test_detail_includes_history_newest_first(seeded):
    status, body = call(seeded, "/api/establishments/100")

    assert status == 200
    assert body["name"] == "Place 100"
    assert body["score_delta"] == -14
    assert [h["score"] for h in body["history"]] == [78, 92, 95]
    assert body["source"] == "austin"
    assert body["history"][0]["result"] is None   # Austin publishes no pass/fail


def test_detail_without_coordinates_still_works(seeded):
    status, body = call(seeded, "/api/establishments/300")
    assert status == 200 and body["lat"] is None


@pytest.mark.parametrize("path", ["/api/establishments/999", "/api/establishments/abc", "/api/establishments/1/x", "/api/establishments/a_b",
                                  "/api/establishments/..%2F100"])
def test_detail_unknown_or_malformed_is_404(seeded, path):
    status, _ = call(seeded, path)
    assert status == 404


def test_all_details_match_single_detail(seeded):
    """The bulk query the publish step uses must produce exactly what the per-id query does."""
    bulk = list(api.all_establishment_details(seeded))

    assert [d["facility_id"] for d in bulk] == ["100", "200", "300"]
    for d in bulk:
        assert api.to_json(d) == api.to_json(api.establishment_detail(seeded, d["facility_id"]))


def test_decliners(seeded):
    status, body = call(seeded, "/api/stats/decliners")

    assert status == 200
    assert [d["facility_id"] for d in body["decliners"]] == ["100"]
    assert body["decliners"][0]["score_delta"] == -14
    assert body["min_drop"] == 10 and body["window_days"] == 180


def test_wcchd_establishment_by_prefixed_id(seeded):
    from factories import wc_business, wc_envelope, wc_inspection

    load_snapshot(seeded, wc_envelope(
        [wc_inspection("2025-1124-FFE", day="20260601", score="78", result="IHH")],
        [wc_business("2025-1124-FFE")],
        {"2025-1124-FFE": {"lat": 30.51, "lon": -97.68, "zip5": "78664", "by": "census"}},
    ), "wcchd")

    status, body = call(seeded, "/api/establishments/wc-2025-1124-FFE")
    assert status == 200
    assert body["source"] == "wcchd"
    assert body["history"][0]["result"] == "ihh"
    _, geo = call(seeded, "/api/establishments")
    assert "wc-2025-1124-FFE" in {f["id"] for f in geo["features"]}


def test_numeric_inspection_ids_sort_numerically_on_the_same_day(conn):
    load_snapshot(conn, envelope([row(9, day="2026-01-01", score=80), row(10, day="2026-01-01", score=70)]), "t")
    _, body = call(conn, "/api/establishments/100")
    assert [h["id"] for h in body["history"]] == ["10", "9"]   # '10' > '9' as numbers, not as text
    assert body["latest_score"] == 70


@pytest.mark.parametrize("path", ["/api", "/api/stats", "/api/nope"])
def test_unknown_path_is_404(seeded, path):
    status, body = call(seeded, path)
    assert status == 404 and body == {"error": "not found"}
