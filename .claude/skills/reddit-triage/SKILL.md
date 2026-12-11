---
name: reddit-triage
description: Post-release Reddit triage for a Firefox release. Finds the r/firefox "Firefox NNN released" thread and recent subreddit posts (plus related Firefox subreddits when needed), pulls comment threads, extracts user-reported problems, de-dupes and groups them by topic to spot trends, links each to a matching Bugzilla bug, and buckets them (Act now / Worth a look / New, no ticket / Not actionable). Gets Reddit threads through the user's logged-in Firefox using a bundled add-on, so the user only pastes thread links. Supports re-runs that report only what is new since the last pull. Use when the user says things like "analyze the reddit thread for the release", "what's reddit saying about the new release", "post-release reddit digest", "reddit triage", pasted reddit thread links, "any new ones?", or "let's do this again" after a previous run.
---

# Reddit Triage

After a Firefox release ships, read the r/firefox release thread and the rest of the subreddit for user-reported problems with the new version, and turn them into a short, actionable triage list for release management: what to act on, what already has a ticket, what's trending, and what's noise. Every item carries a **Reddit permalink** and, where one exists, a **matching bug**.

**Scope: read and report only.** Never post or reply on Reddit, and never modify Bugzilla (no comments, flags, needinfos, status changes). When an action is warranted (ask a reporter for details, file a bug, request an uplift), list it under Next steps for the user to take.

## Inputs

- **Release version (`NNN`).** Use the version the user names. Otherwise use the current release from product-details (`https://product-details.mozilla.org/1.0/firefox_versions.json`, `LATEST_FIREFOX_VERSION`; take the major). Derive `NNN-1` (previous release) and `NNN+1` / `NNN+2` (beta / nightly) from it. Never carry a version number over from a previous run or from examples.
- **Window.** Default: release time → now. Major releases go out around 13:00 UTC (9am ET); the release thread's creation time is a good anchor. The user works in US Eastern time, so "since 9am" means 13:00 UTC (12:00 UTC outside daylight saving). Convert, and state the window in UTC in the output.
- **Threads or saved exports (optional).** The user may name thread URLs, or give paths to `.json` files or a folder they saved from their browser. Paths are parsed directly. URLs are threads to open through the browser (see "Browser export mode"), in addition to the release thread.
- **Re-run mode.** If this conversation already contains a run, don't redo the full analysis; report only what's new since the last pull plus status changes on tracked bugs (see "Re-runs").

## Acquiring Reddit data

**Default: "Browser export mode" below.** The direct-fetch notes in this section apply only if the user says fetching Reddit works again.

1. **Only the Atom feeds work.** `reddit.com/.../*.json`, `api.reddit.com` and `old.reddit.com` return 403/302 to curl regardless of User-Agent. Use `.rss`:
   - Newest subreddit posts: `https://www.reddit.com/r/<sub>/new/.rss?limit=100` (about 100 posts, roughly 1.5–3 days on r/firefox).
   - A post with its comments: `https://www.reddit.com/r/<sub>/comments/<post_id>/.rss?sort=new&limit=500`
   - One comment with its parents (for replies that only make sense with what they answer): `https://www.reddit.com/r/<sub>/comments/<post_id>/_/<comment_id>/.rss?context=5`
   - Search: `https://www.reddit.com/r/<sub>/search/.rss?q=<terms>&restrict_sr=1&sort=new&limit=100`
2. **Rate limiting is aggressive.** Expect HTTP 429 on roughly every other request, with a 0-byte body, so check status *and* size. Fetch sequentially with ~20s between requests and retry 429s after ~22s, up to 10 times. Run fetch loops with `run_in_background` (foreground `sleep` is blocked) and wait for the completion notification rather than polling. A browser-like UA works:
   ```sh
   UA="Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:140.0) Gecko/20100101 Firefox/140.0"
   fetch(){ for i in $(seq 1 10); do code=$(curl -s -A "$UA" -o "$2" -w '%{http_code}' "$1"); \
     [ "$code" = 200 ] && [ "$(wc -c <"$2")" -gt 500 ] && { echo "ok $2"; return; }; sleep 22; done; echo "FAILED $1"; }
   ```
3. **Parsing.** Each Atom `<entry>` has `title`, `updated`, `author/name`, `link@href` (the permalink) and `content` (HTML-escaped body). Strip tags, unescape, and drop the "submitted by" trailer. The comment ID is the last path segment of the permalink (`.../pgh57k8/`); keep the set of seen IDs, since that is how re-runs find new items. A few lines of inline `python3 -I` ElementTree is enough. Don't build a classifier; read the text yourself.
4. **Scratch goes in `mktemp -d`**, never in this repo or the Gecko checkout. Keep the parser in a different temp directory from the downloaded feeds and pass feed paths as arguments.
5. **Portability.** The snippets assume a bash-compatible shell: macOS, Linux, WSL, or Git Bash (which Claude Code uses on native Windows and which ships `curl`, `mktemp`, `seq` and `wc`). The User-Agent only needs to look like a real browser; it doesn't have to match the OS you run on. On Windows, Python is often `python` or `py` rather than `python3`, so check with `command -v python3 python py` and use whichever exists. Under PowerShell, translate the snippets rather than running them as written.

### Browser export mode (default)

Reddit blocks fetches from this machine. Curl gets 403 or 429, and the user's permission settings refuse Reddit requests outright. So get the data through the user's own Firefox, which is logged in to Reddit, and **don't fetch Reddit directly**. Use the `.rss` route above only if the user says direct fetching works again. The user should only have to paste thread links.

**The add-on does the saving.** `extension/` in this skill is a small Firefox add-on. When a tab loads a `reddit.com/….json` URL that carries `relman_export=1`, the add-on downloads it to `~/Downloads/reddit-export/` through the browser, so the user's Reddit session is used, and closes the tab. Tabs without the marker are left alone. If Reddit returns an empty or HTML page instead (a block or login page), the add-on deletes the file and leaves the tab open. File names are fixed: `/r/<sub>/comments/<id>/.json?…&sort=<s>` is saved as `<id>-<s>.json` (`default` when there's no `sort`). A re-run overwrites the earlier file.

**Which Firefox.** The user runs several Firefox versions side by side (Release, Beta, Nightly, Developer Edition), and no app is called plain "Firefox", so `open -a Firefox` fails. Send the tabs to the one that has the add-on loaded. It has been **Firefox Beta**. If unsure, list the running ones (`ps -axo command | grep -E '^/Applications/Firefox[^/]*\.app/Contents/MacOS/firefox' | grep -v contentproc`) and ask once.

**Only thread pages work.** Reddit blocks its listing endpoints even in a logged-in browser. That covers `/r/<sub>/new/.json`, `/new.json`, `old.reddit.com` and `/search/.json`, which show "blocked" or come back empty. So the skill can't find new posts by itself. Work from the thread links the user gives, plus threads linked from bugs or comments. Each run, ask the user to paste any new r/firefox posts that look like problem reports.

1. **Build the URL list** from the thread links. Take the post ID from `/comments/<id>/`; `redd.it/<id>` and `/s/` share links work too. For each thread:
   `https://www.reddit.com/r/<sub>/comments/<id>/.json?limit=500&sort=new&relman_export=1`
   For a busy thread with collapsed comments (see step 4), also open the same URL with `sort=top`.
2. **Stamp, open the tabs and wait.** Opening a page in the user's browser is a local action, not a fetch from this machine. The shell is zsh, which doesn't split a space-separated string into words, so use arrays:
   ```sh
   D=~/Downloads/reddit-export; mkdir -p "$D"; touch "$D/.stamp"
   ids=(<id1> <id2> ...); urls=()
   for id in "${ids[@]}"; do urls+=("https://www.reddit.com/r/firefox/comments/$id/.json?limit=500&sort=new&relman_export=1"); done
   open -a "Firefox Beta" "${urls[@]}"
   ```
   Then wait in a background Bash loop (`run_in_background`), which notifies you when it finishes, rather than polling. Count a file only if it's newer than the stamp and not empty. Time out after about 90 seconds:
   ```sh
   D=~/Downloads/reddit-export; want=(<id1> <id2> ...)
   for i in $(seq 1 90); do miss=(); for id in "${want[@]}"; do
     [ -n "$(find "$D" -name "$id-new.json" -newer "$D/.stamp" -size +0)" ] || miss+=("$id"); done
     [ ${#miss[@]} -eq 0 ] && { echo "ALL ARRIVED after ${i}s"; exit 0; }; sleep 1; done
   echo "TIMEOUT, missing: ${miss[*]}"
   ```
   Files usually arrive within 5 seconds.
3. **If files are missing at the timeout:**
   - **Nothing arrived:** the add-on probably isn't loaded. A Firefox restart removes a temporary install. Give the install steps below, then reopen the tabs.
   - **Some arrived:** the tabs that are still open show what happened (a block or login page). Ask the user what they show. If it's a login page, they log in and you reopen only the missing URLs.
   - **Manual fallback:** in each open tab, click **Save** in the JSON viewer toolbar into `~/Downloads/reddit-export/`. File names don't matter to the parser.
4. **Parse with the bundled script.** Copy only this run's files into a fresh `mktemp -d` (the exports are untrusted, and the folder keeps files from earlier runs). Run the script from this skill's directory:
   ```sh
   S=$(mktemp -d); for id in "${want[@]}"; do cp ~/Downloads/reddit-export/$id-new.json "$S"/; done
   python3 -I <skill-dir>/parse_export.py --seen "$TMPDIR/reddit-NNN-seen.txt" "$S" > "$S.out"
   ```
   - The script prints every comment as `[id|author|UTC time|score]` with replies indented, plus each post's permalink. A comment's permalink is the thread permalink followed by `<comment_id>/`.
   - For each thread it prints the comments read against `num_comments`, and the number of collapsed "more" comments. Report those as a caveat, and open `sort=top` when there are many.
   - Output is large, so redirect it to a file, read the thread summary lines first, then read the new comments (`grep -v ' SEEN\]'`).
   - For an opinion thread with hundreds of comments, scan for functional complaints with keywords such as crash, hang, freeze, slow, click, cut off, lost, reset, password and bookmark. Read the rest only where something turns up.
5. **Keep seen IDs for re-runs.** The final `IDS:` line lists every post and comment ID printed. Append it to the seen-IDs file and run `sort -u` on it. On a re-run, reopen the same threads plus any new ones the user pastes; `--seen` tags what was already read as `SEEN`.
6. **Everything after acquisition is unchanged:** grouping, Bugzilla matching and the output format. Say "from browser exports" in the opening line, and name any thread you couldn't read.

**Installing the add-on** (tell the user only when files don't arrive):
- **Temporary:** in the right Firefox, go to `about:debugging#/runtime/this-firefox` → **Load Temporary Add-on…** and pick `<skill-dir>/extension/manifest.json`. A restart removes it. After the add-on code changes, click **Reload** there.
- **Permanent:**
  - Sign it as an unlisted add-on with `web-ext sign --channel=unlisted` (needs the user's AMO API key and secret) and install the resulting `.xpi`.
  - Or, in Nightly or Developer Edition, set `xpinstall.signatures.required` to false and install a zip of the folder.
- **Settings it needs:** Firefox must not be set to "Always ask you where to save files", or each save opens a dialog.

### Finding the release thread

Usually titled **"Firefox NNN.0 released"**, often posted by u/kjoonlee; dot releases get their own ("Firefox NNN.0.1 released"). In browser export mode the listings are blocked, so ask the user for the release thread link if they didn't give one. Otherwise look in `r/firefox/new/.rss` first; if the thread is older than the feed window, search for `"NNN.0 released"`. If several threads qualify (megathread, cross-post, Android release), use all of them and say so. If none is found, say so and run on subreddit posts alone.

### Related subreddits

r/firefox is the primary source. Check related Firefox subreddits when the situation calls for it, and say which ones you read:
- A Firefox-specific community for the affected area, e.g. r/FirefoxCSS when a UI change breaks userChrome customizations, or a Firefox-for-Android community when Android reports cluster.
- A subreddit a report links to or points at, e.g. a distro subreddit (r/openSUSE, r/Fedora, r/archlinux) when a problem looks like packaging or an upstream desktop bug.

Confirm a subreddit exists (its `new/.rss` returns entries) before relying on it, keep to its posts from the window that mention Firefox or version `NNN`, and apply the same rate-limit discipline; every extra subreddit costs several fetches.

### What to collect

1. **All comments in the release thread(s).** On a very busy thread the Atom feed may not include everything; if replies look missing, also fetch `sort=top` and merge.
2. **All subreddit posts in the window** from `new/.rss`, plus a search for `NNN` over the last week. In browser export mode these are blocked, so use the thread links the user pastes instead. Posts that explicitly mention the new version count even if slightly older.
3. **Comment threads for every post that looks like a problem report** (skip questions, add-on promotions and "how do I…" support). Comments are where the diagnosis is: they separate real regressions from moved settings, extensions and non-Firefox causes, and they carry "works for me" counter-reports.
4. **Parent context for meaningful replies**, especially from Mozilla engineers and contributors. Their Reddit names often match Bugzilla nicks (u/pehrsons is :pehrsons), and they may mention a Nimbus mitigation, a study, or a planned dot release. Fetch with `context=5` to know which report they're answering.

## Extracting and grouping reports

Read everything and extract each **distinct problem report**. Ignore praise, feature debates, "Mozilla is Google" arguments, benchmark bragging, karma-farming and pure support questions.

For each report, note: permalink, username, symptom in the user's terms, platform/OS/version if given, what they've ruled out (troubleshoot mode, new profile, extensions off, rolled back to `NNN-1`), and any counter-reports in replies.

**De-dupe and group by topic.** Grouping is how a trend shows up.
- Merge reports of the same symptom; list every permalink under one item.
- **Count distinct users, not posts.** One user posting in the thread and in their own post is one report.
- Note whether a group is growing across pulls ("now 3 users, was 1").
- Weigh the evidence. "Rolling back to `NNN-1` fixes it" and "fails in a new profile or troubleshoot mode" are strong regression signals. "Lately" or "last few versions" with no version is weak.

**Rule out non-Firefox and non-regression causes before escalating.** Seen in past runs:
- Upstream desktop/OS bugs, e.g. a GNOME/mutter change that broke GTK3 copy/paste on Wayland.
- Security software intercepting traffic (Kaspersky and PR_CONNECT_RESET_ERROR).
- Third-party extensions (password managers hanging pages, tab-group add-ons).
- Settings that moved or are opt-in, e.g. theme colourways under New Tab → Customise.
- `privacy.resistFingerprinting` side effects.
- Distro packaging lag (dnf needing `--refresh`, Snap, Flatpak).
- Google Play's staged Android rollout ("I don't have it yet").
- Issues from earlier versions that only now get discussed.

## Matching to Bugzilla

Use REST to list and search bugs, and the `moz` MCP (`get_bugzilla_bug` or `@moz:bugzilla://bug/{id}`) to read a bug's description, comments and history. `buglist.cgi` is behind a WAF; don't scrape it.

1. **Known problems in release `NNN` first.** These explain the most Reddit reports, and you can pull them before reading Reddit:
   - `cf_status_firefoxNNN=affected` with `keywords=regression`, created since the version reached beta
   - `cf_tracking_firefoxNNN` is `+` or `?`
   - summaries containing the version ("Firefox NNN+", "since NNN", "release: <date>")
   ```
   https://bugzilla.mozilla.org/rest/bug?f1=cf_status_firefoxNNN&o1=equals&v1=affected&chfield=%5BBug%20creation%5D&chfieldfrom=<date>&include_fields=id,summary,status,resolution,severity,product,component,regressed_by,cf_status_firefoxNNN,cf_tracking_firefoxNNN&limit=100
   ```
2. **Keyword searches per topic group:** the site (`prime video`, `twitch`, `github`), the feature (`haptic`, `container`, `subpixel`), or the symptom (`scroll top`, `clipboard`, `startup hang`). Use `short_desc=<words>&short_desc_type=allwordssubstr|anywordssubstr&creation_time=<~6 weeks back>`, or `quicksearch=` for broader sweeps. Include UNCONFIRMED bugs: users often file the same report themselves and sometimes link it in the Reddit post.
3. **Check that the bug covers the same symptom on the same platform** before calling it a match. If unsure, label it a "possible match" and say why. Never force one.
4. **Give each matched bug a status line:**
   - status and resolution, severity
   - `cf_status_firefox` for `NNN`, `NNN+1`, `NNN+2`
   - `regressed_by`, with the version-timing guardrail: the regressor must have shipped in `NNN` or earlier
   - uplift flags on the patches (`approval-mozilla-beta`, `approval-mozilla-release`)
   - assignee and any open needinfo

   Call out the gaps that matter for release triage:
   - **fixed on central/beta while `NNN` is still `affected` with no `approval-mozilla-release?`**
   - **`wontfix` for `NNN` despite real user reports**
   - **no severity on a confirmed regression**
   - **an unanswered needinfo to the regressor's author**

   Follow `blocks`/`depends_on`: a fix sometimes exposes a second bug that also affects the release.
5. **Note release regressions found while matching that Reddit hasn't raised yet**, if they're user-visible (e.g. a window-focus or input behaviour change marked `affected` for `NNN`). Reddit tends to catch up with these.

## Output format

Open with one line: pull time (UTC), time since release, and what was read (e.g. "Pulled 12:16 UTC, ~23h after release; 120 thread comments and 30 posts read; r/firefox only"). Then these sections, skipping any that are empty:

1. **Act now.** Confirmed or very likely regressions in `NNN` with real user impact: a broken major site, startup hangs or crashes, data loss, a core function broken. For each: what users see, Reddit links (with distinct-user count), the bug and its status line, and **the specific gap** (e.g. "release still `affected`, only a beta uplift approved").
2. **Worth a look, with a ticket.** Real and matched to a bug, but lower urgency, or the ticket needs triage (no severity, wrong component, UNCONFIRMED with several "me too"s).
3. **New, no ticket.** Plausible version-specific reports with nothing filed. Give a confidence level and what's missing (OS, crash IDs, about:support, a profile). Suggest filing only when there's enough to act on.
4. **Not actionable / not Firefox.** A table of *Report (link)* and *Verdict*: upstream cause, extension, setting or working as intended, support question, too vague, or not a regression.
5. **Earlier versions, context only** (optional). Complaints from before the window that are about `NNN-1`.
6. **Trending** (optional). Any topic with two or more distinct users, or growing across pulls, even if each report alone looks weak.
7. **Tracked bugs** (re-runs). What changed on each bug from earlier pulls: new comments, landings, flags, status.
8. **Also in Bugzilla, not yet on Reddit** (optional).
9. **Next steps.** A numbered list of concrete actions for the user: request a release uplift, ask a reporter for details, reconsider a wontfix, set a severity, file a bug.

Formatting:
- Link comments with their permalinks (`.../comments/<post>/<slug>/<comment_id>/`) and posts with theirs.
- Refer to bugs as `bug NNNNNN`, with the summary in quotes the first time.
- Keep each item to a few lines.
- Match confidence to evidence: "likely", "possible", "unconfirmed".

## Re-runs

When the user asks "any new ones?", "let's do this again" or similar in the same conversation:
- Re-fetch the release thread (`sort=new`) and `new/.rss` (and any related subreddits already in use). Diff against the comment and post IDs already seen, and fetch comment threads only for new problem posts. In browser export mode, reopen the same threads (plus any new ones the user pastes; listings are blocked), wait for the files, and run the parser with `--seen`.
- **Always re-check tracked bugs** with one REST call (status, `cf_status_*`, severity, `last_change_time`) plus attachment flags; read new comments with `comment?new_since=<last pull>`.
- Update the groups. If a new report joins an existing group, say so and update the user count. If a reply resolves an earlier item (e.g. "the gradient is a colourway setting"), move it to Not actionable and say why.
- Keep re-run output short: new reports in the same buckets, then Tracked bugs, then Next steps. If nothing meaningful changed, say so in a couple of lines.
- Timing: the first few hours after release are thin and still dominated by `NNN-1` talk. The next morning, after European and US traffic, is the first pull with real signal. Suggest that when a re-run turns up little.

## Caveats to state when they apply

- The Atom feed may not have included every comment on a busy thread.
- A feed couldn't be fetched after repeated 429s (name it).
- Browser export mode: a thread export had "more" stubs (give the count), or a thread wasn't exported.
- The `moz` MCP wasn't available, so REST was used for bug detail.
- A bug match is a best guess rather than confirmed.
