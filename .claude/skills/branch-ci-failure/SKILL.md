---
name: branch-ci-failure
description: Work out why a CI job failed on a Firefox release branch (an ESR, beta, release, or main) from its failure log — find the push and the commit that caused it (often not the failing push, since relman pushes DONTBUILD and then one full graph), say why it broke (merge conflict, copy-paste slip, missed hunk, missing dependency, branch-only difference), check how main, beta, release and the other ESRs handled the same patch, suggest a fix with a risk rating, and then, on the user's choice, stage a backout, stage the fix, or draft a Bugzilla comment for the developer. Use when given a Treeherder log viewer or jobs link, a Taskcluster raw log link, a task id, or a pasted log, or asked things like "why did this fail on esr115", "what broke beta", "find the cause of this bustage", "is this failure from our uplift", "back out whatever broke the reftests".
---

# Why did this branch job fail?

Given one failing job, find the push and commit behind it, explain the
mechanism, propose a fix, and let the user decide what happens next.

**Read-only until the user picks an action.** Even then, everything is staged
locally: never push, never comment on Bugzilla, never retrigger or backfill
jobs. The user does those.

Nothing in this skill names a branch or a version. The branch comes from the
failing job's Treeherder repo, and the other branches come from the
checkout's remote refs. Today these are ESRs plus beta, release and main, and
next year's ESR works the same way.

## Setup

- **Firefox checkout:** the one the release-note scripts use (`--repo`,
  `$RELMAN_GECKO_REPO`, or saved state). If none is set up, the script says
  how. Call the path `$REPO` and its upstream remote `<remote>`: the script
  prints both, under `git`.
- **The working tree is not yours.** It is often on an ESR branch with work in
  progress. Read code through refs (`<remote>/<branch>`,
  `git show <ref>:<path>`), never the working tree. Never run checkout,
  switch, stash, reset or pull there. The backout and fix steps below say
  exactly when writing is allowed.

## 1. Gather the facts

The input is whatever the user gave: a Treeherder link (log viewer or jobs
view), a Taskcluster raw log link, a task id, or a log file. The script turns
any of them into the job, then the push:

```sh
python3 scripts/ci/failure-facts.py "<link or task id>"
python3 scripts/ci/failure-facts.py --log <file>          # a pasted or saved log
```

For a pasted log, write it to a file in a new directory under `~/tmp/` first.
If the log has no task id, the script returns only the failure lines with
`job: null`. In that case, ask for the Treeherder link before going further:
without it the push is unknown. If the user names a branch but gives no
link ("what broke beta"), ask for the failing job's link.

Read these fields of the JSON:

- **`job`**: the repo, `branch` (the git branch name), job type, platform,
  result, tier and Treeherder `classification`. It also has the links, and
  `log_file`, the raw log saved with line numbers that match the log viewer's
  `lineNumber`, so `grep -n` and `sed -n 'A,Bp'` on it agree with Treeherder.
- **`push`**: the push the failing job ran on, with its commits.
- **`window`**: every push back to `last_green`, the last push where this job
  type passed. `suspect_pushes` holds the pushes from just after the last
  green through the first red, oldest first, each with a `state` (`green`,
  `red`, `mixed`, `not run`), a `dontbuild` flag, and its commits. Each commit
  has its `git` sha on the branch and its `files`. `same_push_runs` holds the
  retriggers on the failing push.
- **`after`**: the pushes after the failing one, with `first_green`, the first
  push where the job passed again, and its commits.
- **`failure`**: Treeherder's failure lines (`bug_suggestions`, each with the
  known intermittent bugs that match) and the error summary. With the log
  viewer link, it also has `excerpt_at_requested_line`.
- **`landings_elsewhere`**: for each bug in the window, the commits on every
  other branch ref (main, beta, release, the other ESRs).
- **`bugs`**: Bugzilla basics. When `bugzilla_key_used` is false, security
  bugs show as "not visible": say so, and ask the user for a key if the bug
  matters.

If the script fails, report the error and stop.

## 2. Show the push right away

As soon as the script returns, before any analysis, print:

```
Failing job:  <job type> (<symbol>, <platform>), <result>, tier <tier>
Failing push: <push revision, 12 chars> by <pusher>, <pushed>  <Treeherder link>
Last green:   <push revision> (<pushed>)  | or: none in the last N pushes
Suspects:     <push revision> [DONTBUILD] <commit subject(s)>
              ...
Green again:  <push revision>: <subject>  | or: still failing as of <last push checked>
```

When the failing push is a full graph sitting on top of DONTBUILD pushes,
say so in one line. The cause may be in any of them.

## 3. Is it the push at all?

Settle this before blaming a commit. The failure is probably **not** caused
by the window when:

- `classification` is intermittent or infra (Treeherder's names come from
  `https://treeherder.mozilla.org/api/failureclassification/`).
- A `known_bugs` entry is an open "Intermittent …" bug that matches the
  failure line. An entry with `id: null` is tracked only in Treeherder, with
  no Bugzilla bug yet, and a test the window adds can already have one:
  count it only beside another signal in this list.
- `same_push_runs` mixes passes and failures, or the push's state is `mixed`.
- `last_green` is null: the job hasn't passed recently, so this failure
  predates the window.
- The same test fails the same way on another branch that doesn't have the
  suspect commits. Check with the Treeherder jobs API on that branch's repo.

If it looks intermittent or infra, say which signal shows it, recommend a
retrigger, and skip to step 7 with that as the suggestion.

## 4. Find the culprit commit

Match the failure to the suspects' changes. These clues tie a commit to the
failure:

- **Build:** the file and line in the compiler or linker error.
- **Test:** the test path, or the code it exercises.
- **Crash:** the symbol, file and line in the signature or stack.
- **Lint:** the file the lint names.

Read the log around the failure lines (`sed -n` on `log_file`) for the first
error, not the cascade after it.

A commit is the culprit only when you can name the mechanism: this change, on
this branch, produces this error. Landing in the window is not enough. With
several suspects and no mechanism for any of them, report the ambiguity and
recommend a backfill of the DONTBUILD pushes rather than guessing.

## 5. Why it broke on this branch

The patch usually worked on main. Find what is different here.

1. **Already fixed?** If `after.first_green` carries a follow-up for the same
   bug, or a bustage fix, lead with that. The answer may just be "fixed by
   X, nothing to do".
2. **Compare the branch patch with main's.** The main sha is in
   `landings_elsewhere`:
   ```sh
   diff <(git -C $REPO show <main sha> --format=) <(git -C $REPO show <branch sha> --format=)
   ```
   Then check the touched code as it exists on the branch, with
   `git -C $REPO show <remote>/<branch>:<path>`. Look for:
   - **Conflict leftovers:** `<<<<<<<`, `=======` or `>>>>>>>`, or a hunk
     applied in the wrong place.
   - **Copy-paste slips:** a wrong variable, a duplicated or dropped line, or
     a misnamed identifier.
   - **Missed hunk:** a file or change present on main but not in the branch
     patch, or a multi-part bug with a part not uplifted. Compare the bug's
     commits across refs.
   - **Branch-only difference:** the patch calls something that behaves
     differently or doesn't exist on this branch. Examples: a function, a
     header, a pref, a test harness feature, an expectation file
     (`*.ini`, `reftest.list`, wpt `meta/`), or a lower toolchain or Rust
     version.
3. **Missing dependency.** Find what introduced the missing piece on main:
   ```sh
   git -C $REPO log -S'<symbol>' --format='%h %cs %s' <remote>/main -- <path>
   ```
   Then check which branches have that bug, by grepping each ref's log for
   its number.

## 6. How the other branches handled it

`landings_elsewhere` shows where else the bug landed. For each branch that
has it:

- Did it land cleanly, or with a branch-specific patch? Compare its diff with
  main's.
- Did a follow-up land after it there: a bustage fix, an extra part, or a
  backout?
  ```sh
  git -C $REPO log <landing sha>..<ref> -i -E --grep='Bug <N>([^0-9]|$)|bustage|Revert' --format='%h %cs %an | %s' | head -20
  ```
- For a dependency: did the other branches uplift it, rewrite the patch to do
  without it, or leave the bug out?

The branch closest to this one in age is usually the best guide. That means
another ESR for an ESR, and release for beta. Follow its approach unless
there is a reason not to, and say what the reason is.

### Risk of taking a dependency

If the fix means uplifting another bug, rate the dependency **low**,
**medium** or **high**:

- **Size and area:** the numstat. Core layout, graphics, the JS engine,
  networking or security code weighs more than a helper or a test.
- **Track record on main:** how long it has shipped. Check for backouts
  (`git log <remote>/main --grep='Bug <dep>' -i`), regressions it caused
  (Bugzilla `regressed_by=<dep>`), and follow-ups.
- **Precedent:** is it already on another ESR or on release without trouble?
  That is the strongest evidence it backports.
- **Behaviour change:** prefs, web-exposed changes or UI change, as opposed
  to an internal refactor.
- **Its own dependencies:** a chain makes it at least medium.

Compare the dependency with the alternatives: a branch-specific rewrite of
the patch, or backing the patch out. Say which is least risky, and why.

## 7. Report and ask

Report in this order. Keep it short.

- **Cause:** one or two sentences naming the commit (short sha and subject)
  and the mechanism, with the failure line it explains.
- **Evidence:** the specific diff lines or log lines, as file:line or log
  line numbers.
- **Other branches:** one line each, for those that matter.
- **Suggestion:** backout, a fix (show the change as a diff), uplifting a
  dependency (with its risk rating), or a retrigger. Give your
  recommendation and a one-line reason.

Then ask with AskUserQuestion. Put the recommended option first, and list
only the options that apply:

- **Stage a backout:** revert the culprit commit(s) locally.
- **Stage the fix:** apply the suggested change locally.
- **Draft a Bugzilla comment:** a blurb for the developer.
- **Nothing for now.**

## 8. Act on the choice

### Stage a backout

1. **Where.** Check the checkout's state:
   ```sh
   git -C $REPO branch --show-current
   git -C $REPO status --porcelain --untracked-files=no
   git -C $REPO rev-list --count HEAD..<remote>/<branch>
   ```
   Revert in place only when all of these hold: the current branch is
   `<branch>`, there are no tracked changes, and it is level with
   `<remote>/<branch>` (count 0, and it contains the culprit). Otherwise
   don't switch, stash or pull. Tell the user what's in the way, and offer a
   separate worktree that leaves their work alone:
   ```sh
   git -C $REPO worktree add ~/tmp/backout-<branch> -b backout-<branch>-<bug> <remote>/<branch>
   ```
   Ask before creating it.
2. **Revert.** Use one revert commit per culprit commit, newest first:
   ```sh
   git -C <dir> revert --no-commit <sha>
   git -C <dir> commit -F <message file>
   ```
   If the revert conflicts, run `git revert --abort`, report which files
   conflicted, and stop.
3. **Message.** Use git's revert format with the reason added:
   ```
   Revert "<original subject>" for causing <what failed> a=backout

   This reverts commit <full sha>.
   ```
   `<what failed>` is short and specific: "reftest failures", "build
   bustage", or "crashtest crashes @ color_mask". If the original subject
   contains `DONTBUILD`, remove it from the quoted subject. Otherwise the
   backout push would skip the build as well.
4. **Show** `git -C <dir> show --stat HEAD` and say it is staged, not
   pushed.

### Stage the fix

Use the same rules for where as for a backout. Apply the change, then show
`git diff`. Commit only after the user says yes. Use the branch's convention
for bustage fixes, which you can see in `git log <remote>/<branch>
-i --grep=bustage`, for example `Bug <N> - Fix <branch> <what> failure.
a=bustage`. Say plainly that nothing was built or tested locally.

### Draft a Bugzilla comment

Write a short plain-text comment for the developer, to be posted by the
user:

```
The <branch> uplift (<short sha>) failed <job symbol/type> on <platform>:
<the failure line>
<link to the job>

Cause: <the mechanism, one or two sentences>.
<How main or the other branches differ, if it explains it.>
Fix: <what to change, or the dependency to uplift with its risk>.
```

Keep it under about eight lines, with no greetings or filler. Show it, and
don't post it.

## Truthfulness

- Every push, sha, date, test name and line number comes from the script or
  a command you ran.
- A culprit needs a mechanism tied to the failure line (see step 4). If you
  can't establish one, say "not determined" and say what would settle it,
  such as a backfill or a retrigger.
- Mark what you verified (read in the diff or the log) separately from what
  you inferred.
- If a command fails, say which command, and what it leaves unknown.
- Delete `~/tmp/ci-failure/<task>-<run>` and any worktree you made once the
  user is done, after asking about the worktree if it holds a staged commit.
