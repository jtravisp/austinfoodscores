"""Lambda (outside the VPC): download WCCHD's ZIP, geocode it, and store a snapshot in S3.

Env: RAW_BUCKET. The geocode cache is s3://RAW_BUCKET/geocode/wcchd.json.
Returns {bucket, key, ...}; the ingest state machine passes it to the load Lambda.

Geocoding needs the internet (the Census geocoder) and Amazon Location, so it
happens here rather than in the load Lambda, which runs in the VPC.
"""

import json
import os

import boto3

from afs import pipeline

CACHE_KEY = "geocode/wcchd.json"

s3 = boto3.client("s3")
places = boto3.client("geo-places")


def read_cache(bucket: str) -> dict:
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=CACHE_KEY)["Body"].read())
    except s3.exceptions.NoSuchKey:
        return {}


def handler(event: dict, context) -> dict:
    bucket = os.environ["RAW_BUCKET"]
    cache = read_cache(bucket)
    key, data, envelope = pipeline.fetch_wcchd_snapshot(cache, location_client=places)
    s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/gzip")
    s3.put_object(
        Bucket=bucket, Key=CACHE_KEY, ContentType="application/json",
        Body=json.dumps(cache, sort_keys=True, separators=(",", ":")).encode(),
    )
    result = {
        "bucket": bucket, "key": key, "row_count": envelope["row_count"],
        "watermark": envelope["watermark"], "geocode": envelope["geocode_stats"],
    }
    print(result)
    return result
