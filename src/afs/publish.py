"""Render the read API to static files.

The data only changes when a load runs (weekly), so instead of answering
every request from the database, the publish step writes each API response
to a file once. CloudFront serves /api/* from those files, and the database
can stay stopped between ingests.

Like pipeline.py, this leaves storage to the caller: the publish Lambda
uploads the files to S3, and `afs publish` just reports what it would upload.
(They can't be written to a local disk as-is: "api/establishments" is both a
file and the prefix of "api/establishments/<id>", which S3 allows and a
filesystem doesn't.)
"""

from collections.abc import Iterator
from dataclasses import dataclass

import psycopg

from afs import api

# Browsers recheck after 5 minutes. CloudFront keeps a copy for a day (s-maxage),
# and every publish invalidates /api/*, so a new publish shows up at once anyway.
CACHE_CONTROL = "public, max-age=300, s-maxage=86400"


@dataclass(frozen=True)
class File:
    key: str  # S3 key == URL path without the leading slash, e.g. "api/establishments/123"
    content_type: str
    body: bytes


def _file(key: str, content_type: str, body: dict) -> File:
    return File(key, content_type, api.to_json(body).encode())


def build(conn: psycopg.Connection) -> Iterator[File]:
    """Every file the site reads: the map, the decliners, and one detail per establishment."""
    # application/json, not geo+json: CloudFront won't compress geo+json (see api.route).
    yield _file("api/establishments", "application/json", api.establishments_geojson(conn))
    yield _file("api/stats/decliners", "application/json", api.decliners(conn))
    for detail in api.all_establishment_details(conn):
        yield _file(f"api/establishments/{detail['facility_id']}", "application/json", detail)

