// Phabricator's API (Conduit). Every call runs as the reader's own API token,
// sent straight from this page to phabricator.services.mozilla.com; Conduit
// has no anonymous access, even to public revisions.

import { RELEASES_CACHE_MS } from "./config.js";
import { SourceError, cache, get } from "./http.js";

const API = "https://phabricator.services.mozilla.com/api";
// Revisions still in progress. Landed ("published") and abandoned ones are left out.
const OPEN = ["needs-review", "accepted", "needs-revision"];

export const revisionUrl = (id) => `https://phabricator.services.mozilla.com/D${id}`;

async function call(method, params, token) {
  // A plain form POST, so the browser sends it without a CORS preflight. Never
  // follow a redirect: it would carry the token to wherever it points.
  const r = await get(`${API}/${method}`, {
    form: { params: JSON.stringify({ ...params, __conduit__: { token } }), output: "json" },
    redirect: "error",
  });
  let body;
  try {
    body = await r.json();
  } catch {
    throw new SourceError(`Phabricator answered HTTP ${r.status} with no JSON body`);
  }
  if (body.error_code) throw new SourceError(`Phabricator error ${body.error_code}: ${body.error_info}`, body.error_code);
  return body.result;
}

export const whoami = (token) => call("user.whoami", {}, token);

// A token Phabricator refused, as opposed to Phabricator being down.
export const rejected = (e) => typeof e.code === "string" && e.code.startsWith("ERR-INVALID");

// The repository's id, from its short name (firefox-beta, firefox-esr140).
function repositoryPhid(shortName, token) {
  return cache.getOrRun(["phab-repo", shortName], async () => {
    const [repo] = (await call("diffusion.repository.search", { constraints: { shortNames: [shortName] } }, token)).data;
    if (!repo) throw new SourceError(`Phabricator has no repository ${shortName}`);
    return repo.phid;
  }, RELEASES_CACHE_MS);
}

// Every open revision targeting the repository: [{ id, title, status, bug, changed }],
// where `changed` is when the revision itself last changed, as an ISO time.
export async function openRevisions(shortName, token) {
  const phid = await repositoryPhid(shortName, token);
  const out = [];
  let after = null;
  do {
    const page = await call("differential.revision.search", {
      constraints: { repositoryPHIDs: [phid], statuses: OPEN }, limit: 100, ...(after ? { after } : {}),
    }, token);
    for (const r of page.data) {
      const f = r.fields;
      out.push({
        id: r.id, title: f.title, status: f.status.value, bug: Number(f["bugzilla.bug-id"]) || null,
        changed: new Date(f.dateModified * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"),
      });
    }
    after = page.cursor.after;
  } while (after);
  return out;
}

// Every row of a paged search.
async function searchAll(method, params, token) {
  const out = [];
  let after = null;
  do {
    const page = await call(method, { ...params, limit: 100, ...(after ? { after } : {}) }, token);
    out.push(...page.data);
    after = page.cursor.after;
  } while (after);
  return out;
}

// Revisions by id or phid, 100 at a time.
async function revisionsBy(key, values, token) {
  const out = [];
  for (let i = 0; i < values.length; i += 100) {
    out.push(...await searchAll("differential.revision.search", { constraints: { [key]: values.slice(i, i + 100) } }, token));
  }
  return out;
}

// The short name of the repository each of these revisions targets
// (firefox-autoland, firefox-esr153): Map id -> name, "" when it has none.
export async function revisionRepositories(ids, token) {
  const revs = await revisionsBy("ids", ids, token);
  const phids = [...new Set(revs.map((r) => r.fields.repositoryPHID).filter(Boolean))];
  // A page of revisions names only a handful of repositories.
  const repos = phids.length ? await searchAll("diffusion.repository.search", { constraints: { phids } }, token) : [];
  const names = new Map(repos.map((r) => [r.phid, r.fields.shortName]));
  return new Map(revs.map((r) => [r.id, names.get(r.fields.repositoryPHID) ?? ""]));
}

// For each of these revision ids, the revisions awaiting approval of an AI
// merge conflict resolution, in itself or in any open revision below it in
// its stack: Map id -> [ids]. Lando lands a stack together, so a pending
// approval anywhere below blocks it, even on another bug's revision. Ids with
// none are left out. "lapsed" (a newer diff since) and "approved" need nothing.
export async function pendingAiConflicts(ids, token) {
  const revs = new Map(); // phid -> { id, open, pending }
  const add = (rows) => {
    for (const r of rows) {
      const ai = r.fields.aiChange;
      revs.set(r.phid, {
        id: r.id,
        open: OPEN.includes(r.fields.status.value),
        pending: ai?.status === "pending" && ai.kind === "merge-conflict",
      });
    }
  };
  const roots = await revisionsBy("ids", ids, token);
  add(roots);
  // Walk down the stacks; a landed or abandoned revision ends the walk.
  const parents = new Map(); // phid -> [parent phids]
  let frontier = roots.filter((r) => revs.get(r.phid).open).map((r) => r.phid);
  while (frontier.length) {
    const edges = [];
    for (let i = 0; i < frontier.length; i += 100) {
      edges.push(...await searchAll("edge.search", { sourcePHIDs: frontier.slice(i, i + 100), types: ["revision.parent"] }, token));
    }
    for (const e of edges) parents.set(e.sourcePHID, [...(parents.get(e.sourcePHID) ?? []), e.destinationPHID]);
    const unseen = [...new Set(edges.map((e) => e.destinationPHID))].filter((p) => !revs.has(p));
    add(unseen.length ? await revisionsBy("phids", unseen, token) : []);
    frontier = unseen.filter((p) => revs.get(p)?.open);
  }
  const out = new Map();
  for (const root of roots) {
    const pending = [];
    const seen = new Set();
    const todo = [root.phid];
    while (todo.length) {
      const phid = todo.pop();
      const rev = revs.get(phid);
      if (seen.has(phid) || !rev?.open) continue;
      seen.add(phid);
      if (rev.pending) pending.push(rev.id);
      todo.push(...(parents.get(phid) ?? []));
    }
    if (pending.length) out.set(root.id, pending.sort((a, b) => a - b));
  }
  return out;
}
