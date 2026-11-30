"""Render a flight through the 3D photo map as an MP4 (runs on the PC; the frame only
hands over its map data once).

    python video.py --pi http://192.168.1.29                       # ~45 s, 1080p, 30 fps
    python video.py --pi http://192.168.1.29 --seconds 60 --size 3840x2160 --out D:\\map.mp4
    python video.py --pi http://192.168.1.29 --query "plaża o zachodzie"   # only what matches, the rest dimmed
    python video.py --pi http://192.168.1.29 --like 20120708.0.0052min.jpg  # photos like this one

What it does:
  1. downloads /api/map (3D positions, nearest neighbours) and the atlas pages (64 px
     pictures of every photo), cached in .cache/video/;
  2. flies a camera through the cloud: a slow orbit, a dive into the densest cluster, a
     hop along nearest neighbours (those photos get their sharper thumbnails), and a
     pull back out;
  3. draws each frame by projecting every photo, sorting far to near and pasting its
     picture (farther = smaller and darker), and pipes the frames into ffmpeg (H.264).
"""
import argparse
import io
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, ".cache", "video")
SCALE = 100.0                     # layout -1..1 -> world -100..100, like the web map
FOV = 50.0


# ---- data from the frame --------------------------------------------------------------
def fetch(base, path, token="", timeout=120):
    req = urllib.request.Request(base.rstrip("/") + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load_map(base, token, log):
    os.makedirs(CACHE, exist_ok=True)
    m = json.loads(fetch(base, "/api/map", token))
    if not m.get("ready"):
        raise SystemExit("The frame has no map yet: run embed.py (or press Add them now) first.")
    pages = []
    for i, url in enumerate(m["atlas"]["pages"]):
        ver = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("v", ["0"])[0]
        path = os.path.join(CACHE, "atlas-%d-%s.jpg" % (i, ver))
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(fetch(base, url, token))
        pages.append(np.asarray(Image.open(path).convert("RGB")))
    log("Map: %d photos, %d atlas pages" % (m["count"], len(pages)))
    cell, grid = m["atlas"]["cell"], m["atlas"]["grid"]
    n = m["count"]
    sprites = np.zeros((n, cell, cell, 3), np.uint8)
    for i, s in enumerate(m["slot"]):
        if s < 0 or s // (grid * grid) >= len(pages):
            sprites[i] = 90                                   # no picture yet: grey
            continue
        pg, c = divmod(s, grid * grid)
        r, k = divmod(c, grid)
        sprites[i] = pages[pg][r * cell:(r + 1) * cell, k * cell:(k + 1) * cell]
    xyz = np.array(m["xyz"], np.float32).reshape(-1, 3) * SCALE
    knn = np.array(m["knn"], np.int64).reshape(n, m["k"])
    return m["names"], xyz, knn, sprites


# ---- camera path ------------------------------------------------------------------------
def smooth(t):
    t = min(1.0, max(0.0, t))
    return t * t * (3 - 2 * t)


def lerp(a, b, t):
    return a + (b - a) * t


def densest(xyz, radius=8.0, sample=3000, seed=3):
    """The photo with the most other photos within `radius`: the heart of a big cluster."""
    rng = np.random.default_rng(seed)
    idx = rng.choice(len(xyz), min(sample, len(xyz)), replace=False)
    best, score = idx[0], -1
    for i in idx:
        c = int((((xyz - xyz[i]) ** 2).sum(1) < radius * radius).sum())
        if c > score:
            best, score = i, c
    return int(best)


def neighbour_walk(start, knn, hops):
    path, seen = [start], {start}
    cur = start
    for _ in range(hops):
        nxt = next((int(j) for j in knn[cur] if j >= 0 and int(j) not in seen), None)
        if nxt is None:
            break
        path.append(nxt)
        seen.add(nxt)
        cur = nxt
    return path


def match_walk(xyz, matches, stops):
    """A short route through the best matches: start at the best one, then always fly to
    the nearest match not visited yet (so the camera doesn't zig-zag across the cloud)."""
    todo = list(matches[:stops])
    path = [todo.pop(0)]
    while todo:
        p = xyz[path[-1]]
        k = int(np.argmin([((xyz[j] - p) ** 2).sum() for j in todo]))
        path.append(todo.pop(k))
    return path


def camera_path(xyz, knn, seconds, log, matches=None, hops=7):
    """Returns f(t) -> (camera position, look-at target) for t in [0, seconds].
    With `matches` (photo indices, best first) the dive and the tour go through them."""
    center = np.median(xyz, axis=0)
    radius = float(np.percentile(np.linalg.norm(xyz - center, axis=1), 95))
    far = radius * 2.3
    if matches:
        walk = match_walk(xyz, matches, hops + 1)
        hub = walk[0]
        log("Flight: orbit, dive to the best match, tour of %d matches, pull back" % len(walk))
    else:
        hub = densest(xyz)
        walk = neighbour_walk(hub, knn, hops)
        log("Flight: orbit, dive to a cluster of photo #%d, %d neighbour hops, pull back" % (hub, len(walk) - 1))
    if len(walk) < 2:
        walk = [hub, hub]
    # share of the time for each part
    T1, T2, T3 = 0.32 * seconds, 0.52 * seconds, 0.84 * seconds

    def orbit_pos(a, dist, elev):
        return center + dist * np.array([math.sin(a) * math.cos(elev), math.sin(elev), math.cos(a) * math.cos(elev)], np.float32)

    a_end = 2 * math.pi * 0.85
    dive_dist = 14.0

    def at(t):
        if t < T1:                                           # 1. slow orbit, rising a little
            u = t / T1
            return orbit_pos(a_end * u, far * lerp(1.0, 0.9, u), math.radians(lerp(8, 24, smooth(u)))), center
        if t < T2:                                           # 2. dive towards the densest cluster
            u = smooth((t - T1) / (T2 - T1))
            start = orbit_pos(a_end, far * 0.9, math.radians(24))
            p = xyz[hub]
            d = start - p
            d /= np.linalg.norm(d)
            return lerp(start, p + d * dive_dist, u), lerp(center, p, u)
        if t < T3:                                           # 3. hop along nearest neighbours
            u = (t - T2) / (T3 - T2) * (len(walk) - 1)
            k = min(int(u), len(walk) - 2)
            f = smooth(u - k)
            a, b = xyz[walk[k]], xyz[walk[k + 1]]
            target = lerp(a, b, f)
            # the camera trails behind, swinging gently from side to side
            side = np.array([math.cos(u * 0.9), 0.35, math.sin(u * 0.9)], np.float32)
            return target + side / np.linalg.norm(side) * dive_dist, target
        u = smooth((t - T3) / (seconds - T3))                 # 4. pull back out to the whole cloud
        last = xyz[walk[-1]]
        side = np.array([math.cos((len(walk) - 1) * 0.9), 0.35, math.sin((len(walk) - 1) * 0.9)], np.float32)
        start = last + side / np.linalg.norm(side) * dive_dist
        end = center + (start - center) / max(1e-6, np.linalg.norm(start - center)) * far * 1.05
        return lerp(start, end, u), lerp(last, center, u)

    return at, walk


def look_at(eye, target):
    f = target - eye
    f /= np.linalg.norm(f) + 1e-9
    up = np.array([0, 1, 0], np.float32)
    r = np.cross(f, up)
    r /= np.linalg.norm(r) + 1e-9
    u = np.cross(r, f)
    return np.stack([r, u, -f])                               # rows: camera right, up, back


# ---- drawing ----------------------------------------------------------------------------
def background(w, h):
    y = np.linspace(0, 1, h, dtype=np.float32)[:, None, None]
    top, bottom = np.array([14, 14, 18], np.float32), np.array([28, 26, 30], np.float32)
    return np.broadcast_to(top + (bottom - top) * y, (h, w, 3)).astype(np.uint8).copy()


def render(frame_bg, xyz, sprites, hd, eye, target, world_size, max_px, weight=None):
    import cv2
    h, w = frame_bg.shape[:2]
    img = frame_bg.copy()
    R = look_at(eye, target)
    cam = (xyz - eye) @ R.T                                   # camera space: x right, y up, z back
    z = -cam[:, 2]
    focal = (h / 2) / math.tan(math.radians(FOV) / 2)
    vis = z > 0.5
    px = np.where(vis, world_size * focal / np.maximum(z, 1e-3), 0)
    sx = w / 2 + cam[:, 0] * focal / np.maximum(z, 1e-3)
    sy = h / 2 - cam[:, 1] * focal / np.maximum(z, 1e-3)
    vis &= (px >= 1.5) & (sx > -px) & (sx < w + px) & (sy > -px) & (sy < h + px)
    if weight is not None:
        vis &= weight > 0
    idx = np.nonzero(vis)[0]
    idx = idx[np.argsort(-z[idx])]                            # far first, near last (painter's order)
    zmin, zmax = (np.percentile(z[idx], 2), np.percentile(z[idx], 98)) if len(idx) else (1, 2)
    for i in idx:
        s = int(min(max_px, px[i]))
        if s < 2:
            continue
        src = hd.get(int(i)) if s > sprites.shape[1] else None
        tile = cv2.resize(src if src is not None else sprites[i], (s, s),
                          interpolation=cv2.INTER_AREA if s < sprites.shape[1] else cv2.INTER_LINEAR)
        # depth cue: farther photos are darker
        fog = 0.32 + 0.68 * (1 - min(1.0, max(0.0, (z[i] - zmin) / max(1e-6, zmax - zmin))))
        if weight is not None:
            fog *= weight[i]
        x0, y0 = int(sx[i] - s / 2), int(sy[i] - s / 2)
        x1, y1 = x0 + s, y0 + s
        cx0, cy0, cx1, cy1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        part = tile[cy0 - y0:cy1 - y0, cx0 - x0:cx1 - x0]
        if fog < 0.995:
            part = (part.astype(np.float32) * fog).astype(np.uint8)
        img[cy0:cy1, cx0:cx1] = part
    return img


def caption(w, h, lines):
    """A centred title as an RGBA overlay (alpha-blended per frame)."""
    over = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(over)
    sizes = [int(h * 0.075), int(h * 0.032)]
    y = h * 0.40
    for text, sz in zip(lines, sizes):
        try:
            font = ImageFont.truetype("segoeuib.ttf" if sz == sizes[0] else "segoeui.ttf", sz)
        except OSError:
            font = ImageFont.load_default()
        d.text((w / 2, y), text, font=font, fill=(255, 255, 255, 235), anchor="mm")
        y += sz * 1.6
    return np.asarray(over)


def find_matches(args, names, log):
    """Indices (into the map) of the best matches, best first: by text (encoded on this PC
    with the same SigLIP 2 model as the GUI) or by similarity to one photo (on the frame)."""
    if args.query:
        sys.path.insert(0, HERE)
        import embed
        log("Encoding %r with %s..." % (args.query, embed.MODEL_ID))
        vec = embed.Encoder().text(args.query)
        body = json.dumps({"vector": [float(x) for x in vec], "model": embed.MODEL_ID,
                           "limit": min(500, args.matches)}).encode()
        req = urllib.request.Request(args.pi.rstrip("/") + "/api/search", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        if args.token:
            req.add_header("Authorization", "Bearer " + args.token)
        with urllib.request.urlopen(req, timeout=120) as r:
            found = [p["name"] for p in json.load(r)["photos"]]
    else:
        raw = fetch(args.pi, "/api/photos/%s/similar?limit=%d" % (urllib.parse.quote(args.like, safe=""),
                                                                min(500, args.matches)), args.token)
        found = [args.like] + [p["name"] for p in json.loads(raw)["photos"]]
    pos = {n: i for i, n in enumerate(names)}
    idx = [pos[n] for n in found if n in pos]
    log("Matches on the map: %d (best: %s)" % (len(idx), names[idx[0]] if idx else "-"))
    return idx


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pi", required=True, help="frame address, e.g. http://192.168.1.29")
    ap.add_argument("--token", default=os.environ.get("PHOTOFRAME_TOKEN", ""))
    ap.add_argument("--seconds", type=float, default=45)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--size", default="1920x1080", help="e.g. 1920x1080, 1080x1920 (phone), 3840x2160")
    ap.add_argument("--photo-size", type=float, default=2.2, help="photo size in map units (the web map uses 1.6)")
    ap.add_argument("--title", default=None, help="text shown at the start (default: photo count and years)")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(HERE)), "out", "photo-map.mp4"))
    ap.add_argument("--query", help='show photos matching this text, e.g. --query "plaża o zachodzie"')
    ap.add_argument("--like", help="show photos similar to this photo (its file name on the frame)")
    ap.add_argument("--matches", type=int, default=60, help="how many best matches count as matching (default 60)")
    ap.add_argument("--hops", type=int, default=7, help="photos visited up close in the tour (default 7)")
    ap.add_argument("--others", choices=["dim", "hide", "show"], default="dim",
                    help="the photos that don't match: dimmed (default), hidden, or shown normally")
    ap.add_argument("--crf", type=int, default=20, help="quality: 18 = near perfect and big, 26 = small, for sharing")
    ap.add_argument("--preview", action="store_true", help="only render a few still frames as JPEGs, for checking")
    args = ap.parse_args()
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    log = lambda *a: print(*a, flush=True)
    w, h = (int(v) for v in args.size.lower().split("x"))
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg and not args.preview:
        raise SystemExit("ffmpeg not found on PATH")

    names, xyz, knn, sprites = load_map(args.pi, args.token, log)
    matches, weight, sub_note = None, None, None
    if args.query or args.like:
        found = find_matches(args, names, log)
        if not found:
            raise SystemExit("Nothing on the map matches that.")
        matches = found
        if args.others != "show":
            weight = np.full(len(names), 0.0 if args.others == "hide" else 0.22, np.float32)
            weight[matches] = 1.0
        sub_note = "%d closest of %s photos" % (len(matches), format(len(names), ",").replace(",", " "))
    at, walk = camera_path(xyz, knn, args.seconds, log, matches, args.hops)
    # sharper pictures for the photos the camera visits up close
    hd = {}
    for i in walk:
        try:
            raw = fetch(args.pi, "/api/photos/%s/thumb" % urllib.parse.quote(names[i], safe=""), args.token)
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            s = min(im.size)
            im = im.crop(((im.width - s) // 2, (im.height - s) // 2, (im.width + s) // 2, (im.height + s) // 2))
            hd[i] = np.asarray(im)
        except Exception as e:
            log("  (no sharp picture for one photo: %s)" % e)
    years = sorted(int(n[:4]) for n in names if n[:4].isdigit())
    if args.query or args.like:
        title = args.title or ("“%s”" % args.query if args.query else "Like " + args.like)
        sub = sub_note
    else:
        title = args.title or "%s photos" % format(len(names), ",").replace(",", " ")
        sub = "%d – %d · arranged by what is in them" % (years[0], years[-1]) if years else "arranged by what is in them"
    over = caption(w, h, [title, sub])
    bg = background(w, h)
    max_px = h * 0.42
    frames = int(args.seconds * args.fps)

    if args.preview:
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        for k, t in enumerate(np.linspace(0, args.seconds * 0.999, 6)):
            eye, target = at(float(t))
            img = render(bg, xyz, sprites, hd, eye, target, args.photo_size, max_px, weight)
            p = os.path.splitext(args.out)[0] + "-preview-%d.jpg" % k
            Image.fromarray(img).save(p, quality=88)
            log("  preview", p)
        return

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (w, h),
           "-r", str(args.fps), "-i", "-", "-c:v", "libx264", "-preset", "medium", "-crf", str(args.crf),
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", args.out]
    enc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    t0 = time.time()
    for k in range(frames):
        t = k / args.fps
        eye, target = at(t)
        img = render(bg, xyz, sprites, hd, eye, target, args.photo_size, max_px, weight)
        # title: fades in over the first second, stays, fades out by 4 s
        a = smooth(t / 1.0) * (1 - smooth((t - 3.0) / 1.0))
        if a > 0.01:
            alpha = over[:, :, 3:4].astype(np.float32) / 255 * a
            img = (img * (1 - alpha) + over[:, :, :3] * alpha).astype(np.uint8)
        # fade in from black and out to black
        fade = min(1.0, t / 0.8, (args.seconds - t) / 1.2)
        if fade < 1:
            img = (img.astype(np.float32) * max(0.0, fade)).astype(np.uint8)
        enc.stdin.write(img.tobytes())
        if (k + 1) % (args.fps * 5) == 0:
            done = (k + 1) / frames
            log("  %3.0f%%  %d/%d frames  (%.1f s per frame, ~%.0f s left)" % (
                done * 100, k + 1, frames, (time.time() - t0) / (k + 1), (time.time() - t0) / done * (1 - done)))
    enc.stdin.close()
    enc.wait()
    log("Saved %s (%.1f MB) in %.0f s" % (args.out, os.path.getsize(args.out) / 1e6, time.time() - t0))


if __name__ == "__main__":
    main()
