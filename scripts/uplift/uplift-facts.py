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
               download that failed in read_errors; stack_below, the open revisions under it in its
               stack, nearest first (Lando lands them with it), their diffs written there too;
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
               from the pending main commits (source "main"); no clean apply needed. What the
               stack_below revisions add counts as on the branch
  build_breaks missing_symbols: each name an added line (C/C++, JS, Rust, Kotlin or Java) uses that a
               file of its language gained on main since the branch point and the branch's copy lacks,
               unless more than two branch files of that language have it. signature_mismatches: each
               compiled-language call whose argument count fits a declaration main changed since the
               branch point and none of the branch's. Each with the main commit responsible. Same
               sources as lazy_missing, and the same for stack_below; scripts/uplift/bustage-eval.py
               measures both
  churn_before main commits to the same files, before the fix, that the branch doesn't have, each
               marked touches_fix_lines when it changed the lines the fix changes
  churn_after  later commits to the same files on main
  comments     the bug's comments, oldest first, without uplift forms or NOISE_ACCOUNTS (status-flag
               nags, landing notices, intermittent failure logs), each capped at COMMENT_CAP
               characters (truncated marks a cut one); flagged_attachment marks the comment that
               created a flagged uplift attachment, where its author explains the patch
  upstream     commit and review links to other projects (ANGLE, Mesa, cubeb, ...) in any comment,
               uplift forms included, each with the comment it is in

Per uplift attachment, try: reviewbot's newest try push for the revision (null if none): the branch
version it was based on, the diff it built and whether that's the latest (or makes the same change),
and its jobs: how many, whether all finished, the ones that didn't succeed, the builds, toolchains and lints that did.
A failed lookup reads
"not read: ..."; one that couldn't reach back to the revision's creation reads "not searched: ...".

Usage:
  uplift-facts.py beta                  # every bug in the dashboard's beta.uplift-requested
  uplift-facts.py beta --burndown       # the dashboard's beta.burndown: fixed and affected, nobody has asked for an uplift
  uplift-facts.py beta --fixed-newer    # only those fixed on a newer channel (the dashboard's filters)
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
UPSTREAM_RE = re.compile(r"https?://(?:github\.com/(?!mozilla-firefox/|mozilla/gecko-dev/|mozilla-mobile/)[\w.-]+/[\w.-]+/(?:commit|pull)/\w+"
                         r"|[\w-]+-review\.googlesource\.com/c/\S+?/\+/\d+|crrev\.com/c/\d+"
                         r"|[\w.-]+\.googlesource\.com/\S+?/\+/[0-9a-f]{7,40}"
                         r"|[\w.-]+/\S+?/-/(?:commit|merge_requests)/\w+)")
FORM_RE = re.compile(r"### firefox-\S+ Uplift Approval Request")
CREATED_RE = re.compile(r"Created attachment (\d+)")
NOISE_ACCOUNTS = {"release-mgmt-account-bot@mozilla.tld", "pulsebot@bmo.tld",
                  "intermittent-bug-filer@mozilla.bugs", "orangefactor@bots.tld"}
COMMENT_CAP = 1000
NEW_HUNK_RE = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")
LAZY_USE_RE = re.compile(r"\blazy\.([A-Za-z_$][\w$]*)")
JS_FILE_RE = re.compile(r"\.(m?js|jsx)$")
IDENT_RE = re.compile(r"\b[A-Za-z_]\w{3,}\b")
# A line that defines `{n}` rather than using it. A line with `override` never does: it needs the
# base declaration (Bug 2095616's gtest overrode a gfxFont method esr153 doesn't have).
DEFINES = (
    r"\b(?:function|fn|fun|class|struct|enum|const|let|var|val|def|type)\s+{n}\b"  # keyword declaration
    # function head: typed parameters, or an empty list and a body (not a wrapped call's first line)
    r"|^\s*(?:(?:static|async|get|set|pub)\s+)*{n}\s*\((?:[^;]*\)\s*(?:const\s*)?\{{|\s*(?:const\s+)?[\w:<>]+[\s*&]+\w+)"
    r"|^\s*[\"']?{n}[\"']?\s*:(?!:)"  # object key
    # C-like typed declaration (`uint32_t n = 0;`, `Foo* n;`); `a && n(` and `a * n(` are expressions
    r"|\b(?!(?:return|delete|throw|case|goto|else|new|co_return|co_await|await|public|protected|private|"
    r"virtual|instanceof|typeof|of|in|yield|extends|implements|sizeof|alignof|decltype|using|friend)\b)"
    r"[A-Za-z_][\w:<>]*"
    r"(?:\s+[*&]*|[*&]+\s*){n}\s*(?:[=;,)\[{{(]|$)"
    r"|^\s*[-+]\s*\([^)]*\)\s*{n}\b"  # Objective-C method
)
_C_NOISE = r'//.*|/\*.*?(?:\*/|$)|"(?:\\.|[^"\\])*"|^\s*\*(?:\s|/|$).*'  # comments, double-quoted strings
C_NOISE_RE = re.compile(_C_NOISE)
# Per language: the files whose added lines are checked, where the names they use are defined, and
# what to strip before reading names (comments and strings).
SYMBOL_LANGUAGES = {
    "c++": (re.compile(r"\.(c|cc|cpp|cxx|h|hh|hpp|mm)$"), ("*.h", "*.hh", "*.hpp"), re.compile(_C_NOISE)),
    "js": (re.compile(r"\.(m?js|jsx|x?html)$"), ("*.js", "*.mjs", "*.jsx"),
           re.compile(_C_NOISE + r"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`")),
    "rust": (re.compile(r"\.rs$"), ("*.rs",), re.compile(_C_NOISE)),
    # Backticks are Kotlin's quoted names, used for test titles: words, not symbols.
    "kotlin/java": (re.compile(r"\.(kt|java)$"), ("*.kt", "*.java"), re.compile(_C_NOISE + r"|`[^`]*`")),
}
# Files in another language that can define a name a language uses: generated bindings and FFI.
DEFINED_BY = {
    "c++": re.compile(r"\.(webidl|idl|rs)$"),
    "js": re.compile(r"\.(webidl|idl|h|hh|hpp|c|cc|cpp|cxx|mm)$"),
    "rust": re.compile(r"\.(h|hh|hpp)$"),
    "kotlin/java": None,
}
TRAILER_RE = re.compile(r"\s+(r|a|sr)=\S.*$")


COMPILED = ("c++", "rust", "kotlin/java")
# Which languages' declarations a call can reach: C++ and Rust through FFI, each only its own otherwise.
CAN_CALL = {"c++": {"c++", "rust"}, "rust": {"rust", "c++"}, "kotlin/java": {"kotlin/java"}}
CALL_RE = re.compile(r"(\.|->)?\s*\b([A-Za-z_]\w{3,})\s*(?:::<[^()]*>)?\s*\(")
OWNER_RE = re.compile(r"^\s*(?:(?:public|private|internal|abstract|open|final|data|template\s*<[^>]*>)\s+)*"
                      r"(?:class|struct|interface|object)\s+(?:[A-Z_]+\s+)*(\w+)"
                      r"|^\s*impl\b(?:<[^>]*>)?\s+(?:[\w:]+(?:<[^>]*>)?\s+for\s+)?(\w+)", re.M)
CTOR_RE = re.compile(r"\b(?:new\s+([A-Za-z_]\w{3,})|Make(?:RefPtr|Unique|AndAddRef)\s*<\s*([A-Za-z_]\w{3,})\s*>)\s*\(")
# `&` ends an expression (`a && Foo(`, `a & Foo(`) only when it isn't glued to a type (`auto& Foo(`).
NOT_DECL = re.compile(r"(?:\breturn|\bnew|\belse|\bcase|\bthrow|\bdelete|\bawait|[=(,!|?:+\-/%.{;]"
                      r"|(?<![\w>*&\]])&|\s&&|->)\s*$")
# "type name [= default]"; Java annotations, arrays and varargs included.
CPP_PARAM = re.compile(r"^(?:@\w+\s+)*(?:[\w:]+(?:<.*>)?(?:\[\])*(?:\.\.\.)?[\s*&]+)+[*&\s]*\w+(?:\[\w*\])?(?:\s*=.*)?$")


def parens(text: str, i: int) -> tuple[str, int] | None:
    """The text inside the parenthesis opening at i, and the index after it closes."""
    depth = 0
    for j in range(i, len(text)):
        depth += {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[i + 1:j], j + 1
    return None


def top_level(args: str, angles: bool = False) -> list[str]:
    """Comma-separated pieces of an argument or parameter list, ignoring nested brackets; `<>` count
    only in parameter lists, where they are template brackets, not comparisons."""
    opens, closes = "([{<" if angles else "([{", ")]}>" if angles else ")]}"
    parts, depth, cur = [], 0, ""
    for c in args:
        if c in opens:
            depth += 1
        elif c in closes and depth:
            depth -= 1
        if c == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    return [x.strip() for x in parts + [cur] if x.strip()]


def arg_count(args: str) -> int:
    """Arguments in a call's argument text. Explicit template arguments (`make_pair<int, int>(...)`,
    followed by `(`, `{` or `::`) are dropped first: their commas aren't argument separators, while
    `a < b, p->c` is two arguments."""
    while (bare := re.sub(r"\b(\w+)\s*<[^<>()]*>(?=\s*(?:[({]|::))", r"\1", args)) != args:
        args = bare
    return len(top_level(args))


def call_sites(text: str) -> list[tuple[str, int, bool]]:
    """(callee, argument count, called on an object) for each call; constructors by their class. A
    Rust method called as x.name(...) doesn't pass self, and decl_arities leaves self out, so the
    counts compare."""
    out = []
    for m in CTOR_RE.finditer(text):
        got = parens(text, m.end() - 1)
        if got:
            out.append((m.group(1) or m.group(2), arg_count(got[0]), False))
    for m in CALL_RE.finditer(text):
        got = parens(text, m.end() - 1)
        if got:
            out.append((m.group(2), arg_count(got[0]), bool(m.group(1))))
    return out


def decl_at(text: str, start: int, name: str, lang: str) -> tuple[int, float, int] | None:
    """If `name` at `start` begins a declaration: (fewest, most) arguments it takes, and where its
    parameter list ends."""
    before = text[text.rfind("\n", 0, start) + 1:start]
    m = re.compile(r"\s*(?:<[^()]*>)?\s*\(").match(text, start + len(name))
    got = m and parens(text, m.end() - 1)
    if not got:
        return None
    params = top_level(got[0], angles=True)
    if lang == "rust":
        if not re.search(r"\bfn\s+$", before):
            return None
        params = [x for x in params if not re.fullmatch(r"&?\s*(?:'\w+\s+)?(?:mut\s+)?self(?:\s*:.*)?", x)]
        if not all(":" in x for x in params):
            return None
    elif lang == "kotlin/java" and re.search(r"\bfun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?$", before):
        if not all(":" in x for x in params):
            return None
    else:  # C++ or Java: "type name [= default]" each, and not a call's context
        if NOT_DECL.search(before) or not params and not re.search(r"\w[\w:<>*&\s]*\s+[*&~]*$", before):
            return None
        if params == ["void"]:
            params = []
        if not all(CPP_PARAM.match(x) or x == "..." for x in params):
            return None
    lo = sum(1 for x in params if x != "..." and not re.search(r"[^=!<>]=[^=]", x))
    return lo, float("inf") if "..." in params else len(params), got[1]


def hunks_of(patch: str) -> dict[str, list[list]]:
    """Per file, each hunk's last line in the file before the patch, the lines it adds on net, the lines
    it changes rather than shows as context (a removed line n is (n, n), lines added between n - 1 and n
    are (n, n - 1), which overlaps a range only from inside it) and the text of the lines it adds."""
    out: dict[str, list[list]] = {}
    path, n = None, 0
    for line in patch.splitlines():
        if line.startswith("diff "):
            path = None
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif path and (h := HUNK_RE.match(line)):
            start, count = int(h.group(1)), int(h.group(2) or 1)
            out.setdefault(path, []).append([start + max(count, 1) - 1, 0, [], []])
            n = start if count else start + 1  # the next line of the file before the patch
        elif path and line[:1] in ("+", "-", " ") and out.get(path):
            hunk = out[path][-1]
            if line[0] == "+":
                hunk[1] += 1
                hunk[2].append((n, n - 1))
                hunk[3].append(line[1:])
                continue
            if line[0] == "-":
                hunk[1] -= 1
                hunk[2].append((n, n))
            n += 1
    return out


def decl_lines(text: str, name: str, lang: str) -> list[tuple[int, int]]:
    """The first and last line of each declaration of `name` in the text."""
    return [(text.count("\n", 0, m.start()) + 1, text.count("\n", 0, got[2]) + 1)
            for m in re.finditer(rf"\b{re.escape(name)}\b", text) if (got := decl_at(text, m.start(), name, lang))]


def decl_arities(text: str, name: str, lang: str, owners: set[str] | None = None) -> list[tuple[int, float]]:
    """(fewest, most) arguments each declaration of `name` in the text accepts; with owners, only
    those inside a class, struct or impl so named: the innermost one whose braces contain it, so a
    nested class or a forward declaration above it doesn't count."""
    spans = []
    for m in OWNER_RE.finditer(text) if owners is not None else ():
        brace = text.find("{", m.end())
        if brace != -1 and ";" not in text[m.end():brace] and (body := parens(text, brace)):
            spans.append((brace, body[1], m.group(1) or m.group(2)))
    out = []
    for m in re.finditer(rf"\b{re.escape(name)}\b", text):
        got = decl_at(text, m.start(), name, lang)
        if got and (owners is None or min((x for x in spans if x[0] < m.start() < x[1]),
                                          key=lambda x: x[1] - x[0], default=(0, 0, None))[2] in owners):
            out.append(got[:2])
    return out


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


def worth_reading(c: dict) -> bool:
    """Neither empty, an uplift form, nor from an account that only posts status noise."""
    return bool(t := c["text"].strip()) and c["creator"] not in NOISE_ACCOUNTS and not FORM_RE.match(t)


def readable_comments(comments: list[dict], flagged: set[int]) -> list[dict]:
    """The comments worth_reading, each capped at COMMENT_CAP characters."""
    out = []
    for c in filter(worth_reading, comments):
        text = c["text"].strip()
        e = {"n": c["count"], "by": c["creator"], "text": text[:COMMENT_CAP]}
        if len(text) > COMMENT_CAP:
            e["truncated"] = True
        # A reply ("Comment on attachment N") carries the attachment's id too.
        if (m := CREATED_RE.match(text)) and int(m.group(1)) in flagged:
            e["flagged_attachment"] = int(m.group(1))
        out.append(e)
    return out


def upstream_links(comments: list[dict]) -> list[dict]:
    """Each other project's commit or review link, at its first mention. Uplift forms count: an author
    may cite the upstream commit only there."""
    first = {}
    for c in comments:
        for url in UPSTREAM_RE.findall(c["text"]):
            first.setdefault(url, c["count"])
    return [{"n": n, "url": url} for url, n in first.items()]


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
    rows = {f"D{r['id']}": r for r in revisions_by("ids", ids, token)}
    for e in entries:
        row = rows.get(e["revision"])
        if row is None:
            e["ai_change"] = "not visible to this token"
            continue
        f = row["fields"]
        ai = f.get("aiChange")
        e["phid"] = row["phid"]
        e["ai_change"] = ai
        e["diff_id"] = int(f["diffID"])  # a string here, while aiChange's ids are numbers
        e["created"] = f["dateCreated"]
        if diffs:
            wanted = {"diff_file": e["diff_id"]}
            if ai and ai.get("kind") == "merge-conflict":
                wanted |= {"base_diff_file": ai.get("baseDiffID"), "ai_diff_file": ai.get("changeDiffID")}
            for field, diff_id in wanted.items():
                if diff_id:
                    fetch_diff(e, field, diff_id, diffs, token)


def revisions_by(key: str, values: list, token: str) -> list[dict]:
    rows = []
    for i in range(0, len(values), 100):  # Conduit's page size limit
        rows += conduit("differential.revision.search",
                        {"constraints": {key: values[i:i + 100]}, "limit": 100}, token)["data"]
    return rows


def fetch_diff(e: dict, field: str, diff_id: int, diffs: Path, token: str) -> None:
    path = diffs / f"{e['revision']}-{diff_id}.diff"
    try:
        if not path.exists():
            path.write_text(conduit("differential.getrawdiff", {"diffID": diff_id}, token))
        e[field] = str(path)
    except (OSError, RuntimeError) as err:
        e.setdefault("read_errors", []).append(f"{field}: {err}")


OPEN = ("needs-review", "accepted", "needs-revision")  # as the dashboard's phabricator.js


def read_stacks(entries: list[dict], token: str, diffs: Path | None) -> None:
    """Adds stack_below to each entry: the open revisions under it in its stack, nearest first, each
    with its bug, its diff_id and, with diffs, its diff_file. Lando lands a stack together, so what
    they add is on the branch when this one lands: Bug 2082239's esr153 uplift used GalliumSoftpipe,
    which Bug 2103250's revision under it adds. A landed or abandoned revision ends the walk."""
    revs: dict[str, dict] = {}
    parents: dict[str, list[str]] = {}
    frontier = sorted({e["phid"] for e in entries if e.get("phid")})
    walked = set(frontier)
    while frontier:
        edges = []
        for i in range(0, len(frontier), 100):
            params = {"sourcePHIDs": frontier[i:i + 100], "types": ["revision.parent"], "limit": 100}
            while True:  # a page holds 100 edges, and a revision can have several parents
                page = conduit("edge.search", params, token)
                edges += page["data"]
                if not (after := (page.get("cursor") or {}).get("after")):
                    break
                params["after"] = after
        for edge in edges:
            parents.setdefault(edge["sourcePHID"], []).append(edge["destinationPHID"])
        found = {edge["destinationPHID"] for edge in edges}
        # A parent can be another bug's flagged revision: walked already, but not fetched here.
        if unfetched := sorted(found - set(revs)):
            revs |= {r["phid"]: r for r in revisions_by("phids", unfetched, token)}
        frontier = sorted(p for p in found - walked if p in revs and revs[p]["fields"]["status"]["value"] in OPEN)
        walked |= set(frontier)
    for e in entries:
        if not e.get("phid"):
            continue
        below, done, todo = [], set(), list(parents.get(e["phid"], []))
        while todo:
            phid = todo.pop(0)
            if phid in done:
                continue
            done.add(phid)
            r = revs.get(phid)
            if r is None:
                below.append({"revision": phid, "error": "not visible to this token"})
                continue
            if r["fields"]["status"]["value"] not in OPEN:
                continue
            item = {"revision": f"D{r['id']}", "bug": r["fields"].get("bugzilla.bug-id"),
                    "diff_id": int(r["fields"]["diffID"])}
            if diffs:
                fetch_diff(item, "diff_file", item["diff_id"], diffs, token)
            below.append(item)
            todo += parents.get(phid, [])
        e["stack_below"] = below


TRY = "https://treeherder.mozilla.org/api/project/try"
TC_QUEUE = "https://firefox-ci-tc.services.mozilla.com/api/queue/v1"


def changed_lines(diff: str) -> list[list[str]]:
    """Each file's added and removed lines in order, files sorted: equal for two diffs that make the same change."""
    files = []
    for ln in diff.split("\n"):  # splitlines() also breaks at form feeds inside a line
        if ln.startswith("diff --git "):
            files.append([ln])
        elif ln.startswith(("+", "-")) and files:
            files[-1].append(ln)
    return sorted(files)


def summarize_jobs(rows: list[dict]) -> dict:
    """The latest run of each job of a push: how many, whether all finished, the ones that didn't
    succeed, cancelled ones included, and the builds, toolchains and lints that succeeded. A decision task that succeeded alone isn't complete: its jobs
    aren't listed yet. One that failed is: nothing else will run."""
    latest = {r["job_type_name"]: r for r in sorted(rows, key=lambda r: r["id"])}
    failed = sorted(f"{n} ({r['result']}, task {r['task_id']})" for n, r in latest.items()
                    if r["state"] == "completed" and r["result"] != "success")
    return {"jobs": len(latest), "failed": failed,
            "passed": sorted(n for n, r in latest.items()
                             if n.startswith(("build-", "toolchain-", "source-test-")) and r["result"] == "success"),
            "complete": (len(latest) > 1 or bool(failed)) and all(r["state"] == "completed" for r in latest.values())}


def tested_diff(target_phid: str, token: str) -> int:
    """The diff a reviewbot try push built: its decision parameters name a Harbormaster build target,
    whose build's buildable is the diff."""
    phid = target_phid
    for method, field in (("harbormaster.target.search", "buildPHID"), ("harbormaster.build.search", "buildablePHID"),
                          ("harbormaster.buildable.search", "objectPHID")):
        phid = conduit(method, {"constraints": {"phids": [phid]}}, token)["data"][0]["fields"][field]
    return conduit("differential.diff.search", {"constraints": {"phids": [phid]}}, token)["data"][0]["id"]


def try_push(push: dict, entry: dict, token: str, channel: str, version: str) -> dict:
    rows = trainlib.fetch_json(f"{TRY}/jobs/?" + urllib.parse.urlencode({"push_id": push["id"], "count": 2000}))["results"]
    decision = next((r for r in rows if r["job_type_name"] == "Gecko Decision Task"), None)
    # A running decision task hasn't published its parameters yet.
    params = dict(re.findall(r"^(version|phabricator_diff): '?([^'\n]*)'?$", trainlib.fetch_text(
        f"{TC_QUEUE}/task/{decision['task_id']}/artifacts/public/parameters.yml"), re.M)) \
        if decision and decision["state"] == "completed" else {}
    try:
        diff_id = tested_diff(params["phabricator_diff"], token) if params.get("phabricator_diff", "null") != "null" else None
    except (OSError, RuntimeError, ValueError, KeyError, IndexError) as err:
        diff_id = f"not read: {err}"  # the jobs' results still count for something
    out = {"push": push["id"], "url": f"https://treeherder.mozilla.org/jobs?repo=try&revision={push['revision']}",
           "version": params.get("version"),
           # Release N and ESR N share a major version; only an ESR's has the suffix.
           "on_branch": params.get("version", "").split(".")[0] == version.split(".")[0]
                        and params["version"].endswith("esr") == channel.startswith("esr"),
           "diff_id": diff_id, "latest_diff": diff_id == entry.get("diff_id")}
    # Lando uploads a new diff when it lands, and developers update theirs: an older diff that makes the
    # same change still speaks for the latest one.
    if isinstance(diff_id, int) and not out["latest_diff"]:
        try:
            out["same_as_latest"] = changed_lines(conduit("differential.getrawdiff", {"diffID": diff_id}, token)) == \
                changed_lines(conduit("differential.getrawdiff", {"diffID": entry["diff_id"]}, token))
        except (OSError, RuntimeError) as err:
            out["same_as_latest"] = f"not read: {err}"
    return out | summarize_jobs(rows)


def read_try(entries: list[dict], token: str, channel: str, version: str) -> None:
    """Adds try to each entry: reviewbot's newest try push for the revision, with the diff it built and
    its jobs' results, or None when there is none (private revisions often get none)."""
    since = min(e["created"] for e in entries) - 600
    pushes = trainlib.fetch_json(f"{TRY}/push/?" + urllib.parse.urlencode(
        {"author": "reviewbot", "push_timestamp__gte": since, "count": 1000, "full": "true"}))["results"]
    oldest = pushes[-1]["push_timestamp"] if len(pushes) == 1000 else since
    for e in entries:
        # Only the push for this revision: the one for a revision above it in a stack carries its commit too.
        mine = re.compile(rf"try_task_config for https://phabricator\.services\.mozilla\.com/{e['revision']}\b")
        push = next((p for p in pushes if any(mine.search(r["comments"]) for r in p["revisions"])), None)
        if push is None:
            e["try"] = None if e["created"] >= oldest else "not searched: older than reviewbot's last 1000 try pushes"
            continue
        try:
            e["try"] = try_push(push, e, token, channel, version)
        except (OSError, RuntimeError, ValueError, KeyError, IndexError) as err:
            e["try"] = f"not read: push {push['id']}: {err}"


def channels() -> list[tuple[str, str]]:
    """(key, version) for beta, release and each ESR, from the dashboard."""
    js = ('const v=await import("./dashboard/site/lib/versions.js"); const r=await v.load(); '
          'console.log(JSON.stringify([r.beta, r.release, ...r.esrs].map(c=>[c.key, String(c.version)])))')
    out = subprocess.run(["node", "--input-type=module", "-e", js], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    return [tuple(c) for c in json.loads(out)]


def dashboard_check(channel: str, token: str | None, name: str = "uplift-requested") -> dict:
    """The dashboard's <channel>.<name>: uplift-requested, or burndown (fixed, affected, no uplift requested). With a Phabricator token each bug's flags.ai_conflict
    lists the revisions awaiting AI conflict approval in its own revisions or below them in the stack."""
    env = {**os.environ, "PHABRICATOR_API_TOKEN": token} if token else None
    r = subprocess.run(["node", "dashboard/bin/check.js", f"{channel}.{name}", "--json"],
                       cwd=ROOT, capture_output=True, text=True, env=env)
    return json.loads(r.stdout)


class Tree:
    def __init__(self, repo: Path, remote: str):
        self.repo, self.remote = repo, remote
        self._gained: dict[tuple[str, str], dict[str, set[str]]] = {}
        self._changed: dict[tuple[str, str], dict[str, list[tuple[int, int]]]] = {}
        self._main_texts: dict[str, dict[str, str | None]] = {}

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

    def lazy_missing(self, patches: list[str], branch: str, below: list[str] = ()) -> list[dict]:
        """`lazy.<name>` uses the patches add that neither they, the revisions below them in their stack
        (below, which land with them) nor the branch's file declare.

        The symbol behind a lazy getter usually exists on the branch, so grepping for its
        definition passes; what goes missing is the getter key in this file's `lazy` object, which
        on main came from a commit that wasn't uplifted (Bug 2089082 on release used lazy.A2UI,
        whose key came from Bug 2088273). Works on patch text, so it runs when `apply` conflicts:
        uplifts rebased by hand usually do.
        """
        uses: dict[tuple[str, str], int] = {}
        added: dict[str, list[str]] = {}
        for own, patch in [*((False, p) for p in below), *((True, p) for p in patches)]:
            path = None
            for line in patch.splitlines():
                if line.startswith("+++ "):
                    path = line[6:] if line.startswith("+++ b/") else None
                elif path and line.startswith("+"):
                    added.setdefault(path, []).append(line[1:])
                    if JS_FILE_RE.search(path) and own:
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

    def build_breaks(self, patches: list[str], branch: str, below: list[str] = ()) -> dict:
        """below: the diffs of the revisions under these in their stack, which land with them. A break
        one of them supplies the name or the new declaration for is dropped; their own breaks are theirs.
        They stay out of the checks themselves: missing_symbols takes names in its patches' files as
        local, so a lower revision touching an unrelated file that mentions the name would hide it."""
        added: dict[str, list[str]] = {}
        hunks: dict[str, list[tuple[int, int]]] = {}
        # Per file, each lower hunk's last line in the stack's state so far and the lines it added on net.
        shifts: dict[str, list[tuple[int, int]]] = {}

        def back(f: str, n: int) -> int:
            return n - sum(d for end, d in shifts.get(f, ()) if end < n)

        for patch in reversed(below):  # bottom first: each diff counts lines in the state the ones under it leave
            for f, hs in hunks_of(patch).items():
                def moved(n: int) -> int:
                    return n + sum(d for b, d, _, _ in hs if b < n)

                added.setdefault(f, []).extend(x for *_, lines in hs for x in lines)
                hunks.setdefault(f, []).extend((back(f, a), back(f, b)) for _, _, touched, _ in hs for a, b in touched)
                shifts[f] = [(moved(end), d) for end, d in shifts.get(f, ())] + [(moved(b) + d, d) for b, d, _, _ in hs]

        def supplied(m: dict) -> bool:
            name, lang = m["name"], m["language"]
            same = [f for f in added if SYMBOL_LANGUAGES[lang][0].search(f)
                    or (DEFINED_BY[lang] and DEFINED_BY[lang].search(f))]
            return (any(re.search(DEFINES.format(n=re.escape(name)), x) and not re.search(r"\boverride\b", x)
                        for f in same for x in added[f])
                    or any(re.search(rf"\b{re.escape(name)}\b", x) for f in m["defined_on_main_in"] for x in added.get(f, ())))

        def declared(s: dict) -> bool:
            # Like the patches' own declarations in signature_mismatches: one that takes this call's
            # count, or a hunk over a branch declaration (a changed parameter line has no name on it).
            old = self.blobs(self.ref(branch), s["declared_in"])
            for f in s["declared_in"]:
                lang = next((k for k in COMPILED if SYMBOL_LANGUAGES[k][0].search(f)), None)
                if lang and (any(lo <= s["arguments"] <= hi
                                 for lo, hi in decl_arities("\n".join(added.get(f, ())), s["name"], lang))
                             or any(a <= last and first <= b for first, last in decl_lines(old[f] or "", s["name"], lang)
                                    for a, b in hunks.get(f, ()))):
                    return True
            return False

        return {"missing_symbols": [m for m in self.missing_symbols(patches, branch) if not supplied(m)],
                "signature_mismatches": [s for s in self.signature_mismatches(patches, branch, back) if not declared(s)]}

    def missing_symbols(self, patches: list[str], branch: str) -> list[dict]:
        """Names the patches' added lines use that a file of the same language gained on main since the
        branch point and the branch's copy of that file lacks, unless more than two of the branch's
        files of that language have the name. Purely mechanical, so a patch that can't build gets the
        same answer on every run.

        A tree-wide name grep is fooled by a same-named member elsewhere: Bug 2095616's esr153 gtest
        overrode gfxFont::InitMetricsFromPlatform from Bug 2068976, and esr153 has a method of that
        name only in gfxMacFont.h. Names already in the branch's copies of the touched files are
        taken as local, which keeps out a new test's locals that happen to match something on main.
        Works on patch text, so it runs when `apply` conflicts.
        """
        # Code the patches add in another language that can define a name for this one (WebIDL and IDL
        # bindings, the C++ behind a JS call, Rust behind C++): a name defined there is theirs. A docs
        # line or a comment naming it is not.
        all_added: dict[str, set[str]] = {}
        for patch in patches:
            path = None
            for line in patch.splitlines():
                if line.startswith("+++ "):
                    path = line[6:] if line.startswith("+++ b/") else None
                elif path and line.startswith("+"):
                    all_added.setdefault(path, set()).update(IDENT_RE.findall(C_NOISE_RE.sub(" ", line[1:])))
        result = []
        for lang, (files_re, globs, noise_re) in SYMBOL_LANGUAGES.items():
            defined_by = DEFINED_BY[lang]
            elsewhere = set().union(*(ids for f, ids in all_added.items() if defined_by and defined_by.search(f)))
            used: set[str] = set()
            own: dict[str, set[str]] = {}
            added: list[str] = []
            for patch in patches:
                path = None
                for line in patch.splitlines():
                    if line.startswith("+++ "):
                        path = line[6:] if line.startswith("+++ b/") else None
                        if path:
                            own.setdefault(path, set())
                    elif path and line.startswith("+") and files_re.search(path):
                        ids = set(IDENT_RE.findall(noise_re.sub(" ", line[1:])))
                        added.append(line[1:])
                        used |= ids
                        own[path] |= ids
            if not used:
                continue
            known = set().union(*(IDENT_RE.findall(t) for t in self.blobs(self.ref(branch), sorted(own)).values() if t))
            candidates = used - known
            if not candidates:
                continue
            hits = {f: (ids & candidates) - own.get(f, set()) for f, ids in self.gained(branch, lang).items()}
            hits = {f: ids for f, ids in hits.items() if ids}
            copies = self.blobs(self.ref(branch), sorted(hits))
            missing: dict[str, list[str]] = {}
            for f, ids in hits.items():
                for name in ids - (set(IDENT_RE.findall(copies[f])) if copies[f] is not None else set()):
                    missing.setdefault(name, []).append(f)
            if not missing:
                continue
            # More than two branch files with the name: a common name, not a missing one. One or two is
            # the gfxMacFont.h case above: reported, with where the branch has it.
            rc, out, _ = trainlib.git_rc(self.repo, "grep", "-I", "-o", "-w", "-F",
                                         *(a for n in sorted(missing) for a in ("-e", n)),
                                         self.ref(branch), "--", *globs)
            where: dict[str, set[str]] = {}
            for line in out.splitlines() if rc == 0 else []:
                parts = line.split(":", 1)[-1].rsplit(":", 1)
                if len(parts) == 2:
                    where.setdefault(parts[1], set()).add(parts[0])
            for name, defined in sorted(missing.items()):
                if len(where.get(name, ())) > 2:
                    continue
                # Moved on main (the diff has no rename detection): the branch has it at the old path.
                if {Path(f).name for f in defined} & {Path(f).name for f in where.get(name, ())}:
                    continue
                if name in elsewhere or any(re.search(DEFINES.format(n=re.escape(name)), line)
                                            and not re.search(r"\boverride\b", line) for line in added):
                    continue
                rc, out, _ = trainlib.git_rc(self.repo, "log", "--reverse", "--format=%h%x1f%s", "-S", name,
                                             f"{self.ref(branch)}..{self.ref('main')}", "--", defined[0])
                first = out.splitlines()[0].split("\x1f") if rc == 0 and out.strip() else None
                result.append({"language": lang, "name": name,
                               "used_in": sorted(f for f, ids in own.items() if name in ids),
                               "defined_on_main_in": defined, "elsewhere_on_branch": sorted(where.get(name, ())),
                               "added_on_main_by": {"sha": first[0], "subject": first[1],
                                                    "bugs": bugs_of(first[1])} if first else None})
        return result

    def gained(self, branch: str, lang: str) -> dict[str, set[str]]:
        """Per file of the language, the names on lines main added since the branch point."""
        key = (branch, lang)
        if key not in self._gained:
            _, globs, noise_re = SYMBOL_LANGUAGES[lang]
            gained: dict[str, set[str]] = {}
            changed: dict[str, list[tuple[int, int]]] = {}
            path = None
            # Streamed: on esr115 the diff is hundreds of MB. errors="replace": the tree has Latin-1
            # sources, which trainlib.git's strict decode rejects.
            proc = subprocess.Popen(["git", "-C", str(self.repo), "diff", "-U0", "--no-color", "--no-renames",
                                     f"{self.ref(branch)}...{self.ref('main')}", "--", *globs],
                                    stdout=subprocess.PIPE, text=True, errors="replace")
            for line in proc.stdout:
                line = line.rstrip("\n")
                if line.startswith("+++ "):
                    path = line[6:] if line.startswith("+++ b/") else None
                elif path and line.startswith("@@"):
                    m = NEW_HUNK_RE.match(line)
                    start, count = int(m.group(1)), int(m.group(2) or 1)
                    changed.setdefault(path, []).append((start, start + max(count, 1) - 1))
                elif path and line.startswith("+"):
                    gained.setdefault(path, set()).update(IDENT_RE.findall(noise_re.sub(" ", line[1:])))
            if proc.wait():
                raise RuntimeError(f"git diff {self.ref(branch)}...{self.ref('main')} failed")
            self._gained[key] = gained
            self._changed[key] = changed
        return self._gained[key]

    def signature_mismatches(self, patches: list[str], branch: str, back=lambda f, n: n) -> list[dict]:
        """Calls in the patches' added compiled-language lines whose argument count fits a declaration
        main changed since the branch point and none of the branch's declarations of that name.

        Bug 2095616's esr153 gtest called gfxFontconfigFontEntry(name, pattern), the constructor
        Bug 2064703 left on main; esr153's still takes a third argument, aIgnoreFcCharmap. Declarations
        are read only in files main changed lines naming the callee, in both copies, so an unrelated
        overload elsewhere doesn't count. C++ callers also see Rust declarations (FFI). Purely
        mechanical, like missing_symbols.
        """
        calls: dict[str, list[tuple[int, str, bool, str]]] = {}
        names_in: dict[str, set[str]] = {}
        added_text: dict[str, str] = {}
        old_ranges: dict[str, list[tuple[int, int]]] = {}
        for patch in patches:
            for f, hs in hunks_of(patch).items():
                # back: from the state the stack below leaves to the branch's lines, which decl_lines reads.
                old_ranges.setdefault(f, []).extend((back(f, a), back(f, b)) for _, _, touched, _ in hs
                                                    for a, b in touched)
            path, lines = None, []
            for line in patch.splitlines() + ["+++ end"]:
                if path and line.startswith("@@"):
                    if lines and lines[-1] != "\0":
                        lines.append("\0")
                elif line.startswith("+++ "):
                    if path:
                        added_text[path] = added_text.get(path, "") + "\n".join(x for x in lines if x != "\0") + "\n"
                    lang = next((k for k in COMPILED if path and SYMBOL_LANGUAGES[k][0].search(path)), None)
                    if lang:
                        text = "\n".join(SYMBOL_LANGUAGES[lang][2].sub(" ", x) for x in lines)
                        names_in.setdefault(path, set()).update(IDENT_RE.findall(text))
                        # Each run of consecutive added lines on its own: a call that continues into
                        # context lines doesn't close in its run, and is skipped rather than closed by
                        # a parenthesis from another hunk.
                        for run in text.split("\0"):
                            for name, n, method in call_sites(run):
                                calls.setdefault(name, []).append((n, path, method, lang))
                    path, lines = (line[6:] if line.startswith("+++ b/") else None), []
                elif path and line.startswith("+"):
                    lines.append(line[1:])
                elif path and lines and lines[-1] != "\0":
                    lines.append("\0")
        if not calls:
            return []
        # Where main changed a declaration of a called name: a declaration whose span overlaps a
        # changed line. The name's own line is often unchanged (only a parameter line was). Only the
        # changed files that name a callee are read: all of them is ~470 MB on esr115.
        callee_re = re.compile(rf"\b({'|'.join(sorted(map(re.escape, calls)))})\s*(?:<[^()]*>)?\s*\(")
        rc, out, _ = trainlib.git_rc(self.repo, "grep", "-I", "-l", "-w", "-F",
                                     *(a for n in sorted(calls) for a in ("-e", n)), self.ref("main"), "--",
                                     *(g for lang in COMPILED for g in SYMBOL_LANGUAGES[lang][1]))
        naming = {line.split(":", 1)[1] for line in out.splitlines()} if rc == 0 else set()
        homes: dict[str, dict[str, str]] = {}
        for lang in COMPILED:
            self.gained(branch, lang)
            changed = {f: r for f, r in self._changed[(branch, lang)].items() if f in naming}
            texts = self._main_texts.setdefault(lang, {})
            texts |= self.blobs(self.ref("main"), sorted(set(changed) - set(texts)))
            for f, ranges in changed.items():
                text = texts.get(f)
                if not text:
                    continue
                for m in callee_re.finditer(text):
                    got = decl_at(text, m.start(1), m.group(1), lang)
                    if not got:
                        continue
                    first, last = text.count("\n", 0, m.start()) + 1, text.count("\n", 0, got[2]) + 1
                    if any(a <= last and first <= b for a, b in ranges):
                        homes.setdefault(m.group(1), {})[f] = lang
        old = self.blobs(self.ref(branch), sorted({f for h in homes.values() for f in h}))
        result = []
        for name, hs in sorted(homes.items()):
            if len(hs) > 2:  # a common name: which declaration a call means is unknowable here
                continue
            # The patch changes or adds a declaration of it itself: an uplift carrying its own
            # signature change calls the new signature, which it brings along.
            if any(decl_arities(added_text.get(f, ""), name, lang) or
                   any(a <= last and first <= b for first, last in decl_lines(old[f] or "", name, lang)
                       for a, b in old_ranges.get(f, ())) for f, lang in hs.items()):
                continue
            new = {f: self._main_texts[lang][f] for f, lang in hs.items()}
            for n, used_in, method, caller in calls[name]:
                # A call on an object counts only declarations in a class its file names; anything
                # else is some other class's method of the same name. And only languages the caller
                # can call into.
                owners = names_in[used_in] if method else None
                seen = {f: lang for f, lang in hs.items() if lang in CAN_CALL[caller]}
                on_branch = sorted({a for f, lang in seen.items() if old[f]
                                    for a in decl_arities(old[f], name, lang, owners)})
                on_main = sorted({a for f, lang in seen.items() for a in decl_arities(new[f], name, lang, owners)})
                if not on_branch or not on_main or on_branch == on_main:
                    continue
                if any(lo <= n <= hi for lo, hi in on_main) and not any(lo <= n <= hi for lo, hi in on_branch):
                    result.append({"name": name, "arguments": n, "used_in": used_in, "declared_in": sorted(seen),
                                   "branch_takes": on_branch, "main_takes": on_main,
                                   "changed_on_main_by": self.first_change(branch, name, seen)})
                    break
        return result

    def first_change(self, branch: str, name: str, homes: dict[str, str]) -> dict | None:
        """The first main commit after the branch point where `name`'s declarations take other counts."""
        for f, lang in sorted(homes.items()):
            shas = self.git("log", "--reverse", "--format=%h", f"{self.ref(branch)}..{self.ref('main')}", "--", f).split()
            base = self.blobs(self.ref(branch), [f])[f]
            before = sorted(set(decl_arities(base, name, lang))) if base else []
            texts = self.blobs("", [f"{sha}:{f}" for sha in shas])
            for sha in shas:
                text = texts[f"{sha}:{f}"]
                if text and sorted(set(decl_arities(text, name, lang))) != before:
                    subject = self.git("log", "-1", "--format=%s", sha).strip()
                    return {"sha": sha, "subject": subject, "bugs": bugs_of(subject)}
        return None

    def blobs(self, ref: str, paths: list[str]) -> dict[str, str | None]:
        """Each path's text at ref (None where it doesn't exist), from one `git cat-file --batch`. An
        empty ref takes each path as a full `<rev>:<path>` spec."""
        specs = [f"{ref}:{p}" if ref else p for p in paths]
        out = subprocess.run(["git", "-C", str(self.repo), "cat-file", "--batch"], check=True, capture_output=True,
                             input="".join(f"{x}\n" for x in specs).encode()).stdout
        texts, pos = {}, 0
        for p in paths:
            end = out.index(b"\n", pos)
            head = out[pos:end].split()
            if len(head) == 3:  # "<sha> <type> <size>", then the content
                size = int(head[2])
                body = out[end + 1:end + 1 + size]
                texts[p] = body.decode(errors="replace") if head[1] == b"blob" else None
                pos = end + 1 + size + 1
            else:  # "<object> missing"
                texts[p] = None
                pos = end + 1
        return texts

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
        "comments": readable_comments(comments, {a["attachment"] for a in uplift}),
        "upstream": upstream_links(comments),
        "uplift": {"attachments": uplift, "form": latest_form(comments, channel)},
        "landings": {"main": main, "branch": on_branch,
                     # On a newer branch: main landings it has as ancestors (they landed before it
                     # was cut), plus its own uplifts.
                     "newer": {n: [c for c in live if tree.is_ancestor(c["sha"], tree.ref(n))]
                               + tree.landings(bug, f"{main_ref}..{tree.ref(n)}") for n in newer}},
        "pending": pending,
        "apply": tree.apply([c["sha"] for c in pending], branch) if pending else None,
        "lazy_missing": None,  # filled in by main(), like build_breaks
        "build_breaks": None,  # filled in by main(), once the uplift diffs are or aren't downloaded
        "churn_before": churn_before,
        "churn_after": churn_after,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("channel", help="beta, release or esrNNN")
    ap.add_argument("bugs", nargs="*", help="default: the dashboard's <channel>.uplift-requested")
    ap.add_argument("--repo", help="Firefox checkout (default: the relnotes scripts' one)")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--fixed-newer", action="store_true",
                    help="only the bugs the dashboard's filters for fixed on a newer channel pass (any of them)")
    ap.add_argument("--burndown", action="store_true",
                    help="the dashboard's <channel>.burndown (fixed, affected, no uplift requested) instead of the pending requests")
    ap.add_argument("--counts", action="store_true", help="print how many bugs there are with and without --fixed-newer, and in the burndown, and stop")
    ap.add_argument("--diffs", type=Path, help="write each uplift revision's raw diff to this directory")
    args = ap.parse_args()

    versions = dict(channels())
    keys = list(versions)
    if args.channel not in keys:
        sys.exit(f"error: no channel {args.channel}; the dashboard has {', '.join(keys)}")
    # Branches closer to Nightly: an ESR request's patch may already be on release and beta.
    newer = [k for k in keys[:keys.index(args.channel)] if not k.startswith("esr")]

    token = phab_token()
    if args.burndown and args.fixed_newer:
        sys.exit("error: --fixed-newer filters the uplift requests; the burndown has no such filter")
    check_name = "burndown" if args.burndown else "uplift-requested"
    check = dashboard_check(args.channel, token, check_name)
    if check.get("state") != "ok" and (args.counts or args.fixed_newer or not args.bugs):
        sys.exit(f"error: {args.channel}.{check_name}: {check.get('message') or check.get('state')}")
    labels = check.get("filters", [])
    # The ESR-only filter reads Phabricator: without it those bugs would drop out silently.
    if (args.counts or args.fixed_newer) and check.get("esr_only", "ok") != "ok":
        sys.exit(f"error: the ESR-only filter could not be applied ({check['esr_only']}): needs a Phabricator token")
    in_scope = [str(b["id"]) for b in check.get("bugs", []) if not args.fixed_newer or any(b["filters"])]
    if args.counts:
        if args.burndown:
            print(json.dumps({"burndown": len(check["bugs"]), "capped": check.get("capped", False)}))
            return
        burndown = dashboard_check(args.channel, token, "burndown")
        print(json.dumps({"all": len(check["bugs"]), "fixed_newer": sum(any(b["filters"]) for b in check["bugs"]),
                          "filters": labels,
                          "burndown": len(burndown.get("bugs", [])) if burndown.get("state") == "ok" else None,
                          "burndown_capped": burndown.get("capped", False)}))
        return

    tree = Tree(trainlib.resolve_repo(args.repo), trainlib.gecko_remote())
    if not args.no_fetch:
        trainlib.fetch_origin(tree.repo, "Landings and churn may be out of date.", remote=tree.remote)
    uplifted = tree.uplifted_bugs(args.channel)

    stack = ({str(b["id"]): b["flags"].get("ai_conflict") for b in check["bugs"]}
             if check.get("state") == "ok" and check.get("ai_conflict") == "ok" else None)

    out = {"channel": args.channel, "repo": str(tree.repo),
           "branch_head": tree.git("log", "-1", "--format=%h %cs", tree.ref(args.channel)).strip(),
           "scope": ("burndown: fixed, affected, no uplift requested" if args.burndown and not args.bugs else
                     ("fixed on a newer channel: " + " or ".join(labels)) if args.fixed_newer and not args.bugs else "all pending"),
           "bugs": [], "errors": []}
    for bug in args.bugs or in_scope:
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
        try:
            read_stacks(entries, token, args.diffs)
        except (OSError, RuntimeError, ValueError, KeyError) as e:
            for x in entries:
                x["stack_below"] = f"not read: {e}"
        # Evidence when it's there, never a reason to stop: the review goes on without it.
        if read := [e for e in entries if "created" in e]:
            try:
                read_try(read, token, args.channel, versions[args.channel])
            except (OSError, RuntimeError, ValueError, KeyError) as e:
                out["try"] = f"not read: {e}"
    for e in entries:
        # Every attachment gets try, so an absent key never passes for "no push found".
        e.setdefault("try", out.get("try") or out.get("ai_change") or f"not read: revision {e.get('ai_change')}")
    for b in out["bugs"]:
        atts = [e for e in b["uplift"]["attachments"] if e.get("revision")]
        own = {e["revision"] for e in atts}
        stack = {s["revision"]: s for e in atts if isinstance(e.get("stack_below"), list)
                 for s in e["stack_below"] if s["revision"] not in own}
        below = [Path(s["diff_file"]).read_text() for s in stack.values() if s.get("diff_file")]
        if atts and all(e.get("diff_file") for e in atts):
            patches = [Path(e["diff_file"]).read_text() for e in atts]
            b["lazy_missing"] = {"source": "uplift", "missing": tree.lazy_missing(patches, args.channel, below)}
            b["build_breaks"] = {"source": "uplift", **tree.build_breaks(patches, args.channel, below)}
        elif b["pending"]:
            patches = [tree.git("show", "--format=", c["sha"]) for c in b["pending"]]
            b["lazy_missing"] = {"source": "main", "missing": tree.lazy_missing(patches, args.channel, below)}
            b["build_breaks"] = {"source": "main", **tree.build_breaks(patches, args.channel, below)}
    json.dump(out, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
