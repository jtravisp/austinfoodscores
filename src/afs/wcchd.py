"""Williamson County & Cities Health District (WCCHD) inspection scores.

WCCHD inspects Round Rock, Georgetown, Cedar Park, Leander, Hutto, Taylor and
unincorporated Williamson County. (Pflugerville is inspected by Austin Public
Health and is already in the Austin feed.) It publishes one public ZIP, no key:

    businesses.csv    business_id, name, address, city, state   (no ZIP, no coordinates)
    inspections.csv   business_id, date (YYYYMMDD), score, result (Pass/Fail/IHH),
                      type (Routine/Followup)

The file lists only currently permitted businesses, so history for closed
places exists only in our database. There's no inspection id; see inspection_id().

Snapshot envelope (afs/snapshot.py), dataset 'wcchd':
    rows        inspections.csv rows, untouched
    businesses  {business_id: businesses.csv row} for every business a row references
    geocodes    {business_id: {lat, lon, zip5, by}} from afs/geocode.py
    watermark   the ZIP's Last-Modified; query is the ZIP's URL

Download is stdlib-only (like socrata.py); parsing and transform are pure.
"""

import csv
import io
import re
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date, datetime
from email.utils import parsedate_to_datetime

from afs.transform import Establishment, Inspection, RejectedRow, TransformResult, clean_text

DATASET = "wcchd"
SOURCE = "wcchd"
URL = "https://storage.googleapis.com/ehyelp/WCCHD%20Food%20Inspections.zip"
ID_PREFIX = "wc-"

_PROCESS = {"routine": ("R", "Routine Inspection"), "followup": ("F", "Follow-Up Inspection")}
_RESULT = {"pass": "pass", "fail": "fail", "ihh": "ihh"}
_BUSINESS_ID = re.compile(r"^[A-Za-z0-9-]+$")


# --- download + parse --------------------------------------------------------------------------

def download(url: str = URL, timeout: int = 60) -> tuple[bytes, datetime]:
    """The ZIP's bytes and its Last-Modified time (the watermark)."""
    request = urllib.request.Request(url, headers={"User-Agent": "austinfoodscores-ingest"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(), parsedate_to_datetime(response.headers["Last-Modified"])


def _csv(archive: zipfile.ZipFile, name: str) -> list[dict]:
    text = archive.read(name).decode("utf-8-sig")  # the files start with a BOM
    return list(csv.DictReader(io.StringIO(text, newline="")))


def parse(data: bytes) -> tuple[list[dict], dict[str, dict]]:
    """ZIP bytes -> (inspection rows, {business_id: business row} for the businesses they reference)."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        inspections = _csv(archive, "inspections.csv")
        businesses = {b["business_id"]: b for b in _csv(archive, "businesses.csv")}
    if not inspections or "business_id" not in inspections[0]:
        raise ValueError("inspections.csv is empty or has an unexpected header")
    referenced = {r["business_id"] for r in inspections}
    return inspections, {k: v for k, v in businesses.items() if k in referenced}


def inspected_addresses(businesses: dict[str, dict]) -> dict[str, tuple[str, str]]:
    """{business_id: (street, city)} for geocoding."""
    return {
        bid: (clean_text(b.get("address")) or "", city_name(b.get("city")) or "")
        for bid, b in businesses.items()
        if clean_text(b.get("address"))
    }


# --- transform (pure) --------------------------------------------------------------------------

def city_name(value: str | None) -> str | None:
    """'ROUND ROCK' / 'round rock' / 'TAYLOR,' -> 'Round Rock' / 'Taylor'."""
    cleaned = clean_text((value or "").strip(" ,"))
    return cleaned.title() if cleaned else None


def to_score(value: str | None) -> int | None:
    """WCCHD's 100 - demerits. Zero or below is junk (the file has -532) -> None."""
    if value is None or value.strip() == "":
        return None
    try:
        number = float(value)
    except ValueError as exc:
        raise RejectedRow(f"invalid score {value!r}") from exc
    if not number.is_integer() or number > 100:
        raise RejectedRow(f"invalid score {value!r}")
    return int(number) if number > 0 else None


def to_date(value: str) -> date:
    try:
        return datetime.strptime(value.strip(), "%Y%m%d").date()
    except ValueError as exc:
        raise RejectedRow(f"invalid date {value!r}") from exc


def address(street: str | None, city: str | None, zip5: str | None) -> str | None:
    """'1906 S BAGDAD RD, Leander, TX 78641'. (WCCHD streets can carry ', Suite C', so a comma before the city.)"""
    if not street:
        return None
    return ", ".join(p for p in [street, city, f"TX {zip5}" if zip5 else "TX"] if p)


def inspection_id(business_id: str, inspected_on: date, type_code: str, n: int) -> str:
    """'wc-2025-1124-FFE-20261120-R-1'.

    WCCHD publishes no inspection id. Business, date and type identify an
    inspection, and survive a corrected score. A few businesses have two
    inspections of the same type on one day; `n` numbers those, in (score,
    result) order so the ids don't depend on the file's row order.
    """
    return f"{ID_PREFIX}{business_id}-{inspected_on:%Y%m%d}-{type_code}-{n}"


def transform(envelope: dict) -> TransformResult:
    """A WCCHD snapshot envelope -> records. Unusable rows go to `rejects`."""
    businesses: dict[str, dict] = envelope["businesses"]
    geocodes: dict[str, dict] = envelope.get("geocodes", {})
    result = TransformResult()

    parsed = []
    for raw in envelope["rows"]:
        try:
            bid = (raw.get("business_id") or "").strip()
            if not _BUSINESS_ID.match(bid):
                raise RejectedRow(f"invalid business_id {bid!r}")
            business = businesses.get(bid)
            if business is None:
                raise RejectedRow("business_id not in businesses.csv")
            name = clean_text(business.get("name"))
            if name is None:
                raise RejectedRow("missing name")
            process = _PROCESS.get((raw.get("type") or "").strip().lower())
            if process is None:
                raise RejectedRow(f"unknown type {raw.get('type')!r}")
            outcome = _RESULT.get((raw.get("result") or "").strip().lower())
            if outcome is None:
                raise RejectedRow(f"unknown result {raw.get('result')!r}")
            parsed.append((bid, to_date(raw.get("date") or ""), process, to_score(raw.get("score")), outcome, name, raw))
        except RejectedRow as exc:
            result.rejects.append((raw, str(exc)))

    same_key: dict[tuple, list] = defaultdict(list)
    for p in parsed:
        same_key[(p[0], p[1], p[2][0])].append(p)

    for (bid, inspected_on, type_code), group in same_key.items():
        group.sort(key=lambda p: (p[3] is None, p[3] or 0, p[4]))
        for n, (_, _, process, score, outcome, name, _) in enumerate(group, start=1):
            business = businesses[bid]
            geo = geocodes.get(bid) or {}
            zip5 = geo.get("zip5")
            facility_id = ID_PREFIX + bid
            est = Establishment(
                facility_id=facility_id,
                name=name,
                address=address(clean_text(business.get("address")), city_name(business.get("city")), zip5),
                zip5=zip5,
                lat=geo.get("lat"),
                lon=geo.get("lon"),
                source=SOURCE,
            )
            insp = Inspection(
                id=inspection_id(bid, inspected_on, type_code, n),
                facility_id=facility_id,
                inspected_on=inspected_on,
                score=score,
                process=process[1],
                result=outcome,
            )
            result.add(est, insp)
    return result
