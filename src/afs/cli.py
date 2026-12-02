"""Local command-line entry point: `uv run afs <command>`."""

import argparse
import os
from datetime import date, timedelta
from pathlib import Path

from afs import db, pipeline, snapshot


def cmd_migrate(args: argparse.Namespace) -> None:
    with db.connect() as conn:
        applied = db.migrate(conn)
    print(f"applied: {', '.join(applied)}" if applied else "schema up to date")


def cmd_fetch(args: argparse.Namespace) -> None:
    token = os.environ.get("SOCRATA_APP_TOKEN")
    if not token:
        raise SystemExit("SOCRATA_APP_TOKEN is not set (see .env.example)")
    since = date.today() - timedelta(days=args.since_days) if args.since_days else None

    key, data, envelope = pipeline.fetch_snapshot(token, since)

    path = Path(args.out) / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print(f"wrote {path}: {envelope['row_count']} rows, {len(data) / 1e6:.1f} MB, watermark {envelope['watermark']}")


def cmd_fetch_wcchd(args: argparse.Namespace) -> None:
    """WCCHD's ZIP -> data/raw/.../wcchd-*.json.gz, geocoded; cache in data/geocode/wcchd.json."""
    import json

    out = Path(args.out)
    cache_path = out / "geocode" / "wcchd.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    location_client = None
    if args.location_profile:
        import boto3

        location_client = boto3.Session(profile_name=args.location_profile, region_name="us-east-1").client("geo-places")

    key, data, envelope = pipeline.fetch_wcchd_snapshot(cache, location_client=location_client)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(json.dumps(cache, sort_keys=True, indent=1).encode())
    path = out / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    mapped = len(envelope["geocodes"])
    print(
        f"wrote {path}: {envelope['row_count']} inspections, {len(envelope['businesses'])} businesses "
        f"({mapped} geocoded), watermark {envelope['watermark']}"
    )


def cmd_load(args: argparse.Namespace) -> None:
    path = Path(args.path)
    envelope = snapshot.decode(path.read_bytes())
    with db.connect() as conn:
        result = pipeline.load_snapshot(conn, envelope, source_uri=path.as_posix(), force=args.force)
    print(
        f"run {result.run_id} {result.status}: "
        f"{result.rows_upserted} inspections new or changed, {result.rows_rejected} rejected"
    )


def _profile(args: argparse.Namespace) -> str | None:
    """afs-<env> by default; --profile "" selects ambient credentials (CI's OIDC session)."""
    if args.profile is None:
        return f"afs-{args.env}"
    return args.profile or None


def cmd_remote_migrate(args: argparse.Namespace) -> None:
    """Invoke the migrate Lambda in AWS, optionally with the master password for role bootstrap.

    The database sleeps between ingests, so this wakes it if needed and stops it
    again afterwards. (The weekly ingest also runs pending migrations first.)
    """
    import json

    import boto3

    from afs import remote

    session = boto3.Session(profile_name=_profile(args))
    rds = session.client("rds")
    identifier = remote.db_identifier(args.env)
    payload = {}
    if args.bootstrap:
        # RDS keeps the master password in Secrets Manager; read it here (outside the
        # VPC) and hand it to the in-VPC function in the invocation payload.
        instance = rds.describe_db_instances(DBInstanceIdentifier=identifier)["DBInstances"][0]
        secret = session.client("secretsmanager").get_secret_value(SecretId=instance["MasterUserSecret"]["SecretArn"])
        payload["master_password"] = json.loads(secret["SecretString"])["password"]

    with remote.db_awake(rds, identifier):
        response = session.client("lambda").invoke(
            FunctionName=f"afs-{args.env}-migrate",
            Payload=json.dumps(payload).encode(),
        )
        body = json.loads(response["Payload"].read())
    if "FunctionError" in response:
        raise SystemExit(f"migrate failed: {body.get('errorType')}: {body.get('errorMessage')}")
    print(body)


def _state_machine_arn(session, env: str) -> str:
    account = session.client("sts").get_caller_identity()["Account"]
    return f"arn:aws:states:{session.region_name or 'us-east-1'}:{account}:stateMachine:afs-{env}-ingest"


def cmd_remote_ingest(args: argparse.Namespace) -> None:
    """Run the ingest state machine: wake DB, migrate, fetch + load both sources, publish, invalidate, stop DB."""
    import boto3

    from afs import remote

    session = boto3.Session(profile_name=_profile(args))
    try:
        execution = remote.run_execution(
            session.client("stepfunctions"), _state_machine_arn(session, args.env), wait=not args.no_wait
        )
    except RuntimeError as exc:
        raise SystemExit(f"ingest failed: {exc} (see the execution in the Step Functions console)")
    print(execution.get("output") or execution["status"])


def cmd_remote_db(args: argparse.Namespace) -> None:
    """Check, start, or stop the environment's database by hand."""
    import boto3

    from afs import remote

    rds = boto3.Session(profile_name=_profile(args)).client("rds")
    identifier = remote.db_identifier(args.env)
    if args.action == "start":
        remote.ensure_available(rds, identifier)
        print(f"{identifier}: available. Stop it when you're done (the daily sleep schedule will otherwise).")
    elif args.action == "stop":
        remote.stop(rds, identifier)
    else:
        print(f"{identifier}: {remote.db_status(rds, identifier)}")


def cmd_publish(args: argparse.Namespace) -> None:
    """Render the static API from the local database and report what would be uploaded."""
    from afs import publish

    with db.connect() as conn:
        files = list(publish.build(conn))
    total = sum(len(f.body) for f in files)
    largest = max(files, key=lambda f: len(f.body))
    print(f"{len(files)} files, {total / 1e6:.1f} MB; largest {largest.key} at {len(largest.body) / 1e6:.2f} MB")


def cmd_serve(args: argparse.Namespace) -> None:
    """Serve the site locally the way CloudFront does: frontend/ at /, the read API at /api/*.

    /api/* is answered live from DATABASE_URL here; in AWS the same responses are
    static files written by the publish step.

    One origin, so no CORS, and the same Content-Security-Policy header as
    CloudFront (read from the file Terraform uses), so CSP problems show up here first.
    """
    import mimetypes
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import unquote, urlsplit

    from afs import api

    # On Windows, mimetypes consults the registry, which can map .js to text/plain;
    # browsers refuse to run module scripts served with the wrong type.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")

    root = Path(__file__).resolve().parents[2]
    site = (root / "frontend").resolve()
    csp = (root / "infra" / "modules" / "frontend" / "csp.txt").read_text(encoding="utf-8").strip()
    conn = db.connect()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path.startswith("/api/"):
                self.api(url)
            else:
                self.static(unquote(url.path))

        def api(self, url):
            # Same paths CloudFront serves from the published files; query strings are ignored there too.
            status, content_type, body = api.route(conn, url.path)
            self.reply(status, content_type, api.to_json(body).encode())

        def static(self, path):
            target = (site / path.lstrip("/")).resolve()
            if target.is_dir():
                target = target / "index.html"
            # Refuse anything that resolves outside frontend/ (e.g. /../.env).
            if not target.is_relative_to(site) or not target.is_file():
                self.reply(404, "text/plain", b"not found")
                return
            content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self.reply(200, content_type, target.read_bytes())

        def reply(self, status, content_type, payload):
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-security-policy", csp)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    print(f"serving http://localhost:{args.port} (site + /api; Ctrl+C to stop)")
    HTTPServer(("localhost", args.port), Handler).serve_forever()


def main() -> None:
    try:
        from dotenv import load_dotenv  # dev-only dependency; absent in Lambda
        load_dotenv()
    except ImportError:
        pass

    parser = argparse.ArgumentParser(prog="afs")
    sub = parser.add_subparsers(required=True)
    sub.add_parser("migrate", help="apply pending schema migrations").set_defaults(func=cmd_migrate)

    fetch = sub.add_parser("fetch", help="pull a snapshot from Socrata into data/raw/")
    fetch.add_argument("--since-days", type=int, help="only inspections from the last N days (dev uses 90)")
    fetch.add_argument("--out", default="data", help="output root (default: data)")
    fetch.set_defaults(func=cmd_fetch)

    fwc = sub.add_parser("fetch-wcchd", help="pull Williamson County (WCCHD) scores into data/raw/, geocoded")
    fwc.add_argument("--out", default="data", help="output root (default: data)")
    fwc.add_argument(
        "--location-profile",
        help="AWS profile for the Amazon Location fallback (e.g. afs-dev); without it, Census misses stay unmapped",
    )
    fwc.set_defaults(func=cmd_fetch_wcchd)

    load = sub.add_parser("load", help="load a snapshot file into the database")
    load.add_argument("path", help="a data/raw/.../*.json.gz snapshot")
    load.add_argument("--force", action="store_true", help="load even if this watermark+query already succeeded")
    load.set_defaults(func=cmd_load)

    remote = sub.add_parser("remote-migrate", help="run migrations in AWS via the migrate Lambda")
    remote.add_argument("--env", required=True, choices=["dev", "prod"])
    remote.add_argument("--bootstrap", action="store_true", help="also create DB roles (first run per environment)")
    remote.add_argument("--profile", help='AWS profile (default: afs-<env>; "" = ambient credentials, e.g. CI)')
    remote.set_defaults(func=cmd_remote_migrate)

    ringest = sub.add_parser("remote-ingest", help="run the ingest state machine in AWS and wait for it")
    ringest.add_argument("--env", required=True, choices=["dev", "prod"])
    ringest.add_argument("--profile", help='AWS profile (default: afs-<env>; "" = ambient credentials, e.g. CI)')
    ringest.add_argument("--no-wait", action="store_true", help="start the execution and return")
    ringest.set_defaults(func=cmd_remote_ingest)

    rdb = sub.add_parser("remote-db", help="status, start, or stop the database in AWS")
    rdb.add_argument("action", choices=["status", "start", "stop"])
    rdb.add_argument("--env", required=True, choices=["dev", "prod"])
    rdb.add_argument("--profile", help='AWS profile (default: afs-<env>; "" = ambient credentials, e.g. CI)')
    rdb.set_defaults(func=cmd_remote_db)

    pub = sub.add_parser("publish", help="render the static API from the local database (report only)")
    pub.set_defaults(func=cmd_publish)

    serve = sub.add_parser("serve", help="serve frontend/ and a live /api against DATABASE_URL")
    serve.add_argument("--port", type=int, default=8001)
    serve.set_defaults(func=cmd_serve)

    args = parser.parse_args()
    args.func(args)
