// The query catalogue: every check on every page.
//
// Field names are derived from the channel (see versions.Channel), never typed
// out, so the catalogue moves with the trains.

import * as bugzilla from "./bugzilla.js";
import { cache } from "./http.js";
import { BACKED_OUT_COLUMN, BackedOutResolved, QUERY as BACKED_OUT_QUERY } from "./backed_out_resolved.js";
import { ApprovedThisCycle, NotLandedOnBranch, ReporterNotStaff } from "./postfilters.js";
import { Changed, Chart, Eq, In, Keywords, Query, allOf, anyOf, notComponent } from "./querydef.js";
import { LANDED_COLUMN, QUERY as SEC_OPEN_QUERY, SecOpenOnMain } from "./sec_open_on_main.js";
import { REVISION_COLUMNS, UpliftRevisions } from "./uplift_revisions.js";

// tier -> [name, subtitle, runs on load]
const TIERS = {
  1: ["Tier 1", "What needs a decision today", true],
  2: ["Tier 2", "The state of the release", true],
  3: ["Tier 3", "Everything else, on demand", false],
  misc: ["Misc", "Ongoing, on demand", false],
  page: ["Misc", "Not channel-specific", false],
};

const HIGH_IMPACT_PRODUCTS = [
  "Core", "DevTools", "External Software Affecting Firefox", "Fenix", "Firefox",
  "Firefox for Android", "Geckoview", "NSPR", "NSS", "Toolkit", "WebExtensions",
];
const HIGH_IMPACT_KEYWORDS = "crash regression leak topcrash assertion dataloss";
// Bugzilla has no plain "webcompat" keyword, only webcompat:site-report,
// webcompat:platform-bug and the like, so these match by substring.
const highImpactKeywords = () => anyOf(
  Chart("keywords", "anywords", HIGH_IMPACT_KEYWORDS),
  Chart("keywords", "anywordssubstr", "webcompat:"),
);
const USER_BUG_PRODUCTS = [
  "Core", "DevTools", "External Software Affecting Firefox", "Fenix", "Firefox",
  "Firefox Build System", "Firefox for Android", "Firefox for Echo Show",
  "Firefox for FireTV", "Firefox for iOS", "Focus", "Focus-iOS", "Geckoview",
  "NSPR", "NSS", "Toolkit", "WebExtensions",
];
const NOT_FIXED = "fixed,wontfix,disabled,verified";
const BAD_RESOLUTIONS = "INVALID,WORKSFORME,DUPLICATE";
const NOBODY = "nobody@mozilla.org";
// Products with no ESR versions.
const ESR_LESS_PRODUCTS = ["Firefox for Android", "Focus", "GeckoView", "Data Platform and Tools"];
// Product :: component pairs left out of New Regressions and Carry Over Regressions:
// developer tools that do not ship in Firefox, so their regressions never affect a release.
const REGRESSION_EXCLUDED_COMPONENTS = [["Testing", "mozregression"]];
// Product :: component pairs left out of Burndown on every channel: ETP site
// reports are fixed by exceptions shipped through remote settings, so their
// status flags stay "affected" with nothing to uplift.
const BURNDOWN_EXCLUDED_COMPONENTS = [["Web Compatibility", "Privacy: Site Reports"]];
// Left out of ESR Burndown, there may be products we would still uplift for if request but we won't follow them
const ESR_BURNDOWN_EXCLUDED_PRODUCTS = ["NSS", "MailNews Core", "Thunderbird", "Calendar", "Firefox for iOS"];
// Product :: component pairs left out of the Beta security checks.
const SEC_PENDING_EXCLUDED_COMPONENTS = [["Enterprise Products", "Thunderbird"]];
const SEC_MISSING_VERSION_EXCLUDED_COMPONENTS = [["Enterprise Products", "Firefox"], ["Focus", "Security: iOS"]];

class Check {
  constructor(id, title, tier, query, channel = null, {
    needsKey = false, shouldBeZero = false, post = [], notes = [],
    needsPhabricator = false, // reads Phabricator, so it needs the reader's Phabricator token
    // Adds the ai_conflict column from Phabricator when the reader has a token,
    // and runs without one. Needs a channel with an approvalFlag.
    aiConflict = false,
    columns = [], // extra table columns, mostly status and tracking flags
    source = null, // replaces the single Bugzilla search (see sec_open_on_main.js)
    // Claude Code skills that go deeper on this check's bugs: [{ name, summary, args? }].
    // Each lives in .claude/skills/<name>/ at the repo root and gets its bugs
    // from bin/check.js, so the query stays here.
    skills = [],
    // In-page filters offered as "All / label / ...": each { label, fields }
    // keeps the loaded bugs where any of `fields` is fixed or verified, without
    // a new search. The fields are fetched but not shown unless also in `columns`.
    // The query link gets the same condition (filteredQueryUrl).
    filters = [],
    hidden = [], // fetched and kept in each bug's flags, but not shown as columns
  } = {}) {
    Object.assign(this, { id, title, tier, query, channel, needsKey, shouldBeZero, needsPhabricator, aiConflict, post, notes, columns, source, skills, filters, hidden });
  }

  get runsOnLoad() {
    return TIERS[this.tier][2];
  }

  lines() {
    if (this.source) return this.source.lines({});
    const out = [...this.query.lines(), ...this.post.map((p) => `then: ${p.line}`)];
    const extra = this.query.linkOnlyLines();
    if (extra.length) out.push(`the “Open query in Bugzilla” link adds: ${extra.join(", ")}`);
    return out;
  }

  // A sourced check's query depends on what the source found, so it has no link.
  get queryUrl() {
    return this.source ? null : this.query.buglistUrl(this.#listTitle());
  }

  // The link with one of `filters` applied: "Uplift requested ESR153 fixed in Beta".
  filteredQueryUrl({ label, fields, derived }) {
    if (derived) return null; // Bugzilla can't express it
    return this.query.extended(anyOf(...fields.map((f) => Chart(f, "anywords", "fixed,verified"))))
      .buglistUrl(`${this.#listTitle()} ${label[0].toLowerCase()}${label.slice(1)}`);
  }

  // "Tracking requested Beta Fx160", "Tracking requested ESR115"
  #listTitle() {
    const c = this.channel;
    const name = !c ? "" : c.isEsr ? ` ESR${c.version}` : ` ${cap(c.kind)} Fx${c.version}`;
    return this.title + name;
  }
}

const status = (v) => `cf_status_firefox${v}`;
const cap = (s) => s[0].toUpperCase() + s.slice(1);

// --- Tier 1 -----------------------------------------------------------------

const trackingRequested = (c) => new Query([Chart(c.trackingField, "equals", "?")]);

const relnoteRequests = (c) => new Query([
  Chart("cf_tracking_firefox_relnote", "equals", "?"),
  Chart(c.statusField, "anywords", "fixed,verified"),
  Chart(status(c.version - 1), "nowords", "fixed,verified"),
]);

const upliftRequested = (c) => new Query([Chart("flagtypes.name", "substring", `${c.approvalFlag}?`)]);

const secFixedOnNightly = (r) => [
  Eq("resolution", "FIXED"),
  Chart(r.nightly.statusField, "anywordssubstr", "verified,fixed"),
  Chart("bug_group", "substring", "sec"),
  ...SEC_PENDING_EXCLUDED_COMPONENTS.map(([p, comp]) => notComponent(p, comp)),
];

const olderThanNightly = (r) => [r.beta, r.release, ...r.esrs];

// Status not set yet. An ESR status is never set on a product with no ESR.
const statusUnset = (c) => {
  const unset = Chart(c.statusField, "equals", "---");
  return c.isEsr ? allOf(unset, ...ESR_LESS_PRODUCTS.map((p) => Chart("product", "notequals", p))) : unset;
};

function secPendingTracking(r) {
  const older = olderThanNightly(r);
  return new Query([...secFixedOnNightly(r),
    // sec-other bugs do need to be tracked.
    Chart("keywords", "nowords", "sec-other"),
    anyOf(
      Chart(r.nightly.trackingField, "equals", "---"),
      ...older.map(statusUnset),
      ...older.map((c) => allOf(
        Chart(c.statusField, "anyexact", "affected,fix-optional"),
        Chart(c.trackingField, "equals", "---"),
      )),
    ),
  ]);
}

const secPendingAffected = (r) => new Query([...secFixedOnNightly(r),
  anyOf(...olderThanNightly(r).map(statusUnset)),
]);

// --- Tier 2 -----------------------------------------------------------------

const regressions = (c, previousValues) => new Query([
  Eq("resolution", "---"),
  Keywords("regression"),
  Chart(c.statusField, "equals", "affected"),
  previousValues.length === 1
    ? Chart(status(c.version - 1), "equals", previousValues[0])
    : anyOf(...previousValues.map((v) => Chart(status(c.version - 1), "equals", v))),
  Chart(c.trackingField, "notequals", "-"),
  Chart("keywords", "nowordssubstr", "stalled,intermittent-failure"),
]);

const regressionExclusions = REGRESSION_EXCLUDED_COMPONENTS.map(([p, comp]) => notComponent(p, comp));
const newRegressions = (c) => regressions(c, ["unaffected", "?", "---"]).extended(...regressionExclusions);
const carryoverRegressions = (c) => regressions(c, ["affected", "wontfix", "disabled", "fix-optional"]).extended(...regressionExclusions);
// The carry-overs not enabled in the previous Release: their regressor was
// gated off there, so the question is whether it still is on this branch.
const carryoverDisabledInRelease = (c) => regressions(c, ["disabled"]);

const openRegressionsEsr = (c) => new Query([
  In("bug_status", ["UNCONFIRMED", "NEW", "ASSIGNED", "REOPENED"]),
  Keywords("regression"),
  Chart(c.statusField, "equals", "affected"),
  Chart("keywords", "nowords", "stalled,intermittent-failure"),
]);

const trackingNotFixed = (c) => new Query([
  Chart(c.trackingField, "anywordssubstr", "+,blocking"),
  Chart(c.statusField, "nowordssubstr", NOT_FIXED),
  Chart("resolution", "nowordssubstr", BAD_RESOLUTIONS),
]);

const trackingNotFixedEsr = (c, mainline) => new Query([
  Chart(c.trackingField, "anywordssubstr", `${mainline}+`),
  Chart(c.statusField, "nowordssubstr", NOT_FIXED),
  Chart("resolution", "nowordssubstr", BAD_RESOLUTIONS),
]);

const burndown = (c) => new Query([
  Eq("resolution", "FIXED"),
  Chart(c.statusField, "equals", "affected"),
  Chart("flagtypes.name", "notsubstring", c.approvalFlag),
  // One row per product: nowords splits on spaces too, so "MailNews Core"
  // would also exclude Core.
  ...(c.isEsr ? ESR_BURNDOWN_EXCLUDED_PRODUCTS.map((p) => Chart("product", "notequals", p)) : []),
  ...BURNDOWN_EXCLUDED_COMPONENTS.map(([p, comp]) => notComponent(p, comp)),
]);

const secHighPendingUplift = (r) => new Query([
  Chart("keywords", "anywordssubstr", "sec-critical sec-high"),
  Chart(r.nightly.statusField, "anywordssubstr", "fixed,verified"),
  Chart(r.beta.statusField, "equals", "affected"),
  Chart("flagtypes.name", "notsubstring", r.beta.approvalFlag),
]);

// An ESR said no to a fix that ships with the current Beta: Beta has it or
// still needs it, and Release is wontfix, so it did not ship there.
const esrSecHighWontfix = (c, r) => new Query([
  In("bug_status", ["RESOLVED", "VERIFIED"]),
  Chart("keywords", "anywordssubstr", "sec-critical sec-high"),
  Chart(c.statusField, "equals", "wontfix"),
  Chart(r.beta.statusField, "anyexact", "affected,fixed,verified"),
  Chart(r.release.statusField, "equals", "wontfix"),
]);

// An older ESR's request follows the newest ESR's.
const newestEsrBefore = (c, r) => (c === r.esrs[0] ? null : r.esrs[0]);

// The fix is in Beta (it rode the train from Nightly, or its uplift landed) or
// on its way (fixed on Nightly with a Beta uplift asked for, in any state).
// The newest ESR's uplift was asked for too, for an older ESR, but this
// ESR's was not, though it is still affected.
const esrSecHighNoUpliftRequest = (c, r) => {
  const newest = newestEsrBefore(c, r);
  return new Query([
    In("bug_status", ["RESOLVED", "VERIFIED"]),
    Chart("keywords", "anywordssubstr", "sec-critical sec-high"),
    anyOf(
      Chart(r.beta.statusField, "anyexact", "fixed,verified"),
      allOf(
        Chart(r.nightly.statusField, "anywordssubstr", "fixed,verified"),
        Chart("flagtypes.name", "substring", r.beta.approvalFlag),
      ),
    ),
    ...(newest ? [Chart("flagtypes.name", "substring", newest.approvalFlag)] : []),
    Chart(c.statusField, "equals", "affected"),
    Chart("flagtypes.name", "notsubstring", c.approvalFlag),
  ]);
};

// --- Tier 3 -----------------------------------------------------------------

const fixedFixOptionals = (c) => new Query([Eq("resolution", "FIXED"), Chart(c.statusField, "equals", "fix-optional")]);

const s2Regressions = (c) => new Query([
  Eq("resolution", "---"),
  Eq("bug_severity", "S2"),
  Keywords("regression"),
  Chart(c.statusField, "equals", "affected"),
]);

const unassigned = (q) => q.extended(Chart("assigned_to", "equals", NOBODY));

const upliftApprovedNotFixed = (c, since) => new Query([
  Chart("flagtypes.name", "substring", `${c.approvalFlag}+`),
  Chart(c.statusField, "nowords", "fixed,verified,wontfix,disabled,unaffected"),
  Chart("flagtypes.name", "changedafter", since),
  Chart("product", "nowords", "Thunderbird,NSS"),
  // No ESR status field on these, so "not fixed" always matches. One row
  // each: nowords would split "Firefox for Android" and drop all of Firefox.
  ...(c.isEsr ? ESR_LESS_PRODUCTS.map((p) => Chart("product", "notequals", p)) : []),
]);

const approvedNeverLanded = (c, since) => new Query([
  Chart("flagtypes.name", "substring", `${c.approvalFlag}+`),
  Chart(c.statusField, "equals", "fixed"),
  Chart(c.statusField, "changedafter", since),
  Chart("product", "nowords", "Thunderbird,NSS"),
]);

const fixedStillOpen = (c) => new Query([
  Chart(c.statusField, "anywords", "fixed,verified"),
  Eq("resolution", "---"),
]);

const secResolvedMissingVersion = (r, since) => new Query([
  Changed("resolution", since, "FIXED"),
  Chart("resolution", "notequals", "DUPLICATE"),
  Chart("bug_group", "substring", "sec"),
  Chart(r.nightly.statusField, "equals", "---"),
  // One row per product: nowords splits on spaces too, so
  // "MailNews Core" would also exclude Core.
  ...["NSS", "MailNews Core", "Thunderbird", "Calendar", "Firefox for iOS", "Chat Core"].map((p) => Chart("product", "notequals", p)),
  ...SEC_MISSING_VERSION_EXCLUDED_COMPONENTS.map(([p, comp]) => notComponent(p, comp)),
]);

const RESOLVED_WINDOW_DAYS = 14;
const RESOLVED_DEFAULT_DAYS = 3;
const days = (d) => `${d} day${d > 1 ? "s" : ""}`;

// A query over the last 14 days, fetched once; the row's selector narrows it
// by each bug's last resolved time without going back to Bugzilla. `build`
// takes the window start and must lead with its Changed("resolution", since,
// "FIXED") term, which lines() leaves out in favour of one summary line.
const resolvedWindow = (id, r, build) => {
  const query = (d) => build(new Date(Date.now() - d * 86_400_000).toISOString().replace(/\.\d{3}Z$/, "Z"));
  return {
    options: {
      name: "days",
      label: "Resolved in the last",
      choices: Array.from({ length: RESOLVED_WINDOW_DAYS }, (_, i) => [i + 1, days(i + 1)]),
      default: RESOLVED_DEFAULT_DAYS,
    },
    parse(opts) {
      const raw = String(opts.days ?? RESOLVED_DEFAULT_DAYS).trim();
      const d = /^[+-]?\d+$/.test(raw) ? Number(raw) : RESOLVED_DEFAULT_DAYS;
      return { days: Math.min(Math.max(d, 1), RESOLVED_WINDOW_DAYS) };
    },
    lines(opts) {
      return [`resolved fixed in the last ${days(this.parse(opts).days)}`, ...query(1).lines().slice(4)];
    },
    async fetch(fields, key, opts, fresh = false) {
      const { days: d } = this.parse(opts);
      const all = [...new Set([...fields, "cf_last_resolved"])];
      const rows = await cache.getOrRun([id, key, r.cycleStart, all],
        () => bugzilla.search(query(RESOLVED_WINDOW_DAYS).restParams(), all, key), undefined, fresh);
      const cutoff = Date.now() - d * 86_400_000;
      const bugs = rows.filter((b) => Date.parse(b.cf_last_resolved) >= cutoff);
      return [bugs, { lines: this.lines(opts) }];
    },
  };
};

const SecResolvedMissingVersion = (r) =>
  resolvedWindow("sec-resolved-missing-version", r, (since) => secResolvedMissingVersion(r, since));

// --- Misc tier ----------------------------------------------------------------

const highImpactForBeta = (r, since) => new Query([
  Changed("resolution", since, "FIXED"),
  Eq("resolution", "FIXED"),
  In("product", HIGH_IMPACT_PRODUCTS),
  In("classification", ["Client Software", "Components"]),
  highImpactKeywords(),
  Chart(r.nightly.statusField, "anywordssubstr", "verified,fixed"),
  Chart(r.beta.statusField, "equals", "---"),
  Chart("keywords", "nowords", "intermittent-failure"),
]);

const highImpactMissingNightly = (r, since) => new Query([
  Changed("resolution", since, "FIXED"),
  In("product", HIGH_IMPACT_PRODUCTS),
  In("classification", ["Client Software", "Components"]),
  highImpactKeywords(),
  Chart(r.nightly.statusField, "equals", "---"),
  Chart("keywords", "nowords", "intermittent-failure"),
]);

// Open top crashes on the branch that no other check already follows: not tracked
// (Tracking+ not fixed) and not a regression (Open regressions).
const openTopcrashes = (c) => new Query([
  Eq("resolution", "---"),
  In("product", HIGH_IMPACT_PRODUCTS),
  In("classification", ["Client Software", "Components"]),
  Keywords("topcrash"),
  Chart("keywords", "nowords", "regression intermittent-failure"),
  Chart(c.statusField, "equals", "affected"),
  Chart(c.trackingField, "nowordssubstr", "+,blocking"),
]);

const relnoteNightlyPlus = () => new Query([Chart("cf_tracking_firefox_relnote", "equals", "nightly+")]);

const relnotePlus = (c) => new Query([
  Chart("cf_tracking_firefox_relnote", "equals", `${c.version}+`),
  Chart(c.statusField, "anywords", "affected,fixed,verified,fix-optional"),
  Chart(c.statusField, "notsubstring", "disabled"),
]);

// --- Misc page ----------------------------------------------------------------

const filedTodayByUsers = () => new Query(
  [
    Eq("resolution", "---"),
    In("product", USER_BUG_PRODUCTS),
    In("classification", ["Client Software", "Developer Infrastructure", "Components"]),
    Changed("[Bug creation]", "-24h"),
    Chart("reporter", "notequals", "intermittent-bug-filer@mozilla.bugs"),
  ],
  [
    Chart("reporter", "notequals", "%group.editbugs%"),
    Chart("reporter", "notequals", "%group.mozilla-corporation%"),
  ],
);

// --- Pages ------------------------------------------------------------------

export const PAGES = ["nightly", "beta", "release", "esr", "misc"];

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// 2026-09-24T16:00:00+00:00 -> 24 Sep 2026, 16:00 UTC
function readable(iso) {
  const d = new Date(iso);
  const hhmm = d.toISOString().slice(11, 16);
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}, ${hhmm} UTC`;
}

// The branch a fix must already be on before an uplift to `c` is ready: Beta
// looks at Nightly, Release at Beta, the newest ESR at Beta and an older ESR at
// the next newer ESR.
export function newerBranch(c, r) {
  return { beta: r.nightly, release: r.beta }[c.kind] ?? r.esrs[r.esrs.indexOf(c) - 1] ?? r.beta;
}

// Every check for one channel, in display order within each tier.
function channelChecks(c, r) {
  const k = c.kind;
  const mainline = !c.isEsr;
  const since = r.cycleStart;
  const out = [];
  const add = (slug, title, tier, query, opts = {}) => {
    out.push(new Check(`${c.key}.${slug}`, title, tier, query, c,
      { columns: [c.statusField, c.trackingField],
        // The ESR headline splits Tier 1 bugs by every ESR's tracking flag.
        hidden: c.isEsr && tier === "1" ? r.esrs.map((e) => e.trackingField) : [],
        ...opts }));
  };

  // Tier 1
  add("tracking-requested", "Tracking requested", "1", trackingRequested(c));
  if (mainline) add("relnote-requests", "Release Note Requests", "1", relnoteRequests(c));
  if (k !== "nightly") {
    // An uplift is easier to judge once the next newer branch has it.
    const newer = newerBranch(c, r);
    const newerName = newer.isEsr ? `ESR${newer.version}` : cap(newer.kind);
    const filters = [{ label: `Fixed in ${newerName}`, fields: [newer.statusField] }];
    // The newest ESR also offers the versions between it and Beta: a fix that
    // landed in one of those (155 for ESR153) is in Beta without Beta's flag set.
    const between = c.isEsr && newer === r.beta
      ? Array.from({ length: r.beta.version - c.version - 1 }, (_, i) => c.version + 1 + i) : [];
    if (between.length) {
      const range = between.length > 1 ? `${between[0]}–${between.at(-1)}` : between[0];
      filters.push({ label: `Fixed in ${range}`, fields: between.map(status) });
    }
    // Bugs whose patch is only for this ESR, with no revision for autoland or
    // main. Phabricator knows each revision's repository, so this needs a token.
    if (c.isEsr) filters.push({ label: "ESR-only", fields: [], derived: "esr_only" });
    add("uplift-requested", "Uplift requested", "1", upliftRequested(c), {
      columns: ["sec_rating", c.statusField, c.trackingField, newer.statusField, "ai_conflict"],
      filters,
      aiConflict: true,
      skills: [{
        name: "uplift-risk-review",
        summary: `a low, medium or high risk rating for each uplift patch, with a one-line reason. It offers to review every pending request, only those already fixed on a newer channel, or the burndown (fixed and affected, no uplift requested yet). Run it as /uplift-risk-review ${c.key}`,
        args: c.key,
      }],
    });
  }
  if (k === "beta") {
    const secCols = r.all.map((ch) => ch.statusField);
    add("sec-pending-tracking", "Security Bugs pending tracking", "1",
      secPendingTracking(r), { needsKey: true, columns: ["sec_rating", ...secCols] });
    add("sec-pending-affected", "Security Bugs pending affected versions", "1",
      secPendingAffected(r), {
        needsKey: true,
        columns: ["sec_rating", ...secCols],
        skills: [{
          name: "beta-sec-affected-audit",
          summary: "for each bug, whether Beta, Release and each ESR are affected, unaffected or already fixed, worked out from the code. Paste it the “Open buglist for N bugs” link above, unless you have a Bugzilla API key in ~/.config/bugzilla/api-key, ~/.config/bugzilla-api-key or $BUGZILLA_API_KEY",
        }],
      });
  }

  // Tier 2
  if (mainline) {
    add("new-regressions", "New Regressions", "2", newRegressions(c));
    add("carryover-regressions", "Carry Over Regressions", "2", carryoverRegressions(c));
    add("tracking-not-fixed", "Tracking+ not fixed", "2", trackingNotFixed(c), {
      skills: [{
        name: "slack-nudge",
        summary: `a Slack message to each assignee asking whether a fix will land in time, sent only once you approve it. Run it as /slack-nudge ${c.key}.tracking-not-fixed`,
        args: `${c.key}.tracking-not-fixed`,
      }],
    });
  } else {
    add("open-regressions", "Open regressions", "2", openRegressionsEsr(c));
    for (const m of r.mainline) {
      add(`tracking-not-fixed-${m.version}`, `Tracking+ not fixed (${m.version}+)`, "2",
        trackingNotFixedEsr(c, m.version));
    }
  }
  if (k !== "nightly") add("burndown", "Burndown (no uplift requested)", "2", burndown(c));
  if (k === "beta") {
    add("sec-high-pending-uplift", "Sec-high pending uplift request", "2", secHighPendingUplift(r),
      {
        needsKey: true,
        shouldBeZero: true,
        columns: [r.nightly.statusField, c.statusField, ...r.esrs.map((e) => e.statusField)],
        skills: [{
          name: "slack-nudge",
          summary: "a Slack message to each assignee asking for a Beta uplift request, sent only once you approve it. Needs a Bugzilla API key in ~/.config/bugzilla/api-key, ~/.config/bugzilla-api-key or $BUGZILLA_API_KEY. Run it as /slack-nudge beta.sec-high-pending-uplift",
          args: "beta.sec-high-pending-uplift",
        }],
      });
  }

  // Tier 3
  if (k === "beta" || k === "release") add("fixed-fix-optionals", "Fixed fix-optionals", "3", fixedFixOptionals(c));
  if (mainline) add("tracking-unassigned", "Tracking+ unassigned", "3", unassigned(trackingNotFixed(c)));
  add("s2-regressions", "S2 regressions not fixed", "3", s2Regressions(c));
  if (mainline) add("s2-unassigned", "S2 regressions unassigned", "3", unassigned(s2Regressions(c)));
  if (k === "beta") {
    add("carryover-disabled-previous", "Carry over regressions, disabled in previous version", "3",
      carryoverDisabledInRelease(c), {
        columns: [c.statusField, status(c.version - 1), c.trackingField, "regressed_by"],
        skills: [{
          name: "beta-carryover-disabled-audit",
          summary: "whether each regressor is still off for Release in the current Beta code, and if not, the bug that turned it on",
        }],
      });
  }
  if (k === "nightly") {
    add("fixed-still-open", "Fixed on Nightly, bug still open", "3", fixedStillOpen(c), {
      shouldBeZero: true,
      columns: [c.statusField, "leave_open"],
      notes: ["Bugs with more patches to come should have the leave-open keyword; the rest probably need resolving."],
    });
    add("backed-out-resolved", "Backed out of main, never relanded, bug resolved fixed", "3", BACKED_OUT_QUERY, {
      shouldBeZero: true,
      source: BackedOutResolved,
      columns: [c.statusField, BACKED_OUT_COLUMN],
      skills: [{
        name: "nightly-backout-audit",
        summary: "the same check over the whole Nightly cycle from your Firefox checkout, reading each bug's patches to confirm what is missing",
      }],
      notes: [
        "A bug that relanded after its backout does not show up, nor does one whose backout was itself reverted.",
        "Checked per patch: if one part of a bug was backed out and never relanded, the bug shows up " +
        "even when its other parts are still in.",
        "A patch counts as relanded when a later landing of the bug has the same subject, ignoring " +
        "reviewers and “reland”. A fix relanded under a reworded subject still shows up here.",
      ],
    });
  }
  if (k !== "nightly") {
    const approval = new ApprovedThisCycle(c.approvalFlag, since);
    add("uplift-approved-not-fixed", "Uplift approved, version not fixed", "3",
      upliftApprovedNotFixed(c, since), { shouldBeZero: true, post: [approval] });
    add("approved-never-landed", "Fixed, uplift approved, never landed", "3",
      approvedNeverLanded(c, since), {
        shouldBeZero: true,
        post: [approval, new NotLandedOnBranch(c.branch, since)],
        notes: [
          `Only commits since this cycle began (${readable(since)}) are checked. An ` +
          "uplift that landed before then, but had its approval flag edited later, " +
          "shows up here even though it did land.",
          "Checked per bug, not per patch: if a bug has two approved patches and " +
          "only one landed, the bug counts as landed and does not show up here.",
        ],
      });
    // Its bugs come from Phabricator, so it has no Bugzilla query of its own.
    add("uplift-revisions", "Open revisions for this branch: uplift not requested or denied", "3",
      new Query([]), {
        shouldBeZero: true,
        needsPhabricator: true,
        source: new UpliftRevisions(c),
        columns: [c.statusField, ...REVISION_COLUMNS],
        notes: [
          "Every open revision (needs review, accepted or needs revision) in this branch's Phabricator " +
          "repository counts, however old, so stale revisions nobody abandoned show up too. " +
          "Landed and abandoned revisions are left out.",
          "\"No bug linked\" rows are revisions without a bug, so they can't carry an uplift request at all.",
        ],
      });
  }
  if (k === "beta") {
    add("sec-resolved-missing-version", "Security bugs resolved but missing a version", "3",
      secResolvedMissingVersion(r, r.cycleStart),
      { needsKey: true, source: SecResolvedMissingVersion(r), columns: [r.nightly.statusField] });
    add("sec-open-on-main", "Security fixes on main, bug still open", "3", SEC_OPEN_QUERY, {
      needsKey: true,
      source: SecOpenOnMain,
      columns: [r.nightly.statusField, c.statusField, LANDED_COLUMN],
      notes: [
        "If the fix is complete, resolve the bug: the uplift request, status " +
        "flags and advisory all unblock from there. If it is not (a partial " +
        "landing, a follow-up still coming), the bug is correctly open and the " +
        "row clears itself when the rest lands.",
        "A landing that was backed out does not count; if only one part of a " +
        "bug was backed out, the other parts still do.",
      ],
    });
  }

  // Misc tier
  if (k === "beta") {
    add("high-impact-for-beta", "High-impact fixes for potential Beta uplift", "misc",
      highImpactForBeta(r, r.cycleStart),
      { source: resolvedWindow("high-impact-for-beta", r, (since) => highImpactForBeta(r, since)),
        columns: [r.nightly.statusField, c.statusField] });
  }
  const openTopcrashesCheck = () => add("open-topcrashes", "Open top crashes, affected, not tracked or a regression", "misc",
    openTopcrashes(c), { columns: [c.statusField, c.trackingField] });
  if (k === "beta") openTopcrashesCheck();
  if (k === "nightly") {
    add("high-impact-missing-nightly", "Recently resolved high impact fixes missing nightly version", "misc",
      highImpactMissingNightly(r, r.cycleStart),
      { source: resolvedWindow("high-impact-missing-nightly", r, (since) => highImpactMissingNightly(r, since)) });
    openTopcrashesCheck();
    add("relnote-nightly-plus", "Release Notes Nightly+", "misc", relnoteNightlyPlus(), {
      columns: ["cf_tracking_firefox_relnote", c.statusField],
      skills: [{
        name: "nightly-relnote-audit",
        summary: "which of these are no longer Nightly-only, and the bug that changed each one",
      }],
    });
  }
  if (mainline) {
    add("relnote-plus", "Release Notes +", "misc", relnotePlus(c),
      { columns: ["cf_tracking_firefox_relnote", c.statusField] });
  }
  if (c.isEsr) {
    add("sec-high-wontfix", "Sec-high wontfix, Beta fixed or affected", "misc", esrSecHighWontfix(c, r),
      { needsKey: true, columns: [c.statusField, r.beta.statusField, r.release.statusField] });
    const newest = newestEsrBefore(c, r);
    add("sec-high-no-uplift-request", newest
      ? `Sec-high affected, in Beta and requested for ESR${newest.version} but not ESR${c.version}`
      : `Sec-high affected, in Beta but no ESR${c.version} uplift request`, "misc",
    esrSecHighNoUpliftRequest(c, r), {
      needsKey: true,
      shouldBeZero: true,
      columns: [r.nightly.statusField, r.beta.statusField, ...(newest ? [newest.statusField] : []), c.statusField],
      notes: [
        `“In Beta” means Beta ${r.beta.version} is fixed or verified (the fix rode the ` +
        `train from Nightly, or its uplift landed), or the fix is on Nightly ` +
        `${r.nightly.version} with a Beta uplift requested.`,
      ],
    });
  }
  return out;
}

const miscPageChecks = () => [
  new Check("misc.filed-today", "Bugs filed today by users", "page", filedTodayByUsers(), null, {
    post: [new ReporterNotStaff()],
    notes: [
      "Approximate: REST rejects the %group.editbugs% and " +
      "%group.mozilla-corporation% reporter exclusions, so this panel drops " +
      "reporters by email domain instead. The “Open query in Bugzilla” link " +
      "uses the group exclusions, so the two can differ.",
    ],
  }),
];

export function pageChannels(page, r) {
  if (page === "esr") return r.esrs;
  if (["nightly", "beta", "release"].includes(page)) return [r[page]];
  return [];
}

export function pageChecks(page, r) {
  if (page === "misc") return miscPageChecks();
  return pageChannels(page, r).flatMap((c) => channelChecks(c, r));
}

export function allChecks(r) {
  return new Map(PAGES.flatMap((p) => pageChecks(p, r)).map((c) => [c.id, c]));
}

export function sections(page, r) {
  const checks = pageChecks(page, r);
  return Object.entries(TIERS).flatMap(([tier, [name, subtitle, autorun]]) => {
    const members = checks.filter((c) => c.tier === tier);
    return members.length ? [{ tier, name, subtitle, autorun, checks: members }] : [];
  });
}
