#!/usr/bin/env python3
"""Checks for uplift-facts.py's parsing, on text from real bugs. Run: python3 scripts/uplift/test_uplift_facts.py"""

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("uplift_facts", Path(__file__).with_name("uplift-facts.py"))
uf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uf)

# A commit lands the bugs before " - ", not ones its subject mentions later.
assert uf.bugs_of("Bug 2078555: Part 1 - Version ModuleLoadInfo where it crosses binaries r=yjuglaret") == ["2078555"]
assert uf.bugs_of("Bug 2079560, Bug 2080718 - Fix both r=x") == ["2079560", "2080718"]
assert uf.bugs_of("Bug 2078664 - Move mozglue.dll, see bug 2078555 r=bhearsum") == ["2078664"]
assert uf.bugs_of('Revert "Bug 2030810 - add previousSessionEnd" for causing failures') == ["2030810"]

# The form, with a continuation line, from bug 2079560 comment 12.
form = uf.parse_form("""### firefox-beta Uplift Approval Request
- **User impact if declined/Reason for urgency**: Fixes a lockup scenario in the partial generation.

Nightly is currently using
- **Code covered by automated testing?**: yes
- **Steps to reproduce for manual QE testing**:
- **Risk associated with taking this patch**: low""")
assert form["User impact if declined/Reason for urgency"] == (
    "Fixes a lockup scenario in the partial generation. Nightly is currently using")
assert form["Code covered by automated testing"] == "yes"
assert form["Steps to reproduce for manual QE testing"] == ""
assert form["Risk associated with taking this patch"] == "low"

comments = [
    {"count": 7, "text": "### firefox-beta Uplift Approval Request\n- **Risk associated with taking this patch**: medium"},
    {"count": 8, "text": "Created attachment 9663325\nBug 2080718: Always remove listeners.\n\n\n"
                         "Original Revision: https://phabricator.services.mozilla.com/D333543"},
    {"count": 9, "text": "Created attachment 9659219\nBug 2080718: Always remove listeners. r?asuth!"},
    {"count": 11, "text": "### firefox-beta Uplift Approval Request\n- **Risk associated with taking this patch**: low"},
    {"count": 12, "text": "### firefox-release Uplift Approval Request\n- **Risk associated with taking this patch**: high"},
]
assert uf.original_revisions(comments) == {9663325: "D333543"}
latest = uf.latest_form(comments, "beta")
assert (latest["comment"], latest["count"], latest["Risk associated with taking this patch"]) == (11, 2, "low")
assert uf.latest_form(comments, "esr115") is None

assert uf.strip_trailer("Bug 2074601 - Detect current selected tab r=ngrato,omc-reviewers") == \
    uf.strip_trailer("Bug 2074601 - Detect current selected tab  a=RyanVM") == "Bug 2074601 - Detect current selected tab"

# A retried job counts once, by its latest run; a lint that failed is listed with its result.
jobs = uf.summarize_jobs([
    {"id": 1, "job_type_name": "build-win64/opt", "task_id": "A", "state": "completed", "result": "exception"},
    {"id": 3, "job_type_name": "build-win64/opt", "task_id": "A", "state": "completed", "result": "success"},
    {"id": 2, "job_type_name": "source-test-mozlint-eslint", "task_id": "B", "state": "completed", "result": "testfailed"},
    {"id": 4, "job_type_name": "build-linux64/opt", "task_id": "C", "state": "running", "result": "unknown"},
])
assert jobs == {"jobs": 3, "complete": False, "passed": ["build-win64/opt"], "failed": ["source-test-mozlint-eslint (testfailed, task B)"]}

# A cancelled job proves nothing, and a decision task alone means the jobs aren't listed yet.
assert uf.summarize_jobs([
    {"id": 1, "job_type_name": "Gecko Decision Task", "task_id": "D", "state": "completed", "result": "success"},
    {"id": 2, "job_type_name": "build-linux64/opt", "task_id": "E", "state": "completed", "result": "usercancel"},
])["failed"] == ["build-linux64/opt (usercancel, task E)"]
assert not uf.summarize_jobs([{"id": 1, "job_type_name": "Gecko Decision Task", "state": "completed",
                               "result": "success"}])["complete"]
# A decision task that failed alone is a finished push, not one still running.
assert uf.summarize_jobs([{"id": 1, "job_type_name": "Gecko Decision Task", "task_id": "D", "state": "completed",
                           "result": "busted"}]) == {"jobs": 1, "failed": ["Gecko Decision Task (busted, task D)"], "passed": [],
                                                      "complete": True}

# Lando's landing re-upload changes only context and hunk positions, not the change. The same lines in
# another file, or a removed `-- ` comment that reads like a header, are a different change.
a = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n ctx\n-old\n+new\n"
b = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -7,2 +7,2 @@\n other\n-old\n+new\n"
assert uf.changed_lines(a) == uf.changed_lines(b) != uf.changed_lines(a.replace("+new", "+newer"))
assert uf.changed_lines(a) != uf.changed_lines(a.replace(" a/f", " a/g").replace(" b/f", " b/g"))
assert uf.changed_lines(a) == uf.changed_lines(a + "\n")  # a blank line is no change
assert uf.changed_lines(a.replace("+new", "+x\x0cA")) != uf.changed_lines(a.replace("+new", "+x\x0cB"))
two = a.replace("+new", "+init();\n+use();")
assert uf.changed_lines(two) != uf.changed_lines(a.replace("+new", "+use();\n+init();"))  # order within a file counts
assert uf.changed_lines(two + "diff --git a/g b/g\n+z\n") == uf.changed_lines("diff --git a/g b/g\n+z\n" + two)  # file order doesn't
assert uf.changed_lines(a.replace("-old", "--- drop x")) != uf.changed_lines(a.replace("-old", "--- keep y"))

# Comments: uplift forms and status-noise accounts dropped, people with "bot" in their name kept; only the
# comment that created a flagged attachment is marked, not a reply on it; long ones cut.
# Upstream links: other projects' commits and reviews, uplift forms included, at their first mention; Firefox's own repos, and
# pages that are neither a commit nor a review, are not upstream.
people = [
    {"count": 0, "creator": "reporter@example.com", "text": "x" * (uf.COMMENT_CAP + 1), "attachment_id": None},
    {"count": 14, "creator": "phab-bot@bmo.tld",
     "text": "### firefox-beta Uplift Approval Request\n- **Explanation of risk level**: cherry-pick of https://crrev.com/c/6123456"},
    {"count": 15, "creator": "release-mgmt-account-bot@mozilla.tld", "text": "Set status flags"},
    {"count": 16, "creator": "intermittent-bug-filer@mozilla.bugs", "text": "Filed by: treeherder\nfailure log"},
    {"count": 17, "creator": "pulsebot@bmo.tld", "text": "Pushed by dev@example.com:\nhttps://hg.mozilla.org/integration/autoland/rev/b6e86e85de"},
    {"count": 18, "creator": "orangefactor@bots.tld", "text": "5 automatic failures in the last 7 days"},
    {"count": 19, "creator": "dev@example.com", "text": "  \n"},
    {"count": 20, "creator": "ahale@mozilla.com", "attachment_id": 9705412,
     "text": "Created attachment 9705412\n(secure)\n\nThis is an application of the library changes found in\n"
             "https://github.com/google/angle/commit/dea3e5235589ee6e5e15f3058545c403cf015d06"},
    {"count": 21, "creator": "botond@mozilla.com", "attachment_id": None,
     "text": "See https://github.com/mozilla/cubeb/pull/874, (https://github.com/google/angle/commit/dea3e5235589ee6e5e15f3058545c403cf015d06) "
             "and https://github.com/mozilla-firefox/firefox/commit/628da6805ea2, https://github.com/mozilla/gecko-dev/commit/abc1234, "
             "https://github.com/mozilla-mobile/firefox-android/pull/9, https://github.com/mozilla/application-services/pull/5"},
    {"count": 22, "creator": "tom@mozilla.com", "attachment_id": 9705412,
     "text": "Comment on attachment 9705412\n(secure)\n\nUpstream: https://chromium-review.googlesource.com/c/angle/angle/+/612345; "
             "https://chromium.googlesource.com/angle/angle/+/dea3e52358; "
             "https://gitlab.freedesktop.org/mesa/mesa/-/merge_requests/31415; https://code.videolan.org/videolan/dav1d/-/commit/abcdef1234. "
             "Source: https://chromium.googlesource.com/angle/angle/+/main/src/libANGLE/Buffer.cpp"},
    {"count": 23, "creator": "reporter@example.com", "attachment_id": 9600001, "text": "Created attachment 9600001\npoc.py"},
]
kept = uf.readable_comments(people, {9705412})
assert [c["n"] for c in kept] == [0, 20, 21, 22, 23]
assert kept[0]["truncated"] and len(kept[0]["text"]) == uf.COMMENT_CAP and "truncated" not in kept[1]
assert kept[1]["flagged_attachment"] == 9705412
assert not any("flagged_attachment" in c for c in kept[2:])
assert uf.upstream_links(people) == [
    {"n": 14, "url": "https://crrev.com/c/6123456"},
    {"n": 20, "url": "https://github.com/google/angle/commit/dea3e5235589ee6e5e15f3058545c403cf015d06"},
    {"n": 21, "url": "https://github.com/mozilla/cubeb/pull/874"},
    {"n": 21, "url": "https://github.com/mozilla/application-services/pull/5"},
    {"n": 22, "url": "https://chromium-review.googlesource.com/c/angle/angle/+/612345"},
    {"n": 22, "url": "https://chromium.googlesource.com/angle/angle/+/dea3e52358"},
    {"n": 22, "url": "https://gitlab.freedesktop.org/mesa/mesa/-/merge_requests/31415"},
    {"n": 22, "url": "https://code.videolan.org/videolan/dav1d/-/commit/abcdef1234"},
], uf.upstream_links(people)

print("ok")
