"""The class connectivity table: built once per release, served by paging.

A small graph, built with the real aggregation and writer into a temporary folder, then served through the public
query functions. Neo4j, Solr and Owlery are not touched.

    N = neuron (FBbt_00005106, the partner root); Q and P are subclasses of N.
    Q: q1, q2      P: p1, p2, p3
    edges: p1->q1 (5), p2->q1 (1), p1->q2 (2), q1->p1 (4)
"""
import json
import os
import sqlite3

import pytest

pytest.importorskip("scipy")

from vfbquery import class_connectivity_table as cct
from vfbquery import vfb_queries

N, Q, P = "FBbt_00005106", "FBbt_Q", "FBbt_P"


def _data(extra_edge=None):
    neurons = [{"i": i, "sf": sf} for i, sf in enumerate(["q1", "q2", "p1", "p2", "p3"], start=10)]
    ids = {r["sf"]: r["i"] for r in neurons}
    direct = [{"i": ids[n], "c": Q} for n in ("q1", "q2")] + [{"i": ids[n], "c": P} for n in ("p1", "p2", "p3")]
    sub = [{"a": Q, "b": N}, {"a": P, "b": N}]
    edges = [("p1", "q1", 5), ("p2", "q1", 1), ("p1", "q2", 2), ("q1", "p1", 4)] + ([extra_edge] if extra_edge else [])
    a = [ids[x] for x, _, _ in edges]
    b = [ids[y] for _, y, _ in edges]
    w = [float(z) for _, _, z in edges]
    return {"neurons": neurons, "direct": direct, "sub": sub, "edges": (a, b, w),
            "labels": {N: "neuron", Q: "queried", P: "partner"}}


def _build(folder, run="R1", extra_edge=None):
    data = _data(extra_edge)
    return cct.write(cct.aggregate(data, log=lambda *a: None), data["labels"], run, str(folder), log=lambda *a: None)


@pytest.fixture
def served(tmp_path, monkeypatch):
    _build(tmp_path / "R1")
    monkeypatch.setenv("VFBQUERY_CLASS_CONNECTIVITY_DIR", str(tmp_path / "R1"))
    monkeypatch.setenv("VFBQUERY_CACHE_ENABLED", "false")
    monkeypatch.setattr(vfb_queries, "_queried_class_ids", lambda sf: {sf})

    def no_live(*a, **k):
        raise AssertionError("with a table installed nothing is computed on request")

    monkeypatch.setattr(vfb_queries, "_aggregate_class_connectivity", no_live)
    cct._reset()
    yield tmp_path
    cct._reset()


def _by_partner(out, partner_key):
    return {r["id"]: r for r in out["rows"]}


def test_upstream_numbers(served):
    out = vfb_queries.get_upstream_class_connectivity(Q, return_dataframe=False)
    rows = _by_partner(out, "upstream_class")
    # P presynaptic: total_n = |P| = 3, connected_n = p1, p2; pairs (p1,q1) (p2,q1) (p1,q2); weight 8.
    assert (rows[P]["total_n"], rows[P]["connected_n"], rows[P]["pairwise_connections"], rows[P]["total_weight"]) \
        == (3, 2, 3, 8.0)
    assert rows[P]["percent_connected"] == 67 and rows[P]["upstream_class"] == f"[partner]({P})"
    assert rows[P]["downstream_class"] == f"[queried]({Q})"
    # N (neuron) holds all five neurons; its presynaptic neurons into Q are p1, p2.
    assert (rows[N]["total_n"], rows[N]["connected_n"], rows[N]["pairwise_connections"]) == (5, 2, 3)
    assert out["count"] == len(out["rows"]) == 2


def test_downstream_numbers(served):
    rows = _by_partner(vfb_queries.get_downstream_class_connectivity(Q, return_dataframe=False), "downstream_class")
    # Q presynaptic: total_n = |Q| = 2, connected_n = q1; pair (q1,p1) weight 4.
    assert (rows[P]["total_n"], rows[P]["connected_n"], rows[P]["pairwise_connections"], rows[P]["total_weight"]) \
        == (2, 1, 1, 4.0)
    assert rows[P]["avg_weight"] == 4.0


def test_blocks_are_ordered_and_paged(served, monkeypatch):
    monkeypatch.setattr(vfb_queries, "_queried_class_ids", lambda sf: {N, Q, P})
    full = vfb_queries.get_upstream_class_connectivity(N, return_dataframe=False)
    assert [r["query_id"] for r in full["rows"]][:1] == [N]           # the class's own block first
    seen = []
    for off in range(0, full["count"], 2):
        page = vfb_queries.get_upstream_class_connectivity(N, return_dataframe=False, offset=off, limit=2)
        assert page["count"] == full["count"]
        seen += page["rows"]
    assert seen == full["rows"]


def test_dataframe_and_empty(served):
    df = vfb_queries.get_upstream_class_connectivity(Q, return_dataframe=True)
    assert len(df) == 2 and set(df["id"]) == {P, N}
    empty_dict = vfb_queries.get_upstream_class_connectivity("FBbt_none", return_dataframe=False)
    assert empty_dict["rows"] == [] and empty_dict["count"] == 0
    # Headers even when empty: the cache rejects a term-info preview without them.
    assert {"upstream_class", "downstream_class"} <= set(empty_dict["headers"])
    # An empty frame keeps its columns, so a term-info preview selecting its
    # columns from it gets an empty preview (2026-12-15: a KeyError on
    # 'upstream_class' blanked every preview of 191 classes with no inputs).
    empty = vfb_queries.get_upstream_class_connectivity("FBbt_none", return_dataframe=True)
    assert empty.empty and {"upstream_class", "downstream_class"} <= set(empty.columns)


def test_current_switches_runs_and_ignores_an_incomplete_one(tmp_path, monkeypatch):
    root = tmp_path / "cc"
    _build(root / "R1", run="R1")
    (root / "CURRENT").write_text("R1\n")
    monkeypatch.delenv("VFBQUERY_CLASS_CONNECTIVITY_DIR", raising=False)
    monkeypatch.setenv("VFBQUERY_CLASS_CONNECTIVITY_ROOT", str(root))
    monkeypatch.setenv("VFBQUERY_CLASS_CONNECTIVITY_POLL", "0")
    cct._reset()
    assert cct.current().run == "R1"
    os.makedirs(root / "R2")                      # no manifest: still being installed
    (root / "CURRENT").write_text("R2\n")
    assert cct.current().run == "R1"
    _build(root / "R3", run="R3")
    (root / "CURRENT").write_text("R3\n")
    assert cct.current().run == "R3"
    cct._reset()


def test_without_a_table_it_is_computed_on_request(monkeypatch):
    monkeypatch.delenv("VFBQUERY_CLASS_CONNECTIVITY_DIR", raising=False)
    monkeypatch.delenv("VFBQUERY_CLASS_CONNECTIVITY_ROOT", raising=False)
    monkeypatch.setenv("VFBQUERY_CACHE_ENABLED", "false")
    cct._reset()
    calls = []
    monkeypatch.setattr(vfb_queries, "_aggregate_class_connectivity",
                        lambda sf, d, status=None: calls.append((sf, d)) or [])
    out = vfb_queries.get_downstream_class_connectivity(Q, return_dataframe=False, offset=0, limit=5)
    assert calls == [(Q, "downstream")] and out["count"] == 0


def test_manifest_and_changed_blocks(tmp_path):
    m = _build(tmp_path / "R1")
    assert m["format"] == cct.FORMAT and m["run"] == "R1" and m["files"][cct.TABLE_FILE]["sha256"]
    assert json.load(open(tmp_path / "R1" / cct.MANIFEST_FILE))["rows_upstream"] == m["rows_upstream"]
    _build(tmp_path / "R2", run="R2", extra_edge=("p3", "q2", 7))
    changed = cct.changed_blocks(str(tmp_path / "R1" / cct.TABLE_FILE), str(tmp_path / "R2" / cct.TABLE_FILE))
    # A new p3 -> q2 edge changes the upstream blocks of Q and N and the downstream blocks of P and N.
    assert set(changed) == {("upstream", Q), ("upstream", N), ("downstream", P), ("downstream", N)}


def test_the_file_is_opened_read_only(served):
    t = cct.current()
    with pytest.raises(sqlite3.OperationalError):
        t._db.execute("DELETE FROM rows")


def test_the_api_gives_class_queries_a_page_by_default():
    from vfbquery import ha_api
    for fn in ("get_downstream_class_connectivity", "get_upstream_class_connectivity"):
        assert fn in ha_api.PAGED_QUERY_FUNCS and fn in ha_api.DEFAULT_PAGE_FUNCS
