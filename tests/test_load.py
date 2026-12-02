"""Integration tests: load snapshots into a real Postgres and check the results."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from afs import pipeline, snapshot
from afs.pipeline import LoadError, load_snapshot, too_many_rejects
from factories import WATERMARK, envelope, row, wc_business, wc_envelope, wc_inspection, wc_zip


def count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def runs(conn) -> list[tuple]:
    return conn.execute("SELECT status, rows_upserted, rows_rejected FROM ingest_runs ORDER BY id").fetchall()


# --- loading and idempotency -----------------------------------------------------

def test_load_inserts_rows(conn):
    result = load_snapshot(conn, envelope([row(1), row(2, facility_id=200)]), "test")

    assert result.status == "succeeded"
    assert result.rows_upserted == 2
    assert count(conn, "establishments") == 2
    assert count(conn, "inspections") == 2


def test_same_snapshot_twice_is_skipped(conn):
    env = envelope([row(1), row(2)])
    load_snapshot(conn, env, "test")
    second = load_snapshot(conn, env, "test")

    assert second.status == "skipped"
    assert runs(conn) == [("succeeded", 2, 0), ("skipped", None, None)]


def test_forced_reload_changes_nothing(conn):
    env = envelope([row(1), row(2)])
    load_snapshot(conn, env, "test")
    second = load_snapshot(conn, env, "test", force=True)

    assert second.status == "succeeded"
    assert second.rows_upserted == 0  # nothing new or changed
    assert count(conn, "inspections") == 2


def test_different_query_same_watermark_is_not_skipped(conn):
    load_snapshot(conn, envelope([row(1)], query="SELECT * WHERE recent"), "test")
    result = load_snapshot(conn, envelope([row(1), row(2)], query="SELECT *"), "test")

    assert result.status == "succeeded"
    assert count(conn, "inspections") == 2


def test_corrected_score_is_updated(conn):
    load_snapshot(conn, envelope([row(1, score=None)]), "test")
    result = load_snapshot(conn, envelope([row(1, score=88)], watermark=WATERMARK + timedelta(days=14)), "test")

    assert result.rows_upserted == 1
    assert conn.execute("SELECT score, band FROM inspections WHERE id = '1'").fetchone() == (88, "yellow")


def test_history_is_kept_when_rows_leave_the_source(conn):
    load_snapshot(conn, envelope([row(1, day="2023-01-01"), row(2)]), "test")
    load_snapshot(conn, envelope([row(2)], watermark=WATERMARK + timedelta(days=14)), "test")

    assert count(conn, "inspections") == 2


def test_establishment_seen_window_and_coords(conn):
    first = datetime(2026, 9, 1, tzinfo=UTC)
    later = datetime(2026, 10, 8, tzinfo=UTC)
    load_snapshot(conn, envelope([row(1)], fetched=first), "test")
    no_coords = row(2, day="2026-02-01")
    del no_coords["lat"], no_coords["lng"]
    load_snapshot(conn, envelope([no_coords], watermark=WATERMARK + timedelta(days=14), fetched=later), "test")

    lat, first_seen, last_seen = conn.execute(
        "SELECT lat, first_seen, last_seen FROM establishments WHERE facility_id = '100'"
    ).fetchone()
    assert lat == pytest.approx(30.27)  # not wiped by the coord-less row
    assert (first_seen, last_seen) == (date(2026, 9, 1), date(2026, 10, 8))


# --- rejects and failures ----------------------------------------------------------

def test_few_rejects_are_recorded_and_skipped(conn):
    rows = [row(i) for i in range(1, 201)] + [row(999, inspection_date="garbage")]  # 1 of 201 < 1%
    result = load_snapshot(conn, envelope(rows), "test")

    assert result.status == "succeeded"
    assert result.rows_rejected == 1
    sample = conn.execute("SELECT reject_samples FROM ingest_runs").fetchone()[0]
    assert sample[0]["row"]["inspectionid"] == "999"


def test_too_many_rejects_fails_and_loads_nothing(conn):
    rows = [row(1), row(2, inspection_date="garbage")]  # 50%
    with pytest.raises(LoadError, match="1 of 2 rows rejected"):
        load_snapshot(conn, envelope(rows), "test")

    assert count(conn, "inspections") == 0
    status, error = conn.execute("SELECT status, error FROM ingest_runs").fetchone()
    assert status == "failed" and "LoadError" in error


def test_failed_run_does_not_block_retry(conn):
    with pytest.raises(LoadError):
        load_snapshot(conn, envelope([]), "test")
    assert load_snapshot(conn, envelope([row(1)]), "test").status == "succeeded"


@pytest.mark.parametrize(
    "rejected, total, expected",
    [(0, 100, False), (1, 100, False), (2, 100, True), (0, 0, True)],
)
def test_too_many_rejects(rejected, total, expected):
    assert too_many_rejects(rejected, total) is expected


# --- WCCHD (Williamson County) alongside Austin ---------------------------------------

GEO = {"RR-1": {"lat": 30.51, "lon": -97.68, "zip5": "78664", "by": "census"}}


def test_wcchd_loads_next_to_austin(conn):
    load_snapshot(conn, envelope([row(1)]), "austin")
    result = load_snapshot(conn, wc_envelope(
        [wc_inspection(day="20260101", score="95"), wc_inspection(day="20260601", score="66", result="Fail")],
        [wc_business()], GEO,
    ), "wcchd")

    assert result.status == "succeeded" and result.rows_upserted == 2
    assert conn.execute("SELECT facility_id, source FROM establishments ORDER BY 1").fetchall() == [
        ("100", "austin"), ("wc-RR-1", "wcchd"),
    ]
    m = metrics(conn, "wc-RR-1")
    assert (m["source"], m["latest_score"], m["latest_band"], m["score_delta"]) == ("wcchd", 66, "red", -29)
    assert conn.execute("SELECT result FROM inspections WHERE facility_id = 'wc-RR-1' ORDER BY inspected_on")\
        .fetchall() == [("pass",), ("fail",)]


def test_wcchd_same_file_twice_is_skipped(conn):
    env = wc_envelope([wc_inspection()], [wc_business()], GEO)
    load_snapshot(conn, env, "wcchd")
    assert load_snapshot(conn, env, "wcchd").status == "skipped"


def test_same_watermark_from_both_sources_is_not_confused(conn):
    """Skipping is per (watermark, query); the sources have different queries."""
    load_snapshot(conn, envelope([row(1)]), "austin")
    assert load_snapshot(conn, wc_envelope([wc_inspection()], [wc_business()]), "wcchd").status == "succeeded"


def test_wcchd_lost_geocode_keeps_known_point_and_zip(conn):
    load_snapshot(conn, wc_envelope([wc_inspection()], [wc_business()], GEO), "wcchd")
    load_snapshot(conn, wc_envelope([wc_inspection()], [wc_business()], {}, watermark=WATERMARK + timedelta(days=7)),
                  "wcchd")
    assert conn.execute("SELECT lat, zip5 FROM establishments").fetchone() == (pytest.approx(30.51), "78664")


def test_wcchd_orphans_up_to_three_percent_are_tolerated(conn):
    rows = [wc_inspection(day=f"2026{m:02d}{d:02d}") for m in range(1, 11) for d in range(1, 11)]  # 100 rows
    orphans = [wc_inspection("GONE-1"), wc_inspection("GONE-2")]
    result = load_snapshot(conn, wc_envelope(rows + orphans, [wc_business()]), "wcchd")
    assert result.status == "succeeded" and result.rows_rejected == 2

    with pytest.raises(LoadError, match="limit 3%"):
        load_snapshot(conn, wc_envelope(rows[:10] + orphans, [wc_business()], watermark=WATERMARK + timedelta(days=7)),
                      "wcchd")


def test_unknown_dataset_fails(conn):
    env = envelope([row(1)])
    env["dataset"] = "mystery"
    with pytest.raises(LoadError, match="unknown dataset"):
        load_snapshot(conn, env, "test")


def test_fetch_wcchd_snapshot_round_trips_through_load(conn):
    """Download -> parse -> geocode -> envelope -> encode/decode -> load, with fakes for the network."""
    data = wc_zip([wc_business()], [wc_inspection()])
    modified = datetime(2026, 11, 23, 21, 0, 31, tzinfo=UTC)
    answer = '"0","x","Match","Exact","201 E MAIN ST, ROUND ROCK, TX, 78664","-97.678,30.508","1","L"'
    cache = {}

    key, blob, env = pipeline.fetch_wcchd_snapshot(
        cache, now=datetime(2026, 12, 2, 13, 0, tzinfo=UTC),
        download=lambda: (data, modified), post=lambda url, body, ct: answer,
    )

    assert key == "raw/2026-12-02/wcchd-130000Z.json.gz"
    assert env["watermark"] == modified.isoformat() and env["geocodes"]["RR-1"]["zip5"] == "78664"
    assert len(cache) == 1
    assert load_snapshot(conn, snapshot.decode(blob), key).status == "succeeded"
    assert conn.execute("SELECT zip5, lat FROM establishments").fetchone() == ("78664", pytest.approx(30.508))


# --- metrics view -------------------------------------------------------------------

def metrics(conn, facility_id: str = "100") -> dict:
    cur = conn.execute("SELECT * FROM establishment_metrics WHERE facility_id = %s", (facility_id,))
    return dict(zip([c.name for c in cur.description], cur.fetchone()))


def test_metrics_declining(conn):
    load_snapshot(conn, envelope([
        row(1, day="2024-01-01", score=72),   # outside the last 3
        row(2, day="2025-01-01", score=98),
        row(3, day="2025-07-01", score=90),
        row(4, day="2026-01-01", score=78),
    ]), "test")
    m = metrics(conn)

    assert m["latest_score"] == 78
    assert m["latest_band"] == "yellow"
    assert m["previous_score"] == 90
    assert m["score_delta"] == -12
    assert m["trend"] == "declining"
    assert float(m["trend_slope"]) == -10.0   # 98 -> 90 -> 78
    assert m["inspections_under_80"] == 2
    assert m["scored_inspections"] == 4
    austin_today = datetime.now(ZoneInfo("America/Chicago")).date()
    assert m["days_since_last"] == (austin_today - date(2026, 1, 1)).days


def test_metrics_stable_and_same_day_tiebreak(conn):
    load_snapshot(conn, envelope([
        row(1, day="2025-01-01", score=95),
        row(2, day="2026-01-01", score=94),
        row(3, day="2026-01-01", score=96),   # same day, higher id = later
    ]), "test")
    m = metrics(conn)

    assert m["latest_score"] == 96
    assert m["previous_score"] == 94
    assert m["trend"] == "stable"


def test_metrics_gentle_slide_is_stable(conn):
    load_snapshot(conn, envelope([
        row(1, day="2025-01-01", score=96),
        row(2, day="2025-07-01", score=94),
        row(3, day="2026-01-01", score=92),   # slope -2: inside the +/-3 dead band
    ]), "test")
    assert metrics(conn)["trend"] == "stable"


def test_metrics_zero_score_is_ignored(conn):
    load_snapshot(conn, envelope([
        row(1, day="2025-01-01", score=98),
        row(2, day="2026-01-01", score=0),
    ]), "test")
    m = metrics(conn)

    assert m["latest_score"] == 98
    assert m["score_delta"] is None


def test_metrics_ignore_null_scores_and_need_three_points(conn):
    load_snapshot(conn, envelope([
        row(1, day="2025-01-01", score=90),
        row(2, day="2026-01-01", score=None),
        row(3, day="2026-02-01", score=80),
    ]), "test")
    m = metrics(conn)

    assert m["latest_score"] == 80              # the unscored visit is skipped
    assert m["score_delta"] == -10
    assert m["trend"] is None                    # only 2 scored inspections
    assert m["last_inspected_on"] == date(2026, 2, 1)
