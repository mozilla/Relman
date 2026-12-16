#!/usr/bin/env python3
"""Find preference flips in a window and resolve each preference's real default per channel.

Two jobs, both of which the release-note discovery pass gets wrong by hand:

1. **Flip detection.** A feature's code often lands months before it becomes live; the commit that
   makes it noteworthy is a one-line default change with an unremarkable subject. This script finds
   those by comparing the *endpoints* of the window rather than replaying commits -- land/backout/
   re-land churn inside one window makes per-commit replay actively wrong. The comparison is between
   fully *parsed* preference tables, not between lines of a git diff: reading a diff cannot reliably
   tell you which preference a changed `value:` line belongs to, and getting that wrong drops
   changes silently (see `changed_prefs`).

2. **Effective default per channel.** `StaticPrefList.yaml` sets many defaults through `@DEFINE@`
   indirection (`value: @IS_NIGHTLY_BUILD@`) and wraps whole entries in `#ifdef` blocks, so the
   literal on the `value:` line is frequently not the answer. This script runs a small C-style
   preprocessor over the file once per (channel, platform) and reports what each channel actually
   gets.

Everything is read from the upstream ref via `git show`, never the working tree -- the tree is
routinely on another branch and reports pre-landing defaults.

Usage:
  pref-delta.py --range <build-commit>..<build-commit>     # boundaries, never dates
  pref-delta.py --range FIREFOX_152_0_RELEASE..FIREFOX_153_0_RELEASE
  pref-delta.py --lookup browser.nova.enabled,browser.smartwindow.enabled
  pref-delta.py --range A..B --format json
"""

import argparse
import collections
import datetime
import functools
import json
import posixpath
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trainlib  # noqa: E402

STATIC_PREF_LIST = "modules/libpref/init/StaticPrefList.yaml"
# The other half of the shared base. StaticPrefList holds prefs with C++ mirrors; everything else
# with a default lives here -- roughly two thousand `pref()` declarations, whole families like
# `captivedetect.*`. Omitting it made `--lookup captivedetect.canonicalURL` answer
# "NOT FOUND at origin/main" for a preference three lines long in the tree, and made every flip in
# this file invisible to a scan that calls FLIPPED ON the strongest signal there is. It is not rare
# churn either: 7, 17, 5 and 31 commits touched it in the 151-154 cycles.
ALL_JS = "modules/libpref/init/all.js"
FIREFOX_JS = "browser/app/profile/firefox.js"
# Android's counterpart to firefox.js. Ships with GeckoView/Fenix, so it is where a preference is
# turned on for Android alone, with nothing changing in any file a desktop-only scan reads.
GECKOVIEW_JS = "mobile/android/app/geckoview-prefs.js"
# pdf.js ships its own defaults, in the same `pref(...)` form, and nothing else in the tree sets a
# name it sets -- so it can only add names here, never change another file's answer. Without it a
# pdf.js gate reads as absent: bug 2054348 turned on `pdfjs.enableSelectionRendering`, which lives
# only here.
PDFJS_JS = "toolkit/components/pdfjs/PdfJsDefaultPrefs.js"
PREF_FILES = [STATIC_PREF_LIST, ALL_JS, PDFJS_JS, FIREFOX_JS, GECKOVIEW_JS]

# firefox.js: pref("name", value);  (also user_pref/sticky_pref variants, and a third argument
# `sticky` or `locked`). The modifier must be captured separately or it lands in the value: without
# the optional group, `pref("general.smoothScroll", true, sticky);` parsed as the value
# `'true, sticky'`, which overrode StaticPrefList's correct `true` and would read as a value change
# the moment a commit added or removed the modifier. It is worth keeping rather than discarding --
# a `locked` pref cannot be changed by a user, which bears on whether a flip reaches anyone.
JS_PREF_RE = re.compile(
    r"""^\s*(?:sticky_)?pref\(\s*["']([^"']+)["']\s*,\s*(.+?)\s*"""
    r"""(?:,\s*(sticky|locked)\s*)?\)\s*;""")
# StaticPrefList.yaml entry fields
YAML_NAME_RE = re.compile(r"^\s*-\s+name:\s*(\S+)")
YAML_VALUE_RE = re.compile(r"^\s*value:\s*(.+?)\s*$")
YAML_TYPE_RE = re.compile(r"^\s*type:\s*(\S+)")
YAML_MIRROR_RE = re.compile(r"^\s*mirror:\s*(\S+)")
DEFINE_RE = re.compile(r"^\s*#\s*define\s+(\w+)\s*(.*)$")
UNDEF_RE = re.compile(r"^\s*#\s*undef\s+(\w+)")
COND_RE = re.compile(r"^\s*#\s*(ifdef|ifndef|if|elif|else|endif)\b\s*(.*)$")
# StaticPrefList is YAML, so `#` also starts a prose comment -- and some comments
# begin with the word "if". Treating one as a directive opens a conditional that
# never closes, silently marking every later entry inactive. (Real case: line 13705,
# "# if disabled and when about:webrtc is not in the foreground history data", hid
# ~1,000 prefs including network.webtransport.enabled.) Indented *real* directives do
# exist, so column position alone cannot decide it -- validate the expression shape.
PP_EXPR_OK = re.compile(r"^[\w\s()!&|<>=.+\-*/]*$")
PP_HAS_SYMBOL = re.compile(r"\bdefined\b|[A-Z_]{2,}|\d")


def strip_yaml_comment(value: str) -> str:
    """Drop a trailing `# …` comment from a YAML value, honouring quotes.

    Dozens of StaticPrefList's `value:` lines carry one, and capturing it makes the default a
    different string -- `2 # See Bug 1638240` rather than `2`. Values are compared as strings to
    detect flips, so an edit to one of those comments would report as a preference change in the
    section a pass treats as its strongest release-note signal.

    `_strip_trailing_comment` cannot be reused: it cuts from `#` to end of line unconditionally, and
    some values are colours written `"#EE0000"`, which that would truncate to a bare quote.
    """
    quote = None
    for i, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return value[:i].strip()
    return value.strip()


def _strip_trailing_comment(rest: str) -> str:
    """Real directives here carry trailing comments in three styles:
    `#endif /* XP_DARWIN */`, `#endif // note`, and `#endif  # MOZ_WEBRTC`.
    """
    rest = re.sub(r"/\*.*?\*/", "", rest)
    rest = re.sub(r"//.*$", "", rest)
    rest = re.sub(r"#.*$", "", rest)
    return rest.strip()


def is_directive(kind: str, rest: str) -> bool:
    """Is this a real preprocessor directive rather than a prose comment?"""
    rest = _strip_trailing_comment(rest)
    if kind in ("else", "endif"):
        return rest == ""
    if kind in ("ifdef", "ifndef"):
        return bool(re.fullmatch(r"\w+", rest))
    # if / elif: must look like an expression and reference a real symbol.
    return bool(rest) and bool(PP_EXPR_OK.match(rest)) and bool(PP_HAS_SYMBOL.search(rest))
AT_DEFINE_RE = re.compile(r"^@(\w+)@$")

# Preprocessors created during a run, so unparseable guards can be reported once at
# the end rather than swallowed per-expression.
_EVAL_FAILURES: list = []

# {pref: {symbols}} for preferences whose value came from a guard this evaluator could not resolve.
# Separate from _EVAL_FAILURES: those are expressions that would not *parse*, which are loud. These
# parse perfectly and evaluate to a confident wrong answer, which is worse -- see Preprocessor.unknown.
_UNRESOLVED: dict = {}

# StaticPrefList entries seen versus kept, per parse, collected the same way. A guard count is not a
# consequence: two unevaluable guards at FIREFOX_110 hid 1,018 of 2,098 preferences, and "2 guards"
# is not something a reader turns into "half the file".
_SPL_ENTRY_STATS: list = []


class CannotEvaluate(Exception):
    """A `#if` expression that does not evaluate -- which means it is probably not a `#if`.

    `is_directive` decides whether a `#`-line is a real directive from its shape alone, and shape
    cannot separate a guard from prose that happens to read like one: `# if and only if ATOK is
    active TIP.` passes, because ATOK satisfies the "references a symbol" test. Treated as a false
    guard it opens a block with no `#endif`, and everything after it in the file goes inactive --
    measured at 1,018 of 2,098 preferences lost. Treated as prose it costs nothing, because a real
    guard that does not evaluate would be a Gecko build failure.
    """

# Channel guard truth tables. There is no early Beta: EARLY_BETA_OR_EARLIER is an alias for
# NIGHTLY_BUILD pending its removal (bug 2052050); RELEASE_OR_BETA is the complement of nightly. Every symbol is written
# for every row, true or false, so an unlisted symbol stays distinguishable from a false one.
CHANNEL_SYMBOLS = ("NIGHTLY_BUILD", "EARLY_BETA_OR_EARLIER", "RELEASE_OR_BETA", "MOZ_DEV_EDITION",
                   "MOZILLA_OFFICIAL", "DEBUG")
CHANNELS = {c: {sym: sym in on for sym in CHANNEL_SYMBOLS} for c, on in {
    "nightly": {"NIGHTLY_BUILD", "EARLY_BETA_OR_EARLIER", "MOZILLA_OFFICIAL"},
    "beta": {"RELEASE_OR_BETA", "MOZILLA_OFFICIAL"},
    "release": {"RELEASE_OR_BETA", "MOZILLA_OFFICIAL"},
}.items()}

# Values checked against https://wiki.mozilla.org/Platform/Platform-specific_build_defines and
# `build/moz.configure/init.configure`, which is authoritative when the two disagree (the wiki's
# prefs-file table still lists `mobile/android/app/mobile.js`, gone from the tree).
#
# **`XP_LINUX` is true on Android**, not just desktop Linux: `set_define("XP_LINUX",
# target_has_linux_kernel)`. Over 20 files write `defined(XP_LINUX) && !defined(ANDROID)` precisely
# because they need desktop Linux alone. Modelling it as linux-only gives 14 preferences the wrong
# Android answer, which is worse than the guess it replaces.
#
# The BSDs and Solaris are false everywhere here because this tool models four Firefox
# configurations, none of which is a BSD or Solaris build; `MOZ_THUNDERBIRD` for the same reason.
# Adding them is what lets a `#if defined(XP_LINUX) || defined(XP_FREEBSD)` guard resolve at all.
#
# `MOZ_WAYLAND` is true on desktop Linux: toolkit/moz.configure defines it whenever the Wayland headers
# are found, which every Firefox Linux release build has. A GTK build made without them is not one
# of the four configurations this tool models. Left unmodelled it read as false, so bug 2084901's
# `#elif defined(MOZ_WAYLAND) && defined(NIGHTLY_BUILD)` turned HDR on for Linux Nightly and the
# delta reported "No preference default changes".
#
# `UNIX_BUT_NOT_MAC` stays False on Android even though XP_UNIX is true and XP_MACOSX is not: Gecko
# uses that symbol in `firefox.js` only, which is never read for Android, so the value is
# unreachable rather than wrong.
PLATFORM_SYMBOLS = ("XP_WIN", "XP_MACOSX", "XP_DARWIN", "MOZ_WIDGET_GTK", "ANDROID",
                    "MOZ_WIDGET_ANDROID", "XP_UNIX", "XP_LINUX", "UNIX_BUT_NOT_MAC", "XP_IOS",
                    "MOZ_WIDGET_UIKIT", "XP_FREEBSD", "XP_OPENBSD", "XP_NETBSD", "XP_SOLARIS",
                    "MOZ_THUNDERBIRD", "MOZ_WAYLAND")
PLATFORMS = {p: {sym: sym in on for sym in PLATFORM_SYMBOLS} for p, on in {
    "win": {"XP_WIN"},
    "mac": {"XP_MACOSX", "XP_DARWIN", "XP_UNIX"},
    "linux": {"MOZ_WIDGET_GTK", "XP_UNIX", "XP_LINUX", "UNIX_BUT_NOT_MAC", "MOZ_WAYLAND"},
    "android": {"ANDROID", "MOZ_WIDGET_ANDROID", "XP_UNIX", "XP_LINUX"},
}.items()}

DESKTOP = ["win", "mac", "linux"]


def show(repo: Path, rev: str, path: str) -> str:
    """Read a file at a revision. Never touches the working tree."""
    return trainlib.git(repo, "show", f"{rev}:{path}")


def show_optional(repo: Path, rev: str, path: str) -> str | None:
    """`show`, returning None when the path does not exist at that revision.

    Only a genuine "no such path" is turned into None. Every other git failure -- a bad revision, a
    missing binary, a corrupt object store -- propagates, because reporting it as an empty file
    makes each preference in the commit look newly added or removed with nothing on screen to
    distinguish that from the truth.
    """
    try:
        return trainlib.git(repo, "show", f"{rev}:{path}")
    except RuntimeError as e:
        msg = str(e)
        if "does not exist" in msg or "exists on disk, but not in" in msg:
            return None
        raise


class Preprocessor:
    """Just enough C preprocessor to evaluate the guards these two files use."""

    def __init__(self, symbols: dict[str, bool]):
        self.symbols = dict(symbols)
        self.defines: dict[str, str] = {}
        # Expressions this evaluator could not parse. Treating a failure as False
        # silently deactivates the whole #if block and every preference inside it,
        # which produces confidently wrong gating verdicts. A comparable silent
        # failure once hid ~1,000 preferences and was only noticed because one
        # lookup happened to return NOT FOUND, so make it audible instead.
        self.eval_failures: list[str] = []
        # Symbols referenced by a guard that this evaluator has never heard of. A symbol *known* to
        # be false and a symbol never modelled are not the same fact, and collapsing them is how
        # `#if defined(ENABLE_WASM_COMPACT_IMPORTS)` silently took its `#else` branch and reported
        # javascript.options.wasm_compact_imports as "off by default on all channels" when
        # moz.configure ships it on everywhere. The expression parses, so eval_failures never sees
        # it. Anything inside such a guard is a guess and has to be labelled one.
        self.unknown: set[str] = set()
        # Unknowns seen while evaluating *this* guard. `self.unknown` is cumulative over the file, so
        # diffing it before/after attributes a symbol to whichever guard mentioned it first and
        # leaves every later preference behind the same symbol unflagged -- measured: only 1 of the
        # 8 `#elif defined(XP_LINUX)` media prefs was caught that way.
        self._pending: set[str] = set()
        # What an unknown symbol evaluates to. False for the real reading; flipped to True by
        # _eval_guard to ask whether the unknown could have changed the answer at all.
        self._unknown_as = False
        self.stack: list[dict] = []

    @property
    def unresolved_here(self) -> set[str]:
        """Unknown symbols governing the position the generator has reached."""
        return {s for f in self.stack for s in f.get("unknown", ())}

    def _defined(self, name: str) -> bool:
        if name in self.symbols:
            return bool(self.symbols[name])
        if name in self.defines:
            return True
        self.unknown.add(name)
        self._pending.add(name)
        return self._unknown_as

    def _eval(self, expr: str, unknown_as: bool = False) -> bool:
        self._unknown_as = unknown_as
        e = expr.strip()
        if not e:
            return False
        # Strip trailing comments.
        e = re.sub(r"//.*$", "", e).strip()
        # defined(X) / defined X
        e = re.sub(r"defined\s*\(\s*(\w+)\s*\)", lambda m: str(self._defined(m.group(1))), e)
        e = re.sub(r"defined\s+(\w+)", lambda m: str(self._defined(m.group(1))), e)
        # Bare identifiers that survived: treat a known symbol as its truth value.
        def ident(m: re.Match) -> str:
            w = m.group(0)
            if w in ("True", "False", "and", "or", "not"):
                return w
            if w in self.symbols:
                return str(bool(self.symbols[w]))
            if w in self.defines:
                v = self.defines[w].strip()
                return "True" if v not in ("", "0", "false", "False") else "False"
            self.unknown.add(w)
            self._pending.add(w)
            return str(self._unknown_as)

        e = re.sub(r"[A-Za-z_]\w*", ident, e)
        e = e.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
        try:
            return bool(eval(e, {"__builtins__": {}}, {}))  # noqa: S307 - fixed vocabulary
        except Exception:
            self.eval_failures.append(expr.strip()[:100])
            raise CannotEvaluate(expr.strip()[:100])

    def _eval_guard(self, expr: str) -> bool:
        """Evaluate a guard, forgetting unknown symbols that cannot change its result.

        An unknown only makes the value a guess if flipping it flips the guard:
        `#if defined(XP_WIN) || defined(SOMETHING_UNMODELLED)` on Windows is settled by XP_WIN alone,
        so labelling that value a guess would send a reader to StaticPrefList for nothing. Measured
        when this went in: it dropped 5 of 54 flags, each confirmed against its enclosing guard --
        `browser.low_commit_space_threshold_mb` sits under `#if defined(XP_WIN) || defined(XP_LINUX)`
        and is settled by XP_WIN on Windows whatever XP_LINUX turns out to be.

        **Per guard, deliberately.** A coarser check that flipped every unknown for a whole run and
        compared final values called all 54 genuine, because it conflates "this guard is sensitive"
        with "some guard in this preference's chain is sensitive". Only the first question decides
        whether the value being printed is a reading or a guess.
        """
        self._pending.clear()
        val = self._eval(expr)
        if self._pending:
            try:
                if self._eval(expr, unknown_as=True) == val:
                    self._pending.clear()
            except CannotEvaluate:
                pass  # the probe is best-effort; the real reading above already succeeded
            finally:
                # Restore the real reading. `ifdef`/`ifndef` call _defined directly rather than
                # through _eval, so a probe left set here silently flips *their* verdict too --
                # measured as 54 flagged preferences becoming 73, with values changing to match.
                self._unknown_as = False
        return val

    def run(self, text: str):
        """Yield (line, active) for every line, honouring #if/#else/#endif nesting."""
        stack = self.stack  # each: {"active", "taken", "parent", "unknown"}
        stack.clear()
        for line in text.splitlines():
            m = COND_RE.match(line)
            if m and is_directive(m.group(1), m.group(2)):
                kind, rest = m.group(1), m.group(2)
                parent = stack[-1]["active"] if stack else True
                if kind in ("ifdef", "ifndef", "if"):
                    self._pending.clear()
                    if kind == "ifdef":
                        val = self._defined(rest.strip().split()[0]) if rest.strip() else False
                    elif kind == "ifndef":
                        val = not (self._defined(rest.strip().split()[0]) if rest.strip() else True)
                    else:
                        try:
                            val = self._eval_guard(rest)
                        except CannotEvaluate:
                            # Prose, not a guard -- see CannotEvaluate. Fall through and treat the
                            # line as ordinary text, opening no block.
                            continue
                    stack.append({"active": parent and val, "taken": val, "parent": parent,
                                  "unknown": set(self._pending)})
                elif kind == "elif":
                    if stack:
                        f = stack[-1]
                        try:
                            val = self._eval_guard(rest)
                        except CannotEvaluate:
                            continue
                        # An `elif` is a guard like any other, and capturing only the opening `if`
                        # left 8 preferences reading their value out of an unmodelled
                        # `#elif defined(XP_OPENBSD)` and printing it as fact. Unioned rather than
                        # replaced: the `if` condition's unknowns still govern this branch and the
                        # `#else` after it.
                        f["unknown"] = f.get("unknown", set()) | set(self._pending)
                        f["active"] = f["parent"] and (not f["taken"]) and val
                        f["taken"] = f["taken"] or val
                elif kind == "else":
                    if stack:
                        f = stack[-1]
                        f["active"] = f["parent"] and not f["taken"]
                        f["taken"] = True
                elif kind == "endif":
                    if stack:
                        stack.pop()
                continue

            active = stack[-1]["active"] if stack else True
            if active:
                dm = DEFINE_RE.match(line)
                if dm:
                    self.defines[dm.group(1)] = dm.group(2)
                    continue
                um = UNDEF_RE.match(line)
                if um:
                    self.defines.pop(um.group(1), None)
                    continue
            yield line, active


def parse_static_pref_list(text: str, symbols: dict[str, bool]) -> dict[str, dict]:
    """Return {pref_name: {value, type, mirror}} as this (channel, platform) sees it."""
    pp = Preprocessor(symbols)
    _EVAL_FAILURES.append(pp)
    prefs: dict[str, dict] = {}
    cur: dict | None = None
    seen = 0
    for line, active in pp.run(text):
        if YAML_NAME_RE.match(line):
            seen += 1
        if not active:
            # An inactive entry means the pref does not exist for this build at all.
            if YAML_NAME_RE.match(line):
                cur = None
            continue
        nm = YAML_NAME_RE.match(line)
        if nm:
            cur = {"name": nm.group(1), "value": None, "type": None, "mirror": None}
            prefs[nm.group(1)] = cur
            continue
        if cur is None:
            continue
        vm = YAML_VALUE_RE.match(line)
        if vm:
            raw = strip_yaml_comment(vm.group(1))
            am = AT_DEFINE_RE.match(raw)
            if am:
                # @IS_NIGHTLY_BUILD@ -> resolve through the #define table.
                resolved = pp.defines.get(am.group(1))
                cur["value"] = resolved.strip() if resolved is not None else raw
                cur["via_define"] = am.group(1)
            else:
                cur["value"] = raw
            # Attributed to the value line, not the name: `#if defined(...)` typically opens *after*
            # `- name:` and wraps only the value, so hooking the name misses exactly the shape that
            # motivated this -- wasm_compact_imports among them.
            if pp.unresolved_here:
                _UNRESOLVED.setdefault(cur["name"], set()).update(pp.unresolved_here)
            continue
        tm = YAML_TYPE_RE.match(line)
        if tm:
            cur["type"] = tm.group(1)
            continue
        mm = YAML_MIRROR_RE.match(line)
        if mm:
            cur["mirror"] = mm.group(1)
    _SPL_ENTRY_STATS.append((seen, len(prefs)))
    return prefs


def parse_firefox_js(text: str, symbols: dict[str, bool]) -> dict[str, dict]:
    """{pref: {value, modifier}} -- shaped like parse_static_pref_list, so callers merge alike."""
    pp = Preprocessor(symbols)
    prefs: dict[str, dict] = {}
    for line, active in pp.run(text):
        if not active:
            continue
        m = JS_PREF_RE.match(line)
        if m:
            prefs[m.group(1)] = {"value": m.group(2).strip(), "modifier": m.group(3)}
    return prefs


def effective_defaults(repo: Path, rev: str, channels: list[str], platforms: list[str]) -> dict:
    """{pref: {(channel, platform): value}} merging StaticPrefList with the app-level pref file.

    **The app-level file is per product, not shared.** `browser/app/profile/firefox.js` ships with
    desktop Firefox; `mobile/android/app/geckoview-prefs.js` ships with GeckoView and Fenix. Reading
    only the desktop one leaves Android's real defaults invisible -- 40 of the 145 preferences set in
    `geckoview-prefs.js` override a StaticPrefList default, so an Android answer taken from
    StaticPrefList alone is wrong for those. Applying the desktop file to Android would be equally
    wrong in the other direction, which is why the choice is keyed on the platform.

    This is also how a feature gets turned on for Android specifically without any visible change to
    a shared default -- see `reference/release-notes/gating.md`.
    """
    spl_text = show(repo, rev, STATIC_PREF_LIST)
    all_text = show(repo, rev, ALL_JS)
    pdfjs_text = show_optional(repo, rev, PDFJS_JS) or ""
    app_text = {
        "desktop": show(repo, rev, FIREFOX_JS),
        "android": show_optional(repo, rev, GECKOVIEW_JS) or "",
    }
    app_file = {"desktop": FIREFOX_JS, "android": GECKOVIEW_JS}
    table: dict[str, dict[tuple[str, str], str]] = collections.defaultdict(dict)
    meta: dict[str, dict] = {}

    def apply(parsed: dict, label: str, ch: str, plat: str) -> None:
        """Later files win, and every file a preference appears in is named in its source.

        Compare the same string that gets appended: testing a full path while appending the
        basename meant the guard never matched, so the label grew one copy per configuration.
        """
        for name, info in parsed.items():
            table[name][(ch, plat)] = info["value"]
            if name in meta:
                if label not in meta[name]["source"]:
                    meta[name]["source"] = f"{meta[name]['source']} + {label}"
            else:
                meta[name] = {"source": label, "type": None,
                              "mirror": None, "via_define": None}
            if info.get("modifier"):
                meta[name]["modifier"] = info["modifier"]

    for ch in channels:
        for plat in platforms:
            symbols = {**CHANNELS[ch], **PLATFORMS[plat]}
            kind = "desktop" if plat in DESKTOP else "android"
            for name, info in parse_static_pref_list(spl_text, symbols).items():
                table[name][(ch, plat)] = info["value"]
                meta.setdefault(name, {"source": "StaticPrefList", "type": info.get("type"),
                                       "mirror": info.get("mirror"),
                                       "via_define": info.get("via_define")})
            # all.js is the shared base and applies to every product; the app-level file then
            # overrides both for the product that ships it. pdf.js sits with the shared base -- it
            # ships on desktop and Android alike.
            apply(parse_firefox_js(all_text, symbols), "all.js", ch, plat)
            apply(parse_firefox_js(pdfjs_text, symbols), "PdfJsDefaultPrefs.js", ch, plat)
            apply(parse_firefox_js(app_text[kind], symbols),
                  app_file[kind].rsplit("/", 1)[-1], ch, plat)
    return {"table": table, "meta": meta}


def summarize_values(vals: dict[str, str | None], channels: list[str],
                     platforms: list[str]) -> str | None:
    """One display value for a per-config mapping; None only when absent everywhere.

    Labels the smallest dimension that explains the split -- `64 (mac,linux)` rather than
    enumerating eight channel/platform pairs -- because the usual reason a value varies is a
    single `#ifdef` on one axis.
    """
    keys = [f"{c}/{p}" for c in channels for p in platforms]
    distinct = list(dict.fromkeys(vals[k] for k in keys))
    if len(distinct) == 1:
        return distinct[0]

    def label(v: str | None) -> str:
        where = {k for k in keys if vals[k] == v}
        plats = [p for p in platforms if all(f"{c}/{p}" in where for c in channels)]
        if where == {f"{c}/{p}" for c in channels for p in plats}:
            return ",".join(plats)
        chans = [c for c in channels if all(f"{c}/{p}" in where for p in platforms)]
        if where == {f"{c}/{p}" for c in chans for p in platforms}:
            return ",".join(chans)
        return ",".join(k for k in keys if k in where)

    return " / ".join(f"{'absent' if v is None else v} ({label(v)})" for v in distinct)


def changed_prefs(before: dict, after: dict, channels: list[str],
                  platforms: list[str]) -> dict[str, dict]:
    """What differs between two fully-resolved endpoint tables, ignoring churn between.

    This compares parsed pref tables rather than reading a git diff. The diff approach it
    replaced recovered a changed `value:` line's pref name by scanning backwards through diff
    *context* for the enclosing `- name:`, which had two failure modes:

    1. **Silent drop** when the name fell outside the context window. Bug 2060067 raised
       `network.http.http3.max_gso_segments` from 10 to 64 and was missed entirely: an
       `#ifdef XP_WIN` branch plus comment lines put `- name:` two lines above a `--unified=6`
       hunk, so the change was discarded with no warning.
    2. **Silent misattribution** — the pending name persisted across entries within a hunk, so a
       value change could be credited to the wrong preference.

    Both are worst exactly where it matters most: `#ifdef`-wrapped entries are the
    platform- and channel-varying ones, i.e. the ones most likely to carry a real gating change.
    """
    keys = [f"{c}/{p}" for c in channels for p in platforms]

    def per_config(table: dict, name: str) -> dict[str, str | None]:
        vals = table.get(name, {})
        return {f"{c}/{p}": vals.get((c, p)) for c in channels for p in platforms}

    out: dict[str, dict] = {}
    for name in set(before) | set(after):
        b, a = per_config(before, name), per_config(after, name)
        if b == a:
            continue
        out[name] = {
            "before": summarize_values(b, channels, platforms),
            "after": summarize_values(a, channels, platforms),
            "before_by_config": b,
            "after_by_config": a,
            "varies_by_config": len(set(b.values())) > 1 or len(set(a.values())) > 1,
        }
    return out


def bucket_of(rec: dict) -> str:
    """Classify a change per-configuration, so a platform-specific flip is still a flip.

    The scalar before/after summary is lossy for `#ifdef`-varying preferences; these read the
    per-config values instead. First match wins, so a record lands in exactly one bucket.
    """
    b, a = rec["before_by_config"], rec["after_by_config"]
    keys = list(b)
    if all(a[k] is None for k in keys):
        return "removed"
    if all(b[k] is None for k in keys) and any(truthy(a[k]) for k in keys):
        return "new_on"
    if any(b[k] is not None and not truthy(b[k]) and truthy(a[k]) for k in keys):
        return "flips"
    if any(truthy(b[k]) and a[k] is not None and not truthy(a[k]) for k in keys):
        return "unflips"
    return "other"


def spl_entries(text: str) -> dict[str, str]:
    """{pref name: raw entry text} from StaticPrefList, structurally and without preprocessing.

    Attribution only needs to know *whether* an entry changed, so this deliberately skips the
    `#ifdef` evaluation `parse_static_pref_list` does: a change inside any branch still shows up
    as a change to the enclosing entry's text, on every configuration at once.
    """
    entries: dict[str, str] = {}
    name, buf = None, []
    for line in text.splitlines():
        nm = YAML_NAME_RE.match(line)
        if nm:
            if name is not None:
                entries[name] = "\n".join(buf)
            name, buf = nm.group(1), [line]
        elif name is not None:
            buf.append(line)
    if name is not None:
        entries[name] = "\n".join(buf)
    return entries


def js_entries(text: str) -> dict[str, str]:
    """{pref name: every raw line declaring it} from firefox.js, without preprocessing."""
    entries: dict[str, list[str]] = collections.defaultdict(list)
    for line in text.splitlines():
        m = JS_PREF_RE.match(line)
        if m:
            entries[m.group(1)].append(line.strip())
    return {k: "\n".join(v) for k, v in entries.items()}


def attribution_map(repo: Path, start: str, end: str) -> dict[str, list[str]]:
    """{pref: [commit lines]} for every pref whose declaration changed in the window.

    Compares parsed entries either side of each commit rather than reading diff context. The
    previous implementation shared `changed_prefs`' defect -- it recovered the pref name by
    scanning a `--unified=6` hunk for the enclosing `- name:`, so a change whose name fell
    outside that window was attributed to nothing and the pref was reported with
    "no bug in commit subject" even when the bug was right there. Bug 2060067 hit exactly this.

    Pickaxe is still not an option, for the reason it never was: `-S` counts *occurrences* of a
    string and `value: false` -> `value: true` leaves the pref name's count untouched, so the
    flips that matter most are the ones it misses.
    """
    log = trainlib.git(repo, "log", f"{start}..{end}", "--format=%h %s", "--", *PREF_FILES)
    commits = [ln for ln in log.splitlines() if ln.strip()]

    out: dict[str, list[str]] = collections.defaultdict(list)
    for line in commits:
        sha = line.split(" ", 1)[0]
        for path in PREF_FILES:
            before = entries_at(repo, f"{sha}^", path)
            after = entries_at(repo, sha, path)
            for name in set(before) | set(after):
                if before.get(name) != after.get(name) and line not in out[name]:
                    out[name].append(line)
    return out


# One read per (rev, file) even though consecutive commits share versions.
@functools.lru_cache(maxsize=None)
def entries_at(repo: Path, rev: str, path: str) -> dict[str, str]:
    text = show_optional(repo, rev, path)
    if text is None:
        text = ""  # the file genuinely did not exist at this revision
    return spl_entries(text) if path == STATIC_PREF_LIST else js_entries(text)


# The same cache files fetch-shipped-notes.py reads, so a pass fetches Nucleus once.
NUCLEUS_CACHE = trainlib.CACHE_DIR / "nucleus"
# Long, because a Nightly note lives for cycles and Nucleus often answers 502 for minutes: a fresh
# fetch here would stall flip detection behind three 120-second attempts per URL.
NUCLEUS_CACHE_TTL = 24 * 3600
# A Nightly note carries forward for four cycles, plus the cycle in progress.
NIGHTLY_NOTE_CYCLES = 5
# How far before the oldest of those cycles to look for the commit that put the pref on for
# Nightly. ponytail: a note added long after its Nightly enablement is matched only through
# Bugzilla links; widen this if one is missed.
NIGHTLY_ENABLE_LOOKBACK_DAYS = 56
# A Nightly-only note names Nightly, or opens with the version it started in ("Starting with
# Firefox 155, pages can load faster..." on bug 2067488); a release note attached to a Nightly
# release (bug 2071913) does neither.
NIGHTLY_RE = re.compile(r"\bnightly\b|^\s*Starting with Firefox \d+", re.IGNORECASE)


def nightly_notes(repo: Path, end: str, flips: list[dict], platforms: list[str]) -> str | None:
    """Attach `nightly_notes` to each flip whose feature carries a live Nightly note.

    A `nightly+` note runs until its feature is enabled by default, and then becomes a release-note
    request for the version it ships in -- so a flip can end a note that already exists. Bug 2070498
    flipped `dom.security.sanitizer.while-parsing` on everywhere and was judged from scratch as "no
    note", while bug 2070497, which had enabled it on Nightly, carried a Nightly note in 158 and
    159.

    A note's bug is related to a flip when it is a direct dependency or blocker of the flip's bug (a
    feature meta, the Nightly-enable bug) or one of its commits changed the flipped preference and
    left it on for Nightly. A note on the flip's own bug describes the flip itself (bug 2070506 got
    one in 159.0a1), not a note it ends, so it is skipped.

    Returns an error string when a check could not run, so an empty result is not read as "none".
    """
    try:
        notes = trainlib.cached_json(trainlib.NUCLEUS_NOTES, NUCLEUS_CACHE / "nucleus-notes.json",
                                     NUCLEUS_CACHE_TTL, stale_ok=True)
        releases = trainlib.cached_json(trainlib.NUCLEUS_RELEASES,
                                        NUCLEUS_CACHE / "nucleus-releases.json",
                                        NUCLEUS_CACHE_TTL, stale_ok=True)
    except (RuntimeError, ValueError, OSError) as e:
        return f"Nucleus unavailable ({e})"
    end_date = trainlib.git(repo, "log", "-1", "--format=%cs", end).strip()
    nightly = sorted((r for r in releases if r.get("product") == "Firefox"
                      and r.get("channel") == "Nightly"
                      and (r.get("release_date") or "")[:10] <= end_date),
                     key=lambda r: r["release_date"])[-NIGHTLY_NOTE_CYCLES:]
    version_of = {r["url"]: r["version"] for r in nightly}
    noted: dict[str, set[str]] = collections.defaultdict(set)
    for n in notes:
        vers = {version_of[u] for u in n.get("releases", []) if u in version_of}
        if (n.get("is_public") and n.get("bug") and vers
                and NIGHTLY_RE.search(n.get("note") or "")):
            noted[str(n["bug"])] |= vers
    if not noted:
        return None

    errors = []
    flip_bugs = sorted({b for r in flips for b in r["bugs"]})
    try:
        links = trainlib.bugzilla_bugs(flip_bugs, "id,depends_on,blocks") if flip_bugs else {}
    except (RuntimeError, ValueError, OSError) as e:
        links = {}
        errors.append(f"Bugzilla links unavailable ({e})")

    since = (datetime.date.fromisoformat(nightly[0]["release_date"][:10])
             - datetime.timedelta(days=NIGHTLY_ENABLE_LOOKBACK_DAYS)).isoformat()
    log = trainlib.git(repo, "log", f"--since={since}", "--format=%h %s", end, "--", *PREF_FILES)
    wanted = {r["pref"] for r in flips}

    @functools.cache
    def nightly_table(rev: str) -> dict:
        return effective_defaults(repo, rev, ["nightly"], platforms)["table"]

    # Changing the entry is not enough: bug 2041381 added `dom.performance.deliverytype.enabled`
    # switched off while its note was about a different preference. Nor is turning it on: bug
    # 2067488 restricted an already-on preference to Nightly, and its note is the Nightly note.
    touched: dict[str, set[str]] = collections.defaultdict(set)
    for line in log.splitlines():
        bug = bug_of(line)
        if bug not in noted:
            continue
        sha = line.split(" ", 1)[0]
        for name in wanted:
            if not any(entries_at(repo, f"{sha}^", path).get(name)
                       != entries_at(repo, sha, path).get(name) for path in PREF_FILES):
                continue
            if any(truthy(v) for v in nightly_table(sha).get(name, {}).values()):
                touched[name].add(bug)

    for r in flips:
        found = []
        for bug, vers in sorted(noted.items()):
            if bug in r["bugs"]:
                continue
            via = [f"linked to bug {fb}" for fb in r["bugs"]
                    if int(bug) in links.get(fb, {}).get("depends_on", [])
                    + links.get(fb, {}).get("blocks", [])]
            if bug in touched[r["pref"]]:
                via.append("left this preference on for Nightly")
            if via:
                found.append({"bug": bug, "versions": sorted(vers), "via": via})
        r["nightly_notes"] = found
    return "; ".join(errors) or None


def bug_of(subject: str) -> str | None:
    m = re.search(r"[Bb]ug\s+(\d{5,8})", subject)
    return m.group(1) if m else None


def is_bool_literal(v: str | None) -> bool:
    return v is not None and str(v).strip().lower() in ("true", "false")


def truthy(v: str | None) -> bool:
    return v is not None and str(v).strip().lower() in ("true", "1")


def namespace_gates(pref: str, table: dict, channels: list[str], platforms: list[str]) -> list[str]:
    """State of the `<namespace>.enabled` preferences above this one.

    A flip is only as meaningful as the feature it configures. Real case:
    `browser.smartwindow.mistralRelease` flipped to true on every channel, which reads as
    a strong signal -- but `browser.smartwindow.enabled` is false everywhere, so the flip
    is inert. Checking the flipped preference's own default is not enough.
    """
    parts = pref.split(".")
    out = []
    for i in range(len(parts) - 1, 1, -1):
        gate = ".".join(parts[:i]) + ".enabled"
        if gate == pref or gate not in table:
            continue
        out.append(f"{gate}: {classify(table[gate], channels, platforms)}")
    return out


def classify(values: dict[tuple[str, str], str], channels: list[str], platforms: list[str]) -> str:
    """One-line human summary of where a pref is on (or what it is set to).

    Handles three cases a naive on/off summary gets wrong: non-boolean prefs (an
    integer or string default is not "off"), prefs that are *absent* on some
    channels because their entry sits inside an #ifdef, and prefs that differ by
    platform rather than by channel.
    """
    present = [v for v in values.values() if v is not None]
    if not present:
        return "not present in any build configuration"

    # Non-boolean pref: report the value(s), never on/off.
    if not all(is_bool_literal(v) for v in present):
        distinct = {}
        for ch in channels:
            for plat in platforms:
                distinct.setdefault(str(values.get((ch, plat))), []).append(f"{ch}/{plat}")
        if len(distinct) == 1:
            return f"non-boolean default: {next(iter(distinct))}"
        parts = [f"{v} ({len(w)} configs)" for v, w in distinct.items()]
        return "non-boolean default, varies: " + "; ".join(parts)

    # Boolean: track absent separately from false.
    per_channel: dict[str, object] = {}
    absent_channels = []
    for ch in channels:
        raw = {values.get((ch, p)) for p in platforms}
        if raw == {None}:
            per_channel[ch] = None
            absent_channels.append(ch)
            continue
        vals = {truthy(values.get((ch, p))) for p in platforms}
        if len(vals) == 1:
            per_channel[ch] = next(iter(vals))
        else:
            on = [p for p in platforms if truthy(values.get((ch, p)))]
            per_channel[ch] = f"{', '.join(on)} only"

    live = {ch: v for ch, v in per_channel.items() if v is not None}
    suffix = ""
    if absent_channels:
        suffix = f" (preference absent on {', '.join(absent_channels)})"

    if live and all(v is True for v in live.values()):
        return ("on by default everywhere" if not absent_channels
                else f"on where present{suffix}")
    if live and all(v is False for v in live.values()):
        return f"off by default on all channels{suffix}"
    if live.get("nightly") is True and live.get("release") is False:
        return f"Nightly-only{suffix}"
    rendered = []
    for ch, v in per_channel.items():
        if v is None:
            rendered.append(f"{ch}: absent")
        elif v is True:
            rendered.append(f"{ch}: on")
        elif v is False:
            rendered.append(f"{ch}: off")
        else:
            rendered.append(f"{ch}: {v}")
    return "; ".join(rendered)


# A token appearing in more than this many preference names is not distinctive enough to be a
# useful hint: `enabled` is in over a thousand of them, `corner` is in three.
_TOKEN_CAP = 25

# Every symbol this tool has a value for, plus the words a guard is built from.
_MODELLED_SYMBOLS = frozenset().union(*(d.keys() for d in CHANNELS.values()),
                                      *(d.keys() for d in PLATFORMS.values()))
_GUARD_WORDS = frozenset({"if", "ifdef", "ifndef", "elif", "defined"})


def unmodelled_symbols(guard: str) -> list[str]:
    """Identifiers in a guard line that this tool holds no value for.

    Separates the two reasons a guarded entry can be missing from the resolved table, which need
    opposite responses. `#ifdef MOZ_ENABLE_SKIA_PDF` is opaque, so the block was dropped and no
    answer exists. `#ifdef ANDROID` is not: it was evaluated, correctly, to false -- 88 entries go
    missing that way from a `--platforms win` run, and telling the reader the tool cannot evaluate
    `ANDROID` would send them to moz.configure for an answer already on screen.
    """
    m = COND_RE.match(guard)
    expr = _strip_trailing_comment(m.group(2)) if m else guard
    ids = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr))
    return sorted(ids - _MODELLED_SYMBOLS - _GUARD_WORDS)

@functools.lru_cache(maxsize=len(PREF_FILES))
def pref_file(repo: Path, rev: str, path: str) -> str:
    """A preference file at a revision, "" when absent. Cached because a lookup of several missing
    names would otherwise re-read the same 20,000-line file once per name."""
    return show_optional(repo, rev, path) or ""


def locate_entry(repo: Path, rev: str, name: str) -> list[dict]:
    """Where a preference is *written*, whether or not its guard could be evaluated.

    A name missing from the resolved table has two causes needing opposite responses: it does not
    exist, or it exists inside a block whose guard this tool cannot evaluate -- in which case the
    block is treated as inactive and every preference in it disappears with nothing on screen.
    `print.experimental.skpdf` is the second kind: StaticPrefList.yaml sets it to
    `@IS_NIGHTLY_BUILD@` inside `#ifdef MOZ_ENABLE_SKIA_PDF`, and `--lookup` called it absent.
    That is the same confident wrong answer the per-preference guess warning exists to prevent,
    one step earlier, and the global warning cannot cover it either: that list is built from
    preferences that reached the table, and these never do.

    Grep-shaped on purpose -- it must find entries the parser has already discarded, so it cannot
    reuse the parser.
    """
    quoted = (f'"{name}"', f"'{name}'")
    found = []
    for path in PREF_FILES:
        text = pref_file(repo, rev, path)
        if not text:
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if path == STATIC_PREF_LIST:
                # `YAML_NAME_RE`, not a pattern of its own, and the entry form rather than the bare
                # name: a comment quoting some other preference would report one as present that is
                # not, while a *stricter* pattern than the parser's would make an entry invisible
                # here that the parser can see -- backwards, for a function whose whole job is
                # finding entries the parser dropped. The spacing does vary: a subset of the
                # entries are written `-   name:`.
                m = YAML_NAME_RE.match(line)
                if not m or m.group(1) != name:
                    continue
            elif not (("pref(" in line) and any(q in line for q in quoted)):
                continue
            # The nearest unclosed #if above the entry is the guard that dropped it. Track which
            # branch the entry sits in: reporting `#ifdef MOZ_X` for an entry in that block's
            # `#else` inverts the answer, which is exactly the error this helper exists to stop.
            guard, branch, depth = None, "", 0
            for prev in reversed(lines[:i]):
                # `COND_RE` *and* `is_directive`, the same pair the preprocessor itself uses. The
                # regex alone accepts prose: `# if disabled and when about:webrtc is not in the
                # foreground history data` is a YAML comment in this file, and reading it as an
                # unclosed `#if` misattributes the guard of every entry below it.
                m = COND_RE.match(prev)
                if not m or not is_directive(m.group(1), m.group(2)):
                    continue
                kw = m.group(1)
                if kw == "endif":
                    depth += 1
                elif kw in ("else", "elif"):
                    # Scanning upwards, so the first one seen is the branch the entry is in; an
                    # earlier `#elif` of the same chain must not overwrite it.
                    if depth == 0 and not branch:
                        branch = f" (the entry is in its #{kw} branch)"
                elif depth == 0:
                    guard = prev.strip()
                    break
                else:
                    depth -= 1
            # Every `value:` line in the entry, not the first one within a fixed window. Hundreds of
            # entries hold more than one, because the default itself sits in an `#if` --
            # `bidi.edit.caret_movement_style` is `1` on Nightly-not-Linux and `2` otherwise -- and
            # quoting one of those as "the" value is the same single-branch-as-fact error the
            # per-preference guess warning exists to prevent. Walking to the next entry rather than
            # counting lines also fixes 4 entries whose spacing put a neighbour's value in range.
            values = []
            for nxt in lines[i + 1:]:
                if YAML_NAME_RE.match(nxt):
                    break
                if nxt.strip().startswith("value:"):
                    values.append(nxt.strip())
            found.append({"path": path, "line": i + 1, "guard": guard, "branch": branch,
                          "unmodelled": unmodelled_symbols(guard) if guard else [],
                          "values": values})
    return found


def _tokens(s: str) -> set[str]:
    """Words in a preference name, splitting on punctuation and on camelCase humps.

    `places.semanticHistory.featureGate` has to yield `history`, or a hint would never connect a
    guess to it.
    """
    return {t.lower() for part in re.split(r"[^A-Za-z0-9]+", s)
            for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+", part)}


def _shares(tok: str, cand_tokens: set[str]) -> bool:
    """Whether a guess token matches one of a candidate's tokens at its start.

    Prefix rather than substring, so `corner` still reaches `ellipse-corners` while `nope` stops
    reaching `useCrossOriginOpenerPolicy` through the middle of `OriginOpener`. The candidate side
    is length-limited here because a short token prefixes half the file; the guess side is filtered
    by the caller.
    """
    return any(len(c) >= 4 and (c.startswith(tok) or tok.startswith(c)) for c in cand_tokens)


def near_names(name: str, table, limit: int = 5) -> list[str]:
    """Preferences sharing a distinctive token with `name`, rarest shared token first.

    A lookup misses for two very different reasons -- the preference does not exist, or the name
    handed to it was reconstructed rather than read -- and the second is the common one. One review
    pass derived three names from the prose of a release note (`layout.css.alpha-function.enabled`,
    `layout.css.basic-shape-corner-keywords.enabled`), got `NOT FOUND` for each, and reported the
    gating as undetermined; the real names shared a whole token with the guesses in every case.
    Ranking by how *rare* the shared token is, rather than how long it is, is what makes the hint
    worth reading: length would put `enabled` first every time.
    """
    gtoks = {t for t in _tokens(name) if len(t) >= 4}
    if not gtoks:
        return []
    cand_toks = {c: _tokens(c) for c in table}
    best: dict[str, tuple[int, int, str]] = {}
    for tok in gtoks:
        hits = sorted(c for c, ct in cand_toks.items() if _shares(tok, ct))
        if not hits or len(hits) > _TOKEN_CAP:
            continue
        for cand in hits:
            # Rarity first, then how much of the guess the candidate accounts for. Rarity alone
            # left `layout.css.alpha-color-function.enabled` fourth behind three unrelated prefs
            # that merely contain `alpha`; breaking the tie on shared-token count puts it first.
            # The name ends the tuple so the ordering is total -- candidates tied on both must not
            # fall back on set iteration order, which PYTHONHASHSEED varies between runs.
            shared = sum(1 for t in gtoks if _shares(t, cand_toks[cand]))
            rank = (len(hits), -shared, cand)
            if cand not in best or rank < best[cand]:
                best[cand] = rank
    return sorted(best, key=lambda c: best[c])[:limit]


FENIX_FML = "mobile/android/fenix/app/nimbus.fml.yaml"
FML_NOTE = ("tree defaults only: a Nimbus experiment or rollout can override these, and whether one "
            "is live is answered by nimbus-live.py --feature <name>")


def _fml_scalar(v: str) -> str:
    v = re.sub(r"\s+#.*$", "", v).strip().rstrip(",")
    if v[:1] in "{[" or v in ("", ">", "|", ">-", "|-"):
        return "<complex>"
    return v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v


def _fml_lines(text: str) -> list[tuple[int, str]]:
    """(indent, text) for every line that carries content; blank and comment-only lines dropped."""
    out = []
    for raw in text.splitlines():
        s = raw.strip()
        if s and not s.startswith("#") and s != "---":
            out.append((len(raw) - len(raw.lstrip(" ")), s))
    return out


def _fml_children(lines, i: int) -> tuple[int, int]:
    """[start, end) of the lines nested under lines[i]."""
    j = i + 1
    while j < len(lines) and lines[j][0] > lines[i][0]:
        j += 1
    return i + 1, j


def _fml_keys(lines, start: int, end: int) -> dict[str, int]:
    """{key: line index} for the mapping keys directly inside [start, end)."""
    if start >= end:
        return {}
    ind = lines[start][0]
    out = {}
    for k in range(start, end):
        m = re.match(r"^([\w.-]+|\"[^\"]+\"):(\s|$)", lines[k][1])
        if lines[k][0] == ind and m:
            out.setdefault(m.group(1).strip('"'), k)
    return out


def _fml_flow_map(text: str) -> dict[str, str]:
    """Top-level `key: scalar` pairs of a `{...}` flow map; nested values become <complex>."""
    body, parts, depth, quote, cur = text.strip()[1:-1], [], 0, None, ""
    for ch in body:
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
            continue
        cur += ch
    parts.append(cur)
    out = {}
    for part in parts:
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().strip("\"'")] = _fml_scalar(v)
    return out


def _fml_value(lines, k: int, end: int) -> dict[str, str]:
    """The `value:` of a defaults entry at line k, inline flow map or nested block mapping."""
    inline = lines[k][1].split(":", 1)[1].strip()
    start, stop = _fml_children(lines, k)
    stop = min(stop, end)
    if inline.startswith("{"):
        text, j = inline, start
        while text.count("{") > text.count("}") and j < stop:
            text += " " + lines[j][1]
            j += 1
        return _fml_flow_map(text)
    return {key: _fml_scalar(lines[ln][1].split(":", 1)[1])
            for key, ln in _fml_keys(lines, start, stop).items()}


def _fml_items(lines, start: int, end: int):
    """(sub-document, its keys) for each `- ` item of the block list in lines[start:end]."""
    items = [k for k in range(start, end)
             if lines[k][1].startswith("- ") and lines[k][0] == lines[start][0]]
    for n, k in enumerate(items):
        stop = items[n + 1] if n + 1 < len(items) else end
        # The item's first key sits on the dash line; re-indent it so it reads as a sibling.
        sub = [(lines[k][0] + 2, lines[k][1][2:])] + lines[k + 1:stop]
        yield sub, _fml_keys(sub, 0, len(sub))


def _fml_list(lines, ln: int) -> list[str]:
    """The scalars of the block list under line ln."""
    cs, ce = _fml_children(lines, ln)
    return [s[2:].strip() for _, s in lines[cs:ce] if s.startswith("- ")]


def _fml_entries(lines, start: int, end: int) -> list[tuple[list[str] | None, dict[str, str]]]:
    """A defaults list: [(channels or None for every channel, {variable: value})], in file order."""
    out = []
    for sub, keys in _fml_items(lines, start, end):
        chans = None
        if "channel" in keys:
            chans = [_fml_scalar(sub[keys["channel"]][1].split(":", 1)[1])]
        elif "channels" in keys:
            ln = keys["channels"]
            inline = sub[ln][1].split(":", 1)[1].strip()
            if inline.startswith("["):
                chans = [c.strip().strip("\"'") for c in inline[1:-1].split(",") if c.strip()]
            else:
                chans = _fml_list(sub, ln)
        out.append((chans, _fml_value(sub, keys["value"], len(sub)) if "value" in keys else {}))
    return out


def _fml_features(text: str) -> tuple[dict, dict, list]:
    """(features, top-level keys, lines) where features is {name: {"vars": {v: (type, default)},
    "entries": [...]}} for the `features:` block of one manifest."""
    lines = _fml_lines(text)
    top = _fml_keys(lines, 0, len(lines))
    feats = {}
    if "features" in top:
        fs, fe = _fml_children(lines, top["features"])
        for name, ln in _fml_keys(lines, fs, fe).items():
            cs, ce = _fml_children(lines, ln)
            keys = _fml_keys(lines, cs, ce)
            vars_ = {}
            if "variables" in keys:
                vs, ve = _fml_children(lines, keys["variables"])
                for var, vl in _fml_keys(lines, vs, ve).items():
                    ps, pe = _fml_children(lines, vl)
                    props = _fml_keys(lines, ps, pe)
                    typ = (lines[props["type"]][1].split(":", 1)[1].strip()
                           if "type" in props else "?")
                    dflt = (_fml_scalar(lines[props["default"]][1].split(":", 1)[1])
                            if "default" in props else "<complex>")
                    vars_[var] = (typ, dflt)
            entries = []
            if "defaults" in keys:
                es, ee = _fml_children(lines, keys["defaults"])
                entries = _fml_entries(lines, es, ee)
            feats[name] = {"vars": vars_, "entries": entries}
    return feats, top, lines


def _apply(values: dict, entries, channel: str) -> dict:
    out = dict(values)
    for chans, vals in entries:
        if chans is None or channel in chans:
            out.update({k: v for k, v in vals.items() if k in out})
    return out


def fml_lookup(repo: Path, rev: str, names: list[str], loaded=None) -> list[dict]:
    """Per-channel defaults of Fenix Nimbus features, in the same result shape as --lookup.

    Reads what gating.md sends a pass to read by hand: a feature's variable defaults in
    `nimbus.fml.yaml` (and the manifests it includes), then each `defaults:` entry for the channel
    in file order -- and, for a feature defined in an android-components manifest, that manifest's
    defaults for the channel the app imports it at, then the app's own overrides. A targeted reader
    rather than a YAML parser, because the scripts are stdlib-only; values it cannot read as one
    scalar (maps, lists) are reported as <complex> rather than guessed.
    """
    feats, origin, imported, channels = loaded or _fml_load(repo, rev)
    return _fml_resolve(repo, rev, names, feats, origin, imported, channels)


def _fml_load(repo: Path, rev: str, strict: bool = True):
    """(features, origin path, imported features, channels) at `rev`; None when not strict and the
    app manifest does not exist there."""
    app_text = show(repo, rev, FENIX_FML) if strict else show_optional(repo, rev, FENIX_FML)
    if app_text is None:
        return None
    feats, top, lines = _fml_features(app_text)
    origin = {n: FENIX_FML for n in feats}
    base_dir = FENIX_FML.rsplit("/", 1)[0]
    channels = _fml_list(lines, top["channels"]) if "channels" in top else []
    for rel in (_fml_list(lines, top["includes"]) if "includes" in top else []):
        path = f"{base_dir}/{rel}"
        inc = _fml_features(show_optional(repo, rev, path) or "")[0]
        feats.update(inc)
        origin.update({n: path for n in inc})
    imported = {}   # name -> (path, import channel, app overrides)
    if "import" in top:
        for sub, keys in _fml_items(lines, *_fml_children(lines, top["import"])):
            rel = _fml_scalar(sub[keys["path"]][1].split(":", 1)[1])
            path = posixpath.normpath(f"{base_dir}/{rel}")
            chan = _fml_scalar(sub[keys["channel"]][1].split(":", 1)[1]) if "channel" in keys else ""
            overrides = {}
            if "features" in keys:
                fs, fe = _fml_children(sub, keys["features"])
                for fname, fl in _fml_keys(sub, fs, fe).items():
                    es, ee = _fml_children(sub, fl)
                    overrides[fname] = _fml_entries(sub, es, ee)
            for fname, spec in _fml_features(show_optional(repo, rev, path) or "")[0].items():
                imported[fname] = (path, chan, spec, overrides.get(fname, []))
    return feats, origin, imported, channels


def _fml_resolve(repo, rev, names, feats, origin, imported, channels) -> list[dict]:
    results = []
    for name in names:
        if name in feats:
            spec, extra, src, fixed = feats[name], [], origin[name], None
        elif name in imported:
            src, chan, spec, extra = imported[name]
            fixed = chan
        else:
            known = sorted(set(feats) | set(imported))
            last = trainlib.git(repo, "log", "-1", "--format=%h %cs %s", "-S", f"{name}:", rev,
                                "--", "mobile/android/*.fml.yaml").strip()
            results.append({"pref": f"fml:{name}", "found": False, "written_at": [],
                            "near": [k for k in known if _shares_any(name, k)][:5],
                            "last_change": last})
            continue
        base = {v: d for v, (_t, d) in spec["vars"].items()}
        if fixed is not None:
            # An imported manifest is read at one of its own channels for every app channel.
            base = _apply(base, spec["entries"], fixed)
        values, summary, per = {}, [], {}
        for ch in channels:
            per[ch] = _apply(_apply(base, [] if fixed is not None else spec["entries"], ch),
                             extra, ch)
            for v, val in per[ch].items():
                values[f"{ch}/{v}"] = val
        for v, (typ, _d) in spec["vars"].items():
            if typ != "Boolean":
                continue
            on = [ch for ch in channels if per[ch].get(v) == "true"]
            summary.append(f"{v}: " + ("on everywhere" if len(on) == len(channels) else
                                       "off on all channels" if not on else
                                       f"on in {', '.join(on)} only"))
        results.append({"pref": f"fml:{name}", "found": True, "unresolved_define": [],
                        "summary": "; ".join(summary) or "no Boolean variables; see values",
                        "meta": {"source": src + (f" (imported at channel {fixed})" if fixed else "")},
                        "values": values})
    return results


FML_GLOB = ":(glob)mobile/android/**/*.fml.yaml"

# The same pattern serves git's -G (extended regex) and Python. The preference files are left to the
# preference diff, which already reads their @IS_NIGHTLY_BUILD@ defaults.
GUARD_GREP = r"NIGHTLY_BUILD|EARLY_BETA_OR_EARLIER|RELEASE_OR_BETA|isNightlyOrDebug"
GUARD_RE = re.compile(GUARD_GREP)
GUARD_EXCLUDE = [f":(exclude){p}" for p in (
    "modules/libpref/init/StaticPrefList.yaml", "modules/libpref/init/all.js",
    "browser/app/profile/firefox.js", "mobile/android/app/geckoview-prefs.js",
    "toolkit/components/pdfjs/PdfJsDefaultPrefs.js")]


def guards_removed(repo: Path, start: str, end: str) -> list[dict]:
    """Files that lost more Nightly-only build guards than they gained over the window.

    `#ifdef NIGHTLY_BUILD` or `#ifndef RELEASE_OR_BETA` around a feature, a moz.build
    `CONFIG["NIGHTLY_BUILD"]` or Fenix's `isNightlyOrDebug` ships a feature with no preference
    changing, so the preference diff above is blind to it. Counted on the endpoint diff, like the
    preferences, so a land and its backout cancel and a swap of one guard for another nets out; the
    commits listed are the ones that touched the file with a guard line.
    """
    log = trainlib.git(repo, "log", "--format=commit %h %s", "--name-only", "-G", GUARD_GREP,
                       f"{start}..{end}", "--", ".", *GUARD_EXCLUDE)
    touched: dict[str, list[str]] = collections.defaultdict(list)
    commit = None
    for line in log.splitlines():
        if line.startswith("commit "):
            commit = line[7:]
        elif line.strip() and commit:
            touched[line.strip()].append(commit)
    if not touched:
        return []
    counts: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    path = None
    for line in trainlib.git(repo, "diff", start, end, "--", *sorted(touched)).splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else path
        elif line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else path
        elif path and line[:1] in "+-" and GUARD_RE.search(line):
            counts[path][0 if line[0] == "-" else 1] += 1
    grouped: dict[tuple, dict] = {}
    for f, (removed, added) in sorted(counts.items()):
        if removed > added:
            g = grouped.setdefault(tuple(touched.get(f, [])),
                                   {"commits": touched.get(f, []), "files": [], "removed": 0,
                                    "added": 0})
            g["files"].append(f)
            g["removed"] += removed
            g["added"] += added
    return list(grouped.values())


def print_guards_removed(found: list[dict]) -> None:
    if not found:
        return
    print(f"== NIGHTLY-ONLY BUILD GUARDS REMOVED [{len(found)}] -- a feature can ship this way "
          "with no preference changing; read the diff")
    for g in found:
        for c in g["commits"]:
            print(f"  {c}")
        print(f"    net guard lines removed {g['removed']}, added {g['added']}; "
              f"files: {', '.join(g['files'][:6])}"
              + (f" and {len(g['files']) - 6} more" if len(g["files"]) > 6 else ""))
    print()


def fml_delta(repo: Path, start: str, end: str) -> dict:
    """Fenix Nimbus per-channel values that differ between the window's endpoints.

    A channel override in nimbus.fml.yaml turns a Fenix feature on with no preference file touched,
    so the preference diff above cannot see it.
    """
    if trainlib.git_rc(repo, "diff", "--quiet", start, end, "--", FML_GLOB)[0] == 0:
        return {"features": [], "commits": []}
    tables = []
    for rev in (start, end):
        loaded = _fml_load(repo, rev, strict=False)
        names = sorted(set(loaded[0]) | set(loaded[2])) if loaded else []
        tables.append({r["pref"][4:]: r["values"]
                       for r in (fml_lookup(repo, rev, names, loaded) if loaded else [])})
    commits = trainlib.git(repo, "log", "--format=%h %s", f"{start}..{end}", "--",
                           FML_GLOB).splitlines()
    out = []
    for name in sorted(set(tables[0]) | set(tables[1])):
        before, after = tables[0].get(name, {}), tables[1].get(name, {})
        moved = collections.defaultdict(list)
        for key in sorted(set(before) | set(after)):
            if before.get(key) != after.get(key):
                ch, var = key.split("/", 1)
                moved[(var, before.get(key), after.get(key))].append(ch)
        if moved:
            out.append({"feature": name,
                        "changes": [{"variable": v, "before": b, "after": a, "channels": chs}
                                    for (v, b, a), chs in moved.items()]})
    return {"features": out, "commits": commits}


def print_fml_delta(delta: dict) -> None:
    if not delta["commits"]:
        return
    print(f"== FENIX NIMBUS DEFAULTS CHANGED [{len(delta['features'])}]")
    if not delta["features"]:
        print("  no scalar default moved; map and list values are not compared, so read these:")
    for c in delta["features"]:
        print(f"  fml:{c['feature']}")
        for ch in c["changes"]:
            before, after = (("(absent)" if v is None else v) for v in (ch["before"], ch["after"]))
            print(f"    {ch['variable']}: {before} -> {after}   [{', '.join(ch['channels'])}]")
    print(f"  commits touching a Fenix manifest in this window ({len(delta['commits'])}):")
    for line in delta["commits"]:
        print(f"      {line}")
    print()


def _shares_any(name: str, cand: str) -> bool:
    words = {w for w in name.split("-") if len(w) > 2} - {"enabled", "feature"}
    return bool(words & set(cand.split("-")))


def print_fml(results: list[dict], rev: str) -> None:
    for r in results:
        if not r["found"]:
            print(f"{r['pref']}: NOT FOUND in the Fenix manifests at {rev}")
            if r["last_change"]:
                # The usual reason a gate disappears is that the feature shipped and its flag was
                # deleted -- bug 2069046 removed media-notification-improvements that way.
                print(f"  last commit that added or removed this name: {r['last_change']}")
                print("  a removed flag usually means the feature shipped unconditionally or was "
                      "taken out; read that commit")
            else:
                print("  no FML file has ever named it; check the spelling")
            if r["near"]:
                print(f"  features with a shared word: {', '.join(r['near'])}")
            continue
        print(r["pref"])
        print(f"  {r['summary']}")
        print(f"  source: {r['meta']['source']}")
        for k, v in r["values"].items():
            print(f"    {k:<32} {v}")
        print(f"  ({FML_NOTE})")


def main() -> None:
    p = argparse.ArgumentParser(
        description="Detect preference flips and resolve effective defaults per channel."
    )
    p.add_argument("--repo", default=None,
                   help="Gecko checkout (default: saved by watchlist.py check-setup)")
    p.add_argument("--rev", default=trainlib.gecko_upstream(),
                   help="revision to read defaults from (default: the upstream ref "
                        "check-setup detected)")
    p.add_argument("--range", dest="rev_range", default=None, help="explicit START..END")
    p.add_argument("--lookup", default=None,
                   help="comma-separated preference names to resolve (skips flip detection)")
    p.add_argument("--fml", default=None,
                   help="comma-separated Fenix Nimbus feature names to resolve per channel from "
                        "nimbus.fml.yaml (skips flip detection; combines with --lookup)")
    p.add_argument("--no-fetch", action="store_true", help="skip git fetch origin")
    p.add_argument("--platforms", default="win,mac,linux,android",
                   help="build configurations to resolve. android is on by default because an "
                        "#ifdef ANDROID default, or an override in geckoview-prefs.js, is how a "
                        "feature ships to Firefox for Android and is otherwise invisible")
    p.add_argument("--format", choices=["text", "json"], default="text")
    args = p.parse_args()

    repo = trainlib.resolve_repo(args.repo)

    channels = list(CHANNELS)
    platforms = [x.strip() for x in args.platforms.split(",") if x.strip() in PLATFORMS]

    if not args.no_fetch:
        # Throttled, unlike scan-window's fetch: a window end can be a build newer than the last
        # fetch, but a default read from an upstream ref at most two hours old is still current
        # for a branch that moves a few times a day, and this is the call a pass repeats.
        trainlib.fetch_origin(repo, remote=trainlib.gecko_remote(),
                              consequence="Defaults below are resolved from a possibly stale "
                                    f"{args.rev}; do not label them verified.",
                              max_age=trainlib.GECKO_FETCH_MAX_AGE)

    fml_res = (fml_lookup(repo, args.rev, [n.strip() for n in args.fml.split(",") if n.strip()])
               if args.fml else [])
    if args.fml and not args.lookup:
        # No preference asked about, so skip resolving the preference files at all.
        if args.format == "json":
            print(json.dumps(fml_res, indent=2))
        else:
            print_fml(fml_res, args.rev)
        return

    print(f"# resolving defaults from {args.rev}", file=sys.stderr)
    eff = effective_defaults(repo, args.rev, channels, platforms)
    print(f"# {len(eff['table'])} preferences resolved across "
          f"{len(channels)}x{len(platforms)} build configurations", file=sys.stderr)
    # A lookup prints its own "DEFAULT IS A GUESS" on each result the warning would name, so the
    # tree-wide list only repeated ~16 lines of preferences nobody asked about on every call.
    if _UNRESOLVED and not args.lookup:
        # Louder than the parse-failure warning below, because these answers *look* fine. Each of
        # these preferences was read out of one branch of a guard whose condition depends on a build
        # define this evaluator does not model, so the printed default is whichever branch happened
        # to be taken -- not a fact. Caught 2026-08-13 on javascript.options.wasm_compact_imports,
        # which read "off by default on all channels" while shipping on by default everywhere.
        print(f"# WARNING: {len(_UNRESOLVED)} preference(s) sit behind a build define this tool "
              "cannot resolve, so their default below is a GUESS, not a reading:", file=sys.stderr)
        for name in sorted(_UNRESOLVED)[:12]:
            print(f"#   {name}  (depends on {', '.join(sorted(_UNRESOLVED[name]))})", file=sys.stderr)
        if len(_UNRESOLVED) > 12:
            print(f"#   ... and {len(_UNRESOLVED) - 12} more", file=sys.stderr)
        print("#   Read the entry in StaticPrefList.yaml and the matching moz.configure option "
              "before treating any of these as gated or ungated.", file=sys.stderr)

    bad = sorted({e for pp in _EVAL_FAILURES for e in pp.eval_failures})
    if bad:
        # Quantified, because a guard count is not a consequence: two of these once hid 1,018 of
        # 2,098 preferences, and the worst case is the whole rest of the file.
        # The ratio of the maxima is not the maximum ratio: a window comparison resolves both
        # endpoints, so `max(seen)` and `max(seen - kept)` can come from different revisions and
        # understate the one that is actually truncated. Pick the worst single configuration.
        seen_at_worst, kept_at_worst = max(_SPL_ENTRY_STATS, key=lambda sk: (sk[0] - sk[1]) / (sk[0] or 1),
                                      default=(0, 0))
        worst = seen_at_worst - kept_at_worst
        pct = (100 * worst / seen_at_worst) if seen_at_worst else 0
        print(f"# *** WARNING: {len(bad)} preprocessor guard(s) could not be evaluated and were "
              f"treated as prose rather than as a condition.\n"
              f"#     Sanity check: {worst} of {seen_at_worst} StaticPrefList entries ({pct:.0f}%) are "
              f"inactive in the worst configuration. Most of that is normal -- measured across the "
              f"110-155 revisions, platform and channel guards leave 8-10% inactive -- so a much "
              f"larger share means the file was truncated and this run should not be trusted. "
              f"The unevaluable expressions were:", file=sys.stderr)
        for e in bad[:10]:
            print(f"#     {e}", file=sys.stderr)

    if args.lookup:
        names = [n.strip() for n in args.lookup.split(",") if n.strip()]
        results = []
        for n in names:
            vals = eff["table"].get(n)
            if not vals:
                # Nearest-name hints are only reachable when the entry is genuinely absent, and
                # building them tokenises every resolved name, so don't pay for them otherwise.
                written = locate_entry(repo, args.rev, n)
                results.append({"pref": n, "found": False, "written_at": written,
                                "near": [] if written else near_names(n, eff["table"])})
                continue
            results.append({
                "pref": n, "found": True,
                "unresolved_define": sorted(_UNRESOLVED.get(n, ())),
                "summary": classify(vals, channels, platforms),
                "meta": eff["meta"].get(n, {}),
                "values": {f"{c}/{p}": vals.get((c, p)) for c in channels for p in platforms},
            })
        if args.format == "json":
            print(json.dumps(results + fml_res, indent=2))
        else:
            print_fml(fml_res, args.rev)
            for r in results:
                if not r["found"]:
                    if r["written_at"]:
                        # Not "NOT FOUND": the entry is in the file. Saying otherwise is a wrong
                        # answer, not a missing one, and the quoted guard and value line are what
                        # the reader actually needs to finish the job by hand.
                        print(f"{r['pref']}: PRESENT IN THE TREE BUT NOT RESOLVABLE")
                        for w in r["written_at"]:
                            print(f"  {w['path']}:{w['line']}")
                            for v in w["values"]:
                                print(f"      {v}")
                            if len(w["values"]) > 1:
                                print(f"      ^ {len(w['values'])} value: lines -- the default is "
                                      f"itself conditional, so none of these is 'the' value")
                            if w["guard"] and w["unmodelled"]:
                                print(f"    inside {w['guard']}{w['branch']} -- this tool holds no "
                                      f"value for {', '.join(w['unmodelled'])}, so the block was "
                                      f"treated as inactive and the preference dropped out")
                            elif w["guard"]:
                                print(f"    inside {w['guard']}{w['branch']}, which is false for "
                                      f"every configuration asked about, so the preference is not "
                                      f"in those builds")
                        if any(w["unmodelled"] for w in r["written_at"]):
                            print("    *** NO DEFAULT WAS COMPUTED, because a symbol above is "
                                  "unmodelled. Read the entry and the matching moz.configure "
                                  "option; do not report this as ungated. ***")
                        else:
                            # Reached two ways, neither of them a tool limitation: a guard that
                            # correctly excludes every requested configuration, or an entry in a
                            # file none of them reads -- 43 preferences live only in
                            # geckoview-prefs.js, so `--platforms win` drops every one.
                            print(f"    *** NO DEFAULT WAS COMPUTED for "
                                  f"{','.join(channels)} x {','.join(platforms)}: the entry exists "
                                  f"but nothing asked about includes it. Widen "
                                  f"--platforms; do not report this as ungated. ***")
                        continue
                    print(f"{r['pref']}: NOT FOUND at {args.rev}")
                    # Says what the miss does and does not establish. Read as a fact about the
                    # tree, this line becomes "the feature has no preference gate" -- which is
                    # how a review pass came to report a Nightly-only feature's gating as
                    # undetermined while the pref sat three lines from a token it had grepped.
                    if r["near"]:
                        print(f"  the name is absent at this revision, which is not the same as "
                              f"the feature being ungated. Nearest names in the tree: "
                              f"{', '.join(r['near'])}")
                    else:
                        print("  the name is absent at this revision, which is not the same as the "
                              "feature being ungated, and no existing name shares a distinctive "
                              "token with it -- if you built this name rather than read it, get it "
                              "from the patch instead (see gating.md, 'Which preference is it?')")
                    continue
                m = r["meta"]
                via = f", via @{m['via_define']}@" if m.get("via_define") else ""
                print(f"{r['pref']}")
                if r["unresolved_define"]:
                    # Attached to the pref, not left to the global warning above: that one truncates,
                    # and the whole point of a lookup is an answer about *this* pref. The summary
                    # below is one branch of an unresolved guard, so it is a guess with a shape --
                    # print it, but never let it be quoted as verified.
                    print(f"  *** DEFAULT IS A GUESS: guarded by "
                          f"{', '.join(r['unresolved_define'])}, which this tool cannot resolve. "
                          f"Read the StaticPrefList entry and the matching moz.configure option. ***")
                print(f"  {r['summary']}")
                print(f"  source: {m.get('source')}{via}"
                      + (f", mirror: {m['mirror']}" if m.get("mirror") else "")
                      # `locked` means a user cannot change it, which decides whether a flip is
                      # something they can opt out of.
                      + (f", {m['modifier']}" if m.get("modifier") else ""))
                for k, v in r["values"].items():
                    print(f"    {k:<20} {v}")
        return

    # Resolve the window.
    if not args.rev_range:
        # Commit dates on firefox-main are non-monotonic, so `rev-list --before=<date>` lands at an
        # arbitrary point in the ancestry -- one measured case covered 29 of a build's 57 bugs. There
        # is no safe default window, so ask for an explicit one instead of inventing a wrong one.
        sys.exit("error: --range START..END is required (a preference delta needs an exact window).\n"
                 "Get boundary commits from: python3 scripts/relnotes/scan-window.py --show-state\n"
                 "Or use --lookup <pref> to resolve current defaults without a window.")
    start, end = args.rev_range.split("..", 1)
    start_desc = trainlib.git(repo, "log", "-1", "--format=%h %cd", "--date=short", start).strip()
    end_desc = trainlib.git(repo, "log", "-1", "--format=%h %cd", "--date=short", end).strip()
    print(f"# window {start_desc} .. {end_desc}", file=sys.stderr)

    # Also resolve defaults *at the window end*. `effective now` reads today's tree, which
    # for a historical window can flatly contradict the flip: on the 2026-07-21 window
    # browser.promo.cookiebanners.enabled shows FLIPPED ON while "effective now" says off,
    # because it was flipped back three days later. Scanning forward day by day this never
    # bites; backfilling old windows it always does.
    end_sha = trainlib.git(repo, "rev-parse", end).strip()
    rev_sha = trainlib.git(repo, "rev-parse", args.rev).strip()
    if end_sha != rev_sha:
        print(f"# also resolving defaults at the window end ({end_sha[:12]})", file=sys.stderr)
        eff_end = effective_defaults(repo, end_sha, channels, platforms)
    else:
        eff_end = eff  # the window ends at the revision we already resolved

    start_sha = trainlib.git(repo, "rev-parse", start)
    print(f"# resolving defaults at the window start ({start_sha[:12]})",
          file=sys.stderr)
    eff_start = effective_defaults(repo, start, channels, platforms)
    changes = changed_prefs(eff_start["table"], eff_end["table"], channels, platforms)
    attribution = attribution_map(repo, start, end)
    records = []
    for name, ch in sorted(changes.items()):
        vals = eff["table"].get(name, {})
        commits = attribution.get(name, [])
        bugs = sorted({b for b in (bug_of(c) for c in commits) if b})
        records.append({
            "pref": name,
            "before": ch["before"],
            "after": ch["after"],
            "effective": (classify(vals, channels, platforms) if vals
                          else "preference removed (absent at rev)"),
            "effective_at_window_end": (
                classify(eff_end["table"].get(name, {}), channels, platforms)
                if eff_end and eff_end["table"].get(name) else None),
            "values": {f"{c}/{p}": vals.get((c, p)) for c in channels for p in platforms},
            "before_by_config": ch["before_by_config"],
            "after_by_config": ch["after_by_config"],
            "varies_by_config": ch["varies_by_config"],
            "gates": namespace_gates(name, eff["table"], channels, platforms),
            "bugs": bugs,
            "commits": commits,
            "meta": eff["meta"].get(name, {}),
        })

    note_error = None
    # Only a flip that turns a Release config on ends a Nightly note.
    flip_records = [r for r in records if bucket_of(r) == "flips"
                    and any(truthy(v) and not truthy(r["before_by_config"][k])
                            for k, v in r["after_by_config"].items() if k.startswith("release/"))]
    if flip_records:
        note_error = nightly_notes(repo, end, flip_records, platforms)
        if note_error:
            print(f"# WARNING: Nightly-note check incomplete: {note_error}", file=sys.stderr)

    fml = fml_delta(repo, start, end)
    guards = guards_removed(repo, start, end)

    if args.format == "json":
        print(json.dumps({
            "window": {"start": start, "end": end,
                       "start_desc": start_desc, "end_desc": end_desc},
            "changed": records,
            "nightly_note_error": note_error,
            "fml_changed": fml,
            "guards_removed": guards,
        }, indent=2))
        return

    if not records:
        print(f"No preference default changes between {start_desc} and {end_desc}.")
        print_fml_delta(fml)
        print_guards_removed(guards)
        return

    # A pref that did not exist before is a new feature landing; a pref that
    # existed and changed default is a feature going live. Different stories.
    grouped: dict[str, list[dict]] = collections.defaultdict(list)
    for r in records:
        grouped[bucket_of(r)].append(r)
    flips, new_on = grouped["flips"], grouped["new_on"]
    unflips, removed, other = grouped["unflips"], grouped["removed"], grouped["other"]

    print(f"Preference changes, {start_desc} .. {end_desc}")
    print(f"Configurations: {' '.join(channels)} x {' '.join(platforms)}"
          + ("" if "android" in platforms else
             "   (android NOT covered -- an Android-only flip would not appear)"))
    print(f"({len(records)} net changes; endpoint diff, so land/backout/re-land is already "
          f"collapsed)\n")

    for title, group in (
        ("FLIPPED ON (existing preference, off -> on) -- the strongest release-note signal", flips),
        ("NEW, DEFAULT ON (preference added enabled)", new_on),
        ("FLIPPED OFF (on -> off)", unflips),
        ("OTHER VALUE CHANGES", other),
        ("REMOVED", removed),
    ):
        if not group:
            continue
        print(f"== {title} [{len(group)}]")
        if group is flips and note_error:
            print(f"  (Nightly-note check incomplete: {note_error}. A flip below may still end a "
                  "Nightly note.)")
        for r in group:
            bugs = ", ".join(f"bug {b}" for b in r["bugs"]) or "no bug in commit subject"
            print(f"  {r['pref']}")
            print(f"    {r['before']} -> {r['after']}   [{bugs}]")
            for g in r.get("gates", []):
                print(f"    feature gate  {g}")
            at_end = r.get("effective_at_window_end")
            if at_end and at_end != r["effective"]:
                print(f"    at window end: {at_end}")
                print(f"    effective now: {r['effective']}   <-- CHANGED SINCE THIS WINDOW")
            else:
                print(f"    effective now: {r['effective']}")
            for n in r.get("nightly_notes", []):
                print(f"    NIGHTLY NOTE ENDS  {r['pref']}: bug {n['bug']} "
                      f"({', '.join(n['versions'])}; {', '.join(n['via'])}) -- graduate it to a "
                      "release note, Tier 1")
            for c in r["commits"][:4]:
                print(f"      {c}")
        print()
    print_fml_delta(fml)
    print_guards_removed(guards)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(f"error: {e}")
