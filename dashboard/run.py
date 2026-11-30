#!/usr/bin/env python3
"""Serve the dashboard on this machine (macOS, Linux or Windows).

    python3 dashboard/run.py          # http://relman.localhost:8100
    python3 dashboard/run.py 9000     # another port

On Windows the command is usually `python` rather than `python3`.

A plain static file server: the page itself talks to Bugzilla and the other
sources. It also answers /updates.json with whether mozilla/Relman main has
dashboard commits this checkout hasn't pulled, for the page's banner. Open it at relman.localhost rather than localhost: browsers treat
each *.localhost name as its own origin, so other dev servers on localhost
cannot read the API key this page keeps in local storage.
"""

import functools
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parent
SITE = DASHBOARD / "site"
UPSTREAM = "https://github.com/mozilla/Relman.git"
FETCH_EVERY = 4 * 3600  # seconds between fetches of UPSTREAM

_upstream = {"sha": None, "at": 0.0}
_fetch_lock = threading.Lock()


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=DASHBOARD, capture_output=True, text=True, timeout=60, check=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).stdout.strip()


def upstream_sha():
    """The tip of UPSTREAM's main, fetched at most every FETCH_EVERY seconds.

    Fetching by URL fills only FETCH_HEAD, so the checkout's remotes and
    branches are left alone, and a fork's origin doesn't matter.
    """
    with _fetch_lock:
        if time.time() - _upstream["at"] > FETCH_EVERY:
            git("fetch", "--quiet", "--no-tags", UPSTREAM, "main")
            _upstream["sha"] = git("rev-parse", "FETCH_HEAD")
            _upstream["at"] = time.time()
        return _upstream["sha"]


def updates():
    """Whether UPSTREAM's main has commits to dashboard/ this checkout lacks.

    Checked against HEAD on every call, so a pull clears it straight away.
    Not a git checkout, no git, or offline: false.
    """
    try:
        return {"behind": bool(git("log", "-1", "--format=%h", f"HEAD..{upstream_sha()}", "--", "."))}
    except (OSError, subprocess.SubprocessError):
        return {"behind": False}


class Handler(http.server.SimpleHTTPRequestHandler):
    # The Windows registry can map .js to text/plain, and browsers refuse to
    # run an ES module served as anything but JavaScript.
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript"}

    def end_headers(self):
        # Without this, browsers keep their own copy of a module and an edit
        # to a check doesn't show until a hard reload. Unchanged files still
        # come back as a cheap 304.
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_GET(self):
        if self.path != "/updates.json":
            return super().do_GET()
        body = json.dumps(updates()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8100
    try:
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", port), functools.partial(Handler, directory=str(SITE)))
    except OSError as e:
        sys.exit(f"Could not listen on port {port} ({e.strerror}). Try another: run.py 9000")
    print(f"Release Management Dashboard: http://relman.localhost:{port}/  (Ctrl+C to stop)", flush=True)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
