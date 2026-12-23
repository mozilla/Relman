// Crash counts and top signatures from Socorro.
//
// Socorro is asked about the train version's line. It rejects
// relative dates, so the window start is an absolute timestamp.

import { CRASH_TOP_SIGNATURES, CRASH_WINDOW_DAYS, KNOWN_TOP_CRASHES, NIGHTLY_BUILD_SIGNATURES, TOP_CRASH_MIN_INSTALLS } from "./config.js";
import { SourceError, cache, getJson } from "./http.js";

const SUPERSEARCH = "https://crash-stats.mozilla.org/api/SuperSearch/";
const BUGS = "https://crash-stats.mozilla.org/api/Bugs/";
const BUILDHUB = "https://buildhub.moz.tools/api/search";
const SITE = "https://crash-stats.mozilla.org";

const products = (c) => (c.isEsr ? ["Firefox"] : ["Firefox", "Fenix"]);

// Is `version` a build of the line channel `c` is on?
//
// The line comes from the train version, so a release that is about to ship
// is already the one queried. The window covers the whole line rather than
// one string: every beta of the version (158.0b3, 158.0b4), a release and
// its dot releases (157.0, 157.0.1). The train API has no ESR minor, so an
// ESR uses the shipping build's dot line (115.42.0esr, 115.42.1esr) and old
// builds that never updated are excluded.
export function inSeries(c, version) {
  const major = String(c.version);
  if (c.kind === "nightly") return version === `${major}.0a1`;
  if (c.kind === "beta") return version.startsWith(`${major}.0b`);
  const parts = version.replace(/esr$/, "").split(".");
  if (!parts.every((p) => /^\d+$/.test(p)) || version.endsWith("esr") !== (c.kind === "esr")) return false;
  if (c.kind === "release") return parts[0] === major;
  const [, minor] = (c.shipping ?? "").split(".");
  return parts[0] === major && (minor === undefined || parts[1] === minor);
}

async function product(c, name, since) {
  const base = [["product", name], ["date", `>=${since}`], ["release_channel", c.kind]];
  const facets = await getJson(SUPERSEARCH, { params: [...base,
    ["_results_number", "0"], ["_facets", "version"], ["_facets_size", "200"]] });
  const versions = (facets.facets.version ?? []).map((f) => f.term)
    .filter((v) => inSeries(c, v)).sort().reverse();
  if (!versions.length) return { product: name, versions: [], total: 0, signatures: [], search_url: null };
  const params = [...base, ...versions.map((v) => ["version", v])];
  const data = await getJson(SUPERSEARCH, { params: [...params,
    ["_results_number", "0"], ["_facets", "signature"], ["_facets_size", String(CRASH_TOP_SIGNATURES)]] });
  const sigBase = [["product", name], ["date", `>=${since}`], ...versions.map((v) => ["version", v])];
  return {
    product: name,
    versions,
    total: data.total,
    signatures: (data.facets.signature ?? []).map((s) => ({
      signature: s.term,
      count: s.count,
      url: `${SITE}/signature/?${new URLSearchParams([["signature", s.term], ...sigBase])}`,
    })),
    search_url: `${SITE}/search/?${new URLSearchParams([...params, ["_facets", "signature"]])}`,
  };
}

// A signature is a "top crash" when it is over 10 crashes and over 10% of its
// build's, from at least TOP_CRASH_MIN_INSTALLS installs. `installs` is null
// when Socorro gave no count, which leaves the install test out.
export const isTopCrash = (count, total, installs = null) =>
  count > 10 && count / total > 0.1 && (installs === null || installs >= TOP_CRASH_MIN_INSTALLS);

const ymd = (ms) => new Date(ms).toISOString().slice(0, 10).replaceAll("-", "");

// The ids of the latest two Nightly builds, newest first. Two ship a day, so
// they come from today and yesterday. Buildhub lists the official builds only.
async function latestNightlyBuilds() {
  const r = await getJson(BUILDHUB, { json: {
    size: 0,
    query: { bool: { must: [
      { match: { "source.product": "firefox" } },
      { match: { "target.locale": "en-US" } },
      { match: { "target.channel": "nightly" } },
      { regexp: { "build.id": `(${ymd(Date.now())}|${ymd(Date.now() - 86_400_000)}).*` } },
    ] } },
    aggs: { builds: { terms: { field: "build.id", size: 2, order: { _key: "desc" } } } },
  } });
  return r.aggregations.builds.buckets.map((b) => b.key);
}

// The latest two Android Nightly builds that have crash reports, newest first.
// Buildhub does not list Android builds, so they come from Socorro itself; a
// build nobody has crashed on yet is not there. Facets sort by count, so the
// whole list is fetched and sorted here.
async function latestAndroidBuilds(c) {
  const since = new Date(Date.now() - 3 * 86_400_000).toISOString().slice(0, 10);
  const r = await getJson(SUPERSEARCH, { params: [["product", "Fenix"], ["release_channel", "nightly"],
    ["version", `${c.version}.0a1`], ["date", `>=${since}`],
    ["_results_number", "0"], ["_facets", "build_id"], ["_facets_size", "200"]] });
  return r.facets.build_id.map((f) => f.term).sort((a, b) => b - a).slice(0, 2);
}

const installs = (s) => s.facets?.cardinality_install_time?.value ?? null;

// One build's crashes: its total and top signatures, each with its share of
// the build's crashes, its distinct installs and the latest bug Socorro knows for it.
async function nightlyBuild(buildId, product) {
  const data = await getJson(SUPERSEARCH, { params: [["product", product], ["build_id", buildId],
    ["_results_number", "0"], ["_facets", "signature"], ["_facets_size", String(NIGHTLY_BUILD_SIGNATURES)],
    ["_aggs.signature", "_cardinality.install_time"]] });
  const sigs = data.facets.signature ?? [];
  // Only signatures worth a bug are looked up; a failed lookup just leaves out the bug links.
  const worth = sigs.filter((s) => s.count > 10 && !KNOWN_TOP_CRASHES.includes(s.term)).map((s) => s.term);
  const bugs = new Map();
  if (worth.length) {
    try {
      for (const h of (await getJson(BUGS, { params: worth.map((s) => ["signatures", s]) })).hits) {
        bugs.set(h.signature, Math.max(bugs.get(h.signature) ?? 0, h.id));
      }
    } catch {}
  }
  return {
    buildId: String(buildId),
    date: `${String(buildId).slice(0, 4)}-${String(buildId).slice(4, 6)}-${String(buildId).slice(6, 8)}`,
    total: data.total,
    signatures: sigs.map((s) => ({
      signature: s.term,
      count: s.count,
      share: data.total ? s.count / data.total : 0,
      installs: installs(s),
      known: KNOWN_TOP_CRASHES.includes(s.term),
      top: !KNOWN_TOP_CRASHES.includes(s.term) && isTopCrash(s.count, data.total, installs(s)),
      // Big enough to be a top crash, but from too few installs.
      fewInstalls: !KNOWN_TOP_CRASHES.includes(s.term) && isTopCrash(s.count, data.total) && !isTopCrash(s.count, data.total, installs(s)),
      bug: bugs.get(s.term) ?? null,
      url: `${SITE}/signature/?${new URLSearchParams([["signature", s.term], ["build_id", buildId]])}`,
    })),
  };
}

// Nightly ships two builds a day: the latest two, one by one, shown above the
// series-wide numbers from forChannel. `product` is Firefox or Fenix.
export async function latestBuilds(c, product = "Firefox") {
  const out = { channel: c.key, label: `${c.label}${product === "Fenix" ? " Android" : ""}`, series: c.version };
  try {
    const ids = await cache.getOrRun(["nightly-builds", product, ymd(Date.now())],
      () => (product === "Fenix" ? latestAndroidBuilds(c) : latestNightlyBuilds()), 5 * 60_000);
    const builds = await Promise.all(ids.map((id) =>
      cache.getOrRun(["nightly-build", product, id], () => nightlyBuild(id, product), 5 * 60_000)));
    return { ...out, state: "ok", builds };
  } catch (e) {
    if (e instanceof SourceError || e instanceof TypeError) return { ...out, state: "error", message: e.message };
    throw e;
  }
}

export async function forChannel(c) {
  const days = CRASH_WINDOW_DAYS[c.kind];
  const out = { channel: c.key, label: c.label, series: c.version, days };
  const start = new Date(Date.now() - days * 86_400_000);
  start.setUTCMinutes(0, 0, 0);
  const since = start.toISOString().replace(/\.\d{3}Z$/, "+00:00");

  const one = async (name) => {
    try {
      const r = await cache.getOrRun(["crash", name, c.kind, c.version, c.shipping, since], () => product(c, name, since));
      return { ...r, state: "ok" };
    } catch (e) {
      if (e instanceof SourceError || e instanceof TypeError) return { product: name, state: "error", message: e.message };
      throw e;
    }
  };
  return { ...out, state: "ok", since, products: await Promise.all(products(c).map(one)) };
}
