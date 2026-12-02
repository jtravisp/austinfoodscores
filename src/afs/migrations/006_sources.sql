-- Phase 7: a second source, Williamson County & Cities Health District (WCCHD).
--
-- IDs become text. Austin's stay as they were ('12186587', so shared links keep
-- working); WCCHD's are 'wc-' + its permit-style business id
-- ('wc-2025-1124-FFE'). The prefix makes ids unique across sources, so
-- facility_id stays the single key; `source` says which agency inspected it.
--
-- WCCHD publishes no inspection id, so its inspection ids are built by the
-- transform: 'wc-<business>-<YYYYMMDD>-<R|F>-<n>' (see afs/wcchd.py).
--
-- inspections.result is WCCHD's Pass/Fail/IHH ('ihh' = closed for an imminent
-- health hazard, which isn't implied by the score). NULL for Austin, which
-- doesn't publish one.

DROP VIEW establishment_metrics;

ALTER TABLE inspections DROP CONSTRAINT inspections_facility_id_fkey;
ALTER TABLE establishments ALTER COLUMN facility_id TYPE text USING facility_id::text;
ALTER TABLE inspections
    ALTER COLUMN facility_id TYPE text USING facility_id::text,
    ALTER COLUMN id TYPE text USING id::text;
ALTER TABLE inspections
    ADD CONSTRAINT inspections_facility_id_fkey FOREIGN KEY (facility_id) REFERENCES establishments (facility_id);

ALTER TABLE establishments
    ADD COLUMN source text NOT NULL DEFAULT 'austin' CHECK (source IN ('austin', 'wcchd'));
ALTER TABLE establishments ALTER COLUMN source DROP DEFAULT;

ALTER TABLE inspections
    ADD COLUMN result text CHECK (result IN ('pass', 'fail', 'ihh'));

-- Same-day tiebreak: Austin's inspection ids are numbers stored as text, so
-- order by length first to keep numeric order ('9' < '10').
CREATE VIEW establishment_metrics AS
WITH scored AS (
    SELECT
        facility_id,
        inspected_on,
        score,
        band,
        row_number() OVER (PARTITION BY facility_id ORDER BY inspected_on DESC, length(id) DESC, id DESC) AS rn
    FROM inspections
    WHERE score IS NOT NULL
),
per_facility AS (
    SELECT
        facility_id,
        max(score)        FILTER (WHERE rn = 1) AS latest_score,
        max(band)         FILTER (WHERE rn = 1) AS latest_band,
        max(inspected_on) FILTER (WHERE rn = 1) AS latest_scored_on,
        max(score)        FILTER (WHERE rn = 2) AS previous_score,
        regr_slope(score, -rn) FILTER (WHERE rn <= 3) AS trend_slope,
        count(*)          FILTER (WHERE rn <= 3) AS trend_points,
        count(*)          FILTER (WHERE score < 80) AS inspections_under_80,
        count(*)                                    AS scored_inspections
    FROM scored
    GROUP BY facility_id
),
last_visit AS (
    SELECT facility_id, max(inspected_on) AS last_inspected_on
    FROM inspections
    GROUP BY facility_id
)
SELECT
    e.facility_id,
    e.source,
    e.name,
    e.address,
    e.zip5,
    e.lat,
    e.lon,
    m.latest_score,
    m.latest_band,
    m.latest_scored_on,
    m.previous_score,
    m.latest_score - m.previous_score AS score_delta,
    trend_label(m.trend_slope, m.trend_points) AS trend,
    round(m.trend_slope::numeric, 2) AS trend_slope,
    coalesce(m.inspections_under_80, 0) AS inspections_under_80,
    coalesce(m.scored_inspections, 0) AS scored_inspections,
    v.last_inspected_on,
    austin_today() - v.last_inspected_on AS days_since_last
FROM establishments e
LEFT JOIN per_facility m USING (facility_id)
LEFT JOIN last_visit v USING (facility_id);
