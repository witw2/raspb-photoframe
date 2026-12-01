"""Lay out the photo map: 2D and 3D positions where similar photos are close (runs on the PC).

Input: the image vectors, downloaded from the frame (/api/vectors/file, ~9 MB).
Layout: t-SNE, written here in PyTorch so it runs on the GPU with no extra packages.
  Exact (not Barnes-Hut): for ~10,000 photos the full n x n matrices fit easily in a
  12 GB GPU and 1,000 iterations take about 45 s on an RTX 3060.
New photos: placed next to their nearest neighbours in the existing map, so the map
  doesn't reshuffle on every upload. A full re-layout happens when more than 10% of
  the photos are new, or with --map-rebuild.
Output, uploaded to the frame (PUT /api/map/layout): per photo (by SHA-1) its 2D and
  3D position, normalised to about -1..1, and the indices of its 6 nearest neighbours.
"""
import json
import os
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, ".cache", "map.npz")
K = 6                    # neighbours stored per photo (lines on the map)
REBUILD_SHARE = 0.10     # re-layout everything when this share of photos is new


def read_vectors(raw):
    """vectors.bin bytes -> (list of sha1 hex, float32 array n x dim, L2-normalised)."""
    nl = raw.index(b"\n")
    head = json.loads(raw[:nl].decode())
    dim = int(head["dim"])
    rs = 20 + 4 + dim
    body = raw[nl + 1:]
    n = len(body) // rs
    # the id is read as 20 raw bytes: a fixed-length bytes type ("S20") would silently drop
    # trailing zero bytes, breaking ~1 in 256 fingerprints
    rec = np.frombuffer(body[:n * rs], dtype=np.dtype([("id", "u1", (20,)), ("s", "<f4"), ("v", "i1", (dim,))]))
    vec = rec["v"].astype(np.float32) * rec["s"][:, None]
    vec /= np.linalg.norm(vec, axis=1, keepdims=True) + 1e-9
    return [r.tobytes().hex() for r in rec["id"]], vec, head.get("model")


# ---- t-SNE on the GPU ------------------------------------------------------
def tsne(x, dims, perplexity=30.0, iters=1000, seed=1, log=print):
    import torch
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(seed)
    X = torch.from_numpy(x).to(dev)
    n = X.shape[0]
    # squared distances between unit vectors: 2 - 2 cos
    D = (2 - 2 * (X @ X.T)).clamp_min(0)
    D.fill_diagonal_(float("inf"))
    # per-photo Gaussian width (beta) by bisection so each row has the wanted perplexity
    target = float(np.log(perplexity))
    lo = torch.full((n, 1), 1e-3, device=dev)
    hi = torch.full((n, 1), 1e4, device=dev)
    for _ in range(64):
        beta = (lo * hi).sqrt()
        P = torch.exp(-(D - D.min(1, keepdim=True).values) * beta)
        sp = P.sum(1, keepdim=True)
        H = torch.log(sp) + beta * ((D - D.min(1, keepdim=True).values).nan_to_num(posinf=0) * P).sum(1, keepdim=True) / sp
        too_flat = H > target                      # entropy too high -> narrower (bigger beta)
        lo = torch.where(too_flat, beta, lo)
        hi = torch.where(too_flat, hi, beta)
    P = P / P.sum(1, keepdim=True)
    P = (P + P.T) / (2 * n)
    P.clamp_(min=1e-12)
    del D
    # start from a scaled-down PCA, which gives stable, repeatable maps
    Xc = X - X.mean(0)
    _, _, V = torch.pca_lowrank(Xc, q=dims, center=False)
    Y = Xc @ V[:, :dims]
    Y = Y / Y[:, 0].std() * 1e-4
    vel = torch.zeros_like(Y)
    gains = torch.ones_like(Y)
    lr = max(n / 12.0, 200.0)
    t0 = time.time()
    for it in range(iters):
        exag = 12.0 if it < 250 else 1.0
        mom = 0.5 if it < 250 else 0.8
        sq = (Y * Y).sum(1, keepdim=True)
        W = 1.0 / (1.0 + (sq + sq.T - 2 * Y @ Y.T).clamp_min(0))
        W.fill_diagonal_(0)
        Q = W / W.sum()
        G = 4.0 * (exag * P - Q) * W
        grad = G.sum(1, keepdim=True) * Y - G @ Y
        same = (grad > 0) == (vel > 0)
        gains = torch.where(same, gains * 0.8, gains + 0.2).clamp_min(0.01)
        vel = mom * vel - lr * gains * grad
        Y = Y + vel
        Y = Y - Y.mean(0)
        if (it + 1) % 250 == 0:
            kl = float((P * torch.log(P / Q.clamp_min(1e-12))).sum())
            log("    %dD t-SNE: %d/%d iterations, KL %.3f (%.0f s)" % (dims, it + 1, iters, kl, time.time() - t0))
    Y = Y.cpu().numpy()
    return normalise(Y)


def normalise(Y):
    """Centre and scale so 99% of the photos fit in -1..1 (a few outliers may stick out)."""
    Y = Y - np.median(Y, axis=0)
    r = np.percentile(np.abs(Y), 99.5)
    return (Y / (r or 1)).astype(np.float32)


def neighbours(x, k):
    """Indices of each photo's k most similar photos (by vector), on the GPU."""
    import torch
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    X = torch.from_numpy(x).to(dev)
    out = []
    for s in range(0, len(X), 4096):
        m = X[s:s + 4096] @ X.T
        r = torch.arange(s, min(s + 4096, len(X)), device=dev)
        m[r - s, r] = -2
        out.append(m.topk(k, dim=1).indices.cpu().numpy())
    return np.concatenate(out).astype(np.int32)


def place_new(x_old, y_old, x_new, k=10):
    """Put new photos where their nearest existing photos are (a weighted average)."""
    sims = x_new @ x_old.T
    idx = np.argsort(-sims, axis=1)[:, :k]
    w = np.take_along_axis(sims, idx, axis=1)
    w = np.exp((w - w[:, :1]) * 30)
    w /= w.sum(1, keepdims=True)
    y = (y_old[idx] * w[:, :, None]).sum(1)
    rng = np.random.default_rng(0)
    return (y + rng.normal(0, 0.004, y.shape)).astype(np.float32)


# ---- the step run by embed.py / the helper --------------------------------------
def sync_map(args, pi, report=None, log=print):
    report = report or (lambda *a: None)
    report("Arranging the map", 0, 0)
    raw = pi._req("GET", "/api/vectors/file", timeout=600)
    shas, x, model = read_vectors(raw)
    n = len(shas)
    if n < 3:
        log("Map: not enough photos with vectors yet")
        return 0
    old = {}
    if os.path.exists(CACHE) and not getattr(args, "map_rebuild", False):
        z = np.load(CACHE, allow_pickle=False)
        on_pi = set(pi.json("GET", "/api/map/layout")["order"])
        if on_pi:                                    # only reuse a layout the frame actually has
            for s, a, b in zip(z["order"].astype(str), z["xy"], z["xyz"]):
                old[s] = (a, b)
    keep = [i for i, s in enumerate(shas) if s in old]
    new = [i for i, s in enumerate(shas) if s not in old]
    if not new and len(old) == n:
        log("Map: up to date (%d photos)" % n)
        return 0
    t0 = time.time()
    if not keep or len(new) > REBUILD_SHARE * n:
        log("Map: laying out %d photos in 2D and 3D on the GPU" % n)
        xy = tsne(x, 2, log=log)
        xyz = tsne(x, 3, log=log)
    else:
        log("Map: placing %d new photos next to their neighbours" % len(new))
        xy = np.zeros((n, 2), np.float32)
        xyz = np.zeros((n, 3), np.float32)
        for i in keep:
            xy[i], xyz[i] = old[shas[i]]
        if new:
            xy[new] = place_new(x[keep], xy[keep], x[new])
            xyz[new] = place_new(x[keep], xyz[keep], x[new])
    knn = neighbours(x, K)
    pi.json("PUT", "/api/map/layout", {
        "model": model, "order": shas, "k": K, "knn": knn.ravel().tolist(),
        "xy": np.round(xy, 4).ravel().tolist(), "xyz": np.round(xyz, 4).ravel().tolist()})
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    np.savez_compressed(CACHE, order=np.array(shas, dtype="U40"), xy=xy, xyz=xyz)
    log("Map: sent %d positions (%.0f s)" % (n, time.time() - t0))
    return len(new)
