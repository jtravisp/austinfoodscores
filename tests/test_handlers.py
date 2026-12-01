import pytest

boto3 = pytest.importorskip("boto3")  # dev dependency; the handlers import it at module load


@pytest.fixture(autouse=True)
def aws_region(monkeypatch):
    # Module-level boto3 clients need a region even though no call is made.
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


def test_s3_objects_decodes_keys():
    from afs.handlers.load import s3_objects

    event = {"Records": [
        {"s3": {"bucket": {"name": "b"}, "object": {"key": "raw/2026-10-09/ecmv-9xxi-011813Z.json.gz"}}},
        {"s3": {"bucket": {"name": "b"}, "object": {"key": "raw/odd+name%3D1.json.gz"}}},
    ]}
    assert s3_objects(event) == [
        ("b", "raw/2026-10-09/ecmv-9xxi-011813Z.json.gz"),
        ("b", "raw/odd name=1.json.gz"),
    ]


def test_s3_objects_empty_event():
    from afs.handlers.load import s3_objects

    assert s3_objects({}) == []


def test_s3_objects_direct_invocation():
    """The state machine passes the fetch step's output straight through."""
    from afs.handlers.load import s3_objects

    event = {"bucket": "b", "key": "raw/2026-12-02/ecmv-9xxi-130102Z.json.gz", "row_count": 3, "watermark": "x"}
    assert s3_objects(event) == [("b", "raw/2026-12-02/ecmv-9xxi-130102Z.json.gz")]


class FakeS3:
    def __init__(self):
        self.puts = []

    def put_object(self, **kwargs):
        self.puts.append(kwargs)


def test_publish_upload_all_puts_every_file_with_headers():
    from afs import publish
    from afs.handlers.publish import upload_all

    files = [publish.File(f"api/establishments/{i}", "application/json", b"{}") for i in range(100)]
    files.append(publish.File("api/establishments", "text/plain", b'{"type":"FeatureCollection"}'))
    s3 = FakeS3()

    result = upload_all(s3, "data-bucket", files)

    assert result == {"files": 101, "bytes": 100 * 2 + 28}
    assert {p["Key"] for p in s3.puts} == {f.key for f in files}
    geo = next(p for p in s3.puts if p["Key"] == "api/establishments")
    assert geo["Bucket"] == "data-bucket"
    assert geo["ContentType"] == "text/plain"  # passed through as given
    assert geo["CacheControl"] == publish.CACHE_CONTROL
