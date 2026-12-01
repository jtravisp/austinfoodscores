// Run: node --test frontend/*.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { daysSince, parseDate, recentDecliners } from "./data.js";

const NOW = new Date(2026, 11, 2, 15, 30); // 2026-12-02, mid-afternoon local time

test("parseDate builds a local date, not UTC midnight", () => {
  const d = parseDate("2026-05-05");
  assert.deepEqual([d.getFullYear(), d.getMonth(), d.getDate(), d.getHours()], [2026, 4, 5, 0]);
});

test("daysSince counts calendar days, ignoring the time of day", () => {
  assert.equal(daysSince("2026-12-02", NOW), 0);
  assert.equal(daysSince("2026-12-01", NOW), 1);
  assert.equal(daysSince("2025-12-02", NOW), 365);
});

test("daysSince is whole days across a DST change", () => {
  // US DST ended 2026-11-01: that day has 25 hours.
  assert.equal(daysSince("2026-10-31", new Date(2026, 10, 2, 9)), 2);
});

const DATA = {
  min_drop: 10,
  window_days: 180,
  decliners: [
    { facility_id: 1, zip5: "78704", score_delta: -30, latest_scored_on: "2026-11-20" },
    { facility_id: 2, zip5: "78701", score_delta: -20, latest_scored_on: "2026-06-05" }, // 180 days: still in
    { facility_id: 3, zip5: "78704", score_delta: -15, latest_scored_on: "2026-06-04" }, // 181 days: aged out
    { facility_id: 4, zip5: "78704", score_delta: -10, latest_scored_on: "2026-10-01" },
  ],
};
const ids = (list) => list.map((d) => d.facility_id);

test("recentDecliners drops entries that aged out of the window since publishing", () => {
  assert.deepEqual(ids(recentDecliners(DATA, { now: NOW })), [1, 2, 4]);
});

test("recentDecliners filters by ZIP and keeps the file's order", () => {
  assert.deepEqual(ids(recentDecliners(DATA, { zip: "78704", now: NOW })), [1, 4]);
});

test("recentDecliners applies the limit after filtering", () => {
  assert.deepEqual(ids(recentDecliners(DATA, { limit: 2, now: NOW })), [1, 2]);
});
