"""Class connectivity reads its edges from the graph, and stays inside one worker's memory.

Found 2026-12-14. Class connectivity read each neuron's partners from cached ``NeuronNeuronConnectivityQuery``
documents in the ``vfb_json`` Solr collection, which a data release does not refresh: they dated from February to
June 2026. For DA1 lPN (FBbt_00067363) its 13 male CNS v1.0 neurons contributed nothing and, for one partner class,
the answer was 541 connected neurons / weight 21,177 where the graph has 725 / 54,823.

Separately, every call built the membership of every instance of every partner class, with partner classes walked
up to ``neuron``: about 1 GiB per call, whatever the size of the queried class. VFBquery pods (48 GiB, 20 workers)
were OOM-killed several times a day; a worker memory ceiling now turns a runaway request into ``MemoryError``.

Neo4j, Solr and Owlery are replaced by fakes here; nothing leaves the process.
"""
import json
import subprocess
import sys

import pytest

from vfbquery import vfb_queries
from vfbquery import solr_result_cache


@pytest.fixture(autouse=True)
def _no_solr(monkeypatch):
    monkeypatch.setenv("VFBQUERY_CACHE_ENABLED", "false")


def _rows(cols, data):
    return [{"columns": cols, "data": [{"row": r} for r in data]}]


class FakeNeo4j:
    """Queried class Q has instances q1, q2. Partner class P (under neuron N) has p1, p2, p3; only p1 and p2 are
    connected to Q. The edges live here, not in Solr."""

    def __init__(self):
        self.queries = []
        self.classes_of = {"p1": {"P", "N"}, "p2": {"P", "N"}, "p3": {"P", "N"}}
        self.into = {"q1": [["p1", 5], ["p2", 1]], "q2": [["p1", 2]]}      # upstream: partner -> q
        self.out_of = {"q1": [["p1", 4]], "q2": []}                        # downstream: q -> partner

    def commit_list(self, queries):
        q = queries[0]
        self.queries.append(q)
        if "AS cid, c.label AS label" in q:
            return _rows(["cid", "label", "iids"], [["Q", "queried", ["q1", "q2"]]])
        if "a.short_form IN" in q:
            asked = json.loads(q.split("a.short_form IN ")[1].split(" AND")[0].replace("'", '"'))
            src = self.into if "<-[r:synapsed_to]-" in q else self.out_of
            return _rows(["iid", "e"], [[i, src[i]] for i in asked if src.get(i)])
        if "AS cids" in q and "iid" not in q:
            return _rows(["cids"], [[["P"]]])
        if "n.short_form IN" in q:
            asked = json.loads(q.split("n.short_form IN ")[1].split(" AND")[0].replace("'", '"'))
            return _rows(["iid", "cids"], [[i, sorted(self.classes_of[i])] for i in asked])
        if "count(DISTINCT n) AS n" in q:
            return _rows(["cid", "n"], [["P", 3], ["N", 3]])
        raise AssertionError("unexpected query: " + q)


@pytest.fixture
def graph(monkeypatch):
    neo = FakeNeo4j()
    monkeypatch.setattr(vfb_queries.vc.nc, "commit_list", neo.commit_list)
    monkeypatch.setattr(vfb_queries.vc.vfb.oc, "get_subclasses", lambda **k: [])
    monkeypatch.setattr(vfb_queries, "_get_partner_class_ancestors",
                        lambda ids, root: ({"P", "N"}, {"P": "partner", "N": "neuron"}))

    def no_solr(*a, **k):
        raise AssertionError("per-neuron edges must not come from Solr")

    monkeypatch.setattr(vfb_queries.vfb_solr, "search", no_solr)
    return neo


def test_upstream_numbers_come_from_the_graph(graph):
    rows = vfb_queries._aggregate_class_connectivity("Q", "upstream")
    p = {r["id"]: r for r in rows if r["query_id"] == "Q"}["P"]
    # Upstream: partner is presynaptic, so total_n is the partner class size (3, including p3) and connected_n the
    # partner instances that connect (p1, p2). Pairs (p1,q1) (p2,q1) (p1,q2); weight 5 + 1 + 2.
    assert (p["total_n"], p["connected_n"], p["pairwise_connections"], p["total_weight"]) == (3, 2, 3, 8.0)
    assert p["percent_connected"] == 67


def test_downstream_numbers_come_from_the_graph(graph):
    rows = vfb_queries._aggregate_class_connectivity("Q", "downstream")
    p = {r["id"]: r for r in rows if r["query_id"] == "Q"}["P"]
    assert (p["total_n"], p["connected_n"], p["pairwise_connections"], p["total_weight"]) == (2, 1, 1, 4.0)
    assert not [q for q in graph.queries if "AS cid, count(DISTINCT n)" in q], "downstream needs no partner totals"


def test_membership_is_asked_only_for_partners_in_the_edges(graph):
    vfb_queries._aggregate_class_connectivity("Q", "upstream")
    asked = [q for q in graph.queries if "n.short_form IN" in q]
    assert len(asked) == 2      # direct classes of the partners, then their in-scope classes
    assert all("'p1'" in q and "'p2'" in q and "p3" not in q for q in asked)


def test_edges_are_fetched_in_batches(graph, monkeypatch):
    monkeypatch.setattr(vfb_queries, "_CONNECTIVITY_BATCH", 1)
    vfb_queries._fetch_instance_edges({"q1", "q2"}, "upstream")
    assert len([q for q in graph.queries if "a.short_form IN" in q]) == 2


def test_a_slice_keeps_the_partial_marker(monkeypatch):
    # Previews ask for 5 rows; the cache layer slices the full answer and used to rebuild the dict from three keys,
    # dropping the flag that keeps an underestimate out of the caches.
    full = {"headers": {}, "rows": [{"id": i} for i in range(10)], "count": 10,
            vfb_queries.PARTIAL_RESULT_KEY: {"missing_instances": 2}}
    monkeypatch.setenv("VFBQUERY_CACHE_ENABLED", "true")
    monkeypatch.setenv("VFBQUERY_CACHE_READONLY", "false")   # so the decorator computes the full result and slices it
    monkeypatch.setattr(solr_result_cache, "get_solr_cache", lambda: _NoCache())

    @solr_result_cache.with_solr_cache("downstream_class_connectivity_query")
    def fn(short_form, return_dataframe=False, limit=-1):
        return dict(full)

    out = fn("FBbt_x", return_dataframe=False, limit=5)
    assert len(out["rows"]) == 5 and out[vfb_queries.PARTIAL_RESULT_KEY]


class _NoCache:
    def get_cached_result(self, *a, **k):
        return None

    def cache_result(self, *a, **k):
        raise AssertionError("a partial result must not be cached")

    def clear_cache_entry(self, *a, **k):
        return True

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.mark.parametrize("value,expected", [
    ("12288", 12288 << 20), ("0", None), ("-5", None), ("lots", None), ("", None), (" 64 ", 64 << 20),
])
def test_worker_memory_limit_setting(value, expected):
    from vfbquery import ha_api
    assert ha_api._worker_memory_limit_bytes(value) == expected


def test_the_ceiling_turns_a_runaway_allocation_into_memory_error():
    # In a child process: setting RLIMIT_AS here would bind the test runner.
    code = (
        "import os; os.environ['VFBQUERY_WORKER_MEMORY_LIMIT_MB']='2048'\n"
        "from vfbquery import ha_api; ha_api._apply_worker_memory_limit()\n"
        "try:\n    b = bytearray(4 << 30)\n    print('allocated')\n"
        "except MemoryError:\n    print('memoryerror')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.stdout.strip().endswith("memoryerror"), out.stdout + out.stderr
