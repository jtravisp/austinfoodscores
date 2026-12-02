# Product Requirements: Austin Food Scores

Status: approved plan, pre-build (2026-10-08). Architecture and conventions live in [`CLAUDE.md`](../CLAUDE.md); this document covers *what* and *why*.

## Problem

Austin Public Health publishes food establishment inspection scores (Socrata dataset `ecmv-9xxi`), and the city hosts a map of the current data (`xqww-eh98`). Both only cover a rolling ~3 years, and neither answers "is this place getting better or worse?" Once an inspection ages out of the window, it's gone.

## Goals

1. Show every inspected establishment in Travis County and Williamson County on a map, colored by its latest score (Williamson since Phase 7).
2. Show each establishment's inspection history and trend, including inspections older than the source's 3-year window.
3. Surface establishments whose scores are declining.
4. Serve as a portfolio piece demonstrating AWS, Terraform, Python, and CI/CD practice. Cost and operational simplicity matter as much as features.

## Non-goals

- Real-time data. The publisher updates bi-weekly; weekly ingest is enough.
- Violation details (not in either source dataset).
- Categorizing establishments (restaurant vs. school vs. hospital). The source has no category field.
- User accounts, reviews, or any write path from the frontend.
- HA/multi-AZ (a possible later addition).
- A custom domain for dev (dev uses AWS default domains; see Hosting).

## Users

- **Diners**: "Is this place clean, and has it been consistently?"
- **Assessment reviewers / hiring managers**: will read the repo, the Terraform, and the CI pipeline, and click the live map.

## Functional requirements

### Map (frontend)
- Clustered markers for all establishments with coordinates, colored by latest score band (Green 90+, Yellow 70–89, Red <70, gray for no score). Clusters are donuts showing the band mix.
- Filters: score band, zip code, and a name/address **search** that respects the other filters; results list the score and full address so same-name locations are distinguishable. All establishments load once and are filtered in the browser.
- Clicking a marker opens a detail panel: name, address, latest score, inspection history (date, score, process), and a small trend chart.
- A "Decliners" view listing establishments with the largest recent score drops.
- Attribution for OSM tiles and the City of Austin data source.

### API

Static JSON files, regenerated after every weekly load (since Phase 6, 2026-12). There are no query parameters: the frontend loads what it needs and filters in the browser.

| Path | Returns |
|---|---|
| `GET /api/establishments` | GeoJSON FeatureCollection; one Point feature per establishment with coordinates. Properties: `facility_id, name, address, zip5, latest_score, latest_band, trend, score_delta`. |
| `GET /api/establishments/{facility_id}` | All metrics, `source` (`austin` or `wcchd`), plus `history` (`id, inspected_on, score, band, process, result`, newest first; `result` is WCCHD's `pass`/`fail`/`ihh`, null for Austin). IDs are text: Austin's numbers (`12186587`), WCCHD's `wc-` + permit id (`wc-2025-1124-FFE`). 404 if unknown. |
| `GET /api/stats/decliners` | `{min_drop, window_days, decliners: [...]}`: every decliner as of the publish, worst drop first. The browser drops any that have since aged out of the window, filters by ZIP, and shows the top 50. |

Anything relative to today (days since the last inspection) is computed in the browser, because a file can be up to a week old. Responses are compressed by CloudFront; browsers cache them for 5 minutes, CloudFront for a day (each publish invalidates `/api/*`).

Superseded (Phase 3–5): a live API Gateway + Lambda with `bbox`/`band`/`zip`/`limit` query parameters. Its only client was this frontend, which already loaded everything once and filtered locally.

### Ingest
- Weekly scheduled run in prod (a Step Functions state machine: wake the database, migrate, fetch, load, publish the static API, stop the database); manual run in dev (90-day slice).
- Raw API responses are archived to S3 unchanged, so any load can be replayed.
- Loads are idempotent: reprocessing the same raw file changes nothing.
- Each run is recorded in `ingest_runs` (watermark, row count, status).
- History accumulates: rows that fall out of the source window are never deleted.

### Data cleaning
- Decode HTML entities in names (`&#39;` → `'`).
- Normalize ZIP+4 to a 5-digit zip.
- Collapse repeated whitespace in addresses.
- Keep jurisdiction-prefixed names (`PF -`, `LW -`, `BC -`, `VV -`) as-is.

### Hosting

- Prod: **https://austinfood.travispollard.com**. The site and API share one origin: CloudFront serves the static map from one S3 bucket and `/api/*` from another (the published JSON). There's no CORS, and API responses are cached at the edge.
- Dev: the same layout on the distribution's default `*.cloudfront.net` domain. Dev is rebuilt each session, so its URL changes.
- The domain is a zone delegated from `travispollard.com`, following the pattern used by ncoer.travispollard.com.

## Decisions from data profiling (2026-10-08)

- The source republishes every row each time, so ingest pulls a full snapshot. The load skips a run when the snapshot's watermark (`dataUpdatedAt`) and query match a previous successful run.
- Inspections with no score (48 rows) **or a score of 0** (7 rows, placeholders such as 100 > 0 > 0) are kept as visits with a NULL score and excluded from metrics.
- Follow-up inspections (103 rows, 0.5%) count toward trends.
- Score band is derived from the score, not taken from the source text.
- Facilities without coordinates (202) are stored but not shown on the map.
- Metrics are computed in a SQL view.
- Bad rows are skipped and recorded; a load fails if more than 1% of rows are rejected.

## Metric definitions (finalized 2026-10-08 against real data)

Computed per establishment over its **scored** inspections, newest first (same-day ties broken by inspection id). "Today" is the date in Austin (America/Chicago).

| Metric | Definition |
|---|---|
| Latest score / band | Score and band of the most recent scored inspection |
| Score delta | Latest score − previous scored inspection (null with fewer than 2) |
| Trend | Least-squares slope over the last 3 scored inspections, in points per inspection: > +3 `improving`, < −3 `declining`, otherwise `stable`. Null ("not enough history") with fewer than 3. |
| Inspections under 80 | Count of all scored inspections below 80 |
| Days since last | Austin today − most recent inspection date (scored or not) |
| Decliner | Score delta ≤ −10 and latest scored inspection within the last 180 days, ranked by delta |

Snapshot as of 2026-10-08: trend is stable for 2,987 establishments, declining for 478, improving for 430, and null for 2,590 (fewer than 3 inspections). There are 114 decliners, almost all of which dropped out of the green band. The median time between inspections is about 200 days.

## Non-functional requirements

| Area | Requirement |
|---|---|
| Cost | Prod ≤ ~$25/mo budget; target ~$4/mo since Phase 6 (the database runs only during the weekly ingest). Dev ≤ ~$10/mo. AWS Budgets alert at 80%/100%. No NAT gateway, no interface endpoints unless justified. |
| Security | RDS private, IAM database auth, app token in SSM SecureString, no long-lived AWS keys (SSO locally, OIDC in CI), S3 behind CloudFront OAC. |
| Isolation | Separate AWS account per environment. |
| Reliability | Prod RDS has deletion protection and a final snapshot. The database is rebuilt, if ever needed, by replaying the versioned raw S3 archive (RDS automated backups rarely run on a mostly-stopped instance). A failed ingest still stops the database and alarms to SNS email; the site keeps serving the last published data. |
| Freshness | New source data appears on the map within 7 days of publication. |
| Testability | Cleaning, transform, and metric logic are pure functions with pytest coverage. |
| Reproducibility | All AWS resources are Terraform-managed (except the Organization, accounts, and Identity Center). |

## Phase 7 plan: Williamson County (planned 2026-12-01)

Add Round Rock, Georgetown, Cedar Park, Leander, Hutto, Taylor and unincorporated Williamson County. Research: [Williamson County Food Inspection Data Sources](https://claude.ai/artifact/XYkdNgB4UX4WkqVG518Pop).

**Source.** Williamson County & Cities Health District (WCCHD) inspects all six cities. It publishes a public ZIP (no key) at `https://storage.googleapis.com/ehyelp/WCCHD%20Food%20Inspections.zip`. The link on its Inspection Scores page (`…zip1`) is broken. Pflugerville, including its Williamson side, stays in the Austin feed (APH inspects it by interlocal agreement). The other routes (the Quickbase portal, records requests, the DSHS food-truck database) are not usable for weekly ingest.

**Profile of the 2026-11-23 file:**
- `businesses.csv` (id, name, address, city, state; no ZIP, no coordinates) and `inspections.csv` (business_id, date `YYYYMMDD`, score, result `Pass`/`Fail`/`IHH`, type `Routine`/`Followup`), UTF-8 with BOM, CRLF.
- 12,592 businesses, of which 2,223 have inspections. The rest are mostly temporary-event, market and mobile permits that were never inspected.
- 6,781 inspections, 2021-12-14 to 2026-11-20. 69 reference unknown businesses.
- **Only currently permitted businesses are listed.** Just 10 have a latest inspection before 2024. Our accumulated history keeps closed places.
- **Business IDs are stable.** Only 2 places changed ID, both on a re-permit.
- **No inspection ID.** 34 business+date pairs have more than one inspection, sometimes with different scores.
- **Scores are 100-point (100 − demerits); fail is below 70.** Pass/Fail agree with the score exactly. 11 scores are ≤ 0 (down to −532): junk. IHH (imminent health hazard closure) is independent of score (42 of 62 scored ≥ 70).
- **Geocoding:** the Census batch geocoder (free, ~13 s for the file) matched 81% (1,796), and supplies the ZIP. 19% (~430) are no-match or tie, mostly highway addresses (IH 35, SH 29, US 183, RM 1431); cleaning them up recovered only 3.
- **Overlap with the Austin feed is negligible.** 45 Austin establishments have Williamson addresses (Lakeline Mall; Round Rock-addressed Pflugerville sites). WCCHD's entries at those addresses are market or mobile permits with no inspections.

**Decisions (owner, 2026-12-01):**
- **IDs:** Austin IDs stay as they are, so shared links don't break. WCCHD establishments are `wc-<permit id>` (e.g. `wc-2025-1124-FFE`). The database key becomes (source, source_id).
- **Geocoding:** the Census geocoder first, then Amazon Location Service for misses. Results are cached, so only new addresses are geocoded each week.
- **Presentation:** one map with the same filters. Each detail view names the inspecting agency, and the site describes itself as covering the Austin area.

**Build outline:**
1. **Fetch.** A `fetch_wcchd` Lambda, outside the VPC because the load Lambda can't reach the internet, added to the ingest state machine.
   - It skips the run when the ZIP's ETag is unchanged.
   - It geocodes only addresses missing from an S3 geocode cache.
   - It writes a raw snapshot (the ZIP's rows plus coordinates) under `raw/wcchd/`.
2. **Migration.**
   - Add `source` and `source_id` to establishments, and a `result` column to inspections (IHH).
   - Inspection key for WCCHD: a hash of (business_id, date, type, score, result) plus an occurrence counter for exact repeats.
   - Treat scores ≤ 0 as NULL, as with Austin's zeros. Skip orphan inspections and count them as rejects.
3. **Load and metrics.** The same idempotent upserts and the same `establishment_metrics` view. Routine and Followup count the same way for both sources.
4. **Publish and frontend.**
   - The `wc-` IDs need the API path regex and S3 keys widened.
   - Show the agency on the detail view and an IHH closure badge.
   - The ZIP filter uses the geocoder's ZIP.
5. **Docs and tests.** Fixtures from a slice of the real file. Update this PRD (goal 1 becomes Travis + Williamson) and CLAUDE.md.

**Owner action:** email WCCHD (eh@wilco.org, from the feed's `feed_info.xlsx`). Report the broken `.zip1` link, ask how often the file refreshes, and ask whether reusing it with attribution is fine.

## Milestones

| Phase | Deliverable | Done when |
|---|---|---|
| 1 | Local ETL | Full dataset loads into docker Postgres; reload is a no-op; tests pass |
| 2 | Dev infra + ingest | Manual fetch in dev lands raw JSON in S3 and rows in RDS |
| 3 | API | All three endpoints return correct data from dev |
| 4 | Frontend | Map served from CloudFront (S3 + `/api/*` on one distribution) in dev; DNS delegation for austinfood.travispollard.com in place |
| 5 | Prod + CI | Prod live at https://austinfood.travispollard.com (✅ 2026-10-09); PR shows plans; an approved merge applies the reviewed prod plan; dev on demand; weekly ingest running |
| 6 | Cost | `/api/*` served as static files from S3; RDS stopped except during the weekly ingest; API Gateway removed; afs-prod ≈ $4/mo, verified on the AWS bill |
| 7 | Williamson County | WCCHD establishments on the prod map with history, agency labeled, ≥ 95% geocoded; weekly ingest covers both sources |

## Open questions

- Phase 7: how often WCCHD refreshes its ZIP, and whether its terms allow reuse (owner to ask WCCHD).
- Phase 7: Amazon Location's per-request price for `IntendedUse=Storage` wasn't confirmed from AWS's pages; at ~400 one-time lookups plus a handful a week it's small either way. Check the first month's bill. (Resolved: `Storage` permits keeping results indefinitely; `SingleUse` results may not be cached.)
- (Resolved: database setup uses an RDS-managed master secret that the invoker passes to an in-VPC migrate Lambda. See CLAUDE.md, "Database access in AWS".)
