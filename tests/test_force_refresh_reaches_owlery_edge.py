"""A forced query must also refresh the Owlery edge cache it reads through.

Found 2026-12-15, after release 20261213: VFBquery reaches Owlery through the owl edge cache (7-day lifetime). A
forced refresh recomputed a query's Owlery ids, but from the edge cache's copy, then stored them for three months.
The header is only sent inside a forced query; ordinary calls are unchanged. Nothing here touches the network.
"""
import requests

from vfbquery import owlery_client
from vfbquery import solr_result_cache


class _Resp:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"superClassOf": [], "hasInstance": []}


def _capture(monkeypatch):
    seen = []

    def fake_get(self, url, params=None, headers=None, timeout=None, **kw):
        seen.append((url.rsplit("/", 1)[-1], dict(headers or {})))
        return _Resp()

    monkeypatch.setattr(requests.Session, "get", fake_get)
    return seen


def _calls(oc):
    oc.get_subclasses("<FBbt_00003686>", query_by_label=False)
    oc.get_instances("<FBbt_00003686>", query_by_label=False)


def test_ordinary_calls_send_no_header(monkeypatch):
    seen = _capture(monkeypatch)
    _calls(owlery_client.OwleryClient())
    assert [h for _, h in seen] == [{}, {}]


def test_forced_calls_refresh_the_edge(monkeypatch):
    seen = _capture(monkeypatch)
    token = solr_result_cache._force_fresh_ctx.set(True)
    try:
        _calls(owlery_client.OwleryClient())
    finally:
        solr_result_cache._force_fresh_ctx.reset(token)
    assert [(e, h.get("X-Force-Refresh")) for e, h in seen] == [("subclasses", "true"), ("instances", "true")]
