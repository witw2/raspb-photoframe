"""Image vectors (embeddings) for "similar photos" and text search.

The Pi never runs a neural network. Vectors are made on a PC (tools/embed) and
uploaded; the browser turns search text into a vector with the same model. The Pi
only stores the vectors and compares them, which is one matrix product.

Photos are matched to vectors by a SHA-1 fingerprint of the file, so a renamed or
re-uploaded photo keeps its vector and the PC can find the photo in its own archive
under any name. Fingerprints are computed here in a background thread (once per
file, at low priority) and kept in <data>/vectors/hashes.json.

Vector file <data>/vectors/vectors.bin:
    one JSON header line: {"format": 1, "model": "...", "dim": 768}
    then records of  sha1 (20 bytes) | scale (float32 LE) | dim x int8
    vector = int8 values * scale (vectors are L2-normalized before quantizing)

numpy is only imported when there is something to search, so the frame pays
nothing until the feature is used; without numpy, search is simply unavailable.
"""
import hashlib
import json
import logging
import os
import random
import struct
import threading
import time

from .library import PhotoError, load_json, replace_durably, save_json

log = logging.getLogger(__name__)

ID_BYTES = 20
CHUNK_ROWS = 2048          # rows converted to float at once while searching
MAX_DIM = 4096
HELPER_ONLINE_S = 75       # the PC helper counts as running if it checked in this recently
VARIED_RECENT_WEIGHT = 0.04  # varied shuffle: each step further back counts 4% less


def record_size(dim):
    return ID_BYTES + 4 + dim


def _numpy():
    try:
        import numpy
        return numpy
    except ImportError:
        return None


class Vectors:
    SAVE_HASHES_EVERY = 500

    def __init__(self, library, data_dir):
        self.lib = library
        self.dir = os.path.join(data_dir, "vectors")
        os.makedirs(self.dir, exist_ok=True)
        self.hash_path = os.path.join(self.dir, "hashes.json")
        self.vec_path = os.path.join(self.dir, "vectors.bin")
        self.lock = threading.RLock()
        self._wake = threading.Event()
        self.hashing = False

        raw = load_json(self.hash_path, {})
        # name -> [size, mtime, sha1hex]
        self._hashes = {n: v for n, v in raw.items()
                        if isinstance(v, list) and len(v) == 3} if isinstance(raw, dict) else {}

        self.model, self.dim = None, 0
        self._body = bytearray()       # all records, back to back
        self._rows = {}                # sha1 bytes -> row index
        self._matrix = None            # numpy view, rebuilt when the store changes
        self._ver = 0                  # bumped whenever vectors or fingerprints change
        self._name_rows_key = None
        self._name_rows_val = {}
        # the PC helper (tools/embed/embed.py --helper) checks in here
        self.helper = {"ip": None, "seen": 0.0, "state": "offline", "done": 0, "total": 0, "message": ""}
        self._run_request = threading.Event()
        self._load()

        library.add_listener(self._wake.set)
        library.add_rename_listener(self._on_rename)

    # ---- vector file ---------------------------------------------------
    def _load(self):
        try:
            with open(self.vec_path, "rb") as f:
                header = json.loads(f.readline().decode("utf-8"))
                body = f.read()
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("Ignoring unreadable %s: %s", self.vec_path, e)
            return
        dim = int(header.get("dim", 0))
        if not 0 < dim <= MAX_DIM or len(body) % record_size(dim):
            log.warning("Ignoring %s: damaged (dim %s, %d bytes)", self.vec_path, dim, len(body))
            return
        self.model, self.dim = str(header.get("model") or ""), dim
        self._body = bytearray(body)
        self._reindex()
        log.info("Loaded %d image vectors (%s)", len(self._rows), self.model)

    def _reindex(self):
        rs = record_size(self.dim) if self.dim else 1
        self._rows = {bytes(self._body[i * rs:i * rs + ID_BYTES]): i
                      for i in range(len(self._body) // rs)}
        self._matrix = None
        self._ver += 1

    def _save(self):
        tmp = self.vec_path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(json.dumps({"format": 1, "model": self.model, "dim": self.dim}).encode() + b"\n")
            f.write(self._body)
        replace_durably(tmp, self.vec_path)

    def put(self, model, dim, data, replace=False):
        """Add or replace records. Returns (added, replaced)."""
        model = (model or "").strip()
        if not model:
            raise PhotoError(400, "model is required")
        if not 0 < dim <= MAX_DIM:
            raise PhotoError(400, "dim must be between 1 and %d" % MAX_DIM)
        rs = record_size(dim)
        if len(data) % rs:
            raise PhotoError(400, "Body length %d is not a multiple of the record size %d "
                                  "(20-byte SHA-1 + float32 scale + %d int8)" % (len(data), rs, dim))
        with self.lock:
            if self._rows and (model != self.model or dim != self.dim) and not replace:
                raise PhotoError(409, "Stored vectors are from %s (dim %d). Add ?replace=1 to drop "
                                      "them and start over with %s." % (self.model, self.dim, model))
            if replace or model != self.model or dim != self.dim:
                self.model, self.dim = model, dim
                self._body = bytearray()
                self._rows = {}
            added = replaced = 0
            for off in range(0, len(data), rs):
                rec = data[off:off + rs]
                key = bytes(rec[:ID_BYTES])
                row = self._rows.get(key)
                if row is None:
                    self._rows[key] = len(self._body) // rs
                    self._body += rec
                    added += 1
                else:
                    self._body[row * rs:(row + 1) * rs] = rec
                    replaced += 1
            self._prune_locked()
            self._matrix = None
            self._ver += 1
            self._save()
        return added, replaced

    def clear(self):
        with self.lock:
            self.model, self.dim = None, 0
            self._body = bytearray()
            self._rows = {}
            self._matrix = None
            self._ver += 1
            try:
                os.remove(self.vec_path)
            except FileNotFoundError:
                pass

    def _prune_locked(self):
        """Drop vectors of photos that are gone (only once every photo has a fingerprint)."""
        names = self.lib.names()
        if not names or any(n not in self._hashes for n in names):
            return
        keep = {bytes.fromhex(self._hashes[n][2]) for n in names}
        if all(k in keep for k in self._rows):
            return
        rs = record_size(self.dim)
        body = bytearray()
        for key, row in sorted(self._rows.items(), key=lambda kv: kv[1]):
            if key in keep:
                body += self._body[row * rs:(row + 1) * rs]
        self._body = body
        self._reindex()

    # ---- fingerprints --------------------------------------------------
    def sha1(self, name):
        with self.lock:
            h = self._hashes.get(name)
        if not h:
            return None
        try:
            info = self.lib.get(name)
        except PhotoError:
            return None
        return h[2] if (h[0], h[1]) == (info["size"], info["mtime"]) else None

    def _on_rename(self, old, new):
        with self.lock:
            if old in self._hashes:
                self._hashes[new] = self._hashes.pop(old)
        self._save_hashes()

    def _save_hashes(self):
        with self.lock:
            self._ver += 1
            data = dict(self._hashes)
        try:
            save_json(self.hash_path, data)
        except OSError as e:
            log.error("Could not save %s: %s", self.hash_path, e)

    def start(self):
        threading.Thread(target=self._hash_loop, name="fingerprints", daemon=True).start()

    def _hash_loop(self):
        try:  # lowest priority: never slow down the slideshow or the web server
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
        except (AttributeError, OSError):
            pass
        while True:
            try:
                self._hash_pass()
            except Exception:
                log.exception("fingerprint pass failed")
            self._wake.wait(600)
            self._wake.clear()
            time.sleep(2)  # let a burst of uploads settle

    def _hash_pass(self):
        items = self.lib.items()
        current = {n for n, _ in items}
        with self.lock:
            gone = [n for n in self._hashes if n not in current]
            for n in gone:
                del self._hashes[n]
            todo = [(n, i) for n, i in items
                    if (self._hashes.get(n) or [None, None])[:2] != [i["size"], i["mtime"]]]
        if not todo and not gone:
            return
        self.hashing = bool(todo)
        done = 0
        try:
            for name, info in todo:
                h = hashlib.sha1()
                try:
                    with open(self.lib.path(name), "rb") as f:
                        for block in iter(lambda: f.read(256 * 1024), b""):
                            h.update(block)
                except OSError:
                    continue
                with self.lock:
                    self._hashes[name] = [info["size"], info["mtime"], h.hexdigest()]
                done += 1
                if done % self.SAVE_HASHES_EVERY == 0:
                    self._save_hashes()
                    log.info("Fingerprinted %d of %d photos", done, len(todo))
                time.sleep(0.01)
        finally:
            self.hashing = False
        self._save_hashes()
        if done:
            log.info("Fingerprinted %d photos", done)

    # ---- queries -------------------------------------------------------
    def _name_rows(self):
        """{name: row} for current photos that have a vector. Cached until something changes.
        Call with the lock held."""
        key = (self.lib.version, self._ver)
        if key != self._name_rows_key:
            rows, hashes = self._rows, self._hashes
            out = {}
            for n in self.lib.names():
                h = hashes.get(n)
                if h:
                    r = rows.get(bytes.fromhex(h[2]))
                    if r is not None:
                        out[n] = r
            self._name_rows_key, self._name_rows_val = key, out
        return self._name_rows_val

    def summary(self, client_ip=None):
        """Small, cheap summary for /api/status (polled every few seconds by the GUI)."""
        with self.lock:
            searchable = len(self._name_rows()) if self._rows else 0
        photos = len(self.lib.names())
        h = self.helper
        online = time.time() - h["seen"] < HELPER_ONLINE_S
        return {
            "photos": photos,
            "searchable": searchable,
            "unsearchable": photos - searchable if self._rows else photos,
            "has_vectors": bool(self._rows),
            "fingerprinting": self.hashing,
            "helper": {
                "online": online,
                "here": bool(client_ip and client_ip == h["ip"]),
                "state": h["state"] if online else "offline",
                "done": h["done"], "total": h["total"], "message": h["message"],
                "requested": self._run_request.is_set(),
            },
        }

    # ---- PC helper -----------------------------------------------------
    def helper_checkin(self, ip, info, wait):
        """The PC helper reports its state; long-polls up to `wait` s for a run request."""
        h = self.helper
        h["ip"], h["seen"] = ip, time.time()
        for k in ("state", "message"):
            if isinstance(info.get(k), str):
                h[k] = info[k][:300]
        for k in ("done", "total"):
            if isinstance(info.get(k), int) and not isinstance(info.get(k), bool):
                h[k] = info[k]
        if h["state"] == "idle" and wait > 0:
            self._run_request.wait(wait)
            h["seen"] = time.time()
        if self._run_request.is_set() and h["state"] == "idle":
            self._run_request.clear()
            return True
        return False

    def request_run(self):
        if time.time() - self.helper["seen"] >= HELPER_ONLINE_S:
            raise PhotoError(409, "The helper on your PC isn't running (tools/embed: frame-helper)")
        self._run_request.set()

    # ---- varied shuffle ------------------------------------------------
    def pick_varied(self, candidates, recent):
        """The candidate least like the recently shown photos (None = no opinion).

        Each candidate is scored by its highest similarity to any of the recent photos
        (newer ones weigh more); the lowest score wins.
        """
        np = _numpy()
        if np is None or not candidates:
            return None
        with self.lock:
            if not self._rows:
                return None
            m = self._get_matrix(np)
            rows = self._name_rows()
            r_idx = [rows[n] for n in recent if n in rows]          # oldest ... newest
            c_rows = [(n, rows.get(n)) for n in candidates]
        if not r_idx:
            return None
        known = [(n, r) for n, r in c_rows if r is not None]
        if not known:
            return None

        def vecs(idx):
            sel = m[np.asarray(idx, dtype=np.int64)]
            return sel["v"].astype(np.float32) * sel["s"][:, None]

        sims = vecs([r for _, r in known]) @ vecs(r_idx).T          # candidates x recent
        ages = np.arange(len(r_idx) - 1, -1, -1, dtype=np.float32)  # newest has age 0
        weights = np.clip(1.0 - VARIED_RECENT_WEIGHT * ages, 0.2, 1.0)
        score = (sims * weights).max(axis=1)
        best = int(np.argmin(score))
        if len(known) < len(c_rows):
            # photos without a vector yet count as "average": pick one now and then
            unknown = [n for n, r in c_rows if r is None]
            share = len(unknown) / len(c_rows)
            if random.random() < share * 0.5:
                return random.choice(unknown)
        return known[best][0]

    def compare_orders(self, count, candidates, recent, shown=()):
        """For the "Varied shuffle check": a plain-shuffle sample, a varied-shuffle sample
        (same algorithm and settings as the player) and what was really shown, each with
        every photo's similarity to the previous one and to the closest of the recent ones."""
        np = _numpy()
        if np is None:
            raise PhotoError(503, "Needs numpy on the Pi (sudo apt install python3-numpy)")
        with self.lock:
            if not self._rows:
                raise PhotoError(409, "No image vectors yet. Run tools/embed on your PC first.")
            m = self._get_matrix(np)
            rows = dict(self._name_rows())
        pool = [n for n in self.lib.names(enabled_only=True) if n in rows]
        if len(pool) < 3:
            raise PhotoError(409, "Not enough photos with vectors")
        count = min(count, len(pool))

        plain = random.sample(pool, count)
        deck = random.sample(pool, min(len(pool), count * candidates))
        varied = [deck.pop(0)]
        while len(varied) < count and deck:
            cand = deck[:candidates]
            pick = self.pick_varied(cand, varied[-recent:]) or cand[0]
            deck.remove(pick)
            varied.append(pick)

        def describe(seq):
            seq = [n for n in seq if n in rows]
            if not seq:
                return {"photos": [], "avg_prev": None, "avg_closest": None}
            idx = np.asarray([rows[n] for n in seq], dtype=np.int64)
            sel = m[idx]
            v = sel["v"].astype(np.float32) * sel["s"][:, None]
            sims = v @ v.T
            out = []
            for i, n in enumerate(seq):
                prev = float(sims[i, i - 1]) if i else None
                lo = max(0, i - recent)
                closest = float(sims[i, lo:i].max()) if i else None
                out.append({"name": n, "prev": None if prev is None else round(prev, 3),
                            "closest": None if closest is None else round(closest, 3)})
            ps = [o["prev"] for o in out if o["prev"] is not None]
            cs = [o["closest"] for o in out if o["closest"] is not None]
            return {"photos": out,
                    "avg_prev": round(sum(ps) / len(ps), 3) if ps else None,
                    "avg_closest": round(sum(cs) / len(cs), 3) if cs else None}

        # typical similarity of two random photos from this library, for scale
        a = np.asarray(random.sample(range(len(pool)), min(200, len(pool))), dtype=np.int64)
        sel = m[np.asarray([rows[pool[i]] for i in a], dtype=np.int64)]
        v = sel["v"].astype(np.float32) * sel["s"][:, None]
        pair = (v @ v.T)[np.triu_indices(len(a), 1)]
        return {"plain": describe(plain), "varied": describe(varied),
                "shown": describe([n for n in shown if n in rows][-count:]),
                "typical_pair": round(float(pair.mean()), 3),
                # "similar" = more alike than 9 in 10 random pairs from this library
                "similar_cut": round(float(np.percentile(pair, 90)), 3),
                "candidates": candidates, "recent": recent}

    def status(self):
        names = self.lib.names()
        with self.lock:
            hashed = sum(1 for n in names if n in self._hashes)
            with_vec = sum(1 for n in names if n in self._hashes
                           and bytes.fromhex(self._hashes[n][2]) in self._rows)
            return {
                "search_available": _numpy() is not None,
                "model": self.model,
                "dim": self.dim,
                "vectors": len(self._rows),
                "photos": len(names),
                "fingerprinted": hashed,
                "fingerprinting": self.hashing,
                "with_vector": with_vec,
                "missing": hashed - with_vec,
                "size_mb": round(len(self._body) / 1e6, 2),
            }

    def missing(self, limit):
        """Photos that have a fingerprint but no vector yet."""
        out = []
        with self.lock:
            for name, info in self.lib.items():
                h = self._hashes.get(name)
                if not h or (h[0], h[1]) != (info["size"], info["mtime"]):
                    continue
                if bytes.fromhex(h[2]) not in self._rows:
                    out.append({"name": name, "sha1": h[2], "size": info["size"]})
                    if len(out) >= limit:
                        break
        return out

    def vector_of(self, name):
        """The stored vector for a photo, as a list of floats (None if there is none)."""
        sha = self.sha1(name)
        if not sha:
            return None
        with self.lock:
            row = self._rows.get(bytes.fromhex(sha))
            if row is None:
                return None
            rs = record_size(self.dim)
            rec = self._body[row * rs:(row + 1) * rs]
        scale = struct.unpack_from("<f", rec, ID_BYTES)[0]
        return [b * scale for b in struct.unpack_from("%db" % self.dim, rec, ID_BYTES + 4)]

    def _get_matrix(self, np):
        if self._matrix is None:
            dt = np.dtype([("id", "S%d" % ID_BYTES), ("s", "<f4"), ("v", "i1", (self.dim,))])
            self._matrix = np.frombuffer(bytes(self._body), dtype=dt)
        return self._matrix

    def search(self, vector, model=None, names=None):
        """Score photos against a query vector.

        Returns [(name, score)] for the photos in `names` (default: all) that have a
        vector, best first. Scores are cosine similarities.
        """
        np = _numpy()
        if np is None:
            raise PhotoError(503, "Search needs numpy on the Pi (sudo apt install python3-numpy)")
        with self.lock:
            if not self._rows:
                raise PhotoError(409, "No image vectors yet. Run tools/embed on your PC first.")
            if model and model != self.model:
                raise PhotoError(409, "The stored vectors are from %s, not %s" % (self.model, model))
            if len(vector) != self.dim:
                raise PhotoError(400, "Vector must have %d numbers, got %d" % (self.dim, len(vector)))
            m = self._get_matrix(np)
            rows = self._name_rows()
            if names is None:
                names = self.lib.names()
            picked = [(n, rows[n]) for n in names if n in rows]
        if not picked:
            return []
        q = np.asarray(vector, dtype=np.float32)
        norm = float(np.linalg.norm(q))
        if norm > 0:
            q /= norm
        scores = np.empty(len(m), dtype=np.float32)
        for start in range(0, len(m), CHUNK_ROWS):
            block = m[start:start + CHUNK_ROWS]
            scores[start:start + len(block)] = (block["v"].astype(np.float32) @ q) * block["s"]
        idx = np.fromiter((r for _, r in picked), dtype=np.int64, count=len(picked))
        sel = scores[idx]
        order = np.argsort(-sel, kind="stable")
        return [(picked[i][0], float(sel[i])) for i in order]
