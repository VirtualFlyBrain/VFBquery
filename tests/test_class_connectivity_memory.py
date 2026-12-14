"""Class connectivity must stay inside one worker's memory.

Found 2026-12-14: VFBquery pods (48 GiB, 20 workers) were OOM-killed several times a day. The kill at 22:00 UTC on
13 Dec had one long-running request in flight, ``UpstreamClassConnectivity`` on "interneuron" (FBbt_00005125,
~470,000 connected neurons). It was started by an ordinary term-info preview, never finished, so was never cached,
and was attempted again by the next visitor. Measured cost of the aggregation: about 1 GiB fixed plus 140 KiB per
connected neuron. The fixed part was the partner membership map, built for every instance of every partner class
up to ``neuron``.

What is asserted here, with Neo4j, Solr and Owlery replaced by fakes (caching off, nothing leaves the process):

* a class over ``CLASS_CONNECTIVITY_MAX_INSTANCES`` is answered "not computed" at once, without the aggregation;
* a term-info preview built from that answer is resolved, so the term's own entry can be cached;
* the partner membership query asks only about partner instances that occur in the queried neurons' edges, and the
  aggregation's numbers are unchanged;
* the per-worker memory ceiling parses its setting safely.
"""
import json
import subprocess
import sys

import pytest

from vfbquery import vfb_queries
from vfbquery.solr_result_cache import preview_is_resolved


@pytest.fixture(autouse=True)
def _no_solr(monkeypatch):
    monkeypatch.setenv("VFBQUERY_CACHE_ENABLED", "false")


# --------------------------------------------------------------------------------------------- too broad: not computed

@pytest.fixture
def too_broad(monkeypatch):
    monkeypatch.setattr(vfb_queries, "CLASS_CONNECTIVITY_MAX_INSTANCES", 1000)
    monkeypatch.setattr(vfb_queries, "_count_connectivity_instances", lambda sf: 471698)

    def must_not_run(*a, **k):
        raise AssertionError("the aggregation must not start for a class over the limit")

    monkeypatch.setattr(vfb_queries.vc.vfb.oc, "get_subclasses", must_not_run)
    monkeypatch.setattr(vfb_queries, "_bulk_fetch_per_instance_connectivity", must_not_run)


@pytest.mark.parametrize("fn", ["get_upstream_class_connectivity", "get_downstream_class_connectivity"])
def test_a_class_over_the_limit_is_answered_not_computed(too_broad, fn):
    out = getattr(vfb_queries, fn)("FBbt_00005125", return_dataframe=False)
    assert out["rows"] == [] and out["count"] == -1
    nc = out[vfb_queries.NOT_COMPUTED_KEY]
    assert nc["reason"] == "too_broad" and nc["connected_neurons"] == 471698 and nc["limit"] == 1000
    assert "471,698" in nc["message"] and out["headers"]
    assert out["warnings"] == [nc["message"]]


def test_a_slice_keeps_the_not_computed_marker(too_broad):
    # Previews ask for 5 rows; the cache layer slices the full answer and used to rebuild the dict from three keys.
    out = vfb_queries.get_upstream_class_connectivity("FBbt_00005125", return_dataframe=False, limit=5)
    assert vfb_queries.NOT_COMPUTED_KEY in out


def test_a_dataframe_caller_gets_the_reason_not_an_empty_frame(too_broad):
    with pytest.raises(vfb_queries.ClassConnectivityTooBroad):
        vfb_queries.get_upstream_class_connectivity("FBbt_00005125", return_dataframe=True)


def test_the_preview_is_resolved_so_the_term_can_be_cached(too_broad):
    query = vfb_queries.UpstreamClassConnectivity_to_schema(
        "interneuron", {"short_form": "FBbt_00005125"}).to_dict()
    term_info = {"Queries": [query]}
    vfb_queries.fill_query_results(term_info)
    q = term_info["Queries"][0]
    assert q["count"] == -1
    assert q["preview_results"]["status"] == "complete"
    assert "Not computed" in q["preview_results"]["message"]
    assert set(q["preview_results"]["headers"]) == set(query["preview_columns"])
    assert preview_is_resolved(q)


def test_zero_disables_the_limit(monkeypatch):
    monkeypatch.setattr(vfb_queries, "CLASS_CONNECTIVITY_MAX_INSTANCES", 0)

    def must_not_count(sf):
        raise AssertionError("no count query when the limit is off")

    monkeypatch.setattr(vfb_queries, "_count_connectivity_instances", must_not_count)
    monkeypatch.setattr(vfb_queries.vc.vfb.oc, "get_subclasses", lambda **k: [])
    monkeypatch.setattr(vfb_queries.vc.nc, "commit_list", lambda q: False)
    with pytest.raises(vfb_queries.ConnectivityBackendError):
        vfb_queries._aggregate_class_connectivity("FBbt_00067363", "upstream")


# ------------------------------------------------------------------------------------- partner membership, edges only

class FakeNeo4j:
    """Answers the four Cypher shapes the aggregation sends, from a tiny graph.

    Queried class Q has instances q1, q2. Partner class P (subclass of neuron N) has p1, p2, p3; only p1 and p2 occur
    in the edges. p3 must never be asked about.
    """

    def __init__(self):
        self.queries = []
        self.classes_of = {"p1": {"P", "N"}, "p2": {"P", "N"}, "p3": {"P", "N"}}

    def commit_list(self, queries):
        q = queries[0]
        self.queries.append(q)
        if "count(DISTINCT n) AS n" in q and "WHERE c.short_form IN" not in q:
            return self._rows(["n"], [[2]])
        if "AS cid, c.label AS label" in q:
            return self._rows(["cid", "label", "iids"], [["Q", "queried", ["q1", "q2"]]])
        if "n.short_form IN" in q:
            asked = json.loads(q.split("n.short_form IN ")[1].split(" AND")[0].replace("'", '"'))
            return self._rows(["iid", "cids"], [[i, sorted(self.classes_of[i])] for i in asked])
        if "count(DISTINCT n) AS n" in q:
            return self._rows(["cid", "n"], [["P", 3], ["N", 3]])
        raise AssertionError("unexpected query: " + q)

    @staticmethod
    def _rows(cols, data):
        return [{"columns": cols, "data": [{"row": r} for r in data]}]


@pytest.fixture
def small_graph(monkeypatch):
    neo = FakeNeo4j()
    monkeypatch.setattr(vfb_queries.vc.nc, "commit_list", neo.commit_list)
    monkeypatch.setattr(vfb_queries.vc.vfb.oc, "get_subclasses", lambda **k: [])
    edges = {
        "q1": [{"id": "p1", "inputs": 5, "outputs": 0}, {"id": "p2", "inputs": 1, "outputs": 0}],
        "q2": [{"id": "p1", "inputs": 2, "outputs": 0}],
    }
    seen_keep = []

    def fake_fetch(ids, keep_keys=None):
        seen_keep.append(keep_keys)
        return {i: edges[i] for i in ids}, []

    monkeypatch.setattr(vfb_queries, "_bulk_fetch_per_instance_connectivity", fake_fetch)
    monkeypatch.setattr(vfb_queries, "_fetch_connectivity_entries",
                        lambda sf, field, subclass_ids=None: [{"object": {"short_form": "P"}}])
    monkeypatch.setattr(vfb_queries, "_get_partner_class_ancestors",
                        lambda ids, root: ({"P", "N"}, {"P": "partner", "N": "neuron"}))
    return neo, seen_keep


def test_membership_is_asked_only_for_partners_in_the_edges(small_graph):
    neo, seen_keep = small_graph
    rows = vfb_queries._aggregate_class_connectivity("Q", "upstream")
    asked = [q for q in neo.queries if "n.short_form IN" in q]
    assert len(asked) == 1 and "'p1'" in asked[0] and "'p2'" in asked[0] and "p3" not in asked[0]
    assert seen_keep == [("id", "inputs")]
    by_partner = {r["id"]: r for r in rows if r["query_id"] == "Q"}
    p = by_partner["P"]
    # Upstream: partner is presynaptic, so total_n is the partner class size (3, including p3) and connected_n the
    # partner instances that connect (p1, p2).
    assert (p["total_n"], p["connected_n"], p["pairwise_connections"], p["total_weight"]) == (3, 2, 3, 8.0)
    assert p["percent_connected"] == 67


def test_downstream_does_not_count_partner_classes(small_graph, monkeypatch):
    neo, _ = small_graph
    edges = {"q1": [{"id": "p1", "outputs": 4}], "q2": []}
    monkeypatch.setattr(vfb_queries, "_bulk_fetch_per_instance_connectivity",
                        lambda ids, keep_keys=None: ({i: edges[i] for i in ids}, []))
    rows = vfb_queries._aggregate_class_connectivity("Q", "downstream")
    assert not [q for q in neo.queries if "AS cid, count(DISTINCT n)" in q]
    p = {r["id"]: r for r in rows if r["query_id"] == "Q"}["P"]
    assert (p["total_n"], p["connected_n"]) == (2, 1)


def test_a_failed_membership_query_is_an_error_not_zero(small_graph, monkeypatch):
    neo, _ = small_graph
    real = neo.commit_list
    monkeypatch.setattr(vfb_queries.vc.nc, "commit_list",
                        lambda q: False if "n.short_form IN" in q[0] else real(q))
    with pytest.raises(vfb_queries.ConnectivityBackendError):
        vfb_queries._aggregate_class_connectivity("Q", "upstream")


# ---------------------------------------------------------------------------------------- per-worker memory ceiling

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
