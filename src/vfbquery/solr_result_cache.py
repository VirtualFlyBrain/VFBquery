"""
SOLR-based Result Caching for VFBquery

This module implements server-side caching by storing computed VFBquery results 
directly in the SOLR server, eliminating cold start delays for frequently 
requested terms.

The approach uses a dedicated SOLR collection 'vfbquery_cache' to store 
pre-computed results that can be retrieved instantly without expensive 
Neo4j queries and data processing.
"""

import functools
import json
import os
import re
import requests
import hashlib
import gzip
import base64
import time
import threading
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
import logging
from dataclasses import dataclass, asdict
import pandas as pd
from vfbquery.term_info_queries import NumpyEncoder

try:
    from importlib.metadata import version as get_distribution_version, PackageNotFoundError
except ImportError:
    try:
        from importlib_metadata import version as get_distribution_version, PackageNotFoundError
    except ImportError:
        get_distribution_version = None
        PackageNotFoundError = Exception

logger = logging.getLogger(__name__)

# --- Compressed cache payloads ---------------------------------------------
# Large query results (e.g. AllAlignedImages for whole-brain templates) serialise
# to hundreds of MB of JSON. Stored raw, they blew past the cache size cap, were
# never cached (so recomputed every call), and bloated the Solr index. We gzip the
# serialised envelope and base64-encode it so it still fits the text cache_data
# field. The marker prefix lets readers transparently handle both legacy
# plain-JSON entries and compressed ones, and shrinks the on-the-wire payload
# ~10-15x on every read.
_CACHE_GZIP_PREFIX = "gz:"


def _encode_cache_field(envelope_json: str) -> str:
    """Compress a serialised cache envelope for storage in the cache_data field."""
    packed = gzip.compress(envelope_json.encode("utf-8"), 6)
    return _CACHE_GZIP_PREFIX + base64.b64encode(packed).decode("ascii")


def _decode_cache_field(cached_field) -> str:
    """Return the serialised cache envelope from a stored cache_data value.

    Handles the Solr list-or-string shape and both payload formats: legacy plain
    JSON (returned unchanged) and ``gz:``-prefixed base64 gzip blobs.
    """
    if isinstance(cached_field, list):
        cached_field = cached_field[0] if cached_field else ""
    if isinstance(cached_field, str) and cached_field.startswith(_CACHE_GZIP_PREFIX):
        try:
            blob = base64.b64decode(cached_field[len(_CACHE_GZIP_PREFIX):])
            return gzip.decompress(blob).decode("utf-8")
        except Exception:
            # Corrupt/truncated gz payload: return the raw string rather than
            # raising an uncaught error that would abort cleanup/stats runs. The
            # caller's json.loads then fails, so the entry is treated as invalid
            # JSON (get_cached_result purges it; other callers skip it).
            logger.warning("Failed to decode compressed cache payload; treating as invalid", exc_info=True)
            return cached_field
    return cached_field



# --- Cache namespaces -------------------------------------------------------
# Every cache document id is "<prefix>vfb_query_<query_type>_<term_id>". In
# production the prefix is empty, which is what makes the deployed service and
# the released package share one warm cache.
#
# CI needs something different. A PR check must never write into that shared
# cache (experimental code would poison it for the live site), but running with
# the cache switched off entirely means every job pays full cold-query cost —
# tens of minutes of Neo4j/Owlery work per run, and perf assertions that grade
# a cold path nobody in production ever takes.
#
# VFBQUERY_CACHE_NAMESPACE resolves that: it moves *all* reads, writes and
# deletes for this process into a private id prefix. Experimental code can then
# write freely, because it is physically incapable of addressing a production
# document. Set it per branch (e.g. "ci-fix-connectivity") so one branch's
# results can never be served to another's tests.
#
# VFBQUERY_CACHE_NAMESPACE_FALLBACK adds a read-through: on a namespace miss,
# read the production document instead (never writing or purging it). That
# makes a brand-new namespace warm on its very first run. Use it for timing
# tests, where a production entry is a fair stand-in; leave it off for
# correctness tests, where reading production would hide the branch's own
# behaviour behind an entry produced by different code.

_NAMESPACE_SEPARATOR = "__"


def cache_namespace() -> str:
    """The private cache namespace for this process ('' means production).

    Sanitised to ``[a-z0-9_]`` because the id lands unescaped in a Solr ``q=id:``
    term, where characters like ``-``, ``:`` and whitespace change the query's
    meaning rather than matching literally. A branch name is therefore a safe
    thing to pass in. Evaluated per call so tests can toggle it via env.
    """
    raw = (os.getenv('VFBQUERY_CACHE_NAMESPACE', '') or '').strip().lower()
    if not raw:
        return ''
    return re.sub(r'[^a-z0-9]+', '_', raw).strip('_')[:48]


def cache_namespace_fallback() -> bool:
    """True when a namespace miss should fall back to reading production."""
    return os.getenv('VFBQUERY_CACHE_NAMESPACE_FALLBACK', 'false').lower() in (
        'true', '1', 'yes', 'on')


def cache_doc_id_for(query_type: str, term_id: str, namespace: Optional[str] = None) -> str:
    """Cache document id for a query, in the given namespace (None = current)."""
    ns = cache_namespace() if namespace is None else namespace
    prefix = f"ns_{ns}{_NAMESPACE_SEPARATOR}" if ns else ""
    return f"{prefix}vfb_query_{query_type}_{term_id}"


def cache_doc_glob(namespace: Optional[str] = None) -> str:
    """Solr id wildcard matching every cache document in a namespace.

    Note the production glob ``id:vfb_query_*`` does not match namespaced ids
    (they start ``ns_``), so the production cleanup sweep and stats report leave
    CI documents alone — and vice versa.
    """
    ns = cache_namespace() if namespace is None else namespace
    return f"ns_{ns}{_NAMESPACE_SEPARATOR}vfb_query_*" if ns else "vfb_query_*"


#: ``preview_results.status`` values. ``pending`` means the query has not been
#: run for this term yet (or could not finish), so ``count`` is -1 = "not
#: counted", which is *not* the same as 0 = "no matches". ``complete`` means the
#: rows are final, even if ``count`` is -1 because the exact total exceeded the
#: counting cap.
#:
#: The key is optional and always has been: entries written before this shipped
#: carry no ``status``, and the cache holds three months of them. Absence
#: therefore has to keep meaning "complete" — see :func:`preview_is_resolved`.
PREVIEW_STATUS_PENDING = 'pending'
PREVIEW_STATUS_COMPLETE = 'complete'

#: Key a query function sets on a dict result whose numbers are known to be
#: incomplete (``vfb_queries.PARTIAL_RESULT_KEY`` is the same string). Such a
#: result is returned to the caller but never written to the cache.
PARTIAL_RESULT_KEY = 'partial'


def result_is_partial(result) -> bool:
    """True for a dict result flagged as an underestimate."""
    return isinstance(result, dict) and bool(result.get(PARTIAL_RESULT_KEY))


def result_rows_missing(result) -> bool:
    """True for a dict result that reports rows (count > 0) but carries none.

    That is the shape of a query whose count query succeeded and whose main
    query failed: Neo4j's ``commit_list`` returns ``False``, which becomes an
    empty table. ``count >= 0`` alone would store it and serve "no rows" for
    the cache TTL (TransgeneExpressionHere on mushroom body, 2026-10).
    """
    if not isinstance(result, dict):
        return False
    rows = result.get('rows')
    if not isinstance(rows, list) or rows:
        return False
    try:
        return int(result.get('count', 0)) > 0
    except (TypeError, ValueError):
        return False


def preview_is_resolved(query: Dict[str, Any]) -> bool:
    """True when a query's preview holds a final answer.

    Prefers the explicit ``status`` and falls back to the ``count >= 0`` rule
    for entries written before ``status`` existed. The fallback is the reason
    this is a function rather than an inline comparison: read literally,
    ``count < 0`` also condemns a *complete* preview whose total was capped, so
    such a term could never be served from cache and was silently recomputed on
    every request.
    """
    preview_results = query.get('preview_results')
    if not isinstance(preview_results, dict):
        return False
    status = preview_results.get('status')
    if status == PREVIEW_STATUS_COMPLETE:
        return True
    if status == PREVIEW_STATUS_PENDING:
        return False
    return query.get('count', -1) >= 0


# Default visibility delay for cache writes, in milliseconds. Ten seconds is
# comfortably inside the 3-month TTL and well under the time a cold term_info
# takes to recompute, so a write is readable long before anything would want to
# read it back.
_DEFAULT_COMMIT_WITHIN_MS = 10000


def solr_write_params() -> Dict[str, str]:
    """Update-handler params that make a write *visible*, without blocking on it.

    A per-write ``commit=true`` is a hard flush: it blocks the request until the
    IndexWriter completes, and on a wedged writer (the soft-NFS ``write.lock``
    EIO failure mode) that stall propagates up — a cold-miss term such as a
    License individual then hangs and saturates the ha_api worker queue,
    surfacing as HTTP 503. So it is not the default.

    ``commit=false`` alone, however, is *not* a safe substitute here. It defers
    to the core's own ``autoSoftCommit``, and the production cache core
    (``vfb_json``) is configured with ``autoSoftCommit.maxTime: -1`` and
    ``autoCommit.openSearcher: false`` — no searcher is ever reopened on its own.
    Documents written that way are durable and the POST returns 200, but they
    never become searchable, so every read-back misses and every call is cold.
    That is what left ``get_term_info`` returning unresolved previews
    (``count: -1``, ``rows: []``) indefinitely rather than transiently.

    ``commitWithin`` is the middle ground the core *does* honour (its
    ``commitWithin`` is configured with ``softCommit: true``): the write returns
    immediately, and Solr opens a new searcher within the given window, batching
    concurrent writes into one flush. Override the window with
    ``VFBQUERY_SOLR_COMMIT_WITHIN_MS``, or force the old blocking behaviour with
    ``VFBQUERY_SOLR_WRITE_COMMIT=true``.
    """
    if os.getenv('VFBQUERY_SOLR_WRITE_COMMIT', 'false').lower() in ('1', 'true', 'yes', 'on'):
        return {"commit": "true"}
    try:
        within_ms = int(os.getenv('VFBQUERY_SOLR_COMMIT_WITHIN_MS', '') or _DEFAULT_COMMIT_WITHIN_MS)
    except ValueError:
        within_ms = _DEFAULT_COMMIT_WITHIN_MS
    # A non-positive window would mean "never", reintroducing the invisible-write
    # bug; clamp to the default instead.
    if within_ms <= 0:
        within_ms = _DEFAULT_COMMIT_WITHIN_MS
    return {"commit": "false", "commitWithin": str(within_ms)}


@dataclass
class CacheMetadata:
    """Metadata for cached results"""
    query_type: str          # 'term_info', 'instances', etc.
    term_id: str            # The queried term ID
    query_params: str       # Hashed parameters for unique identification
    created_at: str         # ISO timestamp
    expires_at: str         # ISO timestamp  
    result_size: int        # Size in bytes
    version: str            # VFBquery version

class SolrResultCache:
    """
    SOLR-based result caching system for VFBquery
    
    Stores computed query results in a dedicated SOLR collection to enable
    instant retrieval without expensive computation on cold starts.

    This cache layer is "best-effort"; if the Solr cache becomes unavailable,
    it will temporarily disable itself and continue serving live results. It
    will periodically probe Solr and re-enable itself when the service recovers.
    """
    
    # Dedicated query-cache Solr, reachable on port 80 (the ontology Solr's
    # native port is firewalled externally, so the cache must use this host).
    DEFAULT_CACHE_URL = "http://vfbquerycache.virtualflybrain.org:80/solr/vfb_json"

    def __init__(self,
                 cache_url: str = None,
                 ttl_hours: int = 2160,  # 3 months like VFB_connect
                 max_result_size_mb: int = None):
        """
        Initialize SOLR result cache

        Args:
            cache_url: SOLR collection URL for caching. Defaults to the
                VFBQUERY_SOLR_URL env var if set, otherwise the dedicated
                query-cache Solr (DEFAULT_CACHE_URL).
            ttl_hours: Time-to-live for cache entries in hours
            max_result_size_mb: Maximum *compressed* result size to cache in MB
                (default 100; override with the VFBQUERY_MAX_RESULT_MB env var)
        """
        if cache_url is None:
            cache_url = os.getenv('VFBQUERY_SOLR_URL', self.DEFAULT_CACHE_URL)
        self.cache_url = cache_url
        # A namespaced (CI) cache is scratch space in the same Solr collection
        # as production, so it gets a much shorter default life: long enough to
        # warm a re-run or a follow-up push, short enough that abandoned branches
        # evaporate instead of accumulating. VFBQUERY_CACHE_TTL_HOURS overrides
        # either default.
        raw_ttl = os.getenv('VFBQUERY_CACHE_TTL_HOURS')
        if raw_ttl:
            try:
                ttl_hours = int(raw_ttl)
            except ValueError:
                logger.warning("Invalid VFBQUERY_CACHE_TTL_HOURS=%r; ignoring", raw_ttl)
        elif cache_namespace():
            ttl_hours = 48
        self.ttl_hours = ttl_hours
        if max_result_size_mb is None:
            raw = os.getenv("VFBQUERY_MAX_RESULT_MB", "100")
            try:
                max_result_size_mb = int(raw)
            except ValueError:
                logger.warning("Invalid VFBQUERY_MAX_RESULT_MB=%r; falling back to 100", raw)
                max_result_size_mb = 100
        self.max_result_size_mb = max_result_size_mb
        # The cap is enforced on the COMPRESSED (gzip+base64) payload that is
        # actually stored, so 100 MB here corresponds to ~1-1.5 GB of raw JSON.
        self.max_result_size_bytes = max_result_size_mb * 1024 * 1024

        # When Solr is unreachable, disable caching for a period (backoff).
        # This prevents the app from logging repeated timeout errors and
        # allows the query path to continue working.
        self._solr_disabled = False
        self._solr_disabled_until = 0.0  # epoch timestamp
        self._solr_backoff_seconds = int(os.getenv('VFBQUERY_SOLR_BACKOFF_SECONDS', '60'))
        self._solr_last_error = None

        # Loud on purpose. A namespace set by accident on a production deploy
        # would look like a total cache wipe (every lookup missing, every query
        # cold) with nothing in the logs to explain it.
        _ns = cache_namespace()
        if _ns:
            logger.warning(
                "SOLR result cache is namespaced as '%s' (ids prefixed 'ns_%s%s'); "
                "production cache entries will not be read%s, written or deleted. "
                "TTL %sh.",
                _ns, _ns, _NAMESPACE_SEPARATOR,
                " (except read-only fallback, which is ON)" if cache_namespace_fallback() else "",
                self.ttl_hours)

    @property
    def solr_cache_enabled(self) -> bool:
        """True if Solr caching is currently enabled."""
        return not self._solr_disabled

    @property
    def solr_cache_disabled_until(self) -> float:
        """Epoch timestamp when Solr caching will be retried (or 0 if enabled)."""
        return self._solr_disabled_until
        
    def _create_cache_metadata(self, result: Any, **params) -> Optional[Dict[str, Any]]:
        """Create metadata for cached result with 3-month expiration"""
        serialized_result = json.dumps(result, cls=NumpyEncoder)
        result_size = len(serialized_result.encode('utf-8'))
        
        # The size cap is enforced on the compressed payload in cache_result();
        # result_size here is the raw size, kept for metadata and monitoring only.
            
        now = datetime.now().astimezone()
        expires_at = now + timedelta(hours=self.ttl_hours)  # 2160 hours = 90 days = 3 months
        
        return {
            "result": result,  # Store original object, not serialized string
            "cached_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "result_size": result_size,
            "params": params,  # Store the parameters used for this query
            "cache_version": "1.0",  # For future compatibility
            "package_version": self._get_cache_package_version(),
            "ttl_hours": self.ttl_hours  # Store TTL for debugging
        }
    
    def _normalize_version(self, version: Optional[str]) -> Optional[str]:
        """Normalize a version string to major.minor only."""
        if not version or not isinstance(version, str):
            return None
        match = re.match(r'^\s*(\d+)(?:\.(\d+))?', version)
        if not match:
            return None
        major = match.group(1)
        minor = match.group(2) or '0'
        return f"{major}.{minor}"

    def _version_tuple(self, normalized_version: Optional[str]):
        """Return a numeric ``(major, minor)`` tuple for a normalized version
        string, or ``None`` if it can't be parsed. Used for ordered comparison
        (string compare is wrong: ``'1.8' > '1.20'`` lexicographically)."""
        if not normalized_version:
            return None
        try:
            major, minor = normalized_version.split('.')
            return (int(major), int(minor))
        except (ValueError, AttributeError):
            return None

    def _get_package_version(self) -> Optional[str]:
        """Return the VFBquery package version for cache validation."""
        if hasattr(self, '_package_version') and self._package_version is not None:
            return self._package_version

        version_value = os.getenv('VFBQUERY_VERSION')
        if version_value:
            self._package_version = version_value
            return version_value

        if get_distribution_version is None:
            self._package_version = None
            return None

        try:
            self._package_version = get_distribution_version('vfbquery')
        except PackageNotFoundError:
            self._package_version = None
        except Exception as e:
            logger.warning(f"Could not determine package version for cache validation: {e}")
            self._package_version = None

        return self._package_version

    def _get_cache_package_version(self) -> Optional[str]:
        """Return the normalized package version used for cache invalidation."""
        return self._normalize_version(self._get_package_version())

    def _solr_available(self) -> bool:
        """Return True if Solr caching looks operational.

        If Solr has recently failed, this method will delay further cache
        operations until the backoff window elapses. When the backoff window
        expires, it will probe Solr with a lightweight request and re-enable
        caching if successful.
        """
        now = time.time()
        if not self._solr_disabled:
            return True
        if now < self._solr_disabled_until:
            return False

        # Backoff period elapsed: try a small health check
        try:
            resp = requests.get(
                f"{self.cache_url}/select",
                params={"q": "*:*", "rows": 0, "wt": "json"},
                timeout=2,
            )
            if resp.status_code == 200:
                if self._solr_last_error is not None:
                    logger.info("Solr cache re-enabled")
                self._solr_disabled = False
                self._solr_last_error = None
                return True
        except Exception as e:
            err = str(e)
            if err != self._solr_last_error:
                logger.warning(
                    "Solr cache unavailable, retrying in %ds: %s",
                    self._solr_backoff_seconds,
                    err,
                )
                self._solr_last_error = err

        self._solr_disabled = True
        self._solr_disabled_until = now + self._solr_backoff_seconds
        return False

    def get_cached_result(self, query_type: str, term_id: str, **params) -> Optional[Any]:
        """Retrieve a cached result, honouring the configured cache namespace.

        In production (no namespace) this is a single lookup, exactly as before.
        With VFBQUERY_CACHE_NAMESPACE set, the private document is tried first;
        only if it misses and VFBQUERY_CACHE_NAMESPACE_FALLBACK is on do we read
        the production document, and then strictly read-only — a namespaced
        process never purges, rewrites or expires a production entry.
        """
        namespace = cache_namespace()
        result = self._get_cached_result_in(namespace, True, query_type, term_id, **params)
        if result is None and namespace and cache_namespace_fallback():
            result = self._get_cached_result_in('', False, query_type, term_id, **params)
            if result is not None:
                logger.debug(
                    "Namespace '%s' miss for %s(%s); served from production cache",
                    namespace, query_type, term_id)
        return result

    def _get_cached_result_in(self, namespace: str, allow_purge: bool,
                              query_type: str, term_id: str, **params) -> Optional[Any]:
        """
        Retrieve cached result from separate cache document

        ``allow_purge`` is False when reading outside our own namespace: the
        version/expiry/corruption checks still reject an unusable entry, but they
        must not delete it, because it belongs to somebody else.
        
        Args:
            query_type: Type of query ('term_info', 'instances', etc.)
            term_id: Term identifier 
            **params: Query parameters for field name generation
            
        Returns:
            Cached result or None if not found/expired
        """
        if not self._solr_available():
            return None

        try:
            # Query for cache document with prefixed ID including query type
            # This ensures different query types for the same term have separate cache entries
            cache_doc_id = cache_doc_id_for(query_type, term_id, namespace)
            purge = self._clear_expired_cache_document if allow_purge else (lambda _id: None)

            response = requests.get(f"{self.cache_url}/select", params={
                "q": f"id:{cache_doc_id}",
                "fl": "cache_data",
                "wt": "json"
            }, timeout=5)  # Short timeout for cache lookups
            
            if response.status_code != 200:
                logger.debug(f"Cache miss: HTTP {response.status_code}")
                return None
                
            data = response.json()
            docs = data.get("response", {}).get("docs", [])
            
            if not docs:
                logger.debug(f"Cache miss: No cache document found for {query_type}:{term_id}")
                return None
                
            cached_field = docs[0].get("cache_data")
            if not cached_field:
                logger.debug(f"Cache miss: No cache_data field found for {term_id}")
                return None
                
            # Handle both list and string formats
            if isinstance(cached_field, list):
                cached_field = cached_field[0]
            
            # Parse the cached metadata and result. A corrupt/undecodable entry
            # (e.g. a truncated gz: payload) raises here; purge it so the next
            # call repopulates, rather than leaving a permanent cache miss.
            try:
                cached_data = json.loads(_decode_cache_field(cached_field))
            except (ValueError, TypeError):
                logger.warning(f"Corrupt cache entry for {query_type}({term_id}); clearing it")
                purge(cache_doc_id)
                return None
            
            # Check package version before anything else so stale cache is rejected early.
            # Only invalidate when the cached entry is OLDER than the current code
            # (compared numerically by major.minor) or carries no parseable version,
            # so newer code repopulates stale entries. A NEWER cached entry — seen by
            # a stale/older install, or by an older deploy running concurrently — is
            # treated as a miss but NOT deleted: an older client must never purge a
            # fresher entry (the previous `!=` check did, causing cross-version
            # cache thrashing and letting downgrades wipe live entries).
            current_version = self._get_cache_package_version()
            cached_version = self._normalize_version(cached_data.get("package_version") or cached_data.get("version"))
            if current_version and cached_version != current_version:
                cached_t = self._version_tuple(cached_version)
                current_t = self._version_tuple(current_version)
                cached_is_older = (
                    current_t is None      # current unparseable -> be conservative
                    or cached_t is None    # legacy/unversioned entry
                    or cached_t < current_t
                )
                if cached_is_older:
                    logger.info(
                        f"Cache invalidated for {query_type}({term_id}): cached version "
                        f"{cached_version} older than current {current_version}"
                    )
                    purge(cache_doc_id)
                else:
                    logger.info(
                        f"Cache miss for {query_type}({term_id}): cached version "
                        f"{cached_version} newer than current {current_version}; "
                        f"not serving or deleting it"
                    )
                return None

            # Check expiration (3-month max age)
            try:
                expires_at = datetime.fromisoformat(cached_data["expires_at"].replace('Z', '+00:00'))
                cached_at = datetime.fromisoformat(cached_data["cached_at"].replace('Z', '+00:00'))
                now = datetime.now().astimezone()
                
                if now > expires_at:
                    age_days = (now - cached_at).days
                    logger.info(f"Cache expired for {query_type}({term_id}) - age: {age_days} days")
                    purge(cache_doc_id)
                    return None
                    
                # Log cache age for monitoring
                age_hours = (now - cached_at).total_seconds() / 3600
                logger.debug(f"Cache hit for {query_type}({term_id}) - age: {age_hours:.1f} hours")
                    
            except (KeyError, ValueError) as e:
                logger.warning(f"Invalid cache metadata for {term_id}: {e}")
                purge(cache_doc_id)
                return None
            
            # Check if cached result parameters are compatible with requested parameters
            cached_params = cached_data.get("params", {})
            requested_limit = params.get("limit", -1)
            cached_limit = cached_params.get("limit", -1)
            
            # Only cached full results (limit=-1) are stored
            # If requesting limited results, we can slice from cached full results
            if cached_limit != -1:
                logger.debug(f"Cache miss: Unexpected cached result with limit={cached_limit}, expected -1")
                return None

            # Entries stored before result_rows_missing() guarded the write
            # path can still hold count > 0 with no rows (a failed main query).
            # Treat them as a miss and purge them so the next writable call
            # recomputes and overwrites them, rather than serving "no rows"
            # until the entry expires.
            if result_rows_missing(cached_data.get("result")):
                logger.warning(
                    f"Cached result for {query_type}({term_id}) has count > 0 but no rows; clearing it")
                purge(cache_doc_id)
                return None

            # If requesting unlimited results, return the full cached result
            if requested_limit == -1:
                result = cached_data["result"]
            else:
                # If requesting limited results, slice from the cached full result
                result = cached_data["result"]
                if isinstance(result, (list, pd.DataFrame)):
                    if isinstance(result, list):
                        result = result[:requested_limit]
                    elif isinstance(result, pd.DataFrame):
                        result = result.head(requested_limit)
                    logger.debug(f"Cache hit: Returning {requested_limit} items from cached full result")
                else:
                    # For other result types, return as-is (can't slice)
                    logger.debug(f"Cache hit: Returning full cached result (cannot slice type {type(result)})")
            
            # NB: no hit-count telemetry here. It used to be persisted with a
            # Solr atomic {"set": ...} update on the payload document, which
            # reindexes the whole doc; for large cache_data payloads (e.g.
            # AllAlignedImages, ~62MB) Solr fails to re-store the field and
            # silently drops it, leaving a payload-less shell that always
            # misses and forces a recompute. hit_count drove no logic, so it
            # is no longer tracked.
            
            # Return cached result 
            result = cached_data["result"]
            # If result is a string, parse it as JSON
            if isinstance(result, str):
                try:
                    result = json.loads(result)
                except json.JSONDecodeError:
                    logger.warning(f"Failed to parse cached result for {term_id}")
                    return None
            
            # IMPORTANT: Validate cached result - reject error results (count=-1)
            # This ensures old cached errors get retried when the service is working again
            if isinstance(result, dict) and 'count' in result:
                if result.get('count', -1) < 0:
                    logger.warning(f"Rejecting cached error result for {query_type}({term_id}): count={result.get('count')}")
                    purge(cache_doc_id)
                    return None
            
            logger.info(f"Cache hit for {query_type}({term_id})")
            return result
            
        except Exception as e:
            logger.debug(f"Error retrieving cached result: {e}")
            return None
    
    def cache_result(self, query_type: str, term_id: str, result: Any, **params) -> bool:
        """
        Store result as separate cache document with prefixed ID
        
        This approach is safer as it never touches original VFB documents,
        eliminating risk of data loss.
        
        Args:
            query_type: Type of query being cached
            term_id: Term identifier 
            result: Query result to cache
            **params: Query parameters for field name generation
            
        Returns:
            True if successfully cached, False otherwise
        """
        if solr_caching_readonly():
            # Read-only mode: never write to the shared cache (e.g. PR checks).
            return False

        if not result:
            logger.debug("Empty result, not caching")
            return False

        if not self._solr_available():
            # Solr is temporarily unavailable; skip caching and continue serving.
            return False
            
        try:
            # Create cached metadata and result
            cached_data = self._create_cache_metadata(result, **params)
            if not cached_data:
                return False  # Result too large or other issue
                
            # Create cache document with prefixed ID including query type
            # This ensures different query types for the same term have separate cache entries
            cache_doc_id = cache_doc_id_for(query_type, term_id)
            
            # Serialise then gzip the envelope. The size cap is enforced here, on
            # the compressed payload that is actually stored.
            cache_field = _encode_cache_field(json.dumps(cached_data, cls=NumpyEncoder))
            stored_size = len(cache_field.encode('utf-8'))
            if stored_size > self.max_result_size_bytes:
                logger.warning(
                    f"Compressed result too large to cache: "
                    f"{stored_size/1024/1024:.2f}MB > {self.max_result_size_mb}MB "
                    f"(raw {cached_data.get('result_size', 0)/1024/1024:.1f}MB) "
                    f"for {query_type}({term_id})"
                )
                return False

            cache_doc = {
                "id": cache_doc_id,
                "original_term_id": term_id,
                "query_type": query_type,
                "cache_data": cache_field,
                "cached_at": cached_data["cached_at"],
                "expires_at": cached_data["expires_at"]
            }
            
            # Store cache document. ``solr_write_params()`` uses ``commitWithin``
            # so the write returns immediately but still becomes searchable — see
            # that function for why a bare ``commit=false`` is never readable on
            # this core.
            response = requests.post(
                f"{self.cache_url}/update",
                data=json.dumps([cache_doc]),
                headers={"Content-Type": "application/json"},
                params=solr_write_params(),
                timeout=int(os.getenv('VFBQUERY_SOLR_WRITE_TIMEOUT', '60'))
            )
            
            if response.status_code == 200:
                logger.info(f"Cached {query_type} for {term_id} as {cache_doc_id}, raw {cached_data['result_size']/1024:.1f}KB, stored {stored_size/1024:.1f}KB")
                return True
            else:
                logger.error(f"Failed to cache result: HTTP {response.status_code} - {response.text}")
                return False
                
        except Exception as e:
            # Mark Solr as temporarily unavailable to avoid repeated errors
            self._solr_disabled = True
            self._solr_disabled_until = time.time() + self._solr_backoff_seconds
            err = str(e)
            if err != self._solr_last_error:
                logger.warning(
                    "Solr cache write failed; disabling cache for %ds: %s",
                    self._solr_backoff_seconds,
                    err,
                )
                self._solr_last_error = err
            return False
    

    def _clear_expired_cache_document(self, cache_doc_id: str):
        """Delete expired cache document from SOLR"""
        if solr_caching_readonly():
            # Read-only mode: never delete/purge entries (e.g. PR checks).
            return
        if not self._solr_available():
            return
        try:
            requests.post(
                f"{self.cache_url}/update",
                data=f'<delete><id>{cache_doc_id}</id></delete>',
                headers={"Content-Type": "application/xml"},
                # Non-blocking, but still made visible: with a bare
                # ``commit=false`` the delete never takes effect on a core
                # without autoSoftCommit, so the expired document keeps being
                # read back and re-expired on every subsequent lookup.
                params=solr_write_params(),
                timeout=2
            )
        except Exception as e:
            logger.debug(f"Failed to clear expired cache document: {e}")
    
    def clear_cache_entry(self, query_type: str, term_id: str) -> bool:
        """
        Manually clear a specific cache entry to force refresh
        
        Args:
            query_type: Type of query ('term_info', 'instances', etc.)
            term_id: Term identifier
            
        Returns:
            True if successfully cleared, False otherwise
        """
        if solr_caching_readonly():
            # Read-only mode: never delete/purge entries (e.g. PR checks).
            return False
        if not self._solr_available():
            return False
        try:
            # Include query_type in cache document ID to match storage format
            cache_doc_id = cache_doc_id_for(query_type, term_id)
            response = requests.post(
                f"{self.cache_url}/update",
                data=f'<delete><id>{cache_doc_id}</id></delete>',
                headers={"Content-Type": "application/xml"},
                params={"commit": "true"},  # Commit immediately to ensure it's cleared
                timeout=5
            )
            if response.status_code == 200:
                logger.info(f"Cleared cache entry for {query_type}({term_id})")
                return True
            else:
                logger.error(f"Failed to clear cache entry: HTTP {response.status_code}")
                return False
        except Exception as e:
            logger.error(f"Error clearing cache entry: {e}")
            return False
    
    def purge_namespace(self, namespace: Optional[str] = None) -> bool:
        """Delete every cache document in a namespace.

        Refuses to run against production: an empty namespace here would expand
        to ``id:vfb_query_*`` and wipe the shared cache, which is exactly the
        accident this whole mechanism exists to make impossible. CI calls this
        when a branch is done with its scratch cache; otherwise the 48h TTL
        collects it.
        """
        ns = cache_namespace() if namespace is None else namespace
        if not ns:
            logger.error("purge_namespace refused: no namespace set "
                         "(refusing to delete the production cache)")
            return False
        if solr_caching_readonly():
            return False
        if not self._solr_available():
            return False
        try:
            response = requests.post(
                f"{self.cache_url}/update",
                data=f'<delete><query>id:{cache_doc_glob(ns)}</query></delete>',
                headers={"Content-Type": "application/xml"},
                params={"commit": "true"},
                timeout=30
            )
            if response.status_code == 200:
                logger.info("Purged cache namespace '%s'", ns)
                return True
            logger.error("Failed to purge cache namespace '%s': HTTP %s",
                         ns, response.status_code)
            return False
        except Exception as e:
            logger.error("Error purging cache namespace '%s': %s", ns, e)
            return False

    def get_cache_age(self, query_type: str, term_id: str, **params) -> Optional[Dict[str, Any]]:
        """
        Get cache age information for a specific cached result
        
        Returns:
            Dictionary with cache age info or None if not cached
        """
        if not self._solr_available():
            return None

        try:
            # Include query_type in cache document ID to match storage format
            cache_doc_id = cache_doc_id_for(query_type, term_id)
            
            response = requests.get(f"{self.cache_url}/select", params={
                "q": f"id:{cache_doc_id}",
                "fl": "cache_data",
                "wt": "json"
            }, timeout=5)
            
            if response.status_code == 200:
                data = response.json()
                docs = data.get("response", {}).get("docs", [])
                
                if docs:
                    doc = docs[0]
                    cached_field = doc.get("cache_data")
                    if cached_field:
                        # Handle both list and string formats
                        if isinstance(cached_field, list):
                            cached_field = cached_field[0]
                        
                        cached_data = json.loads(_decode_cache_field(cached_field))
                        
                        cached_at = datetime.fromisoformat(cached_data["cached_at"].replace('Z', '+00:00'))
                        expires_at = datetime.fromisoformat(cached_data["expires_at"].replace('Z', '+00:00'))
                        now = datetime.now().astimezone()
                        
                        age = now - cached_at
                        time_to_expiry = expires_at - now
                        
                        return {
                            "cached_at": cached_at.isoformat(),
                            "expires_at": expires_at.isoformat(),
                            "age_days": age.days,
                            "age_hours": age.total_seconds() / 3600,
                            "time_to_expiry_days": time_to_expiry.days,
                            "time_to_expiry_hours": time_to_expiry.total_seconds() / 3600,
                            "is_expired": now > expires_at,
                            "size_kb": cached_data.get("result_size", 0) / 1024
                        }
        except Exception as e:
            logger.debug(f"Error getting cache age: {e}")
            
        return None
    
    def cleanup_expired_entries(self) -> int:
        """
        Clean up expired VFBquery cache documents
        
        This method scans for cache documents (IDs starting with vfb_query_) and removes expired ones.
        
        Returns:
            Number of expired cache documents cleaned up
        """
        if solr_caching_readonly():
            return 0
        if not self._solr_available():
            return 0

        try:
            now = datetime.now().astimezone()
            cleaned_count = 0
            
            # Search for all cache documents
            response = requests.get(f"{self.cache_url}/select", params={
                "q": f"id:{cache_doc_glob()}",
                "fl": "id,cache_data,expires_at",
                "rows": "1000",  # Process in batches
                "wt": "json"
            }, timeout=30)
            
            if response.status_code == 200:
                data = response.json()
                docs = data.get("response", {}).get("docs", [])
                expired_ids = []
                
                for doc in docs:
                    doc_id = doc["id"]
                    
                    try:
                        # Check expiration using expires_at field if available, or cache_data
                        expires_at = None
                        
                        if "expires_at" in doc:
                            expires_at_field = doc["expires_at"]
                            expires_at_str = expires_at_field[0] if isinstance(expires_at_field, list) else expires_at_field
                            expires_at = datetime.fromisoformat(expires_at_str.replace('Z', '+00:00'))
                        elif "cache_data" in doc:
                            # Fallback to parsing cache_data
                            cached_field = doc["cache_data"]
                            if isinstance(cached_field, list):
                                cached_field = cached_field[0]
                            cached_data = json.loads(_decode_cache_field(cached_field))
                            expires_at = datetime.fromisoformat(cached_data["expires_at"].replace('Z', '+00:00'))
                        
                        if expires_at and now > expires_at:
                            expired_ids.append(doc_id)
                            cleaned_count += 1
                            logger.debug(f"Marking cache document {doc_id} for removal (expired)")
                            
                    except (json.JSONDecodeError, KeyError, ValueError) as e:
                        # Invalid cache data - remove it
                        expired_ids.append(doc_id)
                        cleaned_count += 1
                        logger.debug(f"Marking invalid cache document {doc_id} for removal: {e}")
                
                # Delete expired cache documents in batch
                if expired_ids:
                    delete_xml = "<delete>" + "".join(f"<id>{doc_id}</id>" for doc_id in expired_ids) + "</delete>"
                    
                    delete_response = requests.post(
                        f"{self.cache_url}/update",
                        data=delete_xml,
                        headers={"Content-Type": "application/xml"},
                        params={"commit": "true"},  # Commit deletions immediately
                        timeout=10
                    )
                    
                    if delete_response.status_code != 200:
                        logger.warning(f"Failed to delete expired cache documents: HTTP {delete_response.status_code}")
                    else:
                        logger.info(f"Cleaned up {cleaned_count} expired cache documents")
                
            return cleaned_count
            
        except Exception as e:
            logger.error(f"Error during cache cleanup: {e}")
            return 0
    
    def get_cache_stats(self) -> Dict[str, Any]:
        """
        Get VFBquery cache statistics from cache documents
        
        Returns:
            Dictionary with cache statistics including document counts and age distribution
        """
        try:
            # Get all cache documents
            response = requests.get(f"{self.cache_url}/select", params={
                "q": f"id:{cache_doc_glob()}",
                "fl": "id,query_type,cache_data,cached_at,expires_at",
                "rows": "1000",  # Process in batches 
                "wt": "json"
            }, timeout=30)
            
            if response.status_code == 200:
                data = response.json()
                docs = data.get("response", {}).get("docs", [])
                total_cache_docs = data.get("response", {}).get("numFound", 0)
                
                namespace = cache_namespace()
                type_stats = {}
                total_size = 0
                expired_count = 0
                age_buckets = {"0-1d": 0, "1-7d": 0, "7-30d": 0, "30-90d": 0, ">90d": 0}
                
                now = datetime.now().astimezone()
                
                # Analyze each cache document
                for doc in docs:
                    query_type_field = doc.get("query_type", "unknown")
                    # Handle both list and string formats
                    query_type = query_type_field[0] if isinstance(query_type_field, list) else query_type_field
                    type_stats[query_type] = type_stats.get(query_type, 0) + 1
                    
                    try:
                        # Get cache data and metadata
                        cached_field = doc.get("cache_data")
                        if cached_field:
                            # Handle both list and string formats
                            if isinstance(cached_field, list):
                                cached_field = cached_field[0]
                            
                            cached_data = json.loads(_decode_cache_field(cached_field))
                            total_size += len(cached_field)
                            
                            # Get timestamps from document fields or cache_data
                            cached_at = None
                            expires_at = None
                            
                            # Try document fields first
                            if "cached_at" in doc:
                                cached_at_field = doc["cached_at"]
                                cached_at_str = cached_at_field[0] if isinstance(cached_at_field, list) else cached_at_field
                                cached_at = datetime.fromisoformat(cached_at_str.replace('Z', '+00:00'))
                            
                            if "expires_at" in doc:
                                expires_at_field = doc["expires_at"]
                                expires_at_str = expires_at_field[0] if isinstance(expires_at_field, list) else expires_at_field
                                expires_at = datetime.fromisoformat(expires_at_str.replace('Z', '+00:00'))
                            
                            # Fallback to cache_data
                            if not cached_at and "cached_at" in cached_data:
                                cached_at = datetime.fromisoformat(cached_data["cached_at"].replace('Z', '+00:00'))
                            if not expires_at and "expires_at" in cached_data:
                                expires_at = datetime.fromisoformat(cached_data["expires_at"].replace('Z', '+00:00'))
                            
                            if cached_at and expires_at:
                                age_days = (now - cached_at).days
                                
                                # Check if expired
                                if now > expires_at:
                                    expired_count += 1
                                
                                # Categorize by age
                                if age_days <= 1:
                                    age_buckets["0-1d"] += 1
                                elif age_days <= 7:
                                    age_buckets["1-7d"] += 1
                                elif age_days <= 30:
                                    age_buckets["7-30d"] += 1
                                elif age_days <= 90:
                                    age_buckets["30-90d"] += 1
                                else:
                                    age_buckets[">90d"] += 1
                            
                                    
                    except (json.JSONDecodeError, KeyError, ValueError):
                        # Invalid cache data
                        expired_count += 1
                
                return {
                    "cache_namespace": namespace or "production",
                    "total_cache_documents": total_cache_docs,
                    "cache_by_type": type_stats,
                    "expired_documents": expired_count,
                    "age_distribution": age_buckets,
                    "estimated_size_bytes": total_size,
                    "estimated_size_mb": round(total_size / (1024 * 1024), 2),
                    "cache_efficiency": round((total_cache_docs - expired_count) / max(total_cache_docs, 1) * 100, 1)
                }
            
        except Exception as e:
            logger.error(f"Error getting cache stats: {e}")
            
        return {
            "cache_namespace": cache_namespace() or "production",
            "total_cache_documents": 0,
            "cache_by_type": {},
            "expired_documents": 0,
            "age_distribution": {},
            "estimated_size_bytes": 0,
            "estimated_size_mb": 0.0,
            "cache_efficiency": 0.0
        }


# Global cache instance
_solr_cache = None

def get_solr_cache() -> SolrResultCache:
    """Get global SOLR cache instance"""
    global _solr_cache
    if _solr_cache is None:
        _solr_cache = SolrResultCache()
    return _solr_cache

def solr_caching_disabled() -> bool:
    """True when the SOLR result cache is disabled via VFBQUERY_CACHE_ENABLED.

    Matches the check in __init__.py. When disabled, the cache layer is fully
    bypassed — no read, no write, no contact with the cache server — so callers
    (notably the test suite) exercise the live query and never mutate the
    shared production cache. Evaluated per-call so tests can toggle it via env.
    """
    return os.getenv('VFBQUERY_CACHE_ENABLED', 'true').lower() in ('false', '0', 'no', 'off')


def solr_caching_readonly() -> bool:
    """True unless this process has been told it may write the SOLR result cache.

    Read-only is the default: entries are still *read* (warm results are
    served), but every *mutation* is suppressed -- no writes, no force-refresh
    clears, no version/expiry purges, no term-info or query-field backfill.
    Only a deployment that owns the cache (the in-cluster VFBquery service,
    which also holds the Solr writer login) sets ``VFBQUERY_CACHE_READONLY=false``.
    A copy installed anywhere else therefore never tries to write: the public
    Solr hosts refuse updates, so those attempts could only fail.
    Evaluated per-call so CI and tests can toggle it via env.
    """
    return os.getenv('VFBQUERY_CACHE_READONLY', 'true').lower() not in ('false', '0', 'no', 'off')


# True while a query that was asked to force_refresh is computing. The Owlery id list
# (``owlery_ids``) is a second cache layer *underneath* the query result: the result
# decorator cleared only its own entry, then recomputed from the still-cached id list,
# so a refresh after a data load (new neurons) returned the same stale set. Read by
# ``vfb_queries._owlery_query_to_results``. A ContextVar rather than a keyword, so the
# cache field names (built from kwargs) do not split between refreshed and normal calls.
import contextvars as _contextvars
_force_fresh_ctx = _contextvars.ContextVar('vfbquery_force_fresh', default=False)


def force_fresh_active() -> bool:
    """True inside a query that was called with force_refresh=True."""
    return _force_fresh_ctx.get()


def with_solr_cache(query_type: str):
    """
    Decorator to add SOLR caching to query functions

    Usage:
        @with_solr_cache('term_info')
        def get_term_info(short_form, force_refresh=False, **kwargs):
            # ... existing implementation

    The decorated function can accept a 'force_refresh' parameter to bypass cache.
    """
    def decorator(func):
        def _cached_call(*args, **kwargs):
            # Check if force_refresh is requested (pop it before passing to function)
            force_refresh = kwargs.pop('force_refresh', False)

            # ...and hand it back to the function if the function declares it.
            #
            # The pop alone was silently dropping it, which broke the contract
            # this decorator's own docstring advertises. The consequence was not
            # cosmetic: get_term_info uses `force_refresh` to decide whether to
            # compute query previews synchronously, so the background warm that
            # calls it with force_refresh=True took the *fast* path instead, wrote
            # nothing, and left rich templates reporting count=-1 for every query
            # forever. A caller asking the endpoint for force_refresh=true got the
            # same blank, in two seconds, which reads as a fresh answer.
            #
            # It is passed at the call sites rather than put back into `kwargs`
            # on purpose: `kwargs` is copied into the parameters that generate
            # cache field names, so re-inserting it there would split the cache
            # namespace between refreshed and unrefreshed callers.
            try:
                import inspect as _inspect_fr
                _func_takes_force_refresh = (
                    'force_refresh' in _inspect_fr.signature(func).parameters)
            except (ValueError, TypeError):
                _func_takes_force_refresh = False

            def _call(*call_args, **call_kwargs):
                if _func_takes_force_refresh:
                    call_kwargs = dict(call_kwargs, force_refresh=force_refresh)
                return func(*call_args, **call_kwargs)

            # Fully bypass the cache when disabled (VFBQUERY_CACHE_ENABLED=false):
            # run the live query directly, never reading stale data nor writing
            # to the shared production cache. This is what the test suite relies
            # on so a PR's queries are validated live without poisoning the cache.
            if solr_caching_disabled():
                return _call(*args, **kwargs)

            # Check if limit is applied - only cache full results (limit=-1)
            limit = kwargs.get('limit', -1)
            should_cache = (limit == -1)  # Only cache when getting all results (limit=-1)
            offset = kwargs.get('offset', 0) or 0  # page start for slicing cached FULL results (0 keeps the cached full set complete)
            # The wrapper does all offset slicing itself (via the `offset` local
            # above); the wrapped func only ever computes the FULL result. Some
            # funcs declare `offset` (native SKIP paging), most do not. Never leak
            # `offset` into a func that can't accept it, or a cold cache miss 500s
            # (e.g. get_similar_neurons: 'unexpected keyword argument offset').
            try:
                import inspect as _inspect_off
                _func_takes_offset = 'offset' in _inspect_off.signature(func).parameters
            except (ValueError, TypeError):
                _func_takes_offset = False
            if not _func_takes_offset:
                kwargs.pop('offset', None)
            
            # For expensive queries, we still only cache full results, but we handle limited requests
            # by slicing from cached full results
            expensive_query_types = ['similar_neurons', 'similar_morphology', 'similar_morphology_part_of',
                                   'similar_morphology_part_of_exp', 'similar_morphology_nb',
                                   'similar_morphology_nb_exp', 'similar_morphology_userdata',
                                   'neurons_part_here', 'neurons_synaptic', 'neurons_capable_of',
                                   'neurons_presynaptic', 'neurons_postsynaptic',
                                   'expression_overlaps_here', 'anatomy_scrnaseq', 'aligned_datasets', 'terms_for_pub',
                                   'individual_neuron_inputs', 'cluster_expression', 'expression_cluster', 'scrnaseq_dataset_data',
                                   'painted_domains', 'downstream_class_connectivity_query', 'upstream_class_connectivity_query',
                                   # New buckets (v1.19.0): large, limit-sliced results — listing them here
                                   # means a limited request computes the full result once, caches it, and
                                   # serves later limited requests by slicing the cached full result.
                                   'dataset_images', 'all_aligned_images', 'all_datasets',
                                   'transgene_expression_here', 'related_anatomy']
            
            # For neuron_neuron_connectivity_query, only cache when all parameters are defaults
            if query_type == 'neuron_neuron_connectivity_query':
                min_weight = kwargs.get('min_weight', 0)
                direction = kwargs.get('direction', 'both')
                should_cache = should_cache and (min_weight == 0) and (direction == 'both')
            
            # Extract term_id from first argument or kwargs
            term_id = args[0] if args else kwargs.get('short_form') or kwargs.get('term_id')
            
            # For functions that don't have a term_id, use a fixed cache key
            # tied to the query_type (the result is a single global list).
            if not term_id:
                if query_type == 'templates':
                    # Use a fixed cache key for templates since it doesn't take a term_id
                    term_id = 'all_templates'
                elif query_type == 'all_datasets':
                    # get_all_datasets has no id argument; the result is the full
                    # dataset catalogue, so a single fixed key is correct.
                    term_id = 'all_datasets'
                else:
                    logger.warning(f"No term_id found for caching {query_type}")
                    return _call(*args, **kwargs)

            # User uploads (VFBu_*) change state after they are first viewed: the record is
            # "processing" until the upload pipeline writes its results, and only then gains
            # the UNBLAST type that offers SimilarMorphologyToUserData. Caching the first
            # answer (48 h to months) left a user who opened their link early on the
            # processing page. They are cheap to compute (one Solr document), so never
            # persist them.
            if isinstance(term_id, str) and term_id.startswith('VFBu_'):
                return _call(*args, **kwargs)

            # Include preview parameter in cache key for term_info queries
            # This ensures preview=True and preview=False have separate cache entries
            cache_term_id = term_id
            if query_type == 'term_info':
                preview = kwargs.get('preview', True)  # Default is True
                cache_term_id = f"{term_id}_preview_{preview}"
            
            # Include return_dataframe parameter in cache key for queries that support it
            # This ensures DataFrame and dict results are cached separately
            dataframe_query_types = ['neurons_part_here', 'neurons_synaptic', 'neurons_capable_of', 'neurons_presynaptic',
                                   'neurons_postsynaptic', 'similar_neurons', 'similar_morphology',
                                   'similar_morphology_part_of', 'similar_morphology_part_of_exp', 
                                   'similar_morphology_nb', 'similar_morphology_nb_exp', 
                                   'similar_morphology_userdata', 'neurons_part_here', 'neurons_synaptic',
                                   'neurons_presynaptic', 'neurons_postsynaptic', 'neuron_neuron_connectivity_query',
                                   'neuron_region_connectivity_query', 'instances', 'templates', 'images_neurons',
                                   'images_that_develop_from', 'expression_pattern_fragments', 'expression_overlaps_here',
                                   'anatomy_scrnaseq', 'aligned_datasets', 'terms_for_pub', 'individual_neuron_inputs',
                                   'cluster_expression', 'expression_cluster', 'scrnaseq_dataset_data', 'painted_domains',
                                   'downstream_class_connectivity_query', 'upstream_class_connectivity_query',
                                   # New buckets (v1.19.0) — see expensive_query_types above.
                                   'dataset_images', 'all_aligned_images', 'all_datasets',
                                   'transgene_expression_here', 'related_anatomy']
            if query_type in dataframe_query_types:
                return_dataframe = kwargs.get('return_dataframe', True)  # Default is True
                cache_term_id = f"{cache_term_id}_dataframe_{return_dataframe}"
            
            cache = get_solr_cache()
            
            # Clear cache if force_refresh is True
            if force_refresh:
                logger.info(f"Force refresh requested for {query_type}({term_id})")
                cache.clear_cache_entry(query_type, cache_term_id)
            
            # Try cache first (will be empty if force_refresh was True)
            # OPTIMIZATION: Always try to get full cached results first, then slice if needed
            cached_result = None
            if not force_refresh:
                # print(f"DEBUG: Checking cache for {query_type}, term_id={term_id}, cache_term_id={cache_term_id}, should_cache={should_cache}")
                # Try to get cached full result (limit=-1)
                full_params = kwargs.copy()
                full_params['limit'] = -1
                full_params['offset'] = 0
                # print(f"DEBUG: Attempting cache lookup for {query_type}({cache_term_id}) with full results")
                cached_result = cache.get_cached_result(query_type, cache_term_id, **full_params)
                # print(f"DEBUG: Cache lookup result: {cached_result is not None}")
                
                # If we got a cached full result but need limited results, slice it
                if cached_result is not None and limit != -1:
                    if isinstance(cached_result, (list, pd.DataFrame)):
                        if isinstance(cached_result, list):
                            cached_result = cached_result[offset:offset + limit]
                        elif isinstance(cached_result, pd.DataFrame):
                            cached_result = cached_result.iloc[offset:offset + limit]
                        # print(f"DEBUG: Sliced cached result to {limit} items")
                    elif isinstance(cached_result, dict):
                        # Handle dict results with 'rows' (e.g., get_instances)
                        if 'rows' in cached_result:
                            cached_result = {
                                'headers': cached_result.get('headers', {}),
                                'rows': cached_result['rows'][offset:offset + limit],
                                'count': cached_result.get('count', len(cached_result.get('rows', [])))
                            }
                            # print(f"DEBUG: Sliced cached dict result to {limit} rows")
                        # Handle term_info dict with 'queries'
                        elif 'queries' in cached_result:
                            for query in cached_result.get('queries', []):
                                if 'preview_results' in query and 'rows' in query['preview_results']:
                                    query['preview_results']['rows'] = query['preview_results']['rows'][:limit]
                                    # Keep original count - don't change it to limit
                            # print(f"DEBUG: Sliced cached term_info result to {limit} rows per query")
                        else:
                            # print(f"DEBUG: Cannot slice cached dict result (no 'rows' or 'queries'), returning full result")
                            pass
                    else:
                        # print(f"DEBUG: Cannot slice cached result of type {type(cached_result)}, returning full result")
                        pass
                else:
                    # For limited queries, try to get full cached results instead
                    full_kwargs = kwargs.copy()
                    full_kwargs['limit'] = -1  # Get full results
                    full_kwargs['offset'] = 0
                    cached_result = cache.get_cached_result(query_type, cache_term_id, **full_kwargs)
                    
                    # If we got full cached results, extract the limited portion
                    if cached_result is not None and limit > 0:
                        logger.debug(f"Extracting first {limit} rows from cached full results for {term_id}")
                        
                        # Extract limited rows based on result type
                        if isinstance(cached_result, dict) and 'rows' in cached_result:
                            cached_result = {
                                'headers': cached_result.get('headers', {}),
                                'rows': cached_result['rows'][offset:offset + limit],
                                'count': cached_result.get('count', len(cached_result.get('rows', [])))
                            }
                        elif isinstance(cached_result, pd.DataFrame):
                            # Keep the full count but limit the rows
                            original_count = len(cached_result)
                            cached_result = cached_result.iloc[offset:offset + limit]
                            # Add count attribute if possible
                            if hasattr(cached_result, '_metadata'):
                                cached_result._metadata['count'] = original_count
                
                if cached_result is not None:
                    # Validate that cached result has essential fields for term_info
                    if query_type == 'term_info':
                        is_valid = (cached_result and isinstance(cached_result, dict) and 
                                   cached_result.get('Id') and cached_result.get('Name'))
                        
                        # Additional validation for query results - only when preview=True
                        preview = kwargs.get('preview', True)  # Default is True
                        if is_valid and preview and 'Queries' in cached_result:
                            logger.debug(f"Validating {len(cached_result['Queries'])} queries for {term_id}")
                            for i, query in enumerate(cached_result['Queries']):
                                count = query.get('count', -1)  # Default to -1 if missing
                                preview_results = query.get('preview_results')
                                headers = preview_results.get('headers', []) if isinstance(preview_results, dict) else []
                                
                                logger.debug(f"Query {i}: count={count}, preview_results_type={type(preview_results)}, headers={headers}")
                                
                                # Reject a preview that never resolved. Note count
                                # of 0 is valid ("no matches found"), and so is
                                # count -1 on a preview explicitly marked
                                # complete (rows final, exact total capped).
                                if not preview_is_resolved(query):
                                    is_valid = False
                                    logger.debug(f"Cached result has unresolved query (count {count}) for {term_id}")
                                    break
                                # Check if preview_results is missing or has empty headers when it should have data
                                if not isinstance(preview_results, dict) or not headers:
                                    is_valid = False
                                    logger.debug(f"Cached result has invalid preview_results structure for {term_id}")
                                    break
                        
                        if is_valid:
                            logger.debug(f"Using valid cached result for {term_id}")
                            return cached_result
                        else:
                            logger.warning(f"Cached result incomplete for {term_id}, re-executing function")
                            # Don't return the incomplete cached result, continue to execute function
                    else:
                        return cached_result
            
            # Execute function - for expensive queries, compute the FULL result
            # synchronously (limit=-1) so the cache always stores the full
            # bytes regardless of what the caller asked for, then slice for
            # the return. This was previously a foreground+background split
            # that doubled the work AND lost the cache write when the host
            # process exited before the daemon thread finished (e.g. in
            # unittest runs), so cache effectively never landed for these
            # query_types.
            result = None
            if query_type in expensive_query_types:
                import inspect
                func_takes_limit = 'limit' in inspect.signature(func).parameters

                # Computing the full result is only worth doing if we can then
                # store it. In read-only mode we cannot, so the extra work buys
                # nothing and is charged entirely to the caller — who asked for
                # ten rows and gets billed for all of them.
                #
                # That is not a theoretical cost. ``expression_overlaps_here``
                # walks an unbounded ``has_source|SUBCLASSOF|INSTANCEOF`` path
                # that reaches 100,426 individuals for FBbt_00007228: with the
                # caller's ``limit=10`` it answers in about six seconds, and at
                # ``limit=-1`` it does not finish at all. PR checks run with
                # ``VFBQUERY_CACHE_READONLY=true`` and so can never warm the
                # cache, which meant every PR paid the uncapped price forever
                # and one of those runs took production Neo4j down for an hour.
                honour_callers_limit = (
                    func_takes_limit and not should_cache and solr_caching_readonly()
                )
                if honour_callers_limit:
                    logger.debug(
                        f"Cache is read-only; running {query_type}({term_id}) at the "
                        f"caller's limit={limit} rather than computing the full result"
                    )

                if func_takes_limit and not honour_callers_limit:
                    # Always compute the full result so we have something
                    # complete to cache. If the caller already asked for
                    # the full result (should_cache=True), this is the same
                    # one call. If the caller asked for a slice, we still
                    # do one full call, cache it, then slice for return.
                    full_kwargs = kwargs.copy()
                    full_kwargs['limit'] = -1
                    if _func_takes_offset:
                        full_kwargs['offset'] = 0
                    full_result = _call(*args, **full_kwargs)
                    result_is_full = True
                else:
                    full_result = _call(*args, **kwargs)
                    # Only a full result may be written under the limit=-1
                    # cache key. A function with no limit parameter always
                    # returns one; a call made at the caller's own limit does
                    # not, and caching it would serve a truncated table to
                    # every later reader as if it were complete.
                    result_is_full = not honour_callers_limit

                # Validate the full result before caching.
                full_is_valid = False
                if full_result is not None:
                    if hasattr(full_result, 'empty'):
                        full_is_valid = not full_result.empty
                    elif isinstance(full_result, dict):
                        if 'count' in full_result:
                            full_is_valid = full_result.get('count', -1) >= 0
                        else:
                            full_is_valid = bool(full_result)
                        if full_is_valid and result_is_partial(full_result):
                            # An underestimate is served but never stored:
                            # storing it would make every later caller inherit
                            # wrong counts with no way to tell.
                            full_is_valid = False
                            logger.warning(
                                f"Not caching partial result for {query_type}({term_id})")
                        if full_is_valid and result_rows_missing(full_result):
                            full_is_valid = False
                            logger.warning(
                                f"Not caching result with count > 0 but no rows for {query_type}({term_id})")
                    elif isinstance(full_result, (list, str)):
                        full_is_valid = len(full_result) > 0
                    else:
                        full_is_valid = True

                if full_is_valid and result_is_full:
                    try:
                        full_kwargs_for_cache = kwargs.copy()
                        full_kwargs_for_cache['limit'] = -1
                        full_kwargs_for_cache['offset'] = 0
                        cache.cache_result(query_type, cache_term_id, full_result, **full_kwargs_for_cache)
                        logger.debug(f"Cached full result for {query_type}({term_id})")
                    except Exception as e:
                        logger.debug(f"Caching failed for {query_type}({term_id}): {e}")

                # Return what the caller asked for: full result if
                # should_cache, else slice the full result to the requested
                # limit. The slicing mirrors the non-expensive branch below.
                # Nothing to slice when the function was already given the
                # caller's limit — slicing again would apply the offset twice.
                if (should_cache or limit == -1 or full_result is None
                        or not result_is_full):
                    result = full_result
                else:
                    result = full_result
                    if limit > 0:
                        if isinstance(result, list):
                            result = result[offset:offset + limit]
                        elif hasattr(result, 'head'):  # DataFrame
                            result = result.iloc[offset:offset + limit]
                        elif isinstance(result, dict) and 'rows' in result:
                            # Keep every other key: the slice must still say
                            # if the answer is partial or was not computed.
                            result = {
                                **result,
                                'rows': result['rows'][offset:offset + limit],
                                'count': result.get('count', len(result.get('rows', []))),
                            }
            else:
                # For non-expensive queries: use original caching logic
                full_result = None
                if should_cache:
                    # Execute with limit=-1 to get full results for caching (only for functions that support limit)
                    full_kwargs = kwargs.copy()
                    import inspect
                    if 'limit' in inspect.signature(func).parameters:
                        full_kwargs['limit'] = -1
                        if _func_takes_offset:
                            full_kwargs['offset'] = 0
                    # print(f"DEBUG: Executing {query_type} with full results for caching")
                    full_result = _call(*args, **full_kwargs)
                    result = full_result
                    
                    # If the original request was limited, slice the result for return
                    if limit != -1 and result is not None:
                        if isinstance(result, (list, pd.DataFrame)):
                            if isinstance(result, list):
                                result = result[offset:offset + limit]
                            elif isinstance(result, pd.DataFrame):
                                result = result.iloc[offset:offset + limit]
                            # print(f"DEBUG: Sliced result to {limit} items for return")
                else:
                    # Execute with original parameters (no caching)
                    result = _call(*args, **kwargs)
                    full_result = result
            
            # Cache the result - skip for expensive queries as they use background caching
            if query_type not in expensive_query_types:
                # Handle DataFrame, dict, and other result types properly
                result_is_valid = False
                result_is_error = False  # Track if result is an error that should clear cache
                
                if result is not None:
                    if hasattr(result, 'empty'):  # DataFrame
                        result_is_valid = not result.empty
                    elif isinstance(result, dict):
                        # For dict results, check if it's not an error result (count != -1)
                        # Error results should not be cached
                        if 'count' in result:
                            count_value = result.get('count', -1)
                            result_is_valid = count_value >= 0  # Don't cache errors (count=-1)
                            result_is_error = count_value < 0  # Mark as error if count is negative
                        else:
                            result_is_valid = bool(result)  # For dicts without count field
                        if result_is_valid and result_is_partial(result):
                            result_is_valid = False
                            logger.warning(
                                f"Not caching partial result for {query_type}({term_id})")
                        if result_is_valid and result_rows_missing(result):
                            result_is_valid = False
                            logger.warning(
                                f"Not caching result with count > 0 but no rows for {query_type}({term_id})")
                    elif isinstance(result, (list, str)):
                        result_is_valid = len(result) > 0
                    else:
                        result_is_valid = True
                
                # If result is an error, actively clear any existing cache entry
                # This ensures that transient failures don't get stuck in cache
                if result_is_error:
                    logger.warning(f"Query returned error result for {query_type}({term_id}), clearing cache entry")
                    try:
                        cache.clear_cache_entry(query_type, cache_term_id)
                    except Exception as e:
                        logger.debug(f"Failed to clear cache entry: {e}")
                
                if result_is_valid:
                    # Validate result before caching for term_info
                    if query_type == 'term_info':
                        # Basic validation: must have Id and Name
                        is_complete = (result and isinstance(result, dict) and 
                                      result.get('Id') and result.get('Name'))
                        
                        # Additional validation when preview=True: check if queries have results
                        # We allow caching even if some queries failed (count=-1) as long as the core term_info is valid
                        # This is because some query functions may not be implemented yet or may legitimately fail
                        if is_complete:
                            preview = kwargs.get('preview', True)
                            if preview and 'Queries' in result and result['Queries']:
                                # Count how many queries have valid results vs errors
                                valid_queries = 0
                                failed_queries = 0
                                
                                for query in result['Queries']:
                                    # Resolved = has a final answer; see
                                    # preview_is_resolved for why this is not
                                    # simply count >= 0.
                                    if preview_is_resolved(query):
                                        valid_queries += 1
                                    else:
                                        failed_queries += 1
                                
                                # Only reject if ALL queries failed - at least one must succeed
                                if valid_queries == 0 and failed_queries > 0:
                                    is_complete = False
                                    logger.warning(f"Not caching result for {term_id}: all {failed_queries} queries failed")
                                elif failed_queries > 0:
                                    logger.debug(f"Caching result for {term_id} with {valid_queries} valid queries ({failed_queries} failed)")
                        
                        # Only cache if result is complete AND no limit was applied
                        if is_complete and should_cache:
                            try:
                                # Cache the full result with full parameters (limit=-1)
                                full_kwargs_for_cache = kwargs.copy()
                                full_kwargs_for_cache['limit'] = -1
                                full_kwargs_for_cache['offset'] = 0
                                cache.cache_result(query_type, cache_term_id, full_result, **full_kwargs_for_cache)
                                logger.debug(f"Cached complete full result for {term_id}")
                            except Exception as e:
                                logger.debug(f"Failed to cache result: {e}")
                        elif not should_cache:
                            logger.debug(f"Not caching limited result for {term_id} (limit={limit})")
                        else:
                            logger.warning(f"Not caching incomplete result for {term_id}")
                    else:
                        # Only cache if no limit was applied
                        if should_cache:
                            try:
                                cache.cache_result(query_type, cache_term_id, result, **kwargs)
                            except Exception as e:
                                logger.debug(f"Failed to cache result: {e}")
                        else:
                            logger.debug(f"Not caching limited result for {term_id} (limit={limit}))")
            
            return result

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # A forced refresh must reach the Owlery id list under the result, not just the
            # result itself. get_term_info is excluded: its force path fans out to every
            # query preview and already forwards force_refresh where a query takes it.
            if kwargs.get('force_refresh') and query_type != 'term_info':
                token = _force_fresh_ctx.set(True)
                try:
                    return _cached_call(*args, **kwargs)
                finally:
                    _force_fresh_ctx.reset(token)
            return _cached_call(*args, **kwargs)

        return wrapper
    return decorator
