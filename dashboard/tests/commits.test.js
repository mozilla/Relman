import assert from "node:assert/strict";
import { test } from "node:test";

import { backedOut, classify, landed, notRelanded } from "../site/lib/commits.js";

test("classify", () => {
  for (const [message, want] of [
    ["Bug 2075354 - Assert when creating a PBackground child, r=nika", ["landing", [2075354]]],
    ["Bug 2077022: Ignore DOM attribute changes. r=Jamie", ["landing", [2077022]]],
    ["Bug 2077977, Bug 2077976, Bug 2077975 - Map Python license names", ["landing", [2077977, 2077976, 2077975]]],
    ['Revert "Bug 2072379 - Add test; r=smaug" for causing failures', ["backout", [2072379]]],
    ['Revert "Bug 2077977, Bug 2077976 - Map names" for causing failures', ["backout", [2077977, 2077976]]],
    ["Backed out changeset 0a1b2c (bug 1234567) for bustage", ["backout", [1234567]]],
    // The bug a backout was "for causing" is not backed out.
    ['Revert "Bug 2039813 - Update builders to clang 23. r=sylvestre" for causing performance regression seen in Bug 2090871.', ["backout", [2039813]]],
    ["Backed out 2 changesets (bug 111, bug 222) for causing failures in bug 333", ["backout", [111, 222]]],
    // Reverting a backout relands it.
    ['Revert "Revert "Bug 1 - fix" for bustage in bug 9"', ["landing", [1]]],
    ['Revert "Revert "Revert "Bug 1 - fix"""', ["backout", [1]]],
    ["[ESR 115] Bug 2071733 - Update FFmpeg plane handling.  a=RyanVM", ["landing", [2071733]]],
    ["[release] Bug 2053586 - Part 1: Gate the fallback.  a=pascalc", ["landing", [2053586]]],
    ["[Bug 2025291] Add launch on login for new Windows users.", ["landing", [2025291]]],
    ["No Bug - Bumping Firefox l10n changesets r=release", [null, []]],
    // Only the leading bug list is the landing; a bug mentioned later is not.
    ["Bug 111 - Follow-up to bug 222", ["landing", [111]]],
  ]) assert.deepEqual(classify(message), want, message);
});

const c = (date, message) => ({ sha: message, date, message });
const sha = (n) => n.toString(16).padStart(40, "0");
const revert = (n, date, of) => ({ sha: sha(n), date, message: `Revert "x"\n\nThis reverts commit ${sha(of)}.` });

test("a backout cancels a landing and a reland restores it", () => {
  assert.deepEqual(landed([
    c("2026-10-01T10:00:00Z", "Bug 1 - fix"),
    c("2026-10-01T11:00:00Z", "Bug 2 - fix"),
    c("2026-10-01T12:00:00Z", 'Revert "Bug 1 - fix" for bustage'),
    c("2026-10-01T13:00:00Z", 'Revert "Bug 2 - fix" for bustage'),
    c("2026-10-01T14:00:00Z", "Bug 2 - fix (reland)"),
  ]), new Map([[2, "2026-10-01T14:00:00Z"]]));
});

test("landed does not depend on input order", () => {
  assert.deepEqual(landed([c("2026-10-01T12:00:00Z", 'Revert "Bug 1 - fix"'), c("2026-10-01T10:00:00Z", "Bug 1 - fix")]), new Map());
});

test("a partial backout leaves the other parts landed", () => {
  assert.deepEqual(landed([
    { sha: sha(1), date: "2026-10-01T10:00:00Z", message: "Bug 1 - part 1: fix" },
    { sha: sha(2), date: "2026-10-01T10:00:01Z", message: "Bug 1 - part 2: add test" },
    { ...revert(3, "2026-10-01T12:00:00Z", 2), message: `Revert "Bug 1 - part 2: add test"\n\nThis reverts commit ${sha(2)}.` },
  ]), new Map([[1, "2026-10-01T10:00:00Z"]]));
});

test("a reverted revert restores the landing", () => {
  assert.deepEqual(landed([
    { sha: sha(1), date: "2026-10-01T10:00:00Z", message: "Bug 1 - fix" },
    revert(2, "2026-10-01T11:00:00Z", 1),
    revert(3, "2026-10-01T12:00:00Z", 2),
  ]), new Map([[1, "2026-10-01T10:00:00Z"]]));
});

test("a revert by sha cancels only that commit", () => {
  assert.deepEqual(landed([
    { sha: sha(1), date: "2026-10-01T10:00:00Z", message: "Bug 1 - fix" },
    revert(2, "2026-10-01T11:00:00Z", 1),
  ]), new Map());
});

test("backedOut names each backout that was not itself reverted", () => {
  assert.deepEqual(backedOut([
    { sha: sha(1), date: "2026-10-01T10:00:00Z", message: "Bug 1 - fix" },
    { sha: sha(2), date: "2026-10-01T11:00:00Z", message: `Revert "Bug 1 - fix"\n\nThis reverts commit ${sha(1)}.` },
    { sha: sha(3), date: "2026-10-01T12:00:00Z", message: "Bug 2 - fix" },
    { sha: sha(4), date: "2026-10-01T13:00:00Z", message: `Revert "Bug 2 - fix"\n\nThis reverts commit ${sha(3)}.` },
    { sha: sha(5), date: "2026-10-01T14:00:00Z", message: `Revert "Revert "Bug 2 - fix""\n\nThis reverts commit ${sha(4)}.` },
  ]), new Map([[1, "2026-10-01T11:00:00Z"]]));
});

test("a revert chain resolves by sha, not by date order", () => {
  const t = "2026-10-01T10:00:00Z";
  const chain = [{ sha: sha(1), date: t, message: "Bug 1 - fix" }, revert(2, t, 1), revert(3, t, 2)];
  for (const commits of [chain, [...chain].reverse()]) {
    assert.deepEqual(landed(commits), new Map([[1, t]]));
    assert.deepEqual(backedOut(commits), new Map());
  }
});

test("notRelanded finds a backed-out part when the other parts are still in", () => {
  const land = (n, subject) => ({ sha: sha(n), date: `2026-10-01T10:00:0${n}Z`, message: subject });
  const back = (n, of, subject) => ({ sha: sha(n), date: `2026-10-01T12:00:0${n}Z`, message: `Revert "${subject}" for failures\n\nThis reverts commit ${sha(of)}.` });
  const p1 = "Bug 1 - (part 1) Add support. r=a,b";
  const p2 = "Bug 1 - (part 2) Migrate. r=a,b";
  const commits = [land(1, p1), land(2, p2), back(3, 2, p2)];
  assert.deepEqual(notRelanded(commits), new Map([[1, "2026-10-01T12:00:03Z"]]));
  // Relanded with new reviewers and a reland tag: nothing missing.
  const reland = { sha: sha(4), date: "2026-10-01T14:00:00Z", message: "Bug 1 - (part 2) Migrate (reland); r=c" };
  assert.deepEqual(notRelanded([...commits, reland]), new Map());
  // Relanding another part does not answer it.
  assert.deepEqual(notRelanded([...commits, { ...reland, message: p1 }]).has(1), true);
  // The older form quotes no subject, so any later landing answers it.
  assert.deepEqual(notRelanded([
    c("2026-10-01T10:00:00Z", "Bug 2 - fix"),
    c("2026-10-01T11:00:00Z", "Backed out changeset 0a1b2c (bug 2) for bustage"),
    c("2026-10-01T12:00:00Z", "Bug 2 - fix, take two"),
  ]), new Map());
});

test("notRelanded: a reland that bumps to a different commit hash still counts", () => {
  const bump = (h) => `Bug 5 - Update application-services version bump to ${h}. r=a`;
  const h1 = "6595879fa44226716e9edfd688c2bebed061ed12", h2 = "a88456db59206a095d6caf9b5189a1ea9b343815";
  const commits = [
    { sha: sha(1), date: "2026-10-01T12:00:00Z", message: bump(h1) },
    { sha: sha(2), date: "2026-10-01T13:00:00Z", message: `Revert "${bump(h1)}" as requested.` },
  ];
  assert.equal(notRelanded(commits).has(5), true);
  assert.equal(notRelanded([...commits, { sha: sha(3), date: "2026-10-01T14:00:00Z", message: bump(h2) }]).has(5), false);
});

test("notRelanded ignores a backed-out Lando formatting commit", () => {
  const fmt = "Bug 7: apply code formatting via Lando";
  const commits = [
    { sha: sha(1), date: "2026-10-01T12:00:00Z", message: "Bug 7 - Part 1. r=a" },
    { sha: sha(2), date: "2026-10-01T12:01:00Z", message: fmt },
    { sha: sha(3), date: "2026-10-01T12:30:00Z", message: `Revert "${fmt}" for causing build bustages failure` },
  ];
  assert.equal(notRelanded(commits).has(7), false);
  // A real patch backed out the same way still counts.
  commits.push({ sha: sha(4), date: "2026-10-01T13:00:00Z", message: 'Revert "Bug 7 - Part 1. r=a" for bustage' });
  assert.equal(notRelanded(commits).has(7), true);
});

test("notRelanded: a stack backed out in one commit is answered by any landing of each bug", () => {
  const out = notRelanded([
    c("2026-10-01T10:00:00Z", "Bug 1 - Count resumptions. r=a"),
    c("2026-10-01T10:00:01Z", "Bug 2 - Delete tokens. r=a"),
    c("2026-10-01T10:00:02Z", "Bug 3 - Clear tokens. r=a"),
    c("2026-10-01T11:00:00Z", 'Revert "Bug 1, Bug 2, Bug 3 - Count resumptions. r=a" for failures'),
    c("2026-10-01T12:00:00Z", "Bug 1 - Count resumptions. r=a"),
    c("2026-10-01T12:00:01Z", "Bug 2 - Delete tokens. r=a"),
  ]);
  assert.deepEqual(out, new Map([[3, "2026-10-01T11:00:00Z"]]));
});
