# Austin Food Scores

A map of Travis County and Williamson County food establishment health inspections, showing each establishment's latest score **and how it has trended over time**.

The City of Austin's [inspection dataset](https://data.austintexas.gov/Health-and-Community-Services/Food-Establishment-Inspection-Scores/ecmv-9xxi) and [map](https://data.austintexas.gov/Health-and-Community-Services/Food-Establishment-Inspection-Score-Map/xqww-eh98) only keep a rolling 3 years. This project ingests the data weekly and keeps the history, so trends and decliners outlive the source window. Williamson County (Round Rock, Georgetown, Cedar Park, Leander, Hutto, Taylor) comes from the [Williamson County & Cities Health District](https://www.wcchd.org/healthy_spaces/inspection_scores.php)'s published scores, geocoded on ingest.

Live: **https://austinfood.travispollard.com**

> Status: in progress. Building in phases; see [docs/PRD.md](docs/PRD.md).

## Architecture

```
EventBridge (weekly) → Step Functions:
    start RDS → migrate → fetch Lambda → S3 raw/ → load Lambda (VPC) → RDS Postgres
              → fetch_wcchd Lambda (ZIP + Census/Amazon Location geocoding) → S3 raw/ → load Lambda
              → publish Lambda (VPC) → S3 data/ (static JSON) → invalidate CloudFront → stop RDS

austinfood.travispollard.com → CloudFront ─┬─ /*     → S3 site bucket (Leaflet map, OAC)
                                           └─ /api/* → S3 data bucket (published JSON, OAC)
```

The data changes weekly, so every API response is rendered to a file once per week and the database is stopped the rest of the time (about 15 minutes of runtime a week). Prod costs about $4/month instead of about $15.50 with an always-on database.

- **AWS**: Lambda (Python 3.12, arm64), Step Functions, S3, Amazon Location Service, RDS Postgres with IAM auth, CloudFront with OAC, Route 53 (zone delegated cross-account from travispollard.com), ACM, EventBridge Scheduler, SSM Parameter Store, CloudWatch/SNS. No NAT gateway; the in-VPC Lambdas reach S3 through a gateway endpoint.
- **Terraform**: reusable modules plus separate `dev` and `prod` root modules, deployed to separate AWS accounts.
- **CI/CD**: GitHub Actions with AWS OIDC. Tests and dev/prod plans on every PR; merging to `main` plans prod, waits for approval, then applies exactly that plan. Dev is a disposable sandbox started and stopped from a manual workflow.

## Run locally

Requires Docker and [uv](https://docs.astral.sh/uv/).

```
cp .env.example .env            # then add your Socrata app token
docker compose up -d --wait     # Postgres 17 on localhost:5432
uv sync
uv run afs migrate              # apply schema migrations
uv run afs fetch                # full snapshot -> data/raw/YYYY-MM-DD/*.json.gz
uv run afs fetch-wcchd          # Williamson County, geocoded with the Census geocoder
uv run afs load data/raw/<date>/<file>.json.gz
uv run afs serve                # map + a live API at http://localhost:8001
uv run afs publish              # render the static API from the local DB (sizes only)
uv run pytest                   # unit + integration tests
node --test frontend/*.test.mjs  # frontend unit tests (search, dates, decliners)
```

Then explore: `docker compose exec db psql -U afs -d afs -c "SELECT * FROM establishment_metrics LIMIT 5"`.

## Docs

- [Product requirements](docs/PRD.md)
- [Project decisions and conventions](CLAUDE.md)

## Data

Sources: City of Austin Open Data, *Food Establishment Inspection Scores* (public domain), and Williamson County & Cities Health District, *Inspection Scores* (public file, no terms stated).
