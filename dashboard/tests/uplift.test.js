// Open uplift revisions: Phabricator calls and how each revision is classified.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { cache } from "../site/lib/http.js";
import * as phabricator from "../site/lib/phabricator.js";
import { UpliftRevisions, aiConflicts, attachedRevisions, esrOnlyBugs, onlyUpliftRepos, requestedRevisions } from "../site/lib/uplift_revisions.js";

const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; cache.clear(); });
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

test("Phabricator calls carry the token in the body only, and refuse redirects", async () => {
  let seen;
  globalThis.fetch = async (url, init) => { seen = { url, init }; return json({ result: { userName: "me" } }); };
  await phabricator.whoami("api-secret");
  assert.equal(seen.url, "https://phabricator.services.mozilla.com/api/user.whoami");
  assert.equal(seen.init.method, "POST");
  assert.equal(seen.init.redirect, "error");
  assert.ok(!seen.url.includes("api-secret"));
  assert.equal(JSON.parse(new URLSearchParams(seen.init.body).get("params")).__conduit__.token, "api-secret");
});

test("a refused token is told apart from an outage", async () => {
  globalThis.fetch = async () => json({ error_code: "ERR-INVALID-AUTH", error_info: "API token not valid." });
  const e = await phabricator.whoami("bad").catch((x) => x);
  assert.ok(phabricator.rejected(e));
  assert.ok(!phabricator.rejected(new Error("network down")));
});

test("open revisions are read across every page", async () => {
  const pages = [
    { data: [{ id: 1, fields: { title: "a", status: { value: "accepted" }, "bugzilla.bug-id": "11", dateModified: 1754870400 } }], cursor: { after: "x" } },
    { data: [{ id: 2, fields: { title: "b", status: { value: "needs-review" }, "bugzilla.bug-id": null, dateModified: 1759795200 } }], cursor: { after: null } },
  ];
  globalThis.fetch = async (url) => (url.endsWith("diffusion.repository.search")
    ? json({ result: { data: [{ phid: "PHID-REPO-x" }] } })
    : json({ result: pages.shift() }));
  assert.deepEqual(await phabricator.openRevisions("firefox-esr140", "t"), [
    { id: 1, title: "a", status: "accepted", bug: 11, changed: "2025-08-11T00:00:00Z" },
    { id: 2, title: "b", status: "needs-review", bug: null, changed: "2025-10-07T00:00:00Z" },
  ]);
});

test("each revision gets the problem its flags show", () => {
  const src = new UpliftRevisions({ key: "esr140", approvalFlag: "approval-mozilla-esr140", statusField: "cf_status_firefox_esr140" });
  const att = (rev, ...flags) => ({ file_name: `phabricator-D${rev}-url.txt`, flags: flags.map(([name, status]) => ({ name, status })) });
  const bugs = new Map([[1, {}], [2, {}], [3, {}], [4, {}], [5, {}], [6, {}],
    [7, { cf_status_firefox_esr140: "verified" }], [8, { cf_status_firefox_esr140: "fixed" }], [9, { cf_status_firefox_esr140: "affected" }]]);
  const attachments = new Map([
    [1, [att(10)]],
    [2, [att(20, ["approval-mozilla-esr140", "-"])]],
    [3, [att(30, ["approval-mozilla-esr153", "?"])]],
    [4, [att(40, ["approval-mozilla-esr140", "?"])]],
    [5, [att(50, ["approval-mozilla-esr140", "+"])]],
    [6, [att(99)]],
    [7, [att(71, ["approval-mozilla-esr140", "+"])]],
    [8, [att(81, ["approval-mozilla-esr140", "+"])]],
    [9, [att(91, ["approval-mozilla-esr140", "+"])]],
  ]);
  const problem = (id, bug) => src.problem({ id, bug }, bugs, attachments);
  assert.equal(problem(10, 1), "no uplift request");
  assert.equal(problem(20, 2), "uplift denied");
  assert.equal(problem(30, 3), "requested for esr153 instead");
  assert.equal(problem(40, 4), null);
  assert.equal(problem(50, 5), null);
  assert.equal(problem(60, 6), "revision not attached to its bug");
  assert.equal(problem(70, null), "no bug linked");
  assert.equal(problem(80, 999), "bug hidden from your account");
  // An approved revision left open after the bug was fixed on the branch (backed out and replaced).
  assert.equal(problem(71, 7), "approved, but bug already fixed on this branch");
  assert.equal(problem(81, 8), "approved, but bug already fixed on this branch");
  assert.equal(problem(91, 9), null); // approved and waiting to land
});

test("an uplift awaits AI conflict approval through its requested revision or an open one below it in the stack", async () => {
  const att = (rev, flag, status = "?", is_obsolete = false) =>
    ({ file_name: `phabricator-D${rev}-url.txt`, is_obsolete, flags: [{ name: flag, status }] });
  const esr = "approval-mozilla-esr153";
  const bugs = {
    1: [att(10, esr)], // pending merge conflict: shown
    2: [att(20, "approval-mozilla-beta")], // pending, but on the Beta request, not this one
    3: [att(30, esr)], // approved
    4: [att(40, esr)], // lapsed: a newer diff since
    5: [att(50, esr)], // pending, but an AI edit, not a conflict
    6: [att(60, esr, "+")], // already approved for uplift
    7: [att(70, esr, "?", true)], // obsolete attachment
    8: [att(80, esr), att(81, esr)], // a stack, both requested and pending
    9: [att(90, esr)], // clear tip; D91 below it (another bug's) is pending, D92 below that landed
  };
  // id -> [status, ai status, ai kind, parent ids]
  const revs = {
    10: ["needs-review", "pending", "merge-conflict"], 20: ["needs-review", "pending", "merge-conflict"],
    30: ["needs-review", "approved", "merge-conflict"], 40: ["needs-review", "lapsed", "merge-conflict"],
    50: ["needs-review", "pending", "requested-edit"], 60: ["accepted", "pending", "merge-conflict"],
    70: ["needs-review", "pending", "merge-conflict"], 80: ["needs-review", "pending", "merge-conflict", [81]],
    81: ["needs-review", "pending", "merge-conflict"], 90: ["needs-review", "none", null, [91]],
    91: ["needs-review", "pending", "merge-conflict", [92]], 92: ["published", "pending", "merge-conflict", [93]],
    93: ["needs-review", "pending", "merge-conflict"], // under a landed revision: not reached
  };
  const row = (id) => ({ id, phid: `P${id}`, fields: { status: { value: revs[id][0] }, aiChange: { status: revs[id][1], kind: revs[id][2] } } });
  const asked = [];
  globalThis.fetch = async (url, init) => {
    if (url.includes("bugzilla")) return json({ bugs });
    const params = JSON.parse(new URLSearchParams(init.body).get("params"));
    const page = (data) => json({ result: { data, cursor: { after: null } } });
    if (url.endsWith("edge.search")) {
      return page(params.sourcePHIDs.flatMap((p) => (revs[p.slice(1)][3] ?? [])
        .map((parent) => ({ sourcePHID: p, edgeType: "revision.parent", destinationPHID: `P${parent}` }))));
    }
    const ids = params.constraints.ids ?? params.constraints.phids.map((p) => Number(p.slice(1)));
    asked.push(...ids);
    return page(ids.map(row));
  };
  const found = await aiConflicts([1, 2, 3, 4, 5, 6, 7, 8, 9], esr, "key", "token");
  assert.deepEqual([...found], [[1, "D10"], [8, "D80, D81"], [9, "D91"]]);
  assert.ok(!asked.includes(20) && !asked.includes(60) && !asked.includes(70), "other requests aren't looked up");
  assert.ok(!asked.includes(93), "the walk stops at a landed revision");
  assert.deepEqual([...requestedRevisions(new Map([[99, []]]), esr)], []);
});

test("a bug is ESR-only when every revision targets an uplift repository", () => {
  const revisions = attachedRevisions(new Map([
    [1, [{ file_name: "phabricator-D10-url.txt" }]],
    [2, [{ file_name: "phabricator-D20-url.txt" }, { file_name: "phabricator-D21-url.txt" }]],
    [3, [{ file_name: "phabricator-D30-url.txt" }]],
    [4, [{ file_name: "notes.txt" }]],
    [5, [{ file_name: "phabricator-D50-url.txt" }]],
  ]));
  const repos = new Map([[10, "firefox-esr153"], [20, "firefox-autoland"], [21, "firefox-esr153"], [30, "firefox-beta"], [50, ""]]);
  // Bug 2 also has an autoland patch, 4 has no revision, 5's repository is unreadable.
  assert.deepEqual([...onlyUpliftRepos(revisions, repos)].sort(), [1, 3]);
});

test("loadPhabricator fills in the AI conflict column and ESR-only filter after the row loads", async () => {
  const { loadPhabricator } = await import("../site/lib/runner.js");
  const check = { aiConflict: true, channel: { approvalFlag: "approval-mozilla-esr153" }, filters: [{ derived: undefined }, { derived: "esr_only" }] };
  const result = { state: "ok", bugs: [{ id: 1, filters: [true, false], flags: { ai_conflict: "loading…" } }] };
  await loadPhabricator(check, result, "key", "");
  assert.equal(result.ai_conflict, "no_token");
  assert.equal(result.esr_only, "no_token");
  assert.equal(result.bugs[0].flags.ai_conflict, "no token");
  assert.deepEqual(result.bugs[0].filters, [true, false]); // the Bugzilla-based filter is untouched
  // Runs once per result, and rows without either are left alone.
  assert.equal(loadPhabricator(check, result, "key", ""), result.phabricator);
  const other = { state: "ok", bugs: [] };
  await loadPhabricator({ filters: [] }, other, "key", "tok");
  assert.equal(other.esr_only, undefined);
  assert.equal(other.ai_conflict, undefined);
});

test("the ESR-only lookup reuses the attachments the AI conflict check fetched", async () => {
  let attachmentRequests = 0;
  globalThis.fetch = async (url, init) => {
    if (url.includes("bugzilla")) {
      attachmentRequests++;
      return json({ bugs: { 1: [{ file_name: "phabricator-D10-url.txt", is_obsolete: 0, flags: [] }] } });
    }
    const params = JSON.parse(new URLSearchParams(init.body).get("params"));
    const page = (data) => json({ result: { data, cursor: { after: null } } });
    if (url.endsWith("differential.revision.search")) {
      return page([{ id: 10, phid: "P10", fields: { status: { value: "needs-review" }, repositoryPHID: "R1" } }]);
    }
    if (url.endsWith("diffusion.repository.search")) return page([{ phid: "R1", fields: { shortName: "firefox-esr153" } }]);
    return page([]);
  };
  await aiConflicts([1], "approval-mozilla-esr153", "key", "token");
  assert.deepEqual([...await esrOnlyBugs([1], "key", "token")], [1]);
  assert.equal(attachmentRequests, 1);
});
