#!/usr/bin/env python3
"""Run uplift-facts.py's build_breaks over past release-branch bustages, to measure the check.

Each `a=bustage` commit on beta, release and the ESRs since --since (not main's own, which those
branches inherit) names a bug; the culprits are that bug's earlier commits on the same branch (by
subject, not bustage fixes or backouts), checked as of the oldest culprit's parent, the way a review
sees an uplift before it lands. A name the bustage fix's own changed lines mention is marked `*`: the
fix touched it, so the hit is very likely the cause.

--clean N also runs the N newest other uplifts per branch, whose bugs had no bustage fix, each as of
its parent: anything flagged there is a false positive, so recall and noise come from one run.

Usage:
  bustage-eval.py                       # since 2026-08-01
  bustage-eval.py --since 2026-01-01 --refs esr115 esr140 --clean 10
"""

import argparse
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "relnotes"))
import trainlib  # noqa: E402

_spec = importlib.util.spec_from_file_location("uplift_facts", ROOT / "scripts/uplift/uplift-facts.py")
uf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(uf)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", default="2026-08-01")
    ap.add_argument("--refs", nargs="*", help="default: beta, release and every esr branch")
    ap.add_argument("--repo", help="Firefox checkout (default: the relnotes scripts' one)")
    ap.add_argument("--clean", type=int, default=0, metavar="N", help="also check N clean uplifts per branch")
    args = ap.parse_args()

    repo, remote = trainlib.resolve_repo(args.repo), trainlib.gecko_remote()
    refs = args.refs or [r.split("/", 1)[1] for r in trainlib.git(
        repo, "for-each-ref", "--format=%(refname:lstrip=2)", f"refs/remotes/{remote}/").split()
        if re.fullmatch(rf"{remote}/(beta|release|esr\d+)", r)]

    def check(base: str, shas: list[str]) -> list[str]:
        tree = uf.Tree(repo, remote)
        ref_of = tree.ref
        tree.ref = lambda b: base if b == "uplift" else ref_of(b)
        found = tree.build_breaks([trainlib.git(repo, "show", "--format=", c) for c in shas], "uplift")
        return [x["name"] for kind in found.values() for x in kind]

    def on_main(sha: str) -> bool:
        return trainlib.git_rc(repo, "merge-base", "--is-ancestor", sha, f"{remote}/main")[0] == 0

    seen, busted_bugs = set(), set()
    flagged = starred = total = 0
    for ref in refs:
        for line in trainlib.git(repo, "log", f"{remote}/{ref}", f"--since={args.since}", "-i",
                                 "--grep=a=bustage", "--format=%h %s").splitlines():
            fix, subject = line.split(" ", 1)
            bugs = uf.bugs_of(subject)
            if fix in seen or not bugs or subject.startswith("Revert") or on_main(fix):
                continue
            seen.add(fix)
            busted_bugs.update(bugs)
            culprits = [c.split(" ", 1) for c in trainlib.git(
                repo, "log", f"{fix}^", f"--since={args.since}", "-n", "8", "-i", "-E",
                f"--grep=bug {bugs[0]}([^0-9]|$)", "--format=%h %s").splitlines()]
            culprits = [c for c in culprits if bugs[0] in uf.bugs_of(c[1])
                        and "bustage" not in c[1].lower() and not c[1].startswith("Revert")]
            if not culprits:
                continue
            total += 1
            names = check(f"{culprits[-1][0]}^", [c[0] for c in culprits])
            changed = "\n".join(x for x in trainlib.git(repo, "show", "--format=", fix).splitlines()
                                if x[:1] in "+-" and x[:3] not in ("+++", "---"))
            marked = [n + "*" if re.search(rf"\b{n}\b", changed) else n for n in names]
            flagged += bool(names)
            starred += any(n.endswith("*") for n in marked)
            print(f"{ref:8} {fix} {subject[:70]}\n         culprits {' '.join(c[0] for c in culprits)}: "
                  f"{', '.join(marked) or '-'}", flush=True)
    print(f"\n{flagged} of {total} bustages flagged, {starred} on a name the fix changed")

    if args.clean:
        clean_flagged = clean_total = 0
        for ref in refs:
            picked = 0
            for line in trainlib.git(repo, "log", f"{remote}/{ref}", f"--since={args.since}", "--no-merges",
                                     "--format=%h %s", "--", "*.h", "*.cpp", "*.rs", "*.js", "*.mjs", "*.kt",
                                     "*.java").splitlines():
                if picked == args.clean:
                    break
                sha, subject = line.split(" ", 1)
                bugs = uf.bugs_of(subject)
                if (not bugs or set(bugs) & busted_bugs or subject.startswith("Revert")
                        or "bustage" in subject.lower() or on_main(sha)):
                    continue
                picked += 1
                clean_total += 1
                names = check(f"{sha}^", [sha])
                clean_flagged += bool(names)
                if names:
                    print(f"CLEAN {ref:8} {sha} {subject[:70]}: {', '.join(names)}", flush=True)
        print(f"{clean_flagged} of {clean_total} clean uplifts flagged (false positives)")


if __name__ == "__main__":
    main()
