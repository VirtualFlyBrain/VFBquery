"""Class connectivity, built once per release and read from a file.

``DownstreamClassConnectivity`` / ``UpstreamClassConnectivity`` answer, for a neuron class and each of its subclasses,
which partner classes it connects to and how strongly. Computed on request, a broad class (``neuron``,
``interneuron``: ~470,000-574,000 connected neurons) aggregates hundreds of thousands of neurons in one VFBquery
worker, and every ancestor recomputes and re-stores all of its subclasses' blocks. The data only changes at a
release, so the whole table is built here, once, from the release's own database, and VFBquery pages through it.

**Build** (``python -m vfbquery.class_connectivity_table --run RUN --out DIR --endpoint URL``), run by the data
pipeline against the run's database (vfb-k8s ``vfb-data-release``, step ``class-connectivity``):

1. export the connected neurons (``has_neuron_connectivity``), the classes they are directly typed to, every
   ``SUBCLASSOF`` edge and every ``synapsed_to`` edge with ``weight[0] > 0`` between connected neurons;
2. give each neuron all its classes (``SUBCLASSOF`` closure) and aggregate, in chunks of neurons, with sparse
   matrices: for every (presynaptic class A, postsynaptic class B), ``pairwise`` = distinct neuron pairs,
   ``weight`` = summed weight, ``connected`` = A neurons with an edge into B;
3. write one block per (direction, queried class) into ``class_connectivity.sqlite``, then ``manifest.json`` last.

The numbers are exactly those of ``vfb_queries._aggregate_class_connectivity`` reading the graph (DA1 lPN: every
row identical, 425 upstream and 940 downstream, 14 Dec 2026): partner classes are the partners' classes and their
ancestors up to ``neuron`` (FBbt_00005106); downstream ``total_n`` is the queried class's size and
``connected_n`` its neurons that connect; upstream ``total_n`` is the partner class's size and ``connected_n``
its neurons that connect. Rows in a block are ordered by ``pairwise`` (descending), then partner id.

**Serve**: vfb-release ``class-connectivity-install`` copies the run's folder to
``pipeline-out/class-connectivity/<run>/`` and writes the run name to ``CURRENT`` there. VFBquery reads
``$VFBQUERY_CLASS_CONNECTIVITY_ROOT/CURRENT`` (or a fixed folder, ``$VFBQUERY_CLASS_CONNECTIVITY_DIR``), re-checks
it every ``$VFBQUERY_CLASS_CONNECTIVITY_POLL`` seconds, and opens the file read-only. Without either setting, or
before a table exists, the queries are computed on request as before.
"""
import argparse
import array
import collections
import hashlib
import json
import os
import sqlite3
import threading
import time

from ._version import __version__
from .neo4j_client import Neo4jConnect, dict_cursor

#: Partner classes stop at this class: a row is never "connects to cell" or "to anatomical entity".
NEURON_ROOT = "FBbt_00005106"
TABLE_FILE = "class_connectivity.sqlite"
MANIFEST_FILE = "manifest.json"
#: Bumped when the file layout changes; a reader refuses a file it does not know.
FORMAT = 1
#: Neurons per edge query. 4,000 return ~1 M edges in about 2 s on a pipeline database.
EDGE_BATCH = 4000
#: Neurons per aggregation chunk. 10,000 kept the whole build under 4.5 GiB (574,347 neurons, 38 M edges).
CHUNK = 10000
DIRECTIONS = ("downstream", "upstream")


# ----------------------------------------------------------------------------------------------------------- build

def _q(nc, cypher):
    raw = nc.commit_list([cypher])
    if not isinstance(raw, list):
        raise RuntimeError("Neo4j query failed: " + cypher[:160])
    return dict_cursor(raw)


def export(nc, log=print):
    """Everything the aggregation needs, from one database. Fails rather than returning part of it."""
    t = time.time()
    neurons = _q(nc, "MATCH (n:Individual:has_neuron_connectivity) RETURN id(n) AS i, n.short_form AS sf")
    direct = _q(nc, "MATCH (n:Individual:has_neuron_connectivity)-[:INSTANCEOF]->(c:Class) "
                    "RETURN id(n) AS i, c.short_form AS c")
    sub = _q(nc, "MATCH (a:Class)-[:SUBCLASSOF]->(b:Class) RETURN a.short_form AS a, b.short_form AS b")
    log(f"{len(neurons):,} connected neurons, {len(direct):,} neuron-class pairs, "
        f"{len(sub):,} SUBCLASSOF edges ({time.time() - t:.0f} s)")
    ids = sorted(r["i"] for r in neurons)
    a, b, w = array.array("q"), array.array("q"), array.array("d")   # 8 bytes per value, not a Python object each
    t = time.time()
    for k in range(0, len(ids), EDGE_BATCH):
        rows = _q(nc, "MATCH (a:Individual:has_neuron_connectivity)-[r:synapsed_to]->"
                      "(b:Individual:has_neuron_connectivity) WHERE id(a) IN %s AND r.weight[0] > 0 "
                      "RETURN id(a) AS a, collect(id(b)) AS b, collect(r.weight[0]) AS w"
                      % ids[k:k + EDGE_BATCH])
        for r in rows:
            a.extend([r["a"]] * len(r["b"]))
            b.extend(r["b"])
            w.extend(r["w"])
        if (k // EDGE_BATCH) % 20 == 0:
            log(f"  edges: {min(k + EDGE_BATCH, len(ids)):,}/{len(ids):,} neurons, {len(a):,} edges")
    log(f"{len(a):,} synapsed_to edges ({time.time() - t:.0f} s)")
    classes = sorted({r["c"] for r in direct} | {x for r in sub for x in (r["a"], r["b"])})
    labels = {}
    for k in range(0, len(classes), 5000):
        for r in _q(nc, "MATCH (c:Class) WHERE c.short_form IN %s RETURN c.short_form AS c, c.label AS l"
                       % classes[k:k + 5000]):
            labels[r["c"]] = r["l"]
    return {"neurons": neurons, "direct": direct, "sub": sub, "edges": (a, b, w), "labels": labels}


def aggregate(data, log=print):
    """Class-by-class sums as sparse matrices (rows: presynaptic class, columns: postsynaptic class)."""
    import numpy as np
    import scipy.sparse as sp

    t = time.time()
    nid = np.array(sorted(r["i"] for r in data["neurons"]), dtype=np.int64)
    N = len(nid)
    pos = {int(v): i for i, v in enumerate(nid)}
    parents = collections.defaultdict(set)
    for r in data["sub"]:
        parents[r["a"]].add(r["b"])
    closure = {}

    def ancestors(c):
        got = closure.get(c)
        if got is None:
            got, stack = {c}, [c]
            while stack:
                for p in parents.get(stack.pop(), ()):
                    if p not in got:
                        got.add(p)
                        stack.append(p)
            closure[c] = got
        return got

    direct = collections.defaultdict(set)
    for r in data["direct"]:
        direct[r["i"]].add(r["c"])
    cls, mi, mj = {}, [], []
    for n, cs in direct.items():
        i = pos[n]
        for c in set().union(*(ancestors(c) for c in cs)):
            mi.append(i)
            mj.append(cls.setdefault(c, len(cls)))
    C = len(cls)
    names = [None] * C
    for c, j in cls.items():
        names[j] = c
    M = sp.csr_matrix((np.ones(len(mi), np.float64), (mi, mj)), shape=(N, C))
    size = np.asarray(M.sum(0)).ravel().astype(np.int64)
    in_scope = np.array([NEURON_ROOT in ancestors(c) for c in names])

    a, b, w = (np.asarray(x) for x in data["edges"])   # lists (tests) or array.array (export)
    lut = np.full(int(max(nid.max(), a.max() if len(a) else 0, b.max() if len(b) else 0)) + 1, -1, np.int64)
    lut[nid] = np.arange(N)
    ai, bi = lut[a], lut[b]
    ok = (ai >= 0) & (bi >= 0)
    E = sp.csr_matrix((w[ok].astype(np.float64), (ai[ok], bi[ok])), shape=(N, N))
    E.sum_duplicates()
    del a, b, w, ai, bi, ok
    data["edges"] = None          # the export's copy is no longer needed: free it before the aggregation
    B = E.copy()
    B.data[:] = 1
    Mt = M.T.tocsr()
    log(f"{N:,} neurons, {C:,} classes ({int(in_scope.sum()):,} under neuron), {E.nnz:,} neuron pairs "
        f"({time.time() - t:.0f} s)")
    t = time.time()
    P = W = Cn = None
    for k in range(0, N, CHUNK):
        s = slice(k, min(N, k + CHUNK))
        R = B[s] @ M          # neuron a -> number of partner neurons in class j
        Wc = E[s] @ M         # neuron a -> weight into class j
        I = R.copy()
        I.data[:] = 1         # neuron a connects to class j at all
        Ms = Mt[:, s]
        p, ww, c = Ms @ R, Ms @ Wc, Ms @ I
        P = p if P is None else P + p
        W = ww if W is None else W + ww
        Cn = c if Cn is None else Cn + c
    log(f"aggregated {P.nnz:,} class pairs ({time.time() - t:.0f} s)")
    return {"names": names, "size": size, "in_scope": in_scope,
            "P": P.tocsr(), "W": W.tocsr(), "Cn": Cn.tocsr()}


def _blocks(agg):
    """Yield (direction, query_id, [(partner_id, total_n, connected_n, pairwise, weight)]) for every class."""
    names, size, ins = agg["names"], agg["size"], agg["in_scope"]
    P, W, Cn = agg["P"], agg["W"], agg["Cn"]
    Pc, Wc, Cc = P.tocsc(), W.tocsc(), Cn.tocsc()
    for m in (P, W, Cn, Pc, Wc, Cc):
        m.sort_indices()
    order = sorted(range(len(names)), key=lambda i: names[i])
    for q in order:   # downstream: q presynaptic, partner j postsynaptic
        lo, hi = P.indptr[q], P.indptr[q + 1]
        rows = []
        for j, p, wt, cn in zip(P.indices[lo:hi], P.data[lo:hi], W.data[lo:hi], Cn.data[lo:hi]):
            if ins[j]:
                rows.append((names[j], int(size[q]), int(cn), int(p), float(wt)))
        yield "downstream", names[q], rows
    for q in order:   # upstream: partner i presynaptic, q postsynaptic
        lo, hi = Pc.indptr[q], Pc.indptr[q + 1]
        rows = []
        for i, p, wt, cn in zip(Pc.indices[lo:hi], Pc.data[lo:hi], Wc.data[lo:hi], Cc.data[lo:hi]):
            if ins[i]:
                rows.append((names[i], int(size[i]), int(cn), int(p), float(wt)))
        yield "upstream", names[q], rows


def _check_aligned(agg):
    """P, W and Cn must share one sparsity pattern for _blocks to zip them."""
    for m in ("W", "Cn"):
        a, b = agg["P"], agg[m]
        a.sort_indices()
        b.sort_indices()
        if not (a.indptr.tolist() == b.indptr.tolist() and (a.indices == b.indices).all()):
            raise RuntimeError(f"{m} does not share P's sparsity pattern")


def write(agg, labels, run, out, log=print):
    """Write the table and its manifest (last) into *out*. Returns the manifest."""
    os.makedirs(out, exist_ok=True)
    _check_aligned(agg)
    path = os.path.join(out, TABLE_FILE)
    tmp = path + ".tmp"
    for f in (tmp, os.path.join(out, MANIFEST_FILE)):
        if os.path.exists(f):
            os.remove(f)
    db = sqlite3.connect(tmp)
    db.executescript("""
        PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE classes (id TEXT PRIMARY KEY, label TEXT, connected_neurons INTEGER) WITHOUT ROWID;
        CREATE TABLE blocks (direction TEXT, query_id TEXT, n_rows INTEGER, sha256 TEXT,
                             PRIMARY KEY (direction, query_id)) WITHOUT ROWID;
        CREATE TABLE rows (direction TEXT, query_id TEXT, rank INTEGER, partner_id TEXT, total_n INTEGER,
                           connected_n INTEGER, pairwise INTEGER, weight REAL,
                           PRIMARY KEY (direction, query_id, rank)) WITHOUT ROWID;
    """)
    names, size = agg["names"], agg["size"]
    db.executemany("INSERT INTO classes VALUES (?,?,?)",
                   ((n, labels.get(n) or n, int(size[i])) for i, n in enumerate(names)))
    counts = collections.Counter()
    t = time.time()
    for direction, q, rows in _blocks(agg):
        rows.sort(key=lambda r: (-r[3], r[0]))
        h = hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()
        db.execute("INSERT INTO blocks VALUES (?,?,?,?)", (direction, q, len(rows), h))
        db.executemany("INSERT INTO rows VALUES (?,?,?,?,?,?,?,?)",
                       ((direction, q, k) + r for k, r in enumerate(rows)))
        counts[direction] += len(rows)
    meta = {"format": FORMAT, "run": run, "vfbquery": __version__, "neuron_root": NEURON_ROOT,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "classes": len(names), "rows_downstream": counts["downstream"],
            "rows_upstream": counts["upstream"]}
    db.executemany("INSERT INTO meta VALUES (?,?)", ((k, json.dumps(v)) for k, v in meta.items()))
    db.commit()
    db.close()
    os.replace(tmp, path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    meta["files"] = {TABLE_FILE: {"bytes": os.path.getsize(path), "sha256": h.hexdigest()}}
    with open(os.path.join(out, MANIFEST_FILE + ".tmp"), "w") as fh:
        json.dump(meta, fh, indent=1)
    os.replace(os.path.join(out, MANIFEST_FILE + ".tmp"), os.path.join(out, MANIFEST_FILE))
    log(f"wrote {counts['downstream']:,} downstream and {counts['upstream']:,} upstream rows, "
        f"{os.path.getsize(path) / 1e9:.2f} GB ({time.time() - t:.0f} s)")
    return meta


def build(run, out, endpoint, usr="neo4j", pwd="vfb", log=print):
    nc = Neo4jConnect(endpoint, usr=usr, pwd=pwd, read_timeout=600)
    data = export(nc, log)
    agg = aggregate(data, log)
    return write(agg, data["labels"], run, out, log)


def changed_blocks(old_path, new_path):
    """(direction, query_id) blocks that differ between two tables: the classes a release changed."""
    def load(p):
        db = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            return {(d, q): h for d, q, h in db.execute("SELECT direction, query_id, sha256 FROM blocks")}
        finally:
            db.close()
    old, new = load(old_path), load(new_path)
    return sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))


# ----------------------------------------------------------------------------------------------------------- serve

class Table:
    """A built table, opened read-only. Safe to share between threads."""

    def __init__(self, folder):
        self.folder = folder
        with open(os.path.join(folder, MANIFEST_FILE)) as fh:
            self.manifest = json.load(fh)
        if self.manifest.get("format") != FORMAT:
            raise ValueError(f"unknown class connectivity table format {self.manifest.get('format')!r}")
        self.run = self.manifest.get("run")
        path = os.path.join(folder, TABLE_FILE)
        # immutable: the file never changes once installed, so SQLite takes no locks (NFS, read-only mount).
        self._db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        self._lock = threading.Lock()

    def _all(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def block_sizes(self, direction, query_ids):
        out = {}
        ids = sorted(set(query_ids))
        for k in range(0, len(ids), 900):
            part = ids[k:k + 900]
            out.update(self._all(
                "SELECT query_id, n_rows FROM blocks WHERE direction=? AND query_id IN (%s)"
                % ",".join("?" * len(part)), [direction] + part))
        return out

    def rows(self, direction, query_id, start, stop):
        """Rows [start, stop) of one block, in block order."""
        return self._all(
            "SELECT partner_id, total_n, connected_n, pairwise, weight FROM rows "
            "WHERE direction=? AND query_id=? AND rank>=? AND rank<? ORDER BY rank",
            (direction, query_id, start, stop))

    def labels(self, ids):
        out = {}
        ids = sorted(set(ids))
        for k in range(0, len(ids), 900):
            part = ids[k:k + 900]
            out.update(self._all("SELECT id, label FROM classes WHERE id IN (%s)" % ",".join("?" * len(part)),
                                 part))
        return out


_state = {"table": None, "key": None, "checked": 0.0}
_state_lock = threading.Lock()


def _folder():
    fixed = os.getenv("VFBQUERY_CLASS_CONNECTIVITY_DIR")
    if fixed:
        return fixed
    root = os.getenv("VFBQUERY_CLASS_CONNECTIVITY_ROOT")
    if not root:
        return None
    try:
        with open(os.path.join(root, "CURRENT")) as fh:
            run = fh.read().strip()
    except OSError:
        return None
    return os.path.join(root, run) if run else None


def current():
    """The installed table, or ``None`` when there is none (callers then compute on request)."""
    now = time.time()
    poll = float(os.getenv("VFBQUERY_CLASS_CONNECTIVITY_POLL", "60") or 60)
    with _state_lock:
        if now - _state["checked"] < poll and _state["key"] is not None:
            return _state["table"]
        _state["checked"] = now
        folder = _folder()
        if folder == _state["key"]:
            return _state["table"]
        if folder is None:
            _state.update(table=None, key=None)
            return None
        try:
            table = Table(folder)
        except Exception as e:   # keep serving what we had; a half-installed run must not take it away
            print(f"class connectivity table at {folder} not usable: {e}")
            return _state["table"]
        _state.update(table=table, key=folder)
        return table


def _reset():
    """Forget the open table (tests)."""
    with _state_lock:
        _state.update(table=None, key=None, checked=0.0)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--run", required=True, help="Pipeline run the database was loaded from; recorded in the file")
    p.add_argument("--out", required=True, help="Output folder, e.g. pipeline-out/<run>/class-connectivity")
    p.add_argument("--endpoint", required=True, help="Neo4j endpoint of that run's database")
    p.add_argument("--user", default=os.getenv("NEO4J_USER", "neo4j"),
                   help="Neo4j user (default: $NEO4J_USER, else neo4j). The password is read from "
                        "$NEO4J_PASSWORD (default: the public vfb), never from the command line")
    a = p.parse_args(argv)
    m = build(a.run, a.out, a.endpoint, usr=a.user, pwd=os.getenv("NEO4J_PASSWORD", "vfb"))
    print(json.dumps({k: v for k, v in m.items() if k != "files"}))


if __name__ == "__main__":
    main()
