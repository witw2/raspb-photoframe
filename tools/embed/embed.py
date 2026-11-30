"""Compute image vectors for the photo frame on a PC with a GPU, and upload them.

    python embed.py --pi http://192.168.1.29 --archive D:\\Photos\\frame
    python embed.py --pi http://192.168.1.29 --query "pies na śniegu"

The Pi says which photos have no vector yet (by SHA-1 fingerprint). This script
finds those photos in your local archive (any file names, any subfolders) or,
if they are not there, downloads them from the Pi; computes SigLIP 2 vectors on
the GPU; and uploads them. Run it again any time: it only does the new photos.

Setup (once):  see README.md in this folder.
"""
import argparse
import concurrent.futures as cf
import hashlib
import io
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np
from PIL import Image, ImageOps

MODEL_ID = "google/siglip2-base-patch16-224"   # the browser uses the ONNX copy of the same model
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
HERE = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(HERE, ".cache", "archive-index.json")
UPLOAD_EVERY = 2000


# ---- talking to the Pi ---------------------------------------------------
class Pi:
    def __init__(self, base, token=""):
        self.base = base.rstrip("/")
        self.token = token

    def _req(self, method, path, body=None, ctype=None, timeout=120):
        req = urllib.request.Request(self.base + path, data=body, method=method)
        if ctype:
            req.add_header("Content-Type", ctype)
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "replace")
                try:
                    msg = json.loads(msg).get("error", msg)
                except ValueError:
                    pass
                raise SystemExit("Pi answered %d for %s %s: %s" % (e.code, method, path, msg))
            except (urllib.error.URLError, OSError) as e:
                if attempt == 3:
                    raise SystemExit("Cannot reach the Pi at %s: %s" % (self.base, e))
                time.sleep(2 + attempt * 3)

    def json(self, method, path, obj=None):
        body = json.dumps(obj).encode() if obj is not None else None
        return json.loads(self._req(method, path, body, "application/json" if body else None))

    def file(self, name):
        return self._req("GET", "/api/photos/%s/file" % urllib.parse.quote(name, safe=""), timeout=300)

    def put_bytes(self, path, data):
        return json.loads(self._req("PUT", path, data, "application/octet-stream", timeout=600))

    def put_vectors(self, records, dim, replace):
        q = urllib.parse.urlencode({"model": MODEL_ID, "dim": dim, "replace": int(replace)})
        return json.loads(self._req("PUT", "/api/vectors?" + q, b"".join(records),
                                    "application/octet-stream", timeout=600))


# ---- local archive -------------------------------------------------------
def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def find_in_archive(folders, wanted):
    """wanted: {sha1: size}. Returns {sha1: path}. Only files with a wanted size are hashed."""
    try:
        with open(INDEX_PATH, encoding="utf-8") as f:
            index = json.load(f)          # path -> [size, mtime, sha1]
    except (OSError, ValueError):
        index = {}
    sizes = set(wanted.values())
    found, hashed = {}, 0
    for folder in folders:
        for root, _, files in os.walk(folder):
            for fn in files:
                if os.path.splitext(fn)[1].lower() not in IMAGE_EXT:
                    continue
                path = os.path.join(root, fn)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_size not in sizes:
                    continue
                entry = index.get(path)
                if not entry or entry[:2] != [st.st_size, st.st_mtime]:
                    entry = [st.st_size, st.st_mtime, sha1_file(path)]
                    index[path] = entry
                    hashed += 1
                    if hashed % 500 == 0:
                        print("  fingerprinted %d archive files..." % hashed, flush=True)
                if entry[2] in wanted:
                    found[entry[2]] = path
    os.makedirs(os.path.dirname(INDEX_PATH), exist_ok=True)
    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        json.dump(index, f)
    return found


# ---- images --------------------------------------------------------------
def crop_bars(im, tolerance=12, share=0.97):
    """Cut uniform letterbox/pillarbox bars (a small date tag inside a bar is allowed)."""
    small = im.copy()
    small.thumbnail((480, 480))
    a = np.asarray(small, dtype=np.int16)
    h, w, _ = a.shape

    def bar_lines(lines, color):
        # how many leading lines are almost all `color`
        count = 0
        for line in lines:
            close = (np.abs(line - color).max(axis=-1) <= tolerance).mean()
            if close < share:
                break
            count += 1
        return count

    top = bar_lines(a, a[0, 0])
    bottom = bar_lines(a[::-1], a[-1, -1])
    left = bar_lines(a.transpose(1, 0, 2), a[0, 0])
    right = bar_lines(a.transpose(1, 0, 2)[::-1], a[-1, -1])
    if top + bottom >= h - 8 or left + right >= w - 8:
        return im          # a plain image, not bars
    sx, sy = im.width / w, im.height / h
    box = (int(left * sx), int(top * sy), im.width - int(right * sx), im.height - int(bottom * sy))
    return im.crop(box)


def load_image(data_or_path):
    src = io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path
    with Image.open(src) as im:
        im.draft("RGB", (960, 540))   # a 4K JPEG decodes at 1/4 size: the model sees 224 px anyway
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
    return crop_bars(im)


# ---- model ---------------------------------------------------------------
class Encoder:
    def __init__(self):
        import torch
        from transformers import AutoModel, AutoProcessor
        self.torch = torch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        if self.device == "cpu":
            print("WARNING: no CUDA GPU found, running on the CPU (much slower)")
        dtype = torch.float16 if self.device == "cuda" else torch.float32
        self.model = AutoModel.from_pretrained(MODEL_ID, dtype=dtype).to(self.device).eval()
        self.proc = AutoProcessor.from_pretrained(MODEL_ID)
        self.dtype = dtype

    def images(self, ims):
        with self.torch.no_grad():
            x = self.proc(images=ims, return_tensors="pt")["pixel_values"].to(self.device, self.dtype)
            v = _tensor(self.model.get_image_features(pixel_values=x)).float()
            return self.torch.nn.functional.normalize(v, dim=-1).cpu().numpy()

    def text(self, text):
        # SigLIP 2 was trained on lowercased text padded to 64 tokens; the browser does the same
        with self.torch.no_grad():
            t = self.proc(text=[text.lower()], padding="max_length", max_length=64,
                          truncation=True, return_tensors="pt").to(self.device)
            v = _tensor(self.model.get_text_features(**t)).float()
            return self.torch.nn.functional.normalize(v, dim=-1).cpu().numpy()[0]


def _tensor(out):
    """transformers 5 returns an output object here, older versions a tensor."""
    return out if hasattr(out, "float") else out.pooler_output


def to_record(sha1hex, vec):
    scale = float(np.abs(vec).max()) / 127.0 or 1e-12
    q = np.clip(np.round(vec / scale), -127, 127).astype(np.int8)
    return bytes.fromhex(sha1hex) + struct.pack("<f", scale) + q.tobytes()


# ---- commands ------------------------------------------------------------
def run_all(args, pi, progress=None):
    """Vectors (search, varied shuffle), faces (People), then the map layout.
    Returns how many photos were processed."""
    if args.map_only:
        import mapper
        return mapper.sync_map(args, pi, progress)
    added = 0 if args.faces_only else sync(args, pi, progress)
    if not args.no_faces:
        import faces
        if os.path.exists(faces.DET_MODEL) and os.path.exists(faces.REC_MODEL):
            find = (lambda wanted: find_in_archive(args.archive, wanted)) if args.archive else (lambda wanted: {})
            added += faces.sync_faces(args, pi, find, progress)
        else:
            print("People: face models not found in tools/embed/models, skipping (see README)")
    if not args.no_map and not args.faces_only:
        import mapper
        added = max(added, mapper.sync_map(args, pi, progress))
    return added


def sync(args, pi, progress=None):
    """Compute and upload vectors for the photos that lack one. Returns how many were added."""
    report = progress or (lambda *a: None)
    st = pi.json("GET", "/api/vectors")
    if st.get("model") and st["model"] != MODEL_ID and not args.replace:
        raise SystemExit("The Pi has vectors from %s. Run with --replace to start over with %s."
                         % (st["model"], MODEL_ID))
    if args.replace and not args.dry_run:
        print("Starting over: dropping the stored vectors on the Pi.")
        pi.json("DELETE", "/api/vectors")
    r = pi.json("GET", "/api/vectors/missing?limit=1000000")
    missing, st = r["missing"], r["status"]
    unhashed = st["photos"] - st["fingerprinted"]
    print("Pi: %d photos, %d with vectors, %d need one%s." % (
        st["photos"], st["with_vector"], len(missing),
        "" if not unhashed else ", %d not fingerprinted yet (run again later for those)" % unhashed))
    if not missing:
        return 0

    report("Looking for %d photos on this PC" % len(missing), 0, len(missing))
    wanted = {m["sha1"]: m["size"] for m in missing}
    local = {}
    if args.archive:
        t = time.time()
        print("Looking for them in your archive...", flush=True)
        local = find_in_archive(args.archive, wanted)
        print("  found %d of %d locally (%.0f s)" % (len(local), len(missing), time.time() - t))
    remote = [m for m in missing if m["sha1"] not in local]
    if remote:
        print("  %d will be downloaded from the Pi (slower)" % len(remote))
    if args.dry_run:
        return 0

    print("Loading %s..." % MODEL_ID, flush=True)
    report("Loading the model", 0, len(missing))
    enc = Encoder()
    dim = None
    records, done, failed, t0 = [], 0, 0, time.time()

    def load(m):
        src = local.get(m["sha1"])
        return m, load_image(src if src else pi.file(m["name"]))

    def flush(final=False):
        nonlocal records
        if records and (final or len(records) >= UPLOAD_EVERY):
            r = pi.put_vectors(records, dim, False)
            print("  uploaded %d vectors (Pi now has %d)" % (len(records), r["vectors"]), flush=True)
            records = []

    with cf.ThreadPoolExecutor(args.workers) as pool:
        batch = []
        for fut in cf.as_completed([pool.submit(load, m) for m in missing]):
            try:
                batch.append(fut.result())
            except SystemExit:
                raise
            except Exception as e:
                failed += 1
                print("  skipped a photo: %s" % e)
                continue
            if len(batch) >= args.batch:
                vecs = enc.images([im for _, im in batch])
                dim = vecs.shape[1]
                records += [to_record(m["sha1"], v) for (m, _), v in zip(batch, vecs)]
                done += len(batch)
                batch = []
                rate = done / (time.time() - t0)
                print("  %d / %d  (%.0f photos/s)" % (done, len(missing), rate), flush=True)
                report("Adding photos", done, len(missing))
                flush()
        if batch:
            vecs = enc.images([im for _, im in batch])
            dim = vecs.shape[1]
            records += [to_record(m["sha1"], v) for (m, _), v in zip(batch, vecs)]
            done += len(batch)
    flush(final=True)
    print("Done: %d photos in %.0f s%s." % (done, time.time() - t0,
                                            "" if not failed else ", %d skipped" % failed))
    del enc
    try:
        import torch
        torch.cuda.empty_cache()   # give the GPU memory back while the helper waits
    except Exception:
        pass
    return done


def helper(args, pi):
    """Wait for the "Add them now" button in the frame's web GUI, then sync.

    Checks in with the frame by long-polling (one request every ~25 s), so the button
    appears only in browsers on this PC: the frame shows it to the address the helper
    checks in from. Also re-runs by itself when photos that were still being
    fingerprinted during a run are ready, and with --auto whenever photos lack vectors.
    """
    state = {"state": "idle", "done": 0, "total": 0, "message": "Ready"}
    pending = False
    print("Helper started: waiting for the button on %s (Ctrl+C to stop)" % pi.base, flush=True)

    def send(st, wait=0):
        return pi.json("POST", "/api/vectors/helper?wait=%d" % wait, st)

    while True:
        try:
            run = send(state, wait=25)["run"]
            if not run and (pending or args.auto):
                v = pi.json("GET", "/api/vectors")
                ready = v["photos"] - v["with_vector"] > 0 and not v["fingerprinting"]
                if ready and v["missing"] > 0:
                    run = True
                elif args.auto and not args.no_faces and not v["fingerprinting"]:
                    ppl = pi.json("GET", "/api/status")["search"].get("people") or {}
                    run = bool(ppl.get("todo"))
                elif pending and not v["fingerprinting"]:
                    pending = False
        except SystemExit as e:
            print(time.strftime("%H:%M:%S"), "frame not reachable, retrying in 60 s:", e, flush=True)
            time.sleep(60)
            continue
        if not run:
            continue

        print(time.strftime("%H:%M:%S"), "starting a run", flush=True)
        last = [0.0]

        def progress(message, done, total):
            if time.time() - last[0] < 2 and done < total:
                return
            last[0] = time.time()
            try:
                send({"state": "running", "done": done, "total": total, "message": message})
            except SystemExit:
                pass

        try:
            progress("Starting", 0, 0)
            added = run_child(args, pi)
            v = pi.json("GET", "/api/vectors")
            waiting = v["photos"] - v["fingerprinted"]
            pending = waiting > 0
            msg = "Done: %d new photos processed" % added if added else "Nothing to add"
            if waiting:
                msg += "; %d more once the frame has fingerprinted them" % waiting
            state = {"state": "idle", "done": added, "total": added, "message": msg}
        except SystemExit as e:
            state = {"state": "idle", "done": 0, "total": 0, "message": "Failed: %s" % e}
        except Exception as e:
            state = {"state": "idle", "done": 0, "total": 0, "message": "Failed: %s" % e}
        print(time.strftime("%H:%M:%S"), state["message"], flush=True)


def run_child(args, pi):
    """Run the job in a separate process, so the waiting helper stays small: PyTorch and
    the models (~0.9 GB of RAM) are freed when the job ends."""
    import subprocess
    cmd = [sys.executable, os.path.abspath(__file__), "--pi", pi.base, "--child-run"]
    for a in args.archive:
        cmd += ["--archive", a]
    for flag in ("no_faces", "faces_only", "map_only", "map_rebuild", "no_map"):
        if getattr(args, flag):
            cmd.append("--" + flag.replace("_", "-"))
    env = dict(os.environ, PHOTOFRAME_TOKEN=args.token or "", PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    result, last = 0, ""
    for line in proc.stdout:
        if line.startswith("RESULT "):
            result = int(line.split()[1])
            continue
        if "Loading weights" in line or "[transformers]" in line:
            continue
        last = line.strip() or last
        print(line, end="", flush=True)
    if proc.wait() != 0:
        raise SystemExit(last or "the run stopped with code %d" % proc.returncode)
    return result


def child_run(args, pi):
    """The job itself, started by the helper: reports progress to the frame directly."""
    last = [0.0]

    def progress(message, done, total):
        if time.time() - last[0] < 2 and done < total:
            return
        last[0] = time.time()
        try:
            pi.json("POST", "/api/vectors/helper?wait=0",
                    {"state": "running", "done": done, "total": total, "message": message})
        except SystemExit:
            pass

    print("RESULT %d" % run_all(args, pi, progress), flush=True)


def query(args, pi):
    enc = Encoder()
    v = enc.text(args.query)
    t = time.time()
    r = pi.json("POST", "/api/search", {"vector": [float(x) for x in v], "model": MODEL_ID, "limit": args.top})
    print("%d photos searched in %.2f s (including network):" % (r["total"], time.time() - t))
    for p in r["photos"]:
        print("  %.3f  %s" % (p["score"], p["name"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pi", required=True, help="frame address, e.g. http://192.168.1.29")
    ap.add_argument("--archive", action="append", default=[],
                    help="folder with the same photos on this PC (repeatable; subfolders included)")
    ap.add_argument("--token", default=os.environ.get("PHOTOFRAME_TOKEN", ""))
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 4),
                    help="threads decoding photos")
    ap.add_argument("--replace", action="store_true", help="drop the Pi's vectors and redo everything")
    ap.add_argument("--dry-run", action="store_true", help="only report what would be done")
    ap.add_argument("--query", help="test: search the frame for this text and print the best matches")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--helper", action="store_true",
                    help="keep running and add new photos when you press the button in the frame's GUI")
    ap.add_argument("--child-run", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--faces-only", action="store_true", help="only find and group faces (People)")
    ap.add_argument("--map-only", action="store_true", help="only update the photo map layout")
    ap.add_argument("--map-rebuild", action="store_true", help="lay out the whole map again from scratch")
    ap.add_argument("--no-map", action="store_true", help="skip the photo map")
    ap.add_argument("--no-faces", action="store_true", help="skip faces (People)")
    ap.add_argument("--auto", action="store_true",
                    help="with --helper: add new photos by itself, without waiting for the button")
    args = ap.parse_args()
    if sys.stdout is None:   # started with pythonw (no console): log to a file instead
        os.makedirs(os.path.join(HERE, ".cache"), exist_ok=True)
        sys.stdout = sys.stderr = open(os.path.join(HERE, ".cache", "helper.log"), "a",
                                       encoding="utf-8", buffering=1)
    elif sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    pi = Pi(args.pi, args.token)
    if args.query:
        query(args, pi)
    elif args.child_run:
        child_run(args, pi)
    elif args.helper:
        try:
            helper(args, pi)
        except KeyboardInterrupt:
            pass
    else:
        run_all(args, pi)


if __name__ == "__main__":
    main()
