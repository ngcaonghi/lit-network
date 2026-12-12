"""
projection.py — 2-D layouts that spread papers out by *similarity*, not just links.

Similarity between two papers = cosine similarity of their neighbour sets in the
FULL citation graph (shared references = bibliographic coupling, shared citing
papers = co-citation, plus direct links). This works even when the papers on
screen have no edges among themselves (e.g. core papers only).

Methods
-------
isomap    kNN graph on (1 - similarity) → geodesic distances → classical MDS.
          Unrolls curved manifolds; good default for "topic map" layouts.
mds       Classical MDS directly on (1 - similarity). Preserves global distances.
spectral  Laplacian eigenmaps on the kNN similarity graph. Emphasises clusters.

All return positions in the unit square, with a light overlap-removal pass so
dots don't sit on top of each other. Uses only numpy/scipy.
"""

import numpy as np
from scipy import sparse
from scipy.sparse import csgraph
from scipy.sparse.linalg import eigsh
from scipy.spatial import cKDTree

METHODS = ("isomap", "mds", "spectral")
MAX_NODES = 4000


def similarity(ids: list[str], out_adj: dict, in_adj: dict) -> tuple[np.ndarray, np.ndarray]:
    """Cosine similarity of neighbour sets (self included). Returns (S, isolated_mask)."""
    vocab: dict[str, int] = {}
    rows, cols = [], []
    for i, d in enumerate(ids):
        nb = set(out_adj.get(d, ())) | set(in_adj.get(d, ())) | {d}
        for x in nb:
            rows.append(i)
            cols.append(vocab.setdefault(x, len(vocab)))
    A = sparse.csr_matrix((np.ones(len(rows)), (rows, cols)), shape=(len(ids), len(vocab)))
    S = (A @ A.T).toarray()
    norm = np.sqrt(np.diag(S))
    S = S / np.outer(norm, norm)
    np.fill_diagonal(S, 1.0)
    isolated = (np.asarray(A.sum(axis=1)).ravel() <= 1)    # only itself → no neighbours
    return S, isolated


def _top_eigvecs(M: np.ndarray, k: int = 2):
    n = M.shape[0]
    if n <= 400:
        w, v = np.linalg.eigh(M)
        idx = np.argsort(w)[::-1][:k]
        return w[idx], v[:, idx]
    w, v = eigsh(M, k=k, which="LA")
    idx = np.argsort(w)[::-1]
    return w[idx], v[:, idx]


def _classical_mds(D: np.ndarray) -> np.ndarray:
    n = D.shape[0]
    J = np.eye(n) - np.ones((n, n)) / n
    B = -0.5 * J @ (D ** 2) @ J
    w, v = _top_eigvecs((B + B.T) / 2, 2)
    return v * np.sqrt(np.maximum(w, 1e-12))


def _knn_graph(D: np.ndarray, k: int) -> np.ndarray:
    """Symmetric kNN adjacency with distances as weights (0 = no edge)."""
    n = D.shape[0]
    W = np.zeros_like(D)
    order = np.argsort(D, axis=1)[:, 1:k + 1]
    for i in range(n):
        W[i, order[i]] = D[i, order[i]] + 1e-9
    return np.maximum(W, W.T)


def _isomap(D: np.ndarray, k: int) -> np.ndarray:
    G = _knn_graph(D, k)
    geo = csgraph.shortest_path(sparse.csr_matrix(G), directed=False)
    finite = np.isfinite(geo)
    if not finite.all():     # disconnected pieces: place them far apart, not at infinity
        geo[~finite] = geo[finite].max() * 1.5
    return _classical_mds(geo)


def _spectral(S: np.ndarray, k: int) -> np.ndarray:
    n = S.shape[0]
    W = np.zeros_like(S)
    order = np.argsort(-S, axis=1)[:, 1:k + 1]
    for i in range(n):
        W[i, order[i]] = S[i, order[i]]
    W = np.maximum(W, W.T)
    deg = W.sum(axis=1)
    deg[deg == 0] = 1.0
    dinv = 1.0 / np.sqrt(deg)
    M = W * dinv[:, None] * dinv[None, :]
    w, v = _top_eigvecs(M, 3)
    return (v[:, 1:3] * dinv[:, None])      # skip the trivial first eigenvector


def _spread(P: np.ndarray, iters: int = 40) -> np.ndarray:
    """Push apart points closer than r (cheap overlap removal)."""
    n = len(P)
    if n < 2:
        return P
    r = 0.55 / np.sqrt(n)
    rng = np.random.default_rng(0)
    for _ in range(iters):
        pairs = cKDTree(P).query_pairs(r, output_type="ndarray")
        if len(pairs) == 0:
            break
        i, j = pairs[:, 0], pairs[:, 1]
        d = P[i] - P[j]
        dist = np.linalg.norm(d, axis=1)
        zero = dist < 1e-9
        d[zero] = rng.normal(size=(zero.sum(), 2))
        dist[zero] = np.linalg.norm(d[zero], axis=1)
        push = (d / dist[:, None]) * ((r - dist) / 2)[:, None]
        np.add.at(P, i, push)
        np.add.at(P, j, -push)
    return P


def project(ids: list[str], out_adj: dict, in_adj: dict, method: str = "isomap") -> dict[str, list[float]]:
    """Return {id: [x, y]} in the unit square."""
    if method not in METHODS:
        raise ValueError(f"unknown method '{method}'")
    n = len(ids)
    if n == 0:
        return {}
    if n < 4:
        return {d: [0.3 + 0.4 * i / max(1, n - 1), 0.5] for i, d in enumerate(ids)}

    S, isolated = similarity(ids, out_adj, in_adj)
    D = 1.0 - S
    k = int(min(max(8, round(np.sqrt(n))), n - 1))
    if method == "isomap":
        P = _isomap(D, k)
    elif method == "mds":
        P = _classical_mds(D)
    else:
        P = _spectral(S, k)

    P = np.nan_to_num(P)
    # robust normalise to [0,1] (clip outliers so a few far points don't squash the rest)
    lo, hi = np.percentile(P, 2, axis=0), np.percentile(P, 98, axis=0)
    P = np.clip((P - lo) / np.where(hi - lo < 1e-12, 1.0, hi - lo), -0.1, 1.1)
    P = (P + 0.1) / 1.2

    # Papers with no neighbours anywhere carry no similarity information: put them on a
    # ring around the map instead of piling them at the centre.
    iso = np.where(isolated)[0]
    if len(iso):
        ang = 2 * np.pi * np.arange(len(iso)) / len(iso)
        P[iso, 0] = 0.5 + 0.62 * np.cos(ang)
        P[iso, 1] = 0.5 + 0.62 * np.sin(ang)

    P = _spread(P.copy())
    return {d: [float(P[i, 0]), float(P[i, 1])] for i, d in enumerate(ids)}
