"""One query preview that cannot be filled must not blank the others.

2026-12-15: 191 neuron classes with no upstream partners kept every query
preview pending after a forced refresh. The class connectivity table answered
``UpstreamClassConnectivity`` with an empty DataFrame that had no columns,
``fill_query_results`` selected the preview columns from it, and the KeyError
escaped to ``get_term_info``, which set every preview of the term to unknown.
An unresolved term info is never cached, so the term could not be refreshed.
"""
import pandas as pd

from vfbquery import vfb_queries


def _query(function, columns=("id", "label")):
    return {"query": function, "function": function, "preview": 5,
            "preview_columns": list(columns), "takes": {"default": {"short_form": "FBbt_X"}}}


def _install(monkeypatch, **functions):
    for name, fn in functions.items():
        monkeypatch.setitem(vfb_queries.__dict__, name, fn)


def test_an_empty_frame_without_the_preview_columns_is_an_empty_preview(monkeypatch):
    def fake_empty(short_form, return_dataframe=True, limit=-1):
        return pd.DataFrame()
    _install(monkeypatch, fake_empty=fake_empty)
    ti = vfb_queries.fill_query_results({"Queries": [_query("fake_empty")]})
    q = ti["Queries"][0]
    assert q["count"] == 0
    assert q["preview_results"]["rows"] == []


def test_a_dict_without_headers_for_the_preview_columns_is_tolerated(monkeypatch):
    def fake_dict(short_form, return_dataframe=False, limit=-1):
        return {"headers": {}, "rows": [], "count": 0}
    _install(monkeypatch, fake_dict=fake_dict)
    ti = vfb_queries.fill_query_results({"Queries": [_query("fake_dict")]})
    assert ti["Queries"][0]["count"] == 0


def test_one_failing_preview_leaves_the_others_filled(monkeypatch):
    """A preview that fails while being filled is marked pending on its own."""
    def fake_good(short_form, return_dataframe=True, limit=-1):
        return pd.DataFrame([{"id": "a", "label": "A"}])

    def fake_bad(short_form, return_dataframe=True, limit=-1):
        df = pd.DataFrame([{"id": "b", "label": "B"}])
        df.attrs["fail"] = True
        return df

    _install(monkeypatch, fake_good=fake_good, fake_bad=fake_bad)
    real_to_dict = vfb_queries.safe_to_dict

    def failing_to_dict(df, *a, **k):
        if df.attrs.get("fail"):
            raise KeyError("boom")
        return real_to_dict(df, *a, **k)

    monkeypatch.setattr(vfb_queries, "safe_to_dict", failing_to_dict)
    ti = vfb_queries.fill_query_results({"Queries": [_query("fake_good"), _query("fake_bad")]})
    good, bad = ti["Queries"]
    assert good["count"] == 1 and good["preview_results"]["rows"][0]["id"] == "a"
    assert bad["count"] == -1
    assert bad["preview_results"]["status"] == "pending"


def test_an_empty_preview_passes_the_cache_read_check(monkeypatch):
    """The read check rejects a preview with no headers; an empty answer must still have them.

    Without this a term info with one empty preview was written to the cache,
    rejected on every read, recomputed through the fast path, and served with
    every preview pending (2026-12-15).
    """
    from vfbquery.solr_result_cache import preview_is_resolved

    def fake_dict(short_form, return_dataframe=False, limit=-1):
        return {"headers": {}, "rows": [], "count": 0}

    def fake_frame(short_form, return_dataframe=True, limit=-1):
        return pd.DataFrame()

    _install(monkeypatch, fake_dict=fake_dict, fake_frame=fake_frame)
    ti = vfb_queries.fill_query_results({"Queries": [_query("fake_dict"), _query("fake_frame")]})
    for q in ti["Queries"]:
        assert preview_is_resolved(q)
        assert q["preview_results"]["headers"], q["function"]
        assert set(q["preview_results"]["headers"]) == {"id", "label"}
