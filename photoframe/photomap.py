"""The photo map: every photo placed so that similar photos are close together.

The layout (2D and 3D coordinates, plus each photo's nearest neighbours) is computed on
the PC from the image vectors (tools/embed/mapper.py) and uploaded here. The Pi only:

* stores it (<data>/map/layout.json, by SHA-1 fingerprint, so renames keep their place);
* builds thumbnail "atlases": tiny 64x64 versions of every photo packed 256 to a
  1024x1024 JPEG page (<data>/map/atlas-N.jpg), made from the existing thumbnails in a
  background thread at the lowest priority. The browser downloads the pages once and
  draws all 10,000+ photos from them with WebGL;
* answers GET /api/map with everything the browser needs, as one cached response.
"""
import json
import logging
import os
import threading
import time

from .library import PhotoError, load_json, replace_durably, save_json

log = logging.getLogger(__name__)

CELL = 64                     # sprite size in the atlas, px
GRID = 16                     # sprites per row/column of a page
PAGE = CELL * GRID            # 1024 px
PER_PAGE = GRID * GRID        # 256 sprites per page


class PhotoMap:
    def __init__(self, library, vectors, renderer, data_dir):
        self.lib = library
        self.vec = vectors
        self.renderer = renderer
        self.dir = os.path.join(data_dir, "map")
        os.makedirs(self.dir, exist_ok=True)
        self.layout_path = os.path.join(self.dir, "layout.json")
        self.slots_path = os.path.join(self.dir, "atlas.json")
        self.lock = threading.Lock()
        lay = load_json(self.layout_path, {})
        self.layout = lay if isinstance(lay, dict) and "order" in lay else None
        slots = load_json(self.slots_path, {})
        self.slots = slots.get("slots", {}) if isinstance(slots, dict) else {}   # sha1 -> slot number
        self.page_ver = slots.get("pages", {}) if isinstance(slots, dict) else {}  # page -> version
        self.building = False
        self._ver = 0
        self._cache_key = None
        self._cache = None
        self._wake = threading.Event()
        library.add_listener(self._wake.set)

    # ---- layout from the PC -------------------------------------------
    def put_layout(self, body):
        """{"model", "order": [sha1...], "xy": [x,y,...], "xyz": [x,y,z,...], "k": 6, "knn": [i,...]}"""
        try:
            order = [str(s) for s in body["order"]]
            xy = [round(float(v), 4) for v in body["xy"]]
            xyz = [round(float(v), 4) for v in body["xyz"]]
            k = int(body.get("k") or 0)
            knn = [int(v) for v in body.get("knn") or []]
        except (KeyError, TypeError, ValueError):
            raise PhotoError(400, 'Expected {"order", "xy", "xyz", "k", "knn"}')
        n = len(order)
        if len(xy) != 2 * n or len(xyz) != 3 * n or (k and len(knn) != k * n):
            raise PhotoError(400, "order, xy, xyz and knn lengths don't match")
        lay = {"built": time.time(), "model": body.get("model"), "order": order, "xy": xy, "xyz": xyz, "k": k, "knn": knn}
        with self.lock:
            self.layout = lay
            self._ver += 1
        save_json(self.layout_path, lay)
        self._wake.set()          # new photos may need sprites
        return n

    def missing(self):
        """Photos with a vector that aren't on the map yet (cheap; cached)."""
        key = (self.lib.version, self._ver, self.vec._ver)
        with self.lock:
            if getattr(self, "_miss_key", None) == key:
                return self._miss
            have = set(self.layout["order"]) if self.layout else set()
        with self.vec.lock:
            rows = self.vec._rows
            hashes = dict(self.vec._hashes)
            n = 0
            for name in self.lib.names():
                h = hashes.get(name)
                if h and h[2] not in have and bytes.fromhex(h[2]) in rows:
                    n += 1
        with self.lock:
            self._miss_key, self._miss = key, n
        return n

    def progress(self):
        """Small and cheap: how far the atlas is, for the GUI to poll while it's being made."""
        with self.vec.lock:
            hashes = dict(self.vec._hashes)
        with self.lock:
            slots = self.slots
            names = self.lib.names()
            made = sum(1 for n in names if n in hashes and hashes[n][2] in slots)
            return {"made": made, "photos": len(names), "pages": len(self.page_ver),
                    "building": self.building, "has_layout": bool(self.layout)}

    def layout_order(self):
        with self.lock:
            return list(self.layout["order"]) if self.layout else []

    # ---- what the browser gets ------------------------------------------
    def response(self):
        """The whole map as JSON bytes, cached until the library, layout or atlas changes."""
        key = (self.lib.version, self._ver, self.vec._ver)
        with self.lock:
            if key == self._cache_key:
                return self._cache
            lay = self.layout
            slots = dict(self.slots)
            pages = dict(self.page_ver)
        with self.vec.lock:
            sha_of = {n: h[2] for n, h in self.vec._hashes.items()}
        names, xy, xyz, slot, knn = [], [], [], [], []
        if lay:
            pos = {s: i for i, s in enumerate(lay["order"])}
            k = lay["k"]
            rows = []                                   # layout row of each photo in the answer
            for name in self.lib.names():
                i = pos.get(sha_of.get(name))
                if i is None:
                    continue
                rows.append(i)
                names.append(name)
                xy += lay["xy"][2 * i:2 * i + 2]
                xyz += lay["xyz"][3 * i:3 * i + 3]
                slot.append(slots.get(lay["order"][i], -1))
            out_index = {r: j for j, r in enumerate(rows)}   # layout row -> index in this answer
            for i in rows:
                for nb in lay["knn"][k * i:k * i + k]:
                    knn.append(out_index.get(nb, -1))
        else:
            k = 0
        data = {
            "ready": bool(names),
            "built": lay["built"] if lay else None,
            "count": len(names),
            "missing": len(self.lib.names()) - len(names),
            "names": names, "xy": xy, "xyz": xyz, "slot": slot, "k": k, "knn": knn,
            "atlas": {"cell": CELL, "grid": GRID, "page": PAGE,
                      "pages": ["/api/map/atlas/%d.jpg?v=%s" % (int(p), v) for p, v in sorted(pages.items(), key=lambda kv: int(kv[0]))],
                      "building": self.building},
        }
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        with self.lock:
            self._cache_key, self._cache = key, body
        return body

    def atlas_path(self, page):
        if str(page) not in self.page_ver:
            raise PhotoError(404, "No such atlas page")
        return os.path.join(self.dir, "atlas-%d.jpg" % int(page))

    # ---- building the atlas -----------------------------------------------
    def start(self):
        threading.Thread(target=self._loop, name="map-atlas", daemon=True).start()

    def _loop(self):
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
        except (AttributeError, OSError):
            pass
        time.sleep(30)    # after startup work
        while True:
            try:
                self._build()
            except Exception:
                log.exception("map atlas pass failed")
            self._wake.wait(600)
            self._wake.clear()
            time.sleep(15)   # let new uploads get their thumbnail and fingerprint first

    def _build(self):
        from PIL import Image
        if not self.layout:
            return                                     # nothing to show yet: no work
        todo = []
        for name in self.lib.names():
            sha = self.vec.sha1(name)
            if sha and sha not in self.slots:
                todo.append((name, sha))
        if not todo:
            return
        self.building = True
        open_pages = {}                                # page -> PIL image being filled
        done = 0
        try:
            nxt = max(self.slots.values(), default=-1) + 1
            for name, sha in todo:
                try:
                    thumb = self.renderer.thumb(name)  # makes it if missing
                    with Image.open(thumb) as im:
                        im.draft("RGB", (CELL + 16, CELL + 16))   # JPEG decodes at a fraction of the size
                        im = im.convert("RGB")
                    w, h = im.size
                    s = min(w, h)
                    im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s)).resize((CELL, CELL), Image.LANCZOS)
                except (OSError, PhotoError):
                    continue
                slot = nxt
                nxt += 1
                page, cell = divmod(slot, PER_PAGE)
                img = open_pages.get(page)
                if img is None:
                    path = os.path.join(self.dir, "atlas-%d.jpg" % page)
                    try:
                        with Image.open(path) as old:
                            img = old.convert("RGB")
                    except OSError:
                        img = Image.new("RGB", (PAGE, PAGE), (0, 0, 0))
                    open_pages[page] = img
                img.paste(im, ((cell % GRID) * CELL, (cell // GRID) * CELL))
                with self.lock:
                    self.slots[sha] = slot
                done += 1
                if cell == PER_PAGE - 1:               # page full: write it out
                    self._save_page(page, open_pages.pop(page))
                time.sleep(0.002)
            for page, img in open_pages.items():
                self._save_page(page, img)
        finally:
            self.building = False
            self._save_slots()
        log.info("Map: made %d small pictures", done)

    def _save_page(self, page, img):
        path = os.path.join(self.dir, "atlas-%d.jpg" % page)
        tmp = path + ".tmp"
        img.save(tmp, "JPEG", quality=80)
        replace_durably(tmp, path)
        with self.lock:
            self.page_ver[str(page)] = "%x" % int(time.time() * 1000)
            self._ver += 1
        self._save_slots()

    def _save_slots(self):
        with self.lock:
            data = {"cell": CELL, "slots": dict(self.slots), "pages": dict(self.page_ver)}
        try:
            save_json(self.slots_path, data)
        except OSError as e:
            log.error("Could not save %s: %s", self.slots_path, e)
