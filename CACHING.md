# VFBquery caching

An answer from VFBquery can come from any of four caches, and two of them sit outside this package. This page
describes all of them: where each one lives, what it is keyed on, how long it keeps an answer, and how to replace
an answer that is out of date. The first half is for anyone calling the API or running a refresh; the reference
sections after it are for anyone changing the cache code.

Cluster names and settings below come from `vfb-k8s` (`apps/owl-cache/`, `apps/vfbquery/`, `apps/solr/`) as of
December 2026. Check there before relying on a replica count or a size.

## Hosts

| Host | Answers from | Edge cache |
|---|---|---|
| `https://api.virtualflybrain.org` | `v3-cached` edge cache, then the VFBquery service | yes |
| `https://v3-cached.virtualflybrain.org` | the same service as `api.` (kept for existing clients) | yes |
| `https://v3.virtualflybrain.org/get_term_info`, `/run_query` | the same service as `api.` (only these two paths; the rest of the v3 host is the v3 app) | yes |
| `https://vfbquery.virtualflybrain.org` | the VFBquery service directly | no |
| `/circuit_paths` on `api.`, `v3-cached.` and `vfbquery.` | `vfbquery-circuit`, directly | no |
| `https://owl.virtualflybrain.org` | `owl` edge cache, then Owlery (this is the Owlery URL VFBquery calls) | yes |
| `https://owlery.virtualflybrain.org` | Owlery directly | no |
| `https://vfbquerycache.virtualflybrain.org/solr/vfb_json` | the Solr result cache, read-only (the path is rewritten to collection `vfbquery_cache`) | no |

`api.virtualflybrain.org` is the documented public name (since 2026-11-13) and the right default: the website and
the MCP server (`mcp.virtualflybrain.org`) go through the same cache. Call `vfbquery.virtualflybrain.org` to see
what the service itself answers now, without the edge cache's copy. Cloudflare proxies that host but does not cache
it (`cf-cache-status: DYNAMIC`).

`/circuit_paths` skips the edge cache on purpose: its answer changes when a release installs new circuit graphs,
and the edge cache would hold the old one for days.

Test hosts: `vfbquery.k8s.`, `v3-cached.k8s.`, `owl.k8s.` and `owlery.k8s.virtualflybrain.org`.

## The layers

```
client
  │  api.virtualflybrain.org  (v3-cached., v3./get_term_info|/run_query)
  ▼
① edge cache: v3-cached ── nginx, 2 replicas, each with its own disk cache
  │  miss, stale or forced
  ▼
② VFBquery service (vfbquery.virtualflybrain.org) ── in-memory result cache + request coalescing, per pod
  │  miss
  ▼
③ Solr result cache: collection vfbquery_cache ── shared by every VFBquery pod
  │  miss
  ▼
  compute, reading:
    • vfb_json (Solr): precomputed term info, rebuilt by vfb-json-precompute after each release
    • pdb (Neo4j)
    • Owlery, through ④ the owl edge cache (owl.virtualflybrain.org, nginx, 2 replicas)
    • release files on pipeline-out: the class connectivity table
```

A miss at one layer falls through to the next. A forced refresh (below) skips the read at every layer it reaches
and overwrites what each one held.

### ① The edge cache (`v3-cached`)

An nginx cache (image `virtualflybrain/owl_cache`, StatefulSet `v3-cached` in namespace `owl-cache`) in front of
the VFBquery Service. There are two replicas behind one Service, and each keeps its own cache on its own volume
(250 GB limit), so the two can hold different copies of the same answer.

- **Key:** `$request_method$request_uri`, the raw URI. `?id=X&query_type=Y` and `?query_type=Y&id=X` are two
  entries, so are two percent-encodings of the same id, and `limit` and `offset` are part of the key. Every response
  carries the key it was filed under (`X-Cache-Key`) and what happened (`X-Cache-Status`: `HIT`, `MISS`, `STALE`,
  `UPDATING`, `EXPIRED`, `BYPASS`).
- **Lifetime:** fresh for 7 days (`CACHE_STALE_TIME`). After that the stale copy is still served while nginx fetches a
  new one in the background, and it is served if VFBquery errors. Nothing removes an entry except disk pressure,
  so an answer can outlive several releases unless it is refreshed.
- **What the origin controls:** the edge ignores `Cache-Control` and `Expires`, from clients and from VFBquery. A
  client sending `Cache-Control: no-cache` still gets the cached copy. VFBquery sets `X-Accel-Expires`, which the
  edge does honour: an empty `run_query` result (`count` 0) is never stored, a result flagged as partial is kept for
  600 s (`VFBQUERY_PARTIAL_EDGE_TTL`), and a term info with any query preview still pending is never stored. Before
  1.22.82 that last case was missing, so a cold term info (previews pending, filled seconds to minutes later) stayed
  at the edge for its full lifetime.

### ② The service's in-memory cache

Each VFBquery pod (two replicas, 20 worker processes each) keeps recent results in memory: 300 s
(`VFBQUERY_CACHE_TTL`; a term info with previews still pending only 15 s, `VFBQUERY_PENDING_TERM_INFO_TTL`, because
the background fill cannot replace the in-memory copy when it finishes), at most 1,000 entries (`VFBQUERY_CACHE_MAX_ENTRIES`) and 100,000 rows
(`VFBQUERY_CACHE_MAX_ROWS`). Identical requests that arrive while one is computing wait for that one instead of
starting their own (coalescing). `/status` reports the hit, eviction and coalescing counts.

`run_query` pages are slices of one cached full result: a request without `limit` gets the first 25,000 rows
(`VFBQUERY_RESULT_ROW_CAP`) and the full `count`, and the client walks the rest with `offset`. Query types that are
not paged natively keep at most 50,000 rows (`VFBQUERY_PAGING_CEILING`) and flag the result `truncated`.

### ③ The Solr result cache (`vfbquery_cache`)

The persistent cache, shared by every VFBquery pod and surviving restarts. The service reads and writes it
in-cluster (`VFBQUERY_SOLR_URL`, with the `solr-writer` login and `VFBQUERY_CACHE_READONLY=false`). Everyone else
reads it through `vfbquerycache.virtualflybrain.org`, which refuses updates.

- **Document ids:** `vfb_query_<query_type>_<term>`, with `_dataframe_<bool>` or `_preview_<bool>` appended for
  types that take those arguments. Underneath some results sit lists the result was built from, cached separately:
  `vfb_query_owlery_ids_<term>_<c|i>_<hash>` (the Owlery id list) and `vfb_query_instance_index_<term>` (the instance
  list `ListAllAvailableImages` pages over).
- **Lifetime:** entries the service writes expire after 90 days (`VFBQUERY_CACHE_TTL_HOURS`, 2160). Each entry is
  also stamped with the VFBquery major.minor version, and an entry from an older minor version is a miss (see
  [Cache versioning and invalidation](#cache-versioning-and-invalidation)).
- **What is never stored:** a count of -1, a result marked partial, a positive count with no rows, a term info whose
  query previews are still pending, and anything over 100 MB (`VFBQUERY_MAX_RESULT_MB`). Expensive query types
  (connectivity, similarity, large image lists) always compute and store the full result, and serve limited
  requests by slicing it.

### ④ The Owlery edge cache (`owl`)

The same nginx cache in front of Owlery (StatefulSet `owl`, two replicas, 80 GB each), with the same key, lifetime
and headers as `v3-cached`. VFBquery's Owlery client calls `http://owl.virtualflybrain.org/kbs/vfb`, so every
subclass and instance list VFBquery uses comes through it. It keys on VFBquery's own URL encoding, which is not the
encoding `owlery-cache-reload` uses, so the two fill different entries for the same question.

### Release data that is not a cache

- **`vfb_json`** (Solr): one precomputed term-info document per term, built by `VFB_json_schema_indexer`. After each
  release `vfb-json-precompute` adds new terms and rewrites changed ones. `get_term_info` starts from this
  document, so a term info refreshed before the precompute finishes is rebuilt from the old document.
- **Class connectivity table** (`DownstreamClassConnectivity`, `UpstreamClassConnectivity`): a SQLite file built
  once per release for every class and installed under `pipeline-out/class-connectivity/<run>/`. VFBquery reads
  `CURRENT` every 60 s (`VFBQUERY_CLASS_CONNECTIVITY_ROOT`, `_POLL`) and serves pages from the table. Answers from
  the table do not go through the Solr result cache; the in-memory cache and the edge cache still hold them. Without
  a table, VFBquery computes from the graph on request.
- **Circuit graphs:** `vfbquery-circuit` loads `pipeline-out/circuit/CURRENT` and answers `/circuit_paths`, with no
  cache in front.

## Forcing a refresh

There are three ways to replace a cached answer. They reach different layers.

| How | Who can | Refreshes |
|---|---|---|
| `X-Force-Refresh: true` to `api.` / `v3-cached.` / `v3.` | whitelisted addresses (the cluster) | the edge entry on the replica that answered, and everything VFBquery holds for the request |
| `X-Force-Refresh: true` with `X-Force-Refresh-Scope: edge` to `api.` / `v3-cached.` / `v3.` | whitelisted addresses | only the edge entry on the replica that answered, from the answer VFBquery already holds |
| `X-Force-Refresh: true` or `force_refresh=true` to `vfbquery.` | anyone | everything VFBquery holds; not the edge |
| `force_refresh=True` in Python | anyone; shared entries only with write access | the Solr entry and what it was built from |

### At the edge: `X-Force-Refresh`

The edge treats `X-Force-Refresh: true|1|yes|on` as "fetch from upstream and overwrite this entry", but only from
an address in its whitelist (ConfigMap `owl-cache-whitelist`: the pod network 10.244.0.0/16, the cluster nodes, and
the two old HAProxy addresses). From anywhere else the header is ignored and the cached copy is served (check
`X-Cache-Status`).

nginx forwards the header, and VFBquery reads it as `force_refresh=true` (`ha_api._force_refresh_requested`), so one
request refreshes both layers at the URL clients call. Do not append `&force_refresh=true` to an edge URL instead:
that changes `$request_uri` and so the key, and the refreshed answer lands in a new entry while the one clients
read stays stale.

The header refreshes only the replica that answered. To refresh both, send each request to each replica through its
own Service, from a pod in the cluster:

```
http://v3-cached-0-direct.owl-cache.svc/get_term_info?id=FBbt_00067363
http://v3-cached-1-direct.owl-cache.svc/get_term_info?id=FBbt_00067363
```

(`owl-0-direct` and `owl-1-direct` likewise for the Owlery cache). Use the URL exactly as clients send it,
including `limit` and `offset`: those are separate entries. Each forced request also makes VFBquery recompute, so a
two-replica refresh computes twice.

To avoid that, add `X-Force-Refresh-Scope: edge`. The edge reads only `X-Force-Refresh`, so it still fetches from
VFBquery and overwrites its entry, but VFBquery does not treat the request as forced and answers from its own
caches. Compute once (a plain forced request to one replica), then send the edge-scoped request to the other
replica and to each other spelling of the URL.

A forced request waits for its answer however long it takes (the edge waits up to 6 hours for its upstream), so
the edge stores the answer from that same request and serves the old copy until then. The 180 s compute budget
does not apply to a refresh: its `503 computing` is not stored by the edge, a forced retry starts the work again,
and nginx has no way to mark the old entry out of date in the meantime. So send a refresh once and wait for it; a
tool that moves on early stacks the work up behind it. `X-Compute-Budget: <seconds>` beside the refresh sets a
finite wait if one is wanted; it is ignored on an ordinary request. An edge-scoped request waits in the same way.

An empty or broken term info at the edge can also be removed instead of refreshed: delete the file
`/var/cache/nginx/owlery/<last char of md5>/<md5 chars -3..-2>/<md5>`, where `<md5>` is the md5 of the key (for
example `GET/get_term_info?id=FBbt_00067363`), in each `v3-cached` pod. The next request refills it. On 2026-10-13
this cleared about 4,900 entries per pod in minutes, where the force-refresh job managed about 300 in 80 minutes.

### In VFBquery: `force_refresh`

`/get_term_info`, `/run_query`, `/query_connectivity` and the neurotransmitter endpoints take `force_refresh=true`
or the header. The handler drops the in-memory entry and calls the query with `force_refresh=True`. The
`@with_solr_cache` decorator then deletes the Solr entry, computes, and writes the new result.

A forced query must also rebuild the lists its result is built from, or it recomputes the result from the same
stale inputs. The decorator sets a context flag (`solr_result_cache.force_fresh_active()`) for the length of the
call, and the layers underneath check it:

| Underneath | Rebuilt on a forced call since | Notes |
|---|---|---|
| Owlery id list (`owlery_ids`) | 1.22.71 | before: 2026-10-12, `ImagesNeurons(FBbt_00040051)` returned 2,678 cached against 3,206 live |
| Instance list (`instance_index`) | 1.22.78 | before: after release v26.12.10, 60 of 60 expression patterns with new images still listed the old set |
| Owlery edge cache (`owl`) | pending ([#161](https://github.com/VirtualFlyBrain/VFBquery/pull/161)) | the client sends `X-Force-Refresh` to the owl edge; reaches only the owl replica that answered |

It is a `ContextVar`, not a keyword argument, because keyword arguments become part of the cache field names and a
keyword would split refreshed and normal callers into separate entries.

A forced `get_term_info` does not set the flag itself. It recomputes every query preview with `force_refresh=True`,
and each preview query sets the flag for its own call. The background preview warm never forces: it runs only when
there is no complete entry, and forcing would also rebuild every list underneath (74.6 s measured against 3.9 s).

On a server older than these versions, delete the underlying documents first (`id:vfb_query_owlery_ids_<term>_*`,
`id:vfb_query_instance_index_<term>`), then refresh. The `vfbquery-force-refresh` WorkflowTemplate in `vfb-k8s` does
the `owlery_ids` deletion for a list of terms and then sends `X-Force-Refresh` for each query type.

### From Python

```python
import vfbquery as vfb

vfb.get_instances('FBbt_00067363', force_refresh=True)   # skip the cache read, recompute
vfb.clear_solr_cache('term_info', 'FBbt_00067363')        # delete one entry
```

A copy of the package installed anywhere other than the VFB service is read-only by default
(`VFBQUERY_CACHE_READONLY`), so `force_refresh=True` there computes a fresh answer for the caller and leaves the
shared entry alone, and `clear_solr_cache` does nothing. Neither touches an edge cache.

## After a data release

Data changes only at a release, and the release knows what changed (`pipeline-out/<run>/release/changed_ids.tsv`,
`class_connectivity_changed.tsv`, and the `vfb_json` change lists). Refresh what changed, from the inside out, so
each layer is rebuilt from new data:

1. **Sources live.** pdb restarted on the new data, Solr aliases flipped, Owlery restarted if `owlery.owl` changed,
   class connectivity `CURRENT` switched (all done by `vfb-release` and the pdb loader).
2. **Term info documents.** Wait for `vfb-json-precompute` to finish. A term info refreshed before then is rebuilt
   from the old document.
3. **Owlery edge.** Refresh the `owl` entries older than the Owlery restart, on each replica through `owl-N-direct`.
   Until #161 is deployed VFBquery's forced queries do not reach this layer, so it has to come first.
4. **VFBquery and the `v3-cached` edge.** `X-Force-Refresh` for the changed terms: their term info, the
   `run_query` types whose results changed, and `UpstreamClassConnectivity` / `DownstreamClassConnectivity` for the
   classes in `class_connectivity_changed.tsv`. Send the quick terms first and the broad classes last, one at a
   time, and wait for each answer. Force each question once, on one replica, a couple of requests at a time,
   and stop if VFBquery pods restart or requests start failing. Then replace the other copies (replica 1, the other
   URL spellings clients send) with `X-Force-Refresh-Scope: edge`.
5. **Check publicly.** Compare a sample through `api.virtualflybrain.org` with `vfbquery.virtualflybrain.org` and
   with the graph.

Do not delete `vfbquery_cache` wholesale (no `*:*` delete-by-query, no bulk delete): every term would then be
recomputed on demand, at once, by whoever asks first. Entries for terms a release did not touch are still right,
and a minor-version upgrade already turns older entries into misses.

## When an answer looks wrong

1. Request it from `api.virtualflybrain.org` and read `X-Cache-Status` and `X-Cache-Key`.
2. Request the same URL from `vfbquery.virtualflybrain.org`. If that is right, only the edge is stale: refresh it
   (both replicas).
3. If the service is also wrong, look for its Solr entry through `vfbquerycache.virtualflybrain.org`, and compare
   with the source (pdb, Owlery through `owlery.virtualflybrain.org`, the `vfb_json` document).
4. `force_refresh=true` on `vfbquery.` recomputes; if the recomputed answer is still wrong, the problem is in a
   source or in the query, not in a cache.

---

# Reference

## Cache coverage (v1.19.0)

As of v1.19.0 every query-result function reachable from the HA API handlers
(`ha_api.py`) is served by the persistent SOLR cache, except a small set that
are deliberately excluded (see below). Coverage is verified by a static sweep
that traces each handler entry point through the `QUERY_TYPE_MAP` dispatch and
the FlyBase/connectivity/hierarchy handlers — see `coverage_sweep.py`.

Caching is applied in one of two layers, both of which the handler path goes
through (`handler -> vfbquery.<fn> (patched to *_cached) -> _original`):

- `@with_solr_cache('<bucket>')` on the original in `vfb_queries.py` (most
  hierarchy / neuron-in-region / connectivity / image queries), or
- `@with_solr_cache('<bucket>')` on the `*_cached` wrapper in
  `cached_functions.py` (term_info, similarity, transcriptomics, datasets).

A function counts as cached if either layer carries the decorator; do not add
the decorator at both layers for the same function (double round-trips).

New buckets added in v1.19.0: `cluster_expression`, `expression_cluster`,
`scrnaseq_dataset_data`, `individual_neuron_inputs`, `similar_morphology`,
`similar_morphology_part_of`, `similar_morphology_part_of_exp`,
`similar_morphology_nb`, `similar_morphology_nb_exp`, `dataset_images`,
`all_aligned_images`, `all_datasets`, `transgene_expression_here`,
`related_anatomy`. The five genuinely new buckets (`dataset_images`,
`all_aligned_images`, `all_datasets`, `transgene_expression_here`,
`related_anatomy`) are also listed in the wrapper's `expensive_query_types`
and `dataframe_query_types`, so a limited request computes the full result
once, caches it, and serves later limited requests by slicing the cached full
result.

### Cross-dataset connectivity (`query_connectivity`)

`query_connectivity` takes five parameters (`upstream_type`,
`downstream_type`, `weight`, `group_by_class`, `exclude_dbs`), so the default
single-id `@with_solr_cache` key does not fit. It is persisted directly in
`vfb_connectivity.py` under a composite key
(`query_connectivity:{upstream}:{downstream}:{weight}:{group_by_class}:{exclude_dbs}`,
hashed for a Solr-safe document id). The in-memory `ResultCache` and request
coalescer in `ha_api.py` sit in front; this SOLR layer sits behind so a cold
miss survives restarts and reaches the other containers. Graph
post-processing (`post_fn`) stays in the handler and is never part of the
cached payload. `force_refresh=true` on `/query_connectivity` drops both the
in-memory entry and the SOLR document and recomputes.

### Term-info query previews (two-phase loading)

A rich term — a template or a painted-domain individual — carries several
preview queries (`PaintedDomains`, `AllAlignedImages`, `AlignedDatasets`,
`AllDatasets`, …) whose counts and first ten rows `fill_query_results` computes
serially. On a cold cache that is tens of seconds, so `get_term_info` does not
make the caller wait for it: it returns immediately with every preview's `count`
set to **-1**, meaning *not counted yet* (as distinct from `0`, "no matches"),
and warms the full previews on a background thread pool.

`-1` is also what makes the deferral safe. The cache refuses to *write* a
term_info whose previews are unresolved, and treats one as a miss on read, so a
blank is never promoted to the final answer — the request simply takes the fast
path again while the warm works.

**Fixed in v1.22.35:** the warm could not make progress. It signalled "fill
synchronously" by calling `get_term_info(force_refresh=True)`, and
`with_solr_cache` popped `force_refresh` off the kwargs without forwarding it to
the wrapped function — so the warm took the same fast path and produced the same
blank, forever. A live probe caught `VFB_00101567` returning `-1` for all four
previews on eight consecutive rounds over eight minutes, and
`force_refresh=true` on `/get_term_info` answered in 2.0s with blanks, which is
the tell: the synchronous fill takes far longer than that, so it never ran.

Two things changed. The decorator now forwards `force_refresh` to any wrapped
function that declares it (at the call site, deliberately not by putting it back
into `kwargs` — those keys generate the cache field names, so re-inserting it
would split the term_info namespace between refreshed and unrefreshed callers).
And the warm no longer uses `force_refresh` at all: it only ever runs when there
is no complete entry, so it has nothing to invalidate, and `force_refresh` would
additionally discard every sub-query cache underneath the fill — 74.6s measured
against 3.9s for the shallow fill. "Fill previews synchronously" is now its own
signal, a thread-local the warm sets.

A warm that finishes without a complete result puts the term on a cooldown
(`VFBQUERY_PREVIEW_WARM_COOLDOWN`, default 300s) so a term whose previews cannot
be computed does not queue one warm per request and starve the terms that can.

**Fixed in v1.22.37:** the deferral above is only safe while it is *temporary*,
and it had stopped being temporary. `cache_result` wrote its documents with
`commit=false`, deferring visibility to the core's `autoSoftCommit` — but the
cache core is configured `autoSoftCommit.maxTime: -1` and
`autoCommit.openSearcher: false`, so no searcher ever reopens on its own. Writes
were durable and returned HTTP 200, yet nothing written could ever be read back.
Every request was therefore a cold miss, every cold miss took the fast path, and
every response carried `count: -1` — permanently, for every term. Writes now use
`commitWithin` (which this core *does* honour, with `softCommit: true`), so they
stay non-blocking but become searchable within ~10s
(`VFBQUERY_SOLR_COMMIT_WITHIN_MS`); `VFBQUERY_SOLR_WRITE_COMMIT=true` still
forces the old blocking hard commit. The same `commit=false` bug silently
disabled the expired-document delete, and is fixed alongside it.

Two related changes went in with it. `preview_results` now carries an optional
`status` (`pending`/`complete`) and a `message` explaining what an unresolved
preview means and how to resolve it, because `count: -1` reads as "no results"
to anyone who has not read this page; absence of `status` keeps meaning
complete, since the cache holds three months of entries written without it. And
the read/write validators now ask `preview_is_resolved()` rather than testing
`count >= 0` directly, which incidentally fixes a term whose preview is complete
but whose exact total exceeded `COUNT_CAP`: its `count` is `-1` meaning "many",
and such a term was being rejected from cache and recomputed on every request.

### Deliberately not cached

- `get_similar_morphology_userdata` — keyed on a per-session user upload id;
  the result is user/session-specific, so it is left to the in-memory L1
  cache only.
- `get_flybase_stocks`, `get_flybase_combo_pubs`, `find_stocks`,
  `find_combo_publications` — backed by the FlyBase RDBMS, not Neo4j/Owlery;
  out of scope for this offload.
- `resolve_entity`, `resolve_combination` — thin resolvers over the already
  cached `term_info`.
- `list_connectome_datasets` — tiny static list; L1 cache is sufficient.
- `get_hierarchy` — delegates its heavy work to the SOLR-cached
  `get_parts_of` / `get_subclasses_of` and relies on Owlery's own
  server-side cache, with the handler holding an in-memory composite-key
  entry; persistent composite caching is a sensible follow-up but was left
  out to keep this change focused.

### Cache server

The cache reads and writes `cache_url`. The library default (`SolrResultCache.DEFAULT_CACHE_URL`) is

```
http://vfbquerycache.virtualflybrain.org:80/solr/vfb_json
```

which the cluster ingress rewrites to the SolrCloud collection `vfbquery_cache` (`vfb-k8s` `apps/solr/ingress.yaml`).
The name `vfb_json` in that path is historical: it is not the `vfb_json` term-info collection. The public host
refuses updates, so a copy installed outside the cluster can only read. The VFB service sets `VFBQUERY_SOLR_URL` to
the in-cluster Service with the writer login instead. Override it to point at a staging core for testing:

```bash
export VFBQUERY_SOLR_URL=http://localhost:8983/solr/vfbquery_cache
```

Data reads in `vfb_queries.py` (term info, painted domains, ontology label lookups) go to the `vfb_json` and
`ontology` collections (`SOLRserver`, `SOLRcollection`), not to the cache. The two are independent.

## Cache versioning and invalidation

Every cache entry is stamped with the VFBquery package version (major.minor) that
wrote it, so results from an old code version aren't served after an upgrade.

The **running** version is resolved (in `solr_result_cache.py`) as:

1. the `VFBQUERY_VERSION` environment variable if set, otherwise
2. the installed package version (`importlib.metadata.version('vfbquery')`),

normalized to **major.minor**. That value comes from the single source of truth,
`src/vfbquery/_version.py` (see [RELEASING.md](RELEASING.md)).

On read, if an entry's stamp differs from the running version, invalidation is
**monotonic** — it only discards entries written by an *older* version:

- **Older (or unversioned) entry** → invalidated, deleted, and recomputed by the
  current code.
- **Newer entry** (seen by a stale/older install, or by an older deploy running
  alongside a newer one) → treated as a miss but **not deleted**. An older client
  must never purge a fresher entry; the previous `!=` check did, which let
  downgrades wipe live entries and made concurrent versions thrash each other.

Consequences for the major.minor namespace:

- **Patch bumps** (`1.20.0 → 1.20.3`) share the cache — no invalidation.
- **Minor/major bumps** (`1.20 → 1.21`) invalidate older entries on read, so a
  release that changes query output naturally refreshes the cache.

## Runtime Configuration

Control caching behavior:

```python
import vfbquery as vfb

# Clear specific cache entries
vfb.clear_solr_cache('term_info', 'FBbt_00003748')

# Get SOLR cache statistics
stats = vfb.get_solr_cache().get_cache_stats()
```

### Environment Control

Disable caching globally if needed:

```bash
export VFBQUERY_CACHE_ENABLED=false
```

When disabled, the cache layer is **fully bypassed** — every query runs live
against Neo4j/Owlery/Solr with **no read, no write, no version-invalidation, and
no contact with the cache server** (`solr_caching_disabled()` in
`solr_result_cache.py`; mirrored in `vfb_connectivity.query_connectivity`).

This is how the **integration tests** run in CI. The test steps that assert on
query *results* (`test_neuron_neuron_connectivity`, `test_neuron_region_connectivity`,
`test_vfb_connectivity`, the unit tests in `python-test.yml`, and `examples.yml`)
set `VFBQUERY_CACHE_ENABLED=false` so they:

- validate the **live** query for the branch under test, not a (possibly stale)
  cached result, and
- never write a PR/branch's output back into the **shared production cache**.

The performance workflow's perf-timing steps keep caching enabled on purpose
(they measure warm-cache latency); only the result-asserting steps disable it.

#### Read-only mode (the default)

```bash
export VFBQUERY_CACHE_READONLY=false   # only where this copy owns the cache
```

VFBquery is **read-only unless told otherwise**. It still **reads** the cache
(warm results are served), but suppresses every **mutation** — no writes, no
force-refresh clears, no version/expiry purges and no term-info or query-field
backfill (`solr_caching_readonly()`, gating `cache_result`, `clear_cache_entry`,
`_clear_expired_cache_document`, `purge_namespace`, `cleanup_expired_entries`
and the `term_info_fallback` writers).

Only the VFB-run service sets `VFBQUERY_CACHE_READONLY=false`: it runs inside
the cluster, where it also has the Solr writer login. The public Solr hosts
refuse updates, so a copy installed anywhere else (pip, a notebook, CI) could
never write anyway; by default it now does not try.

The **performance-test workflow** runs read-only on every event for the same
reason. The cache for the version on `main` is warmed by the service itself.

Caveat: a PR that bumps the **minor/major** version reads cold in read-only mode
(its version's entries don't exist yet — see version invalidation below);
same-version PRs read the already-warm production entries.

Read-only mode's limitation is that it is read-only. A branch that *changes what
a query returns* can never observe its own results warm, so those steps run with
`VFBQUERY_CACHE_ENABLED=false` and pay the full cold cost on every job. Cache
namespaces (next section) exist for that case.

#### Private cache namespaces

```bash
export VFBQUERY_CACHE_NAMESPACE=ci-my-branch
export VFBQUERY_CACHE_NAMESPACE_FALLBACK=true   # optional
```

A namespace moves **every** read, write and delete this process performs into a
private id prefix. Cache document ids go from

```
vfb_query_term_info_FBbt_00003748
ns_ci_my_branch__vfb_query_term_info_FBbt_00003748
```

so a namespaced process is not merely forbidden from touching production
entries, it is *incapable of addressing them* — there is no id it can construct
that names one. That is a stronger guarantee than read-only mode, and it is what
makes it safe to let experimental code write.

The isolation runs both ways. The production sweep and stats report query
`id:vfb_query_*`, which does not match `ns_…` ids, and a namespaced sweep queries
`id:ns_<ns>__vfb_query_*`, which does not match production ids. Neither sees the
other's documents.

**Why a prefix and not a separate Solr collection.** A collection would need
provisioning, credentials and its own capacity planning for something that lives
for the length of a branch. A prefix needs one environment variable, and — the
part a separate collection cannot do — it can fall back.

**Read-through fallback.** With `VFBQUERY_CACHE_NAMESPACE_FALLBACK=true`, a
namespace miss is retried against the production document, strictly read-only:
the fallback path never writes, never purges and never expires what it reads,
even if it finds the entry corrupt or stale. A brand-new namespace is therefore
warm on its *first* run rather than after its first run.

Turn fallback **on** for timing work, where a production entry is a fair stand-in
for what the branch would have computed. Leave it **off** for anything asserting
on result *content*, where reading production would hide the branch's own
behaviour behind an entry some other code wrote.

**Naming.** The value is lowercased and everything outside `[a-z0-9]` becomes
`_`, capped at 48 characters, because the id is interpolated unescaped into a
Solr `q=id:` term where `-`, `:` and whitespace would change the query's meaning.
Passing a raw branch name is safe: `fix/silent-noop` becomes `fix_silent_noop`.
Use one namespace per branch — sharing one between branches reintroduces exactly
the cross-contamination the namespace is there to prevent.

**Lifetime.** Namespaced entries default to a **48-hour** TTL rather than
production's 2160 hours (override with `VFBQUERY_CACHE_TTL_HOURS`), so an
abandoned branch's scratch entries evaporate on their own. To reclaim the space
immediately:

```python
from vfbquery.solr_result_cache import get_solr_cache
get_solr_cache().purge_namespace()
```

`purge_namespace()` refuses to run when no namespace is set, and refuses an
explicit empty one: without that guard its delete query would expand to
`id:vfb_query_*` and wipe the production cache — the precise accident this
mechanism exists to make impossible.

**Interaction with the other two switches.** `VFBQUERY_CACHE_ENABLED=false` wins
over everything (the cache layer is bypassed entirely; no server contact at all).
`VFBQUERY_CACHE_READONLY=true` still suppresses all writes, so setting it
alongside a namespace gives you a namespace you can only read — rarely what you
want. Pick one: read-only for "warm production timings, touch nothing", a
namespace for "write freely, in a sandbox".

A namespace is announced with a `WARNING` at cache construction, naming the
prefix, whether fallback is on, and the TTL. Set one by accident on a production
deploy and every lookup misses; the warning is there so the logs say why rather
than leaving you to infer a total cache wipe.

#### Other environment variables

| Variable | Default | Effect |
|---|---|---|
| `VFBQUERY_SOLR_URL` | the shared cache collection | Point the persistent cache at a different Solr core. |
| `VFBQUERY_VERSION` | installed package version | Override the major.minor cache namespace. |
| `VFBQUERY_MAX_RESULT_MB` | 100 | Refuse to cache a payload larger than this. |
| `VFBQUERY_FACET_VOCAB_TTL` | 3600 | How long `/facets` and the type-name validator hold the vocabulary. |
| `VFBQUERY_PREVIEW_WARM_COOLDOWN` | 300 | How long before re-warming a term whose previews came back incomplete. |
| `VFBQUERY_CACHE_NAMESPACE` | *(empty = production)* | Move all cache reads/writes/deletes into a private id prefix. |
| `VFBQUERY_CACHE_NAMESPACE_FALLBACK` | `false` | On a namespace miss, read (never write) the production entry. |
| `VFBQUERY_CACHE_TTL_HOURS` | 2160 (48 when namespaced) | Lifetime of entries written by this process. |
| `VFBQUERY_COMPUTE_BUDGET` | 180 | How long an HTTP handler waits for a computation before answering `503 status:"computing"`. The computation is **not** cancelled — it keeps running and writes to the cache, so the retry the 503 asks for is the cheap one. Set to `0` to wait indefinitely (the pre-1.22.36 behaviour, minus the cancellation). A request with a refresh signal has no budget unless it sends `X-Compute-Budget`. |
| `VFBQUERY_SOLR_COMMIT_WITHIN_MS` | 10000 | How soon a write becomes readable (`commitWithin`). |
| `VFBQUERY_CACHE_TTL` | 300 | Lifetime in seconds of the HTTP service's in-memory result cache. |
| `VFBQUERY_PENDING_TERM_INFO_TTL` | 15 | In-memory lifetime of a term info whose previews are still pending. |
| `VFBQUERY_CACHE_MAX_ENTRIES` | 1000 | Entries the in-memory cache holds. |
| `VFBQUERY_CACHE_MAX_ROWS` | 100000 | Rows the in-memory cache holds, across all entries. |
| `VFBQUERY_RESULT_ROW_CAP` | 25000 | Page size of a `run_query` request without `limit` (`0` disables). |
| `VFBQUERY_PAGING_CEILING` | 50000 | Rows kept for a query type that is not paged natively; beyond it the result is flagged `truncated`. |
| `VFBQUERY_PARTIAL_EDGE_TTL` | 600 | `X-Accel-Expires` for a partial result, i.e. how long the edge cache keeps it. |
| `VFBQUERY_CLASS_CONNECTIVITY_ROOT` | *(unset)* | Folder holding `CURRENT` and one folder per run of the class connectivity table. |
| `VFBQUERY_CLASS_CONNECTIVITY_DIR` | *(unset)* | A fixed table folder instead of following `CURRENT`. |
| `VFBQUERY_CLASS_CONNECTIVITY_POLL` | 60 | How often `CURRENT` is re-read, in seconds. |

### The compute budget and the cache

`VFBQUERY_COMPUTE_BUDGET` is a caching setting more than a timeout one, which is why it is documented
here. Before 1.22.36 the worker ran inline in the request coroutine, so anything that cancelled the
request — a client hanging up, a proxy giving up, a handler timing out — killed the computation
mid-flight with nothing written to the cache. The next caller started the same minutes-long query from
scratch, and so did the one after that; a query slow enough to lose one client was a query that could
never finish for anybody. Every request coalesced onto the same key was woken with "Request aborted,
please retry" and pointed back at exactly that query.

The computation now runs as a detached task that owns the coalescing future and the cache write, and
the handler keeps only the *waiting*, which is the part that should be cancellable. So the budget
bounds how long a caller waits, not how long the work runs, and the first slow request is what warms
the entry for everyone behind it.

## Using the library directly

The persistent cache is on by default in a pip install too, read-only:

```python
import vfbquery as vfb

result = vfb.get_term_info('FBbt_00003748')   # served from vfbquery_cache if the service has cached it

stats = vfb.get_solr_cache().get_cache_stats()
print(stats['total_documents'], stats['total_size_mb'])
```

A warm entry returns in well under a second; a cold one costs whatever the query costs (seconds for most, minutes
for the broadest connectivity queries). Set `VFBQUERY_CACHE_ENABLED=false` to compute everything locally, or use a
[private namespace](#private-cache-namespaces) to cache your own results without touching the shared ones.
