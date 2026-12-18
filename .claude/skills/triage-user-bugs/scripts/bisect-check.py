#!/usr/bin/env python3
"""Automatic good/bad oracle for `mozregression --command`.

Launches one Firefox build windowed (real WebRender path, not headless SWGL)
under Marionette, loads a testcase, waits, then judges it by ONE of:

  --js EXPR        JS expression evaluated in the content page; truthy = good.
  --pixel-good C   composited-pixel check: >= --min-pixels pixels of colour C
                   (hex RRGGBB, +/- --tolerance per channel) = good, else bad.
  --pixel-bad C    composited-pixel check: >= --min-pixels pixels of C = bad,
                   else good.
  --crash-is-bad   additionally (combinable with the above): a crash or hang
                   while loading the testcase counts as bad, not indeterminate.

Exit codes: 0 = good, 1 = bad, 2 = indeterminate (launch failure, Marionette
error, readback that matches neither side). mozregression treats 2 as "bad",
so ALWAYS review the log afterwards and discard the bisect result if any run
logged "indeterminate".

Every run appends one line to --log with the verdict and the evidence
(pixel counts / JS result / renderer), so the bisect is auditable.

Usage with mozregression (quote {binary}: the path contains "Firefox Nightly.app"):
  ~/.venvs/mozregression/bin/mozregression --good 150 --persist <dir> \
    --command "~/.venvs/mozregression/bin/python -W ignore <skill>/scripts/bisect-check.py \
               '{binary}' --url file:///tmp/claude/bisect-<bug>/testcase/x.html \
               --pixel-good ff4444 --log /tmp/claude/bisect-<bug>/oracle.log"

Validate on a known-good and a known-bad build BEFORE bisecting:
  python bisect-check.py <good-binary> --url ... --pixel-good ... --save good.png
  python bisect-check.py <bad-binary>  --url ... --pixel-good ... --save bad.png
and look at the saved images.

Requires: pip install mozregression marionette-driver pillow (in ~/.venvs/mozregression).
"""
import argparse
import base64
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

READBACK = r"""
const win = Services.wm.getMostRecentWindow("navigator:browser");
const c = win.document.createElementNS("http://www.w3.org/1999/xhtml", "canvas");
const w = win.innerWidth, h = win.innerHeight;
c.width = w; c.height = h;
const ctx = c.getContext("2d");
// Same flags the reftest harness uses: read back what the compositor drew,
// including remote (content-process) layers.
ctx.drawWindow(win, 0, 0, w, h, "rgb(255,255,255)",
               ctx.DRAWWINDOW_USE_WIDGET_LAYERS | ctx.DRAWWINDOW_DRAW_CARET |
               ctx.DRAWWINDOW_DRAW_VIEW);
return [c.toDataURL("image/png"), win.windowUtils.layerManagerType];
"""

USER_JS = """
user_pref("marionette.port", {port});
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("browser.aboutwelcome.enabled", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("app.update.disabledForTesting", true);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.tabs.warnOnClose", false);
{extra}
"""


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def count_colour(img, hexcol, tol):
    r0, g0, b0 = (int(hexcol[i:i + 2], 16) for i in (0, 2, 4))
    n = 0
    for r, g, b in img.convert("RGB").getdata():
        if abs(r - r0) <= tol and abs(g - g0) <= tol and abs(b - b0) <= tol:
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("binary")
    ap.add_argument("--url", required=True, help="testcase URL (prefer a local file:// copy)")
    ap.add_argument("--js")
    ap.add_argument("--pixel-good")
    ap.add_argument("--pixel-bad")
    ap.add_argument("--crash-is-bad", action="store_true")
    ap.add_argument("--min-pixels", type=int, default=5000)
    ap.add_argument("--tolerance", type=int, default=20)
    ap.add_argument("--wait", type=float, default=3.0, help="seconds after load before judging")
    ap.add_argument("--width", type=int, default=900)
    ap.add_argument("--height", type=int, default=700)
    ap.add_argument("--pref", action="append", default=[],
                    help='extra pref line body, e.g. \'"gfx.webrender.software", true\'')
    ap.add_argument("--save", help="save the readback PNG here (for endpoint validation)")
    ap.add_argument("--log", default="/tmp/claude/bisect-oracle.log")
    a = ap.parse_args()

    modes = [m for m in (a.js, a.pixel_good, a.pixel_bad) if m]
    if len(modes) != 1:
        ap.error("give exactly one of --js, --pixel-good, --pixel-bad")

    from marionette_driver.marionette import Marionette
    from PIL import Image

    verdict, evidence = "indeterminate", ""
    port = free_port()
    with tempfile.TemporaryDirectory() as tmp:
        profile = os.path.join(tmp, "profile")
        os.mkdir(profile)
        extra = "\n".join(f"user_pref({p});" for p in a.pref)
        with open(os.path.join(profile, "user.js"), "w") as f:
            f.write(USER_JS.format(port=port, extra=extra))
        env = {
            **os.environ,
            # Chrome-context execute_script needs this on recent builds.
            "MOZ_REMOTE_ALLOW_SYSTEM_ACCESS": "1",
            # Keep the build away from the real ~/Library/Application Support/Firefox:
            # older builds exit(1) at startup when it is not accessible (sandboxed shell).
            "MOZ_APP_DATA": os.path.join(tmp, "appdata"),
            "MOZ_LOCAL_APP_DATA": os.path.join(tmp, "localappdata"),
            "MOZ_CRASHREPORTER_DISABLE": "1",
            "MOZ_DISABLE_SAFE_MODE_KEY": "1",
        }
        proc = subprocess.Popen(
            [a.binary, "-no-remote", "-profile", profile, "--marionette"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        started = False
        try:
            m = Marionette(host="127.0.0.1", port=port)
            m.raise_for_port(timeout=90)
            m.start_session()
            started = True
            m.set_window_rect(width=a.width, height=a.height)
            m.navigate(a.url)
            time.sleep(a.wait)
            if a.js:
                result = m.execute_script(f"return ({a.js});")
                verdict = "good" if result else "bad"
                evidence = f"js={json.dumps(result)[:80]}"
            else:
                m.set_context("chrome")
                data_url, renderer = m.execute_script(READBACK)
                img = Image.open(io.BytesIO(base64.b64decode(data_url.split(",", 1)[1])))
                if a.save:
                    img.save(a.save)
                col = a.pixel_good or a.pixel_bad
                n = count_colour(img, col, a.tolerance)
                hit = n >= a.min_pixels
                if a.pixel_good:
                    verdict = "good" if hit else "bad"
                else:
                    verdict = "bad" if hit else "good"
                evidence = f"{col}={n} renderer={renderer!r}"
            try:
                m.delete_session()
            except Exception:
                pass
        except Exception as e:  # noqa: BLE001
            crashed = proc.poll() is not None
            if a.crash_is_bad and started:
                verdict = "bad"
                evidence = f"crash/hang after start (exited={crashed}): {e!r}"[:200]
            else:
                evidence = f"error (exited={crashed}): {e!r}"[:200]
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    os.makedirs(os.path.dirname(a.log) or ".", exist_ok=True)
    with open(a.log, "a") as f:
        f.write(f"{a.binary} {evidence} -> {verdict}\n")
    sys.exit({"good": 0, "bad": 1}.get(verdict, 2))


if __name__ == "__main__":
    main()
