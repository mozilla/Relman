// Commits on mozilla-firefox/firefox, from GitHub, and the bugs they name.
//
// The summary line of a landing starts with its bugs: "Bug 123 - ...",
// "Bug 123: ...", "Bug 123, Bug 456 - ...", sometimes behind a branch tag
// ("[ESR 115] Bug 123 - ...") or in brackets ("[Bug 123] ..."). A backout is
// a revert of one: 'Revert "Bug 123 - ..." for causing ...'. It names the same
// bug, and it is the opposite of a landing, so the two are told apart before
// anything counts. A backout names only the bugs it undoes: those leading the
// quoted subject of a revert, or those before "for" in the older form. The bug
// it was backed out "for causing" is not one of them. Reverting a backout
// relands it, so 'Revert "Revert "Bug 123 - ...""' is a landing.

import { GITHUB_REPO } from "./config.js";
import { SourceError, get } from "./http.js";

const LANDING = /^\s*(?:\[(?!bug)[^\]]*\]\s*)?\[?((?:bug\s*\d+\s*(?:,|&|and)?\s*)+)/i;
const BACKOUT = /^\s*(revert\b|back(ed|ing)?\s*out\b)/i;
const BUG = /\bbug\s*(\d+)/gi;
const REVERTS = /^This reverts commit ([0-9a-f]{40})/m;
const QUOTED = /^\s*revert\s+"(.*)"/i;

const bugsIn = (text) => [...text.matchAll(BUG)].map((m) => Number(m[1]));

// ["landing" | "backout" | null, bug numbers] for one commit message.
export function classify(message) {
  const line = message.split("\n", 1)[0];
  if (BACKOUT.test(line)) {
    const quoted = line.match(QUOTED);
    if (!quoted) return ["backout", bugsIn(line.split(/\sfor\s/i)[0])];
    const [kind, bugs] = classify(quoted[1]);
    return [kind === "backout" ? "landing" : "backout", bugs];
  }
  const m = line.match(LANDING);
  if (m) return ["landing", bugsIn(m[1])];
  return [null, []];
}

// Bugs with a landing in `commits` that has not been backed out, with the
// time of the latest such landing (a Map of bug -> ISO date).
//
// A git revert names the one commit it undoes ("This reverts commit <sha>."),
// so backing out one part of a multi-part bug leaves the other parts landed.
// A backout that names no sha (the older "Backed out changeset" form) undoes
// every earlier landing of its bugs. Reverting a revert restores the landing.
// `commits` may be in any order.
export function landed(commits) {
  const ordered = byDate(commits);
  const undone = undoneShas(ordered);
  const state = new Map(); // bug -> dates of its live landings
  for (const c of ordered) {
    if (undone.has(c.sha)) continue;
    const [kind, bugs] = classify(c.message);
    for (const b of bugs) {
      if (kind === "landing") state.set(b, [...(state.get(b) ?? []), c.date]);
      else if (kind === "backout" && !REVERTS.test(c.message)) state.delete(b);
    }
  }
  return new Map([...state].map(([b, dates]) => [b, dates.at(-1)]));
}

// Bugs named by a backout in `commits` that was not itself reverted, with the
// time of the latest one (a Map of bug -> ISO date). Whether the bug relanded
// is landed()'s to say.
export function backedOut(commits) {
  const ordered = byDate(commits);
  const undone = undoneShas(ordered);
  const out = new Map();
  for (const c of ordered) {
    if (undone.has(c.sha)) continue;
    const [kind, bugs] = classify(c.message);
    if (kind === "backout") for (const b of bugs) out.set(b, c.date);
  }
  return out;
}

// Bugs with a backed-out patch that never landed again, with the time of the
// latest such backout (a Map of bug -> ISO date). Unlike landed(), this is per
// patch: another part of the bug still being in does not hide it. A patch has
// landed again when a later landing of the bug has the same subject, ignoring
// reviewers, approvals, "reland", commit hashes (a version bump relanded at a
// newer revision), case and punctuation, so a reland under a
// reworded subject still counts as missing. A backout that quotes no subject
// (the older "Backed out changeset" form), or names several bugs (a stack
// backed out in one commit, which quotes only one patch's subject), is
// answered by any later landing of the bug. A backed-out Lando formatting
// commit is ignored.
export function notRelanded(commits) {
  const ordered = byDate(commits);
  const undone = undoneShas(ordered);
  const open = new Map(); // bug -> subject key (null: any) -> backout date
  for (const c of ordered) {
    if (undone.has(c.sha)) continue;
    const line = c.message.split("\n", 1)[0];
    const [kind, bugs] = classify(c.message);
    const original = innermostSubject(line);
    for (const b of bugs) {
      if (kind === "landing") {
        open.get(b)?.delete(subjectKey(original ?? line));
        open.get(b)?.delete(null);
      } else if (kind === "backout" && !(original !== null && subjectKey(original) === LANDO_FORMATTING)) {
        if (!open.has(b)) open.set(b, new Map());
        open.get(b).set(original === null || bugs.length > 1 ? null : subjectKey(original), c.date);
      }
    }
  }
  return new Map([...open].filter(([, m]) => m.size).map(([b, m]) => [b, [...m.values()].sort().at(-1)]));
}

// The landing subject inside 'Revert "..."', unwrapping reverts of reverts, or
// null when the line quotes none.
function innermostSubject(line) {
  let s = null;
  for (let m = line.match(QUOTED); m; m = m[1].match(QUOTED)) s = m[1];
  return s;
}

// Lando's automatic follow-up commit that reformats a landed stack. It is not
// a patch of its own, so backing it out leaves nothing missing.
const LANDO_FORMATTING = "apply code formatting via lando";

const subjectKey = (subject) => subject
  .replace(LANDING, "")
  .replace(/[\s,;.]+(?:r|sr|a)[=?].*$/i, "")
  .replace(/\breland(?:ed|ing)?\b/gi, "")
  .replace(/\b[0-9a-f]{12,40}\b/gi, "")
  .replace(/[^a-z0-9]+/gi, " ")
  .trim()
  .toLowerCase();

const byDate = (commits) => [...commits].sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0));

// Shas undone by a revert: those with a revert that was not itself undone.
// Follows the "This reverts commit" chain rather than dates, which can tie.
function undoneShas(commits) {
  const reverters = new Map(); // sha -> shas of the commits reverting it
  for (const c of commits) {
    const m = c.message.match(REVERTS);
    if (m) reverters.set(m[1], [...(reverters.get(m[1]) ?? []), c.sha]);
  }
  const memo = new Map();
  const isUndone = (sha) => {
    if (!memo.has(sha)) memo.set(sha, (reverters.get(sha) ?? []).some((r) => !isUndone(r)));
    return memo.get(sha);
  };
  return new Set([...reverters.keys()].filter(isUndone));
}

// Every commit on `branch` with a committer date at or after `since`.
//
// Throws rather than returning a partial list: every check built on this
// subtracts or adds bugs by what it finds, so a missing tail is a wrong answer.
export async function fetchCommits(branch, since, maxPages = 30) {
  const url = `https://api.github.com/repos/${GITHUB_REPO}/commits`;
  const out = [];
  for (let page = 1; page <= maxPages; page++) {
    const params = [["sha", branch], ["since", since], ["per_page", "100"], ["page", String(page)]];
    const r = await get(url, { params, headers: { Accept: "application/vnd.github+json" } });
    if (r.status !== 200) {
      const detail = await r.json().then((b) => b.message ?? "", () => "");
      throw new SourceError(`GitHub answered HTTP ${r.status} ${detail}`.trim());
    }
    for (const c of await r.json()) {
      out.push({ sha: c.sha, date: c.commit.committer.date, message: c.commit.message });
    }
    if (!(r.headers.get("link") ?? "").includes('rel="next"')) return out;
  }
  throw new SourceError(`more than ${maxPages * 100} commits on ${branch} since ${since}; history incomplete`);
}
