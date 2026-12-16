"""
VFBquery High-Availability API Server

Drop-in replacement for the V3 backend that serves VFBquery results
over HTTP. Uses a bounded process pool (default: 10 workers) so that
Neo4j is never hit by more than N simultaneous connections. Incoming
requests that exceed the pool size are queued and held open until a
worker becomes available.

Backpressure features:
    - Request coalescing:  identical in-flight queries share one worker
    - In-memory result cache (default TTL 5 min): recent results bypass the queue
    - Queue depth limit:   returns 503 when the backlog exceeds a threshold

Endpoints (mirrors v3-cached.virtualflybrain.org):
    GET /                # interactive API documentation (this list, runnable)
    GET /docs.json       # machine-readable endpoint catalogue
    GET /get_term_info?id=<short_form>
    GET /run_query?id=<short_form>&query_type=<QueryType>
    GET /resolve_entity?query=<name_or_symbol>         # IDs rewritten to names
    GET /find_stocks?id=<resolved_flybase_feature_id>
    GET /resolve_combination?query=<name_or_synonym>   # IDs rewritten to names
    GET /find_combo_publications?id=<resolved_fbco_id>
    GET /list_connectome_datasets
    GET /query_connectivity?upstream_type=<name>&downstream_type=<name>
    GET /get_predicted_neurotransmitters?neuron_type=<name>[&aggregate=&split_by_dataset=&exclude_dbs=&min_confidence=]
    GET /get_known_neurotransmitters?neuron_type=<name>
    GET /get_hierarchy?id=<VFB id>[&relationship=&direction=&max_depth=]
    GET /search?query=<free_text>                      # canonical website search
    GET /facets[?contains=<text>]                      # type names /search accepts
    GET /xref?id=<VFB id> | ?accession=<external id>[&db=<site>]
    GET /catmaid                                       # hosted CATMAID instances
    GET /catmaid/{instance}                            # metadata + commands
    GET /catmaid/{instance}/{command}?ids=<skids/VFB ids>[&project=][&raw=true]
    POST /catmaid/{instance}/{command}                 # same command, params in
                                                        # the body (JSON or form) —
                                                        # for id lists too long for
                                                        # a query string
    GET /health
    GET /status          — queue depth, cache stats & worker utilisation

Usage:
    python -m vfbquery.ha_api                    # default: port 8080, 10 workers
    python -m vfbquery.ha_api --port 8080 --workers 8
    VFBQUERY_WORKERS=10 python -m vfbquery.ha_api
"""

import argparse
import collections
import ipaddress
import json
import logging
import os
import re
import sys
import asyncio
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import partial

import aiohttp
from aiohttp import web

from vfbquery import link_preview
import numpy as np

# Pure standard-library module: the /combine expression language, its set
# algebra and its explanations. Imported at module scope because it costs
# nothing to import (no pysolr, no neo4j, no navis) — everything expensive in
# this file is still imported lazily inside the handler that needs it.
from . import combine

# ---------------------------------------------------------------------------
# Running-version helper — surfaced in /health and /status so v2-dev and
# Rancher operators can confirm which build is actually serving a request
# without having to inspect Docker tags. Source of truth, in order:
#   1. importlib.metadata.version("vfbquery") — set by the CI tag-sync step
#      in docker.yml, so it reflects the deployed image's git tag.
#   2. vfbquery.__version__ — module constant; lags the tag until the CI
#      sync rewrites it, kept as a fallback for local/dev runs.
#   3. "unknown" — if both fail (would indicate a broken install).
# ---------------------------------------------------------------------------
def _get_running_version() -> str:
    try:
        from importlib.metadata import version, PackageNotFoundError
        try:
            return version("vfbquery")
        except PackageNotFoundError:
            pass
    except Exception:
        pass
    try:
        import vfbquery
        return getattr(vfbquery, "__version__", "unknown")
    except Exception:
        return "unknown"


VFBQUERY_VERSION = _get_running_version()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("vfbquery.ha_api")

# Default number of worker processes — deliberately low to limit the number
# of concurrent Neo4j connections.  Override with VFBQUERY_WORKERS env var
# or --workers CLI flag.
DEFAULT_WORKERS = 10
DEFAULT_MAX_QUEUE_DEPTH = 200
_FLYBASE_FEATURE_ID_RE = re.compile(r"^FB(?:gn|al|ti|st|co)\d+$", re.IGNORECASE)
_FBCO_ID_RE = re.compile(r"^FBco\d+$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Result cache — short-lived L1 cache in the event-loop process so that
# recently-computed results are returned without dispatching a worker.
# ---------------------------------------------------------------------------

#: Cache ceilings. Two of them, because the cache holds two very different
#: shapes and either one alone leaves a hole:
#:
#: * ``MAX_ENTRIES`` bounds *how many* results are held. Before ``/search`` every
#:   cache key was derived from a resolvable VFB id, so the key space was
#:   roughly the size of the corpus. ``/search`` keys on arbitrary text — Solr
#:   answers 200 to any string — and ``rows`` is a second free dimension, so a
#:   crawler (or a load test) mints a fresh entry per request and nothing but
#:   the 300 s TTL ever lets go of it.
#: * ``MAX_ROWS`` bounds *how big* they are. A few results are enormous on their
#:   own (``RESULT_ROW_CAP`` allows 25 000 rows; an unlimited ``/search`` for a
#:   common word ranks ~1 500), so an entry count alone does not bound memory.
#:
#: Eviction is LRU, so the generous row ceiling only bites when memory is
#: genuinely at risk and it takes the coldest entries first rather than the
#: biggest.
#: Named so a test can assert the relationship between the shipped defaults
#: without reading the deploy's environment (see ``RESULT_ROW_CAP`` below).
DEFAULT_CACHE_MAX_ENTRIES = 1000
DEFAULT_CACHE_MAX_ROWS = 100000


def _int_env(name, default):
    """A deploy knob read from the environment, with one rule for every way of
    not setting it.

    Unset, empty and unparseable all give the shipped default. Empty matters
    because that is what an unset value looks like coming out of a k8s env
    block (``value: ""``, or a ConfigMap key that isn't there); unparseable
    matters because the alternative is a process that won't start over a typo
    in a tuning parameter.
    """
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r is not an integer; using %s", name, raw, default)
        return default


CACHE_MAX_ENTRIES = _int_env("VFBQUERY_CACHE_MAX_ENTRIES",
                             DEFAULT_CACHE_MAX_ENTRIES)
CACHE_MAX_ROWS = _int_env("VFBQUERY_CACHE_MAX_ROWS", DEFAULT_CACHE_MAX_ROWS)


class ResultCache:
    """In-memory LRU cache with a TTL and a bound on both entries and rows.

    Runs in the single-threaded event loop so no locks are needed.
    """

    def __init__(self, ttl_seconds: int = 300,
                 max_entries: int = None, max_rows: int = None):
        # OrderedDict, not dict: eviction needs "least recently *used*", and a
        # plain dict can only give least recently *inserted*.
        # key -> (result, ts, weight, ttl); ttl is per entry (see put)
        self._store = collections.OrderedDict()
        self._ttl = ttl_seconds
        self._max_entries = (CACHE_MAX_ENTRIES if max_entries is None
                             else max_entries)
        self._max_rows = CACHE_MAX_ROWS if max_rows is None else max_rows
        self._rows = 0
        self._hits = 0
        self._evicted = 0

    @staticmethod
    def _weight(result):
        """Size of a result in list elements, floored at 1.

        The bulk of any payload here is a single list, and it is the only part
        that varies by orders of magnitude — so it is a good enough proxy for
        size without paying for a serialisation. Which *key* holds that list
        varies (``rows`` across the query endpoints, ``connections`` for
        ``/query_connectivity``), so this takes the longest top-level list
        rather than naming keys.

        Naming them is how this bound was first defeated: ``/query_connectivity``
        answers ``{"connections": [...], "warnings": [...], "count": n}`` with no
        ``rows`` key at all, and a real one (Tm1 -> T3 neuron at the default
        weight) carries ~12 000 connections. Weighed by name it counted 1, so a
        thousand of them read as 1 000 against the 100 000 ceiling while holding
        twelve million. Taking the longest list means the next endpoint to
        invent a key cannot repeat that.
        """
        if isinstance(result, list):
            return max(1, len(result))
        if isinstance(result, dict):
            longest = 0
            for value in result.values():
                if isinstance(value, list) and len(value) > longest:
                    longest = len(value)
            return max(1, longest)
        return 1

    def get(self, key: str):
        entry = self._store.get(key)
        if entry is None:
            return None
        result, ts, weight, ttl = entry
        if time.monotonic() - ts > ttl:
            self._drop(key)
            return None
        self._store.move_to_end(key)
        self._hits += 1
        return result

    def put(self, key: str, result, ttl=None):
        """Store *result*; *ttl* (seconds) overrides the cache's default for this entry."""
        self._drop(key)                 # replacing: don't double-count its rows
        weight = self._weight(result)
        self._store[key] = (result, time.monotonic(), weight,
                            self._ttl if ttl is None else ttl)
        self._rows += weight
        self._evict_to_fit()

    def _drop(self, key: str):
        entry = self._store.pop(key, None)
        if entry is not None:
            self._rows -= entry[2]

    def _evict_to_fit(self):
        # popitem(last=False) is the least recently used end; the entry just
        # written is at the other, so it is evicted last rather than first.
        #
        # Last, not never: a result whose own row count exceeds ``max_rows``
        # ends up alone in the store and is then dropped as well. That is
        # deliberate — the ceiling is a bound on memory, and an exemption for
        # one entry means it is not one. The cost is that such a result is
        # never cached (a permanent miss, not a wrong answer), which is why
        # ``max_rows`` sits four times ``RESULT_ROW_CAP``: no single result can
        # reach it in a sane configuration, and an insane one
        # shows up on /status as ``cache_evicted`` climbing against a flat hit
        # rate rather than as a silent memory ceiling nobody set.
        while self._store and (len(self._store) > self._max_entries
                               or self._rows > self._max_rows):
            key, entry = self._store.popitem(last=False)
            self._rows -= entry[2]
            self._evicted += 1

    def invalidate(self, key: str):
        """Forcibly drop an entry — used by handlers that honour
        force_refresh so a known-stale result is replaced rather than
        served from cache. No-op if the key isn't present."""
        self._drop(key)

    def evict_expired(self):
        now = time.monotonic()
        expired = [k for k, (_, ts, _w, ttl) in self._store.items()
                   if now - ts > ttl]
        for k in expired:
            self._drop(k)
        return len(expired)

    @property
    def size(self):
        return len(self._store)

    @property
    def rows(self):
        return self._rows

    @property
    def evicted(self):
        return self._evicted

    @property
    def hits(self):
        return self._hits


# ---------------------------------------------------------------------------
# Request coalescer — deduplicates concurrent identical queries so that
# only one worker executes each unique (endpoint, id, query_type).
# ---------------------------------------------------------------------------

class Overloaded(Exception):
    """Raised *into* coalesced waiters when the owner sheds instead of running.

    Shedding is the one path where the owner of a coalescer future returns
    without ever producing a result. Dropping the key is not enough: every
    request that already coalesced onto it is awaiting that future, and nothing
    will ever settle it, so those handlers never return. The hang is likeliest
    at exactly the wrong moment, because load-shedding implies concurrent
    identical traffic — which is what coalescing is for.

    Carrying the 503 as an exception lets waiters answer with the same 503 the
    owner sent rather than a 500 about an internal failure that did not happen.
    """

    def __init__(self, message, retry_after="5"):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


def _overloaded_response(exc):
    return web.json_response({"error": exc.message}, status=503,
                             headers={"Retry-After": exc.retry_after})


def _failure_response(message, exc, context, coalesced=False):
    """A 500 that describes the failure without shipping the traceback.

    Every handler here used to answer ``{"error": ..., "detail":
    traceback.format_exc()}``. Two problems with that. It puts absolute server
    paths, source lines and internal frame names in a body any client can read
    — free reconnaissance for anyone probing the service, and, more mundanely,
    the first workshop attendee to hit a 500 will paste the whole thing into a
    public chat window. And on the coalesced-waiter halves the formatted
    traceback was the *only* record: rendered into the response and never
    logged, so a failure a client saw left nothing behind on the server.

    So the split is: full traceback to the log, exception type and message to
    the client. The type and message are the part a caller can act on
    ("ClientConnectorError: Cannot connect to host solr:8983") — the frames
    only ever mattered to whoever can read the log anyway.

    ``coalesced`` marks the waiter half, which logs at WARNING rather than
    ERROR. The owner logs the same underlying failure at ERROR; a waiter
    logging at ERROR too would multiply one incident by however many requests
    happened to coalesce onto it.
    """
    (log.warning if coalesced else log.error)(
        "%s — FAILED%s\n%s",
        context, " (coalesced waiter)" if coalesced else "",
        traceback.format_exc(),
    )
    return web.json_response(
        {"error": message, "detail": "%s: %s" % (type(exc).__name__, exc)},
        status=500,
    )


async def _shed(coalescer, fut, cache_key, message, retry_after="5"):
    """Unregister the key, fail its future, and build the 503 to return.

    Order matters: remove first, so no fresh request can attach to a future
    that is about to be failed.
    """
    exc = Overloaded(message, retry_after)
    await coalescer.remove(cache_key)
    if not fut.done():
        fut.set_exception(exc)
        # Mark it retrieved. If nobody coalesced onto this key there is no
        # waiter to consume the exception, and asyncio would log a spurious
        # "Future exception was never retrieved" when it is collected.
        fut.exception()
    return _overloaded_response(exc)


def _abandon(coalescer, fut, cache_key):
    """Backstop for the coalescer contract: settle a future its owner left open.

    ``except Exception`` is not enough on its own. ``asyncio.CancelledError`` is
    a ``BaseException``, so an owner cancelled between ``get_or_create`` and the
    ``set_result`` used to return having neither removed the key nor settled the
    future. That is worse than the shed hang it resembles, because it never
    heals: the key stays registered for the life of the process and *every*
    later request for the same query parks on a future nobody will complete.

    Call it from ``finally``. On every path that settled normally the future is
    already done and this is a no-op.

    Deliberately synchronous. It runs while a ``CancelledError`` is propagating,
    where awaiting is exactly the thing that may not get a chance to finish; a
    dict pop on a single-threaded loop needs no await point, which is why
    :meth:`RequestCoalescer.discard` exists alongside ``remove``.
    """
    if fut.done():
        return
    coalescer.discard(cache_key)
    fut.set_exception(Overloaded("Request aborted, please retry", retry_after="1"))
    fut.exception()                     # see _shed: keeps asyncio quiet at GC


class RequestCoalescer:
    """When multiple requests arrive for the same query while it is
    already in-flight, they all await the same Future instead of each
    consuming a worker slot."""

    def __init__(self):
        self._in_flight: dict = {}      # key -> asyncio.Future
        self._lock = asyncio.Lock()
        self._coalesced = 0

    async def get_or_create(self, key: str):
        """Return *(future, is_owner)*.  The owner **must** eventually
        resolve or reject the future and call :meth:`remove`."""
        async with self._lock:
            if key in self._in_flight:
                self._coalesced += 1
                return self._in_flight[key], False
            fut = asyncio.get_event_loop().create_future()
            self._in_flight[key] = fut
            return fut, True

    async def remove(self, key: str):
        async with self._lock:
            self._in_flight.pop(key, None)

    def discard(self, key: str):
        """``remove`` without the await, for cleanup during cancellation.

        The lock guards a check-then-set in ``get_or_create``; this is a single
        pop, and the loop is single-threaded, so there is no window for it to
        interleave with anything. See :func:`_abandon` for why the await has to
        go.
        """
        self._in_flight.pop(key, None)

    @property
    def coalesced_total(self):
        return self._coalesced

    @property
    def in_flight_count(self):
        return len(self._in_flight)


# ---------------------------------------------------------------------------
# Queue tracker — keeps an atomic count of active + waiting requests so the
# /status endpoint and log lines can report backpressure.
# ---------------------------------------------------------------------------

class QueueTracker:
    """Lightweight counters for in-flight and waiting requests."""

    def __init__(self):
        self._active = 0
        self._waiting = 0
        self._total_served = 0
        self._lock = asyncio.Lock()

    async def enter_queue(self):
        async with self._lock:
            self._waiting += 1

    async def leave_queue_start_work(self):
        async with self._lock:
            self._waiting -= 1
            self._active += 1

    async def finish_work(self, started: bool = True):
        """Release whichever counter this request is holding.

        ``started=False`` means it never got a worker slot — cancelled while
        still queued on the semaphore, so ``leave_queue_start_work`` never ran
        and what it holds is a *waiting* slot, not an *active* one. Decrementing
        ``active`` there leaks ``waiting`` permanently and drives ``active``
        negative; once the leaked ``waiting`` reaches ``max_queue_depth`` the
        queue guard answers 503 to every request, on an idle server, until
        restart.
        """
        async with self._lock:
            if started:
                self._active -= 1
                self._total_served += 1
            else:
                self._waiting -= 1

    @property
    def snapshot(self):
        return {
            "active": self._active,
            "waiting": self._waiting,
            "total_served": self._total_served,
        }

# ---------------------------------------------------------------------------
# Security — path allowlist
# Only these paths are served; everything else gets an empty 404 so that
# vulnerability scanners learn nothing about the stack.
# ---------------------------------------------------------------------------

ALLOWED_PATHS = frozenset({
    "/", "/docs.json",
    "/get_term_info", "/run_query", "/health", "/status",
    "/resolve_entity", "/find_stocks",
    "/resolve_combination", "/find_combo_publications",
    "/list_connectome_datasets", "/query_connectivity",
    "/get_predicted_neurotransmitters", "/get_known_neurotransmitters",
    "/search", "/facets", "/xref", "/combine", "/get_hierarchy",
    "/catmaid",
    "/circuit_paths",   # served by circuit mode (circuit_api.py), routed to it by the ingress
    "/circuit_paths/terms",   # circuit mode too; under the same ingress prefix
})

#: Prefixes under which *dynamic* routes are allowed. Exact-match only would
#: 404 every /catmaid/{instance}/{command} path; anything under a prefix here
#: is passed to normal routing (unknown sub-paths still 404 via the router).
ALLOWED_PATH_PREFIXES = ("/catmaid/",)
# /facets belongs here because /search's four type parameters 400 with
# "did you mean" suggestions on an unrecognised name and point the caller at
# /facets for the full list — an allowlist that 404s the endpoint the error
# message names is a dead end by construction.
# NB /get_hierarchy_html is a registered route and is deliberately absent here,
# so it 404s for any client outside TRUSTED_NETWORKS. It is not a query — it is
# the pre-rendered HTML the geppetto site's ROI browser consumes, produced by
# the same worker /get_hierarchy uses. Publishing it would make one consumer's
# markup part of the API's compatibility surface for no gain, since the JSON
# carries the same tree. _warn_unreachable_routes() logs the divergence at
# startup so it stays visible instead of being rediscovered as a mystery 404.


# Trusted internal networks. Traffic from the Rancher/Canal pod network and
# loopback is in-cluster (the V3 cache, the frontend backend, the post-release
# warmup tool) -- never a vulnerability scanner -- so it must not be caught by
# the scanner-probe block. Override with TRUSTED_NETWORKS (comma-separated CIDRs).
def _load_trusted_networks():
    raw = os.environ.get("TRUSTED_NETWORKS", "10.42.0.0/16,127.0.0.0/8,::1/128")
    nets = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            log.warning("Ignoring invalid TRUSTED_NETWORKS entry: %s", token)
    return tuple(nets)


TRUSTED_NETWORKS = _load_trusted_networks()


def _is_trusted_remote(remote):
    """True if `remote` (request.remote) falls in a trusted internal network."""
    if not remote:
        return False
    try:
        ip = ipaddress.ip_address(remote)
    except ValueError:
        return False
    return any(ip in net for net in TRUSTED_NETWORKS)


def unreachable_routes(app):
    """Registered GET paths that ALLOWED_PATHS will 404 for external clients.

    The two lists are maintained by hand in different parts of this file, so
    they drift silently: a new route works from inside the cluster, passes any
    test run against localhost, and 404s in production. Returns the difference
    so it can be logged rather than discovered.
    """
    registered = set()
    for route in app.router.routes():
        path = getattr(route.resource, "canonical", None)
        if path and not path.startswith(ALLOWED_PATH_PREFIXES):
            registered.add(path)
    return sorted(registered - set(ALLOWED_PATHS))


def _warn_unreachable_routes(app):
    missing = unreachable_routes(app)
    if missing:
        log.warning(
            "Routes registered but not in ALLOWED_PATHS — these 404 for any "
            "client outside TRUSTED_NETWORKS: %s", ", ".join(missing))
    return missing


@web.middleware
async def security_middleware(request, handler):
    """Reject requests to unknown paths with a minimal 404.

    Trusted in-cluster traffic (TRUSTED_NETWORKS) bypasses the scanner-probe
    block and is passed to normal routing -- an unknown path still 404s via the
    router, but is not counted or logged as a probe.
    """
    if (request.path not in ALLOWED_PATHS
            and not request.path.startswith(ALLOWED_PATH_PREFIXES)
            and not _is_trusted_remote(request.remote)):
        probes = request.app.get("_scanner_probes")
        if probes is None:
            probes = {"count": 0}
            request.app["_scanner_probes"] = probes
        probes["count"] += 1
        count = probes["count"]
        # Log first occurrence per path, then every 100th to avoid flooding
        if count <= 10 or count % 100 == 0:
            log.warning(
                "Blocked probe #%d: %s %s from %s",
                count, request.method, request.path, request.remote,
            )
        return web.Response(status=404)
    return await handler(request)


# ---------------------------------------------------------------------------
# Query-type → VFBquery function mapping
#
# Every key that the V3 caching layer can send as `query_type` is listed
# here.  The value is the function name inside `vfbquery` that should be
# called with  (short_form, return_dataframe=False).
#
# If we ever add new queries to VFBquery we just add a row here and the
# server picks it up automatically on next restart.
# ---------------------------------------------------------------------------
QUERY_TYPE_MAP = {
    # Anatomical / hierarchy
    "PartsOf":                      "get_parts_of",
    "ComponentsOf":                 "get_components_of",
    "SubclassesOf":                 "get_subclasses_of",
    "SplitsTargeting":              "get_splits_targeting",
    "TargetNeurons":                "get_neurons_targeted_by_split",

    # Neurons in region
    "NeuronsPartHere":              "get_neurons_with_part_in",
    "NeuronsCapableOf":             "get_neurons_capable_of",
    "NeuronsSynaptic":              "get_neurons_with_synapses_in",
    "NeuronsPresynapticHere":       "get_neurons_with_presynaptic_terminals_in",
    "NeuronsPostsynapticHere":      "get_neurons_with_postsynaptic_terminals_in",
    "NeuronClassesFasciculatingHere": "get_neuron_classes_fasciculating_here",
    "TractsNervesInnervatingHere":  "get_tracts_nerves_innervating_here",
    "LineageClonesIn":              "get_lineage_clones_in",

    # Individual neuron queries
    "NeuronInputsTo":               "get_individual_neuron_inputs",

    # Connectivity
    "NeuronNeuronConnectivityQuery": "get_neuron_neuron_connectivity",
    "NeuronRegionConnectivityQuery": "get_neuron_region_connectivity",
    "DownstreamClassConnectivity":   "get_downstream_class_connectivity",
    "UpstreamClassConnectivity":     "get_upstream_class_connectivity",

    # Similarity / NBLAST
    "SimilarMorphologyTo":           "get_similar_neurons",
    "SimilarMorphologyToPartOf":     "get_similar_morphology_part_of",
    "SimilarMorphologyToPartOfexp":  "get_similar_morphology_part_of_exp",
    "SimilarMorphologyToNB":         "get_similar_morphology_nb",
    "SimilarMorphologyToNBexp":      "get_similar_morphology_nb_exp",
    "SimilarMorphologyToUserData":   "get_similar_morphology_userdata",

    # Images
    "ListAllAvailableImages":        "get_instances",
    "ImagesNeurons":                 "get_images_neurons",
    "ImagesThatDevelopFrom":         "get_images_that_develop_from",
    "epFrag":                        "get_expression_pattern_fragments",

    # Expression
    "AnatomyExpressedIn":            "get_expression_overlaps_here",
    "TransgeneExpressionHere":       "get_transgene_expression_here",

    # Transcriptomics
    "anatScRNAseqQuery":             "get_anatomy_scrnaseq",
    "clusterExpression":             "get_cluster_expression",
    "expressionCluster":             "get_expression_cluster",
    "scRNAdatasetData":              "get_scrnaseq_dataset_data",
    "ClustersInClustering":          "get_clusters_in_clustering",
    "SamplesInClustering":           "get_samples_in_clustering",
    "AssaysInClustering":            "get_assays_in_clustering",
    "ClusteringsWithSample":         "get_clusterings_with_sample",
    "ClusteringsInDataset":          "get_clusterings_in_dataset",
    "SamplesInDataset":              "get_samples_in_dataset",
    "AssaysInDataset":               "get_assays_in_dataset",
    "ScRNAseqSamplesFrom":           "get_scrnaseq_samples_from",
    "ScRNAseqClustersFrom":          "get_scrnaseq_clusters_from",
    "BulkRNAseqSampleExpression":    "get_bulk_rnaseq_sample_expression",
    "BulkRNAseqSamplesExpressing":   "get_bulk_rnaseq_samples_expressing",
    "BulkRNAseqSamplesOfDriver":     "get_bulk_rnaseq_samples_of_driver",
    "anatBulkRNAseqQuery":           "get_anatomy_bulk_rnaseq",
    "BulkRNAseqSamplesInDataset":    "get_bulk_rnaseq_samples_in_dataset",

    # Templates / datasets
    "PaintedDomains":                "get_painted_domains",
    "TemplateROIBrowser":            "get_template_roi_tree",
    "DatasetImages":                 "get_dataset_images",
    "AllAlignedImages":              "get_all_aligned_images",
    "AlignedDatasets":               "get_aligned_datasets",
    "AllDatasets":                   "get_all_datasets",

    # Publications
    "TermsForPub":                   "get_terms_for_pub",

    # FlyBase integration
    "FindStocks":                    "get_flybase_stocks",
    "FindComboPublications":         "get_flybase_combo_pubs",
}


# ---------------------------------------------------------------------------
# Worker process — runs in its own process via ProcessPoolExecutor so the
# GIL in the main event-loop process is never blocked.
# ---------------------------------------------------------------------------

#: Address-space ceiling per worker process, in MiB (``RLIMIT_AS``). 0 disables
#: it. A worker over the ceiling gets ``MemoryError`` in the request that
#: asked for too much, which fails that one request. Without it, one runaway
#: query grows until the container hits its memory limit, and the kernel kills
#: the whole pod with every worker's work in it (14 Dec 2026: class
#: connectivity on "interneuron"). Idle workers measured about 3 GiB of
#: address space for 0.8 GiB resident, so the default leaves about 9 GiB of
#: real headroom per request.
DEFAULT_WORKER_MEMORY_LIMIT_MB = 12288


def _worker_memory_limit_bytes(value=None):
    """The ``RLIMIT_AS`` to apply to a worker, in bytes, or ``None`` for none.

    *value* defaults to ``VFBQUERY_WORKER_MEMORY_LIMIT_MB``. Anything that is
    not a positive whole number of MiB means "no limit", so a typo in the
    environment cannot cripple every worker.
    """
    if value is None:
        value = os.getenv("VFBQUERY_WORKER_MEMORY_LIMIT_MB",
                          str(DEFAULT_WORKER_MEMORY_LIMIT_MB))
    try:
        mib = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return mib * 1024 * 1024 if mib > 0 else None


def _apply_worker_memory_limit():
    """Set the worker's address-space ceiling; never fails the worker."""
    limit = _worker_memory_limit_bytes()
    if limit is None:
        return
    try:
        import resource
        _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    except Exception as e:  # pragma: no cover - platform without RLIMIT_AS
        log.warning("Could not set worker memory limit: %s", e)


def _init_worker():
    """Import vfbquery once per worker process."""
    global _vfb
    _apply_worker_memory_limit()
    # Disable caching print spam in worker processes
    import io, contextlib
    with contextlib.redirect_stdout(io.StringIO()):
        import vfbquery as _vfb


def _run_term_info(short_form, force_refresh=False):
    """Execute get_term_info in a worker process. Returns JSON-serialisable dict.

    ``force_refresh`` is forwarded to ``get_term_info`` so the underlying
    ``@with_solr_cache('term_info')`` entry is recomputed and rewritten rather
    than served stale.
    """
    result = _vfb.get_term_info(short_form, force_refresh=force_refresh)
    return _convert_numpy_types(result)


def _run_query(short_form, func_name, force_refresh=False, offset=0, limit=0):
    """Execute a named query function in a worker process. Returns JSON-serialisable dict.

    ``force_refresh`` is propagated to the underlying ``vfb_queries`` function
    only when that function declares it in its signature (e.g. anything
    decorated with ``@with_solr_cache``). The same introspection pattern is
    used elsewhere — see ``vfb_queries.fill_query_results`` for the original.
    """
    fn = getattr(_vfb, func_name)
    base_kwargs = {"return_dataframe": False}
    if func_name in PAGED_QUERY_FUNCS:
        base_kwargs["offset"] = offset
        if limit and limit > 0:
            base_kwargs["limit"] = limit
        elif func_name in DEFAULT_PAGE_FUNCS:
            base_kwargs["limit"] = RESULT_ROW_CAP or -1
        else:
            base_kwargs["limit"] = -1

    # Defensive force_refresh forwarding.
    #
    # Earlier attempts (v1.12.9, v1.12.10) used inspect.signature() to decide
    # whether the target accepted force_refresh, but neither shape works
    # reliably:
    #   - Without @functools.wraps, signature() reports `(*args, **kwargs)`
    #     and we needed a VAR_KEYWORD check.
    #   - With @functools.wraps (added in v1.12.10), signature() reports the
    #     *inner* function's parameters, hiding the wrapper's **kwargs.
    # In both cases the wrapper still accepts force_refresh at the call
    # level — but introspection can't see that. Stop introspecting; just
    # try the call, and on TypeError fall back to the version without
    # force_refresh. The wrapper pops the flag before delegating, so no
    # inner function ever gets force_refresh as an unexpected kwarg.
    def _call(extra=None):
        kw = {**base_kwargs, **(extra or {})}
        def _invoke(kwargs):
            if func_name == "get_all_datasets":
                return fn(**kwargs)
            return fn(short_form, **kwargs)
        try:
            return _invoke(kw)
        except TypeError as e:
            # Belt-and-braces: a target that does not declare offset/limit (e.g.
            # a cached wrapper not yet updated) must not 500 -- drop the paging
            # kwargs and retry once. Real paging targets never hit this.
            msg = str(e)
            if ("offset" in msg or "limit" in msg) and ("offset" in kw or "limit" in kw):
                stripped = {k: v for k, v in kw.items() if k not in ("offset", "limit")}
                log.warning("_run_query: %s does not accept paging kwargs (%s); retrying without offset/limit.", func_name, e)
                return _invoke(stripped)
            raise

    if force_refresh:
        try:
            result = _call({"force_refresh": True})
        except TypeError as e:
            # Target function didn't accept force_refresh after all.
            # Log and retry without — better to serve a cached value than
            # to error.
            log.warning(
                "_run_query: %s did not accept force_refresh (%s); "
                "retrying without it. SOLR cache may not be invalidated.",
                func_name, e,
            )
            result = _call()
    else:
        result = _call()

    # Convert numpy types to Python types for JSON serialization
    return _convert_numpy_types(result)


def _run_resolve_entity(name_or_id):
    """Execute resolve_entity in a worker process."""
    query = _rewrite_resolve_entity_query(name_or_id)
    return _vfb.resolve_entity(query)


def _run_find_stocks(feature_id, collection_filter):
    """Execute find_stocks in a worker process."""
    return _vfb.find_stocks(feature_id, collection_filter=collection_filter)


def _run_resolve_combination(name_or_id):
    """Execute resolve_combination in a worker process."""
    query = _rewrite_resolve_combination_query(name_or_id)
    return _vfb.resolve_combination(query)


def _run_find_combo_publications(fbco_id):
    """Execute find_combo_publications in a worker process."""
    return _vfb.find_combo_publications(fbco_id)


def _run_list_connectome_datasets():
    """Execute list_connectome_datasets in a worker process."""
    return _vfb.list_connectome_datasets()


def _run_query_connectivity(upstream_type, downstream_type, weight,
                            group_by_class, exclude_dbs, force_refresh=False):
    """Execute query_connectivity in a worker process."""
    return _vfb.query_connectivity(
        upstream_type=upstream_type,
        downstream_type=downstream_type,
        weight=weight,
        group_by_class=group_by_class,
        exclude_dbs=exclude_dbs,
        force_refresh=force_refresh,
    )


def _run_get_predicted_neurotransmitters(neuron_type, aggregate, split_by_dataset,
                                         exclude_dbs, min_confidence,
                                         force_refresh=False):
    """Execute get_predicted_neurotransmitters in a worker process."""
    return _vfb.get_predicted_neurotransmitters(
        neuron_type=neuron_type,
        aggregate=aggregate,
        split_by_dataset=split_by_dataset,
        exclude_dbs=exclude_dbs,
        min_confidence=min_confidence,
        force_refresh=force_refresh,
    )


def _run_get_known_neurotransmitters(neuron_type, force_refresh=False):
    """Execute get_known_neurotransmitters in a worker process."""
    return _vfb.get_known_neurotransmitters(
        neuron_type=neuron_type,
        force_refresh=force_refresh,
    )


# ---------------------------------------------------------------------------
# Graph post-processing — mapping from query function name to graph converter
# ---------------------------------------------------------------------------

_GRAPH_CONVERTERS = {
    "get_neuron_neuron_connectivity": "graph_from_neuron_neuron",
    "get_neuron_region_connectivity": "graph_from_neuron_region",
    "get_downstream_class_connectivity": "graph_from_downstream_class",
    "get_upstream_class_connectivity": "graph_from_upstream_class",
}


def _maybe_add_graph(result, func_name, short_form):
    """Add a graph representation to *result* if the query type supports it.

    Returns a shallow copy with the ``graph`` key added, so the original
    cached dict is never mutated.
    """
    converter_name = _GRAPH_CONVERTERS.get(func_name)
    if not converter_name or not isinstance(result, dict):
        return result

    try:
        from . import graph_builder
        converter = getattr(graph_builder, converter_name)
        rows = result.get("rows", [])
        if not rows:
            return result
        graph = converter(rows, short_form, short_form)
        if graph is not None:
            result = dict(result)  # shallow copy to avoid mutating cache
            result["graph"] = graph
    except Exception as exc:
        log.warning("Graph generation failed for %s(%s): %s", func_name, short_form, exc)
    return result


def _convert_numpy_types(obj):
    """Recursively convert numpy types to Python types for JSON serialization."""
    if isinstance(obj, dict):
        return {k: _convert_numpy_types(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_convert_numpy_types(item) for item in obj]
    elif isinstance(obj, np.integer):
        return int(obj)
    elif isinstance(obj, np.floating):
        return float(obj)
    elif isinstance(obj, np.ndarray):
        return obj.tolist()
    else:
        return obj


def _parse_resolver_query(query):
    """Normalise a resolver query parameter."""
    normalized = (query or "").strip()
    if not normalized:
        raise ValueError("Missing required parameter: query")
    return normalized


def _canonicalize_flybase_feature_id(feature_id):
    """Return canonical FlyBase casing for a supported feature ID."""
    match = re.match(r"^FB(gn|al|ti|st|co)(\d+)$", feature_id or "", re.IGNORECASE)
    if not match:
        return feature_id
    return f"FB{match.group(1).lower()}{match.group(2)}"


def _canonicalize_fbco_id(fbco_id):
    """Return canonical FlyBase casing for an FBco ID."""
    match = re.match(r"^FBco(\d+)$", fbco_id or "", re.IGNORECASE)
    if not match:
        return fbco_id
    return f"FBco{match.group(1)}"


def _preferred_term_info_query(term_info):
    """Pick a stable name/label from VFB term_info."""
    if not isinstance(term_info, dict):
        return None

    candidate = (term_info.get("Name") or "").strip()
    if candidate:
        return candidate

    meta = term_info.get("Meta")
    if isinstance(meta, dict):
        for key in ("Symbol", "Name"):
            candidate = (meta.get(key) or "").strip()
            if candidate:
                match = re.match(r"^\[(.+)\]\([^)]+\)$", candidate)
                return match.group(1) if match else candidate

    return None


def _rewrite_resolve_entity_query(name_or_id):
    """Rewrite a FlyBase feature ID to a preferred VFB term name when available."""
    query = _parse_resolver_query(name_or_id)
    if not _FLYBASE_FEATURE_ID_RE.match(query):
        return query

    canonical_id = _canonicalize_flybase_feature_id(query)
    term_info = _vfb.get_term_info(canonical_id, preview=False)
    return _preferred_term_info_query(term_info) or canonical_id


def _rewrite_resolve_combination_query(name_or_id):
    """Rewrite an FBco ID to a preferred VFB term name when available."""
    query = _parse_resolver_query(name_or_id)
    if not _FBCO_ID_RE.match(query):
        return query

    canonical_id = _canonicalize_fbco_id(query)
    term_info = _vfb.get_term_info(canonical_id, preview=False)
    return _preferred_term_info_query(term_info) or canonical_id


# ---------------------------------------------------------------------------
# HTTP handlers
# ---------------------------------------------------------------------------

#: Query-string keys /get_term_info reads.
_TERM_INFO_PARAMS = frozenset({"id", "force_refresh"})


async def handle_get_term_info(request):
    """GET /get_term_info?id=<short_form>&force_refresh=false"""
    short_form = request.query.get("id")
    if not short_form:
        return web.json_response(
            {"error": "Missing required parameter: id"}, status=400
        )

    force_refresh = _force_refresh_requested(request)

    warnings = _unknown_param_warnings(request, _TERM_INFO_PARAMS)
    for warn in (_flag_warning(request, "force_refresh"),
                 _force_refresh_header_warning(request)):
        if warn:
            warnings.append(warn)

    def finish(result):
        return web.json_response(_with_warnings(result, warnings),
                                 headers=_term_info_edge_headers(result))

    rcache = request.app["result_cache"]
    coalescer = request.app["coalescer"]
    key = f"term_info:{short_form}"
    budget = _compute_budget(request)

    # ---- L1: in-memory result cache ----
    # force_refresh=true skips the cache read AND drops any stale entry so the
    # recomputed result replaces it; it is also propagated to get_term_info so
    # the underlying SOLR term_info cache entry is rewritten.
    if force_refresh:
        rcache.invalidate(key)
        log.info("get_term_info id=%s — force_refresh: cache invalidated", short_form)
    else:
        cached = rcache.get(key)
        if cached is not None:
            log.info("get_term_info id=%s — cache hit", short_form)
            return finish(cached)

    # ---- Coalescing: piggyback on identical in-flight query ----
    fut, is_owner = await coalescer.get_or_create(key)
    if not is_owner:
        log.info("get_term_info id=%s — coalesced", short_form)
        try:
            return finish(await _shielded(fut, budget))
        except asyncio.TimeoutError:
            return _computing_response(key, budget)
        except Overloaded as exc:
            return _overloaded_response(exc)
        except Exception as exc:
            return _failure_response(
                f"Query failed for id={short_form}", exc,
                f"get_term_info id={short_form}", coalesced=True,
            )

    # ---- Queue depth guard ----
    tracker = request.app["tracker"]
    max_queue = request.app.get("max_queue_depth")
    if max_queue:
        snap = tracker.snapshot
        if snap["waiting"] >= max_queue:
            log.warning(
                "get_term_info id=%s — rejected (queue full: waiting=%d >= %d)",
                short_form, snap["waiting"], max_queue,
            )
            return await _shed(coalescer, fut, key,
                               "Server overloaded, please retry later",
                               retry_after="30")

    # ---- Enter the bounded worker queue ----
    snap = tracker.snapshot
    log.info(
        "get_term_info id=%s — queued  (active=%d waiting=%d)",
        short_form, snap["active"], snap["waiting"],
    )
    task = _spawn_compute(
        request.app, coalescer, tracker, fut, key,
        _run_term_info, (short_form, force_refresh),
        # Stored uncapped, as it always was: a term info blob is one term, not a
        # row set, and _cap_result_rows would have nothing to trim anyway.
        store=lambda result: result,
        log_label=f"get_term_info id={short_form}",
    )
    try:
        return finish(await _shielded(task, budget))
    except asyncio.TimeoutError:
        return _computing_response(key, budget)
    except Overloaded as exc:
        return _overloaded_response(exc)
    except Exception as exc:
        return _failure_response(
            f"Query failed for id={short_form}", exc,
            f"get_term_info id={short_form}",
        )


# Query functions that accept offset/limit paging (id ASC pages, <=10000 rows).
PAGED_QUERY_FUNCS = {
    "get_all_aligned_images",
    "get_images_neurons",
    "get_neurons_with_part_in",
    "get_neurons_with_synapses_in",
    "get_neurons_with_presynaptic_terminals_in",
    "get_neurons_with_postsynaptic_terminals_in",
    "get_components_of",
    "get_parts_of",
    "get_subclasses_of",
    "get_neuron_classes_fasciculating_here",
    "get_tracts_nerves_innervating_here",
    "get_lineage_clones_in",
    "get_images_that_develop_from",
    "get_neurons_capable_of",
    "get_expression_pattern_fragments",
    "get_instances",
    # Class connectivity pages through the release's table (vfbquery.class_connectivity_table): neuron is ~9 M rows.
    "get_downstream_class_connectivity",
    "get_upstream_class_connectivity",
}

#: Paged functions whose answer can run to millions of rows: a request without a limit gets one page of
#: RESULT_ROW_CAP rows (``count`` says how many there are) instead of the whole answer being built in a worker.
DEFAULT_PAGE_FUNCS = {
    "get_downstream_class_connectivity",
    "get_upstream_class_connectivity",
}

# Hard safety cap on rows returned to the client for ANY query. Broad terms
# make many queries huge or unbounded (e.g. AllAlignedImages ~528k, and
# ListAllAvailableImages / connectivity / SubclassesOf on high-level classes
# return -1/"unresolved" counts = potentially millions). Returning those in one
# response is what caused the 430MB serialise-on-the-event-loop + websocket
# broken-pipe blowup. We always bound the payload here, keep the true total in
# "count", and flag "capped" so the UI can show "first N - refine". Override the
# cap with VFBQUERY_RESULT_ROW_CAP (default 25000; 0 disables). A malformed
# value falls back to the same default an unset one gets — a typo in a k8s env
# block should not quietly hand the deploy a different ceiling.
DEFAULT_RESULT_ROW_CAP = 25000
RESULT_ROW_CAP = _int_env("VFBQUERY_RESULT_ROW_CAP", DEFAULT_RESULT_ROW_CAP)

#: Response keys that carry the bulk list of a payload. ``rows`` is the
#: convention across the query endpoints; ``/query_connectivity`` predates it
#: and answers under ``connections``. The client's ``_ROW_KEYS`` is this same
#: list read from the other end, and the two must agree.
PAYLOAD_LIST_KEYS = ("rows", "connections")


class BadParam(ValueError):
    """A query parameter the caller can see and fix — surfaces as a 400.

    Raised by :func:`_query_int` and caught by the handler, which decides the
    response *shape* (JSON for the API endpoints, plain text for
    ``/get_hierarchy_html``). The message is already caller-facing, so a handler
    only has to wrap it — it never has to compose one.
    """


def _query_int(request, name, default, minimum=None, maximum=None):
    """Read an integer query parameter, or raise :class:`BadParam`.

    The distinction from ``_int_param`` inside :func:`handle_run_query` is
    deliberate and not an oversight: paging hints (``offset``, ``limit``) fall
    back to a default because a bad one still has an obviously right answer,
    whereas ``weight`` and ``max_depth`` change *what is asked*, so silently
    substituting 5 or 1 would answer a question the caller did not put. A bare
    ``int()`` here used to escape as a 500 — an unhandled exception reads as a
    server fault when the fault is in the request.
    """
    raw = request.query.get(name)
    # Blank is treated as absent, not as a malformed number: `?weight=` is a
    # caller whose URL builder had an unset variable, and the documented default
    # is the right answer for that. Whitespace-only counts as blank because
    # ``int()`` strips surrounding whitespace anyway, so " 5 " and "" should not
    # disagree about which characters matter.
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise BadParam("%s must be an integer (got %r)" % (name, raw))
    if minimum is not None and value < minimum:
        raise BadParam("%s must be at least %d (got %d)" % (name, minimum, value))
    if maximum is not None and value > maximum:
        raise BadParam("%s must be at most %d (got %d)" % (name, maximum, value))
    return value


def _query_float(request, name, default, minimum=None, maximum=None):
    """Read a float query parameter, or raise :class:`BadParam`.

    The float analogue of :func:`_query_int` — used for ``min_confidence``,
    where a bad value changes what is asked and so is rejected rather than
    silently defaulted. Blank is treated as absent.
    """
    raw = request.query.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise BadParam("%s must be a number (got %r)" % (name, raw))
    if minimum is not None and value < minimum:
        raise BadParam("%s must be at least %s (got %s)" % (name, minimum, value))
    if maximum is not None and value > maximum:
        raise BadParam("%s must be at most %s (got %s)" % (name, maximum, value))
    return value


#: Spellings of "yes" accepted for a boolean query parameter, matching what the
#: existing ``force_refresh`` parsing already accepts across this module.
_TRUE_VALUES = ("true", "1", "yes", "on")


def _query_flag(request, name, default=False):
    """Read a boolean query parameter.

    Anything that is not a recognised "yes" is false — including a malformed
    value. Unlike an integer, a flag has no wrong answer worth a 400: the whole
    space is two values, both benign, and the fallback (feature off) is the
    behaviour the caller would have got by not passing it at all.
    """
    raw = request.query.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in _TRUE_VALUES


#: Header spelling of ``force_refresh``. The v3-cached nginx layer in front of
#: this service already defines ``X-Force-Refresh: true|1|yes|on`` (from a
#: whitelisted IP) as "bypass the edge cache and overwrite the canonical slot
#: with a fresh upstream response". Until this service honoured it too, that
#: header refreshed the edge from an *unrefreshed* upstream — and the obvious
#: workaround, appending ``&force_refresh=true``, changes ``$request_uri`` and
#: therefore the nginx cache key, so it writes a different slot and can never
#: heal the canonical one. Accepting the header here closes that seam: one
#: request refreshes both layers, at the URL users actually call.
_FORCE_REFRESH_HEADER = "X-Force-Refresh"

#: ``X-Force-Refresh-Scope: edge`` beside the refresh header means "replace the
#: edge copy with the answer this service already holds". The edge reads only
#: ``X-Force-Refresh``, so it still bypasses and overwrites its slot; this
#: service answers from its caches instead of recomputing. Without it the only
#: request that replaces an edge copy is one that recomputes here, so an answer
#: slower than the compute budget (a 503 ``computing``, which the edge does not
#: store) could never reach the edge, and each further edge replica or URL
#: spelling of the same question cost a full recompute.
_FORCE_REFRESH_SCOPE_HEADER = "X-Force-Refresh-Scope"


def _force_refresh_requested(request):
    """True when this request asks this service for a refresh, by query param or header.

    Either spelling is sufficient; neither overrides the other. The header is
    not a request to this service when its scope is ``edge``.
    """
    if _query_flag(request, "force_refresh"):
        return True
    raw = request.headers.get(_FORCE_REFRESH_HEADER)
    if raw is None:
        return False
    scope = request.headers.get(_FORCE_REFRESH_SCOPE_HEADER)
    if scope is not None and str(scope).strip().lower() == "edge":
        return False
    return str(raw).strip().lower() in _TRUE_VALUES


def _force_refresh_header_warning(request):
    """Warn about an ``X-Force-Refresh`` value that is neither a yes nor a no."""
    raw = request.headers.get(_FORCE_REFRESH_HEADER)
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value in _TRUE_VALUES or value in _FALSE_VALUES:
        return None
    return ("%s: %r is not a recognised boolean and was read as false; use %s"
            % (_FORCE_REFRESH_HEADER, str(raw), " / ".join(_TRUE_VALUES)))


#: Spellings of "no" a caller might reasonably write for a flag. Everything
#: outside these two sets is neither yes nor no — it is a typo, and
#: :func:`_flag_warning` says so instead of quietly meaning "no".
_FALSE_VALUES = ("false", "0", "no", "off", "")


def _flag_warning(request, name):
    """Warn about a flag whose value is neither a yes nor a no, else ``None``.

    ``_query_flag`` treats anything unrecognised as false, which is the right
    *behaviour* — there is no third state to fall back to — but it is the wrong
    thing to do in silence. ``include_graph=y`` and ``force_refresh=T`` read as
    obviously affirmative to the person who typed them and mean "off" here, and
    the response looks exactly like one where the flag was never passed.
    """
    raw = request.query.get(name)
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value in _TRUE_VALUES or value in _FALSE_VALUES:
        return None
    return ("%s=%r is not a recognised boolean and was read as false; use %s"
            % (name, str(raw), " / ".join(_TRUE_VALUES)))


def _suggest(name, known, cutoff=0.6, n=2):
    """Closest matches for ``name`` among ``known``, best first."""
    import difflib
    return difflib.get_close_matches(str(name).lower(),
                                     sorted({str(k).lower() for k in known}),
                                     n=n, cutoff=cutoff)


def _unknown_param_warnings(request, known):
    """Warnings for query-string keys the handler does not read.

    An ignored parameter is the quietest way an API can be wrong: the caller
    gets a 200 that looks like an answer to the question they asked, and the
    only clue that ``filter_type=Neuron`` should have been ``filter_types`` is
    that the results are not filtered — which is indistinguishable from a
    filter that matched everything. Naming the key back at them, with the near
    miss where there is one, turns a wrong answer into a fixable one.

    A warning rather than a 400 on purpose: rejecting unknown keys outright
    would break every caller who appends a cache-buster or an analytics tag,
    and this service already has clients in the wild.
    """
    if not known:
        return []
    seen, out = set(), []
    for key in request.query.keys():
        if key in known or key in seen:
            continue
        seen.add(key)
        close = _suggest(key, known)
        if close:
            out.append("Ignored unrecognised parameter %r (did you mean %s?)"
                       % (key, ", ".join(repr(c) for c in close)))
        else:
            out.append("Ignored unrecognised parameter %r" % (key,))
    return out


def _with_warnings(result, warnings):
    """Append *warnings* to a result's ``warnings`` list, without mutating it.

    The copy is not defensive style, it is required: results are shared out of
    the cache by reference, so appending in place would attach one request's
    warnings to every later request that hits the same key.
    """
    if not warnings or not isinstance(result, dict):
        return result
    merged = dict(result)
    merged["warnings"] = list(merged.get("warnings") or []) + list(warnings)
    return merged


def _cap_result_rows(result, cap=None):
    """Bound a result dict's bulk list to `cap` entries; no-op for anything else.

    ``connections`` is capped on the same terms as ``rows``: the blowup this
    guards against is the size of the serialised response, and
    ``/query_connectivity`` is capable of the largest payloads the service has.
    """
    if cap is None:
        cap = RESULT_ROW_CAP
    if not cap or not isinstance(result, dict):
        return result

    # Cap *every* over-cap key, not just the first one found. The earlier
    # `break`/`else` stopped at the first, which is fine while a payload
    # carries one bulk list — but the whole reason this function takes a tuple
    # of keys is that it cannot assume so, and a payload with both `rows` and
    # `connections` over cap would have gone out with one of them uncapped,
    # defeating the response-size bound this exists to enforce.
    oversized = [key for key in PAYLOAD_LIST_KEYS
                 if isinstance(result.get(key), list) and len(result[key]) > cap]
    if not oversized:
        return result

    capped = dict(result)
    for key in oversized:
        capped[key] = result[key][:cap]

    # `count` can only describe one list, so it describes the payload's primary
    # one: the first PAYLOAD_LIST_KEYS entry actually present. That is `rows`
    # wherever both appear, and is exactly the old behaviour for the
    # single-list payloads that are all this has ever seen in practice.
    primary = next((key for key in PAYLOAD_LIST_KEYS
                    if isinstance(result.get(key), list)), None)
    total = result.get("count")
    if primary is not None and (
            not isinstance(total, (int, float)) or total < len(result[primary])):
        total = len(result[primary])
    if total is not None:
        capped["count"] = total
    capped["limit"] = cap
    capped["capped"] = True
    return capped


# Ceiling for GENERIC (non-AllAlignedImages) paging. Non-paged query functions
# already return their full row set (they run with the default limit=-1); we
# cache that full set once and hand back the requested page slice, so any query
# whose count exceeds one page can be walked to completion by the client. Beyond
# this ceiling the full set is too large to hold/serve, so we truncate + flag.
# AllAlignedImages keeps its dedicated id-index paging (it is far bigger than
# this) and is excluded via PAGED_QUERY_FUNCS.
try:
    PAGING_CEILING = int(os.getenv("VFBQUERY_PAGING_CEILING", "50000") or "50000")
except ValueError:
    PAGING_CEILING = 50000


def _prepare_full_for_cache(result):
    """Cache the FULL processed row set for generic paging; truncate if huge.

    Non-paged functions return every row, so the cached full set lets the
    handler serve any offset slice without recompute. If the set exceeds the
    ceiling we keep the first PAGING_CEILING rows and flag ``truncated`` so the
    slicer reports the true total and stops cleanly.
    """
    if not isinstance(result, dict):
        return result
    rows = result.get("rows")
    if not isinstance(rows, list) or len(rows) <= PAGING_CEILING:
        return result
    total = result.get("count")
    if not isinstance(total, (int, float)) or total < len(rows):
        total = len(rows)
    trunc = dict(result)
    trunc["rows"] = rows[:PAGING_CEILING]
    trunc["count"] = total
    trunc["truncated"] = True
    return trunc


def _slice_page(result, offset=0, page_size=None):
    """Return the [offset, offset+page_size) slice of a cached full result.

    The authoritative total is ``len(rows)`` of the cached full set — so the
    count the client shows always matches the rows it can actually load. Only a
    ceiling-truncated result keeps its stored (larger, true) count.
    """
    page_size = page_size if (page_size and page_size > 0) else RESULT_ROW_CAP
    if not isinstance(result, dict):
        return result
    rows = result.get("rows")
    if not isinstance(rows, list):
        return result
    if result.get("truncated") and isinstance(result.get("count"), (int, float)):
        total = result["count"]
    else:
        total = len(rows)
    page_rows = rows[offset:offset + page_size]
    page = dict(result)
    page["rows"] = page_rows
    page["count"] = total
    page["offset"] = offset
    page["limit"] = page_size
    page["capped"] = (offset + len(page_rows)) < len(rows) or len(rows) < total
    return page


#: Edge-cache lifetime, in seconds, for a result flagged as an underestimate
#: (see ``vfbquery.solr_result_cache.PARTIAL_RESULT_KEY``). Long enough that a
#: burst of visitors shares one computation, short enough that the corrected
#: numbers replace it the same morning rather than next month.
PARTIAL_RESULT_EDGE_TTL = int(os.getenv("VFBQUERY_PARTIAL_EDGE_TTL", "600") or "600")

#: Same string as ``solr_result_cache.PARTIAL_RESULT_KEY``, repeated here
#: rather than imported so this module stays free of pysolr at import time.
PARTIAL_RESULT_KEY = "partial"


def result_is_partial(result):
    """True for a dict result the query function flagged as an underestimate."""
    return isinstance(result, dict) and bool(result.get(PARTIAL_RESULT_KEY))


def _result_is_empty(result):
    """True for a dict result with no rows to show.

    ``count`` is the authority when present (a paged slice past the end has
    no rows but a positive count and is not empty); otherwise an empty
    ``rows`` list decides.
    """
    if not isinstance(result, dict):
        return False
    count = result.get("count")
    if isinstance(count, (int, float)) and not isinstance(count, bool):
        return count == 0
    rows = result.get("rows")
    return isinstance(rows, list) and not rows


def _edge_cache_headers(result):
    """Headers telling the v3-cached nginx layer how long to keep *result*.

    That layer ignores ``Cache-Control`` and ``Expires`` (``proxy_ignore_headers``
    in owl_cache's nginx.conf.template) but honours nginx's own
    ``X-Accel-Expires``, so this is the one lever the origin has over the
    edge without an nginx change.

    - An **empty** result (``count`` 0) is never stored at the edge. A true
      zero costs one origin hit per visitor, answered from the Solr result
      cache in milliseconds; a false zero — the origin momentarily unable to
      compute (gamma Kenyon cell, 2026-09-04) — would otherwise be served as
      "There is no data to display" for ``CACHE_STALE_TIME`` (a month) to
      everyone.
    - A **partial** result (flagged by the query function as an
      underestimate) is kept for :data:`PARTIAL_RESULT_EDGE_TTL` seconds.
    - Anything else gets no header and the edge's default lifetime.

    ``Cache-Control`` is set alongside for any intermediary that does honour
    it (browsers, a future edge that stops ignoring it).
    """
    if result_is_partial(result):
        ttl = PARTIAL_RESULT_EDGE_TTL
        return {"X-Accel-Expires": str(ttl),
                "Cache-Control": "max-age=%d" % ttl}
    if _result_is_empty(result):
        return {"X-Accel-Expires": "0", "Cache-Control": "no-store"}
    return {}


def _term_info_is_pending(result):
    """True when a term info has at least one query preview that is not resolved yet."""
    from .solr_result_cache import preview_is_resolved
    if not isinstance(result, dict):
        return False
    queries = result.get("Queries")
    if not isinstance(queries, list):
        return False
    return not all(preview_is_resolved(q) for q in queries if isinstance(q, dict))


def _term_info_edge_headers(result):
    """Headers telling the v3-cached edge not to keep a term info with pending previews.

    A cold ``get_term_info`` answers at once with every query preview pending
    (``count`` -1) and fills them in the background, so the same URL is complete
    seconds to minutes later. ``_edge_cache_headers`` only ever ran on
    ``/run_query``, so the edge kept that pending answer for its full lifetime
    (7 days fresh, then served stale) and nothing replaced it. ``X-Accel-Expires:
    0`` stops the edge storing it: a miss is not stored and the next visitor asks
    again (answered from the in-memory cache, then from the complete entry), and
    a refresh or background update leaves the copy the edge already has.
    """
    if _term_info_is_pending(result):
        return {"X-Accel-Expires": "0", "Cache-Control": "no-store"}
    return {}


#: How long the in-memory cache keeps a term info whose previews are pending.
#: The background fill runs in a worker process and cannot replace the
#: in-memory copy when it finishes, so at the full cache TTL (300 s) a pod went
#: on serving "pending" for up to five minutes after the complete answer was in
#: Solr, and an edge-only refresh in that window copied the pending answer. A
#: few seconds still lets a burst of identical requests (a page loading, a
#: crawler) share one answer.
PENDING_TERM_INFO_MEMORY_TTL = _int_env("VFBQUERY_PENDING_TERM_INFO_TTL", 15)


def _memory_ttl(cache_key, result):
    """Per-entry in-memory TTL for *result*, or None for the cache default."""
    if str(cache_key).startswith("term_info:") and _term_info_is_pending(result):
        return PENDING_TERM_INFO_MEMORY_TTL
    return None


def _page_out(result, func_name, offset=0, page_size=None):
    """Finalise a result for sending: AllAlignedImages is already a single
    server page (just bound it); everything else is sliced from its full set."""
    if func_name in PAGED_QUERY_FUNCS:
        return _cap_result_rows(result)
    return _slice_page(result, offset, page_size)


#: Query-string keys /run_query reads. `query`, `type` and `max_depth` are the
#: near misses this catches.
_RUN_QUERY_PARAMS = frozenset({
    "id", "query_type", "include_graph", "force_refresh", "offset", "limit",
})


async def handle_run_query(request):
    """GET /run_query?id=<short_form>&query_type=<QueryType>&include_graph=false"""
    short_form = request.query.get("id")
    query_type = request.query.get("query_type")

    if not query_type:
        return web.json_response(
            {"error": "Missing required parameter: query_type"}, status=400
        )

    func_name = QUERY_TYPE_MAP.get(query_type)
    if func_name is None:
        return web.json_response(
            {"error": f"Unknown query_type: {query_type}",
             "available": sorted(QUERY_TYPE_MAP.keys())},
            status=400,
        )

    # AllDatasets doesn't need an id; everything else does
    if func_name != "get_all_datasets" and not short_form:
        return web.json_response(
            {"error": "Missing required parameter: id"}, status=400
        )

    include_graph = _query_flag(request, "include_graph")
    force_refresh = _force_refresh_requested(request)

    warnings = _unknown_param_warnings(request, _RUN_QUERY_PARAMS)
    for flag in ("include_graph", "force_refresh"):
        warn = _flag_warning(request, flag)
        if warn:
            warnings.append(warn)
    warn = _force_refresh_header_warning(request)
    if warn:
        warnings.append(warn)

    # `include_graph` is honoured by four of the forty query types. Asking for
    # it on any of the other thirty-six used to return a graphless result that
    # looked exactly like one where the flag had never been passed, which reads
    # as "this query has no graph" when it means "this endpoint cannot draw one".
    if include_graph and func_name not in _GRAPH_CONVERTERS:
        warnings.append(
            "include_graph is not supported for query_type=%s and was ignored; "
            "graphs are available for: %s"
            % (query_type,
               ", ".join(sorted(qt for qt, fn in QUERY_TYPE_MAP.items()
                                if fn in _GRAPH_CONVERTERS))))

    # AllDatasets takes no id. Reading one and discarding it silently made
    # `id=FBbt_00003748&query_type=AllDatasets` look like a filtered dataset
    # list rather than the whole thing.
    if func_name == "get_all_datasets" and short_form:
        warnings.append(
            "query_type=AllDatasets takes no id; %r was ignored" % (short_form,))

    rcache = request.app["result_cache"]
    coalescer = request.app["coalescer"]

    # Paging params — only consumed by PAGED_QUERY_FUNCS; harmless otherwise.
    # Kept lenient (a bad value falls back to the default rather than 400ing —
    # see _query_int) but no longer silent about it, because `limit=all` used to
    # return one default-sized page with nothing to say it had not understood.
    def _int_param(name, default):
        raw = request.query.get(name)
        if raw is None:
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            warnings.append(
                "%s=%r is not an integer and was ignored (using %s)"
                % (name, raw, default))
            return default
    offset = _int_param("offset", 0)
    if offset < 0:
        warnings.append("offset=%d is negative and was clamped to 0" % (offset,))
        offset = 0
    limit = _int_param("limit", 0)  # 0/absent -> function default page size
    if limit < 0:
        warnings.append(
            "limit=%d is negative and was ignored (using the default page size)"
            % (limit,))
        limit = 0
    page_size = limit if (limit and limit > 0) else RESULT_ROW_CAP

    if (offset or limit) and func_name not in PAGED_QUERY_FUNCS:
        warnings.append(
            "query_type=%s does not page; offset/limit were ignored" % (query_type,))

    def finish(result):
        out = _page_out(result, func_name, offset, page_size)
        if include_graph:
            out = _maybe_add_graph(out, func_name, short_form)
        # Judge emptiness on the full stored result, not the page: a page past
        # the end of a non-empty result is not a "no data" answer.
        return web.json_response(_with_warnings(out, warnings),
                                 headers=_edge_cache_headers(result))

    # Normalize key — AllDatasets ignores the id parameter
    if func_name == "get_all_datasets":
        key = "run_query::AllDatasets"
    else:
        key = f"run_query:{short_form}:{query_type}"
    if func_name in PAGED_QUERY_FUNCS:
        key = f"{key}:{offset}:{limit}"

    # ---- L1: in-memory result cache ----
    # force_refresh=true skips the cache read AND drops any stale entry so
    # the recomputed result replaces it. Otherwise the next request without
    # force_refresh would still get the stale value.
    if force_refresh:
        rcache.invalidate(key)
        log.info("run_query id=%s query_type=%s — force_refresh: cache invalidated",
                 short_form, query_type)
    else:
        cached = rcache.get(key)
        if cached is not None:
            log.info("run_query id=%s query_type=%s — cache hit", short_form, query_type)
            return finish(cached)

    budget = _compute_budget(request)

    # ---- Coalescing: piggyback on identical in-flight query ----
    fut, is_owner = await coalescer.get_or_create(key)
    if not is_owner:
        log.info(
            "run_query id=%s query_type=%s — coalesced", short_form, query_type
        )
        try:
            return finish(await _shielded(fut, budget))
        except asyncio.TimeoutError:
            return _computing_response(key, budget)
        except Overloaded as exc:
            return _overloaded_response(exc)
        except Exception as exc:
            return _failure_response(
                f"Query failed for id={short_form} query_type={query_type}", exc,
                f"run_query id={short_form} query_type={query_type}", coalesced=True,
            )

    # ---- Queue depth guard ----
    tracker = request.app["tracker"]
    max_queue = request.app.get("max_queue_depth")
    if max_queue:
        snap = tracker.snapshot
        if snap["waiting"] >= max_queue:
            log.warning(
                "run_query id=%s query_type=%s — rejected (queue full: waiting=%d >= %d)",
                short_form, query_type, snap["waiting"], max_queue,
            )
            return await _shed(coalescer, fut, key,
                               "Server overloaded, please retry later",
                               retry_after="30")

    # ---- Enter the bounded worker queue ----
    snap = tracker.snapshot
    log.info(
        "run_query id=%s query_type=%s — queued  (active=%d waiting=%d)",
        short_form, query_type, snap["active"], snap["waiting"],
    )

    # Bound/prepare for cache + coalesced sharing. AllAlignedImages caches a
    # single server page; every other query caches its FULL set so any offset
    # slice can be served (and later pages need no recompute). Coalesced waiters
    # therefore receive the full set and slice their own page in `finish`.
    def store(result):
        if func_name in PAGED_QUERY_FUNCS:
            return _cap_result_rows(result)
        return _prepare_full_for_cache(result)

    task = _spawn_compute(
        request.app, coalescer, tracker, fut, key,
        _run_query, (short_form, func_name, force_refresh, offset, limit),
        store=store,
        log_label=f"run_query id={short_form} query_type={query_type}",
    )
    try:
        return finish(await _shielded(task, budget))
    except asyncio.TimeoutError:
        return _computing_response(key, budget)
    except Overloaded as exc:
        return _overloaded_response(exc)
    except Exception as exc:
        return _failure_response(
            f"Query failed for id={short_form} query_type={query_type}", exc,
            f"run_query id={short_form} query_type={query_type}",
        )


async def handle_health(request):
    """GET /health — lightweight liveness probe for upstream nginx.

    Version field is the source of truth for "which build is serving"; v2-dev
    and Rancher operators can spot-check after a deploy without having to
    inspect Docker tags.
    """
    return web.json_response({"status": "ok", "version": VFBQUERY_VERSION})


async def handle_status(request):
    """GET /status — queue depth, cache stats, and worker utilisation."""
    tracker = request.app["tracker"]
    snap = tracker.snapshot
    rcache = request.app["result_cache"]
    coalescer = request.app["coalescer"]
    # Solr cache status (best-effort): this may hit Solr briefly in order to
    # determine whether the cache is currently enabled.
    solr_cache_status = {
        "enabled": False,
        "disabled_until": None,
    }
    try:
        from vfbquery.solr_result_cache import get_solr_cache

        solr_cache = get_solr_cache()
        solr_cache_status["enabled"] = solr_cache.solr_cache_enabled
        solr_cache_status["disabled_until"] = solr_cache.solr_cache_disabled_until
    except Exception:
        pass

    return web.json_response({
        "status": "ok",
        "version": VFBQUERY_VERSION,
        "workers": request.app["max_workers"],
        "max_concurrent": request.app["max_concurrent"],
        "max_queue_depth": request.app.get("max_queue_depth"),
        "active": snap["active"],
        "waiting": snap["waiting"],
        "total_served": snap["total_served"],
        "cache_size": rcache.size,
        "cache_hits": rcache.hits,
        # Both ceilings, and the eviction count, because "cache_size sitting at
        # the cap" and "cache_size happens to be that big" look identical
        # otherwise — and a rising evicted with a flat hit rate is the signal
        # that the cache is thrashing rather than working.
        "cache_rows": rcache.rows,
        "cache_evicted": rcache.evicted,
        "cache_max_entries": CACHE_MAX_ENTRIES,
        "cache_max_rows": CACHE_MAX_ROWS,
        "coalesced_total": coalescer.coalesced_total,
        "coalesced_in_flight": coalescer.in_flight_count,
        "scanner_probes_blocked": request.app.get("_scanner_probes", {}).get("count", 0),
        "solr_cache": solr_cache_status,
        # /search runs on its own budget, so report it separately rather than
        # folding it into the Neo4j pool numbers above — a busy search is not a
        # busy worker pool and conflating them would hide both.
        "search": dict(
            request.app.get("search_stats", {}),
            concurrency=request.app.get("search_concurrency"),
            cpu_threads=request.app.get("search_cpu_threads"),
            queue_wait=request.app.get("search_queue_wait"),
        ),
    })


# ---------------------------------------------------------------------------
# FlyBase & connectivity endpoint handlers
# ---------------------------------------------------------------------------

#: How long a request will wait for its own computation before answering 503
#: and leaving the work running. See :func:`_dispatch_to_pool`. Set to 0 to
#: disable the budget and wait indefinitely (the pre-1.22.36 behaviour).
COMPUTE_BUDGET = float(os.getenv("VFBQUERY_COMPUTE_BUDGET", "180"))


#: A refresh waits for its own answer. A request carrying a refresh signal
#: (``X-Force-Refresh`` or ``force_refresh=true``) has no compute budget unless
#: it sets one with ``X-Compute-Budget: <seconds>`` (``0`` = until it is done).
#: The budget exists so that the retry the 503 asks for is the cheap one, served
#: from the cache the first request filled. A forced retry is never cheap: it
#: starts the work again. And a refresh that gets the 503 has replaced nothing at
#: the edge, which stores only the answer. So a refresh holds its request until
#: the answer is ready and the edge stores it from that request. Ordinary
#: requests keep the service budget (their callers and the proxies between give
#: up long before) and cannot change it.
_COMPUTE_BUDGET_HEADER = "X-Compute-Budget"


def _compute_budget(request):
    """Seconds this request waits for its computation (falsy = indefinitely)."""
    refresh = (_query_flag(request, "force_refresh")
               or str(request.headers.get(_FORCE_REFRESH_HEADER, "")).strip().lower() in _TRUE_VALUES)
    if not refresh:
        return request.app.get("compute_budget", COMPUTE_BUDGET)
    raw = request.headers.get(_COMPUTE_BUDGET_HEADER)
    if raw is None:
        return 0
    try:
        value = float(str(raw).strip())
    except ValueError:
        return 0
    if value < 0 or value != value:      # negative or NaN
        return 0
    return value


def _computing_response(cache_key, budget, retry_after="30"):
    """503 for a query that outran its budget but is still being computed.

    Deliberately not a 504 and not an error: nothing has failed. The work is
    still running and will land in the cache, so the honest thing to tell the
    caller is "not yet, ask again" — which is what 503 + Retry-After means.
    """
    log.info("compute budget of %.0fs exceeded for %s — still running",
             budget, cache_key)
    return web.json_response(
        {"error": "Query exceeded the %.0fs response budget. It is still being "
                  "computed and the result will be cached — retry shortly."
                  % budget,
         "status": "computing"},
        status=503, headers={"Retry-After": retry_after})


def _retrieve_task_exception(task):
    """Done-callback that marks a detached task's exception as retrieved.

    A task the handler stopped awaiting (budget expired, client hung up) has
    nobody left to see its failure, and asyncio logs "Task exception was never
    retrieved" at garbage-collection time — long after the fact and with no
    request context. The failure is already recorded against the coalescer
    future and the log inside :func:`_dispatch_to_pool`; this only silences the
    duplicate.
    """
    if not task.cancelled():
        task.exception()


async def _shielded(awaitable, budget):
    """Await *awaitable* under a time budget without cancelling it.

    The shield is the whole point. ``asyncio.wait_for`` cancels what it is
    waiting on when the timeout fires, which is exactly wrong here: the thing
    being awaited is either the computation itself or the coalescing future
    other requests are also waiting on, and neither belongs to the one client
    who ran out of patience. Shielding separates "this request stops waiting"
    from "this work stops running".

    A falsy *budget* means wait indefinitely — still shielded, so a client
    hanging up does not take the computation with it.
    """
    if not budget:
        return await asyncio.shield(awaitable)
    return await asyncio.wait_for(asyncio.shield(awaitable), budget)


def _spawn_compute(app, coalescer, tracker, fut, cache_key, worker_fn, args,
                   store=None, log_label=None):
    """Run *worker_fn* as a task that owns the coalescer future and the cache.

    Detaching the computation from the handler is what makes the compute budget
    honest. Before this, the worker ran inline in the request coroutine, so a
    client that hung up — or a proxy that gave up, or a handler that timed out —
    cancelled it, and because ``CancelledError`` is a ``BaseException`` the work
    died mid-flight with nothing written to the cache. The next caller started
    the same minutes-long query from scratch, and so did the one after that.
    Worse, every request coalesced onto the key was woken by ``_abandon`` with
    "Request aborted, please retry" and pointed back at a query that had just
    proved it takes longer than anyone was willing to wait.

    As a task it outlives its caller, so :func:`_computing_response`'s "retry
    shortly" means it: the retry finds the finished result in the cache. The
    handler keeps only the *waiting*, which is the part that should be
    cancellable.

    *store* maps the worker's raw result to the value that gets cached and
    handed to coalesced waiters; it defaults to :func:`_cap_result_rows`.
    Handlers that page or decorate their response apply that to the stored
    value afterwards, so the cache holds one canonical answer per key.
    """
    rcache = app["result_cache"]
    pool = app["pool"]
    sem = app["semaphore"]

    async def _compute():
        await tracker.enter_queue()
        started = False
        try:
            async with sem:
                await tracker.leave_queue_start_work()
                started = True
                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(pool, worker_fn, *args)
            result = store(result) if store is not None else _cap_result_rows(result)
            rcache.put(cache_key, result, ttl=_memory_ttl(cache_key, result))
            await coalescer.remove(cache_key)
            if not fut.done():
                fut.set_result(result)
            if log_label:
                log.info("%s — done", log_label)
            return result
        except Exception as exc:
            await coalescer.remove(cache_key)
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()          # see _shed: keeps asyncio quiet at GC
            raise
        finally:
            # _abandon first, and synchronous: it is the one that must not be
            # skipped if this finally is itself interrupted.
            _abandon(coalescer, fut, cache_key)
            await tracker.finish_work(started=started)

    task = asyncio.ensure_future(_compute())
    task.add_done_callback(_retrieve_task_exception)
    return task


async def _dispatch_to_pool(request, cache_key, worker_fn, *args, post_fn=None,
                            known_params=None, client_error_types=()):
    """Shared dispatch logic for new endpoints — cache, coalesce, queue, run.

    If *post_fn* is given it is called on the result **after** cache
    retrieval/storage.  This keeps graph generation out of the cache
    while still letting handlers augment results cheaply.  *post_fn*
    receives the result dict and must return the (possibly modified) dict.
    When the result comes from cache, *post_fn* runs in-process (no
    worker needed) because graph builders are lightweight CPU work plus
    a single Neo4j batch lookup.

    *client_error_types* is a tuple of exception types that mean "the caller
    asked for something that does not exist or does not parse" — they come
    back as a 400 with the exception's message rather than a 500. Only
    handlers whose workers validate input (the /catmaid family, whose
    instance list lives on a remote server the event loop should not fetch
    synchronously) set this; everything else keeps the old contract.

    *known_params* is the set of query-string keys the calling handler reads.
    Anything else the caller sent is reported back as a warning rather than
    ignored in silence — see :func:`_unknown_param_warnings`. It is applied
    after the cache for the same reason *post_fn* is: the warning is a property
    of the request, not of the answer, and must not be stored against a key
    that does not include it.

    The computation runs as its own task, **shielded** from the requesting
    client. See :func:`_computing_response`.
    """
    rcache = request.app["result_cache"]
    coalescer = request.app["coalescer"]

    warnings = _unknown_param_warnings(request, known_params)

    def finish(result):
        result = _cap_result_rows(result)
        if warnings:
            result = _with_warnings(result, warnings)
        if post_fn is not None:
            result = post_fn(result)
        return web.json_response(result)

    cached = rcache.get(cache_key)
    if cached is not None:
        return finish(cached)

    budget = _compute_budget(request)

    fut, is_owner = await coalescer.get_or_create(cache_key)
    if not is_owner:
        try:
            return finish(await _shielded(fut, budget))
        except asyncio.TimeoutError:
            return _computing_response(cache_key, budget)
        except Overloaded as exc:
            return _overloaded_response(exc)
        except Exception as exc:
            if client_error_types and isinstance(exc, client_error_types):
                return web.json_response({"error": str(exc)}, status=400)
            return _failure_response("Query failed", exc, cache_key, coalesced=True)

    tracker = request.app["tracker"]
    max_queue = request.app.get("max_queue_depth")
    if max_queue:
        snap = tracker.snapshot
        if snap["waiting"] >= max_queue:
            return await _shed(coalescer, fut, cache_key,
                               "Server overloaded, please retry later",
                               retry_after="30")

    task = _spawn_compute(request.app, coalescer, tracker, fut, cache_key,
                          worker_fn, args)
    try:
        return finish(await _shielded(task, budget))
    except asyncio.TimeoutError:
        return _computing_response(cache_key, budget)
    except Overloaded as exc:
        return _overloaded_response(exc)
    except Exception as exc:
        if client_error_types and isinstance(exc, client_error_types):
            return web.json_response({"error": str(exc)}, status=400)
        return _failure_response("Query failed", exc, cache_key)


async def handle_resolve_entity(request):
    """GET /resolve_entity?query=<name_or_symbol>"""
    try:
        query = _parse_resolver_query(request.query.get("query"))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    return await _dispatch_to_pool(
        request, f"resolve_entity:{query}", _run_resolve_entity, query,
        known_params=frozenset({"query"}),
    )


async def handle_find_stocks(request):
    """GET /find_stocks?id=<feature_id>&collection=<optional_filter>"""
    feature_id = request.query.get("id")
    if not feature_id:
        return web.json_response({"error": "Missing required parameter: id"}, status=400)
    collection = request.query.get("collection") or None
    return await _dispatch_to_pool(
        request, f"find_stocks:{feature_id}:{collection}",
        _run_find_stocks, feature_id, collection,
        known_params=frozenset({"id", "collection"}),
    )


async def handle_resolve_combination(request):
    """GET /resolve_combination?query=<name_or_synonym>"""
    try:
        query = _parse_resolver_query(request.query.get("query"))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    return await _dispatch_to_pool(
        request, f"resolve_combination:{query}", _run_resolve_combination, query,
        known_params=frozenset({"query"}),
    )


async def handle_find_combo_publications(request):
    """GET /find_combo_publications?id=<FBco_ID>"""
    fbco_id = request.query.get("id")
    if not fbco_id:
        return web.json_response({"error": "Missing required parameter: id"}, status=400)
    return await _dispatch_to_pool(
        request, f"find_combo_publications:{fbco_id}",
        _run_find_combo_publications, fbco_id,
        known_params=frozenset({"id"}),
    )


async def handle_list_connectome_datasets(request):
    """GET /list_connectome_datasets"""
    return await _dispatch_to_pool(
        request, "list_connectome_datasets", _run_list_connectome_datasets,
        known_params=frozenset(),
    )


# --------------------------------------------------------------------------- #
# Connectome dataset vocabulary — what `exclude_dbs` is allowed to name.
#
# Same shape as _facet_vocabulary below (TTL, double-checked lock, fail open),
# for the same reason: a validated parameter needs the real vocabulary, and a
# validator that cannot reach it must let the request through rather than start
# refusing valid input. The resolution itself reuses _xref_db_candidates, so
# `exclude_dbs=flywire` and `db=flywire` mean the same thing on both endpoints
# — one nickname algorithm, defined once, further down this file.
# --------------------------------------------------------------------------- #

#: How long the connectome dataset list is trusted. Datasets are added when VFB
#: is rebuilt, never while the service is running.
CONNECTOME_VOCAB_TTL = float(os.getenv("VFBQUERY_CONNECTOME_VOCAB_TTL", "3600"))

#: How long a *failed* fetch is remembered — see FACET_VOCAB_FAIL_TTL.
CONNECTOME_VOCAB_FAIL_TTL = 60.0

#: Wall-clock bound on fetching the vocabulary. It is eight rows from Neo4j and
#: it gates a request the caller is already waiting on, so a stalled fetch has
#: to give up quickly and let the query run unvalidated.
CONNECTOME_VOCAB_TIMEOUT = float(os.getenv("VFBQUERY_CONNECTOME_VOCAB_TIMEOUT", "20"))


async def _connectome_vocabulary(app):
    """The connectome datasets as ``[{label, symbol, short_form}, …]``.

    Empty list is the fail-open signal — callers treat it as "do not validate",
    never as "no dataset matches".
    """
    now = time.monotonic()
    entry = app.get("connectome_vocab")
    if entry and now - entry["fetched"] < entry["ttl"]:
        return entry["values"]

    lock = app.get("connectome_vocab_lock")
    if lock is None:
        lock = asyncio.Lock()
        app["connectome_vocab_lock"] = lock

    async with lock:
        entry = app.get("connectome_vocab")
        now = time.monotonic()
        if entry and now - entry["fetched"] < entry["ttl"]:
            return entry["values"]

        values = []
        ttl = CONNECTOME_VOCAB_FAIL_TTL
        try:
            loop = asyncio.get_event_loop()
            values = await asyncio.wait_for(
                loop.run_in_executor(app["pool"], _run_list_connectome_datasets),
                CONNECTOME_VOCAB_TIMEOUT)
            values = [v for v in (values or []) if isinstance(v, dict)]
            if values:
                ttl = CONNECTOME_VOCAB_TTL
            else:
                log.warning("connectome dataset list came back empty; "
                            "exclude_dbs will not be validated")
        except Exception as exc:                       # noqa: BLE001 — fail open
            log.warning("connectome dataset list unavailable (%s: %s); "
                        "exclude_dbs will not be validated",
                        type(exc).__name__, exc)

        app["connectome_vocab"] = {"values": values, "fetched": now, "ttl": ttl}
        return values


def _resolve_exclude_dbs(values, sites):
    """Canonicalise ``exclude_dbs``, or raise :class:`BadParam` naming the typo.

    The values reach Cypher as ``NOT s.short_form IN [...] AND NOT s.symbol[0]
    IN [...]`` — an exact string comparison. So anything that is not letter-for
    -letter a short_form or a symbol excluded **nothing**, and the caller got a
    perfectly ordinary 200 whose only symptom was inflated counts:
    ``exclude_dbs=hemibrain`` looks like it did what ``exclude_dbs=hb`` does and
    silently double-counts instead. That is the same defect ``filter_types`` and
    ``/xref``'s ``db`` already had, and it is closed the same way.

    Each value is resolved against the live dataset list with
    :func:`_xref_db_candidates`, so a symbol (``mc``), a short_form
    (``male_cns_v0_9``), a label word (``male-cns``) or a whole label all
    resolve to the same dataset.

    Two properties worth preserving if this is ever rewritten:

    * The canonical form is the dataset's **symbol**, which is what
      ``DEFAULT_EXCLUDE_DBS`` already holds. So the default resolves to itself
      and the existing cache keys keep working — no cache churn from shipping
      this. Only spellings that were previously broken get new keys.
    * Caller order is preserved rather than sorted, for the same reason:
      ``[hb, fafb]`` must not become ``[fafb, hb]`` and orphan every cached
      default answer.
    """
    values = [v for v in (values or []) if v]
    if not values or not sites:
        return list(values), []

    resolved, seen, unknown = [], set(), {}
    for value in values:
        allowed = _xref_db_candidates(sites, value)
        matched = [s for s in sites if _xref_matches_db(s, value, allowed)]
        if not matched:
            unknown[value] = _suggest(
                value,
                [n for s in sites for n in _xref_site_names(s) if n])
            continue
        for site in matched:
            canon = site.get("symbol") or site.get("short_form") or site.get("label")
            if canon and canon not in seen:
                seen.add(canon)
                resolved.append(canon)

    if unknown:
        parts = []
        for name, suggestions in unknown.items():
            if suggestions:
                parts.append("%r (did you mean %s?)"
                             % (name, ", ".join(repr(s) for s in suggestions)))
            else:
                parts.append("%r" % (name,))
        raise BadParam(
            "exclude_dbs: unknown dataset %s. GET /list_connectome_datasets "
            "lists every dataset, by label, symbol and short_form."
            % "; ".join(parts))

    rewritten = [v for v in values if v not in resolved]
    return resolved, rewritten


#: Query-string keys /query_connectivity reads. Anything else is reported back
#: rather than ignored — `exclude_db` and `min_weight` are the plausible near
#: misses, and both used to return an unfiltered answer that looked filtered.
_CONNECTIVITY_PARAMS = frozenset({
    "upstream_type", "downstream_type", "weight", "group_by_class",
    "exclude_dbs", "include_graph", "force_refresh",
})


async def handle_query_connectivity(request):
    """GET /query_connectivity?upstream_type=X&downstream_type=Y&weight=5&group_by_class=false&exclude_dbs=hb,fafb&include_graph=false

    A neuron type means itself or any of its subclasses, so ``Kenyon cell``
    finds Kenyon cells even though nothing is typed directly to that class.
    ``exclude_dbs`` defaults to ``DEFAULT_EXCLUDE_DBS`` (hemibrain and CATMAID
    FAFB, both of which double-count against datasets that are kept — see that
    constant for the reasoning); pass ``exclude_dbs=`` empty for all datasets.
    Its values may be a symbol (``mc``), a short_form (``male_cns_v0_9``) or a
    label (``male-cns``); an unrecognised one is a 400 with suggestions rather
    than an exclusion that quietly excluded nothing.

    The excluded datasets are echoed back as ``excluded_dbs`` so a caller can
    see what the answer actually covers without re-deriving it from the query
    string.
    """
    upstream = request.query.get("upstream_type") or None
    downstream = request.query.get("downstream_type") or None
    if upstream is None and downstream is None:
        return web.json_response(
            {"error": "At least one of upstream_type or downstream_type required"},
            status=400,
        )
    try:
        # A weight threshold below zero cannot mean anything — every synaptic
        # weight is positive — so it is rejected rather than quietly floored,
        # for the same reason a non-integer is.
        weight = _query_int(request, "weight", 5, minimum=0)
    except BadParam as exc:
        return web.json_response({"error": str(exc)}, status=400)
    group_by_class = _query_flag(request, "group_by_class")
    exclude_dbs_raw = request.query.get("exclude_dbs")
    if exclude_dbs_raw is not None:
        exclude_dbs = [s.strip() for s in exclude_dbs_raw.split(",") if s.strip()]
    else:
        from .vfb_connectivity import DEFAULT_EXCLUDE_DBS
        exclude_dbs = list(DEFAULT_EXCLUDE_DBS)
    include_graph = _query_flag(request, "include_graph")
    force_refresh = _force_refresh_requested(request)

    # Resolved before the cache key is built, so `exclude_dbs=male-cns` and
    # `exclude_dbs=mc` share one entry instead of computing the same answer
    # twice under two spellings.
    warnings = []
    if exclude_dbs:
        try:
            exclude_dbs, rewritten = _resolve_exclude_dbs(
                exclude_dbs, await _connectome_vocabulary(request.app))
        except BadParam as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if rewritten:
            warnings.append(
                "exclude_dbs %s resolved to %s"
                % (", ".join(repr(v) for v in rewritten),
                   ", ".join(repr(v) for v in exclude_dbs)))
    for flag in ("group_by_class", "include_graph", "force_refresh"):
        warn = _flag_warning(request, flag)
        if warn:
            warnings.append(warn)
    warn = _force_refresh_header_warning(request)
    if warn:
        warnings.append(warn)

    def post_fn(result):
        if not isinstance(result, dict):
            return result
        result = dict(result)            # shallow copy to avoid mutating cache
        result["excluded_dbs"] = list(exclude_dbs)
        if warnings:
            result["warnings"] = list(result.get("warnings") or []) + warnings
        if include_graph:
            from .graph_builder import graph_from_query_connectivity
            conns = result.get("connections")
            if conns:
                graph = graph_from_query_connectivity(
                    conns, group_by_class, upstream, downstream,
                )
                if graph is not None:
                    result["graph"] = graph
            if "graph" not in result:
                # Absent for two very different reasons — nothing to draw, or a
                # builder that failed — and a missing key looked the same as
                # `include_graph` never having been read at all.
                result["warnings"] = list(result.get("warnings") or []) + [
                    "include_graph was requested but no graph could be built "
                    "(no connections matched, or the graph builder failed)."]
        return result

    key = f"query_connectivity:{upstream}:{downstream}:{weight}:{group_by_class}:{exclude_dbs}"
    # force_refresh=true drops the in-memory L1 entry so the recomputed result
    # replaces it; the SOLR layer is invalidated inside query_connectivity.
    if force_refresh:
        request.app["result_cache"].invalidate(key)
    return await _dispatch_to_pool(
        request, key, _run_query_connectivity,
        upstream, downstream, weight, group_by_class, exclude_dbs, force_refresh,
        post_fn=post_fn, known_params=_CONNECTIVITY_PARAMS,
    )


_PREDICTED_NT_PARAMS = frozenset({
    "neuron_type", "aggregate", "split_by_dataset", "exclude_dbs",
    "min_confidence", "force_refresh",
})

_KNOWN_NT_PARAMS = frozenset({"neuron_type", "force_refresh"})


async def handle_get_predicted_neurotransmitters(request):
    """GET /get_predicted_neurotransmitters?neuron_type=X&aggregate=true&split_by_dataset=false&exclude_dbs=hb,fafb&min_confidence=0

    Predicted neurotransmitter(s) for a neuron type — itself or any subclass —
    from per-instance ``capable_of`` prediction edges (those carrying a
    confidence). ``aggregate`` (default true) returns flat per-class rows;
    ``split_by_dataset`` adds a ``dataset`` column so cross-connectome agreement
    is visible; ``min_confidence`` drops low-confidence predictions.
    ``exclude_dbs`` behaves exactly as on ``/query_connectivity`` (defaults to
    ``DEFAULT_EXCLUDE_DBS``; pass empty for all datasets), and the datasets left
    out are echoed back as ``excluded_dbs``.
    """
    neuron_type = request.query.get("neuron_type") or None
    if neuron_type is None:
        return web.json_response({"error": "neuron_type required"}, status=400)
    aggregate = _query_flag(request, "aggregate", default=True)
    split_by_dataset = _query_flag(request, "split_by_dataset")
    try:
        min_confidence = _query_float(
            request, "min_confidence", 0.0, minimum=0.0, maximum=1.0)
    except BadParam as exc:
        return web.json_response({"error": str(exc)}, status=400)

    exclude_dbs_raw = request.query.get("exclude_dbs")
    if exclude_dbs_raw is not None:
        exclude_dbs = [s.strip() for s in exclude_dbs_raw.split(",") if s.strip()]
    else:
        from .vfb_connectivity import DEFAULT_EXCLUDE_DBS
        exclude_dbs = list(DEFAULT_EXCLUDE_DBS)
    force_refresh = _force_refresh_requested(request)

    warnings = []
    if exclude_dbs:
        try:
            exclude_dbs, rewritten = _resolve_exclude_dbs(
                exclude_dbs, await _connectome_vocabulary(request.app))
        except BadParam as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if rewritten:
            warnings.append(
                "exclude_dbs %s resolved to %s"
                % (", ".join(repr(v) for v in rewritten),
                   ", ".join(repr(v) for v in exclude_dbs)))

    def post_fn(result):
        if not isinstance(result, dict):
            return result
        result = dict(result)
        result["excluded_dbs"] = list(exclude_dbs)
        if warnings:
            result["warnings"] = list(result.get("warnings") or []) + warnings
        return result

    key = ("predicted_neurotransmitters:%s:%s:%s:%s:%s"
           % (neuron_type, aggregate, split_by_dataset, min_confidence,
              exclude_dbs))
    if force_refresh:
        request.app["result_cache"].invalidate(key)
    return await _dispatch_to_pool(
        request, key, _run_get_predicted_neurotransmitters,
        neuron_type, aggregate, split_by_dataset, exclude_dbs, min_confidence,
        force_refresh, post_fn=post_fn, known_params=_PREDICTED_NT_PARAMS,
    )


async def handle_get_known_neurotransmitters(request):
    """GET /get_known_neurotransmitters?neuron_type=X

    Known (curated) neurotransmitter(s) for a neuron type and its subclasses,
    read from ontology subsumption (no confidence). One row per
    ``(cell_type, nt)``; empty when the ontology asserts none.
    """
    neuron_type = request.query.get("neuron_type") or None
    if neuron_type is None:
        return web.json_response({"error": "neuron_type required"}, status=400)
    force_refresh = _force_refresh_requested(request)
    key = "known_neurotransmitters:%s" % (neuron_type,)
    if force_refresh:
        request.app["result_cache"].invalidate(key)
    return await _dispatch_to_pool(
        request, key, _run_get_known_neurotransmitters,
        neuron_type, force_refresh, known_params=_KNOWN_NT_PARAMS,
    )


#: Query-string keys both hierarchy handlers read. `depth` and `relation` are
#: the near misses this catches.
_HIERARCHY_PARAMS = frozenset({"id", "relationship", "direction", "max_depth"})


def _run_get_hierarchy(short_form, relationship, direction, max_depth):
    """Worker: run get_hierarchy in a subprocess."""
    from . import vfb_queries as _vfb
    return _convert_numpy_types(
        _vfb.get_hierarchy(short_form, relationship=relationship,
                           direction=direction, max_depth=max_depth)
    )


async def handle_get_hierarchy(request):
    """GET /get_hierarchy?id=FBbt_00005801&relationship=part_of&direction=both&max_depth=1"""
    short_form = request.query.get("id")
    if not short_form:
        return web.json_response({"error": "id parameter is required"}, status=400)
    relationship = request.query.get("relationship", "part_of")
    if relationship not in ("part_of", "subclass_of"):
        return web.json_response(
            {"error": "relationship must be 'part_of' or 'subclass_of'"}, status=400
        )
    direction = request.query.get("direction", "both")
    if direction not in ("descendants", "ancestors", "both"):
        return web.json_response(
            {"error": "direction must be 'descendants', 'ancestors', or 'both'"}, status=400
        )
    try:
        max_depth = _query_int(request, "max_depth", 1, minimum=0)
    except BadParam as exc:
        return web.json_response({"error": str(exc)}, status=400)

    key = f"get_hierarchy:{short_form}:{relationship}:{direction}:{max_depth}"
    return await _dispatch_to_pool(
        request, key, _run_get_hierarchy,
        short_form, relationship, direction, max_depth,
        known_params=_HIERARCHY_PARAMS,
    )


async def handle_get_hierarchy_html(request):
    """GET /get_hierarchy_html?id=FBbt_00005801&relationship=part_of&direction=both&max_depth=1

    Serves the hierarchy as a self-contained HTML page (Content-Type: text/html).

    This is a rendering wrapper over the same worker :func:`handle_get_hierarchy`
    uses, written for the geppetto site's ROI browser. It is intentionally not in
    ``ALLOWED_PATHS``: the markup is one consumer's presentation detail, and
    anything else wanting the tree should take the JSON.
    """
    short_form = request.query.get("id")
    if not short_form:
        return web.Response(text="Error: id parameter is required", status=400)
    relationship = request.query.get("relationship", "part_of")
    if relationship not in ("part_of", "subclass_of"):
        return web.Response(text="Error: relationship must be 'part_of' or 'subclass_of'", status=400)
    direction = request.query.get("direction", "both")
    if direction not in ("descendants", "ancestors", "both"):
        return web.Response(text="Error: direction must be 'descendants', 'ancestors', or 'both'", status=400)
    # Plain text, not JSON: every other error this handler returns is text,
    # because its caller is a browser rendering the body directly.
    try:
        max_depth = _query_int(request, "max_depth", 1, minimum=0)
    except BadParam as exc:
        return web.Response(text="Error: %s" % exc, status=400)

    key = f"get_hierarchy:{short_form}:{relationship}:{direction}:{max_depth}"
    json_response = await _dispatch_to_pool(
        request, key, _run_get_hierarchy,
        short_form, relationship, direction, max_depth,
        known_params=_HIERARCHY_PARAMS,
    )

    # A non-200 from the dispatch is a 503 or a 500 carrying its own
    # explanation, not a tree. Parsing it for `html` and answering "No
    # hierarchy data found" turned every one of those into a 404 about missing
    # data — wrong status, wrong cause, and it hid the Retry-After that told the
    # browser the answer was still being computed.
    import json as _json
    if json_response.status != 200:
        try:
            detail = _json.loads(json_response.body).get("error", "")
        except Exception:                              # noqa: BLE001
            detail = ""
        headers = {}
        retry_after = json_response.headers.get("Retry-After")
        if retry_after:
            headers["Retry-After"] = retry_after
        return web.Response(text="Error: %s" % (detail or "hierarchy unavailable"),
                            status=json_response.status, headers=headers)

    # Extract HTML from the JSON result
    result = _json.loads(json_response.body)
    html = result.get("html", "")
    if not html:
        return web.Response(text="No hierarchy data found", status=404)
    return web.Response(text=html, content_type="text/html")


# ---------------------------------------------------------------------------
# Canonical free-text search  (GET /search)
# ---------------------------------------------------------------------------
#
# This is the single source of truth for VFB free-text search: the same query
# construction, filters, boosts, synonym expansion and ranking that
# virtualflybrain.org uses, served once here instead of being reimplemented in
# the website, the MCP server, the Python client and the circuit browser. See
# docs/search-config-comparison.md for what those copies had drifted into, and
# search_config.py for the port and its parity harness.
#
# Why this endpoint does NOT go through _dispatch_to_pool like its neighbours:
# the cost profile is the opposite way round. A search is 150 ms–1.2 s of Solr
# I/O plus 6–300 ms of pure-Python ranking, and it has no Neo4j leg at all.
# Occupying one of the (default) 10 Neo4j pool workers for a second of waiting
# on a socket would cap search at well under the ~4 searches/s a 80-person
# workshop generates, and — worse — would put every search behind whatever slow
# connectivity queries happen to be in the queue. Search is the one thing that
# has to stay responsive while the rest of the box is busy, because it is how
# people find the IDs they feed to everything else.
#
# So: the Solr round trip is awaited on the event loop over a shared keep-alive
# session, and only the ranking is offloaded — to its own small thread pool, so
# a burst of broad searches degrades search latency and nothing else. Threads
# rather than processes because the work is a few hundred ms of comparator
# bytecode over ~2000 dicts; shipping those dicts to a subprocess would cost
# more in pickling than the sort costs to run.
#
# Cache and request-coalescing are shared with every other endpoint, which is
# what actually carries workshop load: 80 people working through the same
# exercises hit the same handful of queries, so almost everything is a cache hit
# inside the 300 s TTL.

#: Bounds concurrent Solr round trips. Well above expected load — it exists to
#: stop a scripted client turning this endpoint into a Solr amplifier, not to
#: ration normal use.
DEFAULT_SEARCH_CONCURRENCY = 40

#: Threads for refine+sort. Small on purpose: the GIL means extra threads add
#: contention rather than throughput, and this only needs to keep the ranking
#: off the event loop.
DEFAULT_SEARCH_CPU_THREADS = 4

#: How long a request will wait for a concurrency slot before being shed with
#: 503. Measured: 80 simultaneous *distinct* searches (nothing cacheable, nothing
#: coalescable — 80 people each looking up their own neuron) saturate Solr at
#: ~2 s per query, so the 40 that arrive over the limit need ~2–4 s of queueing.
#: Refusing them outright, which an availability-only check does, turns a
#: recoverable 4 s into half the room seeing an error. Waiting is bounded so a
#: genuine overload — or a scripted client — still sheds rather than piling up
#: an unbounded queue of sockets.
DEFAULT_SEARCH_QUEUE_WAIT = 10.0


#: A facet name as it appears in ``facets_annotation`` — "Class", "Individual",
#: "Nervous_system", "pub". Nothing else is a legitimate value.
_FACET_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: Longest accepted free-text query. ``build_q`` expands every whitespace token
#: into a four-clause OR group, so an unbounded query becomes an unbounded
#: boolean query against Solr's ``maxBooleanClauses``. 300 characters is far
#: past the longest real VFB label.
MAX_QUERY_LEN = 300

#: Longest accepted id or accession. Both are short identifiers; anything
#: longer is not one.
MAX_ID_LEN = 120


def _parse_type_list(raw):
    """Comma-separated facet list -> list, or None when absent/empty.

    These values are interpolated into ``fq`` and ``bq`` clauses, so they are
    validated against a charset rather than escaped: a facet name has no
    business containing a parenthesis or a colon, and accepting one on a public
    endpoint would let a caller rewrite the filter it is supposed to be
    choosing from. Raises ``ValueError`` so the handler can answer 400.
    """
    if not raw:
        return None
    values = [v.strip() for v in raw.split(",") if v.strip()]
    for value in values:
        if not _FACET_RE.match(value):
            raise ValueError("invalid facet name: %r" % value)
    return values or None


def _rank_search_docs(docs, query, limit, boost_types=None, demote_types=None,
                      unique=False):
    """Refine + sort + partition + clean. Runs in a thread; pure CPU, no I/O.

    Returns ``(rows, total, distinct_terms)``. ``total`` counts the list the
    caller is paging through, so it reflects ``unique``; ``distinct_terms``
    counts terms either way, which is what makes the gap between "results" and
    "terms" visible without a second request.
    """
    from . import search_config as _sc

    ranked = _sc.sort_results(_sc.refine_results(docs), query)
    # After the comparator, never before: the partition exists precisely because
    # the comparator re-sorts on label text and discards the Solr score.
    ranked = _sc.partition_by_facets(ranked, boost_types, demote_types)
    distinct = _sc.count_distinct_terms(ranked)
    if unique:
        ranked = _sc.dedupe_by_short_form(ranked)
    total = len(ranked)
    if limit is not None:
        ranked = ranked[:limit]
    for row in ranked:
        row["label"] = _sc.clean_label(row.get("label"))
        row["original_label"] = _sc.clean_label(row.get("original_label"))
    return ranked, total, distinct


async def _solr_search_ranked(app, query, rows, limit=None, unique=False,
                              **facets):
    """Ask Solr for candidates and rank them exactly as ``/search`` does.

    Shared by ``/search`` and ``/xref`` so the reverse xref lookup searches with
    the website's own construction rather than a second copy of it that drifts.
    Returns ``(ranked, total, response_block, n_docs_fetched, distinct_terms)``.

    The caller owns the concurrency slot: this does the Solr I/O and the CPU
    ranking, and nothing else, so the slot covers exactly the expensive part.
    """
    from . import search_config as _sc

    params = _sc.build_params(query, rows=rows, **facets)
    session = app["http"]
    # aiohttp needs repeated keys as pairs; `fq` is multi-valued.
    async with session.get(_sc.SOLR_ONTOLOGY_URL,
                           params=_sc.params_as_pairs(params)) as resp:
        resp.raise_for_status()
        # VFB's Solr answers `wt=json` with Content-Type
        # text/plain;charset=utf-8, so aiohttp's mimetype check has to be
        # switched off — `requests` never enforced it, which is why the
        # module-level client works without this.
        payload = await resp.json(content_type=None)
    response_block = payload.get("response", {})
    docs = response_block.get("docs", [])

    loop = asyncio.get_event_loop()
    ranked, total, distinct = await loop.run_in_executor(
        app["search_cpu"], _rank_search_docs, docs, query, limit,
        facets.get("boost_types"), facets.get("demote_types"), unique,
    )
    return ranked, total, response_block, len(docs), distinct


# --------------------------------------------------------------------------- #
# The type-facet vocabulary
#
# `filter_types=NotAType` used to answer 200 with zero rows, so a typo was
# indistinguishable from a term that genuinely has no results — and with over
# two hundred names, none of them guessable and none of them documented
# anywhere a caller can read, a typo is the normal case rather than the
# exceptional one. The list is fetched from the index itself so it cannot go
# stale, cached because it changes on a release cadence rather than a request
# one, and *fails open*: if Solr will not answer, search still works and simply
# stops validating.
# --------------------------------------------------------------------------- #

#: How long a fetched vocabulary is trusted. The set of type names changes when
#: the ontology is rebuilt, not while the service is running.
FACET_VOCAB_TTL = float(os.getenv("VFBQUERY_FACET_VOCAB_TTL", "3600"))

#: How long a *failed* fetch is remembered. Much shorter than the success TTL:
#: caching a failure for an hour would disable validation for an hour over one
#: blip, and re-asking a healthy Solr once a minute costs nothing.
FACET_VOCAB_FAIL_TTL = 60.0


async def _facet_vocabulary(app):
    """``{type_name: doc_count}`` for the live index; ``{}`` if unavailable.

    An empty dict is the fail-open signal, and every caller treats it as "do not
    validate" rather than "nothing matches" — a search must not start refusing
    valid filters because a facet query timed out.
    """
    from . import search_config as _sc

    now = time.monotonic()
    entry = app.get("facet_vocab")
    if entry and now - entry["fetched"] < entry["ttl"]:
        return entry["values"]

    lock = app.get("facet_vocab_lock")
    if lock is None:
        lock = asyncio.Lock()
        app["facet_vocab_lock"] = lock

    async with lock:
        # Another request may have filled it while we waited for the lock.
        entry = app.get("facet_vocab")
        now = time.monotonic()
        if entry and now - entry["fetched"] < entry["ttl"]:
            return entry["values"]

        values = {}
        ttl = FACET_VOCAB_FAIL_TTL
        try:
            session = app["http"]
            params = _sc.params_as_pairs(_sc.build_facet_vocabulary_params())
            async with session.get(_sc.SOLR_ONTOLOGY_URL, params=params) as resp:
                resp.raise_for_status()
                payload = await resp.json(content_type=None)
            values = _sc.parse_facet_vocabulary(payload)
            if values:
                ttl = FACET_VOCAB_TTL
            else:
                log.warning("facet vocabulary came back empty; "
                            "type names will not be validated")
        except Exception as exc:                       # noqa: BLE001 — fail open
            log.warning("facet vocabulary unavailable (%s: %s); "
                        "type names will not be validated",
                        type(exc).__name__, exc)

        app["facet_vocab"] = {"values": values, "fetched": now, "ttl": ttl}
        return values


def _resolve_facet_list(values, vocabulary, param):
    """Canonicalise one type list, or raise ``BadParam`` naming the offender.

    With an empty vocabulary this is the identity function — see
    :func:`_facet_vocabulary` on failing open.
    """
    from . import search_config as _sc

    if not values or not vocabulary:
        return values

    resolved, unknown = _sc.resolve_facet_names(values, vocabulary)
    if unknown:
        parts = []
        for name, suggestions in unknown.items():
            if suggestions:
                parts.append("%r (did you mean %s?)"
                             % (name, ", ".join(repr(s) for s in suggestions)))
            else:
                parts.append("%r" % (name,))
        raise BadParam(
            "%s: unknown type %s. GET /facets lists every type name."
            % (param, "; ".join(parts)))
    return resolved


async def handle_facets(request):
    """GET /facets[&contains=<text>] — every type name a search can filter by.

    Exists because ``filter_types`` is unusable without it: the values are the
    index's own ``facets_annotation`` terms, there are hundreds of them, and
    a caller has no other way to find out that the lineage facets are spelled
    ``lineage_clone_LHl1`` or that a publication is ``pub`` and not ``Pub``.
    Counts are included so a caller can tell a broad type from a niche one.
    """
    vocabulary = await _facet_vocabulary(request.app)
    if not vocabulary:
        return web.json_response(
            {"error": "The type-name vocabulary is temporarily unavailable. "
                      "Search still works; type names are not being validated."},
            status=503)

    contains = (request.query.get("contains") or "").strip()
    if len(contains) > MAX_QUERY_LEN:
        return web.json_response(
            {"error": "contains must be at most %d characters" % MAX_QUERY_LEN},
            status=400)

    from . import search_config as _sc
    items = sorted(vocabulary.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    if contains:
        needle = _sc.normalise_facet_name(contains)
        items = [(name, count) for name, count in items
                 if needle in _sc.normalise_facet_name(name)]

    return web.json_response(_with_warnings({
        "count": len(items),
        "total": len(vocabulary),
        "contains": contains or None,
        "facets": [{"name": name, "docs": count} for name, count in items],
    }, _unknown_param_warnings(request, frozenset({"contains"}))))


#: Query-string keys /search reads. `q` is an accepted alias for `query`;
#: `type`, `types` and `filter_type` are the near misses this catches.
_SEARCH_PARAMS = frozenset({
    "query", "q", "rows", "limit", "unique",
    "filter_types", "exclude_types", "boost_types", "demote_types",
})


async def handle_search(request):
    """GET /search?query=<text>&rows=500&limit=&unique=&filter_types=&exclude_types=&boost_types=&demote_types=

    Returns the website's own ranked result list:

        {"query", "rows": [...], "count", "distinct_terms", "unique",
         "solr_num_found", "rows_fetched"}

    Each row carries ``short_form``, the refined display ``label``
    ("synonym (label)" or "label (short_form)"), ``original_label``, ``id``,
    ``facets_annotation`` and ``unique_facets``.

    ``rows`` is how many candidates to ask Solr for and therefore affects
    *ranking*, not just page size — the comparator can only promote what was
    retrieved, and 500 is what the website uses. ``limit`` truncates the ranked
    list afterwards, so ``limit=1`` still gets the answer ranked against the
    full candidate set.

    One term normally occupies several rows: the refine step emits a row per
    matching synonym so a searcher can see *which* name matched. ``count`` is
    therefore rows and ``distinct_terms`` is terms, and ``unique=true`` collapses
    to the best-ranked row per term — applied before ``limit``, so ``limit=10``
    means ten terms.

    The four type parameters take names from ``facets_annotation``; ``GET
    /facets`` lists them. They are matched case- and separator-insensitively
    (``nervous system`` is not a legal value only because a space is not, but
    ``nervous_system``, ``Nervous_system`` and ``nervous-system`` all resolve),
    and an unrecognised name is a 400 with suggestions rather than an empty
    result set. ``filter_types``/``exclude_types`` are hard constraints;
    ``boost_types``/``demote_types`` re-order, floating or sinking the named
    types while leaving the website's ordering intact within each group.
    """
    from . import search_config as _sc

    query = request.query.get("query")
    if query is None:
        query = request.query.get("q")
    if not query or not query.strip():
        return web.json_response(
            {"error": "Missing required parameter: query"}, status=400
        )
    if len(query) > MAX_QUERY_LEN:
        return web.json_response(
            {"error": "query must be at most %d characters" % MAX_QUERY_LEN},
            status=400)

    warnings = _unknown_param_warnings(request, _SEARCH_PARAMS)
    warn = _flag_warning(request, "unique")
    if warn:
        warnings.append(warn)

    try:
        rows = int(request.query.get("rows", _sc.DEFAULT_ROWS))
    except ValueError:
        return web.json_response({"error": "rows must be an integer"}, status=400)
    # Clamped rather than rejected, but said out loud: `rows` is the size of the
    # candidate set the comparator ranks, so silently changing it changes the
    # *order* of the results, not just how many come back — a caller who asked
    # for 5000 and got 1000 would otherwise have no way to know the top of their
    # list was decided over a different pool than they specified.
    if rows < 1 or rows > _sc.MAX_ROWS:
        clamped = max(1, min(rows, _sc.MAX_ROWS))
        warnings.append(
            "rows=%d is outside 1..%d and was clamped to %d; rows sizes the "
            "candidate set that gets ranked, so this affects ordering as well "
            "as length" % (rows, _sc.MAX_ROWS, clamped))
        rows = clamped

    limit_raw = request.query.get("limit")
    limit = None
    if limit_raw:
        try:
            limit = int(limit_raw)
        except ValueError:
            return web.json_response({"error": "limit must be an integer"}, status=400)
        # `limit=0` used to return `rows: []` alongside a non-zero `count` —
        # a result set that says "1537 matches" and shows none of them. There is
        # no sensible reading of "give me zero results", so say so rather than
        # answering a question nobody asked.
        if limit < 1:
            return web.json_response(
                {"error": "limit must be at least 1 (omit it for no limit)"},
                status=400)

    unique = _query_flag(request, "unique")

    try:
        filter_types = _parse_type_list(request.query.get("filter_types"))
        exclude_types = _parse_type_list(request.query.get("exclude_types"))
        boost_types = _parse_type_list(request.query.get("boost_types"))
        demote_types = _parse_type_list(request.query.get("demote_types"))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    # Resolved against the index's own vocabulary before anything is cached, so
    # `filter_types=neuron` and `filter_types=Neuron` share one cache entry
    # rather than racing to compute the same answer twice.
    if filter_types or exclude_types or boost_types or demote_types:
        vocabulary = await _facet_vocabulary(request.app)
        try:
            filter_types = _resolve_facet_list(filter_types, vocabulary,
                                               "filter_types")
            exclude_types = _resolve_facet_list(exclude_types, vocabulary,
                                                "exclude_types")
            boost_types = _resolve_facet_list(boost_types, vocabulary,
                                              "boost_types")
            demote_types = _resolve_facet_list(demote_types, vocabulary,
                                               "demote_types")
        except BadParam as exc:
            return web.json_response({"error": str(exc)}, status=400)

    cache_key = "|".join([
        "search", query, str(rows), str(limit), str(unique),
        ",".join(filter_types or []), ",".join(exclude_types or []),
        ",".join(boost_types or []), ",".join(demote_types or []),
    ])

    rcache = request.app["result_cache"]
    coalescer = request.app["coalescer"]

    def finish(result):
        return web.json_response(_with_warnings(_cap_result_rows(result), warnings))

    cached = rcache.get(cache_key)
    if cached is not None:
        return finish(cached)

    fut, is_owner = await coalescer.get_or_create(cache_key)
    if not is_owner:
        try:
            return finish(await fut)
        except Overloaded as exc:
            return _overloaded_response(exc)
        except Exception as exc:
            return _failure_response("Search failed", exc, cache_key, coalesced=True)

    stats = request.app["search_stats"]
    sem = request.app["search_semaphore"]

    # Queue for a slot rather than refusing the moment the limit is reached: a
    # burst of distinct queries is normal (a room full of people each looking up
    # a different neuron) and drains in a few seconds, whereas sustained
    # saturation does not — so wait, but only for a bounded time.
    if sem.locked():
        stats["queued"] += 1
    # One try from here to the end, so the _abandon backstop also covers a
    # cancellation while queued on the semaphore — that window is the ten-second
    # search_queue_wait, the longest this handler is ever parked with the key
    # registered and the future unsettled.
    try:
        try:
            await asyncio.wait_for(
                sem.acquire(), timeout=request.app["search_queue_wait"]
            )
        except asyncio.TimeoutError:
            stats["shed"] += 1
            return await _shed(coalescer, fut, cache_key,
                               "Search overloaded, please retry later")

        stats["in_flight"] += 1
        try:
            (ranked, total, response_block,
             n_docs, distinct) = await _solr_search_ranked(
                request.app, query, rows, limit, unique=unique,
                filter_types=filter_types, exclude_types=exclude_types,
                boost_types=boost_types, demote_types=demote_types,
            )
        finally:
            # Hold the slot for exactly the Solr call plus the ranking, then let
            # the next waiter in — the JSON serialisation below needs no slot.
            stats["in_flight"] -= 1
            sem.release()

        result = {
            "query": query,
            "rows": ranked,
            "count": total,
            # Reported unconditionally: `count` exceeding `distinct_terms` is
            # the per-synonym expansion, not a duplicate-results bug, and a
            # caller who wants terms can see the number to expect from
            # `unique=true` without asking twice.
            "distinct_terms": distinct,
            "unique": unique,
            "solr_num_found": response_block.get("numFound"),
            "rows_fetched": n_docs,
        }
        result = _cap_result_rows(result)
        rcache.put(cache_key, result)
        stats["served"] += 1
        await coalescer.remove(cache_key)
        fut.set_result(result)
        return finish(result)
    except Exception as exc:
        stats["failed"] += 1
        await coalescer.remove(cache_key)
        if not fut.done():
            fut.set_exception(exc)
        return _failure_response("Search failed", exc, cache_key)
    finally:
        _abandon(coalescer, fut, cache_key)


# ---------------------------------------------------------------------------
# /xref — VFB id <-> external database accession
# ---------------------------------------------------------------------------

#: The content store. Cross-references live *inside* the ``term_info`` JSON blob
#: on this core; neither core indexes an accession field (both schemas checked).
#: That is the whole reason the reverse lookup below is two steps rather than
#: one Solr query.
SOLR_JSON_URL = os.getenv(
    "VFBQUERY_SOLR_JSON_URL",
    "https://solr.virtualflybrain.org/solr/vfb_json/select")

#: How many ranked ``/search`` candidates the reverse lookup opens and checks.
#: Each one is confirmed against its own xref list before it is returned, so
#: this bounds cost, not correctness — raising it can only find more true
#: matches, never admit a false one.
XREF_MAX_CANDIDATES = 25


def _xref_site_names(site):
    """Every string a caller might reasonably pass as ``db`` for one site."""
    if not isinstance(site, dict):
        return []
    return [str(site.get(key) or "")
            for key in ("symbol", "short_form", "label")]


#: Characters that separate one word of a site name from the next. Site
#: vocabulary mixes every convention there is — ``fw``, ``flywire783``,
#: ``neuprint_JRC_Hemibrain_1point2point1``, ``catmaid_l1em``,
#: ``Neuprint web interface - hemibrain:v1.2.1`` — so tokens are split on
#: anything that is not a letter or a digit, and digits are split from letters
#: so ``flywire783`` yields ``flywire`` as well as ``783``.
_XREF_TOKEN_RE = re.compile(r"[A-Za-z]+|[0-9]+")


def _xref_normalise(name):
    """Lower-case and strip every non-alphanumeric character.

    ``Neuprint web interface - hemibrain:v1.2.1`` and
    ``neuprintwebinterfacehemibrainv121`` are the same string to the exact pass,
    which is what lets punctuation and spacing differ without a caller having to
    guess which form the index holds.
    """
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _xref_tokens(name):
    """The set of word-ish tokens in a site name, lower-cased."""
    return {t.lower() for t in _XREF_TOKEN_RE.findall(str(name or ""))}


def _xref_db_candidates(sites, db):
    """Which of ``sites`` the caller's ``db`` means, resolved in strict order.

    ``sites`` is an iterable of site dicts (duplicates fine). Returns the set of
    normalised names that matched, or an empty set for no match.

    The passes are tried in order and the **first one that matches anything
    wins**, so a broader pass can never dilute a narrower one:

    1. Exact, normalised, across symbol / short_form / label. ``db=fw`` still
       means precisely the ``fw`` site even though ``flywire783`` contains
       ``fw`` as a substring, and ``db=hb`` does not drag in ``hemibrain``'s
       long label by accident.
    2. Whole-token match — ``db=flywire`` hits ``flywire783``, ``db=hemibrain``
       hits ``Neuprint web interface - hemibrain:v1.2.1``, ``db=neuprint`` hits
       both neuprint sites, ``db=catmaid`` hits ``catmaid_l1em``, and
       ``db=male-cns`` tokenises to {male, cns} and hits ``male_cns_v0_9``.
    3. Prefix of a normalised name — the last resort, for a caller who typed
       ``db=neuronbr`` or ``db=insectbrain``.

    A pass that matches more than one site is *kept*, not rejected: ``neuprint``
    genuinely names two sites, and returning both rows is the honest answer.
    Deliberately no substring-anywhere pass: ``db=cns`` matching every label
    containing "cns" is how a filter stops meaning anything.
    """
    want_norm = _xref_normalise(db)
    if not want_norm:
        return set()
    want_tokens = _xref_tokens(db)

    # name -> its normalised form, for every non-empty name on every site.
    named = []
    for site in sites:
        for name in _xref_site_names(site):
            norm = _xref_normalise(name)
            if norm:
                named.append((name, norm))

    exact = {norm for _, norm in named if norm == want_norm}
    if exact:
        return exact

    if want_tokens:
        token_hit = {norm for name, norm in named
                     if want_tokens <= _xref_tokens(name)}
        if token_hit:
            return token_hit

    return {norm for _, norm in named if norm.startswith(want_norm)}


def _xref_matches_db(site, db, allowed=None):
    """Does one site satisfy the caller's ``db``?

    ``db`` is optional; when given it may be the symbol, short_form or label,
    in any capitalisation or punctuation. ``allowed`` is the resolved set from
    :func:`_xref_db_candidates` — pass it whenever the full site list is known,
    so the nickname passes apply. Without it this falls back to the exact
    comparison, which is all a single site in isolation can support.
    """
    if not db:
        return True
    if allowed is None:
        allowed = _xref_db_candidates([site], db)
    return any(_xref_normalise(name) in allowed
               for name in _xref_site_names(site) if name)


def _xref_available_dbs(rows):
    """The distinct ``db``/``db_label`` pairs present in unfiltered rows.

    Returned alongside a filtered response so a caller whose ``db`` matched
    nothing is told what they could have asked for, instead of reading a 200
    with zero rows and having to guess whether the term has no xrefs or they
    spelled the database wrong.
    """
    seen, out = set(), []
    for row in rows:
        key = (row.get("db") or "", row.get("db_label") or "")
        if key in seen:
            continue
        seen.add(key)
        entry = {"db": key[0]}
        if key[1] and key[1] != key[0]:
            entry["db_label"] = key[1]
        out.append(entry)
    return sorted(out, key=lambda e: e["db"].lower())


def _xref_filter_by_db(rows, db):
    """Filter flattened xref rows by ``db``; returns ``(kept, matched_names)``.

    Filtering after flattening rather than during it is what makes the nickname
    passes possible: pass 1 has to be able to see that no site matches exactly
    before pass 2 is allowed to widen, and a per-site test inside the flatten
    loop cannot see the other sites.
    """
    if not db:
        return list(rows), None
    sites = [{"symbol": r.get("db"), "short_form": r.get("site_id"),
              "label": r.get("db_label")} for r in rows]
    allowed = _xref_db_candidates(sites, db)
    if not allowed:
        return [], set()
    kept = [r for r, site in zip(rows, sites)
            if _xref_matches_db(site, db, allowed)]
    matched = sorted({r.get("db") or r.get("db_label") or "" for r in kept} - {""})
    return kept, set(matched)


def _parse_term_info(doc):
    """``term_info`` is a JSON string (sometimes wrapped in a list) -> dict."""
    raw = doc.get("term_info")
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        log.warning("Unparseable term_info for %s", doc.get("id"))
        return None


def _xref_rows(short_form, term_info, db=None):
    """Flatten one term's ``xrefs`` into result rows, optionally filtered by db.

    The flatten and the filter are separate steps on purpose — see
    :func:`_xref_filter_by_db`, which needs the whole site list in hand before it
    can decide whether the caller's ``db`` was an exact name or a nickname.
    """
    core = (term_info.get("term") or {}).get("core") or {}
    label = core.get("label") or core.get("symbol") or ""
    rows = []
    for xref in term_info.get("xrefs") or []:
        site = xref.get("site") or {}
        accession = str(xref.get("accession") or "")
        link = ""
        if xref.get("link_base"):
            link = "%s%s%s" % (xref["link_base"], accession,
                               xref.get("link_postfix") or "")
        rows.append({
            "id": short_form,
            "label": label,
            "db": site.get("symbol") or site.get("short_form") or "",
            "db_label": site.get("label") or "",
            "site_id": site.get("short_form") or "",
            "accession": accession,
            "is_data_source": bool(xref.get("is_data_source")),
            "link": link,
        })
    return _xref_filter_by_db(rows, db)[0]


async def _fetch_term_info_docs(session, ids):
    """One Solr request for many ids -> ``{short_form: parsed term_info}``.

    Batched on purpose: the reverse lookup checks up to ``XREF_MAX_CANDIDATES``
    terms, and doing that as N round trips would make the honest confirmation
    step expensive enough to be tempting to skip.
    """
    ids = [i for i in ids if i]
    if not ids:
        return {}
    # Backslash first: escaping the quote before the backslash would leave a
    # trailing `\` escaping the *closing* quote, giving an unterminated phrase
    # and a Solr 400.
    clause = " OR ".join(
        '"%s"' % i.replace("\\", "\\\\").replace('"', '\\"') for i in ids)
    params = {"q": "id:(%s)" % clause, "defType": "lucene",
              "fl": "id,term_info", "rows": str(len(ids)), "wt": "json"}
    async with session.get(SOLR_JSON_URL, params=params) as resp:
        resp.raise_for_status()
        payload = await resp.json(content_type=None)
    out = {}
    for doc in payload.get("response", {}).get("docs", []):
        parsed = _parse_term_info(doc)
        if parsed is not None:
            out[doc.get("id")] = parsed
    return out


#: Query-string keys /xref reads. `site`, `database` and `dbs` are the near
#: misses this catches.
_XREF_PARAMS = frozenset({"id", "accession", "db"})


async def handle_xref(request):
    """GET /xref?id=<VFB id>   |   GET /xref?accession=<external id>[&db=<site>]

    Both directions of the VFB id <-> external accession mapping:

        {"query", "direction", "rows": [...], "count", "candidates_checked"}

    ``direction`` is ``id_to_accession`` or ``accession_to_id``, and
    ``candidates_checked`` is how many terms were opened and confirmed (1 in the
    forward direction, up to ``XREF_MAX_CANDIDATES`` in the reverse one).

    Each row carries ``id``, ``label``, ``db``, ``db_label``, ``site_id``,
    ``accession``, ``is_data_source`` and a resolved ``link``.

    Cross-references are not indexed as fields on either Solr core — they live
    inside the ``term_info`` JSON — so the forward direction is one document
    fetch, and the reverse direction is the canonical ``/search`` for the
    accession followed by an exact confirmation against each candidate's own
    xref list. The confirmation is the point, not a formality: free-text search
    on a bare numeric bodyId will cheerfully rank a near-miss first, which is
    exactly how the MCP came to resolve one to the wrong neuron. A row is
    returned only if that term really does carry that accession.

    ``db`` is optional and matches a site's symbol ("hb"), short_form
    ("neuprint_JRC_Hemibrain_1point2point1") or label, in any capitalisation and
    ignoring punctuation and spacing. Failing an exact match it accepts any set
    of whole words from those names, so "flywire" finds ``flywire783``,
    "hemibrain" and "neuprint" find the neuprint sites, "catmaid" finds
    ``catmaid_l1em`` and "male-cns" finds ``male_cns_v0_9``. An exact name always
    wins outright, so ``db=fw`` still means the ``fw`` site alone. When ``db`` is
    given, the response carries ``db_matched`` and ``available_dbs``, and a
    ``db`` that matched nothing adds a warning — an empty ``rows`` under a filter
    should never be mistakable for "this term has no cross-references".

    Known limit of the reverse direction: it can only confirm a term that the
    search reached, and the only reason an accession is searchable at all is
    that VFB writes it into the label ("DA1_lPN_R (FlyEM-HB:1734350908)").
    Connectome bodyIds therefore resolve; an accession that appears in no
    indexed text — a short numeric id from a site VFB only links out to — will
    return no rows. This is a property of the index, not of the query:
    ``term_info`` is ``indexed=false`` on ``vfb_json`` and neither core has an
    accession field, so there is nothing better to query. Returning empty is
    the correct answer to give until one exists; the alternative would be to
    return the best-ranked guess, which is the failure this endpoint exists to
    avoid.
    """
    from . import search_config as _sc

    term_id = (request.query.get("id") or "").strip()
    accession = (request.query.get("accession") or "").strip()
    db = (request.query.get("db") or "").strip() or None

    if bool(term_id) == bool(accession):
        return web.json_response(
            {"error": "Provide exactly one of: id (VFB id -> accessions) or "
                      "accession (external accession -> VFB id)"}, status=400)
    if max(len(term_id), len(accession), len(db or "")) > MAX_ID_LEN:
        return web.json_response(
            {"error": "id, accession and db must each be at most %d characters"
                      % MAX_ID_LEN}, status=400)

    # JSON rather than "|".join: `accession` and `db` are free text (only a
    # length cap validates them), so a bare join is not injective —
    # `?accession=A|B` and `?accession=A&db=B|` both flatten to
    # `xref||A|B|`, which is one cache entry answering two different
    # questions. /search's key gets away with the join because every
    # component there is validated to a fixed shape first; this one is not,
    # and a cache that conflates requests is a correctness bug, not a
    # performance one.
    cache_key = "xref|" + json.dumps(
        [term_id, accession, db or ""], separators=(",", ":"))

    rcache = request.app["result_cache"]
    coalescer = request.app["coalescer"]

    warnings = _unknown_param_warnings(request, _XREF_PARAMS)

    def finish(result):
        return web.json_response(_with_warnings(_cap_result_rows(result), warnings))

    cached = rcache.get(cache_key)
    if cached is not None:
        return finish(cached)

    fut, is_owner = await coalescer.get_or_create(cache_key)
    if not is_owner:
        try:
            return finish(await fut)
        except Overloaded as exc:
            return _overloaded_response(exc)
        except Exception as exc:
            return _failure_response("Xref lookup failed", exc, cache_key,
                                     coalesced=True)

    stats = request.app["search_stats"]
    sem = request.app["search_semaphore"]

    # Same Solr concurrency budget as /search, deliberately: these are the two
    # endpoints that talk to Solr directly, so they should queue against each
    # other rather than each getting a private allowance that Solr never agreed
    # to.
    if sem.locked():
        stats["queued"] += 1
    # Single try to the end — same reason as /search: the wait for a slot is the
    # long window where the key is registered and the future is not yet settled.
    try:
        try:
            await asyncio.wait_for(
                sem.acquire(), timeout=request.app["search_queue_wait"])
        except asyncio.TimeoutError:
            stats["shed"] += 1
            return await _shed(coalescer, fut, cache_key,
                               "Search overloaded, please retry later")

        stats["in_flight"] += 1
        try:
            session = request.app["http"]
            if term_id:
                infos = await _fetch_term_info_docs(session, [term_id])
                all_rows = []
                for short_form, info in infos.items():
                    all_rows.extend(_xref_rows(short_form, info))
                candidates = list(infos)
            else:
                # No `limit`: the sorter ranks the whole candidate set either
                # way, so truncating before de-duplication would only make
                # XREF_MAX_CANDIDATES mean an unpredictable number of *terms*.
                ranked, _total, _block, _n, _distinct = await _solr_search_ranked(
                    request.app, accession, _sc.DEFAULT_ROWS)
                # One term can occupy several ranked rows — refine_results
                # explodes a term into one row per matching synonym for
                # display. De-duplicate (order-preserving) or the same term is
                # fetched, confirmed and returned once per synonym.
                candidates = list(dict.fromkeys(
                    r.get("short_form") for r in ranked
                    if r.get("short_form")))[:XREF_MAX_CANDIDATES]
                infos = await _fetch_term_info_docs(session, candidates)
                want = accession.lower()
                all_rows = []
                for short_form in candidates:   # keep the search's rank order
                    info = infos.get(short_form)
                    if info is None:
                        continue
                    # The accession confirmation comes first in both directions,
                    # so `available_dbs` lists the databases that really do hold
                    # *this* accession, not every database the candidate terms
                    # happen to be cross-referenced to.
                    all_rows.extend(row for row in _xref_rows(short_form, info)
                                    if row["accession"].lower() == want)
        finally:
            stats["in_flight"] -= 1
            sem.release()

        rows, db_matched = _xref_filter_by_db(all_rows, db)

        result = {
            "query": term_id or accession,
            "direction": "id_to_accession" if term_id else "accession_to_id",
            "rows": rows,
            "count": len(rows),
            "candidates_checked": len(candidates),
        }
        if db:
            # Only present when a filter was asked for, so the unfiltered
            # response shape is exactly what it was before.
            available = _xref_available_dbs(all_rows)
            result["db"] = db
            result["db_matched"] = sorted(db_matched or ())
            result["available_dbs"] = available
            if not db_matched:
                names = ", ".join(
                    e["db"] for e in available if e["db"]) or "none"
                result["warnings"] = [
                    "db=%r matched no cross-reference on this result, so the "
                    "empty row list is a filter miss rather than an answer "
                    "about the data. Databases actually present here: %s. "
                    "`db` accepts a site's symbol (fw), its short_form "
                    "(flywire783), its label, or any whole word of those "
                    "(flywire, hemibrain, neuprint, catmaid) — or omit `db` "
                    "to see every cross-reference." % (db, names)
                ]
        result = _cap_result_rows(result)
        rcache.put(cache_key, result)
        stats["served"] += 1
        await coalescer.remove(cache_key)
        fut.set_result(result)
        return finish(result)
    except Exception as exc:
        stats["failed"] += 1
        await coalescer.remove(cache_key)
        if not fut.done():
            fut.set_exception(exc)
        return _failure_response("Xref lookup failed", exc, cache_key)
    finally:
        _abandon(coalescer, fut, cache_key)


# ---------------------------------------------------------------------------
# /combine — set algebra over the results of several queries
#
# The endpoint is thin on purpose. Everything that can be decided without the
# network — parsing, precedence, bracketing, the set algebra, the explanations,
# the lossless column merge — lives in `vfbquery.combine`, which imports nothing
# but the standard library and can therefore be unit-tested at full speed and
# reused by the client to explain an expression before it is sent. What is left
# here is the part that genuinely needs the server: turning each named operand
# into rows, under the same cache, coalescer and backpressure as every other
# endpoint.
# ---------------------------------------------------------------------------

#: How many operands one expression may name. Not a parser limit — the parser is
#: happy with any number — but a cost limit: every operand is a separate query
#: against Neo4j or Solr, issued concurrently, and one request that fans out to
#: fifty is a denial of service against the other seventy-nine people using the
#: service. Twelve is well past any expression a human writes by hand (the
#: documented use cases top out at four) while still leaving room for a client
#: that generates them.
MAX_COMBINE_OPERANDS = _int_env("VFBQUERY_MAX_COMBINE_OPERANDS", 12)

#: Longest accepted expression. Guards the tokeniser against a megabyte of
#: brackets; 2000 characters is roughly 150 operators.
MAX_COMBINE_EXPR_LEN = 2000


def _parse_operand_spec(name, raw):
    """Turn one ``name=<spec>`` parameter into a dict describing what to run.

    Three forms, distinguished by their prefix:

        a=NeuronsPartHere:FBbt_00007401   run a query — any /run_query type
        a=search:kenyon cell              run a free-text /search
        a=ids:VFB_00000001,VFB_00000002   a literal set, no query at all

    The lowercase prefixes cannot collide with a query type: every key of
    QUERY_TYPE_MAP is CamelCase, and the query-type branch is tried first
    regardless, so a query type called `search` would still win.

    `ids:` exists because it is the only way to bring an outside set into the
    algebra — a list from a paper's supplementary table, a hand-curated set of
    neurons, or the ids of a previous /combine result — and because it makes the
    endpoint testable without a network.
    """
    raw = (raw or "").strip()
    if not raw:
        raise combine.CombineError(
            f"Operand '{name}' has no query. Give it one, e.g. "
            f"{name}=NeuronsPartHere:FBbt_00007401")

    head, sep, rest = raw.partition(":")
    head, rest = head.strip(), rest.strip()
    if not sep:
        raise combine.CombineError(
            f"Operand '{name}' = {raw!r} is not a query. Expected "
            "'<QueryType>:<id>' (e.g. NeuronsPartHere:FBbt_00007401), "
            "'search:<text>' or 'ids:<id>,<id>'.")

    if head in QUERY_TYPE_MAP:
        if not rest and QUERY_TYPE_MAP[head] != "get_all_datasets":
            raise combine.CombineError(
                f"Operand '{name}' = {raw!r} names the query type but no term. "
                f"Expected {head}:<id>.")
        if len(rest) > MAX_ID_LEN:
            raise combine.CombineError(
                f"Operand '{name}': id is longer than {MAX_ID_LEN} characters.")
        return {"kind": "query", "query_type": head, "id": rest,
                "label": f"{head} of {rest}" if rest else head, "raw": raw}

    if head == "search":
        if not rest:
            raise combine.CombineError(
                f"Operand '{name}': search needs some text, e.g. "
                f"{name}=search:kenyon cell")
        if len(rest) > MAX_QUERY_LEN:
            raise combine.CombineError(
                f"Operand '{name}': search text is longer than "
                f"{MAX_QUERY_LEN} characters.")
        return {"kind": "search", "query": rest,
                "label": f"search for {rest!r}", "raw": raw}

    if head == "ids":
        ids = [token.strip() for token in rest.replace(";", ",").split(",")]
        ids = [token for token in ids if token]
        if not ids:
            raise combine.CombineError(
                f"Operand '{name}': ids needs at least one id, e.g. "
                f"{name}=ids:VFB_00000001,VFB_00000002")
        return {"kind": "ids", "ids": ids,
                "label": f"a list of {len(ids)} ids", "raw": raw}

    raise combine.CombineError(
        f"Operand '{name}': unknown query type {head!r}. Use one of the "
        f"/run_query types, 'search:' or 'ids:'. Available query types: "
        f"{', '.join(sorted(QUERY_TYPE_MAP))}")


#: Headers synthesised for the operand kinds that do not come from a query
#: function. `type: selection_id` is the contract `combine.id_column` reads, so
#: declaring it here is what lets a search result or a pasted id list combine on
#: the same axis as a query table instead of falling through to a guess.
_SEARCH_HEADERS = {
    "short_form": {"title": "Add to search", "type": "selection_id", "order": 0},
    "label": {"title": "Name", "type": "markdown", "order": 1},
    # Declared so the IRI that `_combinable_search_rows` moves out of `id` is a
    # described column rather than an undeclared extra key.
    "iri": {"title": "IRI", "type": "text", "order": 2},
}
_IDS_HEADERS = {
    "id": {"title": "Add to search", "type": "selection_id", "order": 0},
}


def _short_form_of(row):
    """The short form for a search row, from ``short_form`` or the IRI tail.

    Solr's ``id`` for an ontology term is the full OBO IRI and ``short_form`` is
    a separate field, so the field is normally there to be read; the IRI tail is
    only a fallback for a doc that somehow lacks it.
    """
    short_form = row.get("short_form")
    if short_form:
        return str(short_form)
    raw = str(row.get("id") or "")
    if "://" in raw:
        return raw.rsplit("/", 1)[-1].rsplit("#", 1)[-1]
    return raw


def _combinable_search_rows(rows):
    """Copy search rows with ``id`` rewritten to the short form.

    ``/search`` rows come straight from Solr, where ``id`` is the full OBO IRI
    (``http://purl.obolibrary.org/obo/FBbt_00003748``) and ``short_form`` is a
    separate field. ``ids:`` and ``run_query`` operands both carry the short form
    in ``id``, so a client reading ``row["id"]`` off a combined table got two
    different shapes depending on which operands the expression happened to use.
    The join itself was never wrong — ``_SEARCH_HEADERS`` declares ``short_form``
    as the ``selection_id`` — but the visible data column was inconsistent.

    Rows are **copied, never mutated**: the dict being reshaped here is the one
    sitting in the shared ``/search`` cache entry, and ``/search``'s own
    documented output keeps the IRI in ``id``. The IRI is preserved under ``iri``
    so nothing is lost, which is the same no-data-loss rule the column union in
    :mod:`combine` follows.
    """
    out = []
    for row in rows:
        if not isinstance(row, dict):
            out.append(row)
            continue
        new = dict(row)
        short_form = _short_form_of(row)
        raw_id = row.get("id")
        if short_form and raw_id != short_form:
            new["id"] = short_form
            if raw_id:
                new["iri"] = raw_id
        out.append(new)
    return out


def _search_result_for_combine(result):
    """Shape a cached ``/search`` payload as a combinable table (non-mutating)."""
    shaped = dict(result)
    rows = result.get("rows")
    if isinstance(rows, list):
        shaped["rows"] = _combinable_search_rows(rows)
    shaped["headers"] = _SEARCH_HEADERS
    return shaped


async def _run_query_payload(request, short_form, query_type):
    """Run one /run_query and return its payload dict rather than a Response.

    Deliberately keyed exactly as `handle_run_query` keys it, so an operand and
    a direct call to /run_query for the same thing share one cache entry and one
    in-flight computation. At a workshop where forty people run the same
    documented example that is the difference between forty Neo4j queries and
    one.
    """
    func_name = QUERY_TYPE_MAP[query_type]
    if func_name == "get_all_datasets":
        key = "run_query::AllDatasets"
    else:
        key = f"run_query:{short_form}:{query_type}"
    # Paged functions key on their window. Combine always wants the whole
    # answer, which is offset=0/limit=0 — the same window a bare /run_query
    # asks for, so the cache is still shared.
    if func_name in PAGED_QUERY_FUNCS:
        key = f"{key}:0:0"

    rcache = request.app["result_cache"]
    coalescer = request.app["coalescer"]

    cached = rcache.get(key)
    if cached is not None:
        return cached

    fut, is_owner = await coalescer.get_or_create(key)
    if not is_owner:
        return await fut

    tracker = request.app["tracker"]
    max_queue = request.app.get("max_queue_depth")
    if max_queue:
        snap = tracker.snapshot
        if snap["waiting"] >= max_queue:
            # Raise rather than return a Response: the caller is holding N of
            # these in an asyncio.gather and needs one place to turn any of them
            # into the 503. _shed settles the coalescer future for the waiters.
            await _shed(coalescer, fut, key,
                        "Server overloaded, please retry later", retry_after="30")
            raise Overloaded("Server overloaded, please retry later", "30")

    pool = request.app["pool"]
    sem = request.app["semaphore"]
    await tracker.enter_queue()
    started = False
    try:
        async with sem:
            await tracker.leave_queue_start_work()
            started = True
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                pool, _run_query, short_form, func_name, False, 0, 0)
        if func_name in PAGED_QUERY_FUNCS:
            result = _cap_result_rows(result)
        else:
            result = _prepare_full_for_cache(result)
        rcache.put(key, result)
        await coalescer.remove(key)
        fut.set_result(result)
        return result
    except Exception as exc:
        await coalescer.remove(key)
        if not fut.done():
            fut.set_exception(exc)
        raise
    finally:
        _abandon(coalescer, fut, key)
        await tracker.finish_work(started=started)


async def _search_payload(request, text):
    """Run one /search and shape it as a combinable table."""
    from . import search_config as _sc

    # Nine slots, in the same order as `handle_search`'s key. The eighth —
    # `str(unique)` — was missing here, which meant a `search:` operand and a
    # direct `/search` for the same text computed and stored the same answer
    # under two different keys and never shared one. `unique` is False below,
    # so this key now collides (correctly) with `/search?query=<text>`.
    key = "|".join(["search", text, str(_sc.DEFAULT_ROWS), "None", str(False),
                    "", "", "", ""])
    rcache = request.app["result_cache"]
    cached = rcache.get(key)
    if cached is not None:
        return _search_result_for_combine(cached)

    stats = request.app["search_stats"]
    sem = request.app["search_semaphore"]
    if sem.locked():
        stats["queued"] += 1
    try:
        await asyncio.wait_for(sem.acquire(),
                               timeout=request.app["search_queue_wait"])
    except asyncio.TimeoutError:
        stats["shed"] += 1
        raise Overloaded("Search overloaded, please retry later")
    stats["in_flight"] += 1
    try:
        ranked, total, block, n_docs, distinct = await _solr_search_ranked(
            request.app, text, _sc.DEFAULT_ROWS)
    finally:
        stats["in_flight"] -= 1
        sem.release()

    result = _cap_result_rows({
        "query": text, "rows": ranked, "count": total,
        "distinct_terms": distinct, "unique": False,
        "solr_num_found": block.get("numFound"), "rows_fetched": n_docs,
    })
    rcache.put(key, result)
    stats["served"] += 1
    return _search_result_for_combine(result)


async def _fetch_operand(request, name, spec):
    """Resolve one operand spec to an `OperandResult`."""
    if spec["kind"] == "ids":
        payload = {"headers": _IDS_HEADERS,
                   "rows": [{"id": i} for i in spec["ids"]],
                   "count": len(spec["ids"])}
    elif spec["kind"] == "search":
        payload = await _search_payload(request, spec["query"])
    else:
        payload = await _run_query_payload(request, spec["id"],
                                           spec["query_type"])
    try:
        return combine.OperandResult(name, payload, spec=spec["raw"],
                                     description=spec["label"])
    except combine.CombineError as exc:
        # Re-raised with the operand named. Without this the user is told that
        # "a result" has no identifiable term column while looking at an
        # expression with four of them.
        raise combine.CombineError(
            f"Operand '{name}' ({spec['raw']}) cannot take part in a "
            f"combination: {exc}") from exc


#: Query-string keys `/combine` consumes itself; everything else is an operand
#: name. Spelling the reserved set out is what lets operands be named freely
#: (`calyx`, `lh`, `pn`) instead of forcing a `op1=`/`op2=` convention that makes
#: an expression unreadable.
#:
#: Three of these — `offset`, `order_by`, `force_refresh` — are **reserved but
#: not implemented**: the endpoint ignores them today. That is deliberate and is
#: the cheaper half of a decision made once. Adding paging or caller-chosen
#: ordering later is a small change; discovering then that somebody's saved
#: expression names an operand `offset` — and that honouring the new parameter
#: silently changes what their expression means — is not. Reserving the name now
#: costs a user the inconvenience of picking a different operand name; reserving
#: it later costs them a wrong answer. Either implement one of these or leave it
#: here; do not quietly free it.
_COMBINE_RESERVED = frozenset({
    "expr", "expression", "q", "universe", "limit", "offset",
    "require_complete", "explain_only", "order_by", "force_refresh",
})


class _StubOperand:
    """Just enough of an OperandResult for `explain_only` to describe a query it
    has deliberately not run."""

    def __init__(self, name, description):
        self.name = name
        self.description = description


async def handle_combine(request):
    """GET /combine?expr=<expression>&<name>=<query>&...

    Set algebra over the rows of two or more queries, compared on each row's
    term id.

        /combine?expr=calyx AND lh
                &calyx=NeuronsPartHere:FBbt_00007401
                &lh=NeuronsPartHere:FBbt_00007053

    Operators: OR AND NOT XOR NAND NOR XNOR, plus unary NOT, plus brackets, plus
    plain-English aliases ("but not", "in both", "either but not both") and
    symbols (| & - ^). Precedence, loosest first: OR/NOR, XOR/XNOR, AND/NAND/NOT
    — all left-associative. The response echoes the grouping actually used, so a
    user can check it rather than assume it.

    The answer carries its own explanation: a step-by-step trace with the size
    of every intermediate set, a one-sentence plain-English reading of the whole
    expression, and warnings for the three ways a combination is silently wrong
    (a truncated operand, two sides in different id namespaces, and a complement
    against an implicit universe).
    """
    query_params = request.query

    expr = query_params.get("expr") or query_params.get("expression") \
        or query_params.get("q")
    if not expr or not expr.strip():
        return web.json_response({
            "error": "Missing required parameter: expr",
            "example": ("/combine?expr=a AND b"
                        "&a=NeuronsPartHere:FBbt_00007401"
                        "&b=NeuronsPartHere:FBbt_00007053"),
        }, status=400)
    if len(expr) > MAX_COMBINE_EXPR_LEN:
        return web.json_response(
            {"error": f"expr must be at most {MAX_COMBINE_EXPR_LEN} characters"},
            status=400)

    # ---- operand specs ----
    specs = {}
    try:
        for name in query_params:
            if name in _COMBINE_RESERVED:
                continue
            specs[name] = _parse_operand_spec(name, query_params[name])
    except combine.CombineError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    # Reserved names are skipped above so they cannot be mistaken for operands.
    # For the three that are reserved but not yet implemented that skip is the
    # whole behaviour: the caller's `&offset=100` is neither an operand nor a
    # page, and the response looked identical either way. Say which.
    param_warnings = [
        "%s is reserved but not implemented; it was ignored (it is refused as "
        "an operand name so that implementing it later cannot silently change "
        "what an existing expression means)" % name
        for name in ("offset", "order_by", "force_refresh")
        if query_params.get(name)
    ]
    for flag in ("explain_only", "require_complete"):
        warn = _flag_warning(request, flag)
        if warn:
            param_warnings.append(warn)

    if not specs:
        return web.json_response({
            "error": "No operands given. Every name in the expression needs a "
                     "query of its own, e.g. &a=NeuronsPartHere:FBbt_00007401",
        }, status=400)
    if len(specs) > MAX_COMBINE_OPERANDS:
        return web.json_response({
            "error": f"Too many operands ({len(specs)}); at most "
                     f"{MAX_COMBINE_OPERANDS} per expression. Each one is a "
                     "separate query, so this is a limit on how much work one "
                     "request may ask for. Combine in stages: run part of the "
                     "expression, then feed its ids back in with 'ids:'.",
        }, status=400)

    # ---- parse ----
    try:
        tree = combine.parse(expr, known_names=set(specs))
    except combine.CombineError as exc:
        return web.json_response({"error": str(exc), "expression": expr},
                                 status=400)

    used = sorted(set(tree.names()))
    unused = sorted(set(specs) - set(used))

    universe_spec = None
    if query_params.get("universe"):
        try:
            universe_spec = _parse_operand_spec("universe",
                                                query_params["universe"])
        except combine.CombineError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    # ---- explain without running anything ----
    # The whole point of the explanation is that a user can check the reading
    # *before* paying for the queries; explain_only makes that a request of its
    # own so a client can offer "what will this do?" as a button.
    if _query_flag(request, "explain_only"):
        return web.json_response(_with_warnings({
            "expression": expr,
            "as_read": combine.to_expression(tree),
            "plain_english": combine.plain_english(
                tree, {n: _StubOperand(n, specs[n]["label"]) for n in used}),
            "operands": {n: specs[n]["raw"] for n in used},
            "unused_operands": unused,
            "universe_note": combine.UNIVERSE_NOTE,
        }, param_warnings))

    try:
        limit = int(query_params.get("limit", 0) or 0)
    except ValueError:
        return web.json_response({"error": "limit must be an integer"},
                                 status=400)
    require_complete = _query_flag(request, "require_complete")

    # ---- run the operands ----
    # Concurrently: they are independent, and the alternative is that a
    # four-operand expression takes four times as long as the slowest one for no
    # reason. The pool semaphore and the queue-depth guard still bound the work.
    jobs = [(name, specs[name]) for name in used]
    if universe_spec is not None:
        jobs.append(("universe", universe_spec))
    try:
        fetched = await asyncio.gather(
            *[_fetch_operand(request, name, spec) for name, spec in jobs])
    except Overloaded as exc:
        return _overloaded_response(exc)
    except combine.CombineError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:
        return _failure_response("Combine failed while running its queries",
                                 exc, f"combine {expr!r}")

    operands = {name: result for (name, _spec), result in zip(jobs, fetched)}
    universe_operand = operands.pop("universe", None)

    warnings = list(param_warnings)
    for name in used:
        operand = operands[name]
        if not operand.by_id:
            warnings.append(
                f"'{name}' ({operand.description}) returned nothing. Anything "
                "AND-ed with it is empty and anything NOT-ed by it is "
                "unchanged, so check this query on its own before reading the "
                "combination as a biological result.")
        if operand.truncated:
            message = (
                f"'{name}' ({operand.description}) was cut short: it has "
                f"{operand.reported_count} results but only "
                f"{operand.rows_returned} were returned. Any combination using "
                "it is unreliable — an AND can silently lose members and a NOT "
                "can silently keep them. Narrow the query, or re-run with "
                "require_complete=true to make this an error instead of a "
                "warning.")
            if require_complete:
                return web.json_response(
                    {"error": message, "operand": name}, status=409)
            warnings.append(message)
        if operand.rows_without_id:
            warnings.append(
                f"'{name}': {operand.rows_without_id} row(s) had no value in "
                f"the '{operand.id_column}' column and were left out of the "
                "comparison.")

    if universe_operand is not None:
        universe = combine.Universe(
            universe_operand.ids, "explicit",
            f"the {len(universe_operand.ids)} terms returned by "
            f"{universe_spec['label']}")
        operands["universe"] = universe_operand   # so its columns survive
    else:
        universe = combine.implicit_universe(
            {n: operands[n] for n in used})

    steps = []
    try:
        result_ids = combine.evaluate(tree, operands, universe, steps, warnings)
    except combine.CombineError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    # Column order follows the expression, so the left-hand query's columns come
    # first — which is what someone reading `calyx AND lh` expects to see.
    order = list(used) + (["universe"] if universe_operand is not None else [])
    rows = combine.build_rows(result_ids, operands, order)
    headers = combine.merge_headers(operands, order, rows)
    total = len(rows)
    if limit and limit > 0:
        rows = rows[:limit]

    if not result_ids and not warnings:
        warnings.append(
            "The combination is empty. That can be a real biological result, "
            "but check the step counts below first: if one side is 0 the query "
            "itself found nothing, and if both sides are large but the overlap "
            "is 0 the two queries are probably returning different kinds of "
            "thing (classes vs individual images, say) that can never match.")

    result = {
        "expression": expr,
        "as_read": combine.to_expression(tree),
        "plain_english": combine.plain_english(tree, operands),
        "steps": steps,
        "headers": headers,
        "rows": rows,
        "count": total,
        "operands": {
            name: {
                "query": specs[name]["raw"],
                "description": operands[name].description,
                "id_column": operands[name].id_column,
                "rows_returned": operands[name].rows_returned,
                "distinct_terms": len(operands[name].by_id),
                "reported_count": operands[name].reported_count,
                "truncated": operands[name].truncated,
            } for name in used
        },
        "universe": {
            "source": universe.source,
            "size": len(universe.ids),
            "description": universe.description,
            "note": combine.UNIVERSE_NOTE,
        },
    }
    if unused:
        result["unused_operands"] = unused
        warnings.append(
            "Defined but never used in the expression: "
            f"{', '.join(unused)}. They were not run.")
    if limit and limit > 0 and total > limit:
        result["limit"] = limit
        result["capped"] = True
    if warnings:
        result["warnings"] = warnings
    return web.json_response(_cap_result_rows(result))


# ---------------------------------------------------------------------------
# / and /docs.json — interactive API documentation
#
# The server's default page (in the style of the VFB-hosted CATMAID /apis/
# pages): every endpoint with its parameters, pre-filled runnable examples
# and live results. Content lives in api_docs.py; these handlers only
# assemble the vocabularies the spec cannot know statically (the run_query
# query types and the CATMAID command registry — both in-process, no
# network) and cache the result for the life of the process.
# ---------------------------------------------------------------------------

def _docs_spec():
    global _DOCS_SPEC_CACHE
    try:
        return _DOCS_SPEC_CACHE
    except NameError:
        from . import api_docs
        from .catmaid_client import list_catmaid_commands
        _DOCS_SPEC_CACHE = api_docs.build_docs_spec(
            VFBQUERY_VERSION,
            query_types=list(QUERY_TYPE_MAP),
            catmaid_commands=list_catmaid_commands())
        return _DOCS_SPEC_CACHE


async def handle_docs_html(request):
    """GET / — interactive API documentation."""
    from . import api_docs
    return web.Response(text=api_docs.DOCS_HTML, content_type="text/html",
                        charset="utf-8")


async def handle_docs_json(request):
    """GET /docs.json — the machine-readable endpoint catalogue."""
    return web.json_response(_docs_spec())


# ---------------------------------------------------------------------------
# /catmaid — pass-through to the VFB-hosted CATMAID instances
#
# GET /catmaid                        list hosted instances (catmaid.json + KB
#                                     xref sites)
# GET /catmaid/{instance}             one instance's metadata + the command
#                                     registry
# GET /catmaid/{instance}/{command}   run one read-only CATMAID command;
#                                     `ids` (comma-separated) accepts CATMAID
#                                     skeleton ids and/or VFB ids, `project`
#                                     picks a project id, `raw=true` returns
#                                     the untouched CATMAID response, and any
#                                     other parameter is forwarded to CATMAID
#                                     verbatim.
# POST /catmaid/{instance}/{command}  identical to the GET, but parameters —
#                                     `ids` in particular — travel in the
#                                     request body instead of the query
#                                     string: a JSON object, or an
#                                     application/x-www-form-urlencoded /
#                                     multipart form. `project` and `raw`
#                                     are still read from the query string
#                                     either way, since they are view flags
#                                     rather than command payload. This is
#                                     the only way to run a bulk-id command
#                                     (`compact_detail`,
#                                     `annotations_for_skeletons`, ...) over
#                                     more ids than fit under a proxy's
#                                     header/URL length limit — CATMAID
#                                     itself already receives these as a
#                                     POST body (see id_params in
#                                     catmaid_client.CATMAID_COMMANDS); only
#                                     the client-facing transport was
#                                     GET-only. A GET and an equivalent POST
#                                     for the same instance/command/ids
#                                     share one cache entry (method is not
#                                     part of the cache key).
#
# The heavy lifting — instance registry, id conversion through the KB xrefs,
# neuron-id bridging and the response envelope — lives in catmaid_client;
# these handlers only parse the request and ride the shared dispatch
# machinery (cache, coalescing, queue, compute budget). The envelope is what
# gets cached; `raw` is applied by post_fn so both views share one cache
# entry.
# ---------------------------------------------------------------------------

#: Query-string keys the /catmaid/{instance}/{command} handler itself reads.
#: Everything else is forwarded to CATMAID, so no unknown-param warnings.
_CATMAID_CONTROL_PARAMS = frozenset({"project", "raw"})

_CATMAID_INSTANCE_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,31}$")
_CATMAID_COMMAND_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def _run_catmaid_instances():
    """Execute list_catmaid_instances in a worker process."""
    from .catmaid_client import list_catmaid_instances
    return list_catmaid_instances()


def _run_catmaid_instance(instance):
    """One instance's metadata plus the command registry, in a worker."""
    from .catmaid_client import list_catmaid_instances, list_catmaid_commands
    listing = list_catmaid_instances()
    match = [i for i in listing["instances"] if i["id"] == instance]
    if not match:
        raise ValueError(
            "Unknown CATMAID instance '%s'. Hosted instances: %s"
            % (instance,
               ", ".join(sorted(i["id"] for i in listing["instances"]))))
    return {"instance": match[0], "commands": list_catmaid_commands(),
            "usage": "/catmaid/%s/{command}?ids=<skids and/or VFB ids>"
                     "[&project=<pid>][&raw=true]" % instance}


def _run_catmaid_command(instance, command, project, params):
    """Execute one CATMAID pass-through command in a worker process."""
    from .catmaid_client import run_catmaid_command
    return run_catmaid_command(instance, command, project=project, **params)


def _catmaid_raw_view(result):
    """post_fn for raw=true: unwrap the envelope, leave anything else alone."""
    if isinstance(result, dict) and "result" in result and "command" in result:
        return result["result"]
    return result


async def handle_catmaid_instances(request):
    """GET /catmaid — the hosted CATMAID instances and their metadata."""
    return await _dispatch_to_pool(
        request, "catmaid|instances", _run_catmaid_instances,
        known_params=frozenset(), client_error_types=(ValueError,))


async def handle_catmaid_instance(request):
    """GET /catmaid/{instance} — instance metadata + available commands."""
    instance = request.match_info["instance"].lower()
    if not _CATMAID_INSTANCE_RE.match(instance):
        return web.json_response({"error": "Malformed instance name"},
                                 status=400)
    return await _dispatch_to_pool(
        request, "catmaid|instance|%s" % instance, _run_catmaid_instance,
        instance, known_params=frozenset(), client_error_types=(ValueError,))


async def _catmaid_body_params(request):
    """Parse a POST body into a flat {name: value} dict of forward params.

    Accepts a JSON object — the natural choice for a bulk ``ids`` list,
    which travels as a real JSON array rather than a delimited string — or
    an ``application/x-www-form-urlencoded`` / ``multipart/form-data`` body
    (what a plain ``curl -d`` or an HTML form sends), matching whichever a
    caller finds convenient. A body-less POST (``compact_detail`` etc. take
    all their input via ``id=``, which can still be short enough for the
    query string) is fine and yields ``{}``.

    Raises :class:`ValueError` — turned into a 400 by the caller — on a
    JSON body that fails to parse or is not an object; there is nothing
    sensible to fall back to at that point.
    """
    if not request.can_read_body:
        return {}
    content_type = (request.content_type or "").split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        try:
            body = await request.json()
        except ValueError as exc:
            raise ValueError("Malformed JSON body: %s" % exc)
        if not isinstance(body, dict):
            raise ValueError(
                "JSON body must be an object of {parameter: value}, "
                "e.g. {\"ids\": [1, 2, 3]}")
        return body
    # Form-encoded — aiohttp reads x-www-form-urlencoded and multipart
    # here; any other content type (or none) comes back empty, same as an
    # unparsed GET query would.
    form = await request.post()
    out = {}
    for key in form.keys():
        values = form.getall(key)
        out[key] = values[0] if len(values) == 1 else values
    return out


async def handle_catmaid_command(request):
    """GET or POST /catmaid/{instance}/{command} — run one pass-through
    command. GET takes parameters from the query string; POST additionally
    accepts them in the request body (see :func:`_catmaid_body_params`),
    which is what a bulk id list needs once it is too long for a URL.
    `project` and `raw` are always read from the query string — they are
    view flags, not command payload, so there is no reason to make POST
    callers put them in the body too.
    """
    instance = request.match_info["instance"].lower()
    command = request.match_info["command"].lower()
    if not _CATMAID_INSTANCE_RE.match(instance):
        return web.json_response({"error": "Malformed instance name"},
                                 status=400)
    if not _CATMAID_COMMAND_RE.match(command):
        return web.json_response({"error": "Malformed command name"},
                                 status=400)

    project = (request.query.get("project") or "").strip() or None
    if project is not None and not project.isdigit():
        return web.json_response({"error": "project must be a numeric "
                                           "CATMAID project id"}, status=400)
    raw = (request.query.get("raw") or "").strip().lower() in (
        "1", "true", "yes")

    params = {}
    for key in set(request.query.keys()) - _CATMAID_CONTROL_PARAMS:
        values = request.query.getall(key)
        params[key] = values[0] if len(values) == 1 else values

    if request.method == "POST":
        try:
            body_params = await _catmaid_body_params(request)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        for key in _CATMAID_CONTROL_PARAMS:
            body_params.pop(key, None)
        params.update(body_params)

    # `raw` is deliberately NOT part of the key: both views come from the
    # one cached envelope, unwrapped by post_fn after cache retrieval.
    # The HTTP method is deliberately NOT part of the key either: GET and
    # POST are two transports for the same request, and a bulk id list
    # sent as a POST body should hit the same cache entry a short-enough
    # GET with the same ids would have.
    cache_key = "catmaid|%s|%s|%s|%s" % (
        instance, command, project or "",
        json.dumps(sorted(params.items()), separators=(",", ":")))

    return await _dispatch_to_pool(
        request, cache_key, _run_catmaid_command,
        instance, command, project, params,
        post_fn=_catmaid_raw_view if raw else None,
        known_params=None,  # everything unrecognised is forwarded to CATMAID
        client_error_types=(ValueError,))


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------


async def _term_info_for_preview(request, short_form):
    """The cached get_term_info result for a preview endpoint, or None.

    Goes through the same L1 cache, coalescer and worker pool as
    /get_term_info itself, so a preview never costs a second term lookup and
    a burst of unfurlers for one link collapses to one query.
    """
    key = f"term_info:{short_form}"
    response = await _dispatch_to_pool(request, key, _run_term_info, short_form)
    if response.status != 200:
        return None
    info = json.loads(response.body)
    # get_term_info answers 200 with an empty shell for an id it does not know
    # (every field null), so presence is not enough: without a Name there is
    # nothing to put on a card, and the caller should fall back to its own
    # redirect rather than be handed a blank preview.
    if not info or not info.get("Id") or not info.get("Name"):
        return None
    return info


async def handle_get_preview(request):
    """GET /get_preview?id=<short_form>

    The term's link-preview page: og:*/twitter:* tags, title, description
    and thumbnail rendered server-side, with a meta-refresh into the viewer.
    Meant to be served to unfurlers (Slackbot, Twitterbot, ...) in place of
    the viewer, which sets those tags only from JavaScript they never run.
    """
    short_form = (request.query.get("id") or "").strip()
    if not link_preview.is_term_id(short_form):
        return web.Response(text="Error: a VFB term id is required", status=400)
    info = await _term_info_for_preview(request, short_form)
    if info is None:
        return web.Response(text=f"No term found for id={short_form}", status=404)
    return web.Response(
        text=link_preview.render_preview_html(info),
        content_type="text/html",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def handle_get_preview_image(request):
    """GET /get_preview_image?id=<short_form>

    Redirects to the term's thumbnail, or the site logo when it has none:
    a stable id-keyed image URL for og:image, sitemaps, cards and the MCP.
    """
    short_form = (request.query.get("id") or "").strip()
    if not link_preview.is_term_id(short_form):
        return web.Response(text="Error: a VFB term id is required", status=400)
    info = await _term_info_for_preview(request, short_form)
    if info is None:
        return web.Response(text=f"No term found for id={short_form}", status=404)
    target = link_preview.first_thumbnail(info) or link_preview.DEFAULT_IMAGE
    raise web.HTTPFound(target, headers={"Cache-Control": "public, max-age=86400"})


def create_app(max_workers=None, max_concurrent=None, max_queue_depth=None,
               cache_ttl=None, search_concurrency=None, search_cpu_threads=None,
               search_queue_wait=None):
    """
    Build the aiohttp Application.

    Args:
        max_workers:     number of OS processes in the pool  (default: 10)
        max_concurrent:  max queries executing at once       (default: workers × 2)
        max_queue_depth: reject with 503 when waiting queue  (default: 200)
                         exceeds this depth (0 = unlimited)
        cache_ttl:       result cache TTL in seconds         (default: 300)
        search_concurrency:  concurrent /search Solr calls   (default: 40)
        search_cpu_threads:  threads ranking /search results (default: 4)
        search_queue_wait:   seconds a /search waits for a   (default: 10)
                             slot before 503
    """
    if search_queue_wait is None:
        search_queue_wait = float(os.getenv("VFBQUERY_SEARCH_QUEUE_WAIT",
                                            DEFAULT_SEARCH_QUEUE_WAIT))
    if search_concurrency is None:
        search_concurrency = int(os.getenv("VFBQUERY_SEARCH_CONCURRENCY",
                                           DEFAULT_SEARCH_CONCURRENCY))
    if search_cpu_threads is None:
        search_cpu_threads = int(os.getenv("VFBQUERY_SEARCH_CPU_THREADS",
                                           DEFAULT_SEARCH_CPU_THREADS))
    if max_workers is None:
        max_workers = int(os.getenv("VFBQUERY_WORKERS", DEFAULT_WORKERS))
    if max_concurrent is None:
        max_concurrent = int(os.getenv("VFBQUERY_MAX_CONCURRENT", max_workers * 2))
    if max_queue_depth is None:
        max_queue_depth = int(os.getenv("VFBQUERY_MAX_QUEUE_DEPTH", DEFAULT_MAX_QUEUE_DEPTH))
    if cache_ttl is None:
        cache_ttl = int(os.getenv("VFBQUERY_CACHE_TTL", "300"))

    app = web.Application(middlewares=[security_middleware])

    # Routes
    app.router.add_get("/", handle_docs_html)
    app.router.add_get("/docs.json", handle_docs_json)
    app.router.add_get("/get_term_info", handle_get_term_info)
    app.router.add_get("/run_query", handle_run_query)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/status", handle_status)

    # FlyBase & connectivity endpoints
    app.router.add_get("/resolve_entity", handle_resolve_entity)
    app.router.add_get("/find_stocks", handle_find_stocks)
    app.router.add_get("/resolve_combination", handle_resolve_combination)
    app.router.add_get("/find_combo_publications", handle_find_combo_publications)
    app.router.add_get("/list_connectome_datasets", handle_list_connectome_datasets)
    app.router.add_get("/query_connectivity", handle_query_connectivity)
    app.router.add_get("/get_predicted_neurotransmitters", handle_get_predicted_neurotransmitters)
    app.router.add_get("/get_known_neurotransmitters", handle_get_known_neurotransmitters)
    app.router.add_get("/get_hierarchy", handle_get_hierarchy)
    app.router.add_get("/get_hierarchy_html", handle_get_hierarchy_html)
    app.router.add_get("/get_preview", handle_get_preview)
    app.router.add_get("/get_preview_image", handle_get_preview_image)

    # Canonical free-text search (website-equivalent ranking)
    app.router.add_get("/search", handle_search)
    app.router.add_get("/facets", handle_facets)
    app.router.add_get("/xref", handle_xref)

    # Set algebra over query results
    app.router.add_get("/combine", handle_combine)

    # CATMAID pass-through
    app.router.add_get("/catmaid", handle_catmaid_instances)
    app.router.add_get("/catmaid/", handle_catmaid_instances)
    app.router.add_get("/catmaid/{instance}", handle_catmaid_instance)
    app.router.add_get("/catmaid/{instance}/", handle_catmaid_instance)
    app.router.add_get("/catmaid/{instance}/{command}", handle_catmaid_command)
    app.router.add_get("/catmaid/{instance}/{command}/", handle_catmaid_command)
    app.router.add_post("/catmaid/{instance}/{command}", handle_catmaid_command)
    app.router.add_post("/catmaid/{instance}/{command}/", handle_catmaid_command)

    _warn_unreachable_routes(app)

    # Store config for /status and handlers
    app["max_workers"] = max_workers
    app["max_concurrent"] = max_concurrent
    app["max_queue_depth"] = max_queue_depth or None  # 0 means unlimited
    app["search_concurrency"] = search_concurrency
    app["search_cpu_threads"] = search_cpu_threads
    app["search_queue_wait"] = search_queue_wait

    async def _cache_cleanup_loop(app):
        """Periodically evict expired result-cache entries."""
        cache = app["result_cache"]
        try:
            while True:
                await asyncio.sleep(60)
                n = cache.evict_expired()
                if n:
                    log.debug("Evicted %d expired result-cache entries", n)
        except asyncio.CancelledError:
            pass

    async def on_startup(app):
        log.info(
            "Starting process pool: %d workers, %d max concurrent queries, "
            "max queue depth: %s, cache TTL: %ds",
            max_workers, max_concurrent,
            max_queue_depth or "unlimited", cache_ttl,
        )
        app["pool"] = ProcessPoolExecutor(
            max_workers=max_workers, initializer=_init_worker
        )
        app["semaphore"] = asyncio.Semaphore(max_concurrent)
        app["tracker"] = QueueTracker()
        app["result_cache"] = ResultCache(ttl_seconds=cache_ttl)
        app["coalescer"] = RequestCoalescer()
        # /search resources — deliberately separate from the Neo4j pool so that
        # search latency is independent of connectivity-query load.
        app["search_semaphore"] = asyncio.Semaphore(search_concurrency)
        app["search_cpu"] = ThreadPoolExecutor(
            max_workers=search_cpu_threads, thread_name_prefix="search-rank"
        )
        app["http"] = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60),
            connector=aiohttp.TCPConnector(limit=search_concurrency),
        )
        app["search_stats"] = {
            "in_flight": 0, "queued": 0, "served": 0, "shed": 0, "failed": 0,
        }
        # Avoid setting attributes after startup (aiohttp deprecation warning)
        app["_scanner_probes"] = {"count": 0}
        app["_cache_cleanup_task"] = asyncio.ensure_future(_cache_cleanup_loop(app))

    async def on_cleanup(app):
        # Every lookup is `.get()`, because aiohttp runs on_cleanup even when
        # on_startup raised part-way through — and the keys above are set in
        # order, so a failure at, say, the ClientSession leaves "http" and
        # everything after it absent. Indexing would then raise KeyError from
        # the cleanup handler, and that KeyError is what the operator sees in
        # the logs instead of the startup exception that actually caused the
        # shutdown. Guarding here costs a few `if`s and keeps the real cause on
        # top.
        task = app.get("_cache_cleanup_task")
        if task is not None:
            task.cancel()
            # The loop suppresses CancelledError and returns, so awaiting it
            # normally completes — except when cancellation lands before the
            # coroutine ever ran a step (a startup failure immediately after
            # ensure_future), where the task ends up genuinely cancelled and
            # the await re-raises. Suppress it: we asked for the cancellation.
            try:
                await task
            except asyncio.CancelledError:
                pass
        session = app.get("http")
        if session is not None:
            await session.close()
        for key in ("search_cpu", "pool"):
            executor = app.get(key)
            if executor is not None:
                executor.shutdown(wait=False)
        log.info("Process pool shut down")

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    return app


# ---------------------------------------------------------------------------
# CLI entry-point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="VFBquery HA API server")
    parser.add_argument(
        "--port", type=int,
        default=int(os.getenv("VFBQUERY_PORT", "8080")),
        help="Port to listen on (default: 8080)",
    )
    parser.add_argument(
        "--host", type=str,
        default=os.getenv("VFBQUERY_HOST", "0.0.0.0"),
        help="Host to bind to (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--workers", type=int,
        default=int(os.getenv("VFBQUERY_WORKERS", DEFAULT_WORKERS)),
        help=f"Number of worker processes (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--max-concurrent", type=int,
        default=None,
        help="Max concurrent queries (default: workers × 2)",
    )
    parser.add_argument(
        "--max-queue-depth", type=int,
        default=None,
        help=f"Reject requests with 503 when queue exceeds this depth (default: {DEFAULT_MAX_QUEUE_DEPTH}, 0=unlimited)",
    )
    parser.add_argument(
        "--cache-ttl", type=int,
        default=None,
        help="Result cache TTL in seconds (default: 300)",
    )
    parser.add_argument(
        "--search-concurrency", type=int,
        default=None,
        help=f"Max concurrent /search Solr calls (default: {DEFAULT_SEARCH_CONCURRENCY})",
    )
    parser.add_argument(
        "--search-cpu-threads", type=int,
        default=None,
        help=f"Threads ranking /search results (default: {DEFAULT_SEARCH_CPU_THREADS})",
    )
    parser.add_argument(
        "--search-queue-wait", type=float,
        default=None,
        help=f"Seconds a /search waits for a slot before 503 (default: {DEFAULT_SEARCH_QUEUE_WAIT})",
    )
    parser.add_argument(
        "--mode", choices=("api", "circuit"),
        default=os.getenv("VFBQUERY_MODE", "api"),
        help="api: the main API (default). circuit: only /circuit_paths(/terms), serving "
             "the circuit graphs from VFBQUERY_CIRCUIT_DIR or VFBQUERY_CIRCUIT_ROOT "
             "(see vfbquery.circuit_api)",
    )
    args = parser.parse_args()

    if args.mode == "circuit":
        from .circuit_api import create_circuit_app
        log.info("VFBquery circuit server v%s starting on %s:%d",
                 VFBQUERY_VERSION, args.host, args.port)
        web.run_app(create_circuit_app(), host=args.host, port=args.port,
                    keepalive_timeout=75)
        return

    app = create_app(
        max_workers=args.workers,
        max_concurrent=args.max_concurrent,
        max_queue_depth=args.max_queue_depth,
        cache_ttl=args.cache_ttl,
        search_concurrency=args.search_concurrency,
        search_cpu_threads=args.search_cpu_threads,
        search_queue_wait=args.search_queue_wait,
    )

    log.info("VFBquery HA API v%s starting on %s:%d", VFBQUERY_VERSION, args.host, args.port)
    web.run_app(
        app,
        host=args.host,
        port=args.port,
        # No TCP-level timeout — queries can run for up to an hour.
        # The upstream nginx cache controls client-facing timeouts.
        keepalive_timeout=75,
    )


if __name__ == "__main__":
    main()
