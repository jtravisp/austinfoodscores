"""Geocode WCCHD addresses: the Census batch geocoder first, Amazon Location for the misses.

WCCHD's file has street addresses but no coordinates or ZIP codes.

- The Census Bureau's batch geocoder is free and keyless, and does ~2,000
  addresses in about 15 seconds. It matched 81% of WCCHD's in testing; it doesn't
  know most addresses along highways (IH 35, SH 29, US 183, RM 1431).
- Amazon Location Service (Places v2 `Geocode`) is the fallback, one request per
  address. Its results are stored, so it's called with IntendedUse="Storage"
  (results may then be kept indefinitely; SingleUse results may not be cached).

Results, misses included, are cached by address, so a weekly run only looks
up addresses it hasn't seen (and retries misses after RETRY_MISSES_DAYS). The
fetch Lambda keeps the cache in S3; `afs fetch-wcchd` keeps it under data/.

Only results inside BBOX (Williamson County plus a margin) are accepted, so a
bad match can't put a Round Rock restaurant somewhere else in Texas.
"""

import csv
import io
import json
import re
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date

from afs.transform import to_zip5

CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
CENSUS_BATCH = 5000  # the service allows 10,000 per request
RETRY_MISSES_DAYS = 30
BBOX = (-98.4, 30.2, -97.0, 31.1)  # west, south, east, north
# Address-level matches only. Secondary = a suite inside a matched building.
# Not Street: a highway's midpoint can be miles off.
LOCATION_PLACE_TYPES = {"PointAddress", "InterpolatedAddress", "SecondaryAddress", "InferredSecondaryAddress"}


@dataclass(frozen=True)
class Geocode:
    lat: float | None
    lon: float | None
    zip5: str | None
    by: str | None  # 'census' | 'location' | None (no match)
    checked: str    # ISO date of the lookup


def cache_key(street: str, city: str) -> str:
    return re.sub(r"\s+", " ", f"{street}|{city}".upper()).strip()


def in_bbox(lat: float, lon: float) -> bool:
    west, south, east, north = BBOX
    return west <= lon <= east and south <= lat <= north


# --- Census batch ------------------------------------------------------------------------------

# post(url, body bytes, content type) -> response text
Post = Callable[[str, bytes, str], str]


def http_post(url: str, body: bytes, content_type: str) -> str:
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": content_type, "User-Agent": "austinfoodscores-ingest"},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return response.read().decode("utf-8", errors="replace")


def _multipart(fields: dict[str, str], file_field: str, filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        "Content-Type: text/csv\r\n\r\n".encode() + content + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def parse_census(text: str) -> dict[str, tuple[float, float, str | None]]:
    """Census batch CSV -> {id: (lat, lon, zip5)} for matches.

    Match rows: id, input, "Match", Exact|Non_Exact, matched address, "lon,lat", tiger id, side.
    No_Match / Tie rows carry no coordinates.
    """
    out = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 6 or row[2] != "Match":
            continue
        lon, lat = (float(v) for v in row[5].split(","))
        out[row[0]] = (lat, lon, to_zip5(row[4].rsplit(",", 1)[-1]))
    return out


def census(addresses: dict[str, tuple[str, str]], post: Post = http_post) -> dict[str, tuple[float, float, str | None]]:
    """{key: (street, city)} -> {key: (lat, lon, zip5)} for the ones Census matched."""
    keys = list(addresses)
    out = {}
    for start in range(0, len(keys), CENSUS_BATCH):
        chunk = keys[start:start + CENSUS_BATCH]
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        for n, key in enumerate(chunk):
            street, city = addresses[key]
            writer.writerow([n, street, city, "TX", ""])
        body, content_type = _multipart(
            {"benchmark": "Public_AR_Current"}, "addressFile", "addresses.csv", buf.getvalue().encode()
        )
        for n, match in parse_census(post(CENSUS_URL, body, content_type)).items():
            out[chunk[int(n)]] = match
    return out


# --- Amazon Location ---------------------------------------------------------------------------

def location(client, street: str, city: str) -> tuple[float, float, str | None] | None:
    """One Amazon Location (geo-places) lookup; None unless it's an address-level match."""
    items = client.geocode(
        QueryComponents={"Country": "USA", "Region": "TX", "Locality": city, "Street": street},
        Filter={"IncludeCountries": ["USA"]},
        BiasPosition=[-97.68, 30.6],  # Round Rock-ish, [lon, lat]
        MaxResults=1,
        IntendedUse="Storage",
    ).get("ResultItems", [])
    if not items or items[0].get("PlaceType") not in LOCATION_PLACE_TYPES:
        return None
    lon, lat = items[0]["Position"]
    return lat, lon, to_zip5(items[0].get("Address", {}).get("PostalCode"))


# --- orchestration -----------------------------------------------------------------------------

def _stale(entry: dict, today: date) -> bool:
    """Cached misses are retried after RETRY_MISSES_DAYS; hits are kept."""
    return entry.get("lat") is None and (today - date.fromisoformat(entry["checked"])).days >= RETRY_MISSES_DAYS


def geocode_all(
    addresses: dict[str, tuple[str, str]],
    cache: dict[str, dict],
    *,
    today: date,
    post: Post = http_post,
    location_client=None,
    log: Callable[[str], None] = print,
) -> tuple[dict[str, dict], dict]:
    """{business_id: (street, city)} -> ({business_id: geocode dict}, stats). Updates `cache` in place.

    Without a location_client (local runs), Census misses stay unmapped.
    """
    by_key = {cache_key(*a): a for a in addresses.values()}
    todo = {k: a for k, a in by_key.items() if k not in cache or _stale(cache[k], today)}
    stats = {"addresses": len(by_key), "looked_up": len(todo), "census": 0, "location": 0, "unmatched": 0, "errors": 0}

    if todo:
        found = {k: v for k, v in census(todo, post).items() if in_bbox(v[0], v[1])}
        stats["census"] = len(found)
        for key in todo:
            hit, by = found.get(key), "census"
            if hit is None and location_client is not None:
                try:
                    hit, by = location(location_client, *todo[key]), "location"
                except Exception as exc:  # throttled, network: not cached, so next week retries it
                    log(f"geocode: location failed for {key!r}: {exc}")
                    stats["errors"] += 1
                    continue
                if hit is not None and not in_bbox(hit[0], hit[1]):
                    hit = None
                stats["location"] += hit is not None
            if hit is None:
                stats["unmatched"] += 1
                cache[key] = asdict(Geocode(None, None, None, None, today.isoformat()))
            else:
                cache[key] = asdict(Geocode(hit[0], hit[1], hit[2], by, today.isoformat()))
    log(f"geocode: {json.dumps(stats)}")

    result = {}
    for bid, a in addresses.items():
        entry = cache.get(cache_key(*a))
        if entry and entry.get("lat") is not None:
            result[bid] = {k: entry[k] for k in ("lat", "lon", "zip5", "by")}
    return result, stats
