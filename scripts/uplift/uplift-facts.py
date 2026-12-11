#!/usr/bin/env python3
"""The mechanical facts the uplift-risk-review skill rates, as JSON, one record per bug.

What needs judgment or Phabricator stays in the skill: reading the uplift diff, deciding whether
churn is a dependency, finding test coverage, and the rating.

Per bug:
  bug          severity, keywords, status flags, regressed_by, regressions (open or not),
               depends_on (and whether each is missing from the branch)
  uplift       the attachments flagged approval-mozilla-<channel>?, each with its Phabricator
               revision, the main revision it was made from and its ai_change (an AI merge conflict
               resolution and whether it is approved); with --diffs DIR, the revision's raw diff
               (and for an AI resolution the diffs before and after it) written there, and any
               download that failed in read_errors;
               ai_pending_in_stack, the revisions awaiting AI conflict approval in its own revisions
               or below them in the stack. Phabricator is read with $PHABRICATOR_API_TOKEN or the
               ~/.arcrc token. The latest uplift form, parsed
  landings     the bug's commits on main that the branch doesn't have as ancestors, its uplifts
               on the branch, and its uplifts on any newer channel's branch
  pending      the main commits not on the branch yet, oldest first, with per-file line counts
  apply        those commits applied in order to the branch with `git merge-tree`
  lazy_missing each `lazy.<name>` an added JS line uses that neither the branch's file nor the
               patch declares (no getter key, defineLazyGetter or assignment), with the main commit
               that added the declaration; ESLint's mozilla/valid-lazy fails on these. Read from
               the uplift revisions' diffs when every one was downloaded (source "uplift"), else
               from the pending main commits (source "main"); no clean apply needed
  churn_before main commits to the same files, before the fix, that the branch doesn't have, each
               marked touches_fix_lines when it changed the lines the fix changes
  churn_after  later commits to the same files on main

Usage:
  uplift-facts.py beta                  # every bug in the dashboard's beta.uplift-requested
  uplift-facts.py esr115 2079560        # just these bugs
  uplift-facts.py release --no-fetch
  uplift-facts.py esr153 --diffs ~/tmp/uplift-esr153
"""

import argparse
import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "relnotes"))
import trainlib  # noqa: E402

# Bug attribution and backout detection follow scan-window.py, so the two tools agree on what a
# bug's landing is.
_spec = importlib.util.spec_from_file_location("scan_window", ROOT / "scripts/relnotes/scan-window.py")
scan_window = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan_window)
BUG_RE, REVERT_RE = scan_window.BUG_RE, scan_window.REVERT_RE

PART_RE = re.compile(r"\bPart\s+(\d+)\b", re.IGNORECASE)
REVERTS_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
REVISION_RE = re.compile(r"phabricator\.services\.mozilla\.com/(D\d+)")
FORM_FIELD_RE = re.compile(r"^- \*\*(.+?)\*\*:\s?(.*)$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")
LAZY_USE_RE = re.compile(r"\blazy\.([A-Za-z_$][\w$]*)")
JS_FILE_RE = re.compile(r"\.(m?js|jsx)$")
TRAILER_RE = re.compile(r"\s+(r|a|sr)=\S.*$")


def bugs_of(subject: str) -> list[str]:
    """Bugs a commit lands: the ones in its subject before the first " - "."""
    return BUG_RE.findall(subject.split(" - ", 1)[0])


def parse_form(text: str) -> dict:
    """An uplift request comment's `- **Field**: value` lines, continuation lines included."""
    form, key = {}, None
    for line in text.splitlines()[1:]:
        m = FORM_FIELD_RE.match(line)
        if m:
            key = m.group(1).rstrip("?").strip()
            form[key] = m.group(2).strip()
        elif key and line.strip():
            form[key] = f"{form[key]} {line.strip()}".strip()
    return form


def original_revisions(comments: list[dict]) -> dict[int, str]:
    """attachment id -> the main revision it was made from, from the comment that created it."""
    out = {}
    for c in comments:
        m = re.search(r"Created attachment (\d+)", c["text"])
        o = REVISION_RE.search(c["text"].split("Original Revision:", 1)[1]) if "Original Revision:" in c["text"] else None
        if m and o:
            out[int(m.group(1))] = o.group(1)
    return out


def latest_form(comments: list[dict], channel: str) -> dict | None:
    heading = f"### firefox-{channel} Uplift Approval Request"
    forms = [c for c in comments if c["text"].lstrip().startswith(heading)]
    if not forms:
        return None
    return {"comment": forms[-1]["count"], "count": len(forms), **parse_form(forms[-1]["text"].strip())}


def phab_token() -> str | None:
    """$PHABRICATOR_API_TOKEN, else the token moz-phab keeps in ~/.arcrc."""
    if os.environ.get("PHABRICATOR_API_TOKEN"):
        return os.environ["PHABRICATOR_API_TOKEN"]
    try:
        hosts = json.loads((Path.home() / ".arcrc").read_text())["hosts"]
    except (OSError, ValueError, KeyError):
        return None
    return next((v.get("token") for k, v in hosts.items() if "phabricator.services.mozilla.com" in k), None)


def conduit(method: str, params: dict, token: str):
    data = urllib.parse.urlencode({"params": json.dumps({**params, "__conduit__": {"token": token}}),
                                   "output": "json"}).encode()
    with urllib.request.urlopen(f"https://phabricator.services.mozilla.com/api/{method}", data, timeout=120) as r:
        body = json.load(r)
    if body.get("error_code"):
        raise RuntimeError(f"Phabricator {method}: {body.get('error_info')}")
    return body["result"]


def read_revisions(entries: list[dict], token: str, diffs: Path | None) -> None:
    """Adds ai_change to each entry, and with diffs, writes each revision's latest diff there, plus for
    an AI merge-conflict resolution the diff it started from and the one it wrote. Private revisions
    read fine with the user's token, where the moz MCP says "not found"."""
    ids = sorted({int(e["revision"][1:]) for e in entries})
    rows = {}
    for i in range(0, len(ids), 100):  # Conduit's page size limit
        rows |= {f"D{r['id']}": r["fields"] for r in conduit(
            "differential.revision.search", {"constraints": {"ids": ids[i:i + 100]}, "limit": 100}, token)["data"]}
    for e in entries:
        f = rows.get(e["revision"])
        if f is None:
            e["ai_change"] = "not visible to this token"
            continue
        ai = f.get("aiChange")
        e["ai_change"] = ai
        e["diff_id"] = int(f["diffID"])  # a string here, while aiChange's ids are numbers
        if diffs:
            wanted = {"diff_file": e["diff_id"]}
            if ai and ai.get("kind") == "merge-conflict":
                wanted |= {"base_diff_file": ai.get("baseDiffID"), "ai_diff_file": ai.get("changeDiffID")}
            for field, diff_id in wanted.items():
                if not diff_id:
                    continue
                path = diffs / f"{e['revision']}-{diff_id}.diff"
                try:
                    if not path.exists():
                        path.write_text(conduit("differential.getrawdiff", {"diffID": diff_id}, token))
                    e[field] = str(path)
                except (OSError, RuntimeError) as err:
                    e.setdefault("read_errors", []).append(f"{field}: {err}")


def channels() -> list[tuple[str, str]]:
    """(key, version) for beta, release and each ESR, from the dashboard."""
    js = ('const v=await import("./dashboard/site/lib/versions.js"); const r=await v.load(); '
          'console.log(JSON.stringify([r.beta, r.release, ...r.esrs].map(c=>[c.key, String(c.version)])))')
    out = subprocess.run(["node", "--input-type=module", "-e", js], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    return [tuple(c) for c in json.loads(out)]


def dashboard_check(channel: str, token: str | None) -> dict:
    """The dashboard's <channel>.uplift-requested. With a Phabricator token each bug's flags.ai_conflict
    lists the revisions awaiting AI conflict approval in its own revisions or below them in the stack."""
    env = {**os.environ, "PHABRICATOR_API_TOKEN": token} if token else None
    r = subprocess.run(["node", "dashboard/bin/check.js", f"{channel}.uplift-requested", "--json"],
                       cwd=ROOT, capture_output=True, text=True, env=env)
    return json.loads(r.stdout)


class Tree:
    def __init__(self, repo: Path, remote: str):
        self.repo, self.remote = repo, remote

    def git(self, *args: str) -> str:
        return trainlib.git(self.repo, *args)

    def ref(self, branch: str) -> str:
        return f"{self.remote}/{branch}"

    def log(self, *args: str) -> list[dict]:
        out = self.git("log", "--format=%H%x1f%cs%x1f%s%x1f%b%x1e", *args)
        commits = []
        for rec in out.split("\x1e"):
            if not rec.strip():
                continue
            sha, date, subject, body = rec.strip("\n").split("\x1f")
            part = PART_RE.search(subject)
            commits.append({"sha": sha[:12], "date": date, "subject": subject,
                            "bugs": bugs_of(subject), "part": int(part.group(1)) if part else None,
                            "revert": bool(REVERT_RE.match(subject)),
                            "reverts": REVERTS_RE.findall(body)})
        return commits

    def landings(self, bug: str, rng: str) -> list[dict]:
        """The bug's own commits in a range, with backouts and what they undid marked.

        Always a range, never a whole branch: --grep over all of history takes seconds per call.
        """
        commits = [c for c in self.log(rng, "-i", f"--grep=bug {bug}") if bug in c["bugs"]]
        undone = {r[:12] for c in commits if c["revert"] for r in c["reverts"]}
        for c in commits:
            c["backed_out"] = c["sha"] in undone
        return commits

    def is_ancestor(self, sha: str, ref: str) -> bool:
        return trainlib.git_rc(self.repo, "merge-base", "--is-ancestor", sha, ref)[0] == 0

    def bugs_in(self, bugs: list[str], rng: str) -> set[str]:
        """Which of these bugs landed a commit in the range."""
        if not bugs:
            return set()
        hits = self.log(rng, "-i", *[f"--grep=bug {b}" for b in bugs])
        return {b for c in hits for b in c["bugs"] if b in bugs}

    def numstat(self, sha: str) -> list[dict]:
        rows = []
        for line in self.git("show", "--numstat", "--format=", sha).splitlines():
            added, removed, path = line.split("\t", 2)
            rows.append({"file": path, "added": added, "removed": removed})
        return rows

    def apply(self, shas: list[str], branch: str) -> dict:
        head = self.git("rev-parse", self.ref(branch)).strip()
        for sha in shas:
            rc, out, err = trainlib.git_rc(self.repo, "merge-tree", "--write-tree",
                                           "--merge-base", f"{sha}^", head, sha)
            if rc != 0:
                files = sorted({ln.split("\t", 1)[1] for ln in out.splitlines()[1:] if "\t" in ln})
                return {"clean": False, "conflict_at": sha, "conflict_files": files,
                        "error": err.strip() or None}
            head = self.git("commit-tree", out.splitlines()[0], "-p", head, "-m", "uplift check").strip()
        return {"clean": True}

    def lazy_missing(self, patches: list[str], branch: str) -> list[dict]:
        """`lazy.<name>` uses the patches add that neither they nor the branch's file declare.

        The symbol behind a lazy getter usually exists on the branch, so grepping for its
        definition passes; what goes missing is the getter key in this file's `lazy` object, which
        on main came from a commit that wasn't uplifted (Bug 2089082 on release used lazy.A2UI,
        whose key came from Bug 2088273). Works on patch text, so it runs when `apply` conflicts:
        uplifts rebased by hand usually do.
        """
        uses: dict[tuple[str, str], int] = {}
        added: dict[str, list[str]] = {}
        for patch in patches:
            path = None
            for line in patch.splitlines():
                if line.startswith("+++ "):
                    path = line[6:] if line.startswith("+++ b/") else None
                elif path and line.startswith("+"):
                    added.setdefault(path, []).append(line[1:])
                    if JS_FILE_RE.search(path):
                        for name in LAZY_USE_RE.findall(line):
                            uses.setdefault((path, name), 0)
        missing = []
        for path, name in sorted(uses):
            rc, out, _ = trainlib.git_rc(self.repo, "show", f"{self.ref(branch)}:{path}")
            text = (out if rc == 0 else "") + "\n" + "\n".join(added.get(path, []))
            # No lazy object of its own (handed one from elsewhere): nothing to check.
            if not re.search(r"\b(const|let|var)\s+lazy\s*=", text):
                continue
            n = re.escape(name)
            declared = (rf"^\s*(?:{n}|[\"']{n}[\"'])\s*:", rf"^\s*{n}\s*,\s*$",
                        rf"\bdefine\w*\(\s*lazy\s*,\s*[\"']{n}[\"']", rf"\blazy\.{n}\s*=[^=]")
            if any(re.search(d, text, re.M) for d in declared):
                continue
            key = name.replace("$", r"\$")  # -G is a POSIX regex: no \s, and $ is an anchor
            rc, out, _ = trainlib.git_rc(
                self.repo, "log", "--reverse", "--format=%h%x1f%s", "-G", rf"^[[:space:]]*{key}[[:space:]]*:",
                f"{self.ref(branch)}..{self.ref('main')}", "--", path)
            first = out.splitlines()[0].split("\x1f") if rc == 0 and out.strip() else None
            missing.append({"file": path, "name": name,
                            "declared_on_main_by": {"sha": first[0], "subject": first[1],
                                                    "bugs": bugs_of(first[1])} if first else None})
        return missing

    def touching_fix_lines(self, sha: str, since: str) -> set[str]:
        """Commits in since..sha^ that changed the lines `sha` changes, hunk by hunk (`git log -L`)."""
        hits, path = set(), None
        for line in self.git("show", "-U0", "--format=", sha).splitlines():
            if line.startswith("--- "):
                path = line[6:] if line.startswith("--- a/") else None  # None: a new file
            m = HUNK_RE.match(line)
            if m and path:
                start, count = int(m.group(1)), int(m.group(2) or 1)
                end = start + max(count, 1) - 1
                start = max(start, 1)
                rc, out, _ = trainlib.git_rc(self.repo, "log", "--format=%H", "-s",
                                             "-L", f"{start},{end}:{path}", f"{since}..{sha}^")
                hits |= {h[:12] for h in out.split()} if rc == 0 else set()
        return hits

    def uplifted_bugs(self, branch: str) -> set[str]:
        """Bugs with a commit on the branch that isn't on main: its uplifts since the branch was cut."""
        return {b for c in self.log(f"{self.ref('main')}..{self.ref(branch)}") for b in c["bugs"]}


def strip_trailer(subject: str) -> str:
    return TRAILER_RE.sub("", subject).strip()


def facts(bug: str, channel: str, branch: str, newer: list[str], tree: Tree, uplifted: set[str]) -> dict:
    rest = trainlib.BUGZILLA_REST
    fields = "summary,severity,keywords,regressed_by,regressions,depends_on,_custom"
    info = trainlib.fetch_json(f"{rest}/bug/{bug}?include_fields={fields}")["bugs"][0]
    comments = trainlib.fetch_json(f"{rest}/bug/{bug}/comment")["bugs"][bug]["comments"]
    atts = trainlib.fetch_json(f"{rest}/bug/{bug}/attachment?include_fields="
                               "id,summary,content_type,is_obsolete,flags,data")["bugs"][bug]

    linked = info["regressions"] + info["depends_on"]
    linked_info = trainlib.bugzilla_bugs(linked, "id,status,resolution") if linked else {}

    flag = f"approval-mozilla-{channel}"
    originals = original_revisions(comments)
    uplift = []
    for a in atts:
        if a["is_obsolete"] or not any(f["name"] == flag and f["status"] == "?" for f in a["flags"]):
            continue
        entry = {"attachment": a["id"], "summary": a["summary"], "content_type": a["content_type"]}
        if a["content_type"] == "text/x-phabricator-request":
            m = REVISION_RE.search(base64.b64decode(a["data"]).decode(errors="replace"))
            entry["revision"] = m.group(1) if m else None
            entry["original"] = originals.get(a["id"])
        uplift.append(entry)

    # Main landings the branch doesn't have as ancestors (anything older already is on it), and
    # the branch's own uplifts, which carry new SHAs.
    main_ref, branch_ref = tree.ref("main"), tree.ref(branch)
    main = tree.landings(bug, f"{branch_ref}..{main_ref}")
    on_branch = tree.landings(bug, f"{main_ref}..{branch_ref}")
    branch_subjects = {strip_trailer(c["subject"]) for c in on_branch if not c["revert"]}
    live = [c for c in main if not c["revert"] and not c["backed_out"]]
    for c in live:
        c["on_branch"] = strip_trailer(c["subject"]) in branch_subjects
    pending = [c for c in reversed(live) if not c["on_branch"]]  # oldest first
    for c in pending:
        c["numstat"] = tree.numstat(c["sha"])
    files = sorted({r["file"] for c in pending for r in c["numstat"]})

    churn_before = churn_after = None
    if pending:
        own = {c["sha"] for c in main}
        before = [c for c in tree.log(f"{tree.ref(branch)}..{pending[0]['sha']}^", "--", *files)
                  if c["sha"] not in own]
        touched = set().union(*(tree.touching_fix_lines(c["sha"], branch_ref) for c in pending))
        missing = [c for c in before if not set(c["bugs"]) & uplifted]
        for c in missing:
            c["touches_fix_lines"] = c["sha"] in touched
        churn_before = {
            "already_uplifted": sum(1 for c in before if set(c["bugs"]) & uplifted),
            "commits": missing,
        }
        churn_after = [c for c in tree.log(f"{pending[-1]['sha']}..{tree.ref('main')}", "--", *files)
                       if c["sha"] not in own]

    after_cut = tree.bugs_in([str(b) for b in info["depends_on"]], f"{branch_ref}..{main_ref}")

    def status(b):
        x = linked_info.get(str(b))
        return {"id": b, "status": x["status"], "resolution": x["resolution"]} if x else {"id": b, "status": None}

    return {
        "bug": bug,
        "summary": info["summary"],
        "severity": info["severity"],
        "keywords": info["keywords"],
        "status_flags": {k: v for k, v in info.items() if k.startswith("cf_status_firefox") and v != "---"},
        "regressed_by": info["regressed_by"],
        "regressions": [status(b) for b in info["regressions"]],
        # Missing: landed on main after the branch was cut, and never uplifted.
        "depends_on": [{**status(b), "missing_from_branch": str(b) in after_cut and str(b) not in uplifted}
                       for b in info["depends_on"]],
        "uplift": {"attachments": uplift, "form": latest_form(comments, channel)},
        "landings": {"main": main, "branch": on_branch,
                     # On a newer branch: main landings it has as ancestors (they landed before it
                     # was cut), plus its own uplifts.
                     "newer": {n: [c for c in live if tree.is_ancestor(c["sha"], tree.ref(n))]
                               + tree.landings(bug, f"{main_ref}..{tree.ref(n)}") for n in newer}},
        "pending": pending,
        "apply": tree.apply([c["sha"] for c in pending], branch) if pending else None,
        # Replaced in main() from the uplift revisions' own diffs once they are downloaded.
        "lazy_missing": ({"source": "main", "missing": tree.lazy_missing(
            [tree.git("show", "--format=", c["sha"]) for c in pending], branch)} if pending else None),
        "churn_before": churn_before,
        "churn_after": churn_after,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("channel", help="beta, release or esrNNN")
    ap.add_argument("bugs", nargs="*", help="default: the dashboard's <channel>.uplift-requested")
    ap.add_argument("--repo", help="Firefox checkout (default: the relnotes scripts' one)")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--diffs", type=Path, help="write each uplift revision's raw diff to this directory")
    args = ap.parse_args()

    keys = [k for k, _ in channels()]
    if args.channel not in keys:
        sys.exit(f"error: no channel {args.channel}; the dashboard has {', '.join(keys)}")
    # Branches closer to Nightly: an ESR request's patch may already be on release and beta.
    newer = [k for k in keys[:keys.index(args.channel)] if not k.startswith("esr")]

    tree = Tree(trainlib.resolve_repo(args.repo), trainlib.gecko_remote())
    if not args.no_fetch:
        trainlib.fetch_origin(tree.repo, "Landings and churn may be out of date.", remote=tree.remote)
    uplifted = tree.uplifted_bugs(args.channel)

    token = phab_token()
    check = dashboard_check(args.channel, token)
    if not args.bugs and check.get("state") != "ok":
        sys.exit(f"error: {args.channel}.uplift-requested: {check.get('message') or check.get('state')}")
    stack = ({str(b["id"]): b["flags"].get("ai_conflict") for b in check["bugs"]}
             if check.get("state") == "ok" and check.get("ai_conflict") == "ok" else None)

    out = {"channel": args.channel, "repo": str(tree.repo),
           "branch_head": tree.git("log", "-1", "--format=%h %cs", tree.ref(args.channel)).strip(),
           "bugs": [], "errors": []}
    for bug in args.bugs or [str(b["id"]) for b in check["bugs"]]:
        try:
            out["bugs"].append(facts(bug, args.channel, args.channel, newer, tree, uplifted))
        except (RuntimeError, KeyError, IndexError) as e:
            out["errors"].append({"bug": bug, "error": f"{type(e).__name__}: {e}"})
            continue
        pending = stack.get(bug, "not in the dashboard check") if stack is not None else "not read"
        out["bugs"][-1]["uplift"]["ai_pending_in_stack"] = None if pending == "---" else pending
    entries = [e for b in out["bugs"] for e in b["uplift"]["attachments"] if e.get("revision")]
    if entries and not token:
        out["ai_change"] = "not read: no $PHABRICATOR_API_TOKEN or ~/.arcrc token"
    elif entries:
        if args.diffs:
            # Security bugs' private patches land here: keep them to the user.
            args.diffs.mkdir(parents=True, exist_ok=True)
            args.diffs.chmod(0o700)
        try:
            read_revisions(entries, token, args.diffs)
        except (OSError, RuntimeError, ValueError) as e:
            out["ai_change"] = f"not read: {e}"
    for b in out["bugs"]:
        atts = [e for e in b["uplift"]["attachments"] if e.get("revision")]
        if atts and all(e.get("diff_file") for e in atts):
            patches = [Path(e["diff_file"]).read_text() for e in atts]
            b["lazy_missing"] = {"source": "uplift", "missing": tree.lazy_missing(patches, args.channel)}
    json.dump(out, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
