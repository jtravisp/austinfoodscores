"""Read API: queries and response shaping.

The public API is static: after each load, `afs.publish` renders every
response below to a JSON file in S3, and CloudFront serves /api/* from there.
So there are no query parameters; the browser filters. The paths are:

    /api/establishments                  GeoJSON of every establishment with coordinates
    /api/establishments/<facility_id>    metrics + inspection history (ids are text: "12186587", "wc-2025-1124-FFE")
    /api/stats/decliners                 every current decliner, worst drop first

`route()` answers the same paths live from the database, for `afs serve`.
"""

import json
import re
from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row

# Decliner rule (docs/PRD.md): dropped >= 10 points, latest scored inspection within 180 days.
DECLINER_MIN_DROP = 10
DECLINER_WINDOW_DAYS = 180

# Austin ids are digits; WCCHD ids are "wc-" + a permit id (letters, digits, hyphens).
_DETAIL_PATH = re.compile(r"^/api/establishments/([A-Za-z0-9-]+)$")


# --- queries ----------------------------------------------------------------------------------

# No days_since_last: the files are published weekly, so the browser computes it
# from last_inspected_on instead of showing a number that is up to a week old.
_MAP_COLUMNS = "facility_id, name, address, zip5, lat, lon, latest_score, latest_band, trend, score_delta"


def establishments_geojson(conn: psycopg.Connection) -> dict:
    """Map markers. Establishments without coordinates can't be drawn, so they're excluded."""
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            f"SELECT {_MAP_COLUMNS} FROM establishment_metrics WHERE lat IS NOT NULL ORDER BY facility_id"
        ).fetchall()

    features = []
    for r in rows:
        lon, lat = r.pop("lon"), r.pop("lat")
        features.append({
            "type": "Feature",
            "id": r["facility_id"],
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": r,
        })
    return {"type": "FeatureCollection", "features": features}


_HISTORY_COLUMNS = "id, inspected_on, score, band, process, result"
# ids are text; Austin's are numbers, so length first keeps them in numeric order.
_HISTORY_ORDER = "inspected_on DESC, length(id) DESC, id DESC"


def establishment_detail(conn: psycopg.Connection, facility_id: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        est = cur.execute(
            "SELECT * FROM establishment_metrics WHERE facility_id = %s", (facility_id,)
        ).fetchone()
        if est is None:
            return None
        est["history"] = cur.execute(
            f"SELECT {_HISTORY_COLUMNS} FROM inspections WHERE facility_id = %s ORDER BY {_HISTORY_ORDER}",
            (facility_id,),
        ).fetchall()
    return est


def all_establishment_details(conn: psycopg.Connection) -> Iterator[dict]:
    """establishment_detail() for every establishment, in two queries instead of one per id.

    Yields the same shape as establishment_detail(), ordered by facility_id.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        establishments = cur.execute("SELECT * FROM establishment_metrics ORDER BY facility_id").fetchall()
        history: dict[str, list[dict]] = {}
        for r in cur.execute(
            f"SELECT facility_id, {_HISTORY_COLUMNS} FROM inspections ORDER BY facility_id, {_HISTORY_ORDER}"
        ):
            history.setdefault(r.pop("facility_id"), []).append(r)
    for est in establishments:
        est["history"] = history.get(est["facility_id"], [])
        yield est


def decliners(conn: psycopg.Connection) -> dict:
    """Every current decliner. Small (about a hundred), so the browser filters by ZIP and trims."""
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """
            SELECT facility_id, name, address, zip5, lat, lon,
                   latest_score, latest_band, previous_score, score_delta, latest_scored_on
            FROM establishment_metrics
            WHERE score_delta <= -%(min_drop)s
              AND latest_scored_on >= austin_today() - %(window)s
            ORDER BY score_delta, latest_scored_on DESC, facility_id
            """,
            {"min_drop": DECLINER_MIN_DROP, "window": DECLINER_WINDOW_DAYS},
        ).fetchall()
    return {"min_drop": DECLINER_MIN_DROP, "window_days": DECLINER_WINDOW_DAYS, "decliners": rows}


# --- routing (local `afs serve` only) ----------------------------------------------------------

def route(conn: psycopg.Connection, path: str) -> tuple[int, str, dict]:
    """Answer one /api/... path live. Returns (status, content_type, body).

    Mirrors what CloudFront serves from the published files, including a
    404 for anything that has no file.
    """
    if path == "/api/establishments":
        # GeoJSON, but labeled application/json: CloudFront only compresses types
        # on its list, and geo+json isn't (the map is ~1.9 MB raw, ~250 KB gzipped).
        return 200, "application/json", establishments_geojson(conn)
    if path == "/api/stats/decliners":
        return 200, "application/json", decliners(conn)
    if match := _DETAIL_PATH.match(path):
        detail = establishment_detail(conn, match.group(1))
        if detail is not None:
            return 200, "application/json", detail
    return 404, "application/json", {"error": "not found"}


def to_json(body: dict) -> str:
    """JSON with dates as ISO strings and NUMERIC values as floats."""
    def default(value):
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, Decimal):
            return float(value)
        raise TypeError(f"not JSON serializable: {type(value).__name__}")

    return json.dumps(body, default=default, separators=(",", ":"))
