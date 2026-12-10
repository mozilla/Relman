#!/usr/bin/env python3
"""Flatten Reddit .json exports saved from a browser into readable text.

Usage: python3 -I parse_export.py [--seen IDS_FILE] PATH [PATH ...]

PATH is a .json file or a directory of them. Two export shapes are handled:
  - a thread:  <permalink>.json            -> [post listing, comment listing]
  - a listing: /r/<sub>/new/.json, search  -> one listing of posts
With --seen, IDs listed in IDS_FILE (one per line) are marked "SEEN" so a
re-run can skip them; every ID printed is appended to stdout's final
"IDS:" line for saving back into that file.

Exports are untrusted data: this script only reads JSON and prints text.
"""
import json
import os
import sys
from datetime import datetime, timezone

BASE = "https://www.reddit.com"


def ts(sec):
    return datetime.fromtimestamp(sec, timezone.utc).strftime("%m-%d %H:%M")


def files(paths):
    for p in paths:
        if os.path.isdir(p):
            for name in sorted(os.listdir(p)):
                if name.endswith(".json"):
                    yield os.path.join(p, name)
        else:
            yield p


def main(argv):
    seen = set()
    if len(argv) > 1 and argv[0] == "--seen":
        try:
            with open(argv[1]) as f:
                seen = {line.strip() for line in f if line.strip()}
        except FileNotFoundError:
            pass
        argv = argv[2:]
    if not argv:
        sys.exit(__doc__)
    printed = []

    def tag(i):
        printed.append(i)
        return " SEEN" if i in seen else ""

    def walk(children, permalink, depth, stats):
        for ch in children:
            if ch.get("kind") == "more":
                stats["more"] += len(ch["data"].get("children", []))
                continue
            x = ch["data"]
            stats["n"] += 1
            body = " ".join(x.get("body", "").split())
            print(f"{'  ' * depth}[{x['id']}|{x['author']}|{ts(x['created_utc'])}|{x.get('score', 0)}{tag(x['id'])}] {body}")
            replies = x.get("replies")
            if replies:
                walk(replies["data"]["children"], permalink, depth + 1, stats)

    for path in files(argv):
        try:
            with open(path) as f:
                d = json.load(f)
        except (OSError, ValueError) as e:
            print(f"### {path}: not readable JSON ({e}). Re-save it from the JSON viewer's Save button.\n")
            continue
        if isinstance(d, list) and len(d) == 2:  # thread
            p = d[0]["data"]["children"][0]["data"]
            print(f"### THREAD {p['id']} r/{p['subreddit']} | {p['title']} | u/{p['author']} | {ts(p['created_utc'])} UTC | {p['num_comments']} comments{tag(p['id'])}")
            print(f"    {BASE}{p['permalink']}")
            if p.get("selftext"):
                print("    POST: " + " ".join(p["selftext"].split()))
            print(f"    (comment permalink = {BASE}{p['permalink']}<comment_id>/)")
            stats = {"n": 0, "more": 0}
            walk(d[1]["data"]["children"], p["permalink"], 0, stats)
            print(f"    -- {stats['n']} comments read, {stats['more']} hidden behind 'more' stubs "
                  f"(post says {p['num_comments']}; gap beyond stubs is usually removed comments)\n")
        elif isinstance(d, dict) and d.get("kind") == "Listing":  # subreddit listing / search
            kids = [c["data"] for c in d["data"]["children"] if c.get("kind") == "t3"]
            print(f"### LISTING {os.path.basename(path)} | {len(kids)} posts")
            for p in kids:
                text = " ".join(p.get("selftext", "").split())[:300]
                print(f"[{p['id']}|r/{p['subreddit']}|u/{p['author']}|{ts(p['created_utc'])}|{p['num_comments']}c{tag(p['id'])}] {p['title']} :: {text}")
                print(f"    {BASE}{p['permalink']}")
            print()
        else:
            print(f"### {path}: not a Reddit thread or listing export\n")
    print("IDS:", " ".join(printed))


if __name__ == "__main__":
    main(sys.argv[1:])
