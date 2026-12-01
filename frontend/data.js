// Derived values the browser computes from the published API files.
//
// The API is static files written once a week, so anything relative to
// "today" is computed here rather than baked into the files, where it
// would be up to a week stale. Pure functions: they run under `node --test`.

// API dates are 'YYYY-MM-DD'. new Date('2026-05-05') would parse as UTC midnight,
// which is the previous evening in Austin, so build a local date instead.
export function parseDate(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d);
}

/** Midnight today, local time. */
export function today(now = new Date()) {
  return new Date(now.getFullYear(), now.getMonth(), now.getDate());
}

/** Whole days from an ISO date to `now`'s date (Math.round absorbs DST's 23/25-hour days). */
export function daysSince(iso, now = new Date()) {
  return Math.round((today(now) - parseDate(iso)) / 86_400_000);
}

/**
 * The decliners file holds every decliner as of the last publish. Narrow it to
 * the ones still inside the window today, optionally one ZIP, worst first (the
 * file's order), at most `limit`.
 */
export function recentDecliners(data, { zip = null, limit = 50, now = new Date() } = {}) {
  return data.decliners
    .filter((d) => daysSince(d.latest_scored_on, now) <= data.window_days)
    .filter((d) => !zip || d.zip5 === zip)
    .slice(0, limit);
}
