"""The photo library: files in the photo folder plus their order / enabled flags.

The folder itself is the source of truth. Files copied in by other means (scp,
Samba, USB) are picked up by scan(); metadata lives in <data>/library.json.
"""
import json
import logging
import os
import threading
import time
import unicodedata
import uuid

log = logging.getLogger(__name__)

ALLOWED_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")


class PhotoError(Exception):
    """An error that maps directly to an HTTP status code."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        log.warning("Ignoring unreadable %s: %s", path, e)
        return default


def sync_dir(path):
    """Make a rename in this folder survive a power cut."""
    try:
        fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
    except (OSError, AttributeError):
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def replace_durably(tmp, path):
    """Rename tmp over path so that a power cut leaves either the old or the new file.

    Without the fsync, the SD card may get the rename before the contents: after a
    power cut the file then exists but is empty. Call after writing and closing tmp.
    """
    with open(tmp, "rb+") as f:
        os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_dir(path)


def save_json(path, data):
    tmp = "%s.%s.tmp" % (path, uuid.uuid4().hex[:8])
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    replace_durably(tmp, path)


def clean_name(raw):
    """Turn a client-supplied file name into a safe, flat file name."""
    name = unicodedata.normalize("NFC", str(raw or ""))
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    name = name.strip().lstrip(".").rstrip(". ")
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    if ext not in ALLOWED_EXT:
        raise PhotoError(415, "Unsupported file type %r (allowed: %s)"
                         % (ext or name, ", ".join(ALLOWED_EXT)))
    stem = stem.strip() or "photo"
    return stem[:150] + ext


class Library:
    def __init__(self, photo_dir, data_dir):
        self.photo_dir = os.path.abspath(photo_dir)
        os.makedirs(self.photo_dir, exist_ok=True)
        os.makedirs(data_dir, exist_ok=True)
        self.meta_path = os.path.join(data_dir, "library.json")
        self.lock = threading.RLock()
        self.version = 0
        self._photos = {}      # name -> {enabled, added, mtime, size}
        self._listeners = []
        self._rename_listeners = []
        meta = load_json(self.meta_path, {})
        if not isinstance(meta, dict):
            meta = {}
        self._saved = meta.get("photos") if isinstance(meta.get("photos"), dict) else {}
        self._order = [n for n in meta.get("order", []) if isinstance(n, str)]
        self.scan()
        self._saved = {}

    # ---- helpers -------------------------------------------------------
    def add_listener(self, callback):
        self._listeners.append(callback)

    def add_rename_listener(self, callback):
        """callback(old_name, new_name), called after a rename through the API."""
        self._rename_listeners.append(callback)

    def _notify(self):
        for cb in self._listeners:
            try:
                cb()
            except Exception:
                log.exception("library listener failed")

    def _changed(self):
        """Call with the lock held; then call _notify() after releasing it."""
        self.version += 1
        data = {
            "photos": {n: {"enabled": p["enabled"], "added": p["added"]}
                       for n, p in self._photos.items()},
            "order": self._order,
        }
        try:
            save_json(self.meta_path, data)
        except OSError as e:
            log.error("Could not save %s: %s", self.meta_path, e)

    def path(self, name):
        return os.path.join(self.photo_dir, name)

    def _get(self, name):
        p = self._photos.get(name)
        if p is None:
            raise PhotoError(404, "No such photo: %s" % name)
        return p

    # ---- reading -------------------------------------------------------
    def get(self, name):
        with self.lock:
            return dict(self._get(name))

    def __contains__(self, name):
        with self.lock:
            return name in self._photos

    def names(self, enabled_only=False):
        with self.lock:
            return [n for n in self._order
                    if not enabled_only or self._photos[n]["enabled"]]

    def items(self):
        with self.lock:
            return [(n, dict(self._photos[n])) for n in self._order]

    # ---- folder sync ---------------------------------------------------
    def scan(self):
        found = {}
        try:
            entries = list(os.scandir(self.photo_dir))
        except FileNotFoundError:
            entries = []
        for e in entries:
            if e.name.startswith(".") or os.path.splitext(e.name)[1].lower() not in ALLOWED_EXT:
                continue
            try:
                if not e.is_file():
                    continue
                st = e.stat()
            except OSError:
                continue
            found[e.name] = (st.st_mtime, st.st_size)

        with self.lock:
            changed = False
            for name in list(self._photos):
                if name not in found:
                    del self._photos[name]
                    changed = True
            for name, (mtime, size) in found.items():
                p = self._photos.get(name)
                if p is None:
                    saved = self._saved.get(name) or {}
                    self._photos[name] = {
                        "enabled": bool(saved.get("enabled", True)),
                        "added": float(saved.get("added", mtime)),
                        "mtime": mtime,
                        "size": size,
                    }
                    changed = True
                elif p["mtime"] != mtime or p["size"] != size:
                    p["mtime"], p["size"] = mtime, size
                    changed = True
            order = [n for n in dict.fromkeys(self._order) if n in self._photos]
            known = set(order)
            order += sorted((n for n in self._photos if n not in known),
                            key=lambda n: (self._photos[n]["added"], n.lower()))
            if order != self._order:
                self._order = order
                changed = True
            if changed:
                self._changed()
        if changed:
            self._notify()
        return changed

    # ---- changes -------------------------------------------------------
    def set_enabled(self, names, enabled):
        with self.lock:
            for n in names:
                self._get(n)
            hits = [n for n in names if self._photos[n]["enabled"] != enabled]
            for n in hits:
                self._photos[n]["enabled"] = enabled
            if hits:
                self._changed()
        if hits:
            self._notify()
        return len(hits)

    def rename(self, old, new):
        new = clean_name(new)
        with self.lock:
            self._get(old)
            if new == old:
                return new
            if new in self._photos or os.path.exists(self.path(new)):
                raise PhotoError(409, "A photo named %s already exists" % new)
            os.rename(self.path(old), self.path(new))
            self._photos[new] = self._photos.pop(old)
            self._order = [new if n == old else n for n in self._order]
            self._changed()
        for cb in self._rename_listeners:
            try:
                cb(old, new)
            except Exception:
                log.exception("rename listener failed")
        self._notify()
        return new

    def delete(self, names):
        with self.lock:
            for n in names:
                self._get(n)
            for n in names:
                try:
                    os.remove(self.path(n))
                except FileNotFoundError:
                    pass
                self._photos.pop(n, None)
            gone = set(names)
            self._order = [n for n in self._order if n not in gone]
            self._changed()
        self._notify()
        return len(names)

    def reorder(self, names):
        """Put `names` first, in the given order; the rest keep their relative order."""
        with self.lock:
            for n in names:
                self._get(n)
            first = list(dict.fromkeys(names))
            picked = set(first)
            order = first + [n for n in self._order if n not in picked]
            if order != self._order:
                self._order = order
                self._changed()
                changed = True
            else:
                changed = False
        if changed:
            self._notify()

    def _unique(self, name):
        stem, ext = os.path.splitext(name)
        candidate, i = name, 1
        while candidate in self._photos or os.path.exists(self.path(candidate)):
            candidate = "%s-%d%s" % (stem, i, ext)
            i += 1
        return candidate

    def save_upload(self, stream, length, name, overwrite=False, verify=None):
        """Stream `length` bytes into the photo folder. Returns the stored name."""
        name = clean_name(name)
        tmp = os.path.join(self.photo_dir, ".upload-%s.tmp" % uuid.uuid4().hex)
        try:
            remaining = length
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = stream.read(min(256 * 1024, remaining))
                    if not chunk:
                        raise PhotoError(400, "Upload of %s was cut short" % name)
                    f.write(chunk)
                    remaining -= len(chunk)
                f.flush()
                os.fsync(f.fileno())   # the photo must be on the card before it is renamed in
            if verify:
                try:
                    verify(tmp)
                except Exception:
                    raise PhotoError(400, "%s is not a readable image" % name)
            with self.lock:
                final = name if overwrite else self._unique(name)
                os.replace(tmp, self.path(final))
                sync_dir(self.path(final))
                st = os.stat(self.path(final))
                p = self._photos.get(final)
                if p is None:
                    self._photos[final] = {"enabled": True, "added": time.time(),
                                           "mtime": st.st_mtime, "size": st.st_size}
                    self._order.append(final)
                else:
                    p["mtime"], p["size"] = st.st_mtime, st.st_size
                self._changed()
            self._notify()
            return final
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
