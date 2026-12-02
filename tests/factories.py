"""Builders for raw API rows and snapshot envelopes, shared by integration tests."""

from datetime import UTC, datetime

from afs import snapshot

WATERMARK = datetime(2026, 10, 1, 17, 2, 23, tzinfo=UTC)


def row(inspection_id: int, facility_id: int = 100, day: str = "2026-01-01", score: int | None = 95, **extra) -> dict:
    """A raw API row as Socrata returns it (strings; null fields omitted)."""
    r = {
        "inspectionid": str(inspection_id),
        "facility_id": str(facility_id),
        "restaurant_name": f"Place {facility_id}",
        "address": "1 Main St Austin, TX 78701",
        "zip_code": "78701-1234",
        "inspection_date": f"{day}T00:00:00.000",
        "process_description": "Routine Inspection",
        "lat": "30.27",
        "lng": "-97.74",
    }
    if score is not None:
        r["score"] = f"{score}.000000"
    r.update(extra)
    return r


def envelope(rows, watermark=WATERMARK, query="SELECT *", fetched=datetime(2026, 10, 8, tzinfo=UTC)) -> dict:
    return snapshot.build(dataset="ecmv-9xxi", fetched_at=fetched, watermark=watermark, query=query, rows=rows)


# --- WCCHD (Williamson County) ------------------------------------------------------------------

def wc_business(business_id: str = "RR-1", name: str = "Alcove Cantina", address: str = "201 E MAIN ST",
                city: str = "ROUND ROCK") -> dict:
    return {"business_id": business_id, "name": name, "address": address, "city": city, "state": "TX"}


def wc_inspection(business_id: str = "RR-1", day: str = "20260601", score: str = "92",
                  result: str = "Pass", type_: str = "Routine") -> dict:
    return {"business_id": business_id, "date": day, "score": score, "result": result, "type": type_}


def wc_zip(businesses: list[dict], inspections: list[dict]) -> bytes:
    """A ZIP shaped like WCCHD's: two CSVs with a BOM and CRLF line endings."""
    import csv
    import io
    import zipfile

    def to_csv(rows, fields):
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)
        return "﻿" + buf.getvalue()

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("businesses.csv", to_csv(businesses, ["business_id", "name", "address", "city", "state"]))
        z.writestr("inspections.csv", to_csv(inspections, ["business_id", "date", "score", "result", "type"]))
        z.writestr("feed_info.xlsx", b"not parsed")
    return out.getvalue()


def wc_envelope(inspections, businesses, geocodes=None, watermark=WATERMARK,
                fetched=datetime(2026, 10, 8, tzinfo=UTC)) -> dict:
    env = snapshot.build(dataset="wcchd", fetched_at=fetched, watermark=watermark,
                         query="https://example.test/wcchd.zip", rows=inspections)
    env["businesses"] = {b["business_id"]: b for b in businesses}
    env["geocodes"] = geocodes or {}
    return env
