#!/usr/bin/env python3
"""Collect the facts behind one CI failure on a Firefox branch, as JSON.

Input is whatever the person has to hand:

  * a Treeherder log viewer link   (…/logviewer?job_id=N&repo=R&lineNumber=L…)
  * a Treeherder jobs link          (…/jobs?repo=R&selectedTaskRun=TASK.RUN…)
  * a Taskcluster raw-log link      (…taskcluster-artifacts.net/TASK/RUN/public/logs/live_backing.log
                                      or …/api/queue/v1/task/TASK/runs/RUN/artifacts/…)
  * a bare task id                  (TASK or TASK.RUN)
  * a local log file                (--log FILE; a raw log or a pasted parsed log)

and the output says which push the failure is on, which pushes could have caused it (the window
back to the last push where the same job passed, which is wider than the failing push when relman
pushes DONTBUILD and then one full graph), whether a later push turned it green again, the failure
lines, each suspect commit with its files and its git sha, and where the same bugs landed on main,
beta, release and the other live ESRs (per product-details).

Nothing about branches or versions is fixed here. The branch comes from the Treeherder repo name
(`mozilla-central` is `main`, `mozilla-<x>` is `<x>`, anything else is itself) and the other
branches from the refs the Firefox checkout actually has.

Read-only: reads Treeherder, Taskcluster, Lando, Bugzilla and the checkout's remote refs. It runs
`git fetch` on the checkout's upstream remote and never touches the working tree.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import urllib.parse as url_parse
import urllib.request as url_request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "relnotes"))
import trainlib  # noqa: E402

TH = "https://treeherder.mozilla.org"
TC_QUEUE = "https://firefox-ci-tc.services.mozilla.com/api/queue/v1"
LANDO_HG2GIT = "https://lando.moz.tools/api/hg2git/firefox"
BRANCH_REF = re.compile(r"^(main|beta|release|esr\d+)$")  # a pattern, not a list of versions
RED = {"testfailed", "busted"}
GREEN = {"success"}
BUG_RE = re.compile(r"\b[Bb]ug\s*(\d{5,8})")
DONTBUILD = re.compile(r"\bDONTBUILD\b")
TASK_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")

# Lines that mark a failure in a raw log, used only when Treeherder has no bug suggestions for the
# job (a local file, or a job Treeherder hasn't parsed). Treeherder's own parser is better.
FAIL_LINE = re.compile(
    r"TEST-UNEXPECTED-|PROCESS-CRASH|Assertion failure|Hit MOZ_CRASH|MOZ_CRASH\(|"
    r"\berror(\[E\d+\])?:|\bfatal error\b|Traceback \(most recent call last\)|"
    r"make(\[\d+\])?: \*\*\*|\bERROR -|TEST-UNEXPECTED|leakcheck .* leaked|"
    r"\[taskcluster:error\]|Exception:|FAILED \(|Error running mach"
)
TASK_IN_LOG = re.compile(r"Task ID:\s*([A-Za-z0-9_-]{22})")


def log(msg: str) -> None:
    print(f"# {msg}", file=sys.stderr)


def get_json(url: str):
    return trainlib.fetch_json(url)


def get_bytes(url: str) -> bytes:
    req = url_request.Request(url, headers={"User-Agent": trainlib.USER_AGENT,
                                            "Accept-Encoding": "gzip"})
    with url_request.urlopen(req, timeout=300) as r:
        data = r.read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


# ----------------------------------------------------------------------------- input

def parse_input(arg: str) -> dict:
    """Pull job_id / repo / task / run / lineNumber out of whatever was given."""
    out: dict = {}
    if TASK_RE.match(arg.split(".")[0]) and "/" not in arg:
        task, _, run = arg.partition(".")
        return {"task_id": task, "run": int(run or 0)}
    u = url_parse.urlparse(arg)
    q = {k: v[0] for k, v in url_parse.parse_qs(u.query).items()}
    if "job_id" in q:
        out["job_id"] = int(q["job_id"])
    if "repo" in q:
        out["repo"] = q["repo"]
    if "lineNumber" in q:
        out["line"] = int(re.split(r"[-,]", q["lineNumber"])[0])
    task_run = q.get("task") or q.get("selectedTaskRun")
    if task_run:
        m = re.match(r"([A-Za-z0-9_-]{22})(?:[.-](\d+))?$", task_run)
        if m:
            out["task_id"], out["run"] = m.group(1), int(m.group(2) or 0)
    # Taskcluster artifact URLs, either host.
    m = (re.search(r"taskcluster-artifacts\.net/([A-Za-z0-9_-]{22})/(\d+)/", arg)
         or re.search(r"/task/([A-Za-z0-9_-]{22})/runs/(\d+)/", arg)
         or re.search(r"/tasks/([A-Za-z0-9_-]{22})(?:/runs/(\d+))?", arg))
    if m and "task_id" not in out:
        out["task_id"], out["run"] = m.group(1), int(m.group(2) or 0)
    if not out:
        sys.exit(f"error: could not find a job id or task id in {arg!r}")
    return out


def find_job(ref: dict) -> dict:
    """The Treeherder job record, from a job id or a task id."""
    repo = ref.get("repo")
    if not repo and ref.get("task_id"):
        task = get_json(f"{TC_QUEUE}/task/{ref['task_id']}")
        head = (task.get("payload", {}).get("env", {}).get("GECKO_HEAD_REPOSITORY")
                or task.get("payload", {}).get("env", {}).get("GECKO_BASE_REPOSITORY") or "")
        repo = head.rstrip("/").rsplit("/", 1)[-1] or None
        if not repo:
            sys.exit(f"error: task {ref['task_id']} names no GECKO_HEAD_REPOSITORY; pass the "
                     "Treeherder link instead")
    if not repo:
        sys.exit("error: no repo in the link; pass the Treeherder link, which has repo=")
    if ref.get("job_id"):
        return get_json(f"{TH}/api/project/{repo}/jobs/{ref['job_id']}/")
    jobs = get_json(f"{TH}/api/project/{repo}/jobs/?task_id={ref['task_id']}")["results"]
    run = ref.get("run", 0)
    pick = [j for j in jobs if j.get("retry_id") == run] or jobs
    if not pick:
        sys.exit(f"error: Treeherder has no job for task {ref['task_id']} on {repo}")
    return get_json(f"{TH}/api/project/{repo}/jobs/{pick[0]['id']}/")


# ----------------------------------------------------------------------------- pushes

def push_record(p: dict) -> dict:
    revs = p.get("revisions", [])
    return {
        "push_id": p["id"],
        "revision": p["revision"],
        "pusher": p.get("author"),
        "pushed": trainlib_time(p.get("push_timestamp")),
        "revision_count": p.get("revision_count", len(revs)),
        "revisions_truncated": p.get("revision_count", len(revs)) > len(revs),
        "dontbuild": any(DONTBUILD.search(r.get("comments", "")) for r in revs),
        "commits": [{"hg": r["revision"],
                     "author": r.get("author"),
                     "subject": r.get("comments", "").splitlines()[0] if r.get("comments") else "",
                     "bugs": sorted(set(BUG_RE.findall(r.get("comments", "")
                                                       .splitlines()[0] if r.get("comments")
                                                       else "")))}
                    for r in revs],
    }


def trainlib_time(ts) -> str | None:
    if ts is None:
        return None
    import datetime as dt
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def pushes_around(repo: str, push_id: int, back: int, fwd: int) -> tuple[list, list, bool]:
    """(older pushes newest-first, newer pushes oldest-first, newer list truncated)."""
    older = get_json(f"{TH}/api/project/{repo}/push/?count={back}&id__lt={push_id}")["results"]
    # Treeherder lists newest first, so `count=N&id__gt=X` is the newest N, not the next N. Push
    # ids are shared by every repo, so bound the id range and widen it until it holds N pushes.
    latest = get_json(f"{TH}/api/project/{repo}/push/?count=1")["results"]
    latest_id = latest[0]["id"] if latest else push_id
    width, newer = 2000, []
    while True:
        hi = push_id + width
        newer = get_json(f"{TH}/api/project/{repo}/push/?count=1000&id__gt={push_id}"
                         f"&id__lte={hi}")["results"]
        if len(newer) >= fwd or hi >= latest_id or width > 10_000_000:
            break
        width *= 4
    newer = sorted(newer, key=lambda p: p["id"])
    truncated = len(newer) > fwd or (len(newer) == fwd and hi < latest_id)
    return older, newer[:fwd], truncated


def runs_by_push(repo: str, job_type: str, lo: int, hi: int) -> dict[int, list]:
    """Every run of `job_type` on pushes lo..hi, by push id. Treeherder ignores order_by on this
    endpoint, so the window is bounded by push id and sorted here."""
    out: dict[int, list] = {}
    offset = 0
    while True:
        qs = url_parse.urlencode({"job_type_name": job_type, "push_id__gte": lo,
                                  "push_id__lte": hi, "count": 2000, "offset": offset})
        res = get_json(f"{TH}/api/project/{repo}/jobs/?{qs}")["results"]
        for j in res:
            out.setdefault(j["push_id"], []).append(
                {"job_id": j["id"], "result": j["result"], "state": j["state"],
                 "classification": j.get("failure_classification_id")})
        if len(res) < 2000:
            return out
        offset += 2000


def push_state(runs: list) -> str:
    results = {r["result"] for r in runs if r["state"] == "completed"}
    if not runs:
        return "not run"
    if results & RED and results & GREEN:
        return "mixed"  # retriggers disagree: intermittent, or a failure that only sometimes shows
    if results & RED:
        return "red"
    if results & GREEN:
        return "green"
    return "other:" + ",".join(sorted(results or {r["state"] for r in runs}))


# ----------------------------------------------------------------------------- failure lines

def failure_lines(job: dict, repo: str, logfile: Path | None) -> dict:
    out: dict = {"bug_suggestions": [], "errorsummary": [], "log_matches": []}
    if job:
        try:
            for s in get_json(f"{TH}/api/project/{repo}/jobs/{job['id']}/bug_suggestions/"):
                bugs = s.get("bugs", {})
                cands = bugs.get("open_recent", []) + bugs.get("all_others", [])
                ln = s.get("line_number")
                out["bug_suggestions"].append({
                    # Treeherder counts from 0; the log viewer and the saved file count from 1.
                    "line": ln + 1 if isinstance(ln, int) else ln,
                    "text": s.get("search"),
                    "known_bugs": [{"id": b.get("id"), "summary": b.get("summary"),
                                    "status": b.get("resolution") or b.get("status")}
                                   for b in cands[:5]],
                })
        except RuntimeError as e:
            out["bug_suggestions_error"] = str(e)
        for lg in job.get("logs", []):
            if lg.get("name") != "errorsummary_json":
                continue
            try:
                text = get_bytes(lg["url"]).decode("utf-8", "replace")
            except Exception as e:  # noqa: BLE001 - reported, not fatal
                out["errorsummary_error"] = f"{lg['url']}: {e}"
                continue
            for line in text.splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                act = rec.get("action")
                if act == "group_result" and rec.get("status") in (None, "OK", "SKIP"):
                    continue
                if act in ("test_groups",):
                    continue
                if act in ("test_result", "test_end") and rec.get("status") == rec.get(
                        "expected", rec.get("status")) and not rec.get("known_intermittent"):
                    continue
                keep = {k: rec[k] for k in ("action", "test", "subtest", "group", "status",
                                            "expected", "signature", "level", "line")
                        if k in rec}
                msg = rec.get("message") or rec.get("stackwalk_stdout") or ""
                keep["message"] = trainlib.preview(msg, 600) if msg else ""
                out["errorsummary"].append(keep)
            out["errorsummary"] = out["errorsummary"][:40]
    # The regex scan is a fallback: Treeherder's parser is better when it has run.
    if logfile and logfile.exists() and not out["bug_suggestions"]:
        with logfile.open(encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                if FAIL_LINE.search(line):
                    out["log_matches"].append({"line": n, "text": line.rstrip()[:400]})
                    if len(out["log_matches"]) >= 80:
                        out["log_matches_truncated"] = True
                        break
    return out


def excerpt(logfile: Path, line: int, around: int = 25) -> list[str]:
    lo, hi = max(1, line - around), line + around
    out = []
    with logfile.open(encoding="utf-8", errors="replace") as fh:
        for n, text in enumerate(fh, 1):
            if n > hi:
                break
            if n >= lo:
                out.append(f"{n}: {text.rstrip()[:400]}")
    return out


# ----------------------------------------------------------------------------- git

def branch_for(repo: str) -> str:
    if repo == "mozilla-central":
        return "main"
    return repo[len("mozilla-"):] if repo.startswith("mozilla-") else repo


def hg_to_git(gecko: Path, ref: str, hg: str, subject: str, cache: dict) -> tuple[str | None, str]:
    try:
        sha = get_json(f"{LANDO_HG2GIT}/{hg}").get("git_hash")
        if sha and trainlib.git(gecko, "cat-file", "-t", sha, check=False).strip() == "commit":
            return sha, "lando"
    except RuntimeError:
        pass
    # Fallback: the same subject on the branch. Subjects repeat (multi-part bugs) so only an
    # exact, unique match counts.
    if "log" not in cache:
        cache["log"] = trainlib.git(gecko, "log", ref, "-n", "3000", "--format=%H%x09%s",
                                    check=False).splitlines()
    hits = [ln.split("\t", 1)[0] for ln in cache["log"] if ln.split("\t", 1)[-1] == subject]
    if len(hits) == 1:
        return hits[0], "subject"
    return None, f"no lando mapping; {len(hits)} subject matches on {ref}"


def commit_files(gecko: Path, sha: str) -> list[str]:
    out = trainlib.git(gecko, "show", "--format=", "--numstat", sha, check=False)
    files = []
    for ln in out.splitlines():
        parts = ln.split("\t")
        if len(parts) == 3:
            files.append(f"{parts[2]} (+{parts[0]} -{parts[1]})")
    return files


def landings(gecko: Path, remote: str, skip: str, bugs: set[str], since: str) -> dict:
    """Where each bug landed on the other branch refs, by ref, newest first."""
    if not bugs:
        return {}
    refs = []
    try:
        live = {f"esr{v}" for v in trainlib.train_versions()["esr"]}
    except Exception as e:
        print(f"# product-details unreachable ({e}); listing every esr ref", file=sys.stderr)
        live = None
    for r in trainlib.git(gecko, "for-each-ref", f"refs/remotes/{remote}",
                          "--format=%(refname:short)").split():
        name = r.split("/", 1)[-1]  # origin/HEAD shortens to bare "origin"
        if "/" in r and BRANCH_REF.match(name) and name != skip and (
                live is None or not name.startswith("esr") or name in live):
            refs.append(r)
    pattern = "Bug (" + "|".join(sorted(bugs)) + ")([^0-9]|$)"
    out: dict = {b: {} for b in bugs}
    for r in refs:
        log_ = trainlib.git(gecko, "log", r, f"--since={since}", "-i", "-E", f"--grep={pattern}",
                            "--format=%H%x09%cs%x09%s", check=False)
        for ln in log_.splitlines():
            sha, date, subj = ln.split("\t", 2)
            for b in set(BUG_RE.findall(subj)) & bugs:
                out[b].setdefault(r, []).append({"sha": sha, "date": date, "subject": subj})
    return out


# ----------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("link", nargs="?", help="Treeherder/Taskcluster link or task id")
    ap.add_argument("--log", help="a local log file (raw or parsed) instead of, or as well as, a link")
    ap.add_argument("--out", default=str(Path.home() / "tmp" / "ci-failure"),
                    help="where to save the raw log (default ~/tmp/ci-failure)")
    ap.add_argument("--back", type=int, default=40, help="older pushes to search for the last green")
    ap.add_argument("--forward", type=int, default=30, help="newer pushes to check for a fix")
    ap.add_argument("--since", default="2 years ago", help="how far back to look for landings")
    ap.add_argument("--repo", help="Firefox checkout (default: the one the relnotes scripts use)")
    ap.add_argument("--no-fetch", action="store_true", help="skip git fetch")
    args = ap.parse_args()

    logfile = Path(args.log).expanduser() if args.log else None
    link = args.link
    if not link and logfile:
        m = TASK_IN_LOG.search(logfile.read_text(errors="replace")[:200_000])
        if m:
            link = m.group(1)
            log(f"task id {link} found in {logfile}")
    result: dict = {"input": args.link or str(logfile)}

    if not link:
        # A pasted parsed log with no task id: only the failure lines can be read.
        result["job"] = None
        result["note"] = ("no job or task id in the input or the log: the push and window are "
                          "unknown. Ask for the Treeherder link.")
        result["failure"] = failure_lines({}, "", logfile)
        print(json.dumps(result, indent=1))
        return

    ref = parse_input(link)
    job = find_job(ref)
    repo = job.get("repo") or ref.get("repo") or url_parse.urlparse(
        job.get("resource_uri", "")).path.split("/")[3]
    branch = branch_for(repo)
    task_id = job.get("task_id") or ref.get("task_id")
    run = job.get("retry_id", ref.get("run", 0))
    result["job"] = {
        "repo": repo, "branch": branch, "job_id": job["id"], "task_id": task_id, "run": run,
        "job_type": job["job_type_name"], "symbol": f"{job.get('job_group_symbol')}({job.get('job_type_symbol')})",
        "platform": f"{job.get('platform')} {job.get('platform_option')}",
        "result": job["result"], "tier": job.get("tier"),
        "classification": job.get("failure_classification_id"),
        "treeherder": None,  # filled in once the push is known
        "logviewer": f"{TH}/logviewer?job_id={job['id']}&repo={repo}"
                     + (f"&lineNumber={ref['line']}" if ref.get("line") else ""),
        "raw_log": f"https://firefoxci.taskcluster-artifacts.net/{task_id}/{run}/public/logs/live_backing.log",
        "requested_line": ref.get("line"),
    }

    # The raw log, saved so it can be grepped.
    if not logfile:
        outdir = Path(args.out).expanduser() / f"{task_id}-{run}"
        outdir.mkdir(parents=True, exist_ok=True)
        logfile = outdir / "live_backing.log"
        if not logfile.exists():
            log(f"downloading the raw log to {logfile}")
            try:
                # Line endings normalised so that grep -n and sed -n count lines the way
                # Treeherder does: it splits on a lone \r too, and raw logs carry a few, so an
                # unnormalised file drifts from the log viewer's lineNumber.
                raw = get_bytes(result["job"]["raw_log"])
                logfile.write_bytes(raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
            except Exception as e:  # noqa: BLE001
                result["raw_log_error"] = str(e)
                logfile = None
    result["job"]["log_file"] = str(logfile) if logfile else None

    # The push and its neighbours.
    push = get_json(f"{TH}/api/project/{repo}/push/{job['push_id']}/")
    result["push"] = push_record(push)
    result["job"]["treeherder"] = (f"{TH}/jobs?repo={repo}&revision={push['revision']}"
                                   f"&selectedTaskRun={task_id}.{run}")
    older, newer, newer_cut = pushes_around(repo, push["id"], args.back, args.forward)
    all_pushes = {p["id"]: p for p in older + newer + [push]}
    lo = min(all_pushes)
    hi = max(all_pushes)
    runs = runs_by_push(repo, job["job_type_name"], lo, hi)

    def row(p):
        r = runs.get(p["id"], [])
        rec = push_record(p)
        rec["state"] = push_state(r)
        rec["runs"] = r
        return rec

    # Walk back to the last green. Everything after it, up to the first red, is the window.
    timeline_back = [row(p) for p in older]  # newest first
    last_green = next((p for p in timeline_back if p["state"] == "green"), None)
    between = []
    for p in timeline_back:
        if p is last_green:
            break
        between.append(p)
    between.reverse()  # oldest first
    first_red = next((p for p in between if p["state"] in ("red", "mixed")), None)
    if first_red:
        cut = between.index(first_red)
        suspects = between[:cut + 1]
        already_red = between[cut + 1:] + [row(push)]
    else:
        suspects = between + [row(push)]
        already_red = []
    result["window"] = {
        "last_green": ({k: last_green[k] for k in ("push_id", "revision", "pushed")}
                       if last_green else None),
        "last_green_note": None if last_green else
        f"no green run of this job in the {len(older)} pushes before; widen --back",
        "first_red_push": (first_red or row(push))["push_id"],
        "suspect_pushes": suspects,
        "already_failing_after": [{k: p[k] for k in ("push_id", "revision", "state")}
                                  for p in already_red if p["push_id"] != push["id"]],
        "same_push_runs": runs.get(push["id"], []),
    }
    after = [row(p) for p in newer]
    first_green_after = next((p for p in after if p["state"] == "green"), None)
    result["after"] = {
        "pushes": [{k: p[k] for k in ("push_id", "revision", "pushed", "state", "dontbuild")}
                   | {"subjects": [c["subject"] for c in p["commits"]]} for p in after],
        "first_green": first_green_after,
        "truncated": newer_cut,
    }

    # Failure lines and an excerpt at the line the link pointed to.
    result["failure"] = failure_lines(job, repo, logfile)
    if logfile and ref.get("line"):
        result["failure"]["excerpt_at_requested_line"] = excerpt(logfile, ref["line"])

    # Git: map every suspect commit (and the fix, if any) to the branch, with its files.
    gecko = Path(trainlib.resolve_repo(args.repo))
    remote = trainlib.gecko_remote()
    if not args.no_fetch:
        trainlib.fetch_origin(gecko, "Suspect commits and landings may be missing.",
                              remote=remote, max_age=600)
    gref = f"{remote}/{branch}"
    if not trainlib.git(gecko, "rev-parse", "--verify", "--quiet", gref, check=False).strip():
        result["git_error"] = f"{gref} does not exist in {gecko}; commits are hg only"
        gref = None
    result["git"] = {"checkout": str(gecko), "ref": gref,
                     "head": trainlib.git(gecko, "rev-parse", gref).strip() if gref else None,
                     "current_branch": trainlib.git(gecko, "branch", "--show-current",
                                                    check=False).strip()}
    cache: dict = {}
    bugs: set[str] = set()
    for p in suspects + ([first_green_after] if first_green_after else []):
        for c in p["commits"]:
            bugs.update(c["bugs"])
            if not gref:
                continue
            c["git"], c["git_how"] = hg_to_git(gecko, gref, c["hg"], c["subject"], cache)
            c["files"] = commit_files(gecko, c["git"]) if c["git"] else []
    result["landings_elsewhere"] = landings(gecko, remote, branch, bugs, args.since) if gref else {}

    try:
        info = trainlib.bugzilla_bugs(sorted(bugs), "id,summary,status,resolution,product,"
                                      "component,assigned_to,regressed_by,depends_on,keywords")
        result["bugs"] = {b: info.get(b, {"error": "not visible: security bug, and no Bugzilla API key"
                                         if not trainlib.bugzilla_api_key()
                                         else "not visible to this API key"})
                          for b in sorted(bugs)}
    except RuntimeError as e:
        result["bugs_error"] = str(e)
    result["bugzilla_key_used"] = bool(trainlib.bugzilla_api_key())

    print(json.dumps(result, indent=1, default=str))


if __name__ == "__main__":
    main()
