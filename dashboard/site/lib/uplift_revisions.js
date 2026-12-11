// Open Phabricator revisions for a branch whose uplift is missing or denied.
//
// A revision for Beta, Release or an ESR waits on its bug's approval flag
// (approval-mozilla-beta and so on), which lives on the revision's attachment
// in Bugzilla. Without one, "Uplift requested" never shows the revision, so the
// uplift is a decision nobody knows is waiting. With the flag denied, the
// revision should not be in progress at all. An approved revision still open
// on a bug already fixed on the branch is a leftover, usually one that landed,
// was backed out and was replaced by another revision, and was never abandoned.
//
// Phabricator knows which branch a revision targets; only Bugzilla has the
// flags. Bugzilla's own revision list hides the branch of every security
// revision, so the revisions come from Phabricator, as the reader.

import * as bugzilla from "./bugzilla.js";
import { cache } from "./http.js";
import { openRevisions, pendingAiConflicts, revisionRepositories } from "./phabricator.js";

// Table columns this check adds; they come from Phabricator, not Bugzilla.
export const REVISION_COLUMNS = ["revision", "revision_status", "revision_changed", "problem"];

export class UpliftRevisions {
  options = null;

  constructor(channel) {
    this.repo = `firefox-${channel.key}`; // firefox-beta, firefox-esr140
    this.flag = channel.approvalFlag;
    this.statusField = channel.statusField;
  }

  parse() {
    return {};
  }

  lines() {
    return [
      `open revisions (needs review, accepted, needs revision) in Phabricator's ${this.repo} repository`,
      `then: each one's ${this.flag} flag, on its revision attachment in Bugzilla`,
      "shows: no uplift request, uplift denied, approved but the bug is already fixed on this branch, " +
        "a request for another branch, no bug linked, or a bug hidden from your account",
    ];
  }

  // [rows, extra result fields]. One row per revision with a problem.
  async fetch(fields, key, opts, fresh, phabToken) {
    const revisions = await cache.getOrRun(["phab-open", this.repo, phabToken],
      () => openRevisions(this.repo, phabToken), undefined, fresh);
    const ids = [...new Set(revisions.map((r) => r.bug).filter(Boolean))];
    // A search by id leaves out bugs this key can't see, rather than failing.
    const bugFields = fields.filter((f) => !REVISION_COLUMNS.includes(f));
    const bugs = new Map((ids.length ? await bugzilla.byIds(ids, bugFields, key) : []).map((b) => [b.id, b]));
    const attachments = bugs.size ? await bugzilla.attachments([...bugs.keys()], key) : new Map();

    const rows = [];
    for (const rev of revisions) {
      const problem = this.problem(rev, bugs, attachments);
      if (!problem) continue;
      const bug = bugs.get(rev.bug) ?? { id: rev.bug, summary: rev.bug ? "" : rev.title };
      rows.push({ ...bug, revision: `D${rev.id}`, revision_status: rev.status, revision_changed: rev.changed, problem });
    }
    return [rows, { candidates: revisions.length, lines: this.lines() }];
  }

  problem(rev, bugs, attachments) {
    if (!rev.bug) return "no bug linked";
    if (!bugs.has(rev.bug)) return "bug hidden from your account";
    const attachment = (attachments.get(rev.bug) ?? [])
      .find((a) => a.file_name === `phabricator-D${rev.id}-url.txt`);
    if (!attachment) return "revision not attached to its bug";
    const approvals = attachment.flags.filter((f) => f.name.startsWith("approval-mozilla-"));
    const mine = approvals.filter((f) => f.name === this.flag).map((f) => f.status);
    if (mine.includes("+") && ["fixed", "verified"].includes(bugs.get(rev.bug)[this.statusField])) {
      return "approved, but bug already fixed on this branch";
    }
    if (mine.includes("?") || mine.includes("+")) return null; // requested, or approved and waiting to land: fine
    if (mine.includes("-")) return "uplift denied";
    if (approvals.length) return `requested for ${approvals.map((f) => f.name.replace("approval-mozilla-", "")).join(", ")} instead`;
    return "no uplift request";
  }
}

// The revision id an attachment points at (phabricator-D123-url.txt), or NaN.
const revisionId = (a) => Number(/^phabricator-D(\d+)-url\.txt$/.exec(a.file_name)?.[1]);

// The revisions carrying a pending `flag` request (approval-mozilla-esr153?)
// per bug: Map bug id -> revision ids. Only the attachment with the flag
// counts, so a bug's Beta uplift and ESR uplift are told apart.
export function requestedRevisions(attachments, flag) {
  const out = new Map();
  for (const [bug, atts] of attachments) {
    const ids = atts
      .filter((a) => !a.is_obsolete && a.flags.some((f) => f.name === flag && f.status === "?"))
      .map(revisionId)
      .filter(Boolean);
    if (ids.length) out.set(bug, ids);
  }
  return out;
}

// Repositories that only ever take uplifts. A revision anywhere else (autoland,
// main) is the bug's patch for the tree it lands in first.
const UPLIFT_REPO = /^firefox-(beta|release|esr\d+)$/;

// The attachments of these bugs, fetched once for the AI conflict check and
// the ESR-only filter, which read the same list. `fresh` refetches.
const attachmentsOf = (bugIds, key, fresh = false) =>
  cache.getOrRun(["attachments", key, bugIds], () => bugzilla.attachments(bugIds, key), undefined, fresh);

// The Phabricator revision ids attached to each bug: Map bug id -> [ids].
export function attachedRevisions(attachments) {
  return new Map([...attachments].map(([bug, atts]) => [bug, atts.map(revisionId).filter(Boolean)]));
}

// Bugs whose every revision, open, landed or abandoned, targets an uplift
// repository, so the patch will never land on main. A revision whose
// repository cannot be read counts as a main patch, and a bug with no
// revisions is not listed.
export async function esrOnlyBugs(bugIds, key, token, fresh = false) {
  const revisions = attachedRevisions(bugIds.length ? await attachmentsOf(bugIds, key, fresh) : new Map());
  return onlyUpliftRepos(revisions, await revisionRepositories([...new Set([...revisions.values()].flat())], token));
}

// revisions: bug -> revision ids; repos: revision id -> repository short name.
export function onlyUpliftRepos(revisions, repos) {
  return new Set([...revisions]
    .filter(([, ids]) => ids.length && ids.every((id) => UPLIFT_REPO.test(repos.get(id) ?? "")))
    .map(([bug]) => bug));
}

// Per bug, the revisions awaiting approval of an AI merge conflict resolution
// in its requested revisions' stacks: Map bug id -> "D1, D2". A pending
// revision below in the stack can belong to another bug. Bugs with none are left out.
export async function aiConflicts(bugIds, flag, key, token, fresh = false) {
  const requested = requestedRevisions(bugIds.length ? await attachmentsOf(bugIds, key, fresh) : new Map(), flag);
  const pending = await pendingAiConflicts([...new Set([...requested.values()].flat())], token);
  const out = new Map();
  for (const [bug, ids] of requested) {
    const mine = [...new Set(ids.flatMap((id) => pending.get(id) ?? []))].sort((a, b) => a - b);
    if (mine.length) out.set(bug, mine.map((id) => `D${id}`).join(", "));
  }
  return out;
}
