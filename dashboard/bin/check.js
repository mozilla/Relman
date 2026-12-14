#!/usr/bin/env node
// Run one dashboard check from the command line, with the same code the page
// runs, so a skill (or a person) gets exactly the bugs the dashboard shows.
//
//   node dashboard/bin/check.js --list
//   node dashboard/bin/check.js nightly.relnote-nightly-plus
//   node dashboard/bin/check.js nightly.relnote-nightly-plus --json
//   node dashboard/bin/check.js beta.sec-open-on-main --opt days=7
//
// Uses $BUGZILLA_API_KEY, or else ~/.config/bugzilla/api-key (the Relman
// convention) or ~/.config/bugzilla-api-key; without a key, hidden bugs are
// not returned and checks that need a key report needs_key. Checks that read Phabricator
// use $PHABRICATOR_API_TOKEN, and report needs_phab without it. Exits 1
// unless the check ran.

import { readFileSync } from "node:fs";
import { homedir } from "node:os";

import * as catalogue from "../site/lib/catalogue.js";
import * as runner from "../site/lib/runner.js";
import * as versions from "../site/lib/versions.js";

const args = process.argv.slice(2);
const json = args.includes("--json");
const opts = {};
args.forEach((a, i) => {
  if (a === "--opt") {
    const [name, ...value] = (args[i + 1] ?? "").split("=");
    opts[name] = value.join("=");
  }
});
const id = args.find((a, i) => !a.startsWith("--") && args[i - 1] !== "--opt");

const releases = await versions.load();
const checks = catalogue.allChecks(releases);

if (args.includes("--list") || !id) {
  for (const c of checks.values()) console.log(`${c.id}\t${c.title}`);
  process.exit(id || args.includes("--list") ? 0 : 1);
}

const check = checks.get(id);
if (!check) {
  console.error(`no check ${id}; --list shows them all`);
  process.exit(1);
}

const keyFile = () => {
  for (const f of [".config/bugzilla/api-key", ".config/bugzilla-api-key"]) {
    try { const k = readFileSync(`${homedir()}/${f}`, "utf8").trim(); if (k) return k; } catch {}
  }
  return "";
};
const key = process.env.BUGZILLA_API_KEY?.trim() || keyFile();
const phabToken = process.env.PHABRICATOR_API_TOKEN || "";
const result = await runner.run(check, key, opts, { phabToken });
// The page fills these in after the row shows; a script wants them before it reads the result.
await runner.loadPhabricator(check, result, key, phabToken);
const out = {
  id: check.id,
  title: check.title,
  channel: check.channel?.label ?? null,
  key_used: Boolean(key),
  lines: result.lines ?? check.lines(),
  query_url: check.queryUrl,
  filters: check.filters.map((f) => f.label),
  ...result,
};

if (json) {
  console.log(JSON.stringify(out, null, 1));
} else {
  console.log(`${out.title}${out.channel ? ` (${out.channel})` : ""}: ${out.state}${out.count != null ? `, ${out.count} bugs` : ""}`);
  if (out.message) console.log(out.message);
  if (!key) console.log("No $BUGZILLA_API_KEY, ~/.config/bugzilla/api-key or ~/.config/bugzilla-api-key: bugs hidden from anonymous users are not included.");
  for (const b of out.bugs ?? []) {
    const flags = Object.entries(b.flags).map(([k, v]) => `${k}=${v}`).join(" ");
    console.log(`${b.id}${b.security ? " [security]" : ""}\t${b.status} ${b.resolution}\t${b.summary}\t${flags}`);
  }
}
process.exit(result.state === "ok" ? 0 : 1);
