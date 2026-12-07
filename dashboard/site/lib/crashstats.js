// Crash counts and top signatures from Socorro.
//
// Socorro is asked about the train version's line. It rejects
// relative dates, so the window start is an absolute timestamp.

import { CRASH_TOP_SIGNATURES, CRASH_WINDOW_DAYS } from "./config.js";
import { SourceError, cache, getJson } from "./http.js";

const SUPERSEARCH = "https://crash-stats.mozilla.org/api/SuperSearch/";
const SITE = "https://crash-stats.mozilla.org";

const NO_RATE =
  "No crash rate: Socorro has crash counts but not usage hours, so " +
  "crashes per 1,000 hours cannot be derived from it. That number lives in telemetry.";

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

export async function forChannel(c) {
  const days = CRASH_WINDOW_DAYS[c.kind];
  const out = { channel: c.key, label: c.label, series: c.version, days, note: NO_RATE };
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
