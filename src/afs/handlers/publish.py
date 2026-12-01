"""Lambda (in the VPC): render the read API to static files in the data bucket.

Run by the ingest state machine after the load. Connects as afs_reader via
IAM auth (env: DB_HOST, DB_PORT, DB_NAME, DB_USER) and writes to
DATA_BUCKET through the S3 gateway endpoint. CloudFront serves /api/* from
that bucket; the state machine invalidates /api/* afterwards.

Rewrites every file each time (~6.5k small PUTs, about 3 cents a month)
rather than diffing: simpler, and a fix to the response shape reaches every file.
"""

import os
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config

from afs import db, publish

WORKERS = 32

# One pooled connection per worker thread (the default pool is 10).
s3 = boto3.client("s3", config=Config(max_pool_connections=WORKERS))


def upload_all(client, bucket: str, files) -> dict:
    """PUT every file in parallel. Returns counts for the execution history."""
    def put(f: publish.File) -> int:
        client.put_object(
            Bucket=bucket, Key=f.key, Body=f.body,
            ContentType=f.content_type, CacheControl=publish.CACHE_CONTROL,
        )
        return len(f.body)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        sizes = list(pool.map(put, files))
    return {"files": len(sizes), "bytes": sum(sizes)}


def handler(event: dict, context) -> dict:
    with db.connect() as conn:
        # Render everything first (one consistent read), then upload.
        files = list(publish.build(conn))
    result = upload_all(s3, os.environ["DATA_BUCKET"], files)
    print(result)
    return result
