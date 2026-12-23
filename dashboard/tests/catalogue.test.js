import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import * as catalogue from "../site/lib/catalogue.js";
import { inSeries } from "../site/lib/crashstats.js";
import * as versions from "../site/lib/versions.js";

// Every example link in the spec, and the live versions it was written against.
const spec = JSON.parse(readFileSync(new URL("./spec_examples.json", import.meta.url)));
const { train, details, merge_day: mergeDay } = spec.fixture;
const releases = versions.build(train, details, mergeDay);
const checks = catalogue.allChecks(releases);

// A link's parameters as a multiset, so encoding and order do not matter.
const params = (url) => [...new URL(url).searchParams].map((p) => p.join("=")).sort();

test("every spec example matches the generated link", () => {
  for (const [id, url] of Object.entries(spec.links)) {
    assert.deepEqual(params(checks.get(id).query.buglistUrl()), params(url), id);
  }
});

test("every link numbers its charts contiguously", () => {
  for (const check of checks.values()) {
    const nums = check.query.linkParams().filter(([k]) => /^f\d+$/.test(k)).map(([k]) => Number(k.slice(1)));
    assert.deepEqual(nums.sort((a, b) => a - b), nums.map((_, i) => i + 1), check.id);
  }
});

test("every query sends an order", () => {
  for (const check of checks.values()) {
    assert.ok(check.query.restParams().some(([k, v]) => k === "order" && v === "changeddate"), check.id);
  }
});

test("REST params omit link-only terms", () => {
  const q = checks.get("misc.filed-today").query;
  assert.ok(!q.restParams().some(([, v]) => v.includes("%group.")));
  assert.ok(q.linkParams().some(([, v]) => v === "%group.editbugs%"));
});

const ESR_LESS = ["Firefox for Android", "Focus", "GeckoView", "Data Platform and Tools"]
  .map((p) => `product notequals ${p}`);

test("readable text of a nested query", () => {
  assert.deepEqual(checks.get("beta.sec-pending-affected").lines(), [
    "resolution = FIXED",
    "cf_status_firefox159 anywordssubstr verified,fixed",
    "bug_group substring sec",
    "not Enterprise Products :: Thunderbird",
    "ANY OF (",
    "  cf_status_firefox158 equals ---",
    "  cf_status_firefox157 equals ---",
    ...["esr153", "esr140", "esr115"].flatMap((v) => [
      "  ALL OF (",
      `    cf_status_firefox_${v} equals ---`,
      ...ESR_LESS.map((l) => `    ${l}`),
      "  )",
    ]),
    ")",
  ]);
});

test("post-filters are listed as then: steps", () => {
  assert.deepEqual(checks.get("beta.approved-never-landed").lines().slice(-2), [
    "then: drop bugs whose approval is on an obsolete patch, or was granted in an earlier cycle",
    "then: drop bugs named by a commit on this channel's branch",
  ]);
});

test("ESR excludes products that have no ESR versions, mainline does not", () => {
  const products = (id) => checks.get(id).lines().filter((l) => l.startsWith("product notequals"));
  assert.deepEqual(products("esr115.uplift-approved-not-fixed"), ESR_LESS);
  assert.deepEqual(products("beta.uplift-approved-not-fixed"), []);
});

test("channels", () => {
  assert.deepEqual(releases.all.map((c) => c.key), ["nightly", "beta", "release", "esr153", "esr140", "esr115"]);
  const esr115 = releases.esrs.at(-1);
  assert.equal(esr115.shipping, "115.42.0esr");
  assert.equal(esr115.statusField, "cf_status_firefox_esr115");
  assert.equal(esr115.approvalFlag, "approval-mozilla-esr115");
  assert.equal(releases.beta.approvalFlag, "approval-mozilla-beta");
  assert.equal(releases.nightly.approvalFlag, null);
  assert.equal(releases.cycleStart, "2026-09-24T16:00:00+00:00");
});

test("the extra ESR is not duplicated when the API lists it", () => {
  const r = versions.build({ ...train, esr_previous: { version: 115 } }, details, mergeDay);
  assert.deepEqual(r.esrs.map((c) => c.key), ["esr153", "esr115"]);
});

test("no previous ESR outside a transition", () => {
  const r = versions.build({ ...train, esr_previous: { version: null } }, details, mergeDay);
  assert.deepEqual(r.esrs.map((c) => c.key), ["esr153", "esr115"]);
});

test("ESR has a tracking queue per mainline version", () => {
  const ids = new Set(catalogue.pageChecks("esr", releases).map((c) => c.id));
  for (const esr of ["esr153", "esr140", "esr115"]) {
    for (const v of [159, 158, 157]) assert.ok(ids.has(`${esr}.tracking-not-fixed-${v}`), `${esr} ${v}`);
  }
});

test("Tier 3 and Misc do not run on load", () => {
  for (const check of checks.values()) assert.equal(check.runsOnLoad, ["1", "2"].includes(check.tier), check.id);
});

test("gap detectors", () => {
  const flagged = [...checks.values()].filter((c) => c.shouldBeZero).map((c) => c.id).sort();
  const want = ["beta.sec-high-pending-uplift", "nightly.backed-out-resolved", "nightly.fixed-still-open", ...["beta", "release", "esr153", "esr140", "esr115"]
    .flatMap((ch) => [`${ch}.uplift-approved-not-fixed`, `${ch}.approved-never-landed`, `${ch}.uplift-revisions`]),
  ...["esr153", "esr140", "esr115"].map((ch) => `${ch}.sec-high-no-uplift-request`)].sort();
  assert.deepEqual(flagged, want);
});

test("crash series", () => {
  for (const [c, yes, no] of [
    [{ kind: "nightly", version: 159 }, ["159.0a1"], ["158.0a1"]],
    [{ kind: "beta", version: 158 }, ["158.0b1", "158.0b4"], ["157.0b9", "158.0"]],
    [{ kind: "release", version: 157 }, ["157.0", "157.0.1"], ["156.0.1", "157.0b9", "157.0esr"]],
    [{ kind: "esr", version: 115, shipping: "115.42.0esr" }, ["115.42.0esr", "115.42.1esr"], ["115.41.0esr", "115.42.0", "140.17.0esr"]],
  ]) {
    for (const v of yes) assert.ok(inSeries(c, v), `${v} in ${c.kind} ${c.version}`);
    for (const v of no) assert.ok(!inSeries(c, v), `${v} not in ${c.kind} ${c.version}`);
  }
});

test("each uplift filter looks at the next newer branch", () => {
  const filters = (r) => Object.fromEntries([...catalogue.allChecks(r)]
    .filter(([id, c]) => id.endsWith(".uplift-requested")).map(([id, c]) => [id, c.filters[0].label]));
  // During a transition there are three ESRs.
  const transition = versions.build({ ...train, esr: { version: "175" }, esr_previous: { version: "153" } }, details, mergeDay);
  assert.deepEqual(filters(transition), {
    "beta.uplift-requested": "Fixed in Nightly",
    "release.uplift-requested": "Fixed in Beta",
    "esr175.uplift-requested": "Fixed in Beta",
    "esr153.uplift-requested": "Fixed in ESR175",
    "esr115.uplift-requested": "Fixed in ESR153",
  });
  const c = catalogue.allChecks(transition).get("esr153.uplift-requested");
  assert.ok(c.columns.includes(c.filters[0].fields[0]), "the filter's field is shown");
  const link = new URL(c.filteredQueryUrl(c.filters[0])).searchParams;
  assert.equal(link.get("title"), "Uplift requested ESR153 fixed in ESR175");
  assert.ok([...link].some(([k, v]) => k.startsWith("f") && v === c.filters[0].fields[0]), "the filtered link adds the field");
  // ESR175 is newer than Beta 158, so there are no versions between them.
  assert.equal(catalogue.allChecks(transition).get("esr175.uplift-requested").filters.length, 2);
});

test("ESR uplift rows end with the ESR-only filter, which needs Phabricator", () => {
  for (const [id, c] of catalogue.allChecks(releases)) {
    if (!id.endsWith(".uplift-requested")) continue;
    const last = c.filters.at(-1);
    assert.equal(last.derived === "esr_only", c.channel.isEsr, id);
    if (last.derived) assert.equal(c.filteredQueryUrl(last), null, "Bugzilla can't express it");
  }
});

test("the newest ESR also filters on the versions between it and Beta", () => {
  const all = catalogue.allChecks(releases); // ESR153, ESR140, Beta 158
  const f = all.get("esr153.uplift-requested").filters[1];
  assert.equal(f.label, "Fixed in 154–157");
  assert.deepEqual(f.fields, [154, 155, 156, 157].map((v) => `cf_status_firefox${v}`));
  const link = [...new URL(all.get("esr153.uplift-requested").filteredQueryUrl(f)).searchParams];
  assert.ok(f.fields.every((x) => link.some(([, v]) => v === x)), "the link asks for any of them");
  assert.ok(link.some(([k, v]) => k.startsWith("j") && v === "OR"));
  assert.equal(all.get("esr153.uplift-requested").filters.length, 3); // with the ESR-only filter
  assert.equal(all.get("esr140.uplift-requested").filters.length, 2);
  for (const id of ["beta.uplift-requested", "release.uplift-requested"]) {
    assert.equal(all.get(id).filters.length, 1, id);
  }
});

test("an ESR's missing uplift request follows Beta and the newest ESR", () => {
  const transition = versions.build({ ...train, esr: { version: "175" }, esr_previous: { version: "153" } }, details, mergeDay);
  const all = catalogue.allChecks(transition);
  for (const [esr, title] of [
    ["esr175", "Sec-high affected, in Beta but no ESR175 uplift request"],
    ["esr153", "Sec-high affected, in Beta and requested for ESR175 but not ESR153"],
    ["esr115", "Sec-high affected, in Beta and requested for ESR175 but not ESR115"],
  ]) assert.equal(all.get(`${esr}.sec-high-no-uplift-request`).title, title);
});

test("a top crash is over 10 crashes and over 10% of its build", async () => {
  const { isTopCrash } = await import("../site/lib/crashstats.js");
  assert.equal(isTopCrash(30, 200), true);
  assert.equal(isTopCrash(10, 50), false); // 20%, but not over 10 crashes
  assert.equal(isTopCrash(30, 400), false); // over 10 crashes, but 7.5%
  assert.equal(isTopCrash(30, 200, 2), false); // one or two users crashing over and over
  assert.equal(isTopCrash(30, 200, 3), true);
});
