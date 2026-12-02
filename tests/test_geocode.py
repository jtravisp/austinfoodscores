"""Geocoding: Census batch parsing, the Amazon Location fallback, and the cache (all offline)."""

import csv
import io
from datetime import date

import pytest

from afs import geocode

TODAY = date(2026, 12, 2)
ROUND_ROCK = (30.508, -97.678)


def census_line(n, matched=True, lat=ROUND_ROCK[0], lon=ROUND_ROCK[1], zip5="78664", status="Match"):
    if not matched:
        return f'"{n}","x, Round Rock, TX, ","{status}"'
    return (f'"{n}","x, Round Rock, TX, ","Match","Exact","201 E MAIN ST, ROUND ROCK, TX, {zip5}",'
            f'"{lon},{lat}","1234","L"')


class FakeCensus:
    """Answers each batch from a {street: response-line builder} table; records what it was sent."""

    def __init__(self, answers):
        self.answers = answers
        self.requests = []

    def __call__(self, url, body, content_type):
        assert url == geocode.CENSUS_URL and content_type.startswith("multipart/form-data; boundary=")
        assert b'name="benchmark"' in body and b"Public_AR_Current" in body
        sent = body.split(b"\r\n\r\n", 2)[2].split(b"\r\n--", 1)[0].decode()
        rows = list(csv.reader(io.StringIO(sent)))
        self.requests.append(rows)
        return "\n".join(self.answers.get(street, lambda n: census_line(n, matched=False))(n)
                         for n, street, *_ in rows)


class FakePlaces:
    def __init__(self, items=None, error=None):
        self.items, self.error, self.calls = items or [], error, []

    def geocode(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"ResultItems": self.items}


def point(lat=30.62, lon=-97.67, place_type="PointAddress", zip5="78626-1234"):
    return [{"PlaceType": place_type, "Position": [lon, lat], "Address": {"PostalCode": zip5}}]


# --- census --------------------------------------------------------------------------------------

def test_parse_census_keeps_matches_only():
    text = "\n".join([census_line(0), census_line(1, matched=False), census_line(2, matched=False, status="Tie")])
    assert geocode.parse_census(text) == {"0": (ROUND_ROCK[0], ROUND_ROCK[1], "78664")}


def test_census_maps_results_back_to_keys():
    post = FakeCensus({"201 E MAIN ST": lambda n: census_line(n)})
    found = geocode.census({"k1": ("9 NOWHERE", "Taylor"), "k2": ("201 E MAIN ST", "Round Rock")}, post)

    assert found == {"k2": (ROUND_ROCK[0], ROUND_ROCK[1], "78664")}
    assert post.requests[0] == [["0", "9 NOWHERE", "Taylor", "TX", ""], ["1", "201 E MAIN ST", "Round Rock", "TX", ""]]


def test_census_splits_large_inputs_into_batches(monkeypatch):
    monkeypatch.setattr(geocode, "CENSUS_BATCH", 2)
    post = FakeCensus({})
    geocode.census({f"k{i}": (f"{i} ST", "Hutto") for i in range(5)}, post)
    assert [len(r) for r in post.requests] == [2, 2, 1]


# --- location ------------------------------------------------------------------------------------

@pytest.mark.parametrize("place_type", sorted(geocode.LOCATION_PLACE_TYPES))
def test_location_accepts_address_level_matches_and_asks_for_storage(place_type):
    places = FakePlaces(point(place_type=place_type))
    assert geocode.location(places, "4401 N IH 35", "Georgetown") == (30.62, -97.67, "78626")
    call = places.calls[0]
    assert call["IntendedUse"] == "Storage"   # we keep results; SingleUse results may not be cached
    assert call["QueryComponents"]["Street"] == "4401 N IH 35"


@pytest.mark.parametrize("items", [[], point(place_type="Street"), point(place_type="Locality")])
def test_location_rejects_vague_matches(items):
    assert geocode.location(FakePlaces(items), "1 X", "Y") is None


# --- geocode_all ---------------------------------------------------------------------------------

ADDRESSES = {"RR-1": ("201 E MAIN ST", "Round Rock"), "GE-2": ("4401 N IH 35", "Georgetown")}


def test_census_then_location_fallback():
    cache = {}
    result, stats = geocode.geocode_all(
        ADDRESSES, cache, today=TODAY,
        post=FakeCensus({"201 E MAIN ST": lambda n: census_line(n)}), location_client=FakePlaces(point()),
        log=lambda _: None,
    )
    assert result["RR-1"]["by"] == "census" and result["RR-1"]["zip5"] == "78664"
    assert result["GE-2"] == {"lat": 30.62, "lon": -97.67, "zip5": "78626", "by": "location"}
    assert stats == {"addresses": 2, "looked_up": 2, "census": 1, "location": 1, "unmatched": 0, "errors": 0}
    assert len(cache) == 2


def test_cached_addresses_are_not_looked_up_again():
    cache = {}
    post = FakeCensus({"201 E MAIN ST": lambda n: census_line(n)})
    geocode.geocode_all(ADDRESSES, cache, today=TODAY, post=post, log=lambda _: None)
    result, stats = geocode.geocode_all(ADDRESSES, cache, today=TODAY, post=post, log=lambda _: None)

    assert stats["looked_up"] == 0 and len(post.requests) == 1
    assert set(result) == {"RR-1"}  # GE-2 was a cached miss (no location client)


def test_misses_are_retried_after_a_while():
    cache = {}
    post = FakeCensus({})
    geocode.geocode_all(ADDRESSES, cache, today=TODAY, post=post, log=lambda _: None)
    later = date.fromordinal(TODAY.toordinal() + geocode.RETRY_MISSES_DAYS)
    _, stats = geocode.geocode_all(ADDRESSES, cache, today=later, post=post, log=lambda _: None)
    assert stats["looked_up"] == 2


def test_results_outside_the_county_are_discarded():
    far = lambda n: census_line(n, lat=29.42, lon=-98.49)  # San Antonio
    result, stats = geocode.geocode_all(
        ADDRESSES, {}, today=TODAY, post=FakeCensus({"201 E MAIN ST": far}),
        location_client=FakePlaces(point(lat=32.7, lon=-96.8)), log=lambda _: None,
    )
    assert result == {} and stats["unmatched"] == 2


def test_location_errors_are_not_cached():
    cache = {}
    _, stats = geocode.geocode_all(
        {"GE-2": ADDRESSES["GE-2"]}, cache, today=TODAY, post=FakeCensus({}),
        location_client=FakePlaces(error=RuntimeError("throttled")), log=lambda _: None,
    )
    assert stats["errors"] == 1 and cache == {}


def test_businesses_sharing_an_address_share_one_lookup():
    match = lambda n: census_line(n)
    post = FakeCensus({"201 E MAIN ST": match, "201  e main st": match})
    result, stats = geocode.geocode_all(
        {"A": ("201 E MAIN ST", "Round Rock"), "B": ("201  e main st", "ROUND ROCK")},
        {}, today=TODAY, post=post, log=lambda _: None,
    )
    assert stats["addresses"] == 1 and len(post.requests[0]) == 1
    assert set(result) == {"A", "B"}
