"""Find faces in the frame's photos and group them by person (runs on the PC).

Used by embed.py (--faces, and by the helper after the vectors). Face detection is
OpenCV's YuNet, recognition OpenCV's SFace (both Apache-2.0, in models/). Nothing is
sent anywhere except to your frame: the frame gets, per photo, where the faces are and
which group each belongs to, plus a small crop of each face for the People tab. The
face "fingerprints" (128 numbers per face) stay on this PC in .cache/faces.npz.

Grouping: a new face joins an existing person when it closely matches that person's
faces; the remaining new faces are grouped among themselves (Chinese whispers on a
nearest-neighbour graph). Groups are deliberately strict: a person split into two groups
is fixed with one "merge" in the GUI, a stranger mixed into someone's group is worse.
"""
import io
import os
import random
import struct
import time
import uuid

import numpy as np
from PIL import Image, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
DET_MODEL = os.path.join(HERE, "models", "face_detection_yunet_2023mar.onnx")
REC_MODEL = os.path.join(HERE, "models", "face_recognition_sface_2021dec.onnx")
STORE = os.path.join(HERE, ".cache", "faces.npz")

DETECT_WIDTH = 1920       # photos are decoded at this width for detection (4K -> half size)
MIN_FACE = 40             # px at DETECT_WIDTH: smaller faces can't be recognised reliably
MIN_SCORE = 0.85          # detector confidence
JOIN = 0.45               # a new face joins a person if its 3 best matches average this much
LINK = 0.48               # two new faces are linked if this similar (SFace: same person >= ~0.36)
MIN_GROUP = 3             # smaller groups of new faces stay unassigned until they grow
CROP = 112                # face crop size for the GUI


class FaceModel:
    def __init__(self):
        import cv2
        self.cv2 = cv2
        for path in (DET_MODEL, REC_MODEL):
            if not os.path.exists(path):
                raise SystemExit("Missing %s: see tools/embed/README.md (People)" % path)
        self.det = cv2.FaceDetectorYN.create(DET_MODEL, "", (320, 320), MIN_SCORE, 0.3, 5000)
        self.rec = cv2.FaceRecognizerSF.create(REC_MODEL, "")

    def faces(self, im):
        """PIL RGB image -> list of (box_rel [x,y,w,h], score, feature[128], crop_jpeg)."""
        bgr = np.ascontiguousarray(np.asarray(im)[:, :, ::-1])
        h, w = bgr.shape[:2]
        self.det.setInputSize((w, h))
        _, found = self.det.detect(bgr)
        out = []
        if found is None:
            return out
        for f in found:
            x, y, fw, fh = (float(v) for v in f[:4])
            if min(fw, fh) < MIN_FACE * w / DETECT_WIDTH:
                continue
            aligned = self.rec.alignCrop(bgr, f)
            feat = self.rec.feature(aligned).flatten().astype(np.float32)
            feat /= np.linalg.norm(feat) or 1.0
            out.append(([x / w, y / h, fw / w, fh / h], float(f[-1]), feat, crop_jpeg(im, x, y, fw, fh)))
        return out


def crop_jpeg(im, x, y, w, h):
    """A square crop around the face with some margin, as a small JPEG."""
    side = max(w, h) * 1.5
    cx, cy = x + w / 2, y + h / 2.2
    box = (int(cx - side / 2), int(cy - side / 2), int(cx + side / 2), int(cy + side / 2))
    c = im.crop(box).resize((CROP, CROP), Image.LANCZOS)
    buf = io.BytesIO()
    c.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def load_for_faces(src):
    data = io.BytesIO(src) if isinstance(src, bytes) else src
    with Image.open(data) as im:
        im.draft("RGB", (DETECT_WIDTH, DETECT_WIDTH * 9 // 16))
        im = ImageOps.exif_transpose(im).convert("RGB")
    if im.width > DETECT_WIDTH:
        im = im.resize((DETECT_WIDTH, round(im.height * DETECT_WIDTH / im.width)), Image.BILINEAR)
    return im


# ---- local store of face fingerprints ------------------------------------
class Store:
    """All faces found so far: id, photo sha1, box, score, 128-number feature."""

    def __init__(self):
        self.ids, self.sha, self.box, self.score, self.feat = [], [], [], [], []
        self.done = set()          # sha1s already processed (including photos without faces)
        if os.path.exists(STORE):
            z = np.load(STORE, allow_pickle=False)
            self.ids = list(z["ids"].astype(str))
            self.sha = list(z["sha"].astype(str))
            self.box = list(z["box"])
            self.score = list(z["score"])
            self.feat = list(z["feat"])
            self.done = set(z["done"].astype(str))

    def add(self, sha1, faces):
        for i, (box, score, feat, _) in enumerate(faces):
            self.ids.append("%s-%d" % (sha1[:16], i))
            self.sha.append(sha1)
            self.box.append(np.asarray(box, np.float32))
            self.score.append(score)
            self.feat.append(feat)
        self.done.add(sha1)

    def only(self, shas):
        """A copy with just the faces from these photos."""
        keep = [i for i, s in enumerate(self.sha) if s in shas]
        v = Store.__new__(Store)
        v.ids = [self.ids[i] for i in keep]
        v.sha = [self.sha[i] for i in keep]
        v.box = [self.box[i] for i in keep]
        v.score = [self.score[i] for i in keep]
        v.feat = [self.feat[i] for i in keep]
        v.done = self.done & set(shas)
        return v

    def save(self):
        os.makedirs(os.path.dirname(STORE), exist_ok=True)
        tmp = STORE + ".tmp.npz"
        np.savez_compressed(
            tmp, ids=np.array(self.ids, dtype="U40"), sha=np.array(self.sha, dtype="U40"),
            box=np.array(self.box, dtype=np.float32).reshape(-1, 4),
            score=np.array(self.score, dtype=np.float32),
            feat=np.array(self.feat, dtype=np.float32).reshape(-1, 128),
            done=np.array(sorted(self.done), dtype="U40"))
        os.replace(tmp, STORE)


# ---- grouping --------------------------------------------------------------
def top_k(a, b, k, exclude_self=False):
    """For each row of a: indices and similarities of the k most similar rows of b."""
    try:
        import torch
        dev = "cuda" if torch.cuda.is_available() else "cpu"
        ta, tb = torch.from_numpy(a).to(dev), torch.from_numpy(b).to(dev)
        idx, sim = [], []
        for s in range(0, len(ta), 4096):
            m = ta[s:s + 4096] @ tb.T
            if exclude_self:
                r = torch.arange(s, min(s + 4096, len(ta)), device=dev)
                m[r - s, r] = -2
            v, i = m.topk(min(k, len(tb)), dim=1)
            idx.append(i.cpu().numpy())
            sim.append(v.cpu().numpy())
        return np.concatenate(idx), np.concatenate(sim)
    except ImportError:
        m = a @ b.T
        if exclude_self:
            np.fill_diagonal(m, -2)
        i = np.argsort(-m, axis=1)[:, :k]
        return i, np.take_along_axis(m, i, axis=1)


def chinese_whispers(n, edges, rounds=20, seed=1):
    """Label propagation: each node takes the label with the most edge weight among its links."""
    rng = random.Random(seed)
    nbrs = [[] for _ in range(n)]
    for a, b, w in edges:
        nbrs[a].append((b, w))
        nbrs[b].append((a, w))
    label = list(range(n))
    order = list(range(n))
    for _ in range(rounds):
        rng.shuffle(order)
        changed = 0
        for v in order:
            if not nbrs[v]:
                continue
            score = {}
            for u, w in nbrs[v]:
                score[label[u]] = score.get(label[u], 0.0) + w
            best = max(score, key=score.get)
            if best != label[v]:
                label[v] = best
                changed += 1
        if not changed:
            break
    return label


def assign(store, known, rejected):
    """Decide a person for every face that hasn't got one yet.

    known:    {face_id: person_id} from the frame (your naming, merging and removing)
    rejected: {face_id: [person_id, ...]} faces you removed from a person
    Returns ({face_id: person_id}, [new person ids]).
    """
    feats = np.array(store.feat, dtype=np.float32).reshape(-1, 128)
    ids = store.ids
    pos = {f: i for i, f in enumerate(ids)}
    assigned = {f: p for f, p in known.items() if f in pos and p}
    new = [i for i, f in enumerate(ids) if not known.get(f)]   # unassigned faces get another chance
    if not new:
        return {}, []
    result, new_people = {}, []

    # 1) join existing people
    have = [pos[f] for f in assigned]
    if have:
        hp = [assigned[ids[i]] for i in have]
        idx, sim = top_k(feats[new], feats[have], 10)
        rest = []
        for row, i in enumerate(new):
            votes = {}
            for j, s in zip(idx[row], sim[row]):
                votes.setdefault(hp[j], []).append(float(s))
            best, score = None, 0.0
            for p, ss in votes.items():
                if p in rejected.get(ids[i], ()):
                    continue
                v = sum(sorted(ss, reverse=True)[:3]) / min(3, len(ss))
                if v > score:
                    best, score = p, v
            if best and score >= JOIN:
                result[ids[i]] = best
            else:
                rest.append(i)
        new = rest

    # 2) group the remaining new faces among themselves
    if len(new) >= MIN_GROUP:
        idx, sim = top_k(feats[new], feats[new], 15, exclude_self=True)
        edges = [(a, int(b), float(s)) for a in range(len(new)) for b, s in zip(idx[a], sim[a]) if s >= LINK and a < b]
        labels = chinese_whispers(len(new), edges)
        groups = {}
        for row, lab in enumerate(labels):
            groups.setdefault(lab, []).append(new[row])
        for members in groups.values():
            if len(members) < MIN_GROUP:
                continue
            pid = "p" + uuid.uuid4().hex[:10]
            new_people.append(pid)
            for i in members:
                result[ids[i]] = pid
    return result, new_people


def crops_pack(items):
    """[(face_id, jpeg_bytes)] -> binary records: id length (1 byte) | id | jpeg length (4 bytes) | jpeg."""
    out = bytearray()
    for fid, jpg in items:
        b = fid.encode()
        out += struct.pack("<B", len(b)) + b + struct.pack("<I", len(jpg)) + jpg
    return bytes(out)


def sync_faces(args, pi, find_local, report=None):
    """Find faces in photos the frame hasn't had face-checked, group them and upload."""
    import concurrent.futures as cf
    report = report or (lambda *a: None)
    todo = pi.json("GET", "/api/people/todo?limit=1000000")
    photos = todo["photos"]                     # [{name, sha1, size}]
    store = Store()
    fresh = [p for p in photos if p["sha1"] not in store.done]
    print("People: %d photos to check for faces (%d already done on this PC)" % (len(photos), len(photos) - len(fresh)))
    crops = []
    if fresh:
        local = find_local({p["sha1"]: p["size"] for p in fresh})
        FaceModel()   # fail early if the models are missing
        t0, done, nfaces = time.time(), 0, 0
        import threading
        tls = threading.local()

        def load(p):   # runs in the worker threads: decode + detect + recognise
            if not hasattr(tls, "model"):
                tls.model = FaceModel()
            src = local.get(p["sha1"])
            return p, tls.model.faces(load_for_faces(src if src else pi.file(p["name"])))

        with cf.ThreadPoolExecutor(args.workers) as pool:
            futures = [pool.submit(load, p) for p in fresh]
            for fut in cf.as_completed(futures):
                try:
                    p, found = fut.result()
                except SystemExit:
                    raise
                except Exception as e:
                    print("  skipped a photo: %s" % e)
                    continue
                store.add(p["sha1"], found)
                for i, f in enumerate(found):
                    crops.append(("%s-%d" % (p["sha1"][:16], i), f[3]))
                nfaces += len(found)
                done += 1
                if done % 100 == 0:
                    print("  %d / %d photos, %d faces (%.0f photos/s)" % (done, len(fresh), nfaces, done / (time.time() - t0)), flush=True)
                    report("Finding faces", done, len(fresh))
                if done % 1000 == 0:
                    store.save()
        store.save()
        print("  found %d faces in %d photos (%.0f s)" % (nfaces, done, time.time() - t0))

    # photos this PC checked before (e.g. for another frame, or a frame that was reset):
    # their faces are known here, but the frame still needs the face pictures
    fresh_set = {p["sha1"] for p in fresh}
    again = [p for p in photos if p["sha1"] not in fresh_set and p["sha1"] in store.done]
    by_sha = {}
    for i, sha in enumerate(store.sha):
        by_sha.setdefault(sha, []).append(i)
    again = [p for p in again if p["sha1"] in by_sha]
    if again:
        print("People: making face pictures for %d photos checked earlier" % len(again))
        local = find_local({p["sha1"]: p["size"] for p in again})

        def recrop(p):
            src = local.get(p["sha1"])
            im = load_for_faces(src if src else pi.file(p["name"]))
            out = []
            for i in by_sha[p["sha1"]]:
                x, y, w, h = (float(v) for v in store.box[i])
                out.append((store.ids[i], crop_jpeg(im, x * im.width, y * im.height, w * im.width, h * im.height)))
            return out

        with cf.ThreadPoolExecutor(args.workers) as pool:
            for res in pool.map(recrop, again):
                crops += res

    # what the frame already knows (your naming, merges and removals win)
    exp = pi.json("GET", "/api/people/export")
    report("Grouping faces", 0, 0)
    on_frame = set(exp.get("photos") or (p["sha1"] for p in photos))
    view = store.only(on_frame)              # group only faces in this frame's photos
    result, new_people = assign(view, exp["faces"], exp.get("rejected", {}))
    sent = set(exp["faces"])
    faces = []
    for i, fid in enumerate(view.ids):
        if fid in sent and fid not in result:
            continue
        faces.append({"id": fid, "sha1": view.sha[i], "box": [round(float(v), 4) for v in view.box[i]],
                      "person": result.get(fid)})
    processed = sorted({p["sha1"] for p in photos} & store.done)
    # one request: the frame tidies up empty groups after each import, so a group must
    # arrive together with its faces (~1.5 MB for 14,000 faces)
    pi.json("POST", "/api/people/import", {"faces": faces, "new_people": new_people, "processed": processed})
    # crops: new ones, plus any the frame is missing
    have = set(exp.get("crops", []))
    want = [c for c in crops if c[0] not in have]
    for s in range(0, len(want), 2000):
        pi.put_bytes("/api/people/crops", crops_pack(want[s:s + 2000]))
    print("People: sent %d faces (%d new groups) and %d face pictures" % (len(faces), len(new_people), len(want)))
    return len(fresh)
