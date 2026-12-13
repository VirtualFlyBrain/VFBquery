"""A forced refresh of ListAllAvailableImages must rebuild the cached instance id list under it.

Found 2026-12-13, after data release v26.12.10: ``get_instances`` pages over an ordered id list that is
cached on its own (``instance_index``, built by ``_get_instance_index``). ``force_refresh`` cleared the
``instances`` result and recomputed it from the still-cached list, so classes that had gained images kept
listing the old set: of 60 expression-pattern classes checked, all 60 were short after a forced refresh
(``VFBexp_FBtp0099181FBtp0118640``: 6 images in the PDB, 0 listed). The same shape as the Owlery id list
(``test_force_refresh_owlery_ids.py``), and the same remedy: the flag the result decorator raises for the
duration of a forced call is passed on to the id-list layer.

Caching is switched off for these tests (VFBQUERY_CACHE_ENABLED=false) so nothing touches Solr: what is
asserted is that the flag reaches ``_get_instance_index``, which is the seam that was missing. The fake
returns an empty id list, so ``get_instances`` answers without going to Neo4j.
"""
import pytest

from vfbquery import vfb_queries


@pytest.fixture(autouse=True)
def _no_solr(monkeypatch):
    monkeypatch.setenv("VFBQUERY_CACHE_ENABLED", "false")


@pytest.fixture
def seen(monkeypatch):
    calls = []

    def fake_index(short_form, **kw):
        calls.append(kw.get('force_refresh'))
        return {"class_ids": [short_form], "ids": []}

    monkeypatch.setattr(vfb_queries, "_get_instance_index", fake_index)
    return calls


def test_flag_reaches_the_instance_index(seen):
    vfb_queries.get_instances("FBbt_00003686", return_dataframe=False)
    vfb_queries.get_instances("FBbt_00003686", return_dataframe=False, force_refresh=True)
    assert seen == [False, True]


def test_a_forced_page_request_rebuilds_the_index_too(seen):
    # The API passes limit/offset for paged queries; the refresh must not depend on asking for everything.
    vfb_queries.get_instances("FBbt_00003686", return_dataframe=False, limit=5, offset=0, force_refresh=True)
    assert seen == [True]


def test_an_empty_index_still_answers_with_the_true_total(seen):
    out = vfb_queries.get_instances("FBbt_00003686", return_dataframe=False, force_refresh=True)
    assert out["rows"] == [] and out["count"] == 0
