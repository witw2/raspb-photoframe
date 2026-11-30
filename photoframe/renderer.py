"""Background worker for thumbnails and screen-sized frames.

- Thumbnails are made once for every photo (small, needed by the web GUI).
- Screen-sized frames are prepared on demand: while one photo is on screen,
  the next one is prepared in the background.

Preparing a frame:
  * Fast path - photos that are already "ready-made" (exactly the screen size,
    or an exact 2x/4x/8x JPEG of it, e.g. 3840x2160 on a 1920x1080 screen, and
    upright) are decoded straight to screen size. JPEG can decode at 1/2, 1/4
    or 1/8 scale directly, so there is no resizing, framing or re-encoding, and
    nothing is written to the SD card.
  * Full path - anything else is rotated, scaled and framed. Those results are
    saved in a disk cache only when it can pay off: when the whole library fits
    in it (otherwise, e.g. thousands of photos in shuffle, a saved copy would
    be pushed out long before it is shown again).
  * The last MEM_SLOTS frames stay in RAM, so "previous" is instant.
"""
import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict, deque

from PIL import Image

from . import imaging
from .library import PhotoError

log = logging.getLogger(__name__)

FAST_SCALES = (1, 2, 4, 8)   # JPEG decoders can scale by 1/2, 1/4 and 1/8 while decoding


def _h(text, n):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:n]



def _usable(path):
    """A JPEG cache file that is complete: not missing, not empty and not cut off.
    (A power cut can leave empty or partly written files.)"""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() < 4:
                return False
            f.seek(-2, os.SEEK_END)
            return f.read(2) == bytes((0xFF, 0xD9))   # every complete JPEG ends with these bytes
    except OSError:
        return False

class Renderer:
    MEM_SLOTS = 6          # frames kept in RAM (~6 MB each at 1080p): current, next and ~4 back
    SETTLE_SECONDS = 2.0   # wait for a burst of uploads to finish before a background pass

    def __init__(self, library, settings, cache_dir, display_cache_max=300):
        self.lib = library
        self.settings = settings
        self.display_cache_max = display_cache_max
        self.disp_dir = os.path.join(cache_dir, "display")
        self.thumb_dir = os.path.join(cache_dir, "thumbs")
        os.makedirs(self.disp_dir, exist_ok=True)
        os.makedirs(self.thumb_dir, exist_ok=True)
        self.size = (1920, 1080)
        self._cv = threading.Condition()
        self._prefetch = deque()
        self._dirty_at = 0.0   # monotonic time of the last library change; 0 = clean
        self._mem = OrderedDict()
        self._mem_lock = threading.Lock()
        self._prep_lock = threading.Lock()
        self._thumb_lock = threading.Lock()
        self._thumb_ok = set()  # thumbnail files already checked as complete (checked once per start)
        self._bad = {}         # name -> mtime of photos that failed to decode
        # how frames were prepared: kind -> [count, total seconds, last seconds]
        self._prep_stats = {"fast": [0, 0.0, None], "full": [0, 0.0, None], "disk": [0, 0.0, None]}
        self._memory_hits = 0
        library.add_listener(self.invalidate)
        settings.add_listener(lambda keys: self.invalidate() if "fit" in keys else None)
        self.invalidate()

    # ---- public --------------------------------------------------------
    def start(self):
        threading.Thread(target=self._run, name="renderer", daemon=True).start()

    def invalidate(self):
        with self._cv:
            self._dirty_at = time.monotonic()
            self._cv.notify()

    def prefetch(self, name):
        with self._cv:
            if name and name not in self._prefetch:
                self._prefetch.append(name)
                self._cv.notify()

    def is_bad(self, name):
        return name in self._bad

    def thumb_path(self, name):
        info = self.lib.get(name)
        return os.path.join(self.thumb_dir, "%s-%s.jpg" % (
            _h(name, 12), _h("%s|%s" % (info["mtime"], info["size"]), 10)))

    def thumb(self, name):
        """Path of the thumbnail, rendering it now if needed."""
        path = self.thumb_path(name)
        if not _usable(path):
            with self._thumb_lock:
                if not _usable(path):
                    imaging.render_thumb(self.lib.path(name), path)
        return path

    def thumb_tag(self, name):
        """Short tag that changes whenever the thumbnail file is remade (for cache-busting URLs)."""
        try:
            return "%x" % int(os.path.getmtime(self.thumb_path(name)))
        except (OSError, PhotoError):
            return "0"

    def remake_thumb(self, name):
        """Throw away the thumbnail and render it again from the photo."""
        path = self.thumb_path(name)
        with self._thumb_lock:
            self._thumb_ok.discard(path)
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            imaging.render_thumb(self.lib.path(name), path)
        return path

    def display_path(self, name):
        info = self.lib.get(name)
        fit = self.settings.get()["fit"]
        # "q95" = render version: changing how frames are encoded must invalidate old cache files
        sig = "%s|%s|%dx%d|%s|q95" % (info["mtime"], info["size"], self.size[0], self.size[1], fit)
        return info, os.path.join(self.disp_dir, "%s-%s.jpg" % (_h(name, 12), _h(sig, 10))), fit

    def disk_cache_enabled(self):
        """Saving full-path frames only pays off when the whole library fits in the cache."""
        return len(self.lib.names()) <= self.display_cache_max

    def frame(self, name):
        """Raw RGB bytes of `name` at screen size (blocks if not prepared yet)."""
        info, path, fit = self.display_path(name)
        with self._mem_lock:
            data = self._mem.get(path)
            if data is not None:
                self._mem.move_to_end(path)
                self._memory_hits += 1
                return data
        with self._prep_lock:
            with self._mem_lock:
                data = self._mem.get(path)
            if data is None:
                t0 = time.perf_counter()
                try:
                    im, kind = self._prepare(name, path, fit)
                    data = im.tobytes()
                except Exception:
                    self._bad[name] = info["mtime"]
                    raise
                self._record(kind, time.perf_counter() - t0)
        with self._mem_lock:
            self._mem[path] = data
            self._mem.move_to_end(path)
            while len(self._mem) > self.MEM_SLOTS:
                self._mem.popitem(last=False)
        return data

    def prep_stats(self):
        with self._mem_lock:
            out = {}
            for kind, (count, total, last) in self._prep_stats.items():
                out[kind] = {"count": count,
                             "avg_ms": round(1000 * total / count) if count else None,
                             "last_ms": round(1000 * last) if last is not None else None}
            out["memory_hits"] = self._memory_hits
        out["memory_slots"] = self.MEM_SLOTS
        out["disk_cache_enabled"] = self.disk_cache_enabled()
        out["disk_cache_max"] = self.display_cache_max
        return out

    # ---- internals -----------------------------------------------------
    def _record(self, kind, seconds):
        with self._mem_lock:
            row = self._prep_stats[kind]
            row[0] += 1
            row[1] += seconds
            row[2] = seconds
        if kind != "fast":
            log.debug("prepared a frame via %s path in %.0f ms", kind, seconds * 1000)

    def _fast_scale(self, src):
        """Decode scale (1/2/4/8) if `src` is ready-made for the screen, else None.

        Only the file header is read, which is instant.
        """
        try:
            with Image.open(src) as im:
                w, h = im.size
                fmt = im.format
                try:
                    orientation = im.getexif().get(0x0112, 1)
                except Exception:
                    orientation = 1
        except Exception:
            return None
        if orientation not in (None, 0, 1):
            return None
        sw, sh = self.size
        for k in FAST_SCALES:
            if (w, h) == (sw * k, sh * k) and (k == 1 or fmt == "JPEG"):
                return k
        return None

    def _fast_decode(self, src, k):
        im = Image.open(src)
        if k > 1:
            im.draft("RGB", self.size)  # JPEG: decode directly at 1/k scale
        if im.size != self.size:
            im.close()
            return None
        im.load()  # Pillow closes the file itself after loading (opened by name)
        return imaging._to_rgb(im)

    def _prepare(self, name, path, fit):
        """(image, kind): kind is 'fast', 'disk' (saved full-path frame) or 'full'."""
        src = self.lib.path(name)
        k = self._fast_scale(src)
        if k:
            im = self._fast_decode(src, k)
            if im is not None:
                return im, "fast"
        if os.path.exists(path):
            try:
                with Image.open(path) as im:
                    im = im.convert("RGB")
                if im.size == self.size:
                    try:
                        os.utime(path)  # mark as recently used for the cache cap
                    except OSError:
                        pass
                    return im, "disk"
            except Exception as e:
                log.warning("Re-rendering broken cache file for %s: %s", name, e)
        save = self.disk_cache_enabled()
        im = imaging.render_display(src, path, self.size, fit, save=save)
        if save:
            self._trim_display_cache()
        return im, "full"

    def _run(self):
        try:  # be nice to the slideshow and web server on a single-core Pi
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (AttributeError, OSError):
            pass
        while True:
            job = None
            with self._cv:
                while True:
                    if self._prefetch:
                        job = self._prefetch.popleft()
                        break
                    if self._dirty_at:
                        wait = self._dirty_at + self.SETTLE_SECONDS - time.monotonic()
                        if wait <= 0:
                            self._dirty_at = 0.0
                            break
                        self._cv.wait(wait)
                    else:
                        self._cv.wait()
            try:
                if job is None:
                    self._background_pass()
                else:
                    self.frame(job)
            except PhotoError:
                pass
            except Exception:
                log.exception("render job failed")

    def _drain_prefetch(self):
        while True:
            with self._cv:
                if not self._prefetch:
                    return
                name = self._prefetch.popleft()
            try:
                self.frame(name)
            except PhotoError:
                pass
            except Exception as e:
                log.warning("Cannot show %s: %s", name, e)

    def _background_pass(self):
        # forget failures for photos that were replaced or deleted
        for name, mtime in list(self._bad.items()):
            try:
                if self.lib.get(name)["mtime"] != mtime:
                    del self._bad[name]
            except PhotoError:
                self._bad.pop(name, None)
        made = 0
        for name in self.lib.names():
            self._drain_prefetch()
            try:
                path = self.thumb_path(name)
                if path in self._thumb_ok:
                    continue
                if not _usable(path):   # missing, or emptied / cut off by a power cut
                    self.thumb(name)
                    made += 1
                self._thumb_ok.add(path)
            except PhotoError:
                pass
            except Exception as e:
                log.warning("Cannot make thumbnail for %s: %s", name, e)
        if made:
            log.info("Made %d thumbnails", made)
        self._cleanup()

    def _cleanup(self):
        """Drop cache files of removed/changed photos; cap or clear the display cache."""
        names = self.lib.names()
        cache_on = len(names) <= self.display_cache_max
        keep_thumbs, keep_disp = set(), set()
        for name in names:
            try:
                keep_thumbs.add(os.path.basename(self.thumb_path(name)))
                if cache_on:
                    keep_disp.add(os.path.basename(self.display_path(name)[1]))
            except PhotoError:
                continue
        removed = 0
        for d, keep in ((self.thumb_dir, keep_thumbs), (self.disp_dir, keep_disp)):
            for f in os.listdir(d):
                if f.endswith(".jpg") and f not in keep:
                    try:
                        os.remove(os.path.join(d, f))
                        removed += d == self.disp_dir
                    except OSError:
                        pass
        if removed and not cache_on:
            log.info("Display cache off (%d photos > %d): removed %d saved frames",
                     len(names), self.display_cache_max, removed)
        self._trim_display_cache()

    def _trim_display_cache(self):
        """Keep at most display_cache_max screen-sized files (least recently used go first)."""
        entries = []
        for e in os.scandir(self.disp_dir):
            if e.name.endswith(".jpg"):
                try:
                    entries.append((e.stat().st_mtime, e.path))
                except OSError:
                    pass
        if len(entries) > self.display_cache_max:
            entries.sort()
            for _, path in entries[:len(entries) - self.display_cache_max]:
                try:
                    os.remove(path)
                except OSError:
                    pass
