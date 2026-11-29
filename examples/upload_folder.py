#!/usr/bin/env python3
"""Upload every photo in a local folder to the Photo Frame, skipping ones already there.

Only uses the Python standard library (3.8+). Safe to run again and again (e.g. from
cron or Task Scheduler): photos already on the frame are skipped, changed ones are
replaced, and nothing is ever uploaded twice.

    python3 upload_folder.py ~/Pictures/frame --host 192.168.1.29
    python3 upload_folder.py ./photos --host 192.168.1.29 --watch 60     # keep syncing
    python3 upload_folder.py ./photos --host 192.168.1.29 --token SECRET # if a token is set

See API.md for the full API.
"""
import argparse
import json
import os
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")


def stored_name(filename):
    """The name the frame will store a file under (mirrors the server's cleaning rules)."""
    n = unicodedata.normalize("NFC", filename).replace("\\", "/").rsplit("/", 1)[-1]
    n = "".join(c for c in n if c.isprintable() and c not in '<>:"|?*')
    n = n.strip().lstrip(".").rstrip(". ")
    stem, ext = os.path.splitext(n)
    return (stem.strip() or "photo")[:150] + ext.lower()


class Frame:
    def __init__(self, host, token=None, timeout=120):
        self.base = host if host.startswith("http") else "http://" + host
        self.base = self.base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(self, method, path, body=None, headers=None):
        """Returns (status, parsed JSON or None). Raises OSError on connection problems."""
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except ValueError:
                return e.code, None

    def info(self, name):
        """Photo details, or None if the frame has no photo with that name."""
        status, data = self.request("GET", "/api/photos/" + urllib.parse.quote(name, safe=""))
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError("GET %s: %s %s" % (name, status, data))
        return data

    def upload(self, path, name, overwrite=False):
        with open(path, "rb") as f:
            body = f.read()
        q = "?name=" + urllib.parse.quote(name, safe="") + ("&overwrite=1" if overwrite else "")
        return self.request("POST", "/api/photos" + q, body,
                            {"Content-Type": "application/octet-stream"})


def sync_file(frame, path, retries=3):
    """Upload one file if needed. Returns 'skipped', 'uploaded', 'replaced' or an error text."""
    name = stored_name(os.path.basename(path))
    size = os.path.getsize(path)
    for attempt in range(retries + 1):
        try:
            existing = frame.info(name)
            if existing and existing["size"] == size:
                return "skipped" if attempt == 0 else "uploaded"  # (a lost reply: it did arrive)
            status, data = frame.upload(path, name, overwrite=existing is not None)
            if status == 201:
                return "replaced" if existing else "uploaded"
            if 400 <= status < 500:  # the frame refused it (not an image, too big, ...): don't retry
                return "error %d: %s" % (status, (data or {}).get("error"))
            problem = "HTTP %d" % status
        except (OSError, RuntimeError) as e:  # connection refused/reset, timeout, Pi restarting
            problem = str(e)
        if attempt < retries:
            time.sleep(2 * (attempt + 1))
    return "failed after %d tries: %s" % (retries + 1, problem)


def sync_folder(frame, folder):
    files = sorted(
        os.path.join(folder, f) for f in os.listdir(folder)
        if f.lower().endswith(EXTENSIONS) and not f.startswith(".")
        and os.path.isfile(os.path.join(folder, f)))
    counts = {}
    for path in files:
        result = sync_file(frame, path)
        key = result.split(" ")[0]
        counts[key] = counts.get(key, 0) + 1
        if result != "skipped":
            print("%-9s %s" % (key, os.path.basename(path)) + ("" if key in ("uploaded", "replaced") else "  -> " + result))
    print("done:", ", ".join("%d %s" % (v, k) for k, v in sorted(counts.items())) or "no photos found")
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder")
    ap.add_argument("--host", required=True, help="frame address, e.g. 192.168.1.29")
    ap.add_argument("--token", default=os.environ.get("PHOTOFRAME_TOKEN"), help="only if the frame uses one")
    ap.add_argument("--watch", type=float, metavar="SECONDS", help="keep running, syncing every N seconds")
    args = ap.parse_args()
    frame = Frame(args.host, args.token)
    while True:
        counts = sync_folder(frame, args.folder)
        if not args.watch:
            sys.exit(1 if any(k not in ("skipped", "uploaded", "replaced") for k in counts) else 0)
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
