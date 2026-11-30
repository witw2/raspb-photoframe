"""People: who is in which photo (faces found and grouped on a PC, named here).

The Pi does no face recognition. tools/embed (on a PC) finds the faces, groups them
and sends, per face: the photo's SHA-1 fingerprint, where the face is, and its group.
You name groups, merge them and remove wrong faces in the GUI; those changes live
here and the PC respects them on its next run.

Files in <data>/people/:
  people.json  {"people": {id: {"name", "ignored"}},
                "faces": {face_id: [sha1, x, y, w, h, person_id or null]},
                "rejected": {face_id: [person_id, ...]},   faces you removed from a person
                "processed": [sha1, ...]}                    photos already face-checked
  crops.bin    small JPEG of every face, back to back; crops.json = {face_id: [offset, length]}
"""
import logging
import os
import re
import struct
import threading

from .library import PhotoError, load_json, save_json

log = logging.getLogger(__name__)
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class People:
    def __init__(self, library, vectors, data_dir):
        self.lib = library
        self.vec = vectors
        self.dir = os.path.join(data_dir, "people")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "people.json")
        self.crop_path = os.path.join(self.dir, "crops.bin")
        self.crop_idx_path = os.path.join(self.dir, "crops.json")
        self.lock = threading.RLock()
        d = load_json(self.path, {})
        d = d if isinstance(d, dict) else {}
        self.people = d.get("people") if isinstance(d.get("people"), dict) else {}
        self.faces = d.get("faces") if isinstance(d.get("faces"), dict) else {}
        self.rejected = d.get("rejected") if isinstance(d.get("rejected"), dict) else {}
        self.processed = set(d.get("processed") or [])
        idx = load_json(self.crop_idx_path, {})
        self.crop_idx = idx if isinstance(idx, dict) else {}
        self._ver = 0
        self._cache_key = None
        self._cache = None

    # ---- saving --------------------------------------------------------
    def _save(self):
        self._ver += 1
        try:
            save_json(self.path, {"people": self.people, "faces": self.faces,
                                  "rejected": self.rejected, "processed": sorted(self.processed)})
        except OSError as e:
            log.error("Could not save %s: %s", self.path, e)

    # ---- derived data, rebuilt only when something changed ---------------
    def _derived(self):
        """Call with the lock held."""
        key = (self._ver, self.lib.version, self.vec._ver)
        if key == self._cache_key:
            return self._cache
        by_sha = {}                                  # sha1 -> [names]
        with self.vec.lock:
            hashes = dict(self.vec._hashes)
        for name in self.lib.names():
            h = hashes.get(name)
            if h:
                by_sha.setdefault(h[2], []).append(name)
        photos, nfaces, cover, in_photo = {}, {}, {}, {}
        for fid, f in self.faces.items():
            pid = f[5]
            if not pid or pid not in self.people:
                continue
            nfaces[pid] = nfaces.get(pid, 0) + 1
            area = f[3] * f[4]
            if fid in self.crop_idx and (pid not in cover or area > cover[pid][0]):
                cover[pid] = (area, fid)
            for name in by_sha.get(f[0], ()):
                photos.setdefault(pid, set()).add(name)
                in_photo.setdefault(name, set()).add(pid)
        hashed = sum(1 for n in self.lib.names() if n in hashes)
        todo = sum(1 for sha in by_sha if sha not in self.processed)
        self._cache_key = key
        self._cache = {"by_sha": by_sha, "photos": photos, "faces": nfaces,
                       "cover": {p: c[1] for p, c in cover.items()}, "in_photo": in_photo,
                       "todo": todo, "unhashed": len(self.lib.names()) - hashed}
        return self._cache

    # ---- reading -------------------------------------------------------
    def summary(self):
        with self.lock:
            d = self._derived()
            return {"people": len(self.people), "named": sum(1 for p in self.people.values() if p.get("name")),
                    "faces": len(self.faces), "todo": d["todo"]}

    def _person_json(self, pid, d):
        p = self.people[pid]
        cover = d["cover"].get(pid)
        return {"id": pid, "name": p.get("name"), "ignored": bool(p.get("ignored")),
                "photos": len(d["photos"].get(pid, ())), "faces": d["faces"].get(pid, 0),
                "cover": "/api/people/faces/%s" % cover if cover else None}

    def list(self, include_ignored=False):
        with self.lock:
            d = self._derived()
            out = [self._person_json(pid, d) for pid, p in self.people.items()
                   if include_ignored or not p.get("ignored")]
        out = [p for p in out if p["faces"]]
        out.sort(key=lambda p: (p["name"] is None, p["ignored"], -p["photos"], (p["name"] or "").lower()))
        return out

    def get(self, pid):
        with self.lock:
            if pid not in self.people:
                raise PhotoError(404, "No such person")
            return self._person_json(pid, self._derived())

    def photos_of(self, pid):
        """Names of the photos this person is in, in library order."""
        with self.lock:
            if pid not in self.people:
                raise PhotoError(404, "No such person")
            have = self._derived()["photos"].get(pid, set())
        return [n for n in self.lib.names() if n in have]

    def faces_of(self, pid):
        with self.lock:
            if pid not in self.people:
                raise PhotoError(404, "No such person")
            by_sha = self._derived()["by_sha"]
            out = []
            for fid, f in self.faces.items():
                if f[5] == pid:
                    names = by_sha.get(f[0])
                    out.append({"id": fid, "photo": names[0] if names else None,
                                "crop": "/api/people/faces/%s" % fid if fid in self.crop_idx else None,
                                "size": f[3] * f[4]})
        out.sort(key=lambda x: -x["size"])          # biggest (clearest) faces first
        for x in out:
            del x["size"]
        return out

    def in_photo(self, name):
        with self.lock:
            d = self._derived()
            pids = d["in_photo"].get(name, ())
            return sorted(({"id": pid, "name": self.people[pid].get("name")} for pid in pids
                           if not self.people[pid].get("ignored")),
                          key=lambda p: (p["name"] is None, p["name"] or ""))

    def crop(self, fid):
        with self.lock:
            loc = self.crop_idx.get(fid)
        if not loc:
            raise PhotoError(404, "No picture for this face")
        with open(self.crop_path, "rb") as f:
            f.seek(loc[0])
            return f.read(loc[1])

    # ---- your changes from the GUI ---------------------------------------
    def update(self, pid, body):
        with self.lock:
            p = self.people.get(pid)
            if p is None:
                raise PhotoError(404, "No such person")
            if "name" in body:
                name = body["name"]
                if name is not None and not isinstance(name, str):
                    raise PhotoError(400, "name must be text or null")
                p["name"] = (name or "").strip()[:80] or None
            if "ignored" in body:
                if not isinstance(body["ignored"], bool):
                    raise PhotoError(400, "ignored must be true or false")
                p["ignored"] = body["ignored"]
            self._save()
        return self.get(pid)

    def merge(self, pid, into):
        with self.lock:
            if pid not in self.people or into not in self.people or pid == into:
                raise PhotoError(400, "Pick two different people to merge")
            for f in self.faces.values():
                if f[5] == pid:
                    f[5] = into
            src = self.people.pop(pid)
            if not self.people[into].get("name") and src.get("name"):
                self.people[into]["name"] = src["name"]
            self._save()
        return self.get(into)

    def remove_face(self, fid):
        """'Not this person': the face leaves its group and won't be put back there."""
        with self.lock:
            f = self.faces.get(fid)
            if f is None:
                raise PhotoError(404, "No such face")
            if f[5]:
                rej = self.rejected.setdefault(fid, [])
                if f[5] not in rej:
                    rej.append(f[5])
            f[5] = None
            self._save()

    # ---- from the PC -----------------------------------------------------
    def todo(self, limit):
        with self.lock:
            by_sha = self._derived()["by_sha"]
            out = []
            for name in self.lib.names():
                sha = self.vec.sha1(name)
                if sha and sha not in self.processed and by_sha.get(sha, [None])[0] == name:
                    out.append({"name": name, "sha1": sha, "size": self.lib.get(name)["size"]})
                    if len(out) >= limit:
                        break
        return out

    def export(self):
        with self.lock:
            return {"faces": {fid: f[5] for fid, f in self.faces.items()},
                    "rejected": self.rejected, "crops": list(self.crop_idx),
                    "photos": list(self._derived()["by_sha"])}   # fingerprints of the frame's photos

    def import_(self, body):
        faces = body.get("faces") or []
        new_people = body.get("new_people") or []
        processed = body.get("processed") or []
        if not isinstance(faces, list) or not isinstance(new_people, list) or not isinstance(processed, list):
            raise PhotoError(400, 'Expected {"faces": [...], "new_people": [...], "processed": [...]}')
        with self.lock:
            for pid in new_people:
                if isinstance(pid, str) and ID_RE.match(pid) and pid not in self.people:
                    self.people[pid] = {"name": None, "ignored": False}
            added = 0
            for f in faces:
                try:
                    fid, sha, box, pid = f["id"], f["sha1"], f["box"], f.get("person")
                    if not ID_RE.match(fid) or len(box) != 4:
                        continue
                except (KeyError, TypeError):
                    continue
                old = self.faces.get(fid)
                if old and old[5] and old[5] in self.people:
                    continue                       # already decided (by you or an earlier run)
                if pid not in self.people or pid in self.rejected.get(fid, ()):
                    pid = None
                self.faces[fid] = [str(sha), *(float(v) for v in box), pid]
                added += 1
            self.processed.update(s for s in processed if isinstance(s, str))
            # drop unnamed groups that lost all their faces (not ones created just now)
            used = {f[5] for f in self.faces.values() if f[5]}
            fresh = set(new_people)
            for pid in [p for p, v in self.people.items() if p not in used and p not in fresh and not v.get("name")]:
                del self.people[pid]
            self._save()
        return added

    def put_crops(self, data):
        added = 0
        with self.lock:
            with open(self.crop_path, "ab") as out:
                off = 0
                while off < len(data):
                    n = data[off]
                    fid = data[off + 1:off + 1 + n].decode("ascii", "replace")
                    (size,) = struct.unpack_from("<I", data, off + 1 + n)
                    jpg = data[off + 5 + n:off + 5 + n + size]
                    if len(jpg) != size or not ID_RE.match(fid):
                        raise PhotoError(400, "Damaged face picture data")
                    pos = out.tell()
                    out.write(jpg)
                    self.crop_idx[fid] = [pos, size]
                    added += 1
                    off += 5 + n + size
                out.flush()
                os.fsync(out.fileno())   # pictures on the card before the index points at them
            save_json(self.crop_idx_path, self.crop_idx)
            self._ver += 1
        return added
