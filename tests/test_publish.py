"""Publish: the static files must be exactly what the live routes return."""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from afs import api, publish
from afs.pipeline import load_snapshot
from factories import envelope, row


@pytest.fixture
def seeded(conn):
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    rows = [
        row(1, 100, day=(today - timedelta(days=200)).isoformat(), score=95),
        row(2, 100, day=(today - timedelta(days=20)).isoformat(), score=80),
        row(3, 200, day=(today - timedelta(days=60)).isoformat(), score=91),
    ]
    load_snapshot(conn, envelope(rows, fetched=datetime.now(UTC)), "test")
    return conn


def test_build_writes_one_file_per_path(seeded):
    files = {f.key: f for f in publish.build(seeded)}

    assert set(files) == {
        "api/establishments",
        "api/stats/decliners",
        "api/establishments/100",
        "api/establishments/200",
    }
    # Not application/geo+json: CloudFront doesn't compress that type (verified in dev).
    assert all(f.content_type == "application/json" for f in files.values())


def test_files_match_live_routes(seeded):
    """S3 key == URL path minus the slash, and the bytes == what `afs serve` returns there."""
    for f in publish.build(seeded):
        status, content_type, body = api.route(seeded, "/" + f.key)
        assert status == 200
        assert f.content_type == content_type
        assert f.body == api.to_json(body).encode()


def test_files_are_json(seeded):
    files = {f.key: json.loads(f.body) for f in publish.build(seeded)}
    assert [d["facility_id"] for d in files["api/stats/decliners"]["decliners"]] == ["100"]
    assert len(files["api/establishments/100"]["history"]) == 2


def test_empty_database_still_publishes_the_collections(conn):
    keys = [f.key for f in publish.build(conn)]
    assert keys == ["api/establishments", "api/stats/decliners"]


def test_cache_control_lets_cloudfront_keep_files_longer_than_browsers():
    assert "max-age=300" in publish.CACHE_CONTROL
    assert "s-maxage=86400" in publish.CACHE_CONTROL
