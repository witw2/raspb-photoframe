"""Dates, cameras and time of day, for filtering the library and search results.

* Date: from the file name (YYYYMMDD at the start, e.g. 20120708.0.0052min.jpg). A month
  or day of 00 means "unknown", so 20230000... is "some time in 2023". Nothing is read
  from the files for this.
* Camera and hour taken: from the photo's EXIF. Only the start of each file is read (EXIF
  sits in the first few KB), once per photo, in a background thread at the lowest
  priority. Stored per SHA-1 fingerprint in <data>/meta/exif.json as
  {sha1: [camera or null, hour or null]}, so renames keep it.
"""
import io
import logging
import os
import re
import threading
import time

from .library import PhotoError, load_json, save_json

log = logging.getLogger(__name__)

NAME_DATE = re.compile(r"^(\d{4})(\d{2})(\d{2})")
HEAD_BYTES = 128 * 1024        # EXIF lives at the start of a JPEG
DAYTIMES = {                   # hour ranges, start inclusive, end exclusive
    "morning": (5, 12), "afternoon": (12, 17), "evening": (17, 22), "night": (22, 5),
}


def name_date(name):
    """(year, month, day) from the name; month/day 0 = unknown. None if there's no date."""
    m = NAME_DATE.match(name)
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    if not 1800 <= y <= 2200 or mo > 12 or d > 31:
        return None
    return (y, mo, 0 if mo == 0 else d)


def daytime(hour):
    for k, (a, b) in DAYTIMES.items():
        if (a <= hour < b) if a < b else (hour >= a or hour < b):
            return k
    return None


def parse_date_param(text, end):
    """'2005', '2005-07' or '2005-07-08' -> sortable int YYYYMMDD (start or end of the period)."""
    m = re.fullmatch(r"(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?", (text or "").strip())
    if not m:
        raise PhotoError(400, "Dates look like 2005, 2005-07 or 2005-07-08")
    y = int(m[1])
    mo = int(m[2]) if m[2] else (12 if end else 1)
    d = int(m[3]) if m[3] else (31 if end else 1)
    return y * 10000 + mo * 100 + d


def read_exif(path):
    """(camera, hour) from the start of the file; (None, None) when there's nothing."""
    from PIL import Image
    with open(path, "rb") as f:
        head = f.read(HEAD_BYTES)
    try:
        with Image.open(io.BytesIO(head)) as im:
            ex = im.getexif()
    except Exception:
        return None, None
    if not ex:
        return None, None
    make = str(ex.get(0x010F) or "").strip(" \x00")
    model = str(ex.get(0x0110) or "").strip(" \x00")
    camera = model
    if make and model and not model.lower().startswith(make.split()[0].lower()):
        camera = make.split()[0].title() + " " + model   # "SM-A525F" -> "Samsung SM-A525F"
    camera = re.sub(r"\s+", " ", camera)[:60] or None
    hour = None
    try:
        when = ex.get_ifd(0x8769).get(0x9003) or ex.get(0x0132)   # DateTimeOriginal, else DateTime
        if when and len(str(when)) >= 13:
            h = int(str(when)[11:13])
            hour = h if 0 <= h < 24 else None
    except Exception:
        pass
    return camera, hour


class Meta:
    SAVE_EVERY = 500

    def __init__(self, library, vectors, data_dir):
        self.lib = library
        self.vec = vectors                      # for the photos' SHA-1 fingerprints
        self.dir = os.path.join(data_dir, "meta")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "exif.json")
        raw = load_json(self.path, {})
        self.exif = raw if isinstance(raw, dict) else {}   # sha1 -> [camera, hour]
        self.lock = threading.Lock()
        self.reading = False
        self._wake = threading.Event()
        self._ver = 0
        self._cache_key = None
        self._cache = None
        library.add_listener(self._wake.set)

    # ---- per-photo facts, cached until the library or EXIF data changes ----
    def _table(self):
        key = (self.lib.version, self._ver, self.vec._ver)
        with self.lock:
            if key == self._cache_key:
                return self._cache
        with self.vec.lock:
            hashes = dict(self.vec._hashes)
        rows = {}
        for name in self.lib.names():
            h = hashes.get(name)
            cam, hour = self.exif.get(h[2], (None, None)) if h else (None, None)
            rows[name] = (name_date(name), cam, hour, bool(h and h[2] in self.exif))
        with self.lock:
            self._cache_key, self._cache = key, rows
        return rows

    def info(self, name):
        d, cam, hour, _ = self._table().get(name, (None, None, None, False))
        return {"date": None if not d else {"year": d[0], "month": d[1] or None, "day": d[2] or None},
                "camera": cam, "hour": hour, "daytime": daytime(hour) if hour is not None else None}

    def overview(self):
        rows = self._table()
        years, cams, times, undated = {}, {}, {}, 0
        for d, cam, hour, _ in rows.values():
            if d:
                years[d[0]] = years.get(d[0], 0) + 1
            else:
                undated += 1
            if cam:
                cams[cam] = cams.get(cam, 0) + 1
            if hour is not None:
                t = daytime(hour)
                times[t] = times.get(t, 0) + 1
        have = sum(1 for r in rows.values() if r[3])
        return {"years": [{"year": y, "photos": c} for y, c in sorted(years.items())],
                "undated": undated,
                "cameras": [{"name": k, "photos": v} for k, v in sorted(cams.items(), key=lambda kv: -kv[1])],
                "daytimes": [{"name": k, "photos": times.get(k, 0)} for k in DAYTIMES],
                "exif": {"read": have, "photos": len(rows), "reading": self.reading}}

    # ---- filtering ------------------------------------------------------
    def filter(self, names, q):
        """Keep the names matching the query: from, to (2005 / 2005-07 / 2005-07-08),
        onthisday (MM-DD or 1 = today), month (1-12, any year), camera, daytime. Unknown month/day count as the
        whole year or month for ranges; "on this day" needs a full date."""
        frm = parse_date_param(q["from"], False) if q.get("from") else None
        to = parse_date_param(q["to"], True) if q.get("to") else None
        otd = q.get("onthisday")
        if otd:
            if otd in ("1", "true", "today"):
                t = time.localtime()
                otd = (t.tm_mon, t.tm_mday)
            else:
                m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", otd)
                if not m:
                    raise PhotoError(400, "onthisday looks like 07-08, or 1 for today")
                otd = (int(m[1]), int(m[2]))
        month = None
        if q.get("month"):
            try:
                month = int(q["month"])
            except ValueError:
                month = 0
            if not 1 <= month <= 12:
                raise PhotoError(400, "month must be 1-12")
        camera = q.get("camera") or None
        dt = q.get("daytime") or None
        if dt and dt not in DAYTIMES:
            raise PhotoError(400, "daytime must be one of " + ", ".join(DAYTIMES))
        if not (frm or to or otd or month or camera or dt):
            return names
        rows = self._table()
        out = []
        for n in names:
            d, cam, hour, _ = rows.get(n, (None, None, None, False))
            if frm or to or otd or month:
                if not d:
                    continue
                if month and d[1] != month:
                    continue
                lo = d[0] * 10000 + (d[1] or 1) * 100 + (d[2] or 1)
                hi = d[0] * 10000 + (d[1] or 12) * 100 + (d[2] or 31)
                if (frm and hi < frm) or (to and lo > to):
                    continue
                if otd and (d[1], d[2]) != otd:
                    continue
            if camera and cam != camera:
                continue
            if dt and (hour is None or daytime(hour) != dt):
                continue
            out.append(n)
        return out

    # ---- background EXIF reading ----------------------------------------
    def start(self):
        threading.Thread(target=self._loop, name="exif", daemon=True).start()

    def _loop(self):
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
        except (AttributeError, OSError):
            pass
        time.sleep(20)   # let startup and fingerprinting go first
        while True:
            try:
                self._pass()
            except Exception:
                log.exception("EXIF pass failed")
            self._wake.wait(600)
            self._wake.clear()
            time.sleep(10)   # new uploads get their fingerprint first

    def _pass(self):
        todo = []
        for name in self.lib.names():
            sha = self.vec.sha1(name)
            if sha and sha not in self.exif:
                todo.append((name, sha))
        if not todo:
            return
        self.reading = True
        done = 0
        try:
            for name, sha in todo:
                try:
                    cam, hour = read_exif(self.lib.path(name))
                except OSError:
                    continue
                with self.lock:
                    self.exif[sha] = [cam, hour]
                    self._ver += 1
                done += 1
                if done % self.SAVE_EVERY == 0:
                    self._save()
                    log.info("Read camera info of %d of %d photos", done, len(todo))
                time.sleep(0.005)
        finally:
            self.reading = False
            self._save()
        log.info("Read camera info of %d photos", done)

    def _save(self):
        with self.lock:
            data = dict(self.exif)
        try:
            save_json(self.path, data)
        except OSError as e:
            log.error("Could not save %s: %s", self.path, e)
