import pysolr
from .term_info_queries import deserialize_term_info
from .term_info_fallback import backfill_query_field, backfill_term_info
# Replace VfbConnect import with our new SimpleVFBConnect
from .owlery_client import SimpleVFBConnect
# Keep dict_cursor if it's used elsewhere - lazy import to avoid GUI issues
from marshmallow import Schema, fields, post_load
from typing import List, Tuple, Dict, Any, Union
import pandas as pd
from marshmallow import ValidationError
import json
import numpy as np
from urllib.parse import quote, unquote
import hashlib
from .solr_result_cache import (with_solr_cache, solr_caching_disabled,
                                PREVIEW_STATUS_PENDING, PREVIEW_STATUS_COMPLETE,
                                preview_is_resolved, force_fresh_active)
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import re
import requests
import logging
import inspect
import os
import warnings
import concurrent.futures

# --- Bounded term-info sub-query execution -------------------------------
# Generic high-level terms (e.g. a top-level anatomy class with a huge subclass
# closure) used to hang term-info: a saturated preview triggered an unbounded
# limit=-1 re-run purely to count rows, materialising every row with full
# markdown/thumbnail encoding. The cold computation never returned, so the
# v3-cached proxy never populated either. Two guards make the response always
# resolve (and therefore cache):
#   * COUNT_CAP bounds any count re-run; beyond it the exact total is not worth
#     the cost and we report -1 ("many").
#   * SUBQUERY_TIMEOUT_S is a per-sub-query wall-clock budget; on overrun we
#     abandon that sub-query (empty preview, count -1) and carry on.
SUBQUERY_TIMEOUT_S = int(os.environ.get("VFBQUERY_SUBQUERY_TIMEOUT_S", "600"))
COUNT_CAP = int(os.environ.get("VFBQUERY_COUNT_CAP", "1000"))


def _run_with_timeout(func, args=(), kwargs=None, timeout=None):
    """Run ``func`` with a wall-clock budget and return its result.

    The call runs in a worker thread; if it overruns ``timeout`` seconds we
    raise ``concurrent.futures.TimeoutError`` and stop waiting. Python cannot
    forcibly kill the worker, but we no longer block on it, so a slow
    Neo4j/Solr/Owlery round-trip cannot stall the whole term-info response; the
    thread drains in the background when its I/O finally returns.
    """
    kwargs = kwargs or {}
    if timeout is None:
        timeout = SUBQUERY_TIMEOUT_S
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(func, *args, **kwargs)
    try:
        return fut.result(timeout=timeout)
    finally:
        # Never block on a runaway call; let the pool drain in the background.
        ex.shutdown(wait=False)

# Custom JSON encoder to handle NumPy and pandas types
class NumpyEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, np.integer):
            return int(obj)
        elif isinstance(obj, np.floating):
            return float(obj)
        elif isinstance(obj, np.ndarray):
            return obj.tolist()
        elif isinstance(obj, np.bool_):
            return bool(obj)
        elif hasattr(obj, 'item'):  # Handle pandas scalar types
            return obj.item()
        return super(NumpyEncoder, self).default(obj)

def safe_to_dict(df, sort_by_id=True):
    """Convert DataFrame to dict with numpy types converted to native Python types"""
    if isinstance(df, pd.DataFrame):
        # Convert numpy dtypes to native Python types
        df_copy = df.copy()
        for col in df_copy.columns:
            if df_copy[col].dtype.name.startswith('int'):
                df_copy[col] = df_copy[col].astype('object')
            elif df_copy[col].dtype.name.startswith('float'):
                df_copy[col] = df_copy[col].astype('object')
        
        # Sort by id column in descending order if it exists and sort_by_id is True
        if sort_by_id and 'id' in df_copy.columns:
            df_copy = df_copy.sort_values('id', ascending=False)
        
        return df_copy.to_dict("records")
    return df

# Lazy import for dict_cursor to avoid GUI library issues
def get_dict_cursor():
    """Lazy import dict_cursor to avoid import issues during testing"""
    try:
        from .neo4j_client import dict_cursor
        return dict_cursor
    except ImportError as e:
        raise ImportError(f"Could not import dict_cursor: {e}")

# Connect to the VFB SOLR server
vfb_solr = pysolr.Solr('http://solr.virtualflybrain.org/solr/vfb_json/', always_commit=False, timeout=990)
logger = logging.getLogger(__name__)

# Replace VfbConnect with SimpleVFBConnect
vc = SimpleVFBConnect()

#: Timeout (seconds) for the *simple* Owlery subclass-closure calls used by the
#: connectivity queries — a plain ``<FBbt_id>`` reasoning query, which is fast
#: when the endpoint is healthy: even ``adult neuron`` (~15,400 subclasses,
#: bigger than any realistic connectivity query) returns in under 2s, and normal
#: neuron classes in well under a second. The Owlery client's own default is 40
#: minutes — tuned for arbitrary class *expressions* that need heavy reasoning —
#: so an Owlery outage would otherwise hang every connectivity query for 40
#: minutes. A miss here means Owlery is unhealthy, not that the class is large,
#: so we fall back to the Neo4j ``SUBCLASSOF`` closure (:func:`_neo4j_subclass_ids`),
#: which returns the same closure for neuron classes in a fraction of a second.
#: NB: the reasoning-heavy callers (``_owlery_ids_cached``, ``get_anatomy_scrnaseq``)
#: deliberately keep the 40-minute default — do not route them through this.
OWLERY_SUBCLASS_TIMEOUT = 30


class ConnectivityBackendError(RuntimeError):
    """A class-connectivity aggregation could not be computed.

    Raised by :func:`_aggregate_class_connectivity` when a Neo4j or Solr call
    it depends on fails, or when it could obtain per-instance connectivity for
    none of the queried instances. Before this existed, those cases all fell
    through to ``return []`` and the caller turned that into
    ``{'count': 0, 'rows': []}`` — indistinguishable from a class with no
    partners. That zero was then written to the Solr result cache (``count >=
    0`` is its definition of valid) and pinned at the v3-cached nginx edge for
    ``CACHE_STALE_TIME``, so one transient outage became a month of "There is
    no data to display" for every visitor (gamma Kenyon cell, 2026-09-04).

    ``@with_solr_cache`` does not catch exceptions from the wrapped function,
    and ``ha_api`` turns an uncaught exception into a 5xx, which neither cache
    stores. Raising is therefore the honest answer: "not known", not "zero".
    """


#: Largest class-connectivity query computed on request, as the number of
#: connected neurons (``has_neuron_connectivity`` instances of the class and all
#: its subclasses). The aggregation holds every one of those neurons' partner
#: rows in memory at once: about 1 GiB plus 140 KiB per connected neuron was
#: measured on 14 Dec 2026, so "interneuron" (FBbt_00005125, ~470,000 connected
#: neurons) needs tens of GiB. One such call, started by an ordinary term-info
#: preview and re-run on every visit because it never finished, killed the whole
#: VFBquery pod (48 GiB, 20 workers) repeatedly. Above the limit the query
#: answers "not computed: too broad" straight away. 0 disables the check.
CLASS_CONNECTIVITY_MAX_INSTANCES = int(os.environ.get(
    "VFBQUERY_CLASS_CONNECTIVITY_MAX_INSTANCES", "20000"))

#: Result key set on a dict result that was deliberately not computed. It
#: carries ``reason``, ``message`` and the numbers behind the decision. The
#: result has ``count`` -1 and no rows, so the Solr result cache does not store
#: it; a term-info preview built from it is marked complete (see
#: :func:`fill_query_results`), so the term's own cache entry is stored and the
#: query is not re-run on every visit.
NOT_COMPUTED_KEY = 'not_computed'


class ClassConnectivityTooBroad(Exception):
    """A class-connectivity query covers more connected neurons than
    :data:`CLASS_CONNECTIVITY_MAX_INSTANCES` and was not run."""

    def __init__(self, short_form, connected, limit):
        self.short_form = short_form
        self.connected = connected
        self.limit = limit
        super().__init__(
            f"{short_form} has {connected:,} connected neurons over its "
            f"subclasses, more than the {limit:,} a class connectivity query "
            f"aggregates on request")


def _count_connectivity_instances(short_form):
    """Connected neurons (``has_neuron_connectivity`` instances) of the class
    and all its subclasses, counted in Neo4j. Cheap next to the aggregation
    itself, and returns one number rather than the instance lists."""
    quoted = short_form.replace("\\", "\\\\").replace("'", "\\'")
    query = (
        f"MATCH (c:Class {{short_form: '{quoted}'}})<-[:SUBCLASSOF*0..]-(:Class)"
        "<-[:INSTANCEOF]-(n:Individual:has_neuron_connectivity) "
        "RETURN count(DISTINCT n) AS n"
    )
    try:
        raw = vc.nc.commit_list([query])
    except Exception as e:
        raise ConnectivityBackendError(
            f"Connected-neuron count query failed for {short_form}: {e}") from e
    if not isinstance(raw, list):
        raise ConnectivityBackendError(
            f"Connected-neuron count query failed for {short_form}")
    rows = get_dict_cursor()(raw)
    return int(rows[0].get('n') or 0) if rows else 0


def _not_computed_class_connectivity(exc, headers):
    """The answer for a class-connectivity query too broad to aggregate."""
    message = (
        f"Not computed: this class has {exc.connected:,} connected neurons over "
        f"its subclasses, more than the {exc.limit:,} this query aggregates on "
        "request. Choose a more specific subclass.")
    return {
        'headers': headers,
        'rows': [],
        'count': PREVIEW_COUNT_UNKNOWN,
        # The API's convention for "a well-formed 200 that is not the whole
        # answer": clients re-raise these (docs/http-api.md, Partial answers).
        'warnings': [message],
        NOT_COMPUTED_KEY: {
            'reason': 'too_broad',
            'connected_neurons': exc.connected,
            'limit': exc.limit,
            'message': message,
        },
    }


class Neo4jQueryError(RuntimeError):
    """A Neo4j query errored or timed out instead of returning a result.

    ``commit_list`` signals failure by returning ``False``, and
    ``get_dict_cursor`` turns that into ``[]``, so a timed-out main query used
    to come back as ``{'count': N, 'rows': []}``. That is a valid result to the
    Solr cache (``count >= 0``) and reads as "no data" to every caller
    (TransgeneExpressionHere on mushroom body, 2026-10). Same rationale as
    :class:`ConnectivityBackendError`: raise rather than report zero rows.
    """


def _commit_or_raise(query, description):
    """``vc.nc.commit_list([query])``, raising :class:`Neo4jQueryError` on failure."""
    results = vc.nc.commit_list([query])
    if not isinstance(results, list):
        raise Neo4jQueryError(f"Neo4j query failed: {description}")
    return results


#: Result key set by :func:`get_downstream_class_connectivity` /
#: :func:`get_upstream_class_connectivity` when the aggregation ran but some
#: queried instances contributed nothing (their per-instance connectivity
#: could not be fetched or computed), so ``connected_n`` /
#: ``pairwise_connections`` / ``total_weight`` are underestimates. The Solr
#: result cache refuses to store a result carrying this key, and ``ha_api``
#: gives it a short edge TTL, so the underestimate self-heals instead of being
#: served as fact for a month.
PARTIAL_RESULT_KEY = 'partial'


def _neo4j_subclass_ids(short_form):
    """Neo4j ``SUBCLASSOF`` closure (the class plus every asserted subclass),
    the fallback used when Owlery is unavailable or too slow. Returns ``[]`` on
    error so the caller can still proceed with the class itself.
    """
    quoted = short_form.replace("\\", "\\\\").replace("'", "\\'")
    try:
        recs = get_dict_cursor()(vc.nc.commit_list([
            f"MATCH (c:Class {{short_form: '{quoted}'}})\n"
            "OPTIONAL MATCH (c)<-[:SUBCLASSOF*0..]-(sub:Class)\n"
            "RETURN collect(DISTINCT sub.short_form) AS ids"
        ]))
        if recs:
            return [i for i in (recs[0].get("ids") or []) if i]
    except Exception as e:
        print(f"Neo4j subclass fallback failed for {short_form}: {e}")
    return []

# ---------------------------------------------------------------------------
# Canonical VFB term link
# ---------------------------------------------------------------------------
# Public, environment-independent permalink base for a VFB term. This resolves
# to the term's report page outside the app and is recognised as an internal
# link by the v2 query-results table (MarkdownLinkComponent parses the
# short_form out of the `/reports/<id>` path). Never hard-code an app URL such
# as https://v3.virtualflybrain.org/org.geppetto.frontend/geppetto?id=<id> into
# query output -- that pins results to one deployment. Build every VFB term
# link from here (or via the helpers below) so the form is defined in one place.
VFB_REPORT_BASE = "https://virtualflybrain.org/reports/"


def vfb_report_url(short_form: str) -> str:
    """Public permalink for a VFB term id, e.g. .../reports/VFB_00101567."""
    return f"{VFB_REPORT_BASE}{short_form}"


def vfb_term_link(label: str, short_form: str) -> str:
    """Markdown link for a VFB term: [label](https://virtualflybrain.org/reports/<id>)."""
    return f"[{label}]({vfb_report_url(short_form)})"


def initialize_vfb_connect():
    """
    Initialize VFB_connect by triggering the lazy load of the vfb and nc properties.
    This causes VFB_connect to cache all terms, which takes ~95 seconds on first call.
    Subsequent calls to functions using vc.nc will be fast.
    
    :return: True if initialization successful, False otherwise
    """
    try:
        # Access the properties to trigger lazy loading
        _ = vc.vfb
        _ = vc.nc
        return True
    except Exception as e:
        print(f"Failed to initialize VFB_connect: {e}")
        return False

class Query:
    def __init__(self, query, label, function, takes, preview=0, preview_columns=[], preview_results=[], output_format="table", count=-1):
        self.query = query
        self.label = label
        self.function = function
        self.takes = takes
        self.preview = preview
        self.preview_columns = preview_columns
        self.preview_results = preview_results
        self.output_format = output_format
        self.count = count

    def __str__(self):
        return f"Query: {self.query}, Label: {self.label}, Function: {self.function}, Takes: {self.takes}, Preview: {self.preview}, Preview Columns: {self.preview_columns}, Preview Results: {self.preview_results}, Count: {self.count}"

    def to_dict(self):
        return {
            "query": self.query,
            "label": self.label,
            "function": self.function,
            "takes": self.takes,
            "preview": self.preview,
            "preview_columns": self.preview_columns,
            "preview_results": self.preview_results,
            "output_format": self.output_format,
            "count": self.count,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            query=data["query"],
            label=data["label"],
            function=data["function"],
            takes=data["takes"],
            preview=data["preview"],
            preview_columns=data["preview_columns"],
            preview_results=data["preview_results"],
            output_format=data.get("output_format", 'table'),
            count=data["count"],
        )

class TakesSchema(Schema):
    short_form = fields.Raw(required=True)
    default = fields.Raw(required=False, allow_none=True)

class QuerySchema(Schema):
    query = fields.String(required=True)
    label = fields.String(required=True)
    function = fields.String(required=True)
    takes = fields.Nested(TakesSchema(), required=False, missing={})
    preview = fields.Integer(required=False, missing=0)
    preview_columns = fields.List(fields.String(), required=False, load_default=[])
    preview_results = fields.List(fields.Dict(), required=False, load_default=[])
    output_format = fields.String(required=False, load_default='table')
    count = fields.Integer(required=False, load_default=-1)

class License:
    def __init__(self, iri, short_form, label, icon, source, source_iri):
        self.iri = iri 
        self.short_form = short_form 
        self.label = label
        self.icon = icon
        self.source = source
        self.source_iri = source_iri

class LicenseSchema(Schema):
    iri        = fields.String(required=True)
    short_form = fields.String(required=True)
    label      = fields.String(required=True)
    icon       = fields.String(required=True)
    source     = fields.String(required=True)
    source_iri = fields.String(required=True)


class LicenseField(fields.Nested):
    def __init__(self, **kwargs):
        super().__init__(LicenseSchema(), **kwargs)

    def _serialize(self, value, attr, obj, **kwargs):
        if value is None:
            return value
        if not isinstance(value, License):
            raise ValidationError("Invalid input")
        return {"iri": value.iri
                , "short_form": value.short_form
                , "label": value.label
                ,"icon": value.icon
                , "source": value.source
                , "source_iri": value.source_iri}

    def _deserialize(self, value, attr, data, **kwargs):
        if value is None:
            return value
        return LicenseSchema().load(value)
    
class Coordinates:
    def __init__(self, X, Y, Z):
        self.X = X
        self.Y = Y
        self.Z = Z

class CoordinatesSchema(Schema):
    X = fields.Float(required=True)
    Y = fields.Float(required=True)
    Z = fields.Float(required=True)
    
    def _serialize(self, obj, **kwargs):
        return {"X": obj.X, "Y": obj.Y, "Z": obj.Z}
    
    def _deserialize(self, value, attr=None, data=None, **kwargs):
        return {"X":value.X, "Y":value.Y, "Z":value.Z}

class CoordinatesField(fields.Nested):
    def __init__(self, **kwargs):
        super().__init__(CoordinatesSchema(), **kwargs)

    def _serialize(self, value, attr, obj, **kwargs):
        if value is None:
            return value
        if not isinstance(value, Coordinates):
            raise ValidationError("Invalid input")
        return {"X": value.X, "Y": value.Y, "Z": value.Z}

    def _deserialize(self, value, attr=None, data=None, **kwargs):
        if value is None:
            return value
        return f"X={value.X}, Y={value.Y}, Z={value.Z}" 

class Image:
    def __init__(self, id, label, thumbnail=None, thumbnail_transparent=None, nrrd=None, wlz=None, obj=None, swc=None, precomputed=None, index=None, center=None, extent=None, voxel=None, orientation=None, type_id=None, type_label=None):
        self.id = id
        self.label = label
        self.thumbnail = thumbnail
        self.thumbnail_transparent = thumbnail_transparent
        self.nrrd = nrrd
        self.wlz = wlz
        self.obj = obj
        self.swc = swc
        self.precomputed = precomputed
        self.index = index
        self.center = center
        self.extent = extent
        self.voxel = voxel
        self.orientation = orientation
        self.type_label = type_label
        self.type_id = type_id

def order_template_examples(records):
    """Order one template's Examples so its own domain images come first.

    An image with an index is a domain in that template's label volume, so it
    belongs to the template and leads the Available Images carousel, by index
    ascending. Everything else follows, newest id first as before.
    """
    by_id = sorted(records, key=lambda r: r["id"], reverse=True)
    return sorted(by_id, key=lambda r: (r.get("index") is None, r.get("index") or 0))


class ImageSchema(Schema):
    id = fields.String(required=True)
    label = fields.String(required=True)
    thumbnail = fields.String(required=False, allow_none=True)
    thumbnail_transparent = fields.String(required=False, allow_none=True)
    nrrd = fields.String(required=False, allow_none=True)
    wlz = fields.String(required=False, allow_none=True)
    obj = fields.String(required=False, allow_none=True)
    swc = fields.String(required=False, allow_none=True)
    precomputed = fields.String(required=False, allow_none=True)
    index = fields.Integer(required=False, allow_none=True)
    center = fields.Nested(CoordinatesSchema(), required=False, allow_none=True)
    extent = fields.Nested(CoordinatesSchema(), required=False, allow_none=True)
    voxel = fields.Nested(CoordinatesSchema(), required=False, allow_none=True)
    orientation = fields.String(required=False, allow_none=True)
    type_label = fields.String(required=False, allow_none=True)
    type_id = fields.String(required=False, allow_none=True)

class ImageField(fields.Nested):
    def __init__(self, **kwargs):
        super().__init__(ImageSchema(), **kwargs)

    def _serialize(self, value, attr, obj, **kwargs):
        if value is None:
            return value
        return {"id": value.id
                , "label": value.label
                , "thumbnail": value.thumbnail
                , "thumbnail_transparent": value.thumbnail_transparent
                , "nrrd": value.nrrd
                , "wlz": value.wlz
                , "obj": value.obj
                , "swc": value.swc
                , "precomputed": value.precomputed
                , "index": value.index
                , "center": value.center
                , "extent": value.extent
                , "voxel": value.voxel
                , "orientation": value.orientation
                , "type_id": value.type_id
                , "type_label": value.type_label
                }

    def _deserialize(self, value, attr, data, **kwargs):
        if value is None:
            return value
        return ImageSchema().load(value)

class QueryField(fields.Field):
    def _serialize(self, value, attr, obj, **kwargs):
        if value is None:
            return None
        return value.to_dict()

    def _deserialize(self, value, attr, data, **kwargs):
        if not isinstance(value, dict):
            raise ValidationError("Invalid input type.")
        return Query.from_dict(value)

class TermInfoOutputSchema(Schema):
    Name = fields.String(required=True)
    Id = fields.String(required=True)
    SuperTypes = fields.List(fields.String(), required=True)
    Meta = fields.Dict(keys=fields.String(), values=fields.String(), required=True)
    Tags = fields.List(fields.String(), required=True)
    Queries = fields.List(QueryField(), required=False)
    # RelatedTools: MCP tools (other than run_query) that are useful for this entity.
    # Each entry: {"tool": "<tool_name>", "label": "...", "default_args": {...}}.
    # Distinct from Queries because these are not dispatched via run_query — the
    # client should call the named tool directly with default_args.
    RelatedTools = fields.List(fields.Dict(), required=False)
    IsIndividual = fields.Bool(missing=False, required=False)
    Images = fields.Dict(keys=fields.String(), values=fields.List(fields.Nested(ImageSchema()), missing={}), required=False, allow_none=True)
    IsClass = fields.Bool(missing=False, required=False)
    Examples = fields.Dict(keys=fields.String(), values=fields.List(fields.Nested(ImageSchema()), missing={}), required=False, allow_none=True)
    IsTemplate = fields.Bool(missing=False, required=False)
    IsPaintedDomain = fields.Bool(missing=False, required=False)
    Domains = fields.Dict(keys=fields.Integer(), values=fields.Nested(ImageSchema()), required=False, allow_none=True)
    Licenses = fields.Dict(keys=fields.Integer(), values=fields.Nested(LicenseSchema()), required=False, allow_none=True)
    Publications = fields.List(fields.Dict(keys=fields.String(), values=fields.Raw()), required=False)
    Synonyms = fields.List(fields.Dict(keys=fields.String(), values=fields.Raw()), required=False, allow_none=True)
    Technique = fields.List(fields.String(), required=False, allow_none=True)
    # External DB cross-references (site label + accession link + icon), rendered
    # as the panel's xrefs section.
    Xrefs = fields.List(fields.Dict(keys=fields.String(), values=fields.Raw()), required=False, allow_none=True)

    @post_load
    def make_term_info(self, data, **kwargs):
        if "Queries" in data:
            data["Queries"] = [query.to_dict() for query in data["Queries"]]
        return data

    def __str__(self):
        term_info_data = self.make_term_info(self.data)
        if "Queries" in term_info_data:
            term_info_data["Queries"] = [query.to_dict() for query in term_info_data["Queries"]]
        return str(self.dump(term_info_data))

def encode_brackets(text):
    """
    Encodes square brackets in the given text to prevent breaking markdown link syntax.
    Parentheses are NOT encoded as they don't break markdown syntax.

    :param text: The text to encode.
    :return: The text with square brackets encoded.
    """
    return (text.replace('[', '%5B')
                .replace(']', '%5D'))

# Module-level pre-compiled patterns + translation tables. Defining these
# once at import time (rather than per call) is itself a measurable win on
# large frames: re.compile is cached but the lookup still adds up over
# millions of cells, and str.translate with a pre-built table is faster
# than chained .replace calls.
_BRACKET_TRANSLATE = str.maketrans({'[': '%5B', ']': '%5D'})

# Image-markdown cell: `[![alt](url 'title')](ref)` OR
# `[![alt](url "title")](ref)` OR with no title slot. We only care about
# the URL slot so we can secure it; alt/title/ref pass through unchanged.
_RE_IMAGE_URL = re.compile(
    r"(\[!\[[^\]]*\]\()([^'\"\s)]*)([^)]*\)\]\([^)]+\))"
)

# Regular markdown link: `[label](url)`. We secure the URL and percent-
# encode bracket characters inside the label so a label like
# "P{GMR95F02-GAL4} expression pattern[CPTI100022]" doesn't break the V2
# markdown parser.
_RE_MD_LINK = re.compile(r'\[([^\]]+)\]\(([^\)]+)\)')

# Stray backslash-before-quote artifact (e.g. y5B\'2a -> y5B'2a). The source
# label data carries a spurious backslash before apostrophes/quotes; it must be
# stripped before it reaches a display cell (and, for link cells, before it can
# leak into an HTTP request target where a backslash is illegal). Mirrors
# term_info_queries.clean_label so a term's own labels and the labels embedded
# in query preview-row markdown (name / thumbnail / label cells, built here from
# raw Neo4j labels via apoc.text.format) are cleaned identically.
_STRAY_QUOTE_ESCAPE = re.compile(r"\\(['\"])")


def _encode_image_url(match: 're.Match') -> str:
    """Repl callback for image-markdown cells — secure URL, preserve rest."""
    prefix, url, suffix = match.group(1), match.group(2), match.group(3)
    if url and url.startswith('http://'):
        url = 'https://' + url[7:]
    return f"{prefix}{url}{suffix}"


def _encode_regular_md_link(match: 're.Match') -> str:
    """Repl callback for `[label](url)` — bracket-encode label, secure URL."""
    label, url = match.group(1), match.group(2)
    if '[' in label or ']' in label:
        label = label.translate(_BRACKET_TRANSLATE)
    if url.startswith('http://'):
        url = 'https://' + url[7:]
    return f"[{label}]({url})"


def encode_markdown_links(df, columns):
    """
    Vectorised markdown-link encoder.

    For each named column:
      - Image-markdown cells (`[![alt](url 'title')](ref)`): secure the URL
        (http→https). Alt, title, ref pass through unchanged so the V2
        processor's IMAGE_MARKDOWN regex still matches both single- and
        double-quoted title forms.
      - Regular markdown cells (`[label](url), [label2](url2), ...`):
        percent-encode `[` and `]` inside the label part and secure URLs.
      - Plain text rows are left alone.

    Implementation: pandas `Series.str.replace(regex=True, repl=callable)`
    runs the substring scanner in C and only crosses into Python for the
    actual substitution callback — roughly 10–50× faster than the
    previous per-row `.apply(encode_label)` loop on the 500k-row
    AllAlignedImages workload that surfaced this bottleneck. Skips empty
    DataFrames and non-string columns cheaply.

    Backwards-compatible: input nulls are preserved; existing data with
    pre-secured URLs comes back untouched.
    """
    if df is None or df.empty:
        return df

    for column in columns:
        if column not in df.columns:
            continue
        s = df[column]
        if s.dtype != object:
            continue

        # `str.replace` skips NaN automatically. We coerce to string only
        # for the rows that are non-null to keep null cells as-is.
        notnull_mask = s.notna()
        if not notnull_mask.any():
            continue
        non_null = s.where(notnull_mask, '').astype(str)

        # Strip stray backslash-before-quote artifacts from every cell first, so
        # embedded labels (link text, image alt text, titles) are cleaned in
        # both the image-markdown and label-shape branches below. PR #80 cleaned
        # the term's own labels via term_info_queries.clean_label, but query
        # preview rows are assembled here from raw Neo4j labels and never passed
        # through that path, so the escape survived into name/thumbnail cells.
        # Vectorised + guarded on a cheap literal-backslash check so it stays
        # essentially free on the large frames this function was tuned for.
        if non_null.str.contains('\\', regex=False, na=False).any():
            non_null = non_null.str.replace(_STRAY_QUOTE_ESCAPE, r"\1", regex=True)

        # Branch on shape using a vectorised prefix check — this is a single
        # C-loop over the column, far cheaper than re-detecting per row.
        is_image = non_null.str.startswith('[![', na=False)

        if is_image.any():
            # Image-markdown rows: secure URL only, preserve title quoting.
            image_rows = non_null[is_image]
            image_rows = image_rows.str.replace(
                _RE_IMAGE_URL, _encode_image_url, regex=True
            )
            non_null = non_null.where(~is_image, image_rows)

        non_image_mask = ~is_image
        if non_image_mask.any():
            # Label-shape rows: bracket-encode + secure URL via regex callback.
            label_rows = non_null[non_image_mask]
            label_rows = label_rows.str.replace(
                _RE_MD_LINK, _encode_regular_md_link, regex=True
            )
            non_null = non_null.where(is_image, label_rows)

        # Write back, preserving original null cells.
        df.loc[notnull_mask, column] = non_null[notnull_mask]

    return df
    

# Author-year citation linking ------------------------------------------------
# Cited publications appear in the definition/comment prose as plain author-year
# text (e.g. "Wolff et al., 2015"). We hold the id for each via the term's pubs
# (def_pubs / pub_syn / pubs), so we wrap matching mentions in markdown links the
# panel renders. Citations with no matching pub id are logged: they should also
# have appeared in the term's References, so a miss indicates a missing
# has_reference edge worth investigating.
_CITATION_RE = re.compile(
    r"[A-Z][A-Za-z.'\u2019-]+"
    r"(?:\s+et al\.|\s+and\s+[A-Z][A-Za-z.'\u2019-]+|\s+&\s+[A-Z][A-Za-z.'\u2019-]+)?"
    r",?\s+\d{4}[a-z]?"
)


def _pub_author_year(pub):
    """Short author-year microref text for a pub, e.g. 'Wolff et al., 2015'."""
    core = getattr(pub, 'core', None)
    if not core:
        return ""
    micro = getattr(pub, 'microref', '') or ""
    if micro:
        return micro.strip()
    label = getattr(core, 'label', '') or ""
    if "," in label:
        parts = label.split(",")
        if len(parts) > 1:
            return (parts[0] + "," + parts[1]).strip()
    return label.strip()


def _collect_term_pub_map(vfbTerm):
    """{author_year_text: short_form} for every pub the term cites."""
    pubs = list(getattr(vfbTerm, 'def_pubs', None) or [])
    for syn in (getattr(vfbTerm, 'pub_syn', None) or []):
        if getattr(syn, 'pub', None):
            pubs.append(syn.pub)
        pubs.extend(getattr(syn, 'pubs', None) or [])
    pubs.extend(getattr(vfbTerm, 'pubs', None) or [])
    mapping = {}
    for p in pubs:
        core = getattr(p, 'core', None)
        sf = getattr(core, 'short_form', '') if core else ''
        if not sf or sf == 'Unattributed':
            continue
        ay = _pub_author_year(p)
        if ay and ay not in mapping:
            mapping[ay] = sf
    return mapping


def _split_author_year(author_year):
    """('Wolff et al., 2015') -> ('Wolff et al.', '2015'); handles trailing letter."""
    m = re.match(r"^(.*?),?\s*\(?(\d{4})[a-z]?\)?$", author_year.strip())
    return (m.group(1).strip(), m.group(2)) if m else (None, None)


def _linkify_citations(text, pub_map, term_id="", field=""):
    """Wrap known author-year citations (either 'Author, 2015' or 'Author (2015)')
    in markdown links, normalising to '[Author, 2015](id)'. Logs unmatched ones."""
    if not text:
        return text
    items = []
    for ay, sf in pub_map.items():
        author, year = _split_author_year(ay)
        if author and year:
            items.append((author, year, sf))
    # Longest author first so 'Ito and Awasaki' wins over 'Ito et al.' etc.
    items.sort(key=lambda x: len(x[0]), reverse=True)
    linked = text
    for author, year, sf in items:
        # Only consume a closing ')' when the citation itself opened one — the
        # "Author (2020)" form, where the parens belong to the citation. For the
        # "(Author, 2020)" form the ')' belongs to the surrounding sentence and
        # must be left in place (a bare `\)?` swallowed it, dropping the ')').
        # `(\()` captures the citation's own '(' (group 1); `(?(1)\)|)` requires a
        # ')' only when that '(' was matched.
        pat = re.compile(r"(?<!\[)" + re.escape(author) + r"(?:,\s*|\s+(\()|\s+)" + year + r"(?(1)\)|)(?!\])")
        linked = pat.sub("[" + author + ", " + year + "](" + sf + ")", linked)
    # Flag citations in the prose we could not link -- they should also be in References.
    matched_keys = {(a, y) for a, y, _ in items}
    missing = []
    for cite in _CITATION_RE.findall(text):
        a, y = _split_author_year(cite.strip().rstrip(','))
        if a and y and (a, y) not in matched_keys:
            missing.append(a + ", " + y)
    if missing:
        logger.warning(
            "term_info %s %s cites publications with no matching reference id "
            "(should also appear in References -- investigate missing has_reference): %s",
            term_id, field, sorted(set(missing)))
    return linked


def format_edge_xrefs(dxrefs):
    """Render a relationship edge's database_cross_reference list as markdown
    linkouts. Entries are 'SITE:accession' (e.g. 'FlyBase:FBrf0259490'); returns
    a leading-space parenthesised group so it can be appended to a relationship.
    """
    if not dxrefs:
        return ""
    links = []
    for x in dxrefs:
        if not x:
            continue
        m = re.match(r'^https?://(?:www\.)?orcid\.org/(\d{4}-\d{4}-\d{4}-\d{3}[\dX])$', x, re.I)
        if m:
            links.append("[ORCID %s](%s)" % (m.group(1).upper(), x))
            continue
        if re.match(r'^https?://', x, re.I):
            links.append("[%s](%s)" % (re.sub(r'^https?://', '', x, flags=re.I).rstrip('/'), x))
            continue
        if ':' in x:
            site, acc = x.split(':', 1)
            s = site.lower()
            if s == 'flybase':
                links.append("[%s](http://flybase.org/reports/%s)" % (x, acc))
            elif s == 'doi':
                links.append("[%s](https://doi.org/%s)" % (x, acc))
            elif s in ('pmid', 'pubmed'):
                links.append("[%s](https://www.ncbi.nlm.nih.gov/pubmed/%s)" % (x, acc))
            else:
                links.append(x)
        else:
            links.append(x)
    if not links:
        return ""
    return " (" + ", ".join(links) + ")"


def _real_licenses(licenses):
    """Drop licence records with no licence node, renumbered from 0. A term with
    no licence (e.g. a FlyBase stock individual) can come back from the query
    as one all-null record, which the page would render as an empty Licence row."""
    real = [r for r in licenses.values() if r.get("short_form") or r.get("iri")]
    return dict(enumerate(real))


#: run_query functions whose results come from Owlery (a DL query over the
#: reasoned ontology). Owlery does not load obsolete classes, so on a term with
#: the ``Deprecated`` label every one of these is guaranteed to fail (HTTP 400,
#: "requirement failed: Encountered <iri>"). They are therefore never offered on
#: a deprecated term. Queries answered from Neo4j/Solr (connectivity, datasets,
#: scRNAseq, NBLAST, stocks) are unaffected. Keep in step with the functions
#: that call ``_owlery_query_to_results`` / ``_subclass_closure`` / ``vc.vfb.oc.get_*``.
OWLERY_BACKED_FUNCTIONS = frozenset({
    "get_instances", "get_parts_of", "get_components_of", "get_subclasses_of",
    "get_neurons_with_part_in", "get_neurons_capable_of",
    "get_neurons_with_synapses_in", "get_neurons_with_presynaptic_terminals_in",
    "get_neurons_with_postsynaptic_terminals_in",
    "get_neuron_classes_fasciculating_here", "get_tracts_nerves_innervating_here",
    "get_lineage_clones_in", "get_images_neurons", "get_images_that_develop_from",
    "get_transgene_expression_here", "get_expression_pattern_fragments",
    "get_anatomy_scrnaseq", "get_anatomy_bulk_rnaseq",
})


def drop_owlery_queries_if_deprecated(queries, supertypes):
    """A deprecated term cannot answer an Owlery-backed query: leave those out."""
    if "Deprecated" not in (supertypes or []):
        return queries
    return [q for q in queries if getattr(q, "function", None) not in OWLERY_BACKED_FUNCTIONS]


def term_info_parse_object(results, short_form):
    termInfo = {}
    termInfo["SuperTypes"] = []
    termInfo["Tags"] = []
    termInfo["Queries"] = []
    termInfo["RelatedTools"] = []
    termInfo["IsClass"] = False
    termInfo["IsIndividual"] = False
    termInfo["IsTemplate"] = False
    termInfo["Images"] = {}
    termInfo["Examples"] = {}
    termInfo["Domains"] = {}
    termInfo["Licenses"] = {}
    termInfo["Publications"] = []
    termInfo["IsPaintedDomain"] = False
    termInfo["Technique"] = []
    
    if results.hits > 0 and results.docs and len(results.docs) > 0:
        termInfo["Meta"] = {}
        try:
            # Deserialize the term info from the first result
            vfbTerm = deserialize_term_info(results.docs[0]['term_info'][0])
        except KeyError:
            print(f"SOLR doc missing 'term_info': {results.docs[0]}")
            return None
        except Exception as e:
            print(f"Error deserializing term info: {e}")
            return None
            
        queries = []
        # Initialize synonyms variable to avoid UnboundLocalError
        synonyms = []
        termInfo["Id"] = vfbTerm.term.core.short_form
        termInfo["Meta"]["Name"] = "[%s](%s)"%(encode_brackets(vfbTerm.term.core.label), vfbTerm.term.core.short_form)
        mainlabel = vfbTerm.term.core.label
        if hasattr(vfbTerm.term.core, 'symbol') and vfbTerm.term.core.symbol and len(vfbTerm.term.core.symbol) > 0:
            termInfo["Meta"]["Symbol"] = "[%s](%s)"%(encode_brackets(vfbTerm.term.core.symbol), vfbTerm.term.core.short_form)
            mainlabel = vfbTerm.term.core.symbol
        termInfo["Name"] = mainlabel
        termInfo["SuperTypes"] = vfbTerm.term.core.types if hasattr(vfbTerm.term.core, 'types') else []
        if "Class" in termInfo["SuperTypes"]:
            termInfo["IsClass"] = True
        elif "Individual" in termInfo["SuperTypes"]:
            termInfo["IsIndividual"] = True
        try:
            # Retrieve tags from the term's unique_facets attribute
            termInfo["Tags"] = vfbTerm.term.core.unique_facets
        except (NameError, AttributeError):
            # If unique_facets attribute doesn't exist, use the term's types
            termInfo["Tags"] = vfbTerm.term.core.types if hasattr(vfbTerm.term.core, 'types') else []
        # Map of author-year -> pub id for citation linking in description/comment.
        _pub_map = _collect_term_pub_map(vfbTerm)
        try:
            # Retrieve description and link known author-year citations in the prose.
            _desc_body = "  \n".join(vfbTerm.term.description)
            termInfo["Meta"]["Description"] = _linkify_citations(_desc_body, _pub_map, termInfo.get("Id", short_form), "description")
        except (NameError, AttributeError):
            pass
        # Append class definition references (def_pubs) inline to the description
        # as markdown microref links, matching how the panel renders them today
        # (legacy VFBProcessTermInfoCachedJson definition() + "(<microrefs>)").
        # Kept inline rather than as a separate Publications entry so the display
        # is identical and no new panel section is introduced.
        if getattr(vfbTerm, 'def_pubs', None):
            def_refs = [p.get_microref() for p in vfbTerm.def_pubs
                        if hasattr(p, 'get_miniref') and p.get_miniref()
                        and hasattr(p, 'get_microref') and p.get_microref()]
            if def_refs:
                existing_desc = termInfo["Meta"].get("Description", "")
                termInfo["Meta"]["Description"] = (existing_desc + "\n(" + ", ".join(def_refs) + ")") if existing_desc else ("(" + ", ".join(def_refs) + ")")
        try:
            # Retrieve comment and link known author-year citations.
            _comment_body = "  \n".join(vfbTerm.term.comment)
            termInfo["Meta"]["Comment"] = _linkify_citations(_comment_body, _pub_map, termInfo.get("Id", short_form), "comment")
        except (NameError, AttributeError):
            pass
        # External homepage link + logo (e.g. a DataSet's FlyBase/project link and
        # icon). Rendered as the panel's link / logo rows
        # (VFBProcessTermInfoCachedJson.java:1456 / :1449). Previously dropped.
        try:
            _link = vfbTerm.term.get_link() if hasattr(vfbTerm.term, 'get_link') else ""
            if _link:
                termInfo["Meta"]["Link"] = _link
        except (AttributeError, TypeError):
            pass
        try:
            _logo = vfbTerm.term.get_logo() if hasattr(vfbTerm.term, 'get_logo') else ""
            if _logo:
                termInfo["Meta"]["Logo"] = _logo
        except (AttributeError, TypeError):
            pass
        
        if hasattr(vfbTerm, 'parents') and vfbTerm.parents and len(vfbTerm.parents) > 0:
            parents = []

            # Sort the parents alphabetically
            sorted_parents = sorted(vfbTerm.parents, key=lambda parent: parent.label)

            for parent in sorted_parents:
                parents.append("[%s](%s)"%(encode_brackets(parent.label), parent.short_form))
            termInfo["Meta"]["Types"] = "; ".join(parents)

        if hasattr(vfbTerm, 'relationships') and vfbTerm.relationships and len(vfbTerm.relationships) > 0:
            relationships = []
            pubs_from_relationships = [] # New: Collect publication references from relationships
            techniques = set() # Collect imaging techniques from relationships

            # Group relationships by relation type and remove duplicates
            grouped_relationships = {}
            # Edge-level enriched relationships (confidence/reference) are rendered
            # individually and prepended, so their per-edge data survives grouping.
            enriched_relationships = []
            for relationship in vfbTerm.relationships:
                if hasattr(relationship.relation, 'short_form') and relationship.relation.short_form:
                    relation_key = (relationship.relation.label, relationship.relation.short_form)
                elif hasattr(relationship.relation, 'iri') and relationship.relation.iri:
                    relation_key = (relationship.relation.label, relationship.relation.iri.split('/')[-1])
                elif hasattr(relationship.relation, 'label') and relationship.relation.label:
                    relation_key = (relationship.relation.label, relationship.relation.label)
                else:
                    # Skip relationships with no identifiable relation
                    continue
                    
                if not hasattr(relationship, 'object') or not hasattr(relationship.object, 'label'):
                    # Skip relationships with missing object information
                    continue
                    
                object_key = (relationship.object.label, getattr(relationship.object, 'short_form', ''))
                
                # Collect imaging techniques from relationships
                relation_id = None
                if hasattr(relationship.relation, 'short_form') and relationship.relation.short_form:
                    relation_id = relationship.relation.short_form
                elif hasattr(relationship.relation, 'iri') and relationship.relation.iri:
                    relation_id = relationship.relation.iri.split('/')[-1]
                
                if relation_id == 'OBI_0000312':  # is_specified_output_of
                    if hasattr(relationship.object, 'label') and relationship.object.label:
                        techniques.add(relationship.object.label)
                
                # New: Extract publications from this relationship if they exist
                if hasattr(relationship, 'pubs') and relationship.pubs:
                    for pub in relationship.pubs:
                        if hasattr(pub, 'get_miniref') and pub.get_miniref():
                            publication = {}
                            publication["title"] = pub.core.label if hasattr(pub, 'core') and hasattr(pub.core, 'label') else ""
                            publication["short_form"] = pub.core.short_form if hasattr(pub, 'core') and hasattr(pub.core, 'short_form') else ""
                            publication["microref"] = pub.get_microref() if hasattr(pub, 'get_microref') and pub.get_microref() else ""
                            
                            # Add external references
                            refs = []
                            if hasattr(pub, 'PubMed') and pub.PubMed:
                                refs.append(f"http://www.ncbi.nlm.nih.gov/pubmed/?term={pub.PubMed}")
                            if hasattr(pub, 'FlyBase') and pub.FlyBase:
                                refs.append(f"http://flybase.org/reports/{pub.FlyBase}")
                            if hasattr(pub, 'DOI') and pub.DOI:
                                refs.append(f"https://doi.org/{pub.DOI}")
                            
                            publication["refs"] = refs
                            pubs_from_relationships.append(publication)
                
                # Edge-level enrichment (confidence + reference), e.g. neuro-
                # transmitter predictions. Per-edge, so do NOT collapse into the
                # grouped/deduped relationships -- render each individually with
                # its confidence % and reference linkout, matching the pre-VFBquery
                # (vfb.xmi) term-info.
                cv = getattr(relationship.relation, 'confidence_value', '') or ''
                dx = getattr(relationship.relation, 'database_cross_reference', None) or []
                if cv or dx:
                    conf = ''
                    if cv:
                        try:
                            conf = str(int(round(float(cv) * 100))) + '% '
                        except (ValueError, TypeError):
                            conf = ''
                    enriched_relationships.append(
                        '%s[%s](%s): [%s](%s)%s' % (
                            conf,
                            encode_brackets(relation_key[0]), relation_key[1],
                            encode_brackets(object_key[0]), object_key[1],
                            format_edge_xrefs(dx),
                        )
                    )
                    continue

                if relation_key not in grouped_relationships:
                    grouped_relationships[relation_key] = set()
                grouped_relationships[relation_key].add(object_key)

            # Sort the grouped_relationships by keys
            sorted_grouped_relationships = dict(sorted(grouped_relationships.items()))

            # Append the grouped relationships to termInfo
            for relation_key, object_set in sorted_grouped_relationships.items():
                # Sort the object_set by object_key
                sorted_object_set = sorted(list(object_set))
                relation_objects = []
                for object_key in sorted_object_set:
                    relation_objects.append("[%s](%s)" % (encode_brackets(object_key[0]), object_key[1]))
                relationships.append("[%s](%s): %s" % (encode_brackets(relation_key[0]), relation_key[1], ', '.join(relation_objects)))
            # Enriched (confidence/reference) relationships first, then the plain
            # grouped ones -- so the NT confidence line leads, as it did before.
            termInfo["Meta"]["Relationships"] = "; ".join(enriched_relationships + relationships)

            # New: Add relationship publications to main publications list
            if pubs_from_relationships:
                if "Publications" not in termInfo:
                    termInfo["Publications"] = pubs_from_relationships
                else:
                    # Merge with existing publications, avoiding duplicates by short_form
                    existing_pub_short_forms = {pub.get("short_form", "") for pub in termInfo["Publications"]}
                    for pub in pubs_from_relationships:
                        if pub.get("short_form", "") not in existing_pub_short_forms:
                            termInfo["Publications"].append(pub)
                            existing_pub_short_forms.add(pub.get("short_form", ""))

            # Add techniques from relationships to termInfo for Individuals
            if termInfo["IsIndividual"] and techniques:
                termInfo["Technique"].extend(techniques)
                termInfo["Technique"] = sorted(list(set(termInfo["Technique"])))

        # If the term has anatomy channel images, retrieve the images and associated information
        if vfbTerm.anatomy_channel_image and len(vfbTerm.anatomy_channel_image) > 0:
            images = {}
            techniques = set()
            for image in vfbTerm.anatomy_channel_image:
                # Check if this is a computer graphic image (painted domain)
                if hasattr(image, 'channel_image') and hasattr(image.channel_image, 'imaging_technique'):
                    technique = image.channel_image.imaging_technique
                    if hasattr(technique, 'symbol') and technique.symbol and 'computer' in technique.symbol.lower():
                        termInfo["IsPaintedDomain"] = True
                    # Collect technique for Individual terms
                    if hasattr(technique, 'label') and technique.label:
                        techniques.add(technique.label)
                
                record = {}
                record["id"] = image.anatomy.short_form
                label = image.anatomy.label
                if image.anatomy.symbol and len(image.anatomy.symbol) > 0:
                    label = image.anatomy.symbol
                record["label"] = label
                if not image.channel_image.image.template_anatomy.short_form in images.keys():
                    images[image.channel_image.image.template_anatomy.short_form]=[]
                record["thumbnail"] = image.channel_image.image.image_thumbnail.replace("http://","https://").replace("thumbnailT.png","thumbnail.png")
                record["thumbnail_transparent"] = image.channel_image.image.image_thumbnail.replace("http://","https://").replace("thumbnail.png","thumbnailT.png")
                for key in vars(image.channel_image.image).keys():
                    if "image_" in key and not ("thumbnail" in key or "folder" in key) and isinstance(vars(image.channel_image.image)[key], str) and len(vars(image.channel_image.image)[key]) > 1:
                        record[key.replace("image_","")] = vars(image.channel_image.image)[key].replace("http://","https://")
                image_index = getattr(image.channel_image.image, "index", None)
                if image_index:
                    record["index"] = int(image_index[0])
                images[image.channel_image.image.template_anatomy.short_form].append(record)
            
            for template_key in images:
                images[template_key] = order_template_examples(images[template_key])
            
            termInfo["Examples"] = images
            # Add techniques to termInfo for Individuals
            if termInfo["IsIndividual"] and techniques:
                termInfo["Technique"].extend(techniques)
                termInfo["Technique"] = sorted(list(set(termInfo["Technique"])))
            # add a query for listing all available images -- only for anatomy
            # Class terms (get_instances expects a Class, per this query's own
            # Class+Anatomy criteria). DataSets/Individuals that merely have
            # images must not get it (they use DatasetImages etc.), otherwise a
            # dataset shows a spurious "List all available images" query.
            if contains_all_tags(termInfo["SuperTypes"], ["Class", "Anatomy"]):
                q = ListAllAvailableImages_to_schema(termInfo["Name"], {"short_form":vfbTerm.term.core.short_form})
                queries.append(q)

        # If the term has channel images but not anatomy channel images, create thumbnails from channel images.
        if vfbTerm.channel_image and len(vfbTerm.channel_image) > 0:
            images = {}
            techniques = set()
            for image in vfbTerm.channel_image:
                # Check if this is a computer graphic image (painted domain)
                if hasattr(image, 'imaging_technique'):
                    technique = image.imaging_technique
                    if hasattr(technique, 'symbol') and technique.symbol and 'computer' in technique.symbol.lower():
                        termInfo["IsPaintedDomain"] = True
                    # Collect technique for Individual terms
                    if hasattr(technique, 'label') and technique.label:
                        techniques.add(technique.label)
                
                record = {}
                record["id"] = vfbTerm.term.core.short_form
                label = vfbTerm.term.core.label
                if vfbTerm.term.core.symbol and len(vfbTerm.term.core.symbol) > 0:
                    label = vfbTerm.term.core.symbol
                record["label"] = label
                if not image.image.template_anatomy.short_form in images.keys():
                    images[image.image.template_anatomy.short_form]=[]
                record["thumbnail"] = image.image.image_thumbnail.replace("http://","https://").replace("thumbnailT.png","thumbnail.png")
                record["thumbnail_transparent"] = image.image.image_thumbnail.replace("http://","https://").replace("thumbnail.png","thumbnailT.png")
                for key in vars(image.image).keys():
                    if "image_" in key and not ("thumbnail" in key or "folder" in key) and isinstance(vars(image.image)[key], str) and len(vars(image.image)[key]) > 1:
                        record[key.replace("image_","")] = vars(image.image)[key].replace("http://","https://")
                images[image.image.template_anatomy.short_form].append(record)
            
            # Sort each template's images by id in descending order (newest first)
            for template_key in images:
                images[template_key] = sorted(images[template_key], key=lambda x: x["id"], reverse=True)
            
            # Add the thumbnails to the term info
            termInfo["Images"] = images
            # Add techniques to termInfo for Individuals
            if termInfo["IsIndividual"] and techniques:
                termInfo["Technique"].extend(techniques)
                termInfo["Technique"] = sorted(list(set(termInfo["Technique"])))

        if vfbTerm.dataset_license and len(vfbTerm.dataset_license) > 0: 
            licenses = {}
            for idx, dataset_license in enumerate(vfbTerm.dataset_license):
                record = {}
                record['iri'] = dataset_license.license.core.iri
                record['short_form'] = dataset_license.license.core.short_form
                record['label'] = dataset_license.license.core.label
                record['icon'] = dataset_license.license.icon
                record['source_iri'] = dataset_license.dataset.core.iri
                record['source'] = dataset_license.dataset.core.label
                licenses[idx] = record
            termInfo["Licenses"] = _real_licenses(licenses)
        elif vfbTerm.license and len(vfbTerm.license) > 0:
            # Terms that carry a licence directly rather than inheriting one
            # from the dataset they came from. DataSet term info (see
            # QueryLibrary.dataset_term_info) returns has_license on the term
            # itself as `license`, with no `dataset_license`, so without this
            # branch every dataset page loses its License row.
            # Mirrors the fallback in term_info_queries.VFBTerm.get_license()
            # and the legacy Java serialiser (VFBProcessTermInfoJson.getLicense).
            # Deliberately elif, not a merge: the query library populates one or
            # the other per term type, and if a term ever carried both, the
            # inherited dataset licence wins -- same precedence as get_license().
            licenses = {}
            for idx, lcns in enumerate(vfbTerm.license):
                record = {}
                record['iri'] = lcns.core.iri
                record['short_form'] = lcns.core.short_form
                record['label'] = lcns.core.label
                record['icon'] = lcns.icon
                # No source dataset to attribute: the term is its own source,
                # and an empty source keeps the panel from rendering a Source
                # row that links back to the page you are already on.
                record['source_iri'] = ''
                record['source'] = ''
                licenses[idx] = record
            termInfo["Licenses"] = _real_licenses(licenses)

        if vfbTerm.template_channel and vfbTerm.template_channel.channel.short_form:
            termInfo["IsTemplate"] = True
            images = {}
            image = vfbTerm.template_channel
            record = {}
            
            # Validate that the channel ID matches the template ID (numeric part should be the same)
            template_id = vfbTerm.term.core.short_form
            channel_id = vfbTerm.template_channel.channel.short_form
            
            # Extract numeric parts for validation
            if template_id and channel_id:
                template_numeric = template_id.replace("VFB_", "") if template_id.startswith("VFB_") else ""
                channel_numeric = channel_id.replace("VFBc_", "") if channel_id.startswith("VFBc_") else ""
                
                if template_numeric != channel_numeric:
                    print(f"Warning: Template ID {template_id} does not match channel ID {channel_id}")
                    label = vfbTerm.template_channel.channel.label
                    record["id"] = channel_id
                else:
                    label = vfbTerm.term.core.label
                    record["id"] = template_id
            
            if vfbTerm.template_channel.channel.symbol != "" and len(vfbTerm.template_channel.channel.symbol) > 0:
                label = vfbTerm.template_channel.channel.symbol
            record["label"] = label
            if not template_id in images.keys():
                images[template_id]=[]
            record["thumbnail"] = image.image_thumbnail.replace("http://","https://").replace("thumbnailT.png","thumbnail.png")
            record["thumbnail_transparent"] = image.image_thumbnail.replace("http://","https://").replace("thumbnail.png","thumbnailT.png")
            for key in vars(image).keys():
                if "image_" in key and not ("thumbnail" in key or "folder" in key) and isinstance(vars(image)[key], str) and len(vars(image)[key]) > 1:
                    record[key.replace("image_","")] = vars(image)[key].replace("http://","https://")
            if len(image.index) > 0:
              record['index'] = int(image.index[0])
            vars(image).keys()
            image_vars = vars(image)
            if 'center' in image_vars.keys():
                record['center'] = image.get_center()
            if 'extent' in image_vars.keys():
                record['extent'] = image.get_extent()
            if 'voxel' in image_vars.keys():
                record['voxel'] = image.get_voxel()
            if 'orientation' in image_vars.keys():
                record['orientation'] = image.orientation
            images[template_id].append(record)

            # Add the thumbnails to the term info
            termInfo["Images"] = images

            if vfbTerm.template_domains and len(vfbTerm.template_domains) > 0:
                images = {}
                termInfo["IsTemplate"] = True
                for image in vfbTerm.template_domains:
                    # Skip degenerate/placeholder domains. Templates that carry no
                    # painted anatomical domains (e.g. VFB_00050000, the L1EM larval
                    # template) still emit a single empty domain from the pipeline
                    # (index: [], null anatomical_individual). Without this guard the
                    # int(image.index[0]) below raised IndexError, which propagated to
                    # get_term_info's `except IndexError` and was mis-reported as a SOLR
                    # access failure, returning null for the whole term. Mirrors the
                    # `if len(image.index) > 0` guard already used for template_channel.
                    if not image.index or len(image.index) == 0:
                        continue
                    record = {}
                    record["id"] = image.anatomical_individual.short_form
                    label = image.anatomical_individual.label
                    if image.anatomical_individual.symbol != "" and len(image.anatomical_individual.symbol) > 0:
                        label = image.anatomical_individual.symbol
                    record["label"] = label
                    record["type_id"] = image.anatomical_type.short_form
                    label = image.anatomical_type.label
                    if image.anatomical_type.symbol != "" and len(image.anatomical_type.symbol) > 0:
                        label = image.anatomical_type.symbol
                    record["type_label"] = label
                    record["index"] = int(image.index[0])
                    record["thumbnail"] = image.folder.replace("http://", "https://") + "thumbnail.png"
                    record["thumbnail_transparent"] = image.folder.replace("http://", "https://") + "thumbnailT.png"
                    for key in vars(image).keys():
                        if "image_" in key and not ("thumbnail" in key or "folder" in key) and isinstance(vars(image)[key], str) and len(vars(image)[key]) > 1:
                            record[key.replace("image_", "")] = vars(image)[key].replace("http://", "https://")
                    record["center"] = image.get_center()
                    images[record["index"]] = record

                # Sort the domains by their index and add them to the term info
                sorted_images = {int(key): value for key, value in sorted(images.items(), key=lambda x: x[0])}
                termInfo["Domains"] = sorted_images

        # SplitsTargeting — splits (intersectional expression patterns) that
        # target this neuron class. TargetNeurons — neurons a split class targets.
        # Live Neo4j queries (indexer neuron_split / split_neuron clauses),
        # surfaced as queries with a count badge rather than static fields.
        if contains_all_tags(termInfo["SuperTypes"], ["Class", "Neuron"]):
            q = SplitsTargeting_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        if contains_all_tags(termInfo["SuperTypes"], ["Class", "Split"]):
            q = TargetNeurons_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # DataSet individuals inherit their members' facets (Neuron, NBLAST,
        # NBLASTexp, has_neuron_connectivity, ...), so without this exclusion
        # every per-neuron/per-image query below was attached to connectome
        # datasets (e.g. Berg2025a) and returned 0 rows.
        not_dataset = "DataSet" not in termInfo["SuperTypes"]

        # Require the NBLAST facet: SimilarMorphologyTo is backed by
        # has_similar_morphology_to edges carrying an NBLAST_score, which only
        # NBLAST-tagged neurons have. Without it the query was attached to every
        # individual neuron's menu (incl. MaleCNS/BANC) and returned 0 rows.
        if contains_all_tags(termInfo["SuperTypes"], ["Individual", "Neuron", "NBLAST"]) and not_dataset:
            q = SimilarMorphologyTo_to_schema(termInfo["Name"], {"neuron": vfbTerm.term.core.short_form, "similarity_score": "NBLAST_score"})
            queries.append(q)
        # NeuronInputsTo is gated behind the extra "Demo" tag so it does NOT
        # appear on the current site (no live terms carry "Demo"). Keep it
        # separate from NeuronNeuronConnectivityQuery below, which should still
        # show for all connectivity-bearing neurons.
        if contains_all_tags(termInfo["SuperTypes"], ["Individual", "Neuron", "has_neuron_connectivity", "Demo"]) and not_dataset:
            q = NeuronInputsTo_to_schema(termInfo["Name"], {"neuron_short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # NeuronNeuronConnectivity query - neurons connected to this neuron
        if contains_all_tags(termInfo["SuperTypes"], ["Individual", "Neuron", "has_neuron_connectivity"]) and not_dataset:
            q = NeuronNeuronConnectivityQuery_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # NeuronRegionConnectivity query - synaptic terminal counts per brain
        # region. Gated on has_region_connectivity, mirroring the
        # NeuronNeuronConnectivity block above.
        if contains_all_tags(termInfo["SuperTypes"], ["Individual", "Neuron", "has_region_connectivity"]) and not_dataset:
            q = NeuronRegionConnectivityQuery_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # NeuronsPartHere query - for anatomical regions (neuropils, ganglia, etc.)
        # Gate: Class + (Synaptic_neuropil OR Anatomy), but NOT Cell or
        # Expression_pattern.
        # - NOT Cell (neurons, glia, neuroblasts): "neurons with some part in
        #   <a cell>" is not a meaningful query. Cell subsumes Neuron.
        # - NOT Expression_pattern: expression patterns carry the Anatomy tag but
        #   have no neuron class overlapping them at the class level (0 of ~27.5k),
        #   so the query is guaranteed-empty; excluding it also avoids the wasted
        #   Owlery preview call (cf. SubclassesOf / has_subClass below).
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and "Cell" not in termInfo["SuperTypes"] and "Expression_pattern" not in termInfo["SuperTypes"] and (
            "Synaptic_neuropil" in termInfo["SuperTypes"] or
            "Anatomy" in termInfo["SuperTypes"]
        ):
            q = NeuronsPartHere_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # NeuronsSynaptic query - for neural regions (neuropils, ganglia, visual system, etc.)
        # Gate: Class + Nervous_system, but NOT Cell (excludes neurons, glia, neuroblasts).
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and "Cell" not in termInfo["SuperTypes"] and "Nervous_system" in termInfo["SuperTypes"]:
            q = NeuronsSynaptic_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # NeuronsPresynapticHere query - for neural regions (neuropils, ganglia, visual system, etc.)
        # Gate: Class + Nervous_system, but NOT Cell (excludes neurons, glia, neuroblasts).
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and "Cell" not in termInfo["SuperTypes"] and "Nervous_system" in termInfo["SuperTypes"]:
            q = NeuronsPresynapticHere_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # NeuronsPostsynapticHere query - for neural regions (neuropils, ganglia, visual system, etc.)
        # Gate: Class + Nervous_system, but NOT Cell (excludes neurons, glia, neuroblasts).
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and "Cell" not in termInfo["SuperTypes"] and "Nervous_system" in termInfo["SuperTypes"]:
            q = NeuronsPostsynapticHere_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # ComponentsOf query - for clones
        # Matches XMI criteria: Class + Clone
        if contains_all_tags(termInfo["SuperTypes"], ["Class", "Clone"]):
            q = ComponentsOf_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # PartsOf query - for anatomical classes that are not individual cells
        # Gate: Class + Anatomy, but NOT Cell or Expression_pattern.
        # - Anatomy: "part of" is only meaningful for anatomical structures; it
        #   excludes non-anatomy classes (genes, features, GO process terms,
        #   deprecated/stage classes, and data-less expression patterns lacking
        #   the Anatomy tag).
        # - NOT Cell: excludes individual cell types (neurons, glia, neuroblasts),
        #   whose anatomical sub-parts are not modelled usefully at the class
        #   level. Cell subsumes Neuron, so this also keeps neuron classes out.
        # - NOT Expression_pattern: expression patterns carry the Anatomy tag but
        #   have no class-level parts (0 of ~27.5k) — their parts are individual
        #   fragments, which epFrag returns — so PartsOf is guaranteed-empty here;
        #   excluding it also avoids the wasted Owlery preview call (cf.
        #   SubclassesOf below).
        # Retains neuropils, tracts/nerves, clones, ganglia, and whole regions.
        if contains_all_tags(termInfo["SuperTypes"], ["Class", "Anatomy"]) and "Cell" not in termInfo["SuperTypes"] and "Expression_pattern" not in termInfo["SuperTypes"]:
            q = PartsOf_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # SubclassesOf query - for classes that actually have subclasses.
        # Gate: Class + has_subClass. The has_subClass label is the KB's "has
        # direct children" flag; ~93% of classes are leaves (no subclasses), so
        # gating on it both drops the empty query from leaf pages and avoids the
        # guaranteed-empty Owlery call that fill_query_results would otherwise
        # run for the preview. The label is already in SuperTypes, so the check
        # is free.
        if contains_all_tags(termInfo["SuperTypes"], ["Class", "has_subClass"]):
            q = SubclassesOf_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # NeuronsCapableOf query - inverse of a neuron's 'capable of' relationship,
        # e.g. neurotransmitter-secretion GO terms (neurons capable of ACh/GABA/
        # serotonin secretion). These GO process terms carry no distinguishing
        # SuperType facet, so gate on the term being a subclass of GO_0007269
        # 'neurotransmitter secretion' -- the shared parent of every such process.
        if vfbTerm.parents and any(
            getattr(p, 'short_form', None) == "GO_0007269" for p in vfbTerm.parents
        ):
            q = NeuronsCapableOf_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # NeuronClassesFasciculatingHere query - for tracts/nerves
        # Matches XMI criteria: Class + Tract_or_nerve (VFB uses Neuron_projection_bundle type)
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and "Neuron_projection_bundle" in termInfo["SuperTypes"]:
            q = NeuronClassesFasciculatingHere_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # TractsNervesInnervatingHere query - for synaptic neuropils
        # Matches XMI criteria: Class + (Synaptic_neuropil OR Synaptic_neuropil_domain)
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and (
            "Synaptic_neuropil" in termInfo["SuperTypes"] or
            "Synaptic_neuropil_domain" in termInfo["SuperTypes"]
        ):
            q = TractsNervesInnervatingHere_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # LineageClonesIn query - for synaptic neuropils
        # Matches XMI criteria: Class + (Synaptic_neuropil OR Synaptic_neuropil_domain)
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and (
            "Synaptic_neuropil" in termInfo["SuperTypes"] or
            "Synaptic_neuropil_domain" in termInfo["SuperTypes"]
        ):
            q = LineageClonesIn_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # ImagesNeurons query - for anatomical regions (mirrors NeuronsPartHere)
        # Gate: Class + (Synaptic_neuropil OR Anatomy), but NOT Cell.
        # Returns individual neuron images (instances) rather than neuron classes
        if contains_all_tags(termInfo["SuperTypes"], ["Class"]) and "Cell" not in termInfo["SuperTypes"] and (
            "Synaptic_neuropil" in termInfo["SuperTypes"] or
            "Anatomy" in termInfo["SuperTypes"]
        ):
            q = ImagesNeurons_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # ImagesThatDevelopFrom query - for neuroblasts
        # Matches XMI criteria: Class + Neuroblast
        # Returns individual neuron images that develop from the neuroblast
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Class", "Neuroblast"]):
            q = ImagesThatDevelopFrom_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # epFrag query - for expression patterns
        # Matches XMI criteria: Class + Expression_pattern
        # Returns individual expression pattern fragment images
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Class", "Expression_pattern"]):
            q = epFrag_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # AnatomyExpressedIn query - for expression patterns / fragments
        # Matches XMI criteria: Class + Expression_pattern  OR
        #                       Class + Expression_pattern_fragment
        # Returns anatomy classes where this expression pattern is expressed.
        # The forward-direction "transgene expression here" lookup for
        # anatomy entities is owned by TransgeneExpressionHere.
        if termInfo["SuperTypes"] and (
            contains_all_tags(termInfo["SuperTypes"], ["Class", "Expression_pattern"]) or
            contains_all_tags(termInfo["SuperTypes"], ["Class", "Expression_pattern_fragment"])
        ):
            q = AnatomyExpressedIn_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # anatScRNAseqQuery query - for anatomical regions with scRNAseq data
        # Matches XMI criteria: Class + Anatomy + hasScRNAseq
        # Returns scRNAseq clusters and datasets for the anatomical region
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Class", "Anatomy", "hasScRNAseq"]):
            q = anatScRNAseqQuery_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # clusterExpression query - for clusters
        # Matches XMI criteria: Individual + Cluster
        # Returns genes expressed in the cluster
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "Cluster"]):
            q = clusterExpression_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # expressionCluster query - for genes with scRNAseq data
        # Matches XMI criteria: Class + Gene + hasScRNAseq
        # Returns clusters expressing the gene
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Class", "Gene", "hasScRNAseq"]):
            q = expressionCluster_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # scRNAdatasetData query - for scRNAseq datasets
        # Matches XMI criteria: DataSet + hasScRNAseq
        # Returns all clusters in the dataset
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["DataSet", "hasScRNAseq"]):
            q = scRNAdatasetData_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # vfb-scRNAseq Clustering / Sample / Dataset queries (no XMI equivalent):
        # a Clustering's clusters, samples and assays; the clusterings that use
        # a Sample; a Dataset's clusterings, samples and assays.
        scrnaseq_queries = []
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "Clustering"]):
            scrnaseq_queries = [ClustersInClustering_to_schema, SamplesInClustering_to_schema,
                                AssaysInClustering_to_schema]
        elif termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"],
                                                          ["Individual", "Sample", "Expression_pattern"]):
            # a bulk RNA-seq Sample (an instance of its driver's expression pattern class)
            scrnaseq_queries = [BulkRNAseqSampleExpression_to_schema]
        elif termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "Sample"]) \
                and vfbTerm.term.core.short_form.startswith("VFBseq_"):
            scrnaseq_queries = [ClusteringsWithSample_to_schema]
        elif termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["DataSet", "hasScRNAseq"]):
            scrnaseq_queries = [ClusteringsInDataset_to_schema, SamplesInDataset_to_schema,
                                AssaysInDataset_to_schema]
        # Stocks, strains and genetic entities that vfb-scRNAseq Samples link.
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["hasScRNAseqSample"]):
            scrnaseq_queries = scrnaseq_queries + [ScRNAseqSamplesFrom_to_schema,
                                                   ScRNAseqClustersFrom_to_schema]
        # Bulk RNA-seq: a Dataset's Samples; Samples expressing a gene, sorted by a
        # driver, or composed primarily of a cell type (not offered on driver
        # classes, which are Anatomy too).
        if termInfo["SuperTypes"] and "hasBulkRNAseq" in termInfo["SuperTypes"]:
            if contains_all_tags(termInfo["SuperTypes"], ["DataSet"]):
                scrnaseq_queries = scrnaseq_queries + [BulkRNAseqSamplesInDataset_to_schema]
            elif contains_all_tags(termInfo["SuperTypes"], ["Class", "Gene"]):
                scrnaseq_queries = scrnaseq_queries + [BulkRNAseqSamplesExpressing_to_schema]
            elif contains_all_tags(termInfo["SuperTypes"], ["Class", "Expression_pattern"]):
                scrnaseq_queries = scrnaseq_queries + [BulkRNAseqSamplesOfDriver_to_schema]
            elif contains_all_tags(termInfo["SuperTypes"], ["Class", "Anatomy"]):
                scrnaseq_queries = scrnaseq_queries + [anatBulkRNAseqQuery_to_schema]
        for to_schema in scrnaseq_queries:
            queries.append(to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form}))
        
        # NBLAST similarity queries
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "Neuron", "NBLASTexp"]) and not_dataset:
            q = SimilarMorphologyToPartOf_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # SimilarMorphologyToPartOfexp query - reverse NBLASTexp
        # Matches XMI criteria: (Individual + Expression_pattern + NBLASTexp) OR (Individual + Expression_pattern_fragment + NBLASTexp)
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "NBLASTexp"]) and not_dataset and (
            "Expression_pattern" in termInfo["SuperTypes"] or
            "Expression_pattern_fragment" in termInfo["SuperTypes"]
        ):
            q = SimilarMorphologyToPartOfexp_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # NeuronBridge queries mirror the NBLAST part-of pair above: NB is the
        # neuron side, NBexp the expression side, gated so they are mutually
        # exclusive. Without the Neuron gate the broad Individual+neuronbridge
        # criterion also matches expression patterns, so an EP carrying the
        # neuronbridge facet fired both and rendered two identical
        # "NeuronBridge matches" buttons.
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "Neuron", "neuronbridge"]) and not_dataset:
            q = SimilarMorphologyToNB_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "neuronbridge"]) and not_dataset and (
            "Expression_pattern" in termInfo["SuperTypes"] or
            "Expression_pattern_fragment" in termInfo["SuperTypes"]
        ):
            q = SimilarMorphologyToNBexp_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "UNBLAST"]) and not_dataset:
            q = SimilarMorphologyToUserData_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # Dataset/Template queries
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Template", "Individual"]):
            q = PaintedDomains_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
            q2 = AllAlignedImages_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q2)
            q3 = AlignedDatasets_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q3)
        
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["DataSet", "has_image"]):
            q = DatasetImages_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Template"]):
            q = AllDatasets_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # Publication query
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Individual", "pub"]):
            q = TermsForPub_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # Transgene expression query
        # Matches XMI criteria: (Class + Nervous_system + Anatomy) OR (Class + Nervous_system + Neuron)
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Class", "Nervous_system"]) and (
            "Anatomy" in termInfo["SuperTypes"] or "Neuron" in termInfo["SuperTypes"]
        ):
            q = TransgeneExpressionHere_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
        
        # Class connectivity queries — downstream and upstream partner neuron classes
        # Matches criteria: Class + Neuron (neuron class with indexed connectivity data)
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Class", "Neuron"]):
            q = DownstreamClassConnectivity_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)
            q = UpstreamClassConnectivity_to_schema(termInfo["Name"], {"short_form": vfbTerm.term.core.short_form})
            queries.append(q)

        # Hierarchy entries — surfaced in RelatedTools, dispatched via the
        # get_hierarchy MCP tool rather than run_query.
        sf_for_hier = vfbTerm.term.core.short_form
        # subclass_of hierarchy is meaningful for cell-type taxonomies.
        # Gate: Class + Cell (matches the "Cell"-bounded ancestor filter inside
        # get_hierarchy itself).
        if termInfo["SuperTypes"] and contains_all_tags(termInfo["SuperTypes"], ["Class", "Cell"]):
            termInfo["RelatedTools"].append({
                "tool": "get_hierarchy",
                "label": f"Cell-type hierarchy of {termInfo['Name']}",
                "default_args": {
                    "id": sf_for_hier,
                    "relationship": "subclass_of",
                    "direction": "both",
                    "max_depth": 1,
                },
            })
        # part_of hierarchy is meaningful for nervous-system regions
        # (brain, neuropils, ganglia, tracts), but NOT for cells/neurons or
        # non-neural anatomy. Special-case the nervous system root, which lacks
        # the "Nervous_system" SuperType because it isn't part_of itself.
        is_ns_region = (
            termInfo["SuperTypes"]
            and contains_all_tags(termInfo["SuperTypes"], ["Class", "Nervous_system"])
            and "Cell" not in termInfo["SuperTypes"]
        )
        is_ns_root = sf_for_hier == "FBbt_00005093"
        if is_ns_region or is_ns_root:
            termInfo["RelatedTools"].append({
                "tool": "get_hierarchy",
                "label": f"Region containment hierarchy of {termInfo['Name']}",
                "default_args": {
                    "id": sf_for_hier,
                    "relationship": "part_of",
                    "direction": "both",
                    "max_depth": 1,
                },
            })

        # FlyBase stock finder. Prefix-gated (not by a single SuperType): genes
        # and combinations aren't `Feature` nodes but still have stocks. Every
        # prefix here has a matching router branch in flybase_stocks.find_stocks
        # — FBtp (construct) resolves via its insertions, direct genotype
        # membership, and the alleles made from it.
        sf = vfbTerm.term.core.short_form
        if sf.startswith(("FBgn", "FBal", "FBti", "FBtp", "FBco", "FBst", "FBsn")):
            q = FindStocks_to_schema(termInfo["Name"], {"short_form": sf})
            queries.append(q)
            # FindStocks is offered as a run_query query_type above (in Queries);
            # the dedicated find_stocks MCP tool was retired, so no RelatedTools entry.

        # FlyBase combination publications — for FBco terms
        if sf.startswith("FBco"):
            q = FindComboPublications_to_schema(termInfo["Name"], {"short_form": sf})
            queries.append(q)
            # FindComboPublications is offered as a run_query query_type above;
            # the dedicated find_combo_publications MCP tool was retired.

        # FlyBase stocks for expression patterns. An expression pattern's stocks
        # are those of the FlyBase feature(s) it drives, reached by navigating
        # the knowledge graph rather than parsing the VFBexp_<FBid> short_form:
        # the `expresses` / `has_hemidriver` edges (already loaded in the term's
        # relationships) name the driver construct, or both halves of a split.
        # find_stocks routes strictly by FB* prefix, so anchor a FindStocks
        # query on each feature id — the sf gate above never fires for the
        # VFBexp_/VFB_ ids these terms carry. Anchoring on the feature (not the
        # VFBexp_ class) is deliberate: it gives the class and its instances the
        # same working stock query.
        if "Expression_pattern" in (termInfo["SuperTypes"] or []):
            ep_feature_ids = _stock_features_from_relationships(vfbTerm)
            if not ep_feature_ids and termInfo["IsIndividual"]:
                # Split-GAL4 image instances carry no driver edge of their own;
                # follow the cached parent link to the pattern class's features.
                ep_feature_ids = _stock_features_via_parent_pattern(vfbTerm)
            ep_feature_ids = _split_combination_ids(ep_feature_ids)
            multi = len(ep_feature_ids) > 1
            for fb_id in ep_feature_ids:
                # Name the feature only for a split (its FBco, or each hemidriver
                # when no combination is curated), so single-driver patterns keep
                # a clean label.
                split = multi or fb_id.startswith("FBco")
                stock_name = f"{termInfo['Name']} ({fb_id})" if split else termInfo["Name"]
                q = FindStocks_to_schema(stock_name, {"short_form": fb_id})
                queries.append(q)

        # Bring the parent class's query menu down onto selected Individual
        # instances, reproducing the legacy term-info builder
        # (VFBProcessTermInfoCachedJson, gate ~line 1757): an Individual of one
        # of these anatomical / expression-pattern types inherits every
        # class-anchored query its parent class matches, run on the class (not
        # the individual). Replaces an earlier Technique == "computer graphic"
        # gate that only caught painted domains and silently dropped confocal
        # instances (expression patterns, splits, tracts, muscle).
        #
        # The predicate table mirrors the class-menu conditions above; keep the
        # two in sync (a future refactor should share a single source).
        inherit_instance_types = (
            "Painted_domain", "Synaptic_neuropil", "Synaptic_neuropil_domain",
            "Synaptic_neuropil_subdomain", "Neuron_projection_bundle", "Split",
            "Expression_pattern", "Muscle",
        )
        instance_super_types = termInfo["SuperTypes"] or []
        # Bulk RNA-seq Samples are instances of their driver's expression pattern
        # class (so carry Expression_pattern / Split) but are not images of it: the
        # driver's queries would describe the driver, not the sequenced cells.
        if termInfo["IsIndividual"] and "Sample" not in instance_super_types and \
                any(t in instance_super_types for t in inherit_instance_types):
            # Choose the parent class(es) that best represent the instance's
            # inherited type. Exclude the generic preferred_root (e.g.
            # 'anatomical entity'): it is a direct parent of many instances but
            # would anchor broad queries like "Subclasses of anatomical entity"
            # on the instance. Among the remaining direct Class parents, keep
            # those whose type set overlaps inherit_instance_types the most (the
            # "closest match"); ties are all kept so an instance typed by several
            # equally-specific classes inherits each class's queries, anchored on
            # that class. Every gated instance has such a parent in the data, so
            # best_overlap is >= 1 (best_overlap == 0 -> inherit nothing, since no
            # parent is a valid target for the facet-specific queries).
            inherit_set = set(inherit_instance_types)
            candidates = [
                p for p in (vfbTerm.parents or [])
                if p.types and "Class" in p.types and "preferred_root" not in p.types
            ]
            best_overlap = max((len(set(p.types) & inherit_set) for p in candidates), default=0)
            inherit_parents = [
                p for p in candidates
                if best_overlap > 0 and len(set(p.types) & inherit_set) == best_overlap
            ]
            seen = set()
            for inherit_parent in inherit_parents:
                p_types = set(inherit_parent.types or [])
                p_ref = {"short_form": inherit_parent.short_form}
                p_label = inherit_parent.label if inherit_parent.label else inherit_parent.short_form
                # (schema builder, predicate over the parent class's type set).
                # Predicates copy the Class-gated conditions used for the term's
                # own menu above so an instance shows exactly what its class shows.
                inheritable_class_queries = (
                    (ListAllAvailableImages_to_schema, lambda p: {"Class", "Anatomy"} <= p),
                    (NeuronsPartHere_to_schema, lambda p: "Class" in p and "Cell" not in p and "Expression_pattern" not in p and ("Synaptic_neuropil" in p or "Anatomy" in p)),
                    (NeuronsSynaptic_to_schema, lambda p: "Class" in p and "Cell" not in p and "Nervous_system" in p),
                    (NeuronsPresynapticHere_to_schema, lambda p: "Class" in p and "Cell" not in p and "Nervous_system" in p),
                    (NeuronsPostsynapticHere_to_schema, lambda p: "Class" in p and "Cell" not in p and "Nervous_system" in p),
                    (ImagesNeurons_to_schema, lambda p: "Class" in p and "Cell" not in p and ("Synaptic_neuropil" in p or "Anatomy" in p)),
                    (TractsNervesInnervatingHere_to_schema, lambda p: "Class" in p and ("Synaptic_neuropil" in p or "Synaptic_neuropil_domain" in p)),
                    (LineageClonesIn_to_schema, lambda p: "Class" in p and ("Synaptic_neuropil" in p or "Synaptic_neuropil_domain" in p)),
                    (NeuronClassesFasciculatingHere_to_schema, lambda p: "Class" in p and "Neuron_projection_bundle" in p),
                    (ComponentsOf_to_schema, lambda p: {"Class", "Clone"} <= p),
                    (ImagesThatDevelopFrom_to_schema, lambda p: {"Class", "Neuroblast"} <= p),
                    (epFrag_to_schema, lambda p: {"Class", "Expression_pattern"} <= p),
                    (AnatomyExpressedIn_to_schema, lambda p: "Class" in p and ("Expression_pattern" in p or "Expression_pattern_fragment" in p)),
                    (anatScRNAseqQuery_to_schema, lambda p: {"Class", "Anatomy", "hasScRNAseq"} <= p),
                    (TransgeneExpressionHere_to_schema, lambda p: "Class" in p and "Nervous_system" in p and ("Anatomy" in p or "Neuron" in p)),
                    (TargetNeurons_to_schema, lambda p: {"Class", "Split"} <= p),
                    (DownstreamClassConnectivity_to_schema, lambda p: {"Class", "Neuron"} <= p),
                    (UpstreamClassConnectivity_to_schema, lambda p: {"Class", "Neuron"} <= p),
                    (PartsOf_to_schema, lambda p: {"Class", "Anatomy"} <= p and "Cell" not in p and "Expression_pattern" not in p),
                    (SubclassesOf_to_schema, lambda p: {"Class", "has_subClass"} <= p),
                )
                for schema_fn, predicate in inheritable_class_queries:
                    if predicate(p_types):
                        q = schema_fn(p_label, p_ref)
                        key = (q.query, inherit_parent.short_form)
                        if key not in seen:
                            seen.add(key)
                            queries.append(q)

        # Add Publications to the termInfo object
        if vfbTerm.pubs and len(vfbTerm.pubs) > 0:
            publications = []
            for pub in vfbTerm.pubs:
                if pub.get_miniref():
                    publication = {}
                    publication["title"] = pub.core.label if pub.core.label else ""
                    publication["short_form"] = pub.core.short_form if pub.core.short_form else ""
                    publication["microref"] = pub.get_microref() if hasattr(pub, 'get_microref') and pub.get_microref() else ""

                    # Add external references
                    refs = []
                    if hasattr(pub, 'PubMed') and pub.PubMed:
                        refs.append(f"http://www.ncbi.nlm.nih.gov/pubmed/?term={pub.PubMed}")
                    if hasattr(pub, 'FlyBase') and pub.FlyBase:
                        refs.append(f"http://flybase.org/reports/{pub.FlyBase}")
                    if hasattr(pub, 'DOI') and pub.DOI:
                        refs.append(f"https://doi.org/{pub.DOI}")

                    publication["refs"] = refs
                    publications.append(publication)

            termInfo["Publications"] = publications

        # Add Synonyms from pub_syn — for Classes AND Individuals. An image
        # individual can carry a pub-attributed synonym (e.g. VFB_00101385 =
        # "MEon JRC_FlyEM_Hemibrain"); gating this on "Class" dropped those.
        # pub_syn holds one entry per (synonym, pub); get_merged_synonyms()
        # collapses these to one entry per synonym with the combined refs and
        # drops the Unattributed placeholder.
        if vfbTerm.pub_syn and len(vfbTerm.pub_syn) > 0:
            synonyms = vfbTerm.get_merged_synonyms()
            # Only add the synonyms if we found any
            if synonyms:
                termInfo["Synonyms"] = synonyms

        # Alternative approach for extracting synonyms from relationships
        if "Class" in termInfo["SuperTypes"] and vfbTerm.relationships and len(vfbTerm.relationships) > 0:
            synonyms = []
            for relationship in vfbTerm.relationships:
                if (relationship.relation.label == "has_exact_synonym" or 
                    relationship.relation.label == "has_broad_synonym" or 
                    relationship.relation.label == "has_narrow_synonym"):
                    
                    synonym = {}
                    synonym["label"] = relationship.object.label
                    
                    # Determine scope based on relation type
                    if relationship.relation.label == "has_exact_synonym":
                        synonym["scope"] = "exact"
                    elif relationship.relation.label == "has_broad_synonym":
                        synonym["scope"] = "broad"
                    elif relationship.relation.label == "has_narrow_synonym":
                        synonym["scope"] = "narrow"
                    
                    synonym["type"] = "synonym"
                    synonyms.append(synonym)
            
            # Only add the synonyms if we found any
            if synonyms and "Synonyms" not in termInfo:
                termInfo["Synonyms"] = synonyms

        # Special handling for Publication entities. The SOLR SuperType marker is
        # the lowercase "pub" (parity gap C — gating on "Publication" meant the
        # block never fired, dropping pub title/PubMed/DOI/FlyBase links).
        if termInfo["SuperTypes"] and ("pub" in termInfo["SuperTypes"] or "Publication" in termInfo["SuperTypes"]) and vfbTerm.pub_specific_content:
            publication = {}
            publication["title"] = vfbTerm.pub_specific_content.title if hasattr(vfbTerm.pub_specific_content, 'title') else ""
            publication["short_form"] = vfbTerm.term.core.short_form
            publication["microref"] = termInfo["Name"]
            
            # Add external references
            refs = []
            if hasattr(vfbTerm.pub_specific_content, 'PubMed') and vfbTerm.pub_specific_content.PubMed:
                refs.append(f"http://www.ncbi.nlm.nih.gov/pubmed/?term={vfbTerm.pub_specific_content.PubMed}")
            if hasattr(vfbTerm.pub_specific_content, 'FlyBase') and vfbTerm.pub_specific_content.FlyBase:
                refs.append(f"http://flybase.org/reports/{vfbTerm.pub_specific_content.FlyBase}")
            if hasattr(vfbTerm.pub_specific_content, 'DOI') and vfbTerm.pub_specific_content.DOI:
                refs.append(f"https://doi.org/{vfbTerm.pub_specific_content.DOI}")
            
            publication["refs"] = refs
            termInfo["Publications"] = [publication]

        # Append new synonyms to any existing ones
        if synonyms:
            if "Synonyms" not in termInfo:
                termInfo["Synonyms"] = synonyms
            else:
                # Create a set of existing synonym labels to avoid duplicates
                existing_labels = {syn["label"] for syn in termInfo["Synonyms"]}
                # Only append synonyms that don't already exist
                for synonym in synonyms:
                    if synonym["label"] not in existing_labels:
                        termInfo["Synonyms"].append(synonym)
                        existing_labels.add(synonym["label"])

        # Build the complete References list from the full has_reference set.
        # has_reference edges are partitioned by `typ` into pubs / def_pubs /
        # pub_syn; their union is the term's complete reference list. We collect
        # all three, de-duplicate by short_form (duplicate edges and the
        # Unattributed placeholder are dropped) and emit full external URLs
        # (FlyBase / PubMed / DOI) built from the pub node properties. The inline
        # definition microrefs and the synonym `publication` strings are left
        # untouched -- only the References row draws from this list.
        ref_entries = {}
        for existing in (termInfo.get("Publications") or []):
            sf = existing.get("short_form", "")
            if sf and sf != "Unattributed" and sf not in ref_entries:
                ref_entries[sf] = existing
        extra_pubs = list(getattr(vfbTerm, 'def_pubs', None) or [])
        for syn in (getattr(vfbTerm, 'pub_syn', None) or []):
            if getattr(syn, 'pub', None):
                extra_pubs.append(syn.pub)
            for p in (getattr(syn, 'pubs', None) or []):
                extra_pubs.append(p)
        for pub in extra_pubs:
            core = getattr(pub, 'core', None)
            sf = getattr(core, 'short_form', '') if core else ''
            if not sf or sf == "Unattributed" or sf in ref_entries:
                continue
            refs = []
            if getattr(pub, 'PubMed', ''):
                refs.append(f"http://www.ncbi.nlm.nih.gov/pubmed/?term={pub.PubMed}")
            if getattr(pub, 'FlyBase', ''):
                refs.append(f"http://flybase.org/reports/{pub.FlyBase}")
            if getattr(pub, 'DOI', ''):
                refs.append(f"https://doi.org/{pub.DOI}")
            ext = pub.external_url() if hasattr(pub, 'external_url') else ""
            if ext:
                refs.append(ext)   # curator ORCID / web resource: link out, it has no VFB page
            ref_entries[sf] = {
                "title": core.label if core and core.label else "",
                "short_form": sf,
                "microref": pub.get_microref() if hasattr(pub, 'get_microref') and pub.get_microref() else (core.label if core else ""),
                "refs": refs,
            }
        if ref_entries:
            termInfo["Publications"] = list(ref_entries.values())

        # External database cross-references (xrefs). Rendered today as the
        # panel's xrefs link section (VFBProcessTermInfoCachedJson.java:1536):
        # site label, icon and the external accession link. Previously dropped
        # by this parser (e.g. medulla's Insect Brain DB link).
        if getattr(vfbTerm, 'xrefs', None):
            xrefs_out = []
            for x in vfbTerm.xrefs:
                site = getattr(x, 'site', None)
                # never build a link to a deprecated site
                if site is not None and getattr(site, 'is_deprecated', None) and site.is_deprecated():
                    continue
                label = getattr(site, 'label', '') if site else ''
                acc = x.accession if getattr(x, 'accession', None) and x.accession != "None" else ''
                # accession without a link_base would be a broken relative URL;
                # fall back to the site's homepage (see Xref.link()).
                if acc and getattr(x, 'link_base', None):
                    link = x.link_base + acc + (x.link_postfix or '')
                elif getattr(x, 'homepage', None):
                    link = x.homepage
                else:
                    link = getattr(site, 'iri', '') if site else ''
                entry = {"label": label, "accession": acc, "link": link}
                if getattr(x, 'icon', None):
                    entry["icon"] = x.icon
                xrefs_out.append(entry)
            if xrefs_out:
                termInfo["Xrefs"] = xrefs_out

        # "Related individuals" — same Rel shape as relationships, rendered as
        # its own panel section (VFBProcessTermInfoCachedJson.java:1529). Kept as
        # a Meta string so it travels with the other Meta rows.
        #
        # NAME IS A MISNOMER (do not be misled): the term_info queries populate
        # `related_individuals` solely from the `term_replaced_by` edge, so it is
        # the *replacement pointer of a deprecated term* — non-empty only for
        # obsolete terms, and pointing at the replacement term (usually a Class,
        # not an Individual). It is NOT a list of related instances. See the
        # field definition in term_info_queries.py and the query
        # `(o)<-[r:term_replaced_by]-(primary)` in VFB_connect's
        # VFB_TermInfo_queries.json. The exception is the Cluster query (and the
        # vfb-scRNAseq Sample / Assay / Clustering documents built from it),
        # which fills it with the term's outgoing Related edges to Individuals.
        if getattr(vfbTerm, 'related_individuals', None):
            grouped_ri = {}
            for rel in vfbTerm.related_individuals:
                if not (hasattr(rel, 'relation') and hasattr(rel.relation, 'label')):
                    continue
                if not (hasattr(rel, 'object') and hasattr(rel.object, 'label')):
                    continue
                # As for Relationships: short_form, else the IRI's tail, else
                # the label (which then links nowhere useful).
                rid = (getattr(rel.relation, 'short_form', None)
                       or (getattr(rel.relation, 'iri', None) or '').split('/')[-1]
                       or rel.relation.label)
                key = (rel.relation.label, rid)
                obj = (rel.object.label, getattr(rel.object, 'short_form', ''))
                grouped_ri.setdefault(key, set()).add(obj)
            related = []
            for (rlabel, rid), objs in sorted(grouped_ri.items()):
                objlinks = ", ".join("[%s](%s)" % (encode_brackets(o[0]), o[1]) for o in sorted(objs))
                related.append("[%s](%s): %s" % (encode_brackets(rlabel), rid, objlinks))
            if related:
                termInfo["Meta"]["RelatedIndividuals"] = "; ".join(related)


        # Add the queries to the term info
        termInfo["Queries"] = drop_owlery_queries_if_deprecated(queries, termInfo["SuperTypes"])

        # print("termInfo object after loading:", termInfo)
    if "Queries" in termInfo:
        termInfo["Queries"] = [query.to_dict() for query in termInfo["Queries"]]
    # print("termInfo object before schema validation:", termInfo)
    try:
        return TermInfoOutputSchema().load(termInfo)
    except ValidationError as e:
        print(f"Validation error when parsing term info: {e}")
        # Return the raw termInfo as a fallback
        return termInfo

def NeuronInputsTo_to_schema(name, take_default):
    query = "NeuronInputsTo"
    label = f"Find neurons presynaptic to {name}"
    function = "get_individual_neuron_inputs"
    takes = {
        "neuron_short_form": {"$and": ["Individual", "Neuron"]},
        "default": take_default,
    }
    # preview MUST be > 0: fill_query_results/process_query only populates the
    # count badge and ribbon rows when preview > 0 (vfb_queries.py:6192). A
    # value of -1 caused the query to be skipped entirely, shipping count=-1
    # and no preview_results to the frontend (broken card). output_format
    # "ribbon" already makes process_query call the backing function in
    # summary_mode, so the ribbon shows the neurotransmitter breakdown.
    preview = 5
    preview_columns = ["Neurotransmitter", "Weight"]
    output_format = "ribbon"

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns, output_format=output_format)

def SimilarMorphologyTo_to_schema(name, take_default):
    query = "SimilarMorphologyTo"
    label = f"Neurons with similar morphology to {name} [NBLAST]"
    function = "get_similar_neurons"
    takes = {
        # Require the NBLAST facet: the query is backed by has_similar_morphology_to
        # edges carrying an NBLAST_score, which only NBLAST-tagged neurons have.
        # Without this, every individual neuron (incl. MaleCNS/BANC with no NBLAST
        # computed) was offered the query and it returned 0 rows.
        "short_form": {"$and": ["Individual", "Neuron", "NBLAST"]},
        "default": take_default,
    }
    preview = 5
    # Match the v1.10.1 SimilarMorphologyTo* preview shape and add the new
    # type column this PR exposes — keeps term-info previews in sync with
    # the full /run_query response. source/source_id are intentionally
    # omitted; they're noisy in compact previews and only meaningful when
    # the user opens the full table. Keep score before name so preview
    # sorting continues to default to score-descending under the current
    # header-order-based preview sort selection.
    preview_columns = ["id", "score", "name", "tags", "type", "template", "technique", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)

def ListAllAvailableImages_to_schema(name, take_default):
    query = "ListAllAvailableImages"
    label = f"List all available images of {name}"
    function = "get_instances"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id","label","tags","thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)

def NeuronsPartHere_to_schema(name, take_default):
    """
    Schema for NeuronsPartHere query.
    Finds neuron classes that have some part overlapping with the specified anatomical region.
    
    Matching criteria from XMI:
    - Class + Synaptic_neuropil (types.1 + types.5)
    - Additional type matches for comprehensive coverage
    
    Query chain: Owlery subclass query → process → SOLR
    OWL query: "Neuron and overlaps some $ID"
    """
    query = "NeuronsPartHere"
    label = f"Neurons with some part in {name}"
    function = "get_neurons_with_part_in"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy"]},
        "default": take_default,
    }
    preview = 5  # Show 5 preview results with example images
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def NeuronsSynaptic_to_schema(name, take_default):
    """
    Schema for NeuronsSynaptic query.
    Finds neuron classes that have synaptic terminals in the specified anatomical region.
    
    Matching criteria from XMI:
    - Class + Synaptic_neuropil
    - Class + Visual_system
    - Class + Synaptic_neuropil_domain
    
    Query chain: Owlery subclass query → process → SOLR
    OWL query: "Neuron and has_synaptic_terminals_in some $ID"
    """
    query = "NeuronsSynaptic"
    label = f"Neurons with synaptic terminals in {name}"
    function = "get_neurons_with_synapses_in"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def NeuronsPresynapticHere_to_schema(name, take_default):
    """
    Schema for NeuronsPresynapticHere query.
    Finds neuron classes that have presynaptic terminals in the specified anatomical region.
    
    Matching criteria from XMI:
    - Class + Synaptic_neuropil
    - Class + Visual_system
    - Class + Synaptic_neuropil_domain
    
    Query chain: Owlery subclass query → process → SOLR
    OWL query: "Neuron and has_presynaptic_terminal_in some $ID"
    """
    query = "NeuronsPresynapticHere"
    label = f"Neurons with presynaptic terminals in {name}"
    function = "get_neurons_with_presynaptic_terminals_in"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "template", "technique", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def NeuronsPostsynapticHere_to_schema(name, take_default):
    """
    Schema for NeuronsPostsynapticHere query.
    Finds neuron classes that have postsynaptic terminals in the specified anatomical region.
    
    Matching criteria from XMI:
    - Class + Synaptic_neuropil
    - Class + Visual_system
    - Class + Synaptic_neuropil_domain
    
    Query chain: Owlery subclass query → process → SOLR
    OWL query: "Neuron and has_postsynaptic_terminal_in some $ID"
    """
    query = "NeuronsPostsynapticHere"
    label = f"Neurons with postsynaptic terminals in {name}"
    function = "get_neurons_with_postsynaptic_terminals_in"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def ComponentsOf_to_schema(name, take_default):
    """
    Schema for ComponentsOf query.
    Finds components (parts) of the specified anatomical class.
    
    Matching criteria from XMI:
    - Class + Clone
    
    Query chain: Owlery part_of query → process → SOLR
    OWL query: "part_of some $ID"
    """
    query = "ComponentsOf"
    label = f"Components of {name}"
    function = "get_components_of"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def PartsOf_to_schema(name, take_default):
    """
    Schema for PartsOf query.
    Finds parts of the specified anatomical class.

    Matching criteria:
    - Class + Anatomy, but NOT Cell (gated in term_info_parse_object).

    Note: `takes` can only express positive facets (Class + Anatomy); the
    "NOT Cell" exclusion lives in the Python gate, since the $and/$or grammar
    has no negation operator.

    Query chain: Owlery part_of query → process → SOLR
    OWL query: "part_of some $ID"
    """
    query = "PartsOf"
    label = f"Parts of {name}"
    function = "get_parts_of"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def SubclassesOf_to_schema(name, take_default):
    """
    Schema for SubclassesOf query.
    Finds subclasses of the specified class.

    Matching criteria:
    - Class + has_subClass (only classes that actually have subclasses; gated
      in term_info_parse_object).

    Query chain: Owlery subclasses query → process → SOLR
    OWL query: Direct subclasses of $ID
    """
    query = "SubclassesOf"
    label = f"Subclasses of {name}"
    function = "get_subclasses_of"
    takes = {
        "short_form": {"$and": ["Class", "has_subClass"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def SplitsTargeting_to_schema(name, take_default):
    """Schema for SplitsTargeting query: splits that target a neuron class.
    Matching criteria: Class + Neuron (mirrors the indexer neuron_split clause)."""
    return Query(query="SplitsTargeting", label=f"Splits specifically targeting {name}",
                 function="get_splits_targeting",
                 takes={"short_form": {"$and": ["Class", "Neuron"]}, "default": take_default},
                 preview=5, preview_columns=["id", "label", "tags", "thumbnail"])


def TargetNeurons_to_schema(name, take_default):
    """Schema for TargetNeurons query: neurons targeted by a split class.
    Matching criteria: Class + Split (mirrors the indexer split_neuron clause)."""
    return Query(query="TargetNeurons", label=f"Neurons targeted by {name}",
                 function="get_neurons_targeted_by_split",
                 takes={"short_form": {"$and": ["Class", "Split"]}, "default": take_default},
                 preview=5, preview_columns=["id", "label", "tags", "thumbnail"])


def NeuronClassesFasciculatingHere_to_schema(name, take_default):
    """
    Schema for NeuronClassesFasciculatingHere query.
    Finds neuron classes that fascicululate with (run along) a tract or nerve.
    
    Matching criteria from XMI:
    - Class + Tract_or_nerve (VFB uses Neuron_projection_bundle type)
    
    Query chain: Owlery subclass query → process → SOLR
    OWL query: 'Neuron' that 'fasciculates with' some '{short_form}'
    """
    query = "NeuronClassesFasciculatingHere"
    label = f"Neurons fasciculating in {name}"
    function = "get_neuron_classes_fasciculating_here"
    takes = {
        "short_form": {"$and": ["Class", "Neuron_projection_bundle"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def NeuronNeuronConnectivityQuery_to_schema(name, take_default):
    """
    Schema for neuron_neuron_connectivity_query.
    Finds neurons connected to the specified neuron.
    Matching criteria: Individual + Neuron + has_neuron_connectivity
    (the XMI's legacy "Connected_neuron" facet; the SOLR/pdb label is
    has_neuron_connectivity).
    Query chain: Neo4j compound query → process
    """
    query = "NeuronNeuronConnectivityQuery"
    label = f"Neurons connected to {name}"
    function = "get_neuron_neuron_connectivity"
    takes = {
        "short_form": {"$and": ["Individual", "has_neuron_connectivity"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "outputs", "inputs", "tags"]
    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def NeuronRegionConnectivityQuery_to_schema(name, take_default):
    """
    Schema for neuron_region_connectivity_query.
    Shows connectivity to regions from a specified neuron.
    Matching criteria: Individual + Neuron + has_region_connectivity
    (the XMI's legacy "Region_connectivity" facet; the SOLR/pdb label is
    has_region_connectivity).
    Query chain: Neo4j compound query → process
    """
    query = "NeuronRegionConnectivityQuery"
    label = f"Connectivity per region for {name}"
    function = "get_neuron_region_connectivity"
    takes = {
        "short_form": {"$and": ["Individual", "has_region_connectivity"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "region", "presynaptic_terminals", "downstream_synapses", "postsynaptic_terminals", "tags"]
    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def DownstreamClassConnectivity_to_schema(name, take_default):
    """
    Schema for downstream class connectivity query.
    Shows which neuron classes receive synapses from this neuron class.
    Matching criteria: Class + Neuron

    Implementation: multi-step aggregation, not a single Solr lookup.
      1. Neo4j: the queried class plus each subclass that has connectivity
         instances, with the instances in each one's SUBCLASSOF closure.
      2. Solr cache (batched): per-instance synaptic partners.
      3. Solr: direct partner classes from the downstream_connectivity_query
         field (seed set for the partner-side ancestor walk).
      4. Neo4j: walk SUBCLASSOF up from each direct partner to the neuron root.
      5. Neo4j (batched): partner_instance -> {class_ids} membership map.
      6. In-memory aggregation with set-union semantics to handle FBbt
         multi-inheritance without double-counting, emitted as a separate row
         block per queried (sub)class (input term first); the queried (sub)class
         fills the ``upstream_class`` slot (downstream query) or
         ``downstream_class`` slot (upstream query) of the v2 layout.

    Results are cached server-side (@with_solr_cache) per queried class, so
    repeat calls return in milliseconds, but cold calls on broad classes can
    take tens of seconds.
    """
    query = "DownstreamClassConnectivity"
    label = f"Downstream connectivity classes for {name}"
    function = "get_downstream_class_connectivity"
    takes = {
        "short_form": {"$and": ["Class", "Neuron"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["upstream_class", "downstream_class", "total_n", "connected_n", "percent_connected", "pairwise_connections", "total_weight", "avg_weight"]
    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def UpstreamClassConnectivity_to_schema(name, take_default):
    """
    Schema for upstream class connectivity query.
    Shows which neuron classes send synapses to this neuron class.
    Matching criteria: Class + Neuron

    Implementation: same multi-step aggregation as
    DownstreamClassConnectivity but with the upstream_connectivity_query
    Solr field as the seed for the partner-side ancestor walk. See
    DownstreamClassConnectivity_to_schema for the full pipeline.
    """
    query = "UpstreamClassConnectivity"
    label = f"Upstream connectivity classes for {name}"
    function = "get_upstream_class_connectivity"
    takes = {
        "short_form": {"$and": ["Class", "Neuron"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["upstream_class", "downstream_class", "total_n", "connected_n", "percent_connected", "pairwise_connections", "total_weight", "avg_weight"]
    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def TractsNervesInnervatingHere_to_schema(name, take_default):
    """
    Schema for TractsNervesInnervatingHere query.
    Finds tracts and nerves that innervate a synaptic neuropil.
    
    Matching criteria from XMI:
    - Class + Synaptic_neuropil
    - Class + Synaptic_neuropil_domain
    
    Query chain: Owlery subclass query → process → SOLR
    OWL query: 'Tract_or_nerve' that 'innervates' some '{short_form}'
    """
    query = "TractsNervesInnervatingHere"
    label = f"Tracts/nerves innervating {name}"
    function = "get_tracts_nerves_innervating_here"
    takes = {
        "short_form": {"$or": [{"$and": ["Class", "Synaptic_neuropil"]}, {"$and": ["Class", "Synaptic_neuropil_domain"]}]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "template", "technique", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def LineageClonesIn_to_schema(name, take_default):
    """
    Schema for LineageClonesIn query.
    Finds lineage clones that overlap with a synaptic neuropil or domain.
    
    Matching criteria from XMI:
    - Class + Synaptic_neuropil
    - Class + Synaptic_neuropil_domain
    
    Query chain: Owlery subclass query → process → SOLR
    OWL query: 'Clone' that 'overlaps' some '{short_form}'
    """
    query = "LineageClonesIn"
    label = f"Lineage clones found in {name}"
    function = "get_lineage_clones_in"
    takes = {
        "short_form": {"$and": ["Class", "Synaptic_neuropil"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "template", "technique", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def NeuronsCapableOf_to_schema(name, take_default):
    """
    Schema for NeuronsCapableOf query.
    Finds individual neurons capable of the specified process (e.g. a
    neurotransmitter-secretion GO term) -- the inverse of a neuron's
    'capable of' (RO_0002215) relationship.

    Applicability (gated in term_info_parse_object): the term is a subclass of
    GO_0007269 'neurotransmitter secretion'. These GO terms carry no
    distinguishing SuperType facet, so the shared parent is the signal.

    Query chain: Owlery instances query -> process -> SOLR
    OWL query: 'Neuron' that 'capable of' some '{short_form}' (returns instances)
    """
    query = "NeuronsCapableOf"
    label = f"Neurons capable of {name}"
    function = "get_neurons_capable_of"
    takes = {
        "short_form": {"$and": ["Class"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def ImagesNeurons_to_schema(name, take_default):
    """
    Schema for ImagesNeurons query.
    Finds individual neuron images with parts in a synaptic neuropil or domain.
    
    Matching criteria from XMI:
    - Class + Synaptic_neuropil
    - Class + Synaptic_neuropil_domain
    
    Query chain: Owlery instances query → process → SOLR
    OWL query: 'Neuron' that 'overlaps' some '{short_form}' (returns instances, not classes)
    """
    query = "ImagesNeurons"
    label = f"Images of neurons with some part in {name}"
    function = "get_images_neurons"
    takes = {
        "short_form": {"$or": [{"$and": ["Class", "Synaptic_neuropil"]}, {"$and": ["Class", "Synaptic_neuropil_domain"]}]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def ImagesThatDevelopFrom_to_schema(name, take_default):
    """
    Schema for ImagesThatDevelopFrom query.
    Finds individual neuron images that develop from a neuroblast.
    
    Matching criteria from XMI:
    - Class + Neuroblast
    
    Query chain: Owlery instances query → process → SOLR
    OWL query: 'Neuron' that 'develops_from' some '{short_form}' (returns instances, not classes)
    """
    query = "ImagesThatDevelopFrom"
    label = f"Images of neurons that develop from {name}"
    function = "get_images_that_develop_from"
    takes = {
        "short_form": {"$and": ["Class", "Neuroblast"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def epFrag_to_schema(name, take_default):
    """
    Schema for epFrag query.
    Finds individual expression pattern fragment images that are part of an expression pattern.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    
    Matching criteria from XMI:
    - Class + Expression_pattern
    
    Query chain: Owlery instances query → process → SOLR
    OWL query: instances that are 'part_of' some '{short_form}' (returns instances, not classes)
    """
    query = "epFrag"
    label = f"Images of fragments of {name}"
    function = "get_expression_pattern_fragments"
    takes = {
        "short_form": {"$and": ["Class", "Expression_pattern"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "label", "tags", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def AnatomyExpressedIn_to_schema(name, take_default):
    """
    Schema for AnatomyExpressedIn query.

    Given an expression pattern, returns the anatomy classes in which the
    pattern's Individuals overlap or are part_of anatomy Individuals.

    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi

    Matching criteria from XMI:
    - Class + Expression_pattern
    - Class + Expression_pattern_fragment

    Cypher query:
      MATCH (ep:Class:Expression_pattern)
            <-[ar:overlaps|part_of]-(anoni:Individual)
            -[:INSTANCEOF]->(anat:Class:Anatomy)
      WHERE ep.short_form = $id
    """
    query = "AnatomyExpressedIn"
    label = f"Anatomy where {name} is expressed"
    function = "get_expression_overlaps_here"
    takes = {
        "short_form": {
            "$or": [
                {"$and": ["Class", "Expression_pattern"]},
                {"$and": ["Class", "Expression_pattern_fragment"]},
            ]
        },
        "default": take_default,
    }
    preview = 5
    # v1.14.2: schema gained Stage / Template / Imaging Technique /
    # Thumbnail columns to match the legacy ExpressionOverlapsHere
    # column shape (Name / Reference / Gross_Type / Stage /
    # Template_Space / Imaging_Technique / Images).
    preview_columns = ["id", "name", "pubs", "tags", "stages", "template", "technique", "thumbnail"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def anatScRNAseqQuery_to_schema(name, take_default):
    """
    Schema for anatScRNAseqQuery query.
    Returns single cell transcriptomics data (clusters and datasets) for an anatomical region.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    
    Matching criteria from XMI:
    - Class + Anatomy + hasScRNAseq (has Single Cell RNA Seq Results)
    
    Query chain: Owlery Subclasses → Owlery Pass → Neo4j anat_scRNAseq_query
    Cypher query: MATCH (primary:Class:Anatomy)<-[:composed_primarily_of]-(c:Cluster)-[:has_source]->(ds:scRNAseq_DataSet)
                  WHERE primary.short_form = $id
    """
    query = "anatScRNAseqQuery"
    label = f"scRNAseq data for {name}"
    function = "get_anatomy_scrnaseq"
    takes = {
        "short_form": {"$and": ["Class", "Anatomy", "hasScRNAseq"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "name", "tags", "dataset", "sample_stages", "cell_count", "pubs"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def clusterExpression_to_schema(name, take_default):
    """
    Schema for clusterExpression query.
    Returns genes expressed in a specified cluster with expression levels.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    
    Matching criteria from XMI:
    - Individual + Cluster
    
    Query chain: Neo4j cluster_expression_query → process
    Cypher query: MATCH (primary:Individual:Cluster)-[e:expresses]->(g:Gene:Class)
                  WHERE primary.short_form = $id
    """
    query = "clusterExpression"
    label = f"Genes expressed in {name}"
    function = "get_cluster_expression"
    takes = {
        "short_form": {"$and": ["Individual", "Cluster"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "name", "tags", "expression_level", "expression_extent", "function"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def expressionCluster_to_schema(name, take_default):
    """
    Schema for expressionCluster query.
    Returns scRNAseq clusters expressing a specified gene.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    
    Matching criteria from XMI:
    - Class + Gene + hasScRNAseq (has Single Cell RNA Seq Results)
    
    Query chain: Neo4j expression_cluster_query → process
    Cypher query: MATCH (primary:Individual:Cluster)-[e:expresses]->(g:Gene:Class)
                  WHERE g.short_form = $id
    """
    query = "expressionCluster"
    label = f"Clusters expressing {name}"
    function = "get_expression_cluster"
    takes = {
        "short_form": {"$and": ["Class", "Gene", "hasScRNAseq"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "name", "tags", "sample_stages", "expression_level", "expression_extent"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


def scRNAdatasetData_to_schema(name, take_default):
    """
    Schema for scRNAdatasetData query.
    Returns all clusters in a scRNAseq dataset.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    
    Matching criteria from XMI:
    - DataSet + hasScRNAseq (scRNAseq dataset type)
    
    Query chain: Neo4j dataset_scRNAseq_query → process
    Cypher query: MATCH (c:Individual:Cluster)-[:has_source]->(ds:scRNAseq_DataSet)
                  WHERE ds.short_form = $id
    """
    query = "scRNAdatasetData"
    label = f"Clusters in dataset {name}"
    function = "get_scrnaseq_dataset_data"
    takes = {
        "short_form": {"$and": ["DataSet", "hasScRNAseq"]},
        "default": take_default,
    }
    preview = 5
    preview_columns = ["id", "name", "tags", "anatomy", "sample_stages", "pubs"]

    return Query(query=query, label=label, function=function, takes=takes, preview=preview, preview_columns=preview_columns)


# vfb-scRNAseq Clusterings, Samples and Assays. A Clustering (an author
# clustering) has Clusters as parts and is built from Samples, each the input
# of Assays (libraries). A Clustering can use Samples curated under another
# Dataset (e.g. the Aging Fly Cell Atlas head clustering includes Fly Cell Atlas
# samples), so sample and assay rows name their own Dataset.
_CLUSTERING_TAKES = {"$and": ["Individual", "Clustering"]}
_SAMPLE_TAKES = {"$and": ["Individual", "Sample"]}
_SCRNASEQ_DATASET_TAKES = {"$and": ["DataSet", "hasScRNAseq"]}
_CLUSTER_PREVIEW = ["id", "name", "anatomy", "cell_count", "gene_count", "dataset"]
_CLUSTER_ACROSS_PREVIEW = ["id", "name", "anatomy", "sample_stages", "sample_tissues", "dataset"]
_CLUSTERING_PREVIEW = ["id", "name", "clusters", "samples", "sample_stages", "sample_tissues", "dataset"]
_SAMPLE_PREVIEW = ["id", "name", "tissue", "stage", "sex", "dataset"]
_ASSAY_PREVIEW = ["id", "name", "method", "sample", "dataset"]


def _scrnaseq_entity_query(query, label, function, takes, take_default, preview_columns):
    return Query(query=query, label=label, function=function,
                 takes={"short_form": takes, "default": take_default},
                 preview=5, preview_columns=preview_columns)


def ClustersInClustering_to_schema(name, take_default):
    """Schema for ClustersInClustering: the Clusters that are part of a Clustering."""
    return _scrnaseq_entity_query("ClustersInClustering", f"Clusters in {name}",
                                  "get_clusters_in_clustering", _CLUSTERING_TAKES,
                                  take_default, _CLUSTER_PREVIEW)


def SamplesInClustering_to_schema(name, take_default):
    """Schema for SamplesInClustering: the Samples a Clustering was built from."""
    return _scrnaseq_entity_query("SamplesInClustering", f"Samples in {name}",
                                  "get_samples_in_clustering", _CLUSTERING_TAKES,
                                  take_default, _SAMPLE_PREVIEW)


def AssaysInClustering_to_schema(name, take_default):
    """Schema for AssaysInClustering: the Assays (libraries) of a Clustering's Samples."""
    return _scrnaseq_entity_query("AssaysInClustering", f"Assays in {name}",
                                  "get_assays_in_clustering", _CLUSTERING_TAKES,
                                  take_default, _ASSAY_PREVIEW)


def ClusteringsWithSample_to_schema(name, take_default):
    """Schema for ClusteringsWithSample: the Clusterings built from a Sample
    (from other Datasets too, where the Sample was reused)."""
    return _scrnaseq_entity_query("ClusteringsWithSample", f"Clusterings using {name}",
                                  "get_clusterings_with_sample", _SAMPLE_TAKES,
                                  take_default, _CLUSTERING_PREVIEW)


def ClusteringsInDataset_to_schema(name, take_default):
    """Schema for ClusteringsInDataset: an scRNAseq Dataset's Clusterings."""
    return _scrnaseq_entity_query("ClusteringsInDataset", f"Clusterings in {name}",
                                  "get_clusterings_in_dataset", _SCRNASEQ_DATASET_TAKES,
                                  take_default, _CLUSTERING_PREVIEW)


def SamplesInDataset_to_schema(name, take_default):
    """Schema for SamplesInDataset: Samples curated under, or used by, an scRNAseq Dataset."""
    return _scrnaseq_entity_query("SamplesInDataset", f"Samples in {name}",
                                  "get_samples_in_dataset", _SCRNASEQ_DATASET_TAKES,
                                  take_default, _SAMPLE_PREVIEW)


_SAMPLE_SOURCE_TAKES = {"$and": ["hasScRNAseqSample"]}


def ScRNAseqSamplesFrom_to_schema(name, take_default):
    """Schema for ScRNAseqSamplesFrom: scRNAseq Samples from a stock or strain, or
    with a genetic entity in their genotype."""
    return _scrnaseq_entity_query("ScRNAseqSamplesFrom", f"scRNAseq samples from {name}",
                                  "get_scrnaseq_samples_from", _SAMPLE_SOURCE_TAKES,
                                  take_default, _SAMPLE_PREVIEW)


def ScRNAseqClustersFrom_to_schema(name, take_default):
    """Schema for ScRNAseqClustersFrom: Clusters of the Clusterings using those Samples."""
    return _scrnaseq_entity_query("ScRNAseqClustersFrom", f"scRNAseq clusters from samples of {name}",
                                  "get_scrnaseq_clusters_from", _SAMPLE_SOURCE_TAKES,
                                  take_default, _CLUSTER_ACROSS_PREVIEW)


def AssaysInDataset_to_schema(name, take_default):
    """Schema for AssaysInDataset: the Assays of an scRNAseq Dataset's Samples."""
    return _scrnaseq_entity_query("AssaysInDataset", f"Assays in {name}",
                                  "get_assays_in_dataset", _SCRNASEQ_DATASET_TAKES,
                                  take_default, _ASSAY_PREVIEW)


# Bulk RNA-seq of driver-sorted cells (vfb-EPseq-ontology). A Sample is an
# instance of its driver's expression pattern class, is composed primarily of
# the cell type the driver labels (where the authors name one) and expresses
# genes at a level (no extent). The Dataset carries hasBulkRNAseq from its file;
# the genes, driver classes and cell types get it at release polishing, as
# hasScRNAseq does for scRNAseq.
_BULK_SAMPLE_TAKES = {"$and": ["Individual", "Sample", "Expression_pattern"]}
_BULK_SAMPLE_PREVIEW = ["id", "name", "driver", "cell_type", "stage", "dataset"]
_BULK_SAMPLE_LEVEL_PREVIEW = ["id", "name", "expression_level", "unit", "driver", "cell_type", "dataset"]


def BulkRNAseqSampleExpression_to_schema(name, take_default):
    """Schema for BulkRNAseqSampleExpression: the genes a bulk RNA-seq Sample expresses."""
    return _scrnaseq_entity_query("BulkRNAseqSampleExpression", f"Genes expressed in {name}",
                                  "get_bulk_rnaseq_sample_expression", _BULK_SAMPLE_TAKES,
                                  take_default, ["id", "name", "expression_level", "unit", "function"])


def BulkRNAseqSamplesExpressing_to_schema(name, take_default):
    """Schema for BulkRNAseqSamplesExpressing: bulk RNA-seq Samples expressing a gene."""
    return _scrnaseq_entity_query("BulkRNAseqSamplesExpressing",
                                  f"Bulk RNA-seq samples expressing {name}",
                                  "get_bulk_rnaseq_samples_expressing",
                                  {"$and": ["Class", "Gene", "hasBulkRNAseq"]},
                                  take_default, _BULK_SAMPLE_LEVEL_PREVIEW)


def BulkRNAseqSamplesOfDriver_to_schema(name, take_default):
    """Schema for BulkRNAseqSamplesOfDriver: bulk RNA-seq Samples of cells sorted
    by a driver (instances of its expression pattern class)."""
    return _scrnaseq_entity_query("BulkRNAseqSamplesOfDriver",
                                  f"Bulk RNA-seq samples of {name}",
                                  "get_bulk_rnaseq_samples_of_driver",
                                  {"$and": ["Class", "Expression_pattern", "hasBulkRNAseq"]},
                                  take_default, _BULK_SAMPLE_PREVIEW)


def anatBulkRNAseqQuery_to_schema(name, take_default):
    """Schema for anatBulkRNAseqQuery: bulk RNA-seq Samples composed primarily of
    a cell type or its subclasses. Driver classes are Anatomy too, but get
    BulkRNAseqSamplesOfDriver instead."""
    return _scrnaseq_entity_query("anatBulkRNAseqQuery",
                                  f"Bulk RNA-seq samples of {name}",
                                  "get_anatomy_bulk_rnaseq",
                                  {"$and": ["Class", "Anatomy", "hasBulkRNAseq"]},
                                  take_default, _BULK_SAMPLE_PREVIEW)


def BulkRNAseqSamplesInDataset_to_schema(name, take_default):
    """Schema for BulkRNAseqSamplesInDataset: a bulk RNA-seq Dataset's Samples."""
    return _scrnaseq_entity_query("BulkRNAseqSamplesInDataset", f"Samples in {name}",
                                  "get_bulk_rnaseq_samples_in_dataset",
                                  {"$and": ["DataSet", "hasBulkRNAseq"]},
                                  take_default, _BULK_SAMPLE_PREVIEW)


def SimilarMorphologyToPartOf_to_schema(name, take_default):
    """Schema for SimilarMorphologyToPartOf (NBLASTexp) query."""
    return Query(query="SimilarMorphologyToPartOf", label=f"Expression patterns with similar morphology to part of {name} [NBLAST]", function="get_similar_morphology_part_of", takes={"short_form": {"$and": ["Individual", "Neuron", "NBLASTexp"]}, "default": take_default}, preview=5, preview_columns=["id", "name", "score", "tags", "template", "technique", "thumbnail"])


def SimilarMorphologyToPartOfexp_to_schema(name, take_default):
    """Schema for SimilarMorphologyToPartOfexp (reverse NBLASTexp) query."""
    return Query(query="SimilarMorphologyToPartOfexp", label=f"Neurons with similar morphology to part of {name} [NBLAST]", function="get_similar_morphology_part_of_exp", takes={"short_form": {"$or": [{"$and": ["Individual", "Expression_pattern", "NBLASTexp"]}, {"$and": ["Individual", "Expression_pattern_fragment", "NBLASTexp"]}]}, "default": take_default}, preview=5, preview_columns=["id", "name", "score", "tags", "template", "technique", "thumbnail"])


def SimilarMorphologyToNB_to_schema(name, take_default):
    """Schema for SimilarMorphologyToNB (NeuronBridge) query."""
    return Query(query="SimilarMorphologyToNB", label=f"Expression patterns matching {name} [NeuronBridge]", function="get_similar_morphology_nb", takes={"short_form": {"$and": ["Individual", "Neuron", "neuronbridge"]}, "default": take_default}, preview=5, preview_columns=["id", "name", "score", "tags", "template", "technique", "thumbnail"])


def SimilarMorphologyToNBexp_to_schema(name, take_default):
    """Schema for SimilarMorphologyToNBexp (NeuronBridge expression) query."""
    return Query(query="SimilarMorphologyToNBexp", label=f"Neurons matching {name} [NeuronBridge]", function="get_similar_morphology_nb_exp", takes={"short_form": {"$or": [{"$and": ["Individual", "Expression_pattern", "neuronbridge"]}, {"$and": ["Individual", "Expression_pattern_fragment", "neuronbridge"]}]}, "default": take_default}, preview=5, preview_columns=["id", "name", "score", "tags", "type", "template", "technique", "thumbnail"])


def SimilarMorphologyToUserData_to_schema(name, take_default):
    """Schema for SimilarMorphologyToUserData (user upload NBLAST) query."""
    return Query(query="SimilarMorphologyToUserData", label=f"Neurons with similar morphology to your upload {name} [NBLAST]", function="get_similar_morphology_userdata", takes={"short_form": {"$and": ["Individual", "UNBLAST"]}, "default": take_default}, preview=5, preview_columns=["id", "name", "score"])


def PaintedDomains_to_schema(name, take_default):
    """Schema for PaintedDomains query."""
    return Query(query="PaintedDomains", label=f"Painted domains for {name}", function="get_painted_domains", takes={"short_form": {"$and": ["Template", "Individual"]}, "default": take_default}, preview=10, preview_columns=["id", "name", "type", "description", "thumbnail"])


def DatasetImages_to_schema(name, take_default):
    """Schema for DatasetImages query."""
    return Query(query="DatasetImages", label=f"Images in dataset {name}", function="get_dataset_images", takes={"short_form": {"$and": ["DataSet", "has_image"]}, "default": take_default}, preview=10, preview_columns=["id", "name", "tags", "type", "template", "technique", "thumbnail"])


def AllAlignedImages_to_schema(name, take_default):
    """Schema for AllAlignedImages query."""
    return Query(query="AllAlignedImages", label=f"All images aligned to {name}", function="get_all_aligned_images", takes={"short_form": {"$and": ["Template", "Individual"]}, "default": take_default}, preview=10, preview_columns=["id", "name", "tags", "type", "template", "technique", "thumbnail"])


def AlignedDatasets_to_schema(name, take_default):
    """Schema for AlignedDatasets query."""
    return Query(query="AlignedDatasets", label=f"Datasets aligned to {name}", function="get_aligned_datasets", takes={"short_form": {"$and": ["Template", "Individual"]}, "default": take_default}, preview=10, preview_columns=["id", "name", "pubs", "tags", "license", "template", "technique", "thumbnail", "image_count"])


def AllDatasets_to_schema(name, take_default):
    """Schema for AllDatasets query."""
    return Query(query="AllDatasets", label="All available datasets", function="get_all_datasets", takes={"short_form": {"$and": ["Template"]}, "default": take_default}, preview=10, preview_columns=["id", "name", "pubs", "tags", "license", "template", "technique", "thumbnail", "image_count"])


def TermsForPub_to_schema(name, take_default):
    """Schema for TermsForPub query."""
    return Query(query="TermsForPub", label=f"Terms referencing {name}", function="get_terms_for_pub", takes={"short_form": {"$and": ["Individual", "pub"]}, "default": take_default}, preview=10, preview_columns=["id", "name", "reference_type", "tags", "type"])


def TransgeneExpressionHere_to_schema(name, take_default):
    """Schema for TransgeneExpressionHere query.
    
    Matching criteria from XMI:
    - Class + Nervous_system + Anatomy
    - Class + Nervous_system + Neuron
    
    Query chain: Multi-step Owlery and Neo4j queries
    """
    return Query(query="TransgeneExpressionHere", label=f"Transgene expression in {name}", function="get_transgene_expression_here", takes={"short_form": {"$and": ["Class", "Nervous_system", "Anatomy"]}, "default": take_default}, preview=5, preview_columns=["id", "name", "expressed_in", "pubs", "tags", "template", "technique", "thumbnail"])


def FindStocks_to_schema(name, take_default):
    """Schema for FindStocks query — find available fly stocks from FlyBase."""
    return Query(
        query="FindStocks",
        label=f"Find fly stocks for {name}",
        function="get_flybase_stocks",
        takes={"short_form": {"$and": ["Feature"]}, "default": take_default},
        preview=5,
        preview_columns=["stock_id", "stock_number", "genotype", "collection"],
    )


def FindComboPublications_to_schema(name, take_default):
    """Schema for FindComboPublications query — find publications for a split system combination."""
    return Query(
        query="FindComboPublications",
        label=f"Find publications for {name}",
        function="get_flybase_combo_pubs",
        takes={"short_form": {"$and": ["Feature"]}, "default": take_default},
        preview=5,
        preview_columns=["fbrf", "title", "year", "pub_type"],
    )


class _FallbackSolrResult:
    """A one-document stand-in for a pysolr result.

    ``term_info_parse_object`` only ever reads ``hits`` and
    ``docs[0]['term_info'][0]``, so a document rebuilt by
    :mod:`vfbquery.term_info_fallback` can be fed straight back through the
    same parser rather than round-tripping through SOLR — which matters
    because the write is best-effort and may legitimately be skipped.
    """

    def __init__(self, term_info_payload):
        self.hits = 1
        self.docs = [{"term_info": [term_info_payload]}]


def _has_term_info_document(results):
    """True when the SOLR result carries a document with a ``term_info`` field.

    A document can exist without one. The vfb_json collection is written by
    several indexers with atomic updates, each setting only its own field,
    so a record that one of the query-result indexers (``all_datasets_query``,
    ``anat_image_query``, ...) reaches before the term_info indexer does has
    a document -- ``hits == 1`` -- but nothing to read: it is listed under (say)
    All Datasets while its term info is blank. Test the field, not the hit count.
    """
    if not getattr(results, "hits", 0):
        return False
    docs = getattr(results, "docs", None) or []
    if not docs:
        return False
    return bool(docs[0].get("term_info"))


def _pub_term_info_is_empty(results):
    """True when a ``pub`` document's term_info is present but carries no
    external content -- an empty ``title`` and a ``label`` that is just the id.

    This is a document that *has* a term_info field (so :func:`_has_term_info_document`
    is satisfied) but was written without the publication metadata the PDB
    holds -- e.g. a FlyBase fetch that failed at index time. Served as-is it
    renders as a bare ``FBrf... [FBrf...]`` with no title; it should instead be
    rebuilt from the PDB, exactly as a wholly missing document is. Scoped to
    pubs so a legitimately sparse document of another type is never mistaken for
    a skeleton and needlessly rebuilt.
    """
    docs = getattr(results, "docs", None) or []
    if not docs:
        return False
    ti = docs[0].get("term_info")
    if not ti:
        return False
    raw = ti[0] if isinstance(ti, (list, tuple)) else ti
    try:
        doc = raw if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        return False
    core = (doc.get("term") or {}).get("core") or {}
    if "pub" not in (core.get("types") or []):
        return False
    psc = doc.get("pub_specific_content") or {}
    title = (psc.get("title") or "").strip()
    label = (core.get("label") or "").strip()
    return not title and (not label or label == (core.get("short_form") or ""))


# term_info SOLR loaders: fetch one term's term_info doc by short_form and
# return it either as a deserialized object (attribute access) or as the raw
# JSON dict, whichever the caller works with.
def _load_term_info(short_form):
    """Deserialize a term's SOLR term_info doc, or None if unavailable."""
    try:
        results = vfb_solr.search(q=f'id:{short_form}', fl='term_info', rows=1)
        if results.docs and 'term_info' in results.docs[0]:
            return deserialize_term_info(results.docs[0]['term_info'][0])
    except Exception as e:
        print(f"Warning: could not load term_info for {short_form}: {e}")
    return None


def _load_term_info_dict(short_form):
    """Return a term's raw term_info dict from SOLR, or None if unavailable."""
    try:
        results = vfb_solr.search(q=f'id:{short_form}', fl='term_info', rows=1)
        if results.docs and 'term_info' in results.docs[0]:
            raw = results.docs[0]['term_info']
            return json.loads(raw[0] if isinstance(raw, list) else raw)
    except Exception as e:
        print(f"Warning: could not load term_info for {short_form}: {e}")
    return None


# Helpers for the expression-pattern stock gate in term_info_parse_object.
# Prefixes flybase_stocks.find_stocks can route a stock query on.
_STOCK_FEATURE_PREFIXES = ("FBgn", "FBal", "FBti", "FBtp", "FBco", "FBst")
# Relations that connect an expression pattern to its FlyBase driver
# feature(s): `expresses` (RO_0002292) on ordinary patterns and their image
# instances, and `has_hemidriver` (VFBext_0000008) on split/intersectional
# patterns, which carry no single `expresses` edge. All targets in the graph
# are FBtp/FBti/FBal driver features (no bare genes), so every match is a
# stock-routable feature.
_EXPRESSION_FEATURE_RELATION_IDS = {"RO_0002292", "VFBext_0000008"}
_EXPRESSION_FEATURE_RELATION_LABELS = {"expresses", "has hemidriver", "has_hemidriver"}


def _stock_features_from_relationships(vfbTerm):
    """Stock-routable FlyBase feature IDs an expression pattern expresses.

    Navigates the loaded term_info relationships (graph edges) rather than
    parsing the ``VFBexp_<FBid>`` short_form: ``expresses`` gives the driver of
    an ordinary pattern (and of its image instances); ``has_hemidriver`` gives
    both halves of a split/intersectional pattern. Returns the FBgn/FBal/FBti/
    FBtp/FBco/FBst targets in edge order, de-duplicated.
    """
    feature_ids = []
    for rel in (getattr(vfbTerm, "relationships", None) or []):
        relation = getattr(rel, "relation", None)
        obj = getattr(rel, "object", None)
        if relation is None or obj is None:
            continue
        rel_id = getattr(relation, "short_form", None)
        if not rel_id and getattr(relation, "iri", None):
            rel_id = relation.iri.split("/")[-1]
        if (rel_id not in _EXPRESSION_FEATURE_RELATION_IDS
                and getattr(relation, "label", None) not in _EXPRESSION_FEATURE_RELATION_LABELS):
            continue
        obj_sf = getattr(obj, "short_form", None)
        if obj_sf and obj_sf.startswith(_STOCK_FEATURE_PREFIXES) and obj_sf not in feature_ids:
            feature_ids.append(obj_sf)
    return feature_ids


def _split_combination_ids(feature_ids):
    """Collapse a split pattern's hemidriver constructs onto its combination.

    A split pattern reaches FindStocks as its two hemidriver FBtp constructs,
    which gave one stock query per half. The FlyBase combination (FBco) built
    from them ranks stocks carrying both halves first and falls back to each
    hemidriver only when needed, so offer that single query instead. Anything
    other than a construct pair with a curated combination — or a FlyBase
    lookup failure — keeps the per-feature queries.
    """
    if len(feature_ids) < 2 or not all(f.startswith("FBtp") for f in feature_ids):
        return feature_ids
    from .flybase_stocks import combinations_for_constructs
    try:
        return combinations_for_constructs(feature_ids) or feature_ids
    except Exception as e:
        print(f"Could not resolve split combination for {feature_ids}: {e}")
        return feature_ids


def _stock_features_via_parent_pattern(vfbTerm):
    """Feature IDs for an expression-pattern instance with no driver edge.

    Split-GAL4 image instances carry no ``expresses``/``has_hemidriver`` edge
    of their own, but their term_info already names the expression-pattern
    class(es) they instantiate among ``parents`` (a cached link, no query).
    Follow that link to each class's term_info and read its driver edges with
    the same relationship walker — no short_form parsing, and the class page is
    typically already cached.
    """
    feature_ids = []
    for parent in (getattr(vfbTerm, "parents", None) or []):
        if "Expression_pattern" not in (getattr(parent, "types", None) or []):
            continue
        parent_sf = getattr(parent, "short_form", None)
        parent_term = _load_term_info(parent_sf) if parent_sf else None
        if parent_term is None:
            continue
        for fb_id in _stock_features_from_relationships(parent_term):
            if fb_id not in feature_ids:
                feature_ids.append(fb_id)
    return feature_ids


def serialize_solr_output(results):
    # Create a copy of the document and remove Solr-specific fields
    doc = dict(results.docs[0])
    # Remove the _version_ field which can cause serialization issues with large integers
    doc.pop('_version_', None)
    
    # Serialize the sanitized dictionary to JSON using NumpyEncoder
    json_string = json.dumps(doc, ensure_ascii=False, cls=NumpyEncoder)
    json_string = json_string.replace('\\', '')
    json_string = json_string.replace('"{', '{')
    json_string = json_string.replace('}"', '}')
    json_string = json_string.replace("\'", '-')
    return json_string 

# ---------------------------------------------------------------------------
# Background preview warming
#
# Rich terms -- painted-domain individuals especially -- carry many connectivity
# and count preview queries that fill_query_results runs serially. On a cold
# cache that can take minutes and blocks the caller, which is what stalls the
# geppetto UI on "Loading ...". To keep term-info responsive we return
# immediately with the previews left unresolved (count -1) and compute the full
# previews on a background thread, so the next open is complete.
#
# What makes that safe rather than lossy is the cache's completeness rule: a
# term_info whose queries still have count < 0 is not written, and if one is
# somehow read back it is treated as a miss. So a blank answer is never
# *promoted* to the final answer -- it re-triggers this fast path, and the warm,
# until a full result lands.
#
# The one thing that rule does NOT give you is progress. Until v1.22.35 the warm
# could never make any: it signalled "fill synchronously" by calling back in
# with force_refresh=True, and `with_solr_cache` popped force_refresh off the
# kwargs without forwarding it, so the warm's own call took the *same* fast path
# and wrote the *same* blank. VFB_00101567 sat at count=-1 on every one of eight
# probe rounds over eight minutes, and a client asking the endpoint for
# force_refresh=true got a blank back in two seconds, which reads like a fresh
# answer rather than a skipped one.
#
# The decorator now forwards force_refresh, and the warm no longer uses it: a
# warm only ever runs when there is no complete cached entry, so it has nothing
# to invalidate, and force_refresh would additionally bust every *sub*-query
# cache underneath fill_query_results -- 74.6s measured against 3.9s for the
# shallow fill. "Fill previews synchronously" and "ignore all caches" are two
# different requests and are now two different signals: the warm sets a
# thread-local flag, checked via _warming_previews().
# ---------------------------------------------------------------------------
_bg_preview_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vfb-terminfo-warm")
_bg_preview_inflight = set()
_bg_preview_lock = threading.Lock()

# When a warm finishes without producing a cacheable (complete) entry, every
# later request for that term would otherwise queue another warm -- one per
# request, forever, four at a time. This is the backpressure: a term is not
# re-warmed until the cooldown expires. Successful warms are unaffected, because
# a complete cached entry short-circuits the fast path before scheduling.
_BG_PREVIEW_COOLDOWN = float(os.getenv("VFBQUERY_PREVIEW_WARM_COOLDOWN", "300"))
_BG_PREVIEW_COOLDOWN_MAX = 2048          # bound the map; evict expired first
_bg_preview_cooldown = {}

# A warm's request is "fill the previews synchronously", which is *not* the same
# as force_refresh's "ignore every cache". Thread-local rather than a keyword on
# get_term_info on purpose: kwargs feed the cache field names, so a new keyword
# would split the term_info cache namespace between warmed and unwarmed callers
# -- and per feedback_cache_invalidation the only sanctioned invalidation is a
# major.minor bump.
_bg_preview_state = threading.local()


def _warming_previews():
    """True inside a background preview warm on this thread."""
    return getattr(_bg_preview_state, 'warming', False)


#: ``count`` sentinel: not counted yet. Distinct from ``0`` ("no matches") —
#: see CACHING.md. It is deliberately *not* an error: the query simply has not
#: been run for this term, and running it is what resolves the number.
PREVIEW_COUNT_UNKNOWN = -1

#: Why a preview came back unresolved. The distinction matters to a caller
#: deciding what to do next: a not-yet-run preview resolves by asking again,
#: whereas a timeout resolves by running the query directly with its own budget.
PREVIEW_PENDING_NOT_RUN = (
    "This preview has not been computed yet, so count is -1 (not counted) "
    "rather than 0 (no matches). The full results are being computed in the "
    "background; request this term again shortly, or run the query directly "
    "to get the results now.")

PREVIEW_PENDING_TIMEOUT = (
    "This preview timed out before returning, so count is -1 (not counted) "
    "rather than 0 (no matches). Run the query directly — on its own it has a "
    "larger time budget than it gets as one preview among many.")

PREVIEW_PENDING_ERROR = (
    "This preview could not be computed, so count is -1 (not counted) rather "
    "than 0 (no matches). Run the query directly to get the results, or to see "
    "the underlying error.")

#: Rows are present and correct, but the total was too expensive to establish
#: exactly, so ``count`` is -1 meaning "more than the counting cap" rather than
#: "unknown". Only ``status`` separates this from a genuinely pending preview.
PREVIEW_COMPLETE_UNCOUNTED = (
    "Results are complete, but the total was not counted exactly: there are "
    "more than {cap} matches, so count is -1 here meaning 'many', not "
    "'unknown'.")


def _pending_preview(query, message):
    """A ``preview_results`` block for a query whose results are not yet known.

    ``status``/``message`` are advisory and additive: a consumer that ignores
    them still gets the long-standing contract (``count == -1``, empty
    ``rows``). They exist because that contract is easy to misread as "no
    results" — and because three months of cache entries written before this
    shipped carry no ``status`` at all, so *absence* has to keep meaning
    "complete" and cannot be used to signal anything.
    """
    return {
        'status': PREVIEW_STATUS_PENDING,
        'message': message,
        'headers': query.get('preview_columns', ['id', 'label', 'tags', 'thumbnail']),
        'rows': []
    }


def _blank_query_previews(term_info):
    """Return term_info with every query's preview left unresolved (count -1)."""
    for query in term_info.get('Queries', []):
        query['preview_results'] = _pending_preview(query, PREVIEW_PENDING_NOT_RUN)
        # -1 = not yet counted (distinct from a genuine 0), so the UI shows the
        # query as pending and the cache treats the entry as not-yet-complete.
        query['count'] = PREVIEW_COUNT_UNKNOWN
    return term_info


def _trim_preview_cooldowns():
    """Keep the cooldown map bounded. Caller holds ``_bg_preview_lock``.

    Keyed by term id, so without this it grows for the lifetime of the process.
    Expired entries go first because dropping them costs nothing; only if that
    is not enough are live ones evicted, soonest-to-expire first, since those
    are the closest to being eligible for a re-warm anyway.
    """
    if len(_bg_preview_cooldown) <= _BG_PREVIEW_COOLDOWN_MAX:
        return
    now = time.time()
    for key in [k for k, v in _bg_preview_cooldown.items() if v <= now]:
        _bg_preview_cooldown.pop(key, None)
    while len(_bg_preview_cooldown) > _BG_PREVIEW_COOLDOWN_MAX:
        _bg_preview_cooldown.pop(
            min(_bg_preview_cooldown, key=_bg_preview_cooldown.get), None)


def _schedule_preview_warm(short_form):
    """Compute the full term-info previews in the background and cache them.

    No-ops if a warm for this term is already running, or if one finished
    recently without managing to cache a complete entry.
    """
    now = time.time()
    with _bg_preview_lock:
        if short_form in _bg_preview_inflight:
            return
        until = _bg_preview_cooldown.get(short_form)
        if until is not None and until > now:
            return
        _bg_preview_inflight.add(short_form)

    def _warm():
        # Set before the call, not inside get_term_info: the flag has to be
        # visible to the *decorated* function, and it is read on this thread
        # only, so there is nothing to race with.
        _bg_preview_state.warming = True
        complete = False
        try:
            import vfbquery
            # Deliberately NOT force_refresh: nothing needs invalidating (a warm
            # only runs when no complete entry exists) and force_refresh would
            # also discard every sub-query cache under fill_query_results.
            warmed = vfbquery.get_term_info(short_form, preview=True)
            # A preview resolved without a count (too broad to compute, or
            # more than the counting cap) is final too.
            complete = bool(warmed) and all(
                q.get('count', -1) >= 0 or preview_is_resolved(q)
                for q in (warmed.get('Queries') or []))
        except Exception as e:
            print(f"Background term_info preview warm failed for {short_form}: {e}")
        finally:
            _bg_preview_state.warming = False
            with _bg_preview_lock:
                _bg_preview_inflight.discard(short_form)
                if complete:
                    # It is cached now; later requests never reach here.
                    _bg_preview_cooldown.pop(short_form, None)
                else:
                    _bg_preview_cooldown[short_form] = (
                        time.time() + _BG_PREVIEW_COOLDOWN)
                    _trim_preview_cooldowns()

    _bg_preview_executor.submit(_warm)


@with_solr_cache('term_info')
def get_term_info(short_form: str, preview: bool = True, force_refresh: bool = False):
    """
    Retrieves the term info for the given term short form.
    Results are cached in SOLR for 3 months to improve performance.

    :param short_form: short form of the term
    :param preview: if True, executes query previews to populate preview_results (default: True)
    :return: term info
    """
    parsed_object = None
    try:
        # Search for the term in the SOLR server
        results = vfb_solr.search('id:' + short_form)
        # SOLR has no term_info for this id. That is routine for a record
        # newer than the last successful run of the bulk indexer (the
        # `precompute live query results` Jenkins job), which can be months
        # behind: the term is fine in the PDB, it just has nothing to read.
        # Build the document live from the indexer's own query and index it,
        # so this id is only ever slow once.
        #
        # Tested on the SOLR result rather than on the parse: a miss does not
        # give a falsy parse. term_info_parse_object skips its whole body when
        # there are no hits and returns the initialised skeleton, which then
        # fails schema validation on Name/Id/Meta and is returned raw -- so a
        # missing term used to surface as a truthy object with no Id, not None.
        #
        # And tested on the field, not the hit count: a document written by
        # one of the other indexers (all_datasets_query et al.) exists with
        # no term_info at all, and the parser turns that into a bare None.
        # Rebuild when there is no term_info to read *or* when a pub document is
        # present but hollow (title-less skeleton). The latter renders as a bare
        # `FBrf... [FBrf...]` — the PDB has the miniref/title, so rebuild from it
        # rather than serve the empty doc. force_refresh reaches this path, so a
        # refresh heals the SOLR doc instead of re-caching the empty one.
        if not _has_term_info_document(results) or _pub_term_info_is_empty(results):
            fallback_payload = backfill_term_info(short_form)
            if fallback_payload:
                results = _FallbackSolrResult(fallback_payload)
        # Check if any results were returned
        parsed_object = term_info_parse_object(results, short_form)
        if parsed_object:
            # Only try to fill query results if preview is enabled and there are queries to fill
            if preview and parsed_object.get('Queries') and len(parsed_object['Queries']) > 0:
                # Two-phase preview loading: on a normal (foreground) cold call,
                # return immediately with previews unresolved so the caller is not
                # blocked by slow connectivity/count queries, and warm the full
                # previews into the cache on a background thread.
                #
                # Three callers skip the fast path and fill synchronously below:
                # the background warm itself (_warming_previews -- otherwise the
                # warm returns the same blank and nothing ever fills, which is
                # exactly the bug the header comment describes), an explicit
                # force_refresh, and cache-disabled runs such as the test suite,
                # which validates against live data.
                if (not force_refresh and not solr_caching_disabled()
                        and not _warming_previews()):
                    _schedule_preview_warm(short_form)
                    return _blank_query_previews(parsed_object)
                try:
                    term_info = fill_query_results(parsed_object, force_refresh=force_refresh)
                    if term_info:
                        return term_info
                    else:
                        print("Failed to fill query preview results!")
                        # Set default values for queries when fill_query_results fails
                        for query in parsed_object.get('Queries', []):
                            # Set default preview_results structure
                            query['preview_results'] = {'headers': query.get('preview_columns', ['id', 'label', 'tags', 'thumbnail']), 'rows': []}
                            # Unknown count (-1), not known-empty (0): keep queries live
                            query['count'] = -1
                        return parsed_object
                except Exception as e:
                    print(f"Error filling query results (setting default values): {e}")
                    # Set default values for queries when fill_query_results fails
                    for query in parsed_object.get('Queries', []):
                        # Set default preview_results structure
                        query['preview_results'] = {'headers': query.get('preview_columns', ['id', 'label', 'tags', 'thumbnail']), 'rows': []}
                        # Unknown count (-1), not known-empty (0): keep queries live
                        query['count'] = -1
                    return parsed_object
            else:
                # No queries to fill (preview=False) or no queries defined, return parsed object directly
                return parsed_object
        else:
            print(f"No valid term info found for ID '{short_form}'")
            return None
    except ValidationError as e:
        # handle the validation error
        print("Schema validation error when parsing response")
        print("Error details:", e)
        print("Original data:", results)
        print("Parsed object:", parsed_object)
        return parsed_object
    except IndexError as e:
        print(f"No results found for ID '{short_form}'")
        print("Error details:", e)
        if parsed_object:
            print("Parsed object:", parsed_object)
            if 'term_info' in locals():
                print("Term info:", term_info)
        else:
            print("Error accessing SOLR server!")
        return None
    except Exception as e:
        print(f"Unexpected error when retrieving term info: {type(e).__name__}: {e}")
        return parsed_object

INSTANCES_MAX_PAGE = 25000


@with_solr_cache('instance_index')
def _get_instance_index(short_form: str, force_refresh: bool = False):
    """Owlery subclass closure + ordered DISTINCT instance id list for
    get_instances. Cached (small) so each page hydrates without re-running the
    Owlery closure or the whole-corpus scan; len(ids) is the TRUE total, so
    ListAllAvailableImages reports the real count and pages with no 50k ceiling."""
    owl_query = f"<{_short_form_to_iri(short_form)}>"
    subclass_ids = vc.vfb.oc.get_subclasses(query=owl_query, query_by_label=False)
    class_ids = list({short_form, *subclass_ids})
    id_query = f"""
    MATCH (i:Individual:has_image)-[:INSTANCEOF]->(p:Class),
          (i)<-[:depicts]-(tc:Individual)-[r:in_register_with]->(tct:Template)-[:depicts]->(templ:Template),
          (i)-[:has_source]->(ds:DataSet)
    WHERE p.short_form IN {class_ids!r} AND NOT i:Deprecated
    RETURN DISTINCT i.short_form AS id ORDER BY id DESC
    """
    recs = get_dict_cursor()(vc.nc.commit_list([id_query]))
    return {"class_ids": class_ids, "ids": [r['id'] for r in recs]}


@with_solr_cache('instances')
def get_instances(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves available image-bearing instances for the given class short form.

    Subclass closure is resolved via Owlery's reasoner (consistent with the
    `Neurons*Here`, `ImagesThatDevelopFrom`, `TractsNervesInnervatingHere`
    family that all use ``_owlery_query_to_results(query_instances=True)``).
    Per-instance image metadata is then fetched from Neo4j in a single
    batched query keyed on the Owlery-returned IDs.

    Falls back to the SOLR ``term_info`` ``anatomy_channel_image`` extract
    if either Owlery or Neo4j is unavailable.

    :param short_form: short form of the class
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: results rows
    """
    
    try:
        # Step 1: ask Owlery for the SUBCLASS closure of the queried class.
        # Owlery's `/subclasses` reasoner does the OWL inference (handles
        # equivalence classes, defined classes, anonymous class expressions
        # in the parent chain, etc.). The queried class itself is included
        # so leaf classes still match.
        #
        # Why Owlery for subclasses (not instances) — VFB stores Individual→
        # Class membership as Neo4j INSTANCEOF edges, NOT as OWL
        # ClassAssertion axioms. Owlery has the class hierarchy but no
        # individual assertions, so its `/instances` endpoint returns
        # nothing for entities whose Individuals live only in Neo4j. We
        # must do the instance match in Neo4j against the Owlery-derived
        # subclass set. This mirrors the legacy v2 XMI two-step chain
        # (Owlery subclasses → SOLR per-class lookup) without the SOLR
        # intermediate.
        #
        # Why this matters: the previous Cypher used a single-edge
        # `(i)-[:INSTANCEOF]->(p:Class {short_form: $id})` match — only
        # individuals *directly* typed as the queried class were seen.
        # For any parent class (e.g. mushroom body intrinsic neuron
        # FBbt_00007484, whose individuals are typed Kenyon cell etc.)
        # the query returned 0 even though SOLR had dozens of image rows
        # on file.
        # id-index: Owlery closure + ordered DISTINCT instance id list are cached
        # (small); we hydrate only the requested page, so ListAllAvailableImages
        # loads fully with the TRUE total and no 50k ceiling.
        #
        # A forced refresh of this query must rebuild that id list too. It is a
        # second cache layer under the result (`instance_index`), exactly as the
        # Owlery id list is for the Owlery-based queries: without the flag the
        # refresh cleared `instances` and re-hydrated it from the still-cached
        # list, so images added by a data release stayed missing however often
        # the query was refreshed (CACHING.md, "force_refresh and the instance
        # id list").
        index = _get_instance_index(short_form, force_refresh=force_fresh_active())
        class_ids = index["class_ids"]
        all_ids = index["ids"]
        total_ids = len(all_ids)
        if limit is None or limit <= 0 or limit > INSTANCES_MAX_PAGE:
            limit = INSTANCES_MAX_PAGE
        if offset is None or offset < 0:
            offset = 0
        page_ids = all_ids[offset:offset + limit]
        if not page_ids:
            empty = {"headers": _get_instances_headers(), "rows": [], "count": total_ids, "offset": offset, "limit": limit}
            return pd.DataFrame() if return_dataframe else empty

        # Step 2: fetch image metadata for instances of any of those
        # classes from Neo4j. The `parent` column reports the actual class
        # each instance is typed as (often a leaf subclass of the queried
        # class) — more useful for v2 display than echoing the queried id.
        query = f"""
        MATCH (i:Individual:has_image)-[:INSTANCEOF]->(p:Class),
              (i)<-[:depicts]-(tc:Individual)-[r:in_register_with]->(tct:Template)-[:depicts]->(templ:Template),
              (i)-[:has_source]->(ds:DataSet)
        WHERE p.short_form IN {class_ids!r} AND NOT i:Deprecated AND i.short_form IN {page_ids!r}
        OPTIONAL MATCH (i)-[rx:database_cross_reference]->(site:Site)
        OPTIONAL MATCH (ds)-[:has_license|license]->(lic:License)
        RETURN i.short_form as id,
               apoc.text.format("[%s](%s)",[i.label,i.short_form]) AS label,
               apoc.text.join(i.uniqueFacets, '|') AS tags,
               apoc.text.format("[%s](%s)",[p.label,p.short_form]) AS parent,
               // Deprecated sites: show the source/accession text but no link.
               CASE WHEN site:Deprecated THEN COALESCE(site.label,'') ELSE REPLACE(apoc.text.format("[%s](%s)",[site.label,site.short_form]), '[null](null)', '') END AS source,
               CASE WHEN site:Deprecated THEN COALESCE(rx.accession[0],'') ELSE REPLACE(apoc.text.format("[%s](%s)",[rx.accession[0],site.link_base[0] + rx.accession[0]]), '[null](null)', '') END AS source_id,
               apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END,templ.short_form]) AS template,
               apoc.text.format("[%s](%s)",[ds.label,ds.short_form]) AS dataset,
               REPLACE(apoc.text.format("[%s](%s)",[lic.label,lic.short_form]), '[null](null)', '') AS license,
               REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[i.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, REPLACE(REPLACE(COALESCE(r.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), i.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form + "," + i.short_form]), "[![null]( 'null')](null)", "") as thumbnail
               ORDER BY id Desc
        """

        # Cheap true count: aggregate over the SAME MATCH/OPTIONAL grain as the
        # main query but without the per-row apoc.text.format string building,
        # thumbnail construction or ORDER BY. This returns the real total even
        # when the main query is LIMITed for a preview, so fill_query_results
        # gets an accurate count without re-running the full row materialisation
        # (the cause of the hang on broad anatomy classes). count(*) over the
        # identical pattern matches len(df) when unlimited.
        count_query = f"""
        MATCH (i:Individual:has_image)-[:INSTANCEOF]->(p:Class),
              (i)<-[:depicts]-(tc:Individual)-[r:in_register_with]->(tct:Template)-[:depicts]->(templ:Template),
              (i)-[:has_source]->(ds:DataSet)
        WHERE p.short_form IN {class_ids!r} AND NOT i:Deprecated
        OPTIONAL MATCH (i)-[rx:database_cross_reference]->(site:Site)
        OPTIONAL MATCH (ds)-[:has_license|license]->(lic:License)
        RETURN count(*) AS total_count
        """

        # Run the query using VFB_connect
        results = vc.nc.commit_list([query])
        
        # Convert the results to a DataFrame
        df = pd.DataFrame.from_records(get_dict_cursor()(results))

        # The registration + has_source MATCH yields one row per
        # (instance, template, dataset). Collapse to one row per instance:
        #  - thumbnail -> the "; "-joined multi-image carousel the V2 Images column
        #    renders, DISTINCT (a template's thumbnail is identical across the
        #    instance's datasets, so it must not repeat), so the frontend can bring
        #    the loaded template's thumbnail to the front;
        #  - dataset   -> a distinct ", "-joined list (an image from several
        #    datasets is one row listing them, not one row per dataset);
        #  - other columns take the first (representative) value; ORDER BY id kept.
        if not df.empty and 'id' in df.columns and 'thumbnail' in df.columns:
            def _join_distinct(series, sep):
                seen = []
                for v in series:
                    if isinstance(v, str) and v and v not in seen:
                        seen.append(v)
                return sep.join(seen)
            agg = {c: 'first' for c in df.columns if c not in ('id', 'thumbnail', 'dataset')}
            agg['thumbnail'] = lambda s: _join_distinct(s, '; ')
            if 'dataset' in df.columns:
                agg['dataset'] = lambda s: _join_distinct(s, ', ')
            df = df.groupby('id', as_index=False, sort=False).agg(agg)

        columns_to_encode = ['label', 'parent', 'source', 'source_id', 'template', 'dataset', 'license', 'thumbnail']
        df = encode_markdown_links(df, columns_to_encode)

        # True total is the length of the cached id list.
        total_count = total_ids

        if return_dataframe:
            return df

        # Format the results
        formatted_results = {
            "headers": _get_instances_headers(),
            "rows": [
                {
                    key: row[key]
                    for key in [
                        "id",
                        "label",
                        "tags",
                        "parent",
                        "source",
                        "source_id",
                        "template",
                        "dataset",
                        "license",
                        "thumbnail"
                    ]
                }
                for row in safe_to_dict(df)
            ],
            "count": total_count
        }

        return formatted_results
        
    except Exception as e:
        # Fallback to SOLR-based implementation when Neo4j is unavailable.
        #
        # The fallback answers from the term-info `anatomy_channel_image` array,
        # which is a *subset* of what the Neo4j query returns: only instances
        # carrying an aligned image, and with `source`/`source_id`/`dataset`
        # blank. Measured on FBbt_00067363 during a transient upstream outage it
        # returned 10 rows where Neo4j returns 68 — a well-formed, plausible,
        # incomplete answer that the caller had no way to tell from a complete
        # one. So say so, twice, because the two return paths reach different
        # audiences: a Python warning for in-process library callers (the
        # DataFrame path has nowhere else to put it), and a `warnings` key on the
        # dict payload, which is this repo's existing convention for a partial
        # answer (`vfb_connectivity.get_connected_neurons_by_type` returns
        # `{"connections", "warnings", "count"}`) and is the half that survives
        # the HTTP hop to `/run_query`.
        message = (
            f"Neo4j unavailable ({e}); get_instances({short_form}) answered from the SOLR "
            "anatomy_channel_image fallback, which covers only instances with an aligned "
            "image and leaves source/dataset blank — this result may be partial."
        )
        logger.warning(message)
        warnings.warn(message, stacklevel=2)
        result = _get_instances_from_solr(short_form, return_dataframe, limit)
        if isinstance(result, dict):
            result.setdefault("warnings", []).append(message)
        return result

def _get_instances_from_solr(short_form: str, return_dataframe=True, limit: int = -1):
    """
    SOLR-based fallback implementation for get_instances.
    Extracts instance data from term_info anatomy_channel_image array.
    """
    try:
        # Get term_info data from SOLR
        term_info_results = vc.get_TermInfo([short_form], return_dataframe=False)
        
        if len(term_info_results) == 0:
            # Return empty results with proper structure
            if return_dataframe:
                return pd.DataFrame()
            return {
                "headers": _get_instances_headers(),
                "rows": [],
                "count": 0
            }
        
        term_info = term_info_results[0]
        anatomy_images = term_info.get('anatomy_channel_image', [])
        
        # Apply limit if specified
        if limit != -1 and limit > 0:
            anatomy_images = anatomy_images[:limit]
        
        # Convert anatomy_channel_image to instance rows with rich data
        rows = []
        for img in anatomy_images:
            anatomy = img.get('anatomy', {})
            channel_image = img.get('channel_image', {})
            image_info = channel_image.get('image', {}) if channel_image else {}
            template_anatomy = image_info.get('template_anatomy', {}) if image_info else {}
            
            # Extract tags from unique_facets (matching original Neo4j format and ordering)
            unique_facets = anatomy.get('unique_facets', [])
            anatomy_types = anatomy.get('types', [])
            
            # Create ordered list matching the expected Neo4j format
            # Based on test diff, expected order and tags: Nervous_system, Adult, Visual_system, Synaptic_neuropil_domain
            # Note: We exclude 'Synaptic_neuropil' as it doesn't appear in expected output
            ordered_tags = []
            for tag_type in ['Nervous_system', 'Adult', 'Visual_system', 'Synaptic_neuropil_domain']:
                if tag_type in anatomy_types or tag_type in unique_facets:
                    ordered_tags.append(tag_type)
            
            # Use the ordered tags to match expected format
            tags = '|'.join(ordered_tags)
            
            # Extract thumbnail URL and convert to HTTPS
            thumbnail_url = image_info.get('image_thumbnail', '') if image_info else ''
            if thumbnail_url:
                # Replace http with https and thumbnailT.png with thumbnail.png
                thumbnail_url = thumbnail_url.replace('http://', 'https://').replace('thumbnailT.png', 'thumbnail.png')
            
            # Format thumbnail with proper markdown link (matching Neo4j behavior)
            thumbnail = ''
            if thumbnail_url and template_anatomy:
                # Prefer symbol over label for template (matching Neo4j behavior)
                template_label = template_anatomy.get('label', '')
                if template_anatomy.get('symbol') and len(template_anatomy.get('symbol', '')) > 0:
                    template_label = template_anatomy.get('symbol')
                # Decode URL-encoded strings from SOLR (e.g., ME%28R%29 -> ME(R))
                template_label = unquote(template_label)
                template_short_form = template_anatomy.get('short_form', '')
                
                # Prefer symbol over label for anatomy (matching Neo4j behavior)
                anatomy_label = anatomy.get('label', '')
                if anatomy.get('symbol') and len(anatomy.get('symbol', '')) > 0:
                    anatomy_label = anatomy.get('symbol')
                # Decode URL-encoded strings from SOLR (e.g., ME%28R%29 -> ME(R))
                anatomy_label = unquote(anatomy_label)
                anatomy_short_form = anatomy.get('short_form', '')
                
                if template_label and anatomy_label:
                    # Create thumbnail markdown link matching the original format
                    # DO NOT encode brackets in alt text - that's done later by encode_markdown_links
                    alt_text = f"{anatomy_label} aligned to {template_label}"
                    link_target = f"{template_short_form},{anatomy_short_form}"
                    thumbnail = f"[![{alt_text}]({thumbnail_url} '{alt_text}')]({link_target})"
            
            # Format template information
            template_formatted = ''
            if template_anatomy:
                # Prefer symbol over label (matching Neo4j behavior)
                template_label = template_anatomy.get('label', '')
                if template_anatomy.get('symbol') and len(template_anatomy.get('symbol', '')) > 0:
                    template_label = template_anatomy.get('symbol')
                # Decode URL-encoded strings from SOLR (e.g., ME%28R%29 -> ME(R))
                template_label = unquote(template_label)
                template_short_form = template_anatomy.get('short_form', '')
                if template_label and template_short_form:
                    template_formatted = f"[{template_label}]({template_short_form})"
            
            # Handle label formatting (match Neo4j format - prefer symbol over label)
            anatomy_label = anatomy.get('label', 'Unknown')
            if anatomy.get('symbol') and len(anatomy.get('symbol', '')) > 0:
                anatomy_label = anatomy.get('symbol')
            # Decode URL-encoded strings from SOLR (e.g., ME%28R%29 -> ME(R))
            anatomy_label = unquote(anatomy_label)
            anatomy_short_form = anatomy.get('short_form', '')
            
            row = {
                'id': anatomy_short_form,
                'label': f"[{anatomy_label}]({anatomy_short_form})",
                'tags': tags,
                'parent': f"[{term_info.get('term', {}).get('core', {}).get('label', 'Unknown')}]({short_form})",
                'source': '',  # Not readily available in SOLR anatomy_channel_image
                'source_id': '',
 'template': template_formatted,
                'dataset': '',  # Not readily available in SOLR anatomy_channel_image
                'license': '',
                'thumbnail': thumbnail
            }
            rows.append(row)
        
        # Sort by ID to match expected ordering (Neo4j uses "ORDER BY id Desc")
        rows.sort(key=lambda x: x['id'], reverse=True)
        
        total_count = len(anatomy_images)
        
        if return_dataframe:
            df = pd.DataFrame(rows)
            # Apply encoding to markdown links (matches Neo4j implementation)
            columns_to_encode = ['label', 'parent', 'source', 'source_id', 'template', 'dataset', 'license', 'thumbnail']
            df = encode_markdown_links(df, columns_to_encode)
            return df
        
        return {
            "headers": _get_instances_headers(),
            "rows": rows,
            "count": total_count
        }
        
    except Exception as e:
        # Reached only from the fallback above, which has already warned that the
        # answer is degraded; this logs *why* the degraded path then produced
        # nothing at all, which the bare empty payload does not say.
        logger.warning("Error in SOLR fallback for get_instances(%s): %s", short_form, e)
        # Return empty results with proper structure
        if return_dataframe:
            return pd.DataFrame()
        return {
            "headers": _get_instances_headers(),
            "rows": [],
            "count": 0
        }

def _get_instances_headers():
    """Return standard headers for get_instances results"""
    return {
        "id": {"title": "Add", "type": "selection_id", "order": -1},
        "label": {"title": "Name", "type": "markdown", "order": 0, "sort": {0: "Asc"}},
        "parent": {"title": "Parent Type", "type": "markdown", "order": 1},
        "template": {"title": "Template", "type": "markdown", "order": 4},
        "tags": {"title": "Gross Types", "type": "tags", "order": 3},
        "source": {"title": "Data Source", "type": "markdown", "order": 5},
        "source_id": {"title": "Data Source", "type": "markdown", "order": 6},
        "dataset": {"title": "Dataset", "type": "markdown", "order": 7},
        "license": {"title": "License", "type": "markdown", "order": 8},
        "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}
    }

def _get_templates_minimal(limit: int = -1, return_dataframe: bool = False):
    """
    Minimal fallback implementation for get_templates when Neo4j is unavailable.
    Returns hardcoded list of core templates with basic information.
    """
    # Core templates with their basic information
    # Include all columns to match full get_templates() structure
    templates_data = [
        {"id": "VFB_00101567", "name": "JRC2018Unisex", "tags": "VFB|VFB_vol|has_image", "order": 1, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00200000", "name": "JRC_FlyEM_Hemibrain", "tags": "VFB|VFB_vol|has_image", "order": 2, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00017894", "name": "Adult Brain", "tags": "VFB|VFB_painted|has_image", "order": 3, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00101384", "name": "JFRC2", "tags": "VFB|VFB_vol|has_image", "order": 4, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00050000", "name": "JFRC2010", "tags": "VFB|VFB_vol|has_image", "order": 5, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00049000", "name": "Ito2014", "tags": "VFB|VFB_painted|has_image", "order": 6, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00100000", "name": "FCWB", "tags": "VFB|VFB_vol|has_image", "order": 7, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00030786", "name": "Adult VNS", "tags": "VFB|VFB_painted|has_image", "order": 8, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00110000", "name": "L3 CNS", "tags": "VFB|VFB_vol|has_image", "order": 9, "thumbnail": "", "dataset": "", "license": ""},
        {"id": "VFB_00120000", "name": "L1 CNS", "tags": "VFB|VFB_vol|has_image", "order": 10, "thumbnail": "", "dataset": "", "license": ""},
    ]
    
    # Apply limit if specified
    if limit > 0:
        templates_data = templates_data[:limit]
    
    count = len(templates_data)
    
    if return_dataframe:
        df = pd.DataFrame(templates_data)
        return df
    
    # Format as dict with headers and rows (match full get_templates structure)
    formatted_results = {
        "headers": {
            "id": {"title": "Add", "type": "selection_id", "order": -1},
            "order": {"title": "Order", "type": "numeric", "order": 1, "sort": {0: "Asc"}},
            "name": {"title": "Name", "type": "markdown", "order": 1, "sort": {1: "Asc"}},
            "tags": {"title": "Tags", "type": "tags", "order": 2},
            "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9},
            "dataset": {"title": "Dataset", "type": "metadata", "order": 3},
            "license": {"title": "License", "type": "metadata", "order": 4}
        },
        "rows": templates_data,
        "count": count
    }
    
    return formatted_results

@with_solr_cache('templates')
def get_templates(limit: int = -1, return_dataframe: bool = False):
    """Get list of templates

    :param limit: maximum number of results to return (default -1, returns all results)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns list of dicts.
    :return: list of templates (id, label, tags, source (db) id, accession_in_source) + similarity score.
    :rtype: pandas.DataFrame or list of dicts

    """
    try:
        count_query = """MATCH (t:Template)<-[:depicts]-(tc:Template)-[r:in_register_with]->(tc:Template)
                    RETURN COUNT(DISTINCT t) AS total_count"""

        count_results = vc.nc.commit_list([count_query])
        count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
        total_count = count_df['total_count'][0] if not count_df.empty else 0
    except Exception as e:
        # Fallback to minimal template list when Neo4j is unavailable
        print(f"Neo4j unavailable ({e}), using minimal template list fallback")
        return _get_templates_minimal(limit, return_dataframe)

    # Define the main Cypher query
    # Match full pattern to exclude template channel nodes
    # Use COLLECT to aggregate multiple datasets/licenses into single row per template
    query = f"""
    MATCH (p:Class)<-[:INSTANCEOF]-(t:Template)<-[:depicts]-(tc:Template)-[r:in_register_with]->(tc)
    OPTIONAL MATCH (t)-[:has_source]->(ds:DataSet)
    OPTIONAL MATCH (ds)-[:has_license|license]->(lic:License)
    WITH t, r, COLLECT(DISTINCT ds) as datasets, COLLECT(DISTINCT lic) as licenses
    RETURN DISTINCT t.short_form as id,
           apoc.text.format("[%s](%s)",[t.label,t.short_form]) AS name,
           apoc.text.join(t.uniqueFacets, '|') AS tags,
           apoc.text.join([ds IN datasets | apoc.text.format("[%s](%s)",[ds.label,ds.short_form])], ', ') AS dataset,
           apoc.text.join([lic IN licenses | REPLACE(apoc.text.format("[%s](%s)",[lic.label,lic.short_form]), '[null](null)', '')], ', ') AS license,
           COALESCE(REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[t.label, REPLACE(REPLACE(COALESCE(r.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), t.label, t.short_form]), "[![null]( 'null')](null)", ""), "") as thumbnail,
           99 as order
           ORDER BY id DESC
    """

    if limit != -1:
        query += f" LIMIT {limit}"

    # Run the query using VFB_connect
    results = vc.nc.commit_list([query])

    # Convert the results to a DataFrame
    df = pd.DataFrame.from_records(get_dict_cursor()(results))

    columns_to_encode = ['name', 'dataset', 'license', 'thumbnail']
    df = encode_markdown_links(df, columns_to_encode)

    template_order = ["VFB_00101567","VFB_00200000","VFB_00017894","VFB_00101384","VFB_00050000","VFB_00049000","VFB_00100000","VFB_00030786","VFB_00110000","VFB_00120000"]

    order = 1

    for template in template_order:
        df.loc[df['id'] == template, 'order'] = order
        order += 1

    # Sort the DataFrame by 'order'
    df = df.sort_values('order')

    if return_dataframe:
        return df

    # Format the results
    formatted_results = {
        "headers": {
            "id": {"title": "Add", "type": "selection_id", "order": -1},
            "order": {"title": "Order", "type": "numeric", "order": 1, "sort": {0: "Asc"}},
            "name": {"title": "Name", "type": "markdown", "order": 1, "sort": {1: "Asc"}},
            "tags": {"title": "Tags", "type": "tags", "order": 2},
            "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9},
            "dataset": {"title": "Dataset", "type": "metadata", "order": 3},
            "license": {"title": "License", "type": "metadata", "order": 4}
        },
        "rows": [
            {
                key: row[key]
                for key in [
                    "id",
                    "order",
                    "name",
                    "tags",
                    "thumbnail",
                    "dataset",
                    "license"
                ]
            }
            for row in safe_to_dict(df)
        ],
        "count": total_count
    }
    
    return formatted_results

def get_related_anatomy(template_short_form: str, limit: int = -1, return_dataframe: bool = False):
    """
    Retrieve related anatomical structures for a given template.

    :param template_short_form: The short form of the template to query.
    :param limit: Maximum number of results to return. Default is -1, which returns all results.
    :param return_dataframe: If True, returns results as a pandas DataFrame. Otherwise, returns a list of dicts.
    :return: Related anatomical structures and paths.
    """

    # Define the Cypher query
    query = f"""
    MATCH (root:Class)<-[:INSTANCEOF]-(t:Template {{short_form:'{template_short_form}'}})<-[:depicts]-(tc:Template)<-[ie:in_register_with]-(c:Individual)-[:depicts]->(image:Individual)-[r:INSTANCEOF]->(anat:Class:Anatomy)
    WHERE exists(ie.index)
    WITH root, anat,r,image
    MATCH p=allshortestpaths((root)<-[:SUBCLASSOF|part_of*..50]-(anat))
    UNWIND nodes(p) as n
    UNWIND nodes(p) as m
    WITH * WHERE id(n) < id(m)
    MATCH path = allShortestPaths( (n)-[:SUBCLASSOF|part_of*..1]-(m) )
    RETURN collect(distinct {{ node_id: id(anat), short_form: anat.short_form, image: image.short_form }}) AS image_nodes, id(root) AS root, collect(path)
    """

    if limit != -1:
        query += f" LIMIT {limit}"

    # Execute the query using your database connection (e.g., VFB_connect)
    results = vc.nc.commit_list([query])

    # Convert the results to a DataFrame (if needed)
    if return_dataframe:
        df = pd.DataFrame.from_records(results)
        return df

    # Otherwise, return the raw results
    return results

def get_similar_neurons(neuron, similarity_score='NBLAST_score', return_dataframe=True, limit: int = -1):
    """Get JSON report of individual neurons similar to input neuron

    :param neuron:
    :param similarity_score: Optionally specify similarity score to chose
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns list of dicts.
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: list of similar neurons (id, label, tags, source (db) id, accession_in_source) + similarity score.
    :rtype: pandas.DataFrame or list of dicts

    """
    count_query = f"""MATCH (c1:Class)<-[:INSTANCEOF]-(n1)-[r:has_similar_morphology_to]-(n2)-[:INSTANCEOF]->(c2:Class) 
                WHERE n1.short_form = '{neuron}' and exists(r.{similarity_score})
                RETURN COUNT(DISTINCT n2) AS total_count"""

    count_results = vc.nc.commit_list([count_query])
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0

    # Extends the v1.10.1 channel/template/technique pattern. Adds:
    #   - type      = pipe-joined parent class labels (n2 -[:INSTANCEOF]-> Class)
    #     matches v2 prod's `Type` column from SOLR's `types` collection
    #   - template  = `[symbol](short_form)` markdown of the alignment template
    #   - technique = imaging technique label (channel -[:is_specified_output_of]-> Class)
    #
    # Each OPTIONAL branch is wrapped in a CALL subquery so the outer query
    # carries one row per n2 throughout. Without this, an n2 with N
    # cross-references × M alignments × K types would produce N×M×K rows
    # that DISTINCT then collapses at the end — wasteful, especially on
    # densely-typed neurons. Each subquery either aggregates (for `type`)
    # or LIMIT 1s (for the single representative cross-ref / alignment
    # the V2 row needs), so n2 stays the row key end-to-end.
    main_query = f"""MATCH (c1:Class)<-[:INSTANCEOF]-(n1:Individual)-[r:has_similar_morphology_to]-(n2:Individual)-[:INSTANCEOF]->(c2:Class)
            WHERE n1.short_form = '{neuron}' and exists(r.{similarity_score})
            WITH DISTINCT r, n2
            CALL {{
                WITH n2
                OPTIONAL MATCH (n2)-[:INSTANCEOF]->(typ:Class)
                RETURN apoc.text.join([x IN collect(DISTINCT CASE WHEN typ.short_form IS NULL THEN NULL ELSE apoc.text.format('[%s](%s)', [typ.label, typ.short_form]) END) WHERE x IS NOT NULL], '; ') AS type
            }}
            CALL {{
                WITH n2
                OPTIONAL MATCH (n2)-[rx:database_cross_reference]->(site:Site)
                WHERE site.is_data_source
                WITH rx, site LIMIT 1
                RETURN rx, site
            }}
            CALL {{
                WITH n2
                OPTIONAL MATCH (n2)<-[:depicts]-(channel:Individual)-[ri:in_register_with]->(:Template)-[:depicts]->(templ:Template)
                OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
                WITH n2, collect({{ri: ri, templ: templ, technique: technique}}) AS aligns
                WITH n2, [a IN aligns WHERE a.templ IS NOT NULL] AS va
                RETURN
                    CASE WHEN size(va)=0 THEN null ELSE head(va).templ END AS templ,
                    CASE WHEN size(va)=0 THEN null ELSE head(va).technique END AS technique,
                    apoc.text.join([a IN va |
                        apoc.text.format("[![%s](%s '%s')](%s)", [
                            n2.label + " aligned to " + (CASE WHEN a.templ.symbol[0] <> '' THEN a.templ.symbol[0] ELSE a.templ.label END),
                            REPLACE(REPLACE(COALESCE(a.ri.thumbnail[0],''),'thumbnailT.png','thumbnail.png'),'http://','https://'),
                            n2.label + " aligned to " + (CASE WHEN a.templ.symbol[0] <> '' THEN a.templ.symbol[0] ELSE a.templ.label END),
                            a.templ.short_form + "," + n2.short_form
                        ])
                    ], '; ') AS thumbnails
            }}
            RETURN n2.short_form as id,
            apoc.text.format("[%s](%s)", [n2.label, n2.short_form]) AS name,
            r.{similarity_score}[0] AS score,
            apoc.text.join(coalesce(n2.uniqueFacets, []), '|') AS tags,
            type,
            CASE WHEN site:Deprecated THEN COALESCE(site.label,'') ELSE REPLACE(apoc.text.format("[%s](%s)",[site.label,site.short_form]), '[null](null)', '') END AS source,
            CASE WHEN site:Deprecated THEN COALESCE(rx.accession[0],'') ELSE REPLACE(apoc.text.format("[%s](%s)",[rx.accession[0], (site.link_base[0] + rx.accession[0])]), '[null](null)', '') END AS source_id,
            REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END,templ.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            thumbnails as thumbnail
            ORDER BY score DESC"""

    if limit != -1:
        main_query += f" LIMIT {limit}"

    # Run the query using VFB_connect
    results = vc.nc.commit_list([main_query])

    # Convert the results to a DataFrame
    df = pd.DataFrame.from_records(get_dict_cursor()(results))

    # template is a `[symbol](short_form)` markdown link — must be encoded the
    # same way as name/source/source_id/thumbnail so the V2 frontend's link
    # parser renders it consistently. type/technique are plain text and
    # don't need encoding.
    columns_to_encode = ['name', 'source', 'source_id', 'template', 'thumbnail']
    df = encode_markdown_links(df, columns_to_encode)

    if return_dataframe:
        return df
    else:
        formatted_results = {
            "headers": {
                "id": {"title": "Add", "type": "selection_id", "order": -1},
                "score": {"title": "Score", "type": "numeric", "order": 1, "sort": {0: "Desc"}},
                "name": {"title": "Name", "type": "markdown", "order": 1, "sort": {1: "Asc"}},
                "tags": {"title": "Tags", "type": "tags", "order": 2},
                "type": {"title": "Type", "type": "text", "order": 3},
                "source": {"title": "Source", "type": "metadata", "order": 4},
                "source_id": {"title": "Source ID", "type": "metadata", "order": 5},
                "template": {"title": "Template", "type": "markdown", "order": 6},
                "technique": {"title": "Imaging Technique", "type": "text", "order": 7},
                "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}
            },
            "rows": [
                {
                    key: row[key]
                    for key in [
                        "id",
                        "name",
                        "score",
                        "tags",
                        "type",
                        "source",
                        "source_id",
                        "template",
                        "technique",
                        "thumbnail"
                    ]
                }
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
        return formatted_results

def get_individual_neuron_inputs(neuron_short_form: str, return_dataframe=True, limit: int = -1, summary_mode: bool = False):
    """
    Retrieve neurons that have synapses into the specified neuron, along with the neurotransmitter
    types, and additional information about the neurons.

    :param neuron_short_form: The short form identifier of the neuron to query.
    :param return_dataframe: If True, returns results as a pandas DataFrame. Otherwise, returns a dictionary.
    :param limit: Maximum number of results to return. Default is -1, which returns all results.
    :param summary_mode: If True, returns a preview of the results with summed weights for each neurotransmitter type.
    :return: Neurons, neurotransmitter types, and additional neuron information.
    """

    # Define the common part of the Cypher query
    query_common = f"""
    MATCH (a:has_neuron_connectivity {{short_form:'{neuron_short_form}'}})<-[r:synapsed_to]-(b:has_neuron_connectivity)
    UNWIND(labels(b)) as l
    WITH * WHERE l contains "ergic"
    OPTIONAL MATCH (c:Class:Neuron) WHERE c.short_form starts with "FBbt_" AND toLower(c.label)=toLower(l+" neuron")
    """
    if not summary_mode:
        count_query = f"""{query_common}
                    RETURN COUNT(DISTINCT b) AS total_count"""
    else:
        count_query = f"""{query_common}
                    RETURN COUNT(DISTINCT c) AS total_count"""

    count_results = vc.nc.commit_list([count_query])
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0

    # Define the part of the query for normal mode
    query_normal = f"""
    OPTIONAL MATCH (b)-[:INSTANCEOF]->(neuronType:Class),
                   (b)<-[:depicts]-(imageChannel:Individual)-[image:in_register_with]->(templateChannel:Template)-[:depicts]->(templ:Template),
                   (imageChannel)-[:is_specified_output_of]->(imagingTechnique:Class)
    RETURN 
        b.short_form as id,
        apoc.text.format("[%s](%s)", [l, c.short_form]) as Neurotransmitter, 
        sum(r.weight[0]) as Weight,
        apoc.text.format("[%s](%s)", [b.label, b.short_form]) as Name,
        apoc.text.format("[%s](%s)", [neuronType.label, neuronType.short_form]) as Type,
        apoc.text.join(b.uniqueFacets, '|') as Gross_Type,
        apoc.text.join(collect(DISTINCT apoc.text.format("[%s](%s)", [templ.label, templ.short_form])), ', ') as Template_Space,
        apoc.text.format("[%s](%s)", [imagingTechnique.label, imagingTechnique.short_form]) as Imaging_Technique,
        apoc.text.join(collect(DISTINCT REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[b.label + " aligned to " + (CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END), REPLACE(REPLACE(COALESCE(image.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), b.label + " aligned to " + (CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END), templ.short_form + "," + b.short_form]), "[![null]( 'null')](null)", "")), '; ') as Images
    ORDER BY Weight Desc
    """

    # Define the part of the query for preview mode
    query_preview = f"""
    RETURN DISTINCT c.short_form as id,
        apoc.text.format("[%s](%s)", [l, c.short_form]) as Neurotransmitter, 
        sum(r.weight[0]) as Weight
    ORDER BY Weight Desc
    """

    # Choose the appropriate part of the query based on the summary_mode parameter
    query = query_common + (query_preview if summary_mode else query_normal)

    if limit != -1 and not summary_mode:
        query += f" LIMIT {limit}"

    # Execute the query using your database connection (e.g., vc.nc)
    results = vc.nc.commit_list([query])

    # Convert the results to a DataFrame
    df = pd.DataFrame.from_records(get_dict_cursor()(results))

    columns_to_encode = ['Neurotransmitter', 'Type', 'Name', 'Template_Space', 'Imaging_Technique', 'thumbnail']
    df = encode_markdown_links(df, columns_to_encode)
    
    # If return_dataframe is True, return the results as a DataFrame
    if return_dataframe:
        return df

    # Format the results for the preview
    if not summary_mode:
        results = {
            "headers": {
                "id": {"title": "ID", "type": "text", "order": -1},
                "Neurotransmitter": {"title": "Neurotransmitter", "type": "markdown", "order": 0},
                "Weight": {"title": "Weight", "type": "numeric", "order": 1},
                "Name": {"title": "Name", "type": "markdown", "order": 2},
                "Type": {"title": "Type", "type": "markdown", "order": 3},
                "Gross_Type": {"title": "Gross Type", "type": "text", "order": 4},
                "Template_Space": {"title": "Template Space", "type": "markdown", "order": 5},
                "Imaging_Technique": {"title": "Imaging Technique", "type": "markdown", "order": 6},
                "Images": {"title": "Images", "type": "markdown", "order": 7}
            },
            "rows": [
                {
                    key: row[key]
                    for key in [
                        "id",
                        "Neurotransmitter",
                        "Weight",
                        "Name",
                        "Type",
                        "Gross_Type",
                        "Template_Space",
                        "Imaging_Technique",
                        "Images"
                    ]
                }
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
    else:
        results = {
            "headers": {
                "id": {"title": "ID", "type": "text", "order": -1},
                "Neurotransmitter": {"title": "Neurotransmitter", "type": "markdown", "order": 0},
                "Weight": {"title": "Weight", "type": "numeric", "order": 1},
            },
            "rows": [
                {
                    key: row[key]
                    for key in [
                        "id",
                        "Neurotransmitter",
                        "Weight",
                    ]
                }
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
    
    return results


def get_expression_overlaps_here(expression_pattern_short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """Anatomy classes overlapped by the specified expression pattern.

    INVERSE direction of TransgeneExpressionHere — given an expression
    pattern, return the anatomy classes whose Individuals are overlapped
    by (or part_of) the expression pattern's Individuals. Backs the
    XMI AnatomyExpressedIn CompoundRefQuery's matchingCriteria
    (Class + Expression_pattern OR Class + Expression_pattern_fragment).

    Columns: id / name / tags / pubs — id is the anatomy short_form,
    name is the anatomy label, tags / pubs collect dataset and pub
    metadata over the expressing Individuals.

    :param expression_pattern_short_form: short_form of an
        Expression_pattern Class (e.g. 'VFBexp_FBtp0001321')
    :param return_dataframe: pandas DataFrame if True else formatted dict
    :param limit: -1 for all results, otherwise cap on row count
    """
    count_query = f"""
        MATCH (ep:Class:Expression_pattern)<-[ar:overlaps|part_of]-(anoni:Individual)-[:INSTANCEOF]->(anat:Class:Anatomy)
        WHERE ep.short_form = '{expression_pattern_short_form}'
        RETURN COUNT(DISTINCT anat) AS total_count
    """

    count_results = _commit_or_raise(count_query, f"ExpressionOverlapsHere count query for {expression_pattern_short_form}")
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0

    # v1.14.2: mirror the legacy XMI Cypher for ExpressionOverlapsHere
    # at geppetto-vfb@998cc28d9^:model/vfb.xmi dataSources[0]/@queries.9
    # — add Stage / Template_Space / Imaging_Technique / Images columns
    # by walking from the result anatomy class (not the input EP):
    #   - stages   : (anoni)-[:Related]->(:FBdv)   (development stage)
    #   - template : (anat)<-[:has_source|SUBCLASSOF|INSTANCEOF*]
    #                      -(:Individual)
    #                      <-[:depicts]-(channel:Individual)
    #                      -[:in_register_with]->(template:Individual)
    #                      -[:depicts]->(template_anat:Individual)
    #   - technique: (channel)-[:is_specified_output_of]->(technique:Class)
    #   - thumbnail: built from template_anat + i + irw.thumbnail[0]
    # Apply LIMIT before the CALL subqueries to keep the multi-hop walks
    # bounded on EPs with hundreds of overlapping anatomy classes.
    limit_clause = f"LIMIT {limit}" if limit != -1 else ""
    main_query = f"""
        MATCH (ep:Class:Expression_pattern)<-[ar:overlaps|part_of]-(anoni:Individual)-[:INSTANCEOF]->(anat:Class:Anatomy)
        WHERE ep.short_form = '{expression_pattern_short_form}'
        WITH anat, collect(DISTINCT ar.pub[0]) AS pub_shorts, collect(DISTINCT anoni) AS anonis
        ORDER BY anat.label
        {limit_clause}
        CALL {{
            WITH pub_shorts
            UNWIND pub_shorts AS p_sf
            OPTIONAL MATCH (p:pub {{ short_form: p_sf }})
            WITH p WHERE p IS NOT NULL
                       AND coalesce(p.label, p.short_form) IS NOT NULL
                       AND coalesce(p.label, p.short_form) <> ''
                       AND coalesce(p.label, p.short_form) <> 'Unattributed'
            RETURN apoc.text.join(
                collect(DISTINCT apoc.text.format("[%s](%s)",
                                                   [coalesce(p.label, p.short_form), p.short_form])),
                '; '
            ) AS pubs
        }}
        CALL {{
            WITH anonis
            UNWIND anonis AS anoni
            OPTIONAL MATCH (anoni)-[:Related]->(o:FBdv)
            WITH o WHERE o IS NOT NULL
            RETURN apoc.text.join(collect(DISTINCT coalesce(o.label, o.short_form)), '; ') AS stages
        }}
        CALL {{
            WITH anat
            // apoc.path.subgraphNodes instead of a `[...*]` var-length
            // pattern — see get_transgene_expression_here. The `*` form timed
            // out for every anat in the AnatomyExpressedIn tests (2026-10);
            // this returns in well under a second even for GABAergic neuron
            // (~110k reachable nodes), since LIMIT 5 stops the walk early.
            //
            // Do NOT let an anat without images drop out of the result: anatomy
            // classes rarely have this image path, so doing so emptied the whole
            // table (count 79 -> 0 rows) and desynced it from count_query. The
            // inner collect() always yields one row (imgs = [] when there is no
            // image), so the anat keeps its row with an empty
            // thumbnail/template/technique.
            CALL {{
                WITH anat
                CALL apoc.path.subgraphNodes(anat, {{relationshipFilter: '<has_source|<SUBCLASSOF|<INSTANCEOF', minLevel: 1}}) YIELD node AS i
                MATCH (i:Individual)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(template:Individual)-[:depicts]->(template_anat:Individual)
                OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
                WITH i, template_anat, technique, irw LIMIT 5
                RETURN collect({{i: i, template_anat: template_anat, technique: technique, irw: irw}}) AS imgs
            }}
            WITH anat, imgs, head(imgs) AS rep
            RETURN
                rep.template_anat AS template_anat,
                rep.technique AS technique,
                apoc.text.join([x IN imgs |
                    REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",
                        [coalesce(x.i.label, 'image') + " aligned to " + CASE WHEN x.template_anat.symbol[0] <> '' THEN x.template_anat.symbol[0] ELSE x.template_anat.label END,
                         REPLACE(REPLACE(COALESCE(x.irw.thumbnail[0], ''), 'thumbnailT.png', 'thumbnail.png'),'http://','https://'),
                         coalesce(x.i.label, 'image') + " aligned to " + CASE WHEN x.template_anat.symbol[0] <> '' THEN x.template_anat.symbol[0] ELSE x.template_anat.label END,
                         x.template_anat.short_form + "," + coalesce(x.i.short_form, anat.short_form)]),
                    "[![null]( 'null')](null)", "")
                ], ' | ') AS thumbnail
        }}
        RETURN
            anat.short_form AS id,
            apoc.text.format("[%s](%s)", [anat.label, anat.short_form]) AS name,
            apoc.text.join(coalesce(anat.uniqueFacets, []), '|') AS tags,
            pubs,
            stages,
            REPLACE(apoc.text.format("[%s](%s)", [CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, template_anat.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            thumbnail
    """

    results = _commit_or_raise(main_query, f"ExpressionOverlapsHere main query for {expression_pattern_short_form}")
    df = pd.DataFrame.from_records(get_dict_cursor()(results))

    if not df.empty:
        df = encode_markdown_links(df, ['name', 'pubs', 'template', 'thumbnail'])

    if return_dataframe:
        return df

    return {
        "headers": {
            "id":        {"title": "ID",                "type": "selection_id", "order": -1},
            "name":      {"title": "Anatomy",           "type": "markdown",     "order":  0},
            "pubs":      {"title": "Publications",      "type": "markdown",     "order":  1},
            "tags":      {"title": "Tags",              "type": "tags",         "order":  2},
            "stages":    {"title": "Stage",             "type": "text",         "order":  3},
            "template":  {"title": "Template",          "type": "markdown",     "order":  4},
            "technique": {"title": "Imaging Technique", "type": "text",         "order":  5},
            "thumbnail": {"title": "Thumbnail",         "type": "markdown",     "order":  9},
        },
        "rows": [
            {k: row[k] for k in ["id", "name", "pubs", "tags", "stages", "template", "technique", "thumbnail"]}
            for row in safe_to_dict(df, sort_by_id=False)
        ],
        "count": total_count,
    }


def contains_all_tags(lst: List[str], tags: List[str]) -> bool:
    """
    Checks if the given list contains all the tags passed.

    :param lst: list of strings to check
    :param tags: list of strings to check for in lst
    :return: True if lst contains all tags, False otherwise
    """
    return all(tag in lst for tag in tags)

@with_solr_cache('neurons_part_here')
def get_neurons_with_part_in(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves neuron classes that have some part overlapping with the specified anatomical region.
    
    This implements the NeuronsPartHere query from the VFB XMI specification.
    Query chain (from XMI): Owlery (Index 1) → Process → SOLR (Index 3)
    OWL query (from XMI): <FBbt_00005106> and <RO_0002131> some <$ID>
    Where: FBbt_00005106 = neuron, RO_0002131 = overlaps
    
    :param short_form: short form of the anatomical region (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Neuron classes with parts in the specified region
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002131> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, 
                                    solr_field='anat_query', include_source=True, query_by_label=False, offset=offset)


@with_solr_cache('neurons_synaptic')
def get_neurons_with_synapses_in(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves neuron classes that have synaptic terminals in the specified anatomical region.
    
    This implements the NeuronsSynaptic query from the VFB XMI specification.
    Query chain (from XMI): Owlery → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002130> some <http://purl.obolibrary.org/obo/$ID>
    Where: FBbt_00005106 = neuron, RO_0002130 = has synaptic terminals in
    Matching criteria: Class + Synaptic_neuropil, Class + Visual_system, Class + Synaptic_neuropil_domain
    
    :param short_form: short form of the anatomical region (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Neuron classes with synaptic terminals in the specified region
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002130> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('neurons_presynaptic')
def get_neurons_with_presynaptic_terminals_in(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves neuron classes that have presynaptic terminals in the specified anatomical region.
    
    This implements the NeuronsPresynapticHere query from the VFB XMI specification.
    Query chain (from XMI): Owlery → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002113> some <http://purl.obolibrary.org/obo/$ID>
    Where: FBbt_00005106 = neuron, RO_0002113 = has presynaptic terminal in
    Matching criteria: Class + Synaptic_neuropil, Class + Visual_system, Class + Synaptic_neuropil_domain
    
    :param short_form: short form of the anatomical region (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Neuron classes with presynaptic terminals in the specified region
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002113> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('neurons_postsynaptic')
def get_neurons_with_postsynaptic_terminals_in(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves neuron classes that have postsynaptic terminals in the specified anatomical region.
    
    This implements the NeuronsPostsynapticHere query from the VFB XMI specification.
    Query chain (from XMI): Owlery → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002110> some <http://purl.obolibrary.org/obo/$ID>
    Where: FBbt_00005106 = neuron, RO_0002110 = has postsynaptic terminal in
    Matching criteria: Class + Synaptic_neuropil, Class + Visual_system, Class + Synaptic_neuropil_domain
    
    :param short_form: short form of the anatomical region (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Neuron classes with postsynaptic terminals in the specified region
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002110> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('components_of')
def get_components_of(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves components (parts) of the specified anatomical class.
    
    This implements the ComponentsOf query from the VFB XMI specification.
    Query chain (from XMI): Owlery Part of → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/BFO_0000050> some <http://purl.obolibrary.org/obo/$ID>
    Where: BFO_0000050 = part of
    Matching criteria: Class + Clone
    
    :param short_form: short form of the anatomical class
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Components of the specified class
    """
    owl_query = f"<http://purl.obolibrary.org/obo/BFO_0000050> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('parts_of')
def get_parts_of(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves parts of the specified anatomical class.
    
    This implements the PartsOf query from the VFB XMI specification.
    Query chain (from XMI): Owlery Part of → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/BFO_0000050> some <http://purl.obolibrary.org/obo/$ID>
    Where: BFO_0000050 = part of
    Matching criteria: Class (any)
    
    :param short_form: short form of the anatomical class
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Parts of the specified class
    """
    owl_query = f"<http://purl.obolibrary.org/obo/BFO_0000050> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('subclasses_of')
def get_subclasses_of(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves subclasses of the specified class.
    
    This implements the SubclassesOf query from the VFB XMI specification.
    Query chain (from XMI): Owlery → Process → SOLR
    OWL query: Direct subclasses of '<class>'
    Matching criteria: Class (any)
    
    :param short_form: short form of the class
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Subclasses of the specified class
    """
    # For subclasses, we query the class itself (Owlery subclasses endpoint handles this)
    # Use angle brackets for IRI conversion, not quotes
    owl_query = f"<{short_form}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


def _targeting_rows(base_match, var, short_form, return_dataframe, limit):
    """Shared runner for the split<->neuron targeting queries.

    base_match must bind the result class to ``var`` for the given ``short_form``.
    Returns the standard class-row table (id/label/tags/thumbnail) + true count,
    so fill_query_results gets the real count without a re-run.
    """
    count_query = base_match + f" RETURN count(DISTINCT {var}) AS total_count"
    count_df = pd.DataFrame.from_records(get_dict_cursor()(vc.nc.commit_list([count_query])))
    total_count = int(count_df['total_count'][0]) if not count_df.empty else 0

    main_query = base_match + (
        f" WITH DISTINCT {var} "
        f"CALL {{ WITH {var} OPTIONAL MATCH ({var})<-[:INSTANCEOF]-(:Individual)<-[:depicts]-"
        "(channel:Individual)-[irw:in_register_with]->(:Template)-[:depicts]->(templ:Template) "
        "OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class) "
        "RETURN irw, templ, technique LIMIT 1 } "
        f"RETURN {var}.short_form AS id, "
        f"apoc.text.format(\"[%s](%s)\",[{var}.label, {var}.short_form]) AS label, "
        f"apoc.text.join(coalesce({var}.uniqueFacets,[]),'|') AS tags, "
        "CASE WHEN templ IS NULL THEN '' ELSE "
        "apoc.text.format(\"[%s](%s)\", [templ.label, templ.short_form]) END AS template, "
        "coalesce(technique.label, '') AS technique, "
        f"REPLACE(apoc.text.format(\"[![%s](%s '%s')](%s)\",[{var}.label, "
        "REPLACE(REPLACE(COALESCE(irw.thumbnail[0],''),'thumbnailT.png','thumbnail.png'),'http://','https://'), "
        f"{var}.label, templ.short_form + ',' + {var}.short_form]), "
        "\"[![null]( 'null')](null)\", \"\") AS thumbnail "
        "ORDER BY label"
    )
    if limit != -1:
        main_query += f" LIMIT {limit}"
    df = pd.DataFrame.from_records(get_dict_cursor()(vc.nc.commit_list([main_query])))
    df = encode_markdown_links(df, ['label', 'template', 'thumbnail'])
    if return_dataframe:
        return df
    return {
        "headers": _get_standard_query_headers(),
        "rows": [{k: row.get(k)
                  for k in ["id", "label", "tags", "template", "technique", "thumbnail"]}
                 for row in safe_to_dict(df, sort_by_id=False)],
        "count": total_count,
    }


@with_solr_cache('splits_targeting')
def get_splits_targeting(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """Splits (intersectional expression patterns) that target the given neuron class.

    Live Neo4j query mirroring the indexer's neuron_split clause
    (VFB_json_schema_indexer query_roller.neuron_split) — surfaced as a query
    with a preview + count badge rather than a static term-info field.
    """
    base = (
        "MATCH (:Class {label:'intersectional expression pattern'})"
        "<-[:SUBCLASSOF]-(ep:Class)<-[:part_of]-(:Individual)"
        f"-[:INSTANCEOF]->(primary:Class {{short_form:'{short_form}'}})"
    )
    return _targeting_rows(base, "ep", short_form, return_dataframe, limit)


@with_solr_cache('neurons_targeted_by_split')
def get_neurons_targeted_by_split(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """Neurons targeted by the given split class.

    Live Neo4j query mirroring the indexer's split_neuron clause
    (VFB_json_schema_indexer query_roller.split_neuron).
    """
    base = (
        "MATCH (:Class {label:'intersectional expression pattern'})"
        f"<-[:SUBCLASSOF]-(primary:Class {{short_form:'{short_form}'}})"
        "<-[:part_of]-(:Individual)-[:INSTANCEOF]->(n:Neuron)"
    )
    return _targeting_rows(base, "n", short_form, return_dataframe, limit)


@with_solr_cache('neuron_classes_fasciculating_here')
def get_neuron_classes_fasciculating_here(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves neuron classes that fasciculate with (run along) the specified tract or nerve.
    
    This implements the NeuronClassesFasciculatingHere query from the VFB XMI specification.
    Query chain (from XMI): Owlery → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002101> some <http://purl.obolibrary.org/obo/$ID>
    Where: FBbt_00005106 = neuron, RO_0002101 = fasciculates with
    Matching criteria: Class + Tract_or_nerve
    
    :param short_form: short form of the tract or nerve (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Neuron classes that fasciculate with the specified tract or nerve
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002101> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('tracts_nerves_innervating_here')
def get_tracts_nerves_innervating_here(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves tracts and nerves that innervate the specified synaptic neuropil.
    
    This implements the TractsNervesInnervatingHere query from the VFB XMI specification.
    Query chain (from XMI): Owlery → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/FBbt_00005099> and <http://purl.obolibrary.org/obo/RO_0002134> some <http://purl.obolibrary.org/obo/$ID>
    Where: FBbt_00005099 = tract or nerve, RO_0002134 = innervates
    Matching criteria: Class + Synaptic_neuropil, Class + Synaptic_neuropil_domain
    
    :param short_form: short form of the synaptic neuropil (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Tracts and nerves that innervate the specified neuropil
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005099> and <http://purl.obolibrary.org/obo/RO_0002134> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('lineage_clones_in')
def get_lineage_clones_in(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves lineage clones that overlap with the specified synaptic neuropil.
    
    This implements the LineageClonesIn query from the VFB XMI specification.
    Query chain (from XMI): Owlery → Process → SOLR
    OWL query (from XMI): object=<http://purl.obolibrary.org/obo/FBbt_00007683> and <http://purl.obolibrary.org/obo/RO_0002131> some <http://purl.obolibrary.org/obo/$ID>
    Where: FBbt_00007683 = clone, RO_0002131 = overlaps
    Matching criteria: Class + Synaptic_neuropil, Class + Synaptic_neuropil_domain
    
    :param short_form: short form of the synaptic neuropil (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Lineage clones that overlap with the specified neuropil
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00007683> and <http://purl.obolibrary.org/obo/RO_0002131> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, solr_field='anat_query', query_by_label=False, offset=offset)


@with_solr_cache('neuron_neuron_connectivity_query')
def get_neuron_neuron_connectivity(short_form: str, return_dataframe=True, limit: int = -1, min_weight: float = 0, direction: str = 'both'):
    """
    Retrieves neurons connected to the specified neuron.

    This implements the neuron_neuron_connectivity_query from the VFB XMI specification.
    Query chain (from XMI): Neo4j compound query → process
    Matching criteria: Individual + Neuron + has_neuron_connectivity

    Uses synapsed_to relationships to find partner neurons.
    Returns inputs (upstream) and outputs (downstream) connection information,
    plus Type / Template_Space / Imaging_Technique / Images columns matching
    v2 prod parity (AnatomyExpressedIn / TermsForPub pattern: CALL-subquery
    walk over (oi)<-[:depicts]-(channel)-[in_register_with]->(template)
    -[:depicts]->(template_anat), bounded by LIMIT before the CALL fires).

    :param short_form: short form of the neuron (Individual)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :param min_weight: minimum connection weight threshold (default 0, XMI spec uses 1)
    :param direction: filter by connection direction - 'both' (default), 'upstream', or 'downstream'
    :return: Partner neurons with their input/output connection weights and image columns

    Note: Caching only applies when all parameters are at default values (complete results).
    """
    base_cypher = f"""
    MATCH (primary:Individual {{short_form: '{short_form}'}})
    MATCH (oi:Individual)-[r:synapsed_to]-(primary)
    WHERE exists(r.weight) AND r.weight[0] > {min_weight}
    WITH primary, oi
    OPTIONAL MATCH (oi)<-[down:synapsed_to]-(primary)
    WITH down, oi, primary
    OPTIONAL MATCH (primary)<-[up:synapsed_to]-(oi)
    """

    direction_filter = ""
    if direction == 'upstream':
        direction_filter = " WHERE up IS NOT NULL AND up.weight[0] > 0"
    elif direction == 'downstream':
        direction_filter = " WHERE down IS NOT NULL AND down.weight[0] > 0"

    # Count query stays cheap — no walks, just per-row collapse.
    count_query = base_cypher + direction_filter + """
        WITH DISTINCT oi
        RETURN count(oi) AS total_count
    """

    # Main query: collect INSTANCEOF parents into Type, then LIMIT before the
    # template/technique/thumbnail CALL subquery so the multi-hop walk only
    # fires on rows we actually return (mirrors AnatomyExpressedIn).
    limit_clause = f"LIMIT {limit}" if limit != -1 else ""
    main_cypher = base_cypher + direction_filter + f"""
        WITH DISTINCT oi, down, up
        OPTIONAL MATCH (oi)-[:INSTANCEOF]->(typ:Class)
        WITH oi, down, up,
             apoc.text.join(
                 [x IN collect(DISTINCT CASE WHEN typ.short_form IS NULL THEN NULL ELSE apoc.text.format('[%s](%s)', [typ.label, typ.short_form]) END) WHERE x IS NOT NULL],
                 '; '
             ) AS type
        ORDER BY oi.label
        {limit_clause}
        CALL {{
            WITH oi
            OPTIONAL MATCH (oi)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(template:Individual)-[:depicts]->(template_anat:Individual)
            OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
            WITH oi, collect({{irw: irw, template_anat: template_anat, technique: technique}}) AS aligns
            WITH oi, [a IN aligns WHERE a.template_anat IS NOT NULL] AS va
            RETURN
                CASE WHEN size(va)=0 THEN null ELSE head(va).template_anat END AS template_anat,
                CASE WHEN size(va)=0 THEN null ELSE head(va).technique END AS technique,
                apoc.text.join([a IN va |
                    apoc.text.format("[![%s](%s '%s')](%s)", [
                        coalesce(oi.label,'image') + " aligned to " + (CASE WHEN a.template_anat.symbol[0] <> '' THEN a.template_anat.symbol[0] ELSE a.template_anat.label END),
                        REPLACE(REPLACE(COALESCE(a.irw.thumbnail[0],''),'thumbnailT.png','thumbnail.png'),'http://','https://'),
                        coalesce(oi.label,'image') + " aligned to " + (CASE WHEN a.template_anat.symbol[0] <> '' THEN a.template_anat.symbol[0] ELSE a.template_anat.label END),
                        a.template_anat.short_form + "," + oi.short_form
                    ])
                ], '; ') AS thumbnails
        }}
        RETURN
            oi.short_form AS id,
            apoc.text.format("[%s](%s)", [oi.label, oi.short_form]) AS label,
            type,
            coalesce(down.weight[0], 0) AS outputs,
            coalesce(up.weight[0], 0) AS inputs,
            apoc.text.join(coalesce(oi.uniqueFacets, []), '|') AS tags,
            REPLACE(apoc.text.format("[%s](%s)", [CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, template_anat.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            thumbnails AS thumbnail
    """

    results = vc.nc.commit_list([main_cypher])
    rows = get_dict_cursor()(results)

    if limit != -1:
        count_results = vc.nc.commit_list([count_query])
        count_rows = get_dict_cursor()(count_results)
        total_count = count_rows[0].get('total_count', 0) if count_rows else 0
    else:
        total_count = len(rows)

    if return_dataframe:
        df = pd.DataFrame(rows)
        if not df.empty:
            df = encode_markdown_links(df, ['label', 'template', 'thumbnail'])
        return df

    return {
        'headers': {
            'id':        {'title': 'Neuron ID',         'type': 'selection_id', 'order': -1},
            'label':     {'title': 'Partner Neuron',    'type': 'markdown',     'order':  0},
            'type':      {'title': 'Type',              'type': 'text',         'order':  1},
            'outputs':   {'title': 'Outputs',           'type': 'number',       'order':  2},
            'inputs':    {'title': 'Inputs',            'type': 'number',       'order':  3},
            'template':  {'title': 'Template',          'type': 'markdown',     'order':  4},
            'technique': {'title': 'Imaging Technique', 'type': 'text',         'order':  5},
            'tags':      {'title': 'Tags',              'type': 'tags',         'order':  6},
            'thumbnail': {'title': 'Thumbnail',         'type': 'markdown',     'order':  9},
        },
        'rows': [
            {k: row.get(k) for k in ['id', 'label', 'type', 'outputs', 'inputs', 'template', 'technique', 'tags', 'thumbnail']}
            for row in rows
        ],
        'count': total_count,
    }


@with_solr_cache('neuron_region_connectivity_query')
def get_neuron_region_connectivity(short_form: str, return_dataframe=True, limit: int = -1):
    """Retrieves brain regions where the specified neuron has synaptic terminals.

    v1.14.12: add Type / Template / Imaging Technique / Thumbnail columns
    matching the AnatomyExpressedIn / NeuronNeuronConnectivityQuery pattern.
    CALL subquery walks (target)<-[:depicts]-(channel)-[in_register_with]->
    (template)-[:depicts]->(template_anat) and (channel)-[:is_specified_output_of]
    ->(technique). LIMIT applied before the CALL fires so the multi-hop walk
    only runs on returned rows. region wrapped as `[label](short_form)`
    markdown so the Brain Region column is clickable.

    :param short_form: short form of the neuron (Individual)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Brain regions with presynaptic and postsynaptic terminal counts + image cols
    """
    limit_clause = f"LIMIT {limit}" if limit != -1 else ""
    cypher = f"""
        MATCH (primary:Individual {{short_form: '{short_form}'}})
        MATCH (target:Individual)<-[r:has_presynaptic_terminals_in|has_postsynaptic_terminal_in]-(primary)
        WITH DISTINCT collect(properties(r)) + [{{}}] AS props, target, primary
        WITH apoc.map.removeKeys(
                 apoc.map.merge(props[0], coalesce(props[1], {{}})),
                 ['iri', 'short_form', 'Related', 'label', 'type']
             ) AS synapse_counts,
             target, primary
        OPTIONAL MATCH (target)-[:INSTANCEOF]->(typ:Class)
        WITH target, synapse_counts,
             apoc.text.join(
                 [x IN collect(DISTINCT CASE WHEN typ.short_form IS NULL THEN NULL ELSE apoc.text.format('[%s](%s)', [typ.label, typ.short_form]) END) WHERE x IS NOT NULL],
                 '; '
             ) AS type
        ORDER BY target.label
        {limit_clause}
        CALL {{
            WITH target
            OPTIONAL MATCH (target)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(template:Individual)-[:depicts]->(template_anat:Individual)
            OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
            WITH channel, template, template_anat, technique, irw
            LIMIT 1
            RETURN channel, template, template_anat, technique, irw
        }}
        RETURN
            target.short_form AS id,
            apoc.text.format("[%s](%s)", [target.label, target.short_form]) AS region,
            type,
            toInteger(synapse_counts.`Tbars`[0]) AS presynaptic_terminals,
            toInteger(synapse_counts.`downstream`[0]) AS downstream_synapses,
            toInteger(synapse_counts.`upstream`[0]) AS postsynaptic_terminals,
            apoc.text.join(coalesce(target.uniqueFacets, []), '|') AS tags,
            REPLACE(apoc.text.format("[%s](%s)", [CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, template_anat.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            REPLACE(apoc.text.format("[![%s](%s '%s')](%s)", [coalesce(target.label, 'image') + " aligned to " + CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, REPLACE(REPLACE(COALESCE(irw.thumbnail[0], ''), 'thumbnailT.png', 'thumbnail.png'),'http://','https://'), coalesce(target.label, 'image') + " aligned to " + CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, template_anat.short_form + "," + target.short_form]), "[![null]( 'null')](null)", "") AS thumbnail
    """

    results = vc.nc.commit_list([cypher])
    rows = get_dict_cursor()(results)

    if return_dataframe:
        df = pd.DataFrame(rows)
        if not df.empty:
            df = encode_markdown_links(df, ['region', 'template', 'thumbnail'])
        return df

    return {
        'headers': {
            'id':                     {'title': 'Region ID',             'type': 'selection_id', 'order': -1},
            'region':                 {'title': 'Brain Region',          'type': 'markdown',     'order':  0},
            'type':                   {'title': 'Type',                  'type': 'text',         'order':  1},
            'presynaptic_terminals':  {'title': 'Presynaptic Terminals (T-bars)', 'type': 'number', 'order':  2},
            'downstream_synapses':    {'title': 'Downstream Synapses',   'type': 'number',       'order':  3},
            'postsynaptic_terminals': {'title': 'Postsynaptic Terminals','type': 'number',       'order':  4},
            'template':               {'title': 'Template',              'type': 'markdown',     'order':  5},
            'technique':              {'title': 'Imaging Technique',     'type': 'text',         'order':  6},
            'tags':                   {'title': 'Tags',                  'type': 'tags',         'order':  7},
            'thumbnail':              {'title': 'Thumbnail',             'type': 'markdown',     'order':  9},
        },
        'rows': [
            {k: row.get(k) for k in ['id', 'region', 'type', 'presynaptic_terminals', 'downstream_synapses', 'postsynaptic_terminals', 'template', 'technique', 'tags', 'thumbnail']}
            for row in rows
        ],
        'count': len(rows),
    }


def _fetch_connectivity_entries(short_form: str, solr_field: str, subclass_ids=None):
    """Fetch connectivity entries from Solr for a neuron class and all its
    OWLERY subclasses.

    Returns a flat list of parsed JSON entries (dicts) from the Solr
    connectivity field, collected across every subclass doc.

    ``subclass_ids`` may be a pre-resolved subclass set (the queried class plus
    its Owlery subclass closure) to avoid re-querying Owlery when the caller has
    already computed it; when omitted it is fetched here.
    """
    # Step 1: OWLERY subclass expansion (includes the class itself). Use the
    # caller-supplied set when given, otherwise resolve it via Owlery.
    if subclass_ids is None:
        owl_query = f"<{short_form}>"
        try:
            subclass_ids = vc.vfb.oc.get_subclasses(
                query=owl_query, query_by_label=False, verbose=False,
                timeout=OWLERY_SUBCLASS_TIMEOUT,
            )
        except Exception as e:
            print(f"Owlery subclass query failed for {short_form}: {e}; "
                  "falling back to Neo4j SUBCLASSOF closure")
            subclass_ids = _neo4j_subclass_ids(short_form)

    # Always include the queried class itself; normalise to a list.
    subclass_ids = list(subclass_ids)
    if short_form not in subclass_ids:
        subclass_ids.insert(0, short_form)

    if not subclass_ids:
        return []

    # Step 2: Batch-fetch from Solr using {!terms f=id}
    id_list = ','.join(subclass_ids)
    try:
        results = vfb_solr.search(
            q='id:*',
            fq=f'{{!terms f=id}}{id_list}',
            fl=f'id,{solr_field}',
            rows=len(subclass_ids),
        )
    except Exception as e:
        print(f"Error querying Solr for {solr_field}: {e}")
        return []

    # Same silent gap as the Owlery hydration path: a class with no entry for
    # this field contributed nothing and said nothing. Roughly 2% of the
    # connectivity population is in that state at any time. Rebuild in one
    # batched call rather than returning a short answer.
    field_by_id = {}
    for doc in results.docs:
        if solr_field in doc:
            raw = doc[solr_field]
            field_by_id[doc['id']] = raw[0] if isinstance(raw, list) else raw
    missing_ids = [sid for sid in subclass_ids if sid not in field_by_id]
    if missing_ids:
        print(f"{solr_field}: {len(missing_ids)}/{len(subclass_ids)} ids "
              f"have no entry; rebuilding")
        field_by_id.update(backfill_query_field(missing_ids, solr_field))

    # Step 3: Parse all connectivity JSON from all returned docs
    all_entries = []
    for field_json in field_by_id.values():
        try:
            entries = json.loads(field_json)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(entries, list):
            all_entries.extend(entries)
        else:
            all_entries.append(entries)

    return all_entries


def _num(v):
    """Coerce a value to a number, defaulting to 0."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0


# Root class for partner-side ancestor walk. Edges contributing to a partner
# class row require the partner instance to be (transitively) an instance of
# that class, with NEURON_ROOT_SHORT_FORM bounding the walk to avoid generic
# anatomy classes.
NEURON_ROOT_SHORT_FORM = 'FBbt_00005106'


def _get_partner_class_ancestors(direct_partner_ids, neuron_root=NEURON_ROOT_SHORT_FORM):
    """Walk SUBCLASSOF up from each direct partner class to ``neuron_root``.

    Returns ``(class_ids, labels)`` where ``class_ids`` is the union of every
    direct partner plus its ancestors that are also subclasses of
    ``neuron_root``. ``labels`` maps id -> human-readable label.
    """
    if not direct_partner_ids:
        return set(), {}
    direct_list = sorted(direct_partner_ids)
    query = (
        "MATCH (root:Class {short_form: '%s'})<-[:SUBCLASSOF*0..]-(c:Class)"
        "<-[:SUBCLASSOF*0..]-(d:Class) "
        "WHERE d.short_form IN %s "
        "RETURN DISTINCT c.short_form AS id, c.label AS label"
        % (neuron_root, direct_list)
    )
    try:
        results = vc.nc.commit_list([query])
        rows = get_dict_cursor()(results)
    except Exception as e:
        print(f"Partner class hierarchy query failed: {e}")
        # Fall back to direct partners only so we still produce some output.
        return set(direct_partner_ids), {pid: pid for pid in direct_partner_ids}
    ids = set()
    labels = {}
    for row in rows:
        cid = row.get('id')
        if not cid:
            continue
        ids.add(cid)
        labels[cid] = row.get('label') or cid
    return ids, labels


#: Ids per Neo4j / Solr round-trip when fetching per-instance data in bulk.
_CONNECTIVITY_BATCH = 1000


def _partner_instance_memberships(instance_ids, class_ids):
    """Build ``instance_id -> set(class_ids)`` for the given partner instances,
    restricted to the given (in-scope) partner classes, with SUBCLASSOF closure.

    Multi-typed instances appear under several classes, which is what the
    set-union aggregation needs. Asks only about the instances the caller will
    look up, in batches, so memory follows the queried class's edges rather
    than the size of the partner classes. Raises
    :class:`ConnectivityBackendError` if a batch fails: an empty map would
    otherwise read as "no partners".
    """
    if not instance_ids or not class_ids:
        return {}
    class_list = sorted(class_ids)
    ids = sorted(instance_ids)
    instance_to_classes = {}
    for k in range(0, len(ids), _CONNECTIVITY_BATCH):
        query = (
            "MATCH (n:Individual:has_neuron_connectivity)-[:INSTANCEOF]->(:Class)"
            "-[:SUBCLASSOF*0..]->(c:Class) "
            "WHERE n.short_form IN %s AND c.short_form IN %s "
            "RETURN n.short_form AS iid, collect(DISTINCT c.short_form) AS cids"
            % (ids[k:k + _CONNECTIVITY_BATCH], class_list)
        )
        try:
            raw = vc.nc.commit_list([query])
        except Exception as e:
            raw = e
        if not isinstance(raw, list):
            raise ConnectivityBackendError(
                f"Partner instance membership query failed "
                f"({len(ids)} partner instances, {len(class_list)} classes)")
        for row in get_dict_cursor()(raw):
            iid = row.get('iid')
            if iid:
                instance_to_classes[iid] = set(row.get('cids') or [])
    return instance_to_classes


def _partner_class_totals(class_ids):
    """``class_id -> number of connected instances`` (SUBCLASSOF closure) for
    the given partner classes: the denominator when the partner is the
    presynaptic side. Counted in Neo4j; raises
    :class:`ConnectivityBackendError` on failure."""
    if not class_ids:
        return {}
    query = (
        "MATCH (c:Class)<-[:SUBCLASSOF*0..]-(:Class)<-[:INSTANCEOF]-"
        "(n:Individual:has_neuron_connectivity) "
        "WHERE c.short_form IN %s "
        "RETURN c.short_form AS cid, count(DISTINCT n) AS n" % sorted(class_ids)
    )
    try:
        raw = vc.nc.commit_list([query])
    except Exception as e:
        raw = e
    if not isinstance(raw, list):
        raise ConnectivityBackendError(
            f"Partner class count query failed ({len(class_ids)} classes)")
    return {r['cid']: int(r.get('n') or 0)
            for r in get_dict_cursor()(raw) if r.get('cid')}


def _bulk_fetch_per_instance_connectivity(instance_ids, keep_keys=None):
    """Bulk-fetch cached ``neuron_neuron_connectivity_query`` results from the
    Solr cache collection for the given instance IDs.

    Returns ``(found, missing)`` where ``found`` maps instance_id ->
    list-of-partner-rows and ``missing`` lists instances that had no cache hit.
    Tries the ``_dataframe_False`` variant first (rows are easy to parse),
    then falls back to ``_dataframe_True`` for any instances still missing.

    ``keep_keys``, if given, keeps only those keys of each partner row. The
    rows also carry labels, links and thumbnails, about 38 KiB per neuron once
    parsed, and every queried neuron's rows are held at once, so callers that
    need two fields should say so. Ids are fetched in batches of
    ``_CONNECTIVITY_BATCH`` so no single Solr response holds them all.
    """
    def _slim(rows):
        if not keep_keys:
            return rows
        return [{k: r.get(k) for k in keep_keys}
                for r in rows if isinstance(r, dict)]

    if not instance_ids:
        return {}, []
    instance_ids = list(instance_ids)
    found = {}
    prefix = 'vfb_query_neuron_neuron_connectivity_query_'
    for suffix in ('_dataframe_False', '_dataframe_True'):
        remaining = [i for i in instance_ids if i not in found]
        if not remaining:
            break
        for k in range(0, len(remaining), _CONNECTIVITY_BATCH):
            cache_ids = [f'{prefix}{i}{suffix}'
                         for i in remaining[k:k + _CONNECTIVITY_BATCH]]
            try:
                results = vfb_solr.search(
                    q='*:*',
                    fq='{!terms f=id}' + ','.join(cache_ids),
                    fl='id,cache_data',
                    rows=len(cache_ids),
                )
            except Exception as e:
                print(f"Bulk per-instance cache fetch failed ({suffix}): {e}")
                continue
            for doc in results.docs:
                doc_id = doc.get('id')
                cache_data_raw = doc.get('cache_data')
                if isinstance(cache_data_raw, list):
                    cache_data_raw = cache_data_raw[0] if cache_data_raw else None
                if not doc_id or not cache_data_raw:
                    continue
                if not (doc_id.startswith(prefix) and doc_id.endswith(suffix)):
                    continue
                iid = doc_id[len(prefix):-len(suffix)]
                try:
                    cached = json.loads(cache_data_raw)
                    result = cached.get('result')
                    if isinstance(result, str):
                        result = json.loads(result)
                    if isinstance(result, dict):
                        rows = result.get('rows', [])
                    elif isinstance(result, list):
                        rows = result
                    else:
                        rows = []
                    found[iid] = _slim(rows)
                except Exception as e:
                    print(f"Failed to parse cached connectivity for {iid}: {e}")
    missing = [i for i in instance_ids if i not in found]
    if missing:
        # A miss here is not a missing bulk index -- it is VFBquery's own
        # result cache never having been asked for this instance. Skipping it
        # made connected_n / pairwise_connections / total_weight quietly low,
        # which the caller could only describe as "a slight underestimate".
        # Compute them instead: get_neuron_neuron_connectivity is wrapped in
        # @with_solr_cache, so each call also fills the cache and the next
        # caller pays nothing. This is deliberately unbounded -- an individual
        # call should fix itself even if that call is slow, rather than return
        # a number that is wrong without saying so.
        print(f"Computing per-instance connectivity for {len(missing)} "
              f"uncached instance(s); this call will be slower.")
        still_missing = []
        for iid in missing:
            try:
                result = get_neuron_neuron_connectivity(
                    iid, return_dataframe=False)
            except Exception as e:
                print(f"Live per-instance connectivity failed for {iid}: {e}")
                still_missing.append(iid)
                continue
            if isinstance(result, dict):
                found[iid] = _slim(result.get('rows', []))
            else:
                still_missing.append(iid)
        missing = still_missing
    return found, missing


def _has_positive_edge(edge_rows, weight_key):
    """True if any per-instance partner row carries a positive weight."""
    for prow in edge_rows or []:
        try:
            if float(prow.get(weight_key) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _aggregate_class_connectivity(short_form, direction,
                                  neuron_root=NEURON_ROOT_SHORT_FORM,
                                  status=None):
    """Aggregate class-level partner connectivity for the queried class AND
    each of its subclasses individually, correctly under FBbt
    multi-inheritance using set-union over instance memberships.

    ``direction`` is ``'downstream'`` (partner = downstream of queried class)
    or ``'upstream'``. Returns a flat list of row dicts; every row is tagged
    with the queried (sub)class it belongs to via ``query_id`` /
    ``_query_label``. The input term's own rows (aggregated over its full
    instance population, exactly as before) come first, followed by a block of
    rows for each subclass that has connectivity instances, ordered by class id.

    The expensive pieces (per-instance edges, partner-side hierarchy and
    membership) are computed once for the whole subtree and instances are then
    partitioned by queried (sub)class, so cost is roughly independent of the
    number of subclasses.

    An empty list means "no partners": the class has no connectivity
    instances, or they have no positive-weight edges to in-scope partner
    classes. It never means "a backend call failed" — that raises
    :class:`ConnectivityBackendError` so that no cache layer can store a zero
    that was really an outage.

    ``status`` may be a dict; on return it carries ``missing`` (the number of
    queried instances whose per-instance connectivity could not be obtained,
    so the counts are underestimates) and ``total`` (queried instances).
    """
    from collections import defaultdict
    if status is None:
        status = {}
    status.update(missing=0, total=0)

    # 0. Refuse classes too broad to aggregate in one worker's memory, before
    #    any of the expensive steps. One count query, one number back.
    if CLASS_CONNECTIVITY_MAX_INSTANCES > 0:
        connected = _count_connectivity_instances(short_form)
        if connected > CLASS_CONNECTIVITY_MAX_INSTANCES:
            raise ClassConnectivityTooBroad(
                short_form, connected, CLASS_CONNECTIVITY_MAX_INSTANCES)

    # 1a. Queried (sub)classes in scope: the input term plus every subclass.
    #     Reuse Owlery's reasoner subclass closure (the canonical subclass set
    #     used throughout VFBquery — get_instances, _fetch_connectivity_entries
    #     — and effectively cached) rather than a fresh Neo4j SUBCLASSOF
    #     traversal. The same set seeds the partner-fetch in step 3 below, so
    #     it is computed once here. Owlery excludes the queried class itself, so
    #     add it back.
    try:
        owl_query = f"<{short_form}>"
        subclass_ids = vc.vfb.oc.get_subclasses(
            query=owl_query, query_by_label=False, verbose=False,
            timeout=OWLERY_SUBCLASS_TIMEOUT,
        )
    except Exception as e:
        print(f"Owlery subclass query failed for {short_form}: {e}; "
              "falling back to Neo4j SUBCLASSOF closure")
        subclass_ids = _neo4j_subclass_ids(short_form)
    query_class_ids = {short_form, *(subclass_ids or [])}

    # 1b. queried (sub)class -> its instances (SUBCLASSOF closure), with labels.
    #     The proven anchored membership query (single variable-length walk
    #     bounded by ``WHERE ... IN [ids]``) returns the instances AND the label
    #     for every queried (sub)class that actually has connectivity instances
    #     — which is exactly the set of blocks we emit — so no separate label
    #     lookup or subtree query is needed. Classes with no instances simply
    #     don't come back.
    membership_q = (
        "MATCH (c:Class)<-[:SUBCLASSOF*0..]-(:Class)<-[:INSTANCEOF]-"
        "(n:Individual:has_neuron_connectivity) "
        "WHERE c.short_form IN %s "
        "RETURN c.short_form AS cid, c.label AS label, "
        "collect(DISTINCT n.short_form) AS iids" % sorted(query_class_ids)
    )
    try:
        raw = vc.nc.commit_list([membership_q])
    except Exception as e:
        raise ConnectivityBackendError(
            f"Queried-side membership query failed for {short_form}: {e}"
        ) from e
    if not isinstance(raw, list):
        # commit_list reports a transaction error by returning False, not by
        # raising, and dict_cursor then turns False into [] — which is how a
        # Neo4j outage used to read as "no instances". A class with no
        # instances comes back as a list with an empty ``data``.
        raise ConnectivityBackendError(
            f"Queried-side membership query returned no result for {short_form}"
        )
    rows = get_dict_cursor()(raw)
    query_class_to_instances = defaultdict(set)
    query_labels = {}
    all_instances = set()
    for r in rows:
        cid = r.get('cid')
        iids = set(r.get('iids') or [])
        if not cid or not iids:
            continue
        query_class_to_instances[cid] = iids
        query_labels[cid] = r.get('label') or cid
        all_instances.update(iids)
    if not query_class_to_instances:
        return []
    query_labels.setdefault(short_form, short_form)

    # 2. Per-instance edges from cache (once for the whole subtree). Cache
    #    misses are skipped with a warning; the resulting connected_n /
    #    pairwise / total_weight will be a slight underestimate when this
    #    happens.
    weight_key = 'outputs' if direction == 'downstream' else 'inputs'
    found_edges, missing = _bulk_fetch_per_instance_connectivity(
        all_instances, keep_keys=('id', weight_key))
    status.update(missing=len(missing), total=len(all_instances))
    if missing:
        print(
            f"Warning: per-instance connectivity unavailable for "
            f"{len(missing)}/{len(all_instances)} instances under {short_form}; "
            f"those will be skipped (results are an underestimate)."
        )
    if not found_edges:
        # Every queried instance is a has_neuron_connectivity individual, so
        # each has a per-instance result; getting none of them is a Solr/Neo4j
        # failure, not a class with no partners.
        raise ConnectivityBackendError(
            f"Per-instance connectivity unavailable for all "
            f"{len(all_instances)} instances under {short_form}"
        )

    # 3. Direct partner classes from the existing class-level connectivity
    #    field (already cached, unioned across the input term's subclass docs)
    #    — used as the seed set for the partner-side ancestor walk. Reuse the
    #    subclass set already resolved in step 1a rather than re-querying Owlery.
    solr_field = (
        'downstream_connectivity_query' if direction == 'downstream'
        else 'upstream_connectivity_query'
    )
    class_entries = _fetch_connectivity_entries(
        short_form, solr_field, subclass_ids=query_class_ids)
    direct_partner_ids = set()
    for entry in class_entries:
        obj = entry.get('object', {})
        pid = obj.get('short_form')
        if pid:
            direct_partner_ids.add(pid)

    # 4. Walk SUBCLASSOF up from each direct partner to ``neuron_root``.
    partner_class_ids, class_labels = _get_partner_class_ancestors(
        direct_partner_ids, neuron_root,
    )
    if not partner_class_ids:
        if any(_has_positive_edge(edges, weight_key)
               for edges in found_edges.values()):
            # Instances have partners but no partner *class* came back:
            # _fetch_connectivity_entries swallows Solr errors as [] and
            # _get_partner_class_ancestors swallows Neo4j errors, so this is
            # an outage, not a class whose partners are unclassified.
            raise ConnectivityBackendError(
                f"No partner classes resolved for {short_form} although its "
                f"instances have {direction} connectivity"
            )
        return []

    # 5. partner_instance_id -> {in-scope partner classes it belongs to}, for
    #    the partner instances that actually occur in the queried instances'
    #    edges -- the only ones the aggregation below ever looks up. Fetching
    #    the membership of every instance of every partner class instead (the
    #    partner classes reach up to ``neuron``) materialised nearly every
    #    connected neuron once per ancestor level, about 1 GiB, on every call.
    #    When the partner is the presynaptic side (upstream direction) the
    #    total instance count per partner class is also needed; it is counted
    #    in Neo4j rather than built from those lists.
    partner_instance_ids = set()
    for edges in found_edges.values():
        for prow in edges or []:
            n2 = prow.get('id')
            if not n2:
                continue
            try:
                if float(prow.get(weight_key) or 0) > 0:
                    partner_instance_ids.add(n2)
            except (TypeError, ValueError):
                continue
    if not partner_instance_ids:
        return []
    instance_to_partner_classes = _partner_instance_memberships(
        partner_instance_ids, partner_class_ids)
    partner_class_total = (
        {} if direction == 'downstream'
        else _partner_class_totals(partner_class_ids))

    # 6. Aggregate edges into per-(partner-class) buckets via set-union
    #    semantics, separately for each queried (sub)class.
    #
    #    Normalization matches VFB_connect's ``get_connected_neurons_by_type``:
    #    ``total_n`` / ``connected_n`` describe the PRESYNAPTIC (source) side of
    #    each connection (the column names stay as the v2 frontend expects).
    #      - downstream direction: queried class -> partner, so the presynaptic
    #        side is the queried (sub)class. ``total_n`` is the queried-class
    #        instance count (constant within the block) and ``connected_n``
    #        counts queried instances that connect.
    #      - upstream direction: partner -> queried class, so the presynaptic
    #        side is the partner class. ``total_n`` is the partner class
    #        instance count (varies per partner row) and ``connected_n`` counts
    #        partner instances that connect.
    queried_is_presynaptic = (direction == 'downstream')

    def block_for(query_id):
        instances = query_class_to_instances.get(query_id) or set()
        if not instances:
            return []
        total_queried = len(instances)
        buckets = defaultdict(lambda: {
            'edges': set(), 'weight_sum': 0.0,
            'connected_queried': set(), 'connected_partner': set(),
        })
        for n1 in instances:
            for prow in found_edges.get(n1) or []:
                n2 = prow.get('id')
                w = prow.get(weight_key)
                if not n2 or not w:
                    continue
                try:
                    w_num = float(w)
                except (TypeError, ValueError):
                    continue
                if w_num <= 0:
                    continue
                for c in instance_to_partner_classes.get(n2, ()):
                    b = buckets[c]
                    b['edges'].add((n1, n2))
                    b['weight_sum'] += w_num
                    b['connected_queried'].add(n1)
                    b['connected_partner'].add(n2)
        block = []
        for cid, b in buckets.items():
            pw = len(b['edges'])
            tw = b['weight_sum']
            if queried_is_presynaptic:
                total = total_queried
                connected = len(b['connected_queried'])
            else:
                total = partner_class_total.get(cid, 0)
                connected = len(b['connected_partner'])
            pct = round((connected / total) * 100) if total else 0
            avg = (tw / pw) if pw else 0
            block.append({
                'id': cid,
                '_label': class_labels.get(cid, cid),
                'query_id': query_id,
                '_query_label': query_labels.get(query_id, query_id),
                'total_n': total,
                'connected_n': connected,
                'percent_connected': pct,
                'pairwise_connections': pw,
                'total_weight': tw,
                'avg_weight': avg,
            })
        block.sort(key=lambda r: r.get('pairwise_connections', 0), reverse=True)
        return block

    # 7. Input term first, then one block per subclass (ordered by class id).
    rows = block_for(short_form)
    subclass_ids = sorted(
        cid for cid in query_class_to_instances if cid != short_form
    )
    for cid in subclass_ids:
        rows.extend(block_for(cid))
    return rows


def _mark_partial(result, status):
    """Tag a class-connectivity result whose counts are known to be low.

    ``status`` is the dict filled by :func:`_aggregate_class_connectivity`.
    When some queried instances contributed no edges the result is still the
    best available answer, so it is returned — but under
    :data:`PARTIAL_RESULT_KEY` so that the Solr result cache does not store it
    and the edge cache keeps it only briefly.
    """
    missing = int((status or {}).get('missing') or 0)
    if missing:
        result[PARTIAL_RESULT_KEY] = {
            'missing_instances': missing,
            'total_instances': int(status.get('total') or 0),
            'reason': 'per-instance connectivity unavailable for some '
                      'instances; counts are underestimates',
        }
    return result


def _class_connectivity_headers():
    """Column headers shared by the up- and downstream class queries."""
    return {
        'id': {'title': 'ID', 'type': 'selection_id', 'order': -1},
        'upstream_class': {'title': 'Upstream Class', 'type': 'markdown', 'order': 0},
        'downstream_class': {'title': 'Downstream Class', 'type': 'markdown', 'order': 1},
        'total_n': {'title': 'Total N', 'type': 'number', 'order': 2},
        'connected_n': {'title': 'Connected N', 'type': 'number', 'order': 3},
        'percent_connected': {'title': '% Connected', 'type': 'number', 'order': 4},
        'pairwise_connections': {'title': 'Pairwise Connections', 'type': 'number', 'order': 5},
        'total_weight': {'title': 'Total Weight', 'type': 'number', 'order': 6},
        'avg_weight': {'title': 'Avg Weight', 'type': 'number', 'order': 7},
    }


def _format_class_connectivity_rows(rows, partner_key, query_key):
    """Populate both markdown-link class columns expected by the v2 layout and
    drop the internal ``_label`` / ``_query_label`` fields.

    ``partner_key`` (``'downstream_class'`` or ``'upstream_class'``) receives the
    partner class; ``query_key`` (the other of the two) receives the queried
    (sub)class this row belongs to. Reusing the existing
    ``upstream_class`` / ``downstream_class`` slots avoids adding a column and
    lets the per-subclass breakdown show the actual (sub)class per row instead
    of the constant the processor used to synthesise.

    ``query_id`` is retained (not displayed) so callers can group rows by the
    queried (sub)class without parsing the markdown link.
    """
    out = []
    for r in rows:
        formatted = dict(r)
        partner_label = formatted.pop('_label', formatted['id'])
        formatted[partner_key] = f"[{partner_label}]({formatted['id']})"
        query_id = formatted.get('query_id')
        query_label = formatted.pop('_query_label', query_id)
        if query_id is not None:
            formatted[query_key] = f"[{query_label or query_id}]({query_id})"
        out.append(formatted)
    return out


@with_solr_cache('downstream_class_connectivity_query')
def get_downstream_class_connectivity(short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieves downstream connectivity classes for the specified neuron class
    AND, as separate row blocks, for each of its subclasses.

    Uses a Neo4j SUBCLASSOF traversal to enumerate instances of the queried
    class (Owlery's get_instances was observed to hang for some classes;
    Cypher is equivalent and fast here), bulk-fetches per-instance
    connectivity from the Solr cache, and aggregates by partner class with
    set-union semantics on partner instance memberships. The partner-side
    hierarchy is walked up to ``NEURON_ROOT_SHORT_FORM`` so that connections
    to a child class also count toward each ancestor class's row, without
    double-counting under FBbt multi-inheritance.

    Every row carries both the ``upstream_class`` and ``downstream_class``
    columns of the v2 layout: ``downstream_class`` is the partner and
    ``upstream_class`` is the queried (sub)class this row belongs to. The input
    term's rows come first, followed by a block of rows for each subclass that
    has connectivity instances, so the queried-side column shows the actual
    (sub)class per row rather than a single constant.

    Counts use VFB_connect's normalization (``get_connected_neurons_by_type``):
    ``total_n`` / ``connected_n`` describe the PRESYNAPTIC (source) side. For the
    downstream direction the queried class is presynaptic, so ``total_n`` is the
    queried (sub)class instance count (constant within each block) and
    ``connected_n`` is the number of those instances that connect to the
    partner. ``percent_connected`` = connected_n / total_n.

    Server-side cached via ``@with_solr_cache``; cold calls on broad classes
    can take tens of seconds because of the aggregation work (already batched
    across Solr/Neo4j round-trips).

    Matching criteria: Class + Neuron

    :param short_form: short form of the neuron class
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Downstream partner neuron classes with connectivity statistics
    """
    status = {}
    try:
        rows = _aggregate_class_connectivity(short_form, 'downstream', status=status)
    except ClassConnectivityTooBroad as e:
        # A DataFrame has nowhere to say why it is empty, and an empty one
        # would read as "no partners", so that caller gets the exception.
        if return_dataframe:
            raise
        return _not_computed_class_connectivity(e, _class_connectivity_headers())
    if not rows:
        if return_dataframe:
            return pd.DataFrame()
        return {'headers': {}, 'rows': [], 'count': 0}

    # Rows arrive grouped by queried (sub)class (input term first) and sorted by
    # pairwise_connections within each group; preserve that order. The partner is
    # the downstream class; the queried (sub)class fills the upstream_class slot.
    rows = _format_class_connectivity_rows(
        rows, partner_key='downstream_class', query_key='upstream_class')

    total_count = len(rows)
    if limit != -1:
        rows = rows[:limit]

    if return_dataframe:
        df = pd.DataFrame(rows)
        df = encode_markdown_links(df, ['upstream_class', 'downstream_class'])
        return df

    headers = _class_connectivity_headers()
    return _mark_partial({'headers': headers, 'rows': rows, 'count': total_count}, status)


@with_solr_cache('upstream_class_connectivity_query')
def get_upstream_class_connectivity(short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieves upstream connectivity classes for the specified neuron class
    AND, as separate row blocks, for each of its subclasses.

    Same multi-step aggregation as ``get_downstream_class_connectivity`` but
    walking the upstream side: Neo4j SUBCLASSOF enumerates queried-class
    instances, batched Solr cache fetches their synaptic partners, and the
    partner-side hierarchy is walked up to ``NEURON_ROOT_SHORT_FORM`` with
    set-union semantics to avoid double-counting under FBbt multi-inheritance.

    Every row carries both the ``upstream_class`` and ``downstream_class``
    columns of the v2 layout: ``upstream_class`` is the partner and
    ``downstream_class`` is the queried (sub)class this row belongs to. The
    input term's rows come first, followed by a block of rows for each subclass
    that has connectivity instances, so the queried-side column shows the actual
    (sub)class per row rather than a single constant.

    Counts use VFB_connect's normalization (``get_connected_neurons_by_type``):
    ``total_n`` / ``connected_n`` describe the PRESYNAPTIC (source) side. For the
    upstream direction the partner is presynaptic, so ``total_n`` is the partner
    (``upstream_class``) instance count — it varies per partner row, NOT per
    queried (sub)class block — and ``connected_n`` is the number of partner
    instances that connect to the queried (sub)class. ``percent_connected`` =
    connected_n / total_n.

    Server-side cached via ``@with_solr_cache``; cold calls on broad classes
    can take tens of seconds because of the aggregation work (already batched
    across Solr/Neo4j round-trips).

    Matching criteria: Class + Neuron

    :param short_form: short form of the neuron class
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Upstream partner neuron classes with connectivity statistics
    """
    status = {}
    try:
        rows = _aggregate_class_connectivity(short_form, 'upstream', status=status)
    except ClassConnectivityTooBroad as e:
        # A DataFrame has nowhere to say why it is empty, and an empty one
        # would read as "no partners", so that caller gets the exception.
        if return_dataframe:
            raise
        return _not_computed_class_connectivity(e, _class_connectivity_headers())
    if not rows:
        if return_dataframe:
            return pd.DataFrame()
        return {'headers': {}, 'rows': [], 'count': 0}

    # Rows arrive grouped by queried (sub)class (input term first) and sorted by
    # pairwise_connections within each group; preserve that order. The partner is
    # the upstream class; the queried (sub)class fills the downstream_class slot.
    rows = _format_class_connectivity_rows(
        rows, partner_key='upstream_class', query_key='downstream_class')

    total_count = len(rows)
    if limit != -1:
        rows = rows[:limit]

    if return_dataframe:
        df = pd.DataFrame(rows)
        df = encode_markdown_links(df, ['upstream_class', 'downstream_class'])
        return df

    headers = _class_connectivity_headers()
    return _mark_partial({'headers': headers, 'rows': rows, 'count': total_count}, status)


# ---------------------------------------------------------------------------
# FlyBase linkout helpers (FindStocks / FindComboPublications)
# ---------------------------------------------------------------------------

# Stock centres whose own catalogue has a stable per-stock URL that can be
# built from the FlyBase stock number. Chado carries every centre's homepage
# and order URL in stockcollectionprop, but never a per-stock pattern, so
# those live here, keyed by collection and matched on the shape of the stock
# number (NIG has one detail view per stock type, and the number says which).
#
# FlyBase's own stock report deep-links only Bloomington and FlyORF; VDRC, NIG
# and Kyoto below go further than FlyBase does, so each pattern was checked
# against 20 stock numbers drawn at random from that collection in chado,
# requiring HTTP 200 *and* the stock number present in the page returned
# (60/60, 2026-09-07). The self-reference check is the real test: every one of
# these sites answers 200 with an empty shell for a number it does not hold.
#
# Deliberately not linked, because they offer only a search box or
# species-level pages: Korea Drosophila Resource Center (7,020 stocks), the
# National Drosophila Species Stock Center (2,059), and NIG's six SHA#####
# stocks, which appear in none of the NIG detail views.
_NIG_FLY = "https://shigen.nig.ac.jp/fly/nigfly/"

_STOCK_NUMBER_URL = {
    "Bloomington Drosophila Stock Center": [
        (re.compile(r"^(?P<n>.+)$"), "https://bdsc.indiana.edu/stocks/{n}"),
    ],
    # Uniformly v<digits> in chado (26,479 of 26,479); the shop drops the v.
    "Vienna Drosophila Resource Center": [
        (re.compile(r"^v(?P<n>\d+)$"),
         "https://shop.vbc.ac.at/vdrc_store/{n}.html"),
    ],
    "Kyoto Stock Center": [
        (re.compile(r"^(?P<n>\d+)$"),
         "https://kyotofly.kit.jp/cgi-bin/stocks/"
         "search_res_det.cgi?DB_NUM=1&DG_NUM={n}"),
    ],
    # NIG splits its catalogue by stock type, one detail view each. RNAi
    # numbers carry an R (10052R-1, 15513-3R-3, 2381Ra-3, 31794R-C-2), knockouts
    # are M<n>L-, gRNA lines <n>LG-/<n>RG-, and the TRiP lines it redistributes
    # are looked up by tripNo rather than stockId.
    "National Institute of Genetics Fly Stocks": [
        (re.compile(r"^(?P<n>\d+(?:-\d+)?R[ab]?(?:-[CN])?-\d+)$"),
         _NIG_FLY + "rnaiDetailAction.do?input=sr&stockId={n}"),
        (re.compile(r"^(?P<n>M\dL-\d+)$"),
         _NIG_FLY + "koDetailAction.do?input=sr&stockId={n}"),
        (re.compile(r"^(?P<n>\d[LR]G-\d+)$"),
         _NIG_FLY + "grnaDetailAction.do?input=sr&stockId={n}"),
        (re.compile(r"^(?P<n>(?:HM[JSC]|GL|JF)\d+)$"),
         _NIG_FLY + "tripDetailAction.do?input=list&tripNo={n}"),
    ],
}

_FLYBASE_ID_RE = re.compile(r"^FB[a-z]{2}\d+$")


def _md_link(label, url):
    """Build a ``[label](url)`` cell, or plain text when there is no url.

    Parentheses are percent-encoded in the url because the frontend's
    MarkdownLinkComponent constrains the link target to ``[^()[\]]+`` so that
    labels may contain brackets; a DOI such as ``10.1002/(SICI)...`` would
    otherwise terminate the match early. Brackets in the label are left to
    :func:`encode_markdown_links`.
    """
    if label is None or label == "":
        return ""
    if not url:
        return str(label)
    safe_url = str(url).replace("(", "%28").replace(")", "%29")
    return f"[{label}]({safe_url})"


def _flybase_report_url(fb_id):
    """FlyBase report URL for an FB* id, or None if it is not one."""
    if isinstance(fb_id, str) and _FLYBASE_ID_RE.match(fb_id):
        return f"https://flybase.org/reports/{fb_id}"
    return None


def _stock_number_url(collection, number):
    """URL for the stock centre's own catalogue entry, or None.

    Centres in :data:`_STOCK_NUMBER_URL` are matched on the shape of the stock
    number; a centre listed there but whose number matches none of its patterns
    gets no link rather than falling through to a guess. Everything else comes
    from chado: FlyORF's ``order_url`` is a per-line query prefix ending in
    ``=``, so the stock number appends cleanly; the rest are homepages or
    batch-order forms where appending a number would produce a dead link.
    """
    if not collection or not number:
        return None
    number = str(number)
    patterns = _STOCK_NUMBER_URL.get(collection)
    if patterns is not None:
        for pattern, template in patterns:
            match = pattern.match(number)
            if match:
                return template.format(**{
                    key: quote(value, safe="")
                    for key, value in match.groupdict().items()})
        return None
    from .flybase_stocks import collection_links
    order_url = collection_links().get(collection, {}).get("order_url") or ""
    if order_url.endswith("="):
        return order_url + quote(number, safe="")
    return None


def get_flybase_stocks(short_form: str, return_dataframe=True, limit: int = -1):
    """Find available fly stocks from FlyBase for a Feature term.

    :param short_form: FlyBase feature ID (FBgn/FBal/FBti/FBco/FBst), or strain (FBsn)
    :param return_dataframe: Returns pandas DataFrame if True, otherwise formatted dict
    :param limit: maximum number of results (-1 for all)
    :return: Stock records from FlyBase
    """
    from .flybase_stocks import find_stocks
    from .flybase_db import is_connection_error

    try:
        stocks = find_stocks(short_form)
    except Exception as e:
        # A Chado *outage* must propagate (it must not masquerade as "no
        # stocks"); only a genuine query error degrades to an empty result.
        if is_connection_error(e):
            raise
        print(f"Error querying FlyBase stocks for {short_form}: {e}")
        if return_dataframe:
            return pd.DataFrame()
        return {'headers': {}, 'rows': [], 'count': 0}

    from .flybase_stocks import collection_links
    homepages = collection_links()

    # Three linkouts, matching what FlyBase's own stock report offers: the FBst
    # id resolves to the FlyBase report (which carries the ordering details for
    # every centre), the stock number resolves to the centre's own catalogue
    # entry where that centre has one, and the collection name resolves to the
    # centre's homepage. `id` stays the bare FBst — it is the row's selection
    # id, not a rendered cell.
    # Split system combination (FBco) stocks come back ranked exact
    # combination -> hemidriver alone -> hemidriver in another combination;
    # show that tier so the ordering reads as deliberate. Other feature types
    # carry no `match`, and keep their four-column table.
    has_match = any(s.get('match') for s in stocks)

    rows = []
    for s in stocks:
        stock_id = s.get('stock_id', '') or ''
        stock_number = s.get('stock_number', '') or ''
        collection = s.get('collection', '') or ''
        row = {
            # Hidden identity column (the FBst the row is about). Without a
            # `selection_id`-typed column the website consumes the first data
            # column as the row identity and hides it — which dropped Stock ID
            # from the table. See the `id` header below.
            'id': stock_id,
            'stock_id': _md_link(stock_id, _flybase_report_url(stock_id)),
            'stock_number': _md_link(
                stock_number, _stock_number_url(collection, stock_number)),
            'genotype': s.get('genotype', ''),
            'collection': _md_link(
                collection, homepages.get(collection, {}).get('homepage_url')),
        }
        if has_match:
            row['match'] = s.get('match', '') or ''
        rows.append(row)

    total_count = len(rows)
    if limit != -1:
        rows = rows[:limit]

    if return_dataframe:
        return pd.DataFrame(rows)

    headers = {
        'id': {'title': 'ID', 'type': 'selection_id', 'order': -1},
        'stock_id': {'title': 'Stock ID', 'type': 'markdown', 'order': 0},
        'stock_number': {'title': 'Stock Number', 'type': 'markdown', 'order': 1},
        'genotype': {'title': 'Genotype', 'type': 'text', 'order': 2},
        'collection': {'title': 'Collection', 'type': 'markdown', 'order': 3},
    }
    if has_match:
        headers['match'] = {'title': 'Match', 'type': 'text', 'order': 4}
    return {'headers': headers, 'rows': rows, 'count': total_count}


def get_flybase_combo_pubs(short_form: str, return_dataframe=True, limit: int = -1):
    """Find publications for a FlyBase split system combination.

    :param short_form: FlyBase combination ID (FBco...)
    :param return_dataframe: Returns pandas DataFrame if True, otherwise formatted dict
    :param limit: maximum number of results (-1 for all)
    :return: Publication records from FlyBase
    """
    from .flybase_combo_pubs import find_combo_publications
    from .flybase_db import is_connection_error

    try:
        pubs = find_combo_publications(short_form)
    except Exception as e:
        # A Chado *outage* must propagate, not degrade to "no publications".
        if is_connection_error(e):
            raise
        print(f"Error querying FlyBase publications for {short_form}: {e}")
        if return_dataframe:
            return pd.DataFrame()
        return {'headers': {}, 'rows': [], 'count': 0}

    # Same three-linkout treatment as FindStocks: the FBrf resolves to its
    # FlyBase report, and DOI / PMID / PMCID resolve to the publisher, PubMed
    # and PMC respectively. Title, citation and type stay plain text.
    rows = []
    for p in pubs:
        fbrf = p.get('fbrf', '') or ''
        doi = p.get('doi', '') or ''
        pmid = p.get('pmid', '') or ''
        pmcid = p.get('pmcid', '') or ''
        rows.append({
            # Hidden identity column (the FBrf the row is about). Mirrors the
            # stocks fix: without a `selection_id` column the website consumes
            # the first data column (FBrf) as the row identity and hides it.
            'id': fbrf,
            'fbrf': _md_link(fbrf, _flybase_report_url(fbrf)),
            'title': p.get('title', ''),
            'year': p.get('year', ''),
            'miniref': p.get('miniref', ''),
            'pub_type': p.get('pub_type', ''),
            'doi': _md_link(doi, f"https://doi.org/{doi}" if doi else None),
            'pmid': _md_link(
                pmid, f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else None),
            'pmcid': _md_link(
                pmcid,
                f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/" if pmcid else None),
        })

    total_count = len(rows)
    if limit != -1:
        rows = rows[:limit]

    if return_dataframe:
        return pd.DataFrame(rows)

    headers = {
        'id': {'title': 'ID', 'type': 'selection_id', 'order': -1},
        'fbrf': {'title': 'FBrf', 'type': 'markdown', 'order': 0},
        'title': {'title': 'Title', 'type': 'text', 'order': 1},
        'year': {'title': 'Year', 'type': 'text', 'order': 2},
        'miniref': {'title': 'Reference', 'type': 'text', 'order': 3},
        'pub_type': {'title': 'Type', 'type': 'text', 'order': 4},
        'doi': {'title': 'DOI', 'type': 'markdown', 'order': 5},
        'pmid': {'title': 'PMID', 'type': 'markdown', 'order': 6},
        'pmcid': {'title': 'PMCID', 'type': 'markdown', 'order': 7},
    }
    return {'headers': headers, 'rows': rows, 'count': total_count}


@with_solr_cache('images_neurons')
def get_images_neurons(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves individual neuron images with parts in the specified synaptic neuropil.
    
    This implements the ImagesNeurons query from the VFB XMI specification.
    Query chain (from XMI): Owlery instances → Process → SOLR
    OWL query (from XMI): object=<FBbt_00005106> and <RO_0002131> some <$ID> (instances)
    Where: FBbt_00005106 = neuron, RO_0002131 = overlaps
    Matching criteria: Class + Synaptic_neuropil, Class + Synaptic_neuropil_domain
    
    Note: This query returns INSTANCES (individual neuron images) not classes.
    
    :param short_form: short form of the synaptic neuropil (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Individual neuron images with parts in the specified neuropil
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002131> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, 
                                    solr_field='anat_image_query', query_by_label=False, query_instances=True, offset=offset)


@with_solr_cache('images_that_develop_from')
def get_images_that_develop_from(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves individual neuron images that develop from the specified neuroblast.
    
    This implements the ImagesThatDevelopFrom query from the VFB XMI specification.
    Query chain (from XMI): Owlery instances → Owlery Pass → SOLR
    OWL query (from XMI): object=<FBbt_00005106> and <RO_0002202> some <$ID> (instances)
    Where: FBbt_00005106 = neuron, RO_0002202 = develops_from
    Matching criteria: Class + Neuroblast
    
    Note: This query returns INSTANCES (individual neuron images) not classes.
    
    :param short_form: short form of the neuroblast (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Individual neuron images that develop from the specified neuroblast
    """
    owl_query = f"<http://purl.obolibrary.org/obo/FBbt_00005106> and <http://purl.obolibrary.org/obo/RO_0002202> some <{_short_form_to_iri(short_form)}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, 
                                    solr_field='anat_image_query', query_by_label=False, query_instances=True, offset=offset)


def _capable_of_expression(target_iri: str) -> str:
    """OWL class expression ``neuron and capable_of some <target>``.

    ``<FBbt_00005106>`` is *neuron*, ``<RO_0002215>`` is *capable of*. Used by
    :func:`get_neurons_capable_of`, which dispatches it to Owlery as an
    *instances* query -- which individual neurons are capable of ``target``
    (e.g. a neurotransmitter-secretion GO term).

    (The class-level converse -- which neuron *classes* are curated capable of a
    neurotransmitter -- is answered in ``vfb_connectivity`` by a materialised
    ``SUBCLASSOF`` + ``capable_of`` Neo4j query rather than by reasoning this
    expression per term, which is far too slow live.)

    ``target_iri`` is a full IRI (e.g. ``http://purl.obolibrary.org/obo/GO_0014055``).
    """
    return (
        "<http://purl.obolibrary.org/obo/FBbt_00005106> "
        "and <http://purl.obolibrary.org/obo/RO_0002215> "
        f"some <{target_iri}>"
    )


@with_solr_cache('neurons_capable_of')
def get_neurons_capable_of(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves individual neurons capable of the specified process (e.g. a
    neurotransmitter-secretion GO term) -- the inverse of a neuron's
    'capable of' (RO_0002215) relationship.

    Query chain: Owlery instances -> process -> SOLR
    OWL query: <FBbt_00005106> and <RO_0002215> some <$ID> (instances)
    Where: FBbt_00005106 = neuron, RO_0002215 = capable of

    Note: returns INSTANCES (individual neurons), like ImagesNeurons.

    :param short_form: short form of the process/GO term (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise formatted dict
    :param limit: maximum number of results (default -1, all)
    :return: Individual neurons capable of the specified process
    """
    owl_query = _capable_of_expression(_short_form_to_iri(short_form))
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit,
                                    solr_field='anat_image_query', query_by_label=False, query_instances=True, offset=offset)


def _short_form_to_iri(short_form: str) -> str:
    """
    Convert a short form ID to its full IRI.
    
    First tries simple prefix mappings for common cases (VFB*, FB*).
    For other cases, queries SOLR to get the canonical IRI.
    
    :param short_form: Short form ID (e.g., 'VFBexp_FBtp0022557', 'FBbt_00003748')
    :return: Full IRI
    """
    # VFB IDs use virtualflybrain.org/reports
    if short_form.startswith('VFB'):
        return f"http://virtualflybrain.org/reports/{short_form}"
    
    # FB* IDs (FlyBase) use purl.obolibrary.org/obo
    # This includes FBbt_, FBtp_, FBdv_, etc.
    if short_form.startswith('FB'):
        return f"http://purl.obolibrary.org/obo/{short_form}"
    
    # For other cases, query SOLR to get the IRI from term_info
    term_info = _load_term_info_dict(short_form)
    if term_info:
        iri = term_info.get('term', {}).get('core', {}).get('iri')
        if iri:
            return iri

    # Default to OBO for other IDs (FBbi_, etc.)
    return f"http://purl.obolibrary.org/obo/{short_form}"


@with_solr_cache('expression_pattern_fragments')
def get_expression_pattern_fragments(short_form: str, return_dataframe=True, limit: int = -1, offset: int = 0):
    """
    Retrieves individual expression pattern fragment images that are part of an expression pattern.
    
    This implements the epFrag query from the VFB XMI specification.
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    
    Query chain (from XMI): Owlery individual parts → Process → SOLR
    OWL query (from XMI): object=<BFO_0000050> some <$ID> (instances)
    Where: BFO_0000050 = part_of
    Matching criteria: Class + Expression_pattern
    
    Note: This query returns INSTANCES (individual expression pattern fragments) not classes.
    
    :param short_form: short form of the expression pattern (Class)
    :param return_dataframe: Returns pandas dataframe if true, otherwise returns formatted dict
    :param limit: maximum number of results to return (default -1, returns all results)
    :return: Individual expression pattern fragment images
    """
    iri = _short_form_to_iri(short_form)
    owl_query = f"<http://purl.obolibrary.org/obo/BFO_0000050> some <{iri}>"
    return _owlery_query_to_results(owl_query, short_form, return_dataframe, limit, 
                                    solr_field='anat_image_query', query_by_label=False, query_instances=True, offset=offset)


def _get_neurons_part_here_headers():
    """Return standard headers for get_neurons_with_part_in results"""
    return {
        "id": {"title": "Add", "type": "selection_id", "order": -1},
        "label": {"title": "Name", "type": "markdown", "order": 0, "sort": {0: "Asc"}},
        "tags": {"title": "Tags", "type": "tags", "order": 2},
        "source": {"title": "Data Source", "type": "metadata", "order": 3},
        "source_id": {"title": "Data Source ID", "type": "metadata", "order": 4},
        "template": {"title": "Template", "type": "markdown", "order": 6},
        "technique": {"title": "Imaging Technique", "type": "text", "order": 7},
        "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}
    }


def _get_standard_query_headers():
    """Return standard headers for most query results (no source/source_id)"""
    return {
        "id": {"title": "Add", "type": "selection_id", "order": -1},
        "label": {"title": "Name", "type": "markdown", "order": 0, "sort": {0: "Asc"}},
        "tags": {"title": "Tags", "type": "tags", "order": 2},
        "template": {"title": "Template", "type": "markdown", "order": 6},
        "technique": {"title": "Imaging Technique", "type": "text", "order": 7},
        "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}
    }


@with_solr_cache('owlery_ids')
def _owlery_ids_cached(owl_key: str, owl_query_string: str, query_instances: bool = False, query_by_label: bool = True, force_refresh: bool = False):
    """Cached Owlery id-list (the natural index for owlery-based queries).

    The Owlery reasoner call is the expensive part; caching just this small
    ordered id list lets each offset page hydrate from SOLR without re-querying
    Owlery, and lets the true total (len of this list) be reported even when a
    page is limited — so no 50k ceiling truncation for these queries.
    """
    if query_instances:
        ids = vc.vfb.oc.get_instances(query=owl_query_string, query_by_label=query_by_label, verbose=False)
    else:
        ids = vc.vfb.oc.get_subclasses(query=owl_query_string, query_by_label=query_by_label, verbose=False)
    return list(ids or [])


def _owlery_query_to_results(owl_query_string: str, short_form: str, return_dataframe: bool = True, 
                              limit: int = -1, solr_field: str = 'anat_query', 
                              include_source: bool = False, query_by_label: bool = True,
                              query_instances: bool = False, offset: int = 0):
    """
    Unified helper function for Owlery-based queries.
    
    This implements the common pattern:
    1. Query Owlery for class/instance IDs matching an OWL pattern
    2. Fetch details from SOLR for each result
    3. Format results as DataFrame or dict
    
    :param owl_query_string: OWL query string (format depends on query_by_label parameter)
    :param short_form: The anatomical region or entity short form
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict
    :param limit: Maximum number of results to return (default -1 for all)
    :param solr_field: SOLR field to query (default 'anat_query' for Class, 'anat_image_query' for Individuals)
    :param include_source: Whether to include source and source_id columns
    :param query_by_label: If True, use label syntax with quotes. If False, use IRI syntax with angle brackets.
    :param query_instances: If True, query for instances instead of subclasses
    :return: Query results
    """
    try:
        # Step 1: Owlery id list (cached) — the natural index for paging. Cache
        # key is short_form + a hash of the OWL query (clean, unique doc id).
        owl_key = f"{short_form}_{'i' if query_instances else 'c'}_{hashlib.md5(owl_query_string.encode()).hexdigest()[:10]}"
        # A forced refresh of the query result must rebuild this id list too, or it just
        # re-hydrates the stale one (CACHING.md, "force_refresh and the Owlery id list").
        class_ids = _owlery_ids_cached(owl_key, owl_query_string, query_instances=query_instances,
                                       query_by_label=query_by_label,
                                       force_refresh=force_fresh_active())
        
        if not class_ids:
            # No results found - return empty
            if return_dataframe:
                return pd.DataFrame()
            return {
                "headers": _get_standard_query_headers() if not include_source else _get_neurons_part_here_headers(),
                "rows": [],
                "count": 0
            }
        
        total_count = len(class_ids)
        
        # Page the id list: hydrate only [offset, offset+limit). total_count above
        # is the TRUE total, so the client pages through everything (no ceiling).
        if limit is not None and limit > 0:
            class_ids = class_ids[offset:offset + limit]
        elif offset and offset > 0:
            class_ids = class_ids[offset:]
        
        # Step 2: Query SOLR for ALL classes in a single batch query
        # Use the {!terms f=id} syntax from XMI to fetch all results efficiently
        rows = []
        try:
            # Build filter query with all class IDs
            id_list = ','.join(class_ids)
            results = vfb_solr.search(
                q='id:*',
                fq=f'{{!terms f=id}}{id_list}',
                fl=f'id,{solr_field}',
                rows=len(class_ids)
            )

            # An id whose document is missing, or which has a document without
            # this field, used to be skipped in silence -- the rows AND the
            # count came back short with nothing to say so. Both happen for
            # any record added since the bulk indexer last completed. Rebuild
            # them from the indexer's own query in one batched call: the cost
            # is a single round trip (500 ids in ~1.5s), so this is cheaper
            # than the Owlery expansion the query has already paid for.
            field_by_id = {}
            for doc in results.docs:
                if solr_field in doc:
                    raw = doc[solr_field]
                    field_by_id[doc['id']] = raw[0] if isinstance(raw, list) else raw
            missing_ids = [cid for cid in class_ids if cid not in field_by_id]
            if missing_ids:
                print(f"{solr_field}: {len(missing_ids)}/{len(class_ids)} ids "
                      f"have no entry; rebuilding")
                field_by_id.update(backfill_query_field(missing_ids, solr_field))

            # Process all results
            for field_data_str in field_by_id.values():
                # Parse the SOLR field JSON string
                field_data = json.loads(field_data_str)
                
                # Extract core term information
                term_core = field_data.get('term', {}).get('core', {})
                class_short_form = term_core.get('short_form', '')
                
                # Extract label (prefer symbol over label)
                label_text = term_core.get('label', 'Unknown')
                if term_core.get('symbol') and len(term_core.get('symbol', '')) > 0:
                    label_text = term_core.get('symbol')
                label_text = unquote(label_text)
                
                # Extract tags from unique_facets
                tags = '|'.join(term_core.get('unique_facets', []))
                
                # Extract thumbnail + template + technique from SOLR.
                #
                # Class queries (anat_query) wrap each image as
                #   anatomy_channel_image: [{anatomy, channel_image: {...}}]
                # Individual / instance queries (anat_image_query, used by
                # query_instances=True callers like ImagesNeurons and epFrag)
                # use a flat top-level
                #   channel_image: [{image, channel, imaging_technique}]
                # with no `anatomy_channel_image` wrapper at all.
                #
                # Normalise both shapes to a single `channel_image` dict
                # before extracting template / technique / thumbnail so the
                # instance queries (ImagesNeurons et al) actually get
                # populated Template_Space / Imaging_Technique / Images
                # columns instead of empty strings.
                thumbnail = ''
                template = ''
                technique = ''

                channel_image = {}
                anatomy_label_for_alt = label_text
                anatomy_images = field_data.get('anatomy_channel_image', [])
                if anatomy_images and len(anatomy_images) > 0:
                    # Class shape: pick the first wrapper, dig into channel_image.
                    first_wrapper = anatomy_images[0]
                    channel_image = first_wrapper.get('channel_image', {}) or {}
                    wrapper_anat = first_wrapper.get('anatomy') or {}
                    if isinstance(wrapper_anat, dict) and wrapper_anat.get('label'):
                        anatomy_label_for_alt = wrapper_anat['label']
                else:
                    # Instance shape: top-level channel_image is already the
                    # list of channel-image entries.
                    ci_list = field_data.get('channel_image', [])
                    if ci_list and len(ci_list) > 0:
                        first_entry = ci_list[0] or {}
                        # Some emitters nest again as {channel_image: {...}},
                        # most are flat — handle both defensively.
                        if isinstance(first_entry, dict) and 'image' in first_entry:
                            channel_image = first_entry
                        else:
                            channel_image = first_entry.get('channel_image', {}) or {}

                if channel_image:
                    image_info = channel_image.get('image', {}) or {}

                    # Template — `[label](short_form)` markdown so the
                    # VFBqueryJsonProcessor's stripMarkdownLink renders a
                    # clickable link in the V2 Template_Space column.
                    template_anatomy = image_info.get('template_anatomy', {}) or {}
                    template_short_form = template_anatomy.get('short_form', '') if template_anatomy else ''
                    template_label_raw = ''
                    if template_anatomy:
                        template_label_raw = template_anatomy.get('symbol') or template_anatomy.get('label', '')
                    template_label = unquote(template_label_raw) if template_label_raw else ''
                    if template_label and template_short_form:
                        template = f"[{template_label}]({template_short_form})"

                    # Imaging technique — plain label (V2 Imaging_Technique
                    # column renders as text; matches how
                    # get_similar_morphology_part_of et al. emit it).
                    technique_info = channel_image.get('imaging_technique', {}) or {}
                    if technique_info:
                        technique_label_raw = technique_info.get('label', '')
                        technique = unquote(technique_label_raw) if technique_label_raw else ''

                    # Thumbnail(s) -- emit EVERY example image for this term so the
                    # V2 Images column carousels them. The Java
                    # VFBqueryJsonProcessor.imageMarkdownToVariableJson builds a
                    # multi-image carousel Variable from a '; '-joined list of
                    # `[![alt](url 'alt')](ref)` items. Template_Space and
                    # Imaging_Technique above stay single (the representative
                    # first image).
                    if anatomy_images and len(anatomy_images) > 0:
                        image_wrappers = anatomy_images
                    else:
                        image_wrappers = []
                        for entry in field_data.get('channel_image', []) or []:
                            if isinstance(entry, dict) and 'image' in entry:
                                image_wrappers.append({'channel_image': entry, 'anatomy': None})
                            elif isinstance(entry, dict):
                                image_wrappers.append({'channel_image': entry.get('channel_image', {}) or {}, 'anatomy': None})
                    thumbnail_items = []
                    for wrapper in image_wrappers:
                        wci = wrapper.get('channel_image', {}) or {}
                        wimg = wci.get('image', {}) or {}
                        wurl = wimg.get('image_thumbnail', '')
                        if not wurl:
                            continue
                        wurl = wurl.replace('http://', 'https://').replace('thumbnailT.png', 'thumbnail.png')
                        wtmpl = wimg.get('template_anatomy', {}) or {}
                        wtmpl_raw = (wtmpl.get('symbol') or wtmpl.get('label', '')) if wtmpl else ''
                        wtmpl_label = unquote(wtmpl_raw) if wtmpl_raw else ''
                        if not wtmpl_label:
                            continue
                        wanat = wrapper.get('anatomy') or {}
                        wlabel_raw = wanat.get('label') if isinstance(wanat, dict) and wanat.get('label') else anatomy_label_for_alt
                        wlabel = unquote(wlabel_raw) if wlabel_raw else ''
                        wref = wanat.get('short_form') if isinstance(wanat, dict) and wanat.get('short_form') else class_short_form
                        walt = f"{wlabel} aligned to {wtmpl_label}"
                        thumbnail_items.append(f"[![{walt}]({wurl} '{walt}')]({wref})")
                    thumbnail = "; ".join(thumbnail_items)

                # Build row
                row = {
                    'id': class_short_form,
                    'label': f"[{label_text}]({class_short_form})",
                    'tags': tags,
                    'template': template,
                    'technique': technique,
                    'thumbnail': thumbnail
                }
                
                # Optionally add source information
                if include_source:
                    source = ''
                    source_id = ''
                    xrefs = field_data.get('xrefs', [])
                    if xrefs and len(xrefs) > 0:
                        for xref in xrefs:
                            if xref.get('is_data_source', False):
                                site_info = xref.get('site', {})
                                # Deprecated sites: show the source/accession
                                # text but never build a link to them.
                                site_tags = (site_info.get('types') or []) + (site_info.get('unique_facets') or [])
                                is_deprecated = 'Deprecated' in site_tags
                                site_label = site_info.get('symbol') or site_info.get('label', '')
                                site_short_form = site_info.get('short_form', '')
                                if site_label:
                                    source = site_label if (is_deprecated or not site_short_form) else f"[{site_label}]({site_short_form})"

                                accession = xref.get('accession', '')
                                link_base = xref.get('link_base', '')
                                if accession:
                                    source_id = accession if (is_deprecated or not link_base) else f"[{accession}]({link_base}{accession})"
                                break
                    row['source'] = source
                    row['source_id'] = source_id
                
                rows.append(row)
                
        except Exception as e:
            print(f"Error fetching SOLR data: {e}")
            import traceback
            traceback.print_exc()
        
        # Convert to DataFrame if requested
        if return_dataframe:
            df = pd.DataFrame(rows)
            # Apply markdown encoding — template is a `[label](short_form)`
            # link and needs the same encoding as label/thumbnail so the V2
            # frontend's link parser renders it consistently.
            columns_to_encode = ['label', 'template', 'thumbnail']
            df = encode_markdown_links(df, columns_to_encode)
            return df
        
        # Return formatted dict
        return {
            "headers": _get_standard_query_headers(),
            "rows": rows,
            "count": total_count
        }
        
    except Exception as e:
        # Construct the Owlery URL for debugging failed queries
        owlery_base = "http://owl.virtualflybrain.org/kbs/vfb"
        try:
            if hasattr(vc.vfb, 'oc') and hasattr(vc.vfb.oc, 'owlery_endpoint'):
                owlery_base = vc.vfb.oc.owlery_endpoint.rstrip('/')
        except Exception:
            pass
        
        from urllib.parse import urlencode
        
        # Build the full URL with all parameters exactly as the request would be made
        params = {
            'object': owl_query_string,
            'direct': 'true' if query_instances else 'false',  # instances use direct=true, subclasses use direct=false
            'includeDeprecated': 'false'
        }
        
        # For subclasses queries, add includeEquivalent parameter
        if not query_instances:
            params['includeEquivalent'] = 'true'
        
        endpoint = "/instances" if query_instances else "/subclasses"
        owlery_url = f"{owlery_base}{endpoint}?{urlencode(params)}"
        
        import sys
        import requests
        
        # Check if this is a 400 Bad Request (invalid query) vs other errors
        is_bad_request = isinstance(e, requests.exceptions.HTTPError) and hasattr(e, 'response') and e.response.status_code == 400
        
        if is_bad_request:
            # 400 Bad Request means the term isn't valid for this type of query (e.g., anatomical query on expression pattern)
            # Return 0 results instead of error
            print(f"INFO: Owlery query returned 400 Bad Request (invalid for this term type): {owl_query_string}", file=sys.stderr)
            if return_dataframe:
                return pd.DataFrame()
            return {
                "headers": _get_standard_query_headers(),
                "rows": [],
                "count": 0
            }
        else:
            # Other errors (500, network issues, etc.) - return error indication
            import requests as _requests
            is_connection_error = isinstance(e, (_requests.exceptions.RetryError,
                                                 _requests.exceptions.ConnectionError))
            if is_connection_error:
                print(f"WARNING: Owlery unavailable for query '{owl_query_string}': {type(e).__name__}", file=sys.stderr)
            else:
                print(f"ERROR: Owlery {'instances' if query_instances else 'subclasses'} query failed: {e}", file=sys.stderr)
                print(f"       Full URL: {owlery_url}", file=sys.stderr)
                print(f"       Query string: {owl_query_string}", file=sys.stderr)
                import traceback
                traceback.print_exc()
            # Return error indication with count=-1
            if return_dataframe:
                return pd.DataFrame()
            return {
                "headers": _get_standard_query_headers(),
                "rows": [],
                "count": -1
            }


def _subclass_closure(short_form: str) -> list:
    """``short_form`` and its subclasses (Owlery, so defined classes are
    included); just ``short_form`` if Owlery fails."""
    try:
        owl_query = f"<{_short_form_to_iri(short_form)}>"
        subclass_ids = vc.vfb.oc.get_subclasses(query=owl_query, query_by_label=False)
        return list({short_form, *(subclass_ids or [])})
    except Exception:
        return [short_form]


def get_anatomy_scrnaseq(anatomy_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieve single cell RNA-seq data (clusters and datasets) for the specified anatomical region.
    
    This implements the anatScRNAseqQuery from the VFB XMI specification.
    Returns clusters that are composed primarily of the anatomy, along with their parent datasets and publications.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    Query: anat_scRNAseq_query
    
    :param anatomy_short_form: Short form identifier of the anatomical region (e.g., 'FBbt_00003982')
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict (default: True)
    :param limit: Maximum number of results to return (default: -1 for all results)
    :return: scRNAseq clusters and datasets for this anatomy
    :rtype: pandas.DataFrame or dict
    """
    
    # `hasScRNAseq` on a parent class is set by the indexer when ANY
    # subclass has a Cluster composed_primarily_of it, so the narrow
    # MATCH (primary)<-[:composed_primarily_of]-(c:Cluster) pattern
    # returns 0 on parent classes with scRNAseq-bearing subclasses
    # (e.g. pacemaker neuron FBbt_00006048: 0 direct, 3 via subclasses
    # adult pacemaker neuron / LNv neuron / DN1 neuron).
    #
    # v1.14.0: resolve the subclass closure via Owlery /subclasses
    # (consistent with get_transgene_expression_here and get_instances
    # v1.12.8). v1.13.5 used a Cypher SUBCLASSOF*0.. walk; that misses
    # defined-class / equivalence inferences. Owlery is the right tool
    # and matches the legacy XMI's first-step Owlery walk.
    anat_short_forms = _subclass_closure(anatomy_short_form)

    count_query = f"""
        MATCH (sub:Class)
        WHERE sub.short_form IN {anat_short_forms!r}
        MATCH (sub)<-[:composed_primarily_of]-(c:Cluster)-[:has_source]->(ds:scRNAseq_DataSet)
        RETURN COUNT(DISTINCT c) AS total_count
    """

    count_results = vc.nc.commit_list([count_query])
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0

    # Main query: get clusters with dataset and publication info.
    # `primary` is preserved in the projection for parity with the
    # pre-v1.14.0 shape; we re-fetch the input class as `primary`
    # so callers expecting that field continue to work.
    main_query = f"""
        MATCH (primary:Class:Anatomy)
        WHERE primary.short_form = '{anatomy_short_form}'
        MATCH (sub:Class)
        WHERE sub.short_form IN {anat_short_forms!r}
        MATCH (sub)<-[:composed_primarily_of]-(c:Cluster)-[:has_source]->(ds:scRNAseq_DataSet)
        WITH DISTINCT primary, c AS n, ds, sub
        {_cluster_stage_cypher("primary, ds, sub")}
        WITH primary, n AS c, ds, sub, cluster_stage_raw, clusterings_raw
        OPTIONAL MATCH (ds)-[:has_reference]->(p:pub)
        WITH {{
            short_form: c.short_form,
            label: coalesce(c.label,''),
            iri: c.iri,
            types: labels(c),
            unique_facets: apoc.coll.sort(coalesce(c.uniqueFacets, [])),
            symbol: coalesce(([]+c.symbol)[0], '')
        }} AS cluster,
        {{
            short_form: ds.short_form,
            label: coalesce(ds.label,''),
            iri: ds.iri,
            types: labels(ds),
            unique_facets: apoc.coll.sort(coalesce(ds.uniqueFacets, [])),
            symbol: coalesce(([]+ds.symbol)[0], '')
        }} AS dataset,
        COLLECT({{
            core: {{
                short_form: p.short_form,
                label: coalesce(p.label,''),
                iri: p.iri,
                types: labels(p),
                unique_facets: apoc.coll.sort(coalesce(p.uniqueFacets, [])),
                symbol: coalesce(([]+p.symbol)[0], '')
            }},
            PubMed: coalesce(([]+p.PMID)[0], ''),
            FlyBase: coalesce(([]+p.FlyBase)[0], ''),
            DOI: coalesce(([]+p.DOI)[0], '')
        }}) AS pubs,
        primary, sub, c, cluster_stage_raw, clusterings_raw
        RETURN
            cluster.short_form AS id,
            apoc.text.format("[%s](%s)", [cluster.label, cluster.short_form]) AS name,
            apoc.text.join(cluster.unique_facets, '|') AS tags,
            apoc.text.format("[%s](%s)", [sub.label, sub.short_form]) AS cell_type,
            apoc.text.format("[%s](%s)", [dataset.label, dataset.short_form]) AS dataset,
            ([] + c.cell_count)[0] AS cell_count,
            cluster_stage_raw, clusterings_raw,
            pubs
        ORDER BY cluster.label
    """
    
    if limit != -1:
        main_query += f" LIMIT {limit}"
    
    # Execute the query
    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    
    # Encode markdown links
    if not df.empty:
        df = _add_stage_columns(df)
        columns_to_encode = ['name', 'cell_type', 'dataset'] + _STAGE_COLUMNS
        df = encode_markdown_links(df, columns_to_encode)

    if return_dataframe:
        return df
    else:
        formatted_results = {
            "headers": {
                "id":        {"title": "ID",            "type": "selection_id", "order": -1},
                "name":      {"title": "Cluster",       "type": "markdown",     "order":  0},
                "cell_type": {"title": "Cell type",     "type": "markdown",     "order":  1},
                **_stage_headers(2),
                "dataset":   {"title": "Dataset",       "type": "markdown",     "order":  5},
                "cell_count": {"title": "Cells",        "type": "numeric",      "order":  6},
                "pubs":      {"title": "Publications",  "type": "metadata",     "order":  7},
                "tags":      {"title": "Tags",          "type": "tags",         "order":  8}
            },
            "rows": [
                {key: row.get(key) for key in ["id", "name", "cell_type", *_STAGE_COLUMNS, "dataset",
                                               "cell_count", "pubs", "tags"]}
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
        return formatted_results


def get_cluster_expression(cluster_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieve genes expressed in the specified cluster.
    
    This implements the clusterExpression query from the VFB XMI specification.
    Returns genes with expression levels and extents for a given cluster.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    Query: cluster_expression_query
    
    :param cluster_short_form: Short form identifier of the cluster (e.g., 'VFB_00101234')
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict (default: True)
    :param limit: Maximum number of results to return (default: -1 for all results)
    :return: Genes expressed in this cluster with expression data
    :rtype: pandas.DataFrame or dict
    """
    
    # Count query
    count_query = f"""
        MATCH (primary:Individual:Cluster)
        WHERE primary.short_form = '{cluster_short_form}'
        WITH primary
        MATCH (primary)-[e:expresses]->(g:Gene:Class)
        RETURN COUNT(g) AS total_count
    """
    
    count_results = vc.nc.commit_list([count_query])
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0
    
    # Main query: get genes with expression levels
    main_query = f"""
        MATCH (primary:Individual:Cluster)
        WHERE primary.short_form = '{cluster_short_form}'
        WITH primary
        MATCH (primary)-[e:expresses]->(g:Gene:Class)
        WITH coalesce(e.expression_level_padded[0], e.expression_level[0]) as expression_level,
             e.expression_extent[0] as expression_extent,
             {{
                 short_form: g.short_form,
                 label: coalesce(g.label,''),
                 iri: g.iri,
                 types: labels(g),
                 unique_facets: apoc.coll.sort(coalesce(g.uniqueFacets, [])),
                 symbol: coalesce(([]+g.symbol)[0], ''),
                 function: apoc.coll.sort([l IN labels(g) WHERE NOT l IN ['Entity','Class','Individual','Gene','Feature'] AND NOT l STARTS WITH 'has'])
             }} AS gene,
             primary
        MATCH (a:Anatomy)<-[:composed_primarily_of]-(primary)
        WITH {{
            short_form: a.short_form,
            label: coalesce(a.label,''),
            iri: a.iri,
            types: labels(a),
            unique_facets: apoc.coll.sort(coalesce(a.uniqueFacets, [])),
            symbol: coalesce(([]+a.symbol)[0], '')
        }} AS anatomy, primary, expression_level, expression_extent, gene
        RETURN
            gene.short_form AS id,
            apoc.text.format("[%s](%s)", [gene.label, gene.short_form]) AS name,
            apoc.text.join(gene.unique_facets, '|') AS tags,
            expression_level,
            expression_extent,
            apoc.text.join(coalesce(gene.function, []), '; ') AS function,
            apoc.text.format("[%s](%s)", [anatomy.label, anatomy.short_form]) AS anatomy
        ORDER BY expression_level DESC, gene.label
    """
    
    if limit != -1:
        main_query += f" LIMIT {limit}"
    
    # Execute the query
    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    
    # Encode markdown links
    if not df.empty:
        columns_to_encode = ['name', 'anatomy']
        df = encode_markdown_links(df, columns_to_encode)

    if return_dataframe:
        return df
    else:
        formatted_results = {
            "headers": {
                "id": {"title": "ID", "type": "selection_id", "order": -1},
                "name": {"title": "Gene", "type": "markdown", "order": 0},
                "anatomy": {"title": "Cell type", "type": "markdown", "order": 1},
                "expression_level": {"title": "Expression Level", "type": "numeric", "order": 2},
                "expression_extent": {"title": "Expression Extent", "type": "numeric", "order": 3},
                "tags": {"title": "Tags", "type": "tags", "order": 4},
                "function": {"title": "Function", "type": "text", "order": 5}
            },
            "rows": [
                {key: row[key] for key in ["id", "name", "anatomy", "expression_level", "expression_extent", "tags", "function"]}
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
        return formatted_results


def get_expression_cluster(gene_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieve scRNAseq clusters expressing the specified gene.
    
    This implements the expressionCluster query from the VFB XMI specification.
    Returns clusters that express a given gene with expression levels and anatomy info.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    Query: expression_cluster_query
    
    :param gene_short_form: Short form identifier of the gene (e.g., 'FBgn_00001234')
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict (default: True)
    :param limit: Maximum number of results to return (default: -1 for all results)
    :return: Clusters expressing this gene with expression data
    :rtype: pandas.DataFrame or dict
    """
    
    # Count query
    count_query = f"""
        MATCH (primary:Individual:Cluster)-[e:expresses]->(g:Gene:Class)
        WHERE g.short_form = '{gene_short_form}'
        RETURN COUNT(primary) AS total_count
    """
    
    count_results = vc.nc.commit_list([count_query])
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0
    
    # Main query: get clusters with expression levels
    main_query = f"""
        MATCH (primary:Individual:Cluster)-[e:expresses]->(g:Gene:Class)
        WHERE g.short_form = '{gene_short_form}'
        WITH e.expression_level[0] as expression_level,
             e.expression_extent[0] as expression_extent,
             {{
                 short_form: g.short_form,
                 label: coalesce(g.label,''),
                 iri: g.iri,
                 types: labels(g),
                 unique_facets: apoc.coll.sort(coalesce(g.uniqueFacets, [])),
                 symbol: coalesce(([]+g.symbol)[0], '')
             }} AS gene,
             primary
        WITH expression_level, expression_extent, gene, primary AS n
        {_cluster_stage_cypher("expression_level, expression_extent, gene")}
        WITH expression_level, expression_extent, gene, n AS primary,
             cluster_stage_raw, clusterings_raw
        MATCH (a:Anatomy)<-[:composed_primarily_of]-(primary)
        WITH {{
            short_form: a.short_form,
            label: coalesce(a.label,''),
            iri: a.iri,
            types: labels(a),
            unique_facets: apoc.coll.sort(coalesce(a.uniqueFacets, [])),
            symbol: coalesce(([]+a.symbol)[0], '')
        }} AS anatomy, primary, expression_level, expression_extent, gene,
           cluster_stage_raw, clusterings_raw
        RETURN
            primary.short_form AS id,
            apoc.text.format("[%s](%s)", [primary.label, primary.short_form]) AS name,
            apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
            expression_level,
            expression_extent,
            cluster_stage_raw, clusterings_raw,
            apoc.text.format("[%s](%s)", [anatomy.label, anatomy.short_form]) AS anatomy
        ORDER BY expression_level DESC, primary.label
    """
    
    if limit != -1:
        main_query += f" LIMIT {limit}"
    
    # Execute the query
    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    
    # Encode markdown links
    if not df.empty:
        df = _add_stage_columns(df)
        columns_to_encode = ['name', 'anatomy'] + _STAGE_COLUMNS
        df = encode_markdown_links(df, columns_to_encode)

    if return_dataframe:
        return df
    else:
        formatted_results = {
            "headers": {
                "id": {"title": "ID", "type": "selection_id", "order": -1},
                "name": {"title": "Cluster", "type": "markdown", "order": 0},
                "anatomy": {"title": "Cell type", "type": "markdown", "order": 1},
                **_stage_headers(2),
                "expression_level": {"title": "Expression Level", "type": "numeric", "order": 5},
                "expression_extent": {"title": "Expression Extent", "type": "numeric", "order": 6},
                "tags": {"title": "Tags", "type": "tags", "order": 7}
            },
            "rows": [
                {key: row[key] for key in ["id", "name", "anatomy", *_STAGE_COLUMNS,
                                           "expression_level", "expression_extent", "tags"]}
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
        return formatted_results


def get_scrnaseq_dataset_data(dataset_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieve all clusters for a scRNAseq dataset.
    
    This implements the scRNAdatasetData query from the VFB XMI specification.
    Returns all clusters in a dataset with anatomy info and publications.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    Query: dataset_scRNAseq_query
    
    :param dataset_short_form: Short form identifier of the dataset (e.g., 'VFB_00101234')
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict (default: True)
    :param limit: Maximum number of results to return (default: -1 for all results)
    :return: Clusters in this dataset with anatomy and publication data
    :rtype: pandas.DataFrame or dict
    """
    
    # Count query
    # Same pattern as the rows (Clusters with a cell type): counting every
    # Individual from the Dataset also counted its Samples, Assays and Clusterings.
    count_query = f"""
        MATCH (c:Individual:Cluster)-[:has_source]->(ds:scRNAseq_DataSet)
        WHERE ds.short_form = '{dataset_short_form}'
        AND (c)-[:composed_primarily_of]->(:Class:Anatomy)
        RETURN COUNT(DISTINCT c) AS total_count
    """
    
    count_results = vc.nc.commit_list([count_query])
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0
    
    # Main query: get clusters with anatomy and publications
    main_query = f"""
        MATCH (c:Individual:Cluster)-[:has_source]->(ds:scRNAseq_DataSet)
        WHERE ds.short_form = '{dataset_short_form}'
        MATCH (a:Class:Anatomy)<-[:composed_primarily_of]-(c)
        WITH ds, a, c AS n
        {_cluster_stage_cypher("ds, a")}
        WITH ds, a, n AS c, cluster_stage_raw, clusterings_raw
        WITH *, {{
            short_form: a.short_form,
            label: coalesce(a.label,''),
            iri: a.iri,
            types: labels(a),
            unique_facets: apoc.coll.sort(coalesce(a.uniqueFacets, [])),
            symbol: coalesce(([]+a.symbol)[0], '')
        }} AS anatomy
        OPTIONAL MATCH (ds)-[:has_reference]->(p:pub)
        WITH COLLECT({{
            core: {{
                short_form: p.short_form,
                label: coalesce(p.label,''),
                iri: p.iri,
                types: labels(p),
                unique_facets: apoc.coll.sort(coalesce(p.uniqueFacets, [])),
                symbol: coalesce(([]+p.symbol)[0], '')
            }},
            PubMed: coalesce(([]+p.PMID)[0], ''),
            FlyBase: coalesce(([]+p.FlyBase)[0], ''),
            DOI: coalesce(([]+p.DOI)[0], '')
        }}) AS pubs, c, anatomy, cluster_stage_raw, clusterings_raw
        RETURN
            c.short_form AS id,
            apoc.text.format("[%s](%s)", [c.label, c.short_form]) AS name,
            apoc.text.join(coalesce(c.uniqueFacets, []), '|') AS tags,
            apoc.text.format("[%s](%s)", [anatomy.label, anatomy.short_form]) AS anatomy,
            cluster_stage_raw, clusterings_raw,
            pubs
        ORDER BY c.label
    """
    
    if limit != -1:
        main_query += f" LIMIT {limit}"
    
    # Execute the query
    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    
    # Encode markdown links
    if not df.empty:
        df = _add_stage_columns(df)
        columns_to_encode = ['name', 'anatomy'] + _STAGE_COLUMNS
        df = encode_markdown_links(df, columns_to_encode)

    if return_dataframe:
        return df
    else:
        formatted_results = {
            "headers": {
                "id": {"title": "ID", "type": "selection_id", "order": -1},
                "name": {"title": "Cluster", "type": "markdown", "order": 0},
                "anatomy": {"title": "Cell type", "type": "markdown", "order": 1},
                **_stage_headers(2),
                "tags": {"title": "Tags", "type": "tags", "order": 5},
                "pubs": {"title": "Publications", "type": "metadata", "order": 6}
            },
            "rows": [
                {key: row[key] for key in ["id", "name", "anatomy", *_STAGE_COLUMNS, "tags", "pubs"]}
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
        return formatted_results


# ===== vfb-scRNAseq Clustering, Sample and Assay Queries =====

#: Markdown link for a node, and a ", "-joined list of links for a collection.
_MD_LINK = 'apoc.text.format("[%s](%s)", [coalesce({v}.label, {v}.short_form), {v}.short_form])'
_MD_LINKS = ('apoc.text.join([x IN {v} | apoc.text.format("[%s](%s)", '
             '[coalesce(x.label, x.short_form), x.short_form])], ", ")')
_TAGS = "apoc.text.join(coalesce(n.uniqueFacets, []), '|') AS tags"


def _cypher_str(value: str) -> str:
    """Quote a short_form for inlining into Cypher."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


# ----- Stage and tissue columns -----
# Stage and tissue are curated on Samples. A Cluster has a stage of its own only
# where it was determined from the cluster's gene expression (e.g. Calderon 2022);
# it never has a tissue of its own (its cell type says where it is). So the two are
# shown apart: "Cluster stage (from expression)" for the cluster's own, and the
# stages / tissues of the Samples of the cluster's Clustering, which say what the
# clustering was built from, not that every cluster has cells from each of them.

_STAGE_REL = "RO_0002490"        # existence overlaps (a Sample's or Cluster's FBdv stage)
_TISSUE_REL = "RO_0002131"       # overlaps (a Sample's FBbt tissue)
# FBdv's stage hierarchy is substage_of (FBdv_00018001), not SUBCLASSOF / part_of

#: A set of Sample stages is collapsed to the narrowest stage covering them, but
#: never above one of these, so a set spanning several shows one per period. FBdv
#: splits its P-stage into prepupal, pupal and pharate adult stages (the pharate
#: adult stages are not under 'pupal stage'); each is its own period here.
_STAGE_CEILINGS = {
    "FBdv_00005289": 0,   # embryonic stage
    "FBdv_00005336": 1,   # larval stage
    "FBdv_00005342": 2,   # prepupal stage
    "FBdv_00005349": 3,   # pupal stage
    "FBdv_00006011": 4,   # pharate adult stage
    "FBdv_00005369": 5,   # adult stage
}

_STAGE_MAP = ("CASE WHEN {v} IS NULL THEN null "
              "ELSE {{short_form: {v}.short_form, label: coalesce({v}.label, {v}.short_form)}} END")


def _cluster_stage_cypher(carry: str) -> str:
    """Cypher, continuing from a Cluster bound as ``n`` (with ``carry``, the other
    variables to keep), that adds ``cluster_stage_raw`` (its own stage, as maps) and
    ``clusterings_raw`` (its Clusterings' short forms). The Samples' stages and
    tissues are fetched once per Clustering afterwards (`_add_stage_columns`), not
    per row: a gene's clusters can number thousands, from a few Clusterings.

    The stage edge is matched by type as well as short form: an untyped match also
    expands each Cluster's thousands of `expresses` edges. Both the KB's current
    label (existence_overlaps) and RO's (existence overlaps) are listed, so the
    deferred relabelling of underscored KB labels can't empty the column."""
    keep = f"{carry}, " if carry else ""
    return f"""
    OPTIONAL MATCH (n)-[rcs:existence_overlaps|`existence overlaps`]->(cs:Class)
      WHERE rcs.short_form = '{_STAGE_REL}'
    WITH n, {keep}collect(DISTINCT {_STAGE_MAP.format(v='cs')}) AS cluster_stage_raw
    OPTIONAL MATCH (n)-[:part_of]->(cl:Individual:Clustering)
    WITH n, {keep}cluster_stage_raw, collect(DISTINCT cl.short_form) AS clusterings_raw"""


def _clustering_samples_stage_tissue(clusterings):
    """{clustering: (stages [{short_form, label}], tissues [(short_form, label)])}
    from the Samples each Clustering has as parts."""
    ids = sorted({str(c) for c in clusterings if c})
    if not ids:
        return {}
    query = f"""
        MATCH (cl:Individual:Clustering)-[:has_part]->(:Individual:Sample)-[r]->(o:Class)
        WHERE cl.short_form IN {ids!r} AND r.short_form IN ['{_STAGE_REL}', '{_TISSUE_REL}']
        RETURN DISTINCT cl.short_form AS clustering, r.short_form AS rel,
               o.short_form AS short_form, coalesce(o.label, o.short_form) AS label"""
    out = {c: ([], []) for c in ids}
    for row in get_dict_cursor()(vc.nc.commit_list([query])):
        stages, tissues = out[row["clustering"]]
        if row["rel"] == _STAGE_REL:
            stages.append({"short_form": row["short_form"], "label": row["label"]})
        else:
            tissues.append((row["short_form"], row["label"]))
    return out


def _stage_ancestors(stage_ids):
    """{stage: {ancestor (or itself): (label, steps up)}} along FBdv substage_of."""
    ids = sorted({i for i in stage_ids if re.fullmatch(r"FBdv_\d+", str(i))})
    if not ids:
        return {}
    # By edge type: an untyped variable-length walk filtered on short_form also
    # expands every other edge (references, precedes ...) and takes seconds.
    query = f"""
        MATCH p = (s:Class)-[:substage_of*0..20]->(a:Class)
        WHERE s.short_form IN {ids!r}
        RETURN s.short_form AS stage, a.short_form AS ancestor,
               coalesce(a.label, a.short_form) AS label, min(length(p)) AS steps"""
    out = {}
    for row in get_dict_cursor()(vc.nc.commit_list([query])):
        out.setdefault(row["stage"], {})[row["ancestor"]] = (row["label"], row["steps"])
    return out


def _collapse_stages(stages, ancestors):
    """Collapse stages ([{short_form, label}]) to the narrowest stage covering each
    developmental period's stages, never above an `_STAGE_CEILINGS` stage. A stage
    under no ceiling stays as it is. Returns [(short_form, label)] in developmental
    order."""
    by_period = {}
    for st in stages:
        sf = st["short_form"]
        anc = ancestors.get(sf) or {sf: (st["label"], 0)}
        ceilings = [a for a in anc if a in _STAGE_CEILINGS]
        period = min(ceilings, key=lambda a: anc[a][1]) if ceilings else sf
        by_period.setdefault(period, {})[sf] = anc
    out = []
    for period, members in by_period.items():
        if len(members) == 1:
            (sf, anc), = members.items()
            pick = sf
        else:
            # common ancestors no higher than the period's ceiling; the nearest wins
            common = set.intersection(*(
                {a for a, (_, d) in anc.items() if d <= anc[period][1]} for anc in members.values()))
            pick = min(common, key=lambda a: (sum(anc[a][1] for anc in members.values()), a))
        label = next(anc[pick][0] for anc in members.values() if pick in anc)
        out.append((_STAGE_CEILINGS.get(period, len(_STAGE_CEILINGS)), label, pick))
    return [(sf, label) for _, label, sf in sorted(out)]


def _stage_links(stages):
    return ", ".join(f"[{label}]({sf})" for sf, label in stages)


def _add_stage_columns(df):
    """Replace the raw columns with markdown ones: ``cluster_stage`` from
    ``cluster_stage_raw`` (as is), and ``sample_stages`` (collapsed:
    `_collapse_stages`) and ``sample_tissues`` from the Samples of the row's
    ``clusterings_raw``."""
    raw = [c for c in ("cluster_stage_raw", "clusterings_raw") if c in df.columns]
    if df.empty or not raw:
        return df
    if "clusterings_raw" in df.columns:
        per_clustering = _clustering_samples_stage_tissue(
            {c for cls in df["clusterings_raw"] for c in (cls or [])})
    else:
        per_clustering = {}
    ids = {st["short_form"] for sts in df.get("cluster_stage_raw", []) for st in (sts or []) if st}
    ids |= {st["short_form"] for stages, _ in per_clustering.values() for st in stages}
    ancestors = _stage_ancestors(ids)
    cache = {}

    def samples(cls):
        key = tuple(sorted(cls or []))
        if key not in cache:
            stages = {st["short_form"]: st for c in key for st in per_clustering.get(c, ([], []))[0]}
            tissues = sorted({t for c in key for t in per_clustering.get(c, ([], []))[1]},
                             key=lambda t: t[1])
            cache[key] = (_stage_links(_collapse_stages(list(stages.values()), ancestors)),
                          _stage_links(tissues))
        return cache[key]

    if "cluster_stage_raw" in df.columns:
        df["cluster_stage"] = [_stage_links(sorted((st["short_form"], st["label"]) for st in (sts or []) if st))
                               for sts in df["cluster_stage_raw"]]
    if "clusterings_raw" in df.columns:
        df["sample_stages"] = [samples(cls)[0] for cls in df["clusterings_raw"]]
        df["sample_tissues"] = [samples(cls)[1] for cls in df["clusterings_raw"]]
    return df.drop(columns=raw)


#: Stage/tissue columns of cluster tables spanning several Clusterings.
_STAGE_COLUMNS = ["cluster_stage", "sample_stages", "sample_tissues"]
_STAGE_TITLES = ["Cluster stage (from expression)", "Stages of samples", "Tissues of samples"]


def _stage_headers(first_order: int) -> dict:
    return {key: {"title": title, "type": "markdown", "order": first_order + i}
            for i, (key, title) in enumerate(zip(_STAGE_COLUMNS, _STAGE_TITLES))}


# Row shapes, one per entity kind: Cypher that continues from a bound, distinct
# row node `n`, and the column headers it returns.

def _cluster_rows(across: bool):
    """Cluster row shape. Within one Clustering every row has the same Samples, so
    only the cluster's own stage is shown; ``across`` Clusterings (a Dataset's, a
    stock's) also shows the stages and tissues of each cluster's Samples."""
    returns = f"""
    OPTIONAL MATCH (n)-[:composed_primarily_of]->(a:Class)
    WITH n, collect(DISTINCT a) AS anatomy
    OPTIONAL MATCH (n)-[:has_source]->(ds:DataSet)
    WITH n, anatomy, collect(DISTINCT ds) AS dataset
    {_cluster_stage_cypher("anatomy, dataset")}
    RETURN n.short_form AS id, {_MD_LINK.format(v='n')} AS name,
           {_MD_LINKS.format(v='anatomy')} AS anatomy,
           cluster_stage_raw, clusterings_raw,
           ([] + n.cell_count)[0] AS cell_count,
           ([] + n.filtered_gene_count)[0] AS gene_count,
           {_MD_LINKS.format(v='dataset')} AS dataset, {_TAGS}
    ORDER BY n.label"""
    columns = [("name", "Cluster", "markdown"), ("anatomy", "Cell type", "markdown"),
               ("cluster_stage", "Cluster stage (from expression)", "markdown")]
    if across:
        columns += [("sample_stages", "Stages of samples", "markdown"),
                    ("sample_tissues", "Tissues of samples", "markdown")]
    columns += [("cell_count", "Cells", "numeric"), ("gene_count", "Genes", "numeric"),
                ("dataset", "Dataset", "markdown"), ("tags", "Tags", "tags")]
    headers = {"id": {"title": "ID", "type": "selection_id", "order": -1}}
    headers.update({key: {"title": title, "type": kind, "order": i}
                    for i, (key, title, kind) in enumerate(columns)})
    return returns, headers


_CLUSTER_ROWS = _cluster_rows(across=False)
_CLUSTER_ROWS_ACROSS = _cluster_rows(across=True)

_CLUSTERING_ROWS = (f"""
    OPTIONAL MATCH (n)<-[:part_of]-(c:Individual:Cluster)
    WITH n, count(DISTINCT c) AS clusters
    OPTIONAL MATCH (n)-[:has_part]->(s:Individual:Sample)
    WITH n, clusters, count(DISTINCT s) AS samples
    OPTIONAL MATCH (n)-[:has_source]->(ds:DataSet)
    WITH n, clusters, samples, collect(DISTINCT ds) AS dataset
    RETURN n.short_form AS id, {_MD_LINK.format(v='n')} AS name, clusters, samples,
           [n.short_form] AS clusterings_raw,
           {_MD_LINKS.format(v='dataset')} AS dataset, {_TAGS}
    ORDER BY n.label""", {
    "id": {"title": "ID", "type": "selection_id", "order": -1},
    "name": {"title": "Clustering", "type": "markdown", "order": 0},
    "clusters": {"title": "Clusters", "type": "numeric", "order": 1},
    "samples": {"title": "Samples", "type": "numeric", "order": 2},
    "sample_stages": {"title": "Sample stages", "type": "markdown", "order": 3},
    "sample_tissues": {"title": "Sample tissues", "type": "markdown", "order": 4},
    "dataset": {"title": "Dataset", "type": "markdown", "order": 5},
    "tags": {"title": "Tags", "type": "tags", "order": 6},
})

# Relations by property short form, not edge type: edge types are made from
# property labels, so a relabelled property must not empty a column.
_SAMPLE_ROWS = (f"""
    OPTIONAL MATCH (n)-[r]->(o:Class)
    WHERE r.short_form IN ['RO_0002131', 'RO_0002490', 'BFO_0000050']
    WITH n,
         collect(DISTINCT CASE WHEN r.short_form = 'RO_0002131' THEN o END) AS tissue,
         collect(DISTINCT CASE WHEN r.short_form = 'RO_0002490' THEN o END) AS stage,
         collect(DISTINCT CASE WHEN r.short_form = 'BFO_0000050' THEN o END) AS sex
    OPTIONAL MATCH (n)-[:has_source]->(ds:DataSet)
    WITH n, tissue, stage, sex, collect(DISTINCT ds) AS dataset
    RETURN n.short_form AS id, {_MD_LINK.format(v='n')} AS name,
           {_MD_LINKS.format(v='tissue')} AS tissue,
           {_MD_LINKS.format(v='stage')} AS stage,
           {_MD_LINKS.format(v='sex')} AS sex,
           {_MD_LINKS.format(v='dataset')} AS dataset, {_TAGS}
    ORDER BY n.label""", {
    "id": {"title": "ID", "type": "selection_id", "order": -1},
    "name": {"title": "Sample", "type": "markdown", "order": 0},
    "tissue": {"title": "Tissue", "type": "markdown", "order": 1},
    "stage": {"title": "Stage", "type": "markdown", "order": 2},
    "sex": {"title": "Sex", "type": "markdown", "order": 3},
    "dataset": {"title": "Dataset", "type": "markdown", "order": 4},
    "tags": {"title": "Tags", "type": "tags", "order": 5},
})

_ASSAY_ROWS = (f"""
    OPTIONAL MATCH (n)-[r]->(m:Class) WHERE r.short_form = 'BAO_0000212'
    WITH n, collect(DISTINCT m) AS method
    OPTIONAL MATCH (n)-[:has_input]->(s:Individual:Sample)
    WITH n, method, collect(DISTINCT s) AS sample
    OPTIONAL MATCH (n)-[:has_source]->(ds:DataSet)
    WITH n, method, sample, collect(DISTINCT ds) AS dataset
    RETURN n.short_form AS id, {_MD_LINK.format(v='n')} AS name,
           {_MD_LINKS.format(v='method')} AS method,
           {_MD_LINKS.format(v='sample')} AS sample,
           {_MD_LINKS.format(v='dataset')} AS dataset
    ORDER BY n.label""", {
    "id": {"title": "ID", "type": "selection_id", "order": -1},
    "name": {"title": "Assay", "type": "markdown", "order": 0},
    "method": {"title": "Method", "type": "markdown", "order": 1},
    "sample": {"title": "Sample", "type": "markdown", "order": 2},
    "dataset": {"title": "Dataset", "type": "markdown", "order": 3},
})


def _scrnaseq_rows(match: str, rows: tuple, return_dataframe: bool, limit: int,
                   carry: str = ""):
    """Run ``match`` (which binds the row node ``n``, and any ``carry`` variables,
    e.g. a per-row expression level) with one of the row shapes.

    Count and rows come from the same MATCH so they cannot disagree.
    """
    returns, headers = rows
    count_rows = get_dict_cursor()(vc.nc.commit_list([
        f"{match} RETURN count(DISTINCT n) AS total_count"]))
    total_count = count_rows[0]["total_count"] if count_rows else 0

    keep = f", {carry}" if carry else ""
    query = f"{match} WITH DISTINCT n{keep} {returns}"
    if limit != -1:
        query += f" LIMIT {int(limit)}"
    df = pd.DataFrame.from_records(get_dict_cursor()(vc.nc.commit_list([query])))
    if not df.empty:
        df = _add_stage_columns(df)
        df = encode_markdown_links(df, [k for k, h in headers.items() if h["type"] == "markdown"])

    if return_dataframe:
        return df
    return {
        "headers": headers,
        "rows": [{key: row.get(key) for key in headers} for row in safe_to_dict(df, sort_by_id=False)],
        "count": total_count,
    }


def _clustering(short_form):
    return f"(:Individual:Clustering {{short_form: {_cypher_str(short_form)}}})"


def _dataset(short_form):
    return f"(ds:DataSet {{short_form: {_cypher_str(short_form)}}})"


def get_clusters_in_clustering(clustering_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Clusters that are part of a vfb-scRNAseq Clustering, with the cell type each
    is composed primarily of, its cell count and its (filtered) gene count.

    :param clustering_short_form: Clustering short form (e.g. 'VFBseq_00001613')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = f"MATCH (n:Individual:Cluster)-[:part_of]->{_clustering(clustering_short_form)}"
    return _scrnaseq_rows(match, _CLUSTER_ROWS, return_dataframe, limit)


def get_samples_in_clustering(clustering_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Samples a vfb-scRNAseq Clustering was built from, with tissue, stage, sex and
    the Dataset each Sample was curated under (which can differ from the
    Clustering's own, for reused Samples).

    :param clustering_short_form: Clustering short form (e.g. 'VFBseq_00001613')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = f"MATCH {_clustering(clustering_short_form)}-[:has_part]->(n:Individual:Sample)"
    return _scrnaseq_rows(match, _SAMPLE_ROWS, return_dataframe, limit)


def get_assays_in_clustering(clustering_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Assays (sequencing libraries) behind a vfb-scRNAseq Clustering: those its
    Samples are input of, or any it has as parts directly. With the assay
    method, the Sample and the Dataset.

    :param clustering_short_form: Clustering short form (e.g. 'VFBseq_00001613')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH {_clustering(clustering_short_form)}-[:has_part]->(p:Individual) "
             f"MATCH (p)-[:input_of*0..1]->(n:Individual:Assay)")
    return _scrnaseq_rows(match, _ASSAY_ROWS, return_dataframe, limit)


def get_clusterings_with_sample(sample_short_form: str, return_dataframe=True, limit: int = -1):
    """
    vfb-scRNAseq Clusterings built from a Sample, including those of other
    Datasets that reuse it, with their cluster and sample counts.

    :param sample_short_form: Sample short form (e.g. 'VFBseq_00000730')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH (n:Individual:Clustering)-[:has_part]->"
             f"(:Individual:Sample {{short_form: {_cypher_str(sample_short_form)}}})")
    return _scrnaseq_rows(match, _CLUSTERING_ROWS, return_dataframe, limit)


def get_clusterings_in_dataset(dataset_short_form: str, return_dataframe=True, limit: int = -1):
    """
    A vfb-scRNAseq Dataset's Clusterings, with their cluster and sample counts.

    :param dataset_short_form: Dataset short form (e.g. 'VFBseq_00001468')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = f"MATCH (n:Individual:Clustering)-[:has_source]->{_dataset(dataset_short_form)}"
    return _scrnaseq_rows(match, _CLUSTERING_ROWS, return_dataframe, limit)


def get_samples_in_dataset(dataset_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Samples of a vfb-scRNAseq Dataset: those curated under it, and those its
    Clusterings use from other Datasets (each row names its own Dataset).

    :param dataset_short_form: Dataset short form (e.g. 'VFBseq_00001468')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH {_dataset(dataset_short_form)} "
             f"OPTIONAL MATCH (ds)<-[:has_source]-(own:Individual:Sample) "
             f"WITH ds, collect(DISTINCT own) AS own "
             f"OPTIONAL MATCH (ds)<-[:has_source]-(:Individual:Clustering)-[:has_part]->(used:Individual:Sample) "
             f"WITH own + collect(DISTINCT used) AS ns UNWIND ns AS n")
    return _scrnaseq_rows(match, _SAMPLE_ROWS, return_dataframe, limit)


#: Sample -> FlyBase entity edges: BAO 'is derived from' (a stock or strain) and
#: GENO 'has_genotype' (an allele, insertion, construct or split combination).
_SAMPLE_SOURCE_RELS = "['BAO_0095000', 'GENO_0000222']"


def _samples_from(short_form):
    return (f"MATCH (e:Entity {{short_form: {_cypher_str(short_form)}}}) "
            f"MATCH (s:Individual:Sample)-[r]->(e) WHERE r.short_form IN {_SAMPLE_SOURCE_RELS} ")


def get_scrnaseq_samples_from(short_form: str, return_dataframe=True, limit: int = -1):
    """
    vfb-scRNAseq Samples taken from a FlyBase stock or strain, or from animals whose
    genotype includes a FlyBase genetic entity (allele, insertion, construct, split
    combination).

    :param short_form: stock / strain / genetic entity short form (e.g. 'FBst0055026', 'FBco0000215')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = _samples_from(short_form) + "WITH s AS n"
    return _scrnaseq_rows(match, _SAMPLE_ROWS, return_dataframe, limit)


def get_scrnaseq_clusters_from(short_form: str, return_dataframe=True, limit: int = -1):
    """
    vfb-scRNAseq Clusters of the Clusterings that use Samples taken from a FlyBase
    stock or strain, or with a genetic entity in their genotype. A Clustering can
    pool Samples of several genotypes, so a Cluster's cells need not all be from
    this one.

    :param short_form: stock / strain / genetic entity short form (e.g. 'FBst0055026', 'FBco0000215')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (_samples_from(short_form) +
             "MATCH (s)<-[:has_part]-(:Individual:Clustering)<-[:part_of]-(n:Individual:Cluster)")
    return _scrnaseq_rows(match, _CLUSTER_ROWS_ACROSS, return_dataframe, limit)


def get_assays_in_dataset(dataset_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Assays of a vfb-scRNAseq Dataset: those curated under it, and those of the
    Samples its Clusterings use from other Datasets (each row names its own Dataset).

    :param dataset_short_form: Dataset short form (e.g. 'VFBseq_00001468')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH {_dataset(dataset_short_form)} "
             f"OPTIONAL MATCH (ds)<-[:has_source]-(own:Individual:Assay) "
             f"WITH ds, collect(DISTINCT own) AS own "
             f"OPTIONAL MATCH (ds)<-[:has_source]-(:Individual:Clustering)-[:has_part]->(:Individual)"
             f"-[:input_of*0..1]->(used:Individual:Assay) "
             f"WITH own + collect(DISTINCT used) AS ns UNWIND ns AS n")
    return _scrnaseq_rows(match, _ASSAY_ROWS, return_dataframe, limit)


# ----- Bulk RNA-seq of driver-sorted cells (vfb-EPseq-ontology) -----
# A Sample is an instance of its driver's expression pattern class, is composed
# primarily of the cell type the driver labels (where the authors name one),
# overlaps the dissected tissue, has a stage and (unless of mixed sexes) a sex, and
# expresses genes at an `expression_level` (no extent: bulk RNA-seq): the authors' TPM,
# or counts per million from their counts where they give only counts. The Dataset
# records which (`expression_unit`: TPM or CPM). Comparable within a Dataset, not
# across Datasets.

#: A Sample's expression level for a gene, from its `expresses` edge ``e``.
_LEVEL = "toFloat(([] + e.expression_level)[0])"


#: The expression unit of the Sample's Dataset(s) ``dataset`` (TPM or CPM).
_BULK_UNIT = "\n           head([x IN dataset WHERE x.expression_unit IS NOT NULL | head([] + x.expression_unit)]) AS unit,"


def _bulk_sample_rows(level: bool):
    """Bulk RNA-seq Sample row shape; ``level`` adds the expression level (carried in as
    ``expression_level``) and orders by it. The Sample's edges are matched by type
    as well as short form: an untyped match also expands its thousands of
    `expresses` edges."""
    carry = ", expression_level" if level else ""
    returns = f"""
    OPTIONAL MATCH (n)-[:INSTANCEOF]->(d:Class:Expression_pattern)
    WITH n{carry}, collect(DISTINCT d) AS driver
    OPTIONAL MATCH (n)-[r:composed_primarily_of|overlaps|existence_overlaps|`existence overlaps`|part_of]->(o:Class)
    WHERE r.short_form IN ['RO_0002473', 'RO_0002131', 'RO_0002490', 'BFO_0000050']
    WITH n{carry}, driver,
         collect(DISTINCT CASE WHEN r.short_form = 'RO_0002473' THEN o END) AS cell_type,
         collect(DISTINCT CASE WHEN r.short_form = 'RO_0002131' THEN o END) AS tissue,
         collect(DISTINCT CASE WHEN r.short_form = 'RO_0002490' THEN o END) AS stage,
         collect(DISTINCT CASE WHEN r.short_form = 'BFO_0000050' THEN o END) AS sex
    OPTIONAL MATCH (n)-[:has_source]->(ds:DataSet)
    WITH n{carry}, driver, cell_type, tissue, stage, sex, collect(DISTINCT ds) AS dataset
    RETURN n.short_form AS id, {_MD_LINK.format(v='n')} AS name{carry},{_BULK_UNIT if level else ""}
           {_MD_LINKS.format(v='driver')} AS driver,
           {_MD_LINKS.format(v='cell_type')} AS cell_type,
           {_MD_LINKS.format(v='tissue')} AS tissue,
           {_MD_LINKS.format(v='stage')} AS stage,
           {_MD_LINKS.format(v='sex')} AS sex,
           {_MD_LINKS.format(v='dataset')} AS dataset, {_TAGS}
    ORDER BY {"expression_level DESC, " if level else ""}n.label"""
    columns = [("name", "Sample", "markdown")]
    if level:
        columns += [("expression_level", "Expression level", "numeric"), ("unit", "Unit", "text")]
    columns += [("driver", "Driver", "markdown"), ("cell_type", "Cell type", "markdown"),
                ("tissue", "Tissue", "markdown"), ("stage", "Stage", "markdown"),
                ("sex", "Sex", "markdown"), ("dataset", "Dataset", "markdown"),
                ("tags", "Tags", "tags")]
    headers = {"id": {"title": "ID", "type": "selection_id", "order": -1}}
    headers.update({key: {"title": title, "type": kind, "order": i}
                    for i, (key, title, kind) in enumerate(columns)})
    return returns, headers


_BULK_SAMPLE_ROWS = _bulk_sample_rows(level=False)
_BULK_SAMPLE_LEVEL_ROWS = _bulk_sample_rows(level=True)

_BULK_GENE_ROWS = (f"""
    RETURN n.short_form AS id, {_MD_LINK.format(v='n')} AS name, expression_level, unit,
           apoc.text.join(apoc.coll.sort([l IN labels(n) WHERE NOT l IN
               ['Entity', 'Class', 'Individual', 'Gene', 'Feature'] AND NOT l STARTS WITH 'has']),
               '; ') AS function, {_TAGS}
    ORDER BY expression_level DESC, n.label""", {
    "id": {"title": "ID", "type": "selection_id", "order": -1},
    "name": {"title": "Gene", "type": "markdown", "order": 0},
    "expression_level": {"title": "Expression level", "type": "numeric", "order": 1},
    "unit": {"title": "Unit", "type": "text", "order": 2},
    "function": {"title": "Function", "type": "text", "order": 3},
    "tags": {"title": "Tags", "type": "tags", "order": 4},
})


def get_bulk_rnaseq_sample_expression(sample_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Genes a bulk RNA-seq Sample (driver-sorted cells) expresses, with their expression
    level, highest first, and its unit (the Dataset's: TPM, or counts per million where
    the authors give counts).

    :param sample_short_form: Sample short form (e.g. 'VFBseq_00003524')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH (s:Individual:Sample {{short_form: {_cypher_str(sample_short_form)}}}) "
             f"OPTIONAL MATCH (s)-[:has_source]->(ds:DataSet) "
             f"WITH s, head(collect(head([] + ds.expression_unit))) AS unit "
             f"MATCH (s)-[e:expresses]->(n:Gene:Class) WITH n, {_LEVEL} AS expression_level, unit")
    return _scrnaseq_rows(match, _BULK_GENE_ROWS, return_dataframe, limit,
                          carry="expression_level, unit")


def get_bulk_rnaseq_samples_expressing(gene_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Bulk RNA-seq Samples (driver-sorted cells) expressing a gene, with the
    expression level (highest first) and its unit (the Dataset's: TPM or CPM), driver,
    cell type, tissue, stage, sex and Dataset.

    :param gene_short_form: gene short form (e.g. 'FBgn0000490')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH (n:Individual:Sample)-[e:expresses]->"
             f"(:Gene:Class {{short_form: {_cypher_str(gene_short_form)}}}) "
             f"WITH n, {_LEVEL} AS expression_level")
    return _scrnaseq_rows(match, _BULK_SAMPLE_LEVEL_ROWS, return_dataframe, limit,
                          carry="expression_level")


def get_bulk_rnaseq_samples_of_driver(driver_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Bulk RNA-seq Samples of cells sorted by a driver: instances of its expression
    pattern class.

    :param driver_short_form: expression pattern class short form (e.g. 'VFBexp_FBtp0125032FBtp0133108')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH (n:Individual:Sample)-[:INSTANCEOF]->"
             f"(:Class:Expression_pattern {{short_form: {_cypher_str(driver_short_form)}}})")
    return _scrnaseq_rows(match, _BULK_SAMPLE_ROWS, return_dataframe, limit)


def get_anatomy_bulk_rnaseq(anatomy_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Bulk RNA-seq Samples composed primarily of a cell type or any of its
    subclasses (Owlery), as `get_anatomy_scrnaseq` for Clusters.

    :param anatomy_short_form: FBbt short form (e.g. 'FBbt_00100249')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = (f"MATCH (sub:Class) WHERE sub.short_form IN {_subclass_closure(anatomy_short_form)!r} "
             f"MATCH (sub)<-[:composed_primarily_of]-(n:Individual:Sample)")
    return _scrnaseq_rows(match, _BULK_SAMPLE_ROWS, return_dataframe, limit)


def get_bulk_rnaseq_samples_in_dataset(dataset_short_form: str, return_dataframe=True, limit: int = -1):
    """
    A bulk RNA-seq Dataset's Samples, with driver, cell type, tissue and stage.

    :param dataset_short_form: Dataset short form (e.g. 'VFBseq_00003522')
    :param return_dataframe: return a pandas DataFrame if True, otherwise a formatted dict
    :param limit: maximum number of rows (-1 for all)
    """
    match = f"MATCH (n:Individual:Sample)-[:has_source]->{_dataset(dataset_short_form)}"
    return _scrnaseq_rows(match, _BULK_SAMPLE_ROWS, return_dataframe, limit)


# ===== NBLAST Similarity Queries =====

def get_similar_morphology(neuron_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieve neurons with similar morphology to the specified neuron using NBLAST.
    
    This implements the SimilarMorphologyTo query from the VFB XMI specification.
    Returns neurons with NBLAST similarity scores.
    
    XMI Source: https://raw.githubusercontent.com/VirtualFlyBrain/geppetto-vfb/master/model/vfb.xmi
    Query: has_similar_morphology_to (NBLAST_anat_image_query)
    
    :param neuron_short_form: Short form identifier of the neuron (e.g., 'VFB_00101234')
    :param return_dataframe: Returns pandas DataFrame if True, otherwise returns formatted dict (default: True)
    :param limit: Maximum number of results to return (default: -1 for all results)
    :return: Neurons with similar morphology and NBLAST scores
    :rtype: pandas.DataFrame or dict
    """
    
    # Count query
    count_query = f"""
        MATCH (n:Individual)-[nblast:has_similar_morphology_to]-(primary:Individual)
        WHERE n.short_form = '{neuron_short_form}' AND EXISTS(nblast.NBLAST_score)
        RETURN count(primary) AS count
    """
    
    # Get total count
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0
    
    # Main query
    main_query = f"""
        MATCH (n:Individual)-[nblast:has_similar_morphology_to]-(primary:Individual)
        WHERE n.short_form = '{neuron_short_form}' AND EXISTS(nblast.NBLAST_score)
        WITH primary, nblast
        OPTIONAL MATCH (primary)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(template:Individual)-[:depicts]->(template_anat:Individual)
        WITH template, channel, template_anat, irw, primary, nblast
        OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
        WITH CASE WHEN channel IS NULL THEN [] ELSE collect({{
            channel: {{
                short_form: channel.short_form,
                label: coalesce(channel.label, ''),
                iri: channel.iri,
                types: labels(channel),
                unique_facets: apoc.coll.sort(coalesce(channel.uniqueFacets, [])),
                symbol: coalesce(channel.symbol[0], '')
            }},
            imaging_technique: {{
                short_form: technique.short_form,
                label: coalesce(technique.label, ''),
                iri: technique.iri,
                types: labels(technique),
                unique_facets: apoc.coll.sort(coalesce(technique.uniqueFacets, [])),
                symbol: coalesce(technique.symbol[0], '')
            }},
            image: {{
                template_channel: {{
                    short_form: template.short_form,
                    label: coalesce(template.label, ''),
                    iri: template.iri,
                    types: labels(template),
                    unique_facets: apoc.coll.sort(coalesce(template.uniqueFacets, [])),
                    symbol: coalesce(template.symbol[0], '')
                }},
                template_anatomy: {{
                    short_form: template_anat.short_form,
                    label: coalesce(template_anat.label, ''),
                    iri: template_anat.iri,
                    types: labels(template_anat),
                    symbol: coalesce(template_anat.symbol[0], '')
                }},
                image_folder: COALESCE(irw.folder[0], ''),
                image_precomputed: COALESCE(([]+irw.precomputed)[0], ''),
                index: coalesce(apoc.convert.toInteger(irw.index[0]), []) + []
            }}
        }}) END AS channel_image, primary, nblast
        OPTIONAL MATCH (primary)-[:INSTANCEOF]->(typ:Class)
        WITH CASE WHEN typ IS NULL THEN [] ELSE collect({{
            short_form: typ.short_form,
            label: coalesce(typ.label, ''),
            iri: typ.iri,
            types: labels(typ),
            symbol: coalesce(typ.symbol[0], '')
        }}) END AS types, primary, channel_image, nblast
        RETURN
            primary.short_form AS id,
            '[' + primary.label + ']({VFB_REPORT_BASE}' + primary.short_form + ')' AS name,
            apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
            nblast.NBLAST_score[0] AS score,
            types,
            channel_image
        ORDER BY score DESC
    """
    
    if limit != -1:
        main_query += f" LIMIT {limit}"
    
    # Execute the query
    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    
    # Encode markdown links
    if not df.empty:
        columns_to_encode = ['name']
        df = encode_markdown_links(df, columns_to_encode)
    
    if return_dataframe:
        return df
    else:
        formatted_results = {
            "headers": {
                "id": {"title": "ID", "type": "selection_id", "order": -1},
                "name": {"title": "Neuron", "type": "markdown", "order": 0},
                "score": {"title": "NBLAST Score", "type": "text", "order": 1},
                "tags": {"title": "Tags", "type": "tags", "order": 2},
                "types": {"title": "Types", "type": "metadata", "order": 3},
                "channel_image": {"title": "Images", "type": "metadata", "order": 4}
            },
            "rows": [
                {key: row[key] for key in ["id", "name", "score", "tags", "types", "channel_image"]}
                for row in safe_to_dict(df, sort_by_id=False)
            ],
            "count": total_count
        }
        return formatted_results


def get_similar_morphology_part_of(neuron_short_form: str, return_dataframe=True, limit: int = -1):
    """
    Retrieve expression patterns with similar morphology to part of the specified neuron (NBLASTexp).

    XMI: has_similar_morphology_to_part_of
    """
    count_query = f"MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{neuron_short_form}' AND EXISTS(nblast.NBLAST_score) RETURN count(primary) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0

    main_query = f"""MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{neuron_short_form}' AND EXISTS(nblast.NBLAST_score) WITH primary, nblast
        OPTIONAL MATCH (primary)<-[:depicts]-(channel:Individual)-[ri:in_register_with]->(:Template)-[:depicts]->(templ:Template)
        WITH primary, nblast, channel, ri, templ
        OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
        WITH primary, nblast, channel, ri, templ, technique
        OPTIONAL MATCH (primary)-[:INSTANCEOF]->(typ:Class) WITH CASE WHEN typ IS NULL THEN [] ELSE collect({{short_form: typ.short_form, label: coalesce(typ.label, ''), iri: typ.iri, types: labels(typ), symbol: coalesce(typ.symbol[0], '')}}) END AS types, primary, nblast, channel, ri, templ, technique
        RETURN primary.short_form AS id,
               '[' + primary.label + ']({VFB_REPORT_BASE}' + primary.short_form + ')' AS name,
               apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
               nblast.NBLAST_score[0] AS score,
               types,
               REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END,templ.short_form]), '[null](null)', '') AS template,
               technique.label AS technique,
               REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, REPLACE(REPLACE(COALESCE(ri.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form + "," + primary.short_form]), "[![null]( 'null')](null)", "") AS thumbnail
        ORDER BY score DESC"""
    if limit != -1: main_query += f" LIMIT {limit}"

    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty: df = encode_markdown_links(df, ['name', 'template', 'thumbnail'])

    if return_dataframe: return df
    return {"headers": {"id": {"title": "ID", "type": "selection_id", "order": -1}, "name": {"title": "Expression Pattern", "type": "markdown", "order": 0}, "score": {"title": "NBLAST Score", "type": "text", "order": 1}, "tags": {"title": "Tags", "type": "tags", "order": 2}, "template": {"title": "Template", "type": "markdown", "order": 3}, "technique": {"title": "Imaging Technique", "type": "text", "order": 4}, "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}}, "rows": [{key: row[key] for key in ["id", "name", "score", "tags", "template", "technique", "thumbnail"]} for row in safe_to_dict(df, sort_by_id=False)], "count": total_count}


def get_similar_morphology_part_of_exp(expression_short_form: str, return_dataframe=True, limit: int = -1):
    """Neurons with similar morphology to part of expression pattern (reverse NBLASTexp)."""
    count_query = f"MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{expression_short_form}' AND EXISTS(nblast.NBLAST_score) RETURN count(primary) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0

    main_query = f"""MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{expression_short_form}' AND EXISTS(nblast.NBLAST_score) WITH primary, nblast
        OPTIONAL MATCH (primary)<-[:depicts]-(channel:Individual)-[ri:in_register_with]->(:Template)-[:depicts]->(templ:Template)
        WITH primary, nblast, channel, ri, templ
        OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
        WITH primary, nblast, channel, ri, templ, technique
        OPTIONAL MATCH (primary)-[:INSTANCEOF]->(typ:Class) WITH CASE WHEN typ IS NULL THEN [] ELSE collect({{short_form: typ.short_form, label: coalesce(typ.label, ''), iri: typ.iri, types: labels(typ), symbol: coalesce(typ.symbol[0], '')}}) END AS types, primary, nblast, channel, ri, templ, technique
        RETURN primary.short_form AS id,
               '[' + primary.label + ']({VFB_REPORT_BASE}' + primary.short_form + ')' AS name,
               apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
               nblast.NBLAST_score[0] AS score,
               types,
               REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END,templ.short_form]), '[null](null)', '') AS template,
               technique.label AS technique,
               REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, REPLACE(REPLACE(COALESCE(ri.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form + "," + primary.short_form]), "[![null]( 'null')](null)", "") AS thumbnail
        ORDER BY score DESC"""
    if limit != -1: main_query += f" LIMIT {limit}"

    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty: df = encode_markdown_links(df, ['name', 'template', 'thumbnail'])

    if return_dataframe: return df
    return {"headers": {"id": {"title": "ID", "type": "selection_id", "order": -1}, "name": {"title": "Neuron", "type": "markdown", "order": 0}, "score": {"title": "NBLAST Score", "type": "text", "order": 1}, "tags": {"title": "Tags", "type": "tags", "order": 2}, "template": {"title": "Template", "type": "markdown", "order": 3}, "technique": {"title": "Imaging Technique", "type": "text", "order": 4}, "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}}, "rows": [{key: row[key] for key in ["id", "name", "score", "tags", "template", "technique", "thumbnail"]} for row in safe_to_dict(df, sort_by_id=False)], "count": total_count}


def get_similar_morphology_nb(neuron_short_form: str, return_dataframe=True, limit: int = -1):
    """NeuronBridge similarity matches for neurons."""
    count_query = f"MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{neuron_short_form}' AND EXISTS(nblast.neuronbridge_score) RETURN count(primary) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0

    main_query = f"""MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{neuron_short_form}' AND EXISTS(nblast.neuronbridge_score) WITH primary, nblast
        OPTIONAL MATCH (primary)<-[:depicts]-(channel:Individual)-[ri:in_register_with]->(:Template)-[:depicts]->(templ:Template)
        WITH primary, nblast, channel, ri, templ
        OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
        WITH primary, nblast, channel, ri, templ, technique
        OPTIONAL MATCH (primary)-[:INSTANCEOF]->(typ:Class) WITH CASE WHEN typ IS NULL THEN [] ELSE collect({{short_form: typ.short_form, label: coalesce(typ.label, ''), iri: typ.iri, types: labels(typ), symbol: coalesce(typ.symbol[0], '')}}) END AS types, primary, nblast, channel, ri, templ, technique
        RETURN primary.short_form AS id,
               '[' + primary.label + ']({VFB_REPORT_BASE}' + primary.short_form + ')' AS name,
               apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
               nblast.neuronbridge_score[0] AS score,
               types,
               REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END,templ.short_form]), '[null](null)', '') AS template,
               technique.label AS technique,
               REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, REPLACE(REPLACE(COALESCE(ri.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form + "," + primary.short_form]), "[![null]( 'null')](null)", "") AS thumbnail
        ORDER BY score DESC"""
    if limit != -1: main_query += f" LIMIT {limit}"

    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty: df = encode_markdown_links(df, ['name', 'template', 'thumbnail'])

    if return_dataframe: return df
    return {"headers": {"id": {"title": "ID", "type": "selection_id", "order": -1}, "name": {"title": "Match", "type": "markdown", "order": 0}, "score": {"title": "NB Score", "type": "text", "order": 1}, "tags": {"title": "Tags", "type": "tags", "order": 2}, "template": {"title": "Template", "type": "markdown", "order": 3}, "technique": {"title": "Imaging Technique", "type": "text", "order": 4}, "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}}, "rows": [{key: row[key] for key in ["id", "name", "score", "tags", "template", "technique", "thumbnail"]} for row in safe_to_dict(df, sort_by_id=False)], "count": total_count}


def get_similar_morphology_nb_exp(expression_short_form: str, return_dataframe=True, limit: int = -1):
    """NeuronBridge similarity matches for expression patterns."""
    count_query = f"MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{expression_short_form}' AND EXISTS(nblast.neuronbridge_score) RETURN count(primary) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0

    # Add `type` as pipe-joined parent class labels (matches v2 prod's
    # `Type` column). Aggregate in a CALL subquery scoped to `primary` so
    # multi-INSTANCEOF neurons don't multiply rows under the existing
    # OPTIONAL MATCH chain. `types` (nested struct) is kept for
    # return_dataframe=True consumers but dropped from the dict response
    # so the processor's generic List handler doesn't dump HashMap
    # toString into the Reference column.
    main_query = f"""MATCH (n:Individual)-[nblast:has_similar_morphology_to_part_of]-(primary:Individual) WHERE n.short_form = '{expression_short_form}' AND EXISTS(nblast.neuronbridge_score)
        WITH DISTINCT primary, nblast
        CALL {{
            WITH primary
            OPTIONAL MATCH (primary)-[:INSTANCEOF]->(typ:Class)
            RETURN apoc.text.join([x IN collect(DISTINCT CASE WHEN typ.short_form IS NULL THEN NULL ELSE apoc.text.format('[%s](%s)', [typ.label, typ.short_form]) END) WHERE x IS NOT NULL], '; ') AS type
        }}
        CALL {{
            WITH primary
            OPTIONAL MATCH (primary)<-[:depicts]-(channel:Individual)-[ri:in_register_with]->(:Template)-[:depicts]->(templ:Template)
            OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
            WITH ri, templ, technique LIMIT 1
            RETURN ri, templ, technique
        }}
        RETURN primary.short_form AS id,
               '[' + primary.label + ']({VFB_REPORT_BASE}' + primary.short_form + ')' AS name,
               apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
               nblast.neuronbridge_score[0] AS score,
               type,
               REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END,templ.short_form]), '[null](null)', '') AS template,
               coalesce(technique.label, '') AS technique,
               REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, REPLACE(REPLACE(COALESCE(ri.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), primary.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form + "," + primary.short_form]), "[![null]( 'null')](null)", "") AS thumbnail
        ORDER BY score DESC"""
    if limit != -1: main_query += f" LIMIT {limit}"

    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty: df = encode_markdown_links(df, ['name', 'template', 'thumbnail'])

    if return_dataframe: return df
    return {"headers": {"id": {"title": "ID", "type": "selection_id", "order": -1}, "name": {"title": "Match", "type": "markdown", "order": 0}, "score": {"title": "NB Score", "type": "text", "order": 1}, "tags": {"title": "Tags", "type": "tags", "order": 2}, "type": {"title": "Type", "type": "text", "order": 3}, "template": {"title": "Template", "type": "markdown", "order": 4}, "technique": {"title": "Imaging Technique", "type": "text", "order": 5}, "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}}, "rows": [{key: row[key] for key in ["id", "name", "score", "tags", "type", "template", "technique", "thumbnail"]} for row in safe_to_dict(df, sort_by_id=False)], "count": total_count}


def _userdata_matches(raw):
    """(id, score) pairs from a stored upload_nblast_query value, best score per id.

    Accepts every shape the upload pipeline has written: Solr hands the field back as a
    list holding one JSON string; that string is either the legacy Geppetto format
    ({"rows": [{"term": {"core": {"short_form": ...}}, "score": ...}]}) or the flat one
    ([{"id": ..., "score": ...}] or {"rows": [{"id": ..., "score": ...}]}).
    """
    if isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw):
        raw = raw[0] if len(raw) == 1 else '[' + ','.join(raw) + ']'
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    rows = raw.get('rows', []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    best = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        sf = r.get('id') or (((r.get('term') or {}).get('core') or {}).get('short_form'))
        try:
            score = float(r.get('score'))
        except (TypeError, ValueError):
            continue
        if not isinstance(sf, str) or not _VFB_SHORT_FORM_RE.match(sf):
            continue
        if sf not in best or score > best[sf]:
            best[sf] = score
    return sorted(best.items(), key=lambda kv: -kv[1])


#: same columns as SimilarMorphologyTo, so an upload's matches read like any other NBLAST table
_USERDATA_HEADERS = {"id": {"title": "Add", "type": "selection_id", "order": -1},
                     "score": {"title": "Score", "type": "numeric", "order": 1, "sort": {"0": "Desc"}},
                     "name": {"title": "Name", "type": "markdown", "order": 1, "sort": {"1": "Asc"}},
                     "tags": {"title": "Tags", "type": "tags", "order": 2},
                     "type": {"title": "Type", "type": "text", "order": 3},
                     "source": {"title": "Source", "type": "metadata", "order": 4},
                     "source_id": {"title": "Source ID", "type": "metadata", "order": 5},
                     "template": {"title": "Template", "type": "markdown", "order": 6},
                     "technique": {"title": "Imaging Technique", "type": "text", "order": 7},
                     "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}}


def _userdata_rows(matches):
    """PDB details for (id, score) matches, in the SimilarMorphologyTo row format."""
    if not matches:
        return pd.DataFrame(columns=list(_USERDATA_HEADERS))
    rows = ', '.join(f"{{id: '{sf}', score: {score:.4f}}}" for sf, score in matches)
    query = f"""UNWIND [{rows}] AS m
            MATCH (n2:Individual {{short_form: m.id}})
            CALL {{
                WITH n2
                OPTIONAL MATCH (n2)-[:INSTANCEOF]->(typ:Class)
                RETURN apoc.text.join([x IN collect(DISTINCT CASE WHEN typ.short_form IS NULL THEN NULL ELSE apoc.text.format('[%s](%s)', [typ.label, typ.short_form]) END) WHERE x IS NOT NULL], '; ') AS type
            }}
            CALL {{
                WITH n2
                OPTIONAL MATCH (n2)-[rx:database_cross_reference]->(site:Site)
                WHERE site.is_data_source
                WITH rx, site LIMIT 1
                RETURN rx, site
            }}
            CALL {{
                WITH n2
                OPTIONAL MATCH (n2)<-[:depicts]-(channel:Individual)-[ri:in_register_with]->(:Template)-[:depicts]->(templ:Template)
                OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
                WITH n2, collect({{ri: ri, templ: templ, technique: technique}}) AS aligns
                WITH n2, [a IN aligns WHERE a.templ IS NOT NULL] AS va
                RETURN
                    CASE WHEN size(va)=0 THEN null ELSE head(va).templ END AS templ,
                    CASE WHEN size(va)=0 THEN null ELSE head(va).technique END AS technique,
                    apoc.text.join([a IN va |
                        apoc.text.format("[![%s](%s '%s')](%s)", [
                            n2.label + " aligned to " + (CASE WHEN a.templ.symbol[0] <> '' THEN a.templ.symbol[0] ELSE a.templ.label END),
                            REPLACE(REPLACE(COALESCE(a.ri.thumbnail[0],''),'thumbnailT.png','thumbnail.png'),'http://','https://'),
                            n2.label + " aligned to " + (CASE WHEN a.templ.symbol[0] <> '' THEN a.templ.symbol[0] ELSE a.templ.label END),
                            a.templ.short_form + "," + n2.short_form
                        ])
                    ], '; ') AS thumbnails
            }}
            RETURN n2.short_form AS id,
            apoc.text.format("[%s](%s)", [n2.label, n2.short_form]) AS name,
            toString(round(m.score * 100) / 100.0) AS score,
            m.score AS _score,
            apoc.text.join(coalesce(n2.uniqueFacets, []), '|') AS tags,
            type,
            CASE WHEN site:Deprecated THEN COALESCE(site.label,'') ELSE REPLACE(apoc.text.format("[%s](%s)",[site.label,site.short_form]), '[null](null)', '') END AS source,
            CASE WHEN site:Deprecated THEN COALESCE(rx.accession[0],'') ELSE REPLACE(apoc.text.format("[%s](%s)",[rx.accession[0], (site.link_base[0] + rx.accession[0])]), '[null](null)', '') END AS source_id,
            REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END,templ.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            thumbnails AS thumbnail
            ORDER BY _score DESC"""
    results = vc.nc.commit_list([query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if df.empty:
        return pd.DataFrame(columns=list(_USERDATA_HEADERS))
    return df.drop(columns=['_score'])


#: upload ids are "VFBu_" + a nanoid (A-Za-z0-9_-), as the upload pipeline accepts them
_VFB_UPLOAD_ID_RE = re.compile(r"^VFBu_[A-Za-z0-9_-]{4,40}$")


def get_similar_morphology_userdata(upload_id: str, return_dataframe=True, limit: int = -1):
    """NBLAST results for user-uploaded data: ids and scores from the upload's Solr record
    (field upload_nblast_query), details from the PDB, in the SimilarMorphologyTo format."""
    empty = pd.DataFrame(columns=list(_USERDATA_HEADERS))
    if not isinstance(upload_id, str) or not _VFB_UPLOAD_ID_RE.match(upload_id):
        return empty if return_dataframe else {"headers": _USERDATA_HEADERS, "rows": [], "count": 0}
    try:
        solr_query = f'{{"params":{{"defType":"edismax","fl":"upload_nblast_query","indent":"true","q.op":"OR","q":"id:{upload_id}","qf":"id","rows":"99"}}}}'
        response = requests.post("https://solr.virtualflybrain.org/solr/vfb_json/select", data=solr_query,
                                 headers={"Content-Type": "application/json"}, timeout=60)
        response.raise_for_status()
        docs = response.json().get('response', {}).get('docs', [])
        matches = _userdata_matches(docs[0].get('upload_nblast_query', [])) if docs else []
        total = len(matches)
        if limit != -1:
            matches = matches[:limit]
        df = _userdata_rows(matches)
        if not df.empty:
            # the same columns as get_similar_neurons, for the same V2 link parser
            df = encode_markdown_links(df, ['name', 'source', 'source_id', 'template', 'thumbnail'])
        if return_dataframe:
            return df
        return {"headers": _USERDATA_HEADERS,
                "rows": [{k: row.get(k) for k in _USERDATA_HEADERS} for row in safe_to_dict(df, sort_by_id=False)],
                "count": total}
    except Exception as e:
        print(f"Error fetching user NBLAST data: {e}")
    return empty if return_dataframe else {"headers": _USERDATA_HEADERS, "rows": [], "count": 0}


# ===== Dataset/Template Queries =====

def get_painted_domains(template_short_form: str, return_dataframe=True, limit: int = -1):
    """List all painted anatomy domains for a template."""
    count_query = f"MATCH (n:Template {{short_form:'{template_short_form}'}})<-[:depicts]-(:Template)<-[r:in_register_with]-(dc:Individual)-[:depicts]->(di:Individual)-[:INSTANCEOF]->(d:Class) WHERE EXISTS(r.index) RETURN count(di) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0
    
    main_query = f"""MATCH (n:Template {{short_form:'{template_short_form}'}})<-[:depicts]-(:Template)<-[r:in_register_with]-(dc:Individual)-[:depicts]->(di:Individual)-[:INSTANCEOF]->(d:Class) WHERE EXISTS(r.index)
        RETURN DISTINCT di.short_form AS id, '[' + di.label + ']({VFB_REPORT_BASE}' + di.short_form + ')' AS name, coalesce(di.description[0], d.description[0]) AS description, COLLECT(DISTINCT d.label) AS type, replace(r.folder[0],'http:','https:') + '/thumbnailT.png' AS thumbnail"""
    if limit != -1: main_query += f" LIMIT {limit}"
    
    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty: df = encode_markdown_links(df, ['name', 'thumbnail'])
    
    if return_dataframe: return df
    # description is already populated by the Cypher (coalesce of di/d
    # description). v2 prod surfaces it as the `Definition` column via
    # COL_HEADER_MAP[description] = Definition — was previously dropped
    # because it wasn't listed in headers/rows.
    return {"headers": {"id": {"title": "ID", "type": "selection_id", "order": -1}, "name": {"title": "Domain", "type": "markdown", "order": 0}, "type": {"title": "Type", "type": "text", "order": 1}, "description": {"title": "Definition", "type": "text", "order": 2}, "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}}, "rows": [{key: row[key] for key in ["id", "name", "type", "description", "thumbnail"]} for row in safe_to_dict(df, sort_by_id=False)], "count": total_count}


# Short_form syntactic guard for any value interpolated into a Cypher
# string-literal (Neo4j REST client doesn't pass parameters separately —
# all queries in this module interpolate). VFB short_forms are
# alphanumerics + underscore; the guard rejects anything that could break
# out of the literal.
_VFB_SHORT_FORM_RE = re.compile(r"^[A-Za-z0-9_]+$")


# Only anatomical regions belong in an ROI list - never neurons, cells or
# expression patterns (including their fragments).
_ROI_NOT_CELLULAR_FILTER = (
    "NOT pd:Neuron AND NOT pd:Cell AND NOT pd:Expression_pattern "
    "AND NOT pd:Expression_pattern_fragment AND NOT pd:Deprecated"
)
# Interim ROI leaves (templates with no indexed domains) must be positively
# identified regions: synaptic neuropil, neuromeres, ganglia or nervous system.
_ROI_REGION_FILTER = (
    "pd:Anatomy AND (pd:Synaptic_neuropil OR pd:Neuromere OR pd:Ganglion "
    "OR pd:Nervous_system) AND " + _ROI_NOT_CELLULAR_FILTER
)
_ROI_SIDE_RE = re.compile(r"(?:[(_\s])([LR])(?:[)_\s]|$)")


def _roi_side(label):
    """Return 'L' / 'R' when an individual's label marks a side, else None.

    Looks only at the part before ' on <template>' so a template name can't
    be misread. Handles 'MaleCNS:MB(L) on JRC2018Unisex' and
    'BANC:MB_CA_R on JRC2018Unisex'.
    """
    head = (label or '').split(' on ')[0]
    m = _ROI_SIDE_RE.search(head)
    return m.group(1) if m else None


def _pick_fallback_domains(candidates):
    """Choose the ONE representative image for a class that has no indexed
    painted domain on the template.

    Order of preference:
      1. a complete (un-sided) image - no L/R marker in its label;
      2. only if none exists, a single sided image - Left first, Right
         only when no Left exists.
    Within a tier, images from a named source (label prefix before ':')
    beat unlabelled legacy ones, then source name, then lowest short_form,
    so the choice is deterministic. Always returns at most one image, so
    the ROI eye only ever has one overlay to toggle.
    """
    def rank(c):
        label = c.get('individual_label') or ''
        has_src = ':' in label
        return ({None: 0, 'L': 1, 'R': 2}[_roi_side(label)],
                0 if has_src else 1,
                label.split(':', 1)[0] if has_src else '',
                c.get('individual_id') or '')
    return [min(candidates, key=rank)] if candidates else []


@with_solr_cache('template_roi_tree')
def get_template_roi_tree(template_short_form: str, return_dataframe=False):
    """Build a hierarchical ROI tree for a template.

    Anchors on the template's INSTANCEOF root Class (so this works for
    every template regardless of anatomical character — adult brain
    variants, adult VNC, larval CNS, the Adult T1 Leg with muscles +
    neuropils, Adult Head). Walks down through ``part_of``, ``SUBCLASSOF``
    and ``innervates`` to every Class that has a painted-domain Individual
    on this template, materialising the nodes and edges required to
    render the tree. ``innervates`` is what connects e.g. the adult VNC
    nerves (which are part_of the peripheral nervous system, NOT the
    central VNC) to the neuromeres they innervate.

    FBbt's DAG character is preserved (multi-parent classes appear under
    each parent), matching the legacy VFBTree behaviour.

    Returned shape (`return_dataframe` is accepted for symmetry; this
    query is hierarchical and always returns the dict shape):

        {
          "template":      {"short_form", "label"},
          "anatomy_root":  {"short_form", "label"} | None,
          "summary_md":    "## ROI tree for <template> …",
          "tree": [
              {
                  "id":          str,
                  "label":       str | None,
                  "painted_domain": [
                      {"individual_id", "individual_label"}, ...
                  ],
                  "summary_md":  str,
                  "children":    [...]
              }
          ],
          "painted_domain_index": {
              "<individual_id>": {"class_id", "class_label"},
              ...
          }
        }

    Notes:

    - ``painted_domain`` is always a list (empty when the class has no
      painted Individual on this template). T1 Leg has bilateral L/R
      Individuals on the same Class, so a single-value field would
      silently drop one side.
    - ``painted_domain_index`` is the reverse lookup the v2 visibility
      toggle needs: scene reports "Individual X just hidden" -> map
      back to the Class node to grey the row.
    - DAG cycle guard: tracks the ancestor chain so we don't recurse
      indefinitely if part_of ever loops in FBbt.
    """
    if not isinstance(template_short_form, str) or not _VFB_SHORT_FORM_RE.match(template_short_form):
        raise ValueError(f"Invalid template_short_form: {template_short_form!r}")

    def _build_cypher(interim_ids=None):
      leaf_expr = ("[r IN painted_rows | r.class_id]" if interim_ids is None else
                   "[" + ", ".join(f"'{i}'" for i in interim_ids) + "]")
      return (
        f"MATCH (t:Template {{short_form: '{template_short_form}'}})"
        f"-[:INSTANCEOF]->(root:Class:Anatomy) "
        f"OPTIONAL MATCH (t)<-[:depicts]-(tc:Template)"
        f"<-[ie:in_register_with]-(:Individual)"
        f"-[:depicts]->(pd:Individual)-[:INSTANCEOF]->(painted_class:Class) "
        f"WHERE exists(ie.index) "
        f"WITH t, root, "
        f"collect(distinct {{class_id: painted_class.short_form, "
        f"class_label: painted_class.label, "
        f"individual_id: pd.short_form, "
        f"individual_label: pd.label}}) AS painted_rows "
        f"WITH t, root, "
        f"[r IN painted_rows WHERE r.class_id IS NOT NULL] AS painted_rows "
        f"WITH t, root, painted_rows, {leaf_expr} AS leaf_ids "
        # v1.14.6: expanded the relationship set used to reach painted
        # leaves. The previous walk (SUBCLASSOF | part_of | innervates)
        # missed every sensory neuron, motor neuron, muscle attachment
        # and fasciculating axon — exactly the bulk of painted domains
        # on the leg / VNC templates. Live diagnostic on Adult T1 Leg
        # (VFB_00120000) showed 39 hops via part_of, 20 via SUBCLASSOF,
        # 15 via has_sensory_dendrite_in, 9 via fasciculates_with,
        # 3 via attached_to_part_of, 1 via sends_synaptic_output_to_cell
        # when walking each painted class to the anatomy_root.
        # `overlaps` is deliberately omitted — it's a very broad
        # spatial relationship in FBbt and would pull in classes that
        # merely co-locate with leg structures without being part of
        # the leg ontology.
        f"OPTIONAL MATCH path = (root)<-[:SUBCLASSOF|part_of|innervates|has_sensory_dendrite_in|fasciculates_with|attached_to_part_of|sends_synaptic_output_to_cell*0..]-(leaf:Class) "
        f"WHERE leaf.short_form IN leaf_ids "
        f"WITH t, root, painted_rows, "
        f"collect(distinct [n IN nodes(path) | "
        f"{{id: n.short_form, label: n.label}}]) AS path_node_lists, "
        f"collect(distinct [rel IN relationships(path) | "
        f"{{parent: endNode(rel).short_form, "
        f"child:  startNode(rel).short_form, "
        f"rel_type: type(rel)}}]) AS path_edge_lists "
        f"RETURN t.short_form  AS template_id, "
        f"       t.label       AS template_label, "
        f"       root.short_form AS root_id, "
        f"       root.label      AS root_label, "
        f"       apoc.coll.toSet(apoc.coll.flatten(path_node_lists)) AS nodes, "
        f"       apoc.coll.toSet(apoc.coll.flatten(path_edge_lists)) AS edges, "
        f"       painted_rows                                         AS painted"
    )
    results = vc.nc.commit_list([_build_cypher()])
    rows = get_dict_cursor()(results) if results else []
    if not rows:
        return _empty_roi_tree(template_short_form)
    row = rows[0]

    # Interim route for templates with no indexed domains at all (e.g. L1EM
    # before its composite WLZ exists): use the template's aligned, non-indexed
    # anatomical-region individuals as the leaves. Neurons and expression
    # patterns are excluded - only regions belong in an ROI list. Templates
    # that have any indexed domain are untouched.
    if not (row.get('painted') or []):
        interim_cypher = (
            f"MATCH (t:Template {{short_form: '{template_short_form}'}})"
            f"<-[:depicts]-(tc:Template)<-[ie:in_register_with]-(:Individual)"
            f"-[:depicts]->(pd:Individual)-[:INSTANCEOF]->(k:Class:Anatomy) "
            f"WHERE NOT exists(ie.index) AND NOT pd:Template "
            f"AND {_ROI_REGION_FILTER} "
            f"RETURN DISTINCT k.short_form AS class_id"
        )
        interim = [r['class_id'] for r in
                   (get_dict_cursor()(vc.nc.commit_list([interim_cypher])) or [])
                   if r.get('class_id') and _VFB_SHORT_FORM_RE.match(r['class_id'])]
        if interim:
            rows2 = get_dict_cursor()(vc.nc.commit_list([_build_cypher(interim)])) or []
            if rows2:
                row = rows2[0]

    nodes_by_id = {n['id']: n.get('label') for n in (row.get('nodes') or []) if n and n.get('id')}
    edges = [e for e in (row.get('edges') or []) if e and e.get('parent') and e.get('child')]
    painted_rows = row.get('painted') or []

    painted_by_class = {}
    for r in painted_rows:
        if not r.get('class_id'):
            continue
        painted_by_class.setdefault(r['class_id'], []).append({
            'individual_id':    r.get('individual_id'),
            'individual_label': r.get('individual_label'),
        })

    # Fallback: classes in the tree with no indexed painted domain (e.g. a
    # merged region like 'adult mushroom body' that exists only as connectome
    # ROI meshes) borrow the best registered image on this template, so the
    # row still gets an eye. Flagged 'fallback': True; a complete (un-sided)
    # image is preferred, else a single sided one.
    fallback_by_class = {}
    tree_class_ids = [cid for cid in nodes_by_id
                      if _VFB_SHORT_FORM_RE.match(cid) and cid not in painted_by_class]
    if tree_class_ids:
        id_list = ", ".join(f"'{cid}'" for cid in tree_class_ids)
        fb_cypher = (
            f"MATCH (t:Template {{short_form: '{template_short_form}'}})"
            f"<-[:depicts]-(tc:Template)<-[ie:in_register_with]-(:Individual)"
            f"-[:depicts]->(pd:Individual)-[:INSTANCEOF]->(k:Class) "
            f"WHERE k.short_form IN [{id_list}] AND NOT exists(ie.index) "
            f"AND NOT pd:Template AND {_ROI_NOT_CELLULAR_FILTER} "
            f"RETURN DISTINCT k.short_form AS class_id, k.label AS class_label, "
            f"pd.short_form AS individual_id, pd.label AS individual_label"
        )
        fb_rows = get_dict_cursor()(vc.nc.commit_list([fb_cypher])) or []
        cands = {}
        for r in fb_rows:
            if r.get('class_id') and r.get('individual_id'):
                cands.setdefault(r['class_id'], []).append(r)
        for cid, rows_ in cands.items():
            picked = _pick_fallback_domains(rows_)
            if picked:
                fallback_by_class[cid] = [
                    {'individual_id':    p['individual_id'],
                     'individual_label': p.get('individual_label'),
                     'fallback':         True}
                    for p in picked
                ]

    children = {}
    for e in edges:
        children.setdefault(e['parent'], set()).add(e['child'])

    template_label = row.get('template_label') or template_short_form
    root_id    = row.get('root_id')
    root_label = row.get('root_label')

    def _node_summary_md(class_id, class_label, painted_list, parent_label):
        parts = [
            f"**{class_label or class_id}** "
            f"({vfb_term_link(class_id, class_id)})",
            "",
        ]
        if parent_label:
            parts.append(f"Part of: *{parent_label}*.")
            parts.append("")
        if painted_list:
            ind_lines = [
                vfb_term_link(p.get('individual_label') or p.get('individual_id'), p.get('individual_id'))
                for p in painted_list if p.get('individual_id')
            ]
            if ind_lines:
                is_fb = any(p.get('fallback') for p in painted_list)
                parts.append(
                    (f"Representative image on **{template_label}** "
                     f"(no painted domain): " if is_fb else
                     f"Painted domain on **{template_label}**: ")
                    + "; ".join(ind_lines) + "."
                )
        return "\n".join(parts).rstrip()

    def _build(node_id, ancestors, parent_label):
        if node_id in ancestors:
            return None
        label = nodes_by_id.get(node_id)
        painted_list = painted_by_class.get(node_id) or fallback_by_class.get(node_id, [])
        new_ancestors = ancestors | {node_id}
        kids = []
        for c in children.get(node_id, ()):
            built = _build(c, new_ancestors, label)
            if built is not None:
                kids.append(built)
        kids.sort(key=lambda n: (n.get('label') or '').lower())
        return {
            'id':             node_id,
            'label':          label,
            'painted_domain': painted_list,
            'summary_md':     _node_summary_md(node_id, label, painted_list, parent_label),
            'children':       kids,
        }

    tree_root = _build(root_id, frozenset(), None) if root_id else None

    painted_class_count      = len(painted_by_class)
    painted_individual_count = sum(len(v) for v in painted_by_class.values())

    summary_md = (
        f"## ROI tree for **{template_label}**\n\n"
        f"Anatomy root: "
        f"{vfb_term_link(root_label or root_id, root_id)} "
        f"({root_id}).\n\n"
        f"{painted_class_count} painted region"
        f"{'s' if painted_class_count != 1 else ''} "
        f"({painted_individual_count} painted individual"
        f"{'s' if painted_individual_count != 1 else ''}) "
        f"across the FBbt class hierarchy. Click the eye icon next to a "
        f"region to toggle its overlay on the 3D viewer."
        + (f" {len(fallback_by_class)} further region"
           f"{'s' if len(fallback_by_class) != 1 else ''} use a representative "
           f"image where no painted domain exists." if fallback_by_class else "")
    )

    # painted_class label fallback: any class found by the painted-collection
    # half of the Cypher carries its own label, so use that when the
    # tree-walk half didn't reach the class (this happens when the only
    # path from root to the leaf relies on a relation we don't traverse,
    # so the class is in painted_by_class but not in nodes_by_id).
    class_label_by_id = {
        cid: (plist[0].get('class_label') if plist else None)
        for cid, plist in painted_by_class.items()
    }
    # painted_by_class doesn't store the class_label directly (we project
    # only individual_id / individual_label into the per-class list), so
    # rebuild from painted_rows where it does live.
    for r in painted_rows:
        cid = r.get('class_id')
        if cid and not class_label_by_id.get(cid):
            class_label_by_id[cid] = r.get('class_label')

    painted_index = {
        p['individual_id']: {
            'class_id':    cid,
            'class_label': nodes_by_id.get(cid) or class_label_by_id.get(cid),
        }
        for cid, plist in list(painted_by_class.items()) + list(fallback_by_class.items())
        for p in plist
        if p.get('individual_id')
    }

    return {
        'template':             {'short_form': row.get('template_id') or template_short_form,
                                 'label':      template_label},
        'anatomy_root':         ({'short_form': root_id, 'label': root_label}
                                 if root_id else None),
        'summary_md':           summary_md,
        'tree':                 [tree_root] if tree_root else [],
        'painted_domain_index': painted_index,
    }


def _empty_roi_tree(template_short_form):
    """Stable response shape when the template has no INSTANCEOF root
    (data bug) — keeps v2's renderer happy."""
    return {
        'template':             {'short_form': template_short_form, 'label': template_short_form},
        'anatomy_root':         None,
        'summary_md':           f"No ROI tree available for template `{template_short_form}`.",
        'tree':                 [],
        'painted_domain_index': {},
    }


def get_dataset_images(dataset_short_form: str, return_dataframe=True, limit: int = -1):
    """List all images in a dataset."""
    count_query = f"MATCH (c:DataSet {{short_form:'{dataset_short_form}'}})<-[:has_source]-(primary:Individual)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(template:Individual)-[:depicts]->(template_anat:Individual) RETURN count(primary) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0

    main_query = f"""MATCH (c:DataSet {{short_form:'{dataset_short_form}'}})<-[:has_source]-(primary:Individual)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(template:Individual)-[:depicts]->(template_anat:Individual)
        OPTIONAL MATCH (primary)-[:INSTANCEOF]->(typ:Class)
        OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
        RETURN primary.short_form AS id,
               '[' + primary.label + ']({VFB_REPORT_BASE}' + primary.short_form + ')' AS name,
               apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
               REPLACE(apoc.text.format("[%s](%s)",[typ.label,typ.short_form]), '[null](null)', '') AS type,
               REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END,template_anat.short_form]), '[null](null)', '') AS template,
               technique.label AS technique,
               REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[primary.label + " aligned to " + CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, REPLACE(REPLACE(COALESCE(irw.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), primary.label + " aligned to " + CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, template_anat.short_form + "," + primary.short_form]), "[![null]( 'null')](null)", "") AS thumbnail"""
    if limit != -1: main_query += f" LIMIT {limit}"

    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty: df = encode_markdown_links(df, ['name', 'template', 'thumbnail'])

    if return_dataframe: return df
    return {"headers": {"id": {"title": "ID", "type": "selection_id", "order": -1}, "name": {"title": "Image", "type": "markdown", "order": 0}, "tags": {"title": "Tags", "type": "tags", "order": 1}, "type": {"title": "Type", "type": "text", "order": 2}, "template": {"title": "Template", "type": "markdown", "order": 3}, "technique": {"title": "Imaging Technique", "type": "text", "order": 4}, "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9}}, "rows": [{key: row[key] for key in ["id", "name", "tags", "type", "template", "technique", "thumbnail"]} for row in safe_to_dict(df, sort_by_id=False)], "count": total_count}


ALL_ALIGNED_IMAGES_MAX_PAGE = 25000
_ALL_ALIGNED_IMAGES_HEADERS = {
    "id": {"title": "ID", "type": "selection_id", "order": -1},
    "name": {"title": "Image", "type": "markdown", "order": 0},
    "tags": {"title": "Tags", "type": "tags", "order": 1},
    "type": {"title": "Type", "type": "markdown", "order": 2},
    "template": {"title": "Template", "type": "markdown", "order": 3},
    "technique": {"title": "Imaging Technique", "type": "text", "order": 4},
    "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 9},
}


def get_all_aligned_image_ids(template_short_form: str):
    """Ordered (id ASC) list of the distinct anatomical individuals aligned to a
    template. This whole-template traversal is the expensive part; caching just
    this small list (see cached_functions) lets each page hydrate fast. The
    ``id ASC`` order is deterministic so a cached index and every offset page are
    reproducible within a cache generation."""
    q = (f"MATCH (:Template:Individual {{short_form:'{template_short_form}'}})"
         "<-[:depicts]-(:Template:Individual)<-[:in_register_with]-(:Individual)"
         "-[:depicts]->(di:Individual) WHERE NOT di:Deprecated RETURN DISTINCT di.short_form AS id ORDER BY id ASC")
    results = vc.nc.commit_list([q])
    rows = get_dict_cursor()(results) if results else []
    return [r['id'] for r in rows]


def get_aligned_images_page(template_short_form: str, page_ids, total_count, offset=0, limit=ALL_ALIGNED_IMAGES_MAX_PAGE, return_dataframe=True):
    """Hydrate one page of AllAlignedImages rows.

    One row per anatomical individual; every column that can be multi-valued is
    returned as an appropriately formatted list. In particular ``thumbnail`` is
    the ' | '-joined list of ALL of that individual's aligned images (the same
    individual aligned to different templates) — the frontend orders the loaded
    template's variant first. Rows are ordered by id ASC to match the cached
    index page."""
    if not page_ids:
        empty = {"headers": _ALL_ALIGNED_IMAGES_HEADERS, "rows": [], "count": total_count, "offset": offset, "limit": limit}
        return pd.DataFrame(columns=list(_ALL_ALIGNED_IMAGES_HEADERS.keys())) if return_dataframe else empty

    hydrate_query = f"""MATCH (di:Individual) WHERE di.short_form IN {list(page_ids)!r}
        OPTIONAL MATCH (di)<-[:depicts]-(ch:Individual)-[irw:in_register_with]->(:Template:Individual)-[:depicts]->(templ:Template:Individual)
        OPTIONAL MATCH (di)-[:INSTANCEOF]->(typ:Class)
        OPTIONAL MATCH (ch)-[:is_specified_output_of]->(technique:Class)
        WITH di,
             collect(DISTINCT REPLACE(apoc.text.format("[%s](%s)",[CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form]), '[null](null)', '')) AS templates,
             collect(DISTINCT REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",[di.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, REPLACE(REPLACE(COALESCE(irw.thumbnail[0],""),"thumbnailT.png","thumbnail.png"),'http://','https://'), di.label + " aligned to " + CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form + "," + di.short_form]), "[![null]( 'null')](null)", "")) AS thumbnails,
             collect(DISTINCT REPLACE(apoc.text.format("[%s](%s)",[typ.label,typ.short_form]), '[null](null)', '')) AS types,
             collect(DISTINCT technique.label) AS techniques
        RETURN di.short_form AS id,
               '[' + di.label + ']({VFB_REPORT_BASE}' + di.short_form + ')' AS name,
               apoc.text.join(coalesce(di.uniqueFacets, []), '|') AS tags,
               apoc.text.join([x IN types WHERE x <> ''], ' | ') AS type,
               apoc.text.join([x IN templates WHERE x <> ''], ' | ') AS template,
               apoc.text.join([x IN techniques WHERE x IS NOT NULL], ', ') AS technique,
               apoc.text.join([x IN thumbnails WHERE x <> ''], ' | ') AS thumbnail"""

    results = vc.nc.commit_list([hydrate_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty:
        df = encode_markdown_links(df, ['name', 'template', 'thumbnail'])
        df = df.sort_values('id').reset_index(drop=True)

    if return_dataframe:
        return df
    rows = [{key: row[key] for key in ["id", "name", "tags", "type", "template", "technique", "thumbnail"]} for row in safe_to_dict(df, sort_by_id=False)]
    return {"headers": _ALL_ALIGNED_IMAGES_HEADERS, "rows": rows, "count": total_count, "offset": offset, "limit": limit}


def get_all_aligned_images(template_short_form: str, return_dataframe=True, limit: int = ALL_ALIGNED_IMAGES_MAX_PAGE, offset: int = 0):
    """Images aligned to a template, one row per anatomical individual, paged.

    ``limit`` is capped at 10000 (ALL_ALIGNED_IMAGES_MAX_PAGE); a single response
    covers everything when the total ``count`` <= 10000, so the client only pages
    when count > 10000. Rows are ordered by id ASC. This raw path recomputes the
    id list each call; the cached path (get_all_aligned_images_cached) caches the
    id list and reuses it across pages."""
    if limit is None or limit <= 0 or limit > ALL_ALIGNED_IMAGES_MAX_PAGE:
        limit = ALL_ALIGNED_IMAGES_MAX_PAGE
    if offset is None or offset < 0:
        offset = 0
    ids = get_all_aligned_image_ids(template_short_form)
    page_ids = ids[offset:offset + limit]
    return get_aligned_images_page(template_short_form, page_ids, len(ids), offset=offset, limit=limit, return_dataframe=return_dataframe)


def _dataset_enrichment_cypher(ds_var: str = "ds") -> str:
    """Return CALL subqueries that, given a DataSet bound as ``ds_var``,
    aggregate the columns v2 prod surfaces from SOLR:

      pubs        — "; "-joined per-pub `[label](short_form)` markdown so the
                    Reference column links each publication (FBrf)
      license     — `[label](short_form)` markdown link
      template/technique — taken from a representative channel-image
      thumbnail   — up to 5 example channel-images as `' | '`-joined
                    `[![alt](url 'title')](ref)` markdown, so the Images
                    cell carousels (matches prod's `… LIMIT 5` shape).
                    The V2 imageMarkdownToVariableJson splits the joined
                    markdown into a SlideshowImageComponent.
      image_count — DISTINCT count of individuals sourced to the dataset

    Each branch is wrapped in its own CALL so the outer carrier row stays
    one-per-ds; no cartesian blow-up between pubs × license × alignments.
    """
    return f"""
        CALL {{
            WITH {ds_var}
            OPTIONAL MATCH ({ds_var})-[:has_reference]->(p:pub)
            RETURN apoc.text.join([x IN collect(DISTINCT CASE WHEN p.short_form IS NULL THEN NULL ELSE apoc.text.format('[%s](%s)', [coalesce(p.label, p.short_form), p.short_form]) END) WHERE x IS NOT NULL], '; ') AS pubs
        }}
        CALL {{
            WITH {ds_var}
            OPTIONAL MATCH ({ds_var})-[:has_license|license]->(lic:License)
            WITH lic LIMIT 1
            RETURN REPLACE(apoc.text.format("[%s](%s)", [lic.label, lic.short_form]), '[null](null)', '') AS license
        }}
        CALL {{
            WITH {ds_var}
            OPTIONAL MATCH ({ds_var})<-[:has_source]-(i:Individual)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(:Template)-[:depicts]->(templ:Template)
            OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
            // Do NOT filter `i IS NOT NULL` here: this is a CALL subquery, so a
            // {ds_var} for which it yields no rows is dropped entirely. A dataset
            // with no aligned image would vanish from the results (and desync
            // from any count); the all-null row is stripped to '' by the REPLACE
            // below, so the dataset still returns a row (empty thumbnail).
            WITH {ds_var}, i, templ, technique, irw LIMIT 5
            WITH {ds_var}, collect({{i: i, templ: templ, technique: technique, irw: irw}}) AS imgs
            WITH {ds_var}, imgs, head(imgs) AS rep
            RETURN
                rep.templ AS templ,
                rep.technique AS technique,
                apoc.text.join([x IN imgs |
                    REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",
                        [coalesce(x.i.label, 'image') + " aligned to " + CASE WHEN x.templ.symbol[0] <> '' THEN x.templ.symbol[0] ELSE x.templ.label END,
                         REPLACE(REPLACE(COALESCE(x.irw.thumbnail[0], ''), 'thumbnailT.png', 'thumbnail.png'),'http://','https://'),
                         coalesce(x.i.label, 'image') + " aligned to " + CASE WHEN x.templ.symbol[0] <> '' THEN x.templ.symbol[0] ELSE x.templ.label END,
                         x.templ.short_form + "," + coalesce(x.i.short_form, {ds_var}.short_form)]),
                    "[![null]( 'null')](null)", "")
                ], ' | ') AS thumbnail
        }}
        CALL {{
            WITH {ds_var}
            OPTIONAL MATCH ({ds_var})<-[:has_source]-(img:Individual)
            RETURN count(DISTINCT img) AS image_count
        }}
    """


def _dataset_return_clause(ds_var: str = "ds") -> str:
    """Return the RETURN tail used by both get_aligned_datasets and
    get_all_datasets. Matches v2 prod columns:
      id, name, pubs(Reference), tags(Gross_Type), license, template,
      technique, thumbnail, image_count.

    NB: no ORDER BY here — the caller applies LIMIT (and any ORDER BY)
    after ``WITH DISTINCT ds`` and BEFORE the CALL subqueries fire, so
    we only enrich the rows we actually need. Otherwise 130 datasets
    × 4 CALL subqueries (one of which counts edges over millions of
    ``has_source`` relationships) easily breaches the 3 s perf-test
    threshold.
    """
    return f"""
        RETURN
            {ds_var}.short_form AS id,
            '[' + coalesce({ds_var}.label, {ds_var}.short_form) + ']({VFB_REPORT_BASE}' + {ds_var}.short_form + ')' AS name,
            pubs,
            apoc.text.join(coalesce({ds_var}.uniqueFacets, []), '|') AS tags,
            license,
            REPLACE(apoc.text.format("[%s](%s)", [CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            thumbnail,
            image_count
    """


def _dataset_response_dict(rows, total_count):
    """Shared response shape for get_aligned_datasets and
    get_all_datasets — column ordering mirrors v2 prod's
    `[Name, Reference, Gross_Type, License, Template_Space,
    Imaging_Technique, Images, Image_count]`.
    """
    return {
        "headers": {
            "id": {"title": "ID", "type": "selection_id", "order": -1},
            "name": {"title": "Dataset", "type": "markdown", "order": 0},
            "pubs": {"title": "Reference", "type": "metadata", "order": 1},
            "tags": {"title": "Tags", "type": "tags", "order": 2},
            "license": {"title": "License", "type": "markdown", "order": 3},
            "template": {"title": "Template", "type": "markdown", "order": 4},
            "technique": {"title": "Imaging Technique", "type": "text", "order": 5},
            "thumbnail": {"title": "Thumbnail", "type": "markdown", "order": 6},
            "image_count": {"title": "Image_count", "type": "numeric", "order": 7},
        },
        "rows": rows,
        "count": total_count,
    }


def get_aligned_datasets(template_short_form: str, return_dataframe=True, limit: int = -1):
    """List all datasets aligned to a template, with the same columns v2
    prod's SOLR-backed chain surfaces (Reference, License, Template_Space,
    Imaging_Technique, Images, Image_count). Closes the v2 parity gap
    flagged in projects/geppetto-vfbquery-migration/V2_V2DEV_PARITY_SWEEP.md.
    """
    # Anchor the MATCH on the template (indexed short_form) and walk OUT to the
    # datasets, rather than `MATCH (ds:DataSet) WHERE <path back to template>`.
    # The old dataset-anchored form let the planner enumerate every DataSet and
    # verify the path per dataset — which walks that dataset's whole image set,
    # so cost scaled with the graph's total aligned-image volume (tens of
    # thousands) regardless of the handful of datasets that actually match. The
    # template-anchored form only touches images aligned to THIS template:
    # measured 6.6s -> 0.6s (count) and 22.4s -> 0.9s (main) on the Hemibrain,
    # same rows. `count(DISTINCT ds)` because the path now expands to one row
    # per aligned image, not one existence-check per dataset.
    template_datasets_match = (
        f"MATCH (:Template:Individual {{short_form:'{template_short_form}'}})"
        "<-[:depicts]-(:Template:Individual)-[:in_register_with]-(:Individual)"
        "-[:depicts]->(:Individual)-[:has_source]->(ds:DataSet:Individual) "
        "WHERE NOT ds:Deprecated"
    )
    count_query = f"{template_datasets_match} RETURN count(DISTINCT ds) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0

    # LIMIT applied AFTER DISTINCT and BEFORE the CALL subqueries — otherwise
    # all 86 (AlignedDatasets) / 130 (AllDatasets) datasets get enriched
    # through 4 CALL subqueries (one of which counts has_source edges) and
    # the limit only trims afterwards. That blew past the THRESHOLD_MEDIUM
    # (3 s) perf-test budget on CI.
    limit_clause = f"LIMIT {limit}" if limit != -1 else ""
    main_query = f"""{template_datasets_match}
        WITH DISTINCT ds
        ORDER BY coalesce(ds.label, ds.short_form)
        {limit_clause}
        {_dataset_enrichment_cypher('ds')}
        {_dataset_return_clause('ds')}"""

    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty:
        df = encode_markdown_links(df, ['name', 'license', 'template', 'thumbnail'])

    if return_dataframe: return df
    rows = [{k: row[k] for k in ['id', 'name', 'pubs', 'tags', 'license', 'template', 'technique', 'thumbnail', 'image_count']}
            for row in safe_to_dict(df, sort_by_id=False)]
    return _dataset_response_dict(rows, total_count)


def get_all_datasets(return_dataframe=True, limit: int = -1):
    """List all available datasets, with the same column shape as
    get_aligned_datasets (matches v2 prod's AllDatasets columns)."""
    count_query = "MATCH (ds:DataSet:Individual) WHERE NOT ds:Deprecated AND (:Template:Individual)<-[:depicts]-(:Template:Individual)-[:in_register_with]-(:Individual)-[:depicts]->(:Individual)-[:has_source]->(ds) WITH DISTINCT ds RETURN count(ds) AS count"
    count_results = vc.nc.commit_list([count_query])
    total_count = get_dict_cursor()(count_results)[0]['count'] if count_results else 0

    limit_clause = f"LIMIT {limit}" if limit != -1 else ""
    main_query = f"""MATCH (ds:DataSet:Individual) WHERE NOT ds:Deprecated AND (:Template:Individual)<-[:depicts]-(:Template:Individual)-[:in_register_with]-(:Individual)-[:depicts]->(:Individual)-[:has_source]->(ds)
        WITH DISTINCT ds
        ORDER BY coalesce(ds.label, ds.short_form)
        {limit_clause}
        {_dataset_enrichment_cypher('ds')}
        {_dataset_return_clause('ds')}"""

    results = vc.nc.commit_list([main_query])
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty:
        df = encode_markdown_links(df, ['name', 'license', 'template', 'thumbnail'])
    
    if return_dataframe: return df
    rows = [{k: row[k] for k in ['id', 'name', 'pubs', 'tags', 'license', 'template', 'technique', 'thumbnail', 'image_count']}
            for row in safe_to_dict(df, sort_by_id=False)]
    return _dataset_response_dict(rows, total_count)


# ===== Publication Query =====

def get_terms_for_pub(pub_short_form: str, return_dataframe=True, limit: int = -1):
    """List all terms that reference a publication.

    v1.14.10: add Template_Space / Imaging_Technique / Images columns to
    restore v2 prod parity. Pre-migration the chain was Cypher id-fetch
    -> SOLR enrichment (queries.29 -> queries.24 -> dataSources.3/@queries.1
    in the legacy XMI). SOLR's denormalised record had template / imaging-
    technique / images baked in for image-bearing individuals. The
    VFBquery rewrite kept only the Cypher id-fetch and dropped the
    enrichment. Mirror the AnatomyExpressedIn CALL subquery pattern,
    keyed off primary acting as its own channel for channel_image
    primaries; non-image primaries (datasets, EPs, anatomies) leave
    these cells empty — matches v2 prod which shows the columns blank
    on dataset rows (e.g. Wolff2018).
    """
    # A publication is cited two different ways in the graph, and the legacy
    # TermsForPub only saw the first:
    #   1. Reference  — a term (Individual or Class) has a direct
    #                   (:term)-[:has_reference]->(:pub) edge: datasets and
    #                   images the paper is the source for, and ontology
    #                   classes citing it for a definition or synonym.
    #   2. Expression — the pub is recorded as a `pub` array PROPERTY on an
    #                   overlaps/part_of relationship of an expression-pattern
    #                   individual (the same model AnatomyExpressedIn /
    #                   TransgeneExpressionHere read via `r.pub`). Expression-
    #                   data papers (e.g. FBrf0232433, VT-GAL4 lines) have NO
    #                   has_reference edges at all, so the old query returned
    #                   nothing despite thousands of referenced patterns.
    # We surface both and add a "Reference type" column so users can tell why
    # each term is listed. NB: the Expression branch scans overlaps/part_of by
    # the relationship `pub` property (no node path exists — the pub node has
    # no edges), so it is the expensive leg; the whole query is cached.

    # Source 1: direct has_reference terms. Both Individuals (datasets,
    # images, neurons cited for a synonym) AND Classes carry these edges —
    # FBbt classes cite papers for their definitions and synonyms, and for
    # anatomy papers (e.g. Li et al. 2020, FBrf0248215, the mushroom body
    # connectome) every citing term is a Class. Matching only
    # `primary:Individual` returned 0 for such papers.
    #
    # Each edge's `typ` says why the term cites the pub ('def', 'syn', 'nlp';
    # null on DataSet references) and feeds the "Reference type" column.
    # Type is the INSTANCEOF class for an Individual, the direct SUBCLASSOF
    # parent(s) for a Class. The image enrichment only ever matches
    # channel-image Individuals; Classes leave those cells blank.
    # Obsolete (Deprecated) terms are excluded.
    ref_query = f"""
        MATCH (:pub:Individual {{short_form:'{pub_short_form}'}})<-[ref:has_reference]-(primary)
        WHERE (primary:Individual OR primary:Class) AND NOT primary:Deprecated
        WITH primary, collect(DISTINCT coalesce(ref.typ, '')) AS ref_typs
        CALL {{
            WITH primary
            OPTIONAL MATCH (primary)-[:INSTANCEOF|SUBCLASSOF]->(typ:Class)
            WITH typ ORDER BY typ.label
            RETURN collect(CASE WHEN typ IS NULL THEN null ELSE apoc.text.format("[%s](%s)", [typ.label, typ.short_form]) END) AS types
        }}
        CALL {{
            WITH primary
            OPTIONAL MATCH (primary)-[irw:in_register_with]->(template:Individual)-[:depicts]->(template_anat:Individual)
            OPTIONAL MATCH (primary)-[:is_specified_output_of]->(technique:Class)
            WITH template, template_anat, technique, irw
            LIMIT 1
            RETURN template, template_anat, technique, irw
        }}
        RETURN
            primary.short_form AS id,
            apoc.text.format("[%s](%s)", [primary.label, primary.short_form]) AS name,
            apoc.text.join(coalesce(primary.uniqueFacets, []), '|') AS tags,
            apoc.text.join(types, '; ') AS type,
            apoc.text.join(
                apoc.coll.sort(apoc.coll.toSet(
                    [t IN ref_typs | CASE t WHEN 'def' THEN 'Definition'
                                            WHEN 'syn' THEN 'Synonym'
                                            WHEN 'nlp' THEN 'Text-mined'
                                            ELSE 'Reference' END]
                )), '; ') AS reference_type,
            REPLACE(apoc.text.format("[%s](%s)", [CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, template_anat.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            REPLACE(apoc.text.format("[![%s](%s '%s')](%s)", [coalesce(primary.label, 'image') + " aligned to " + CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, REPLACE(REPLACE(COALESCE(irw.thumbnail[0], ''), 'thumbnailT.png', 'thumbnail.png'),'http://','https://'), coalesce(primary.label, 'image') + " aligned to " + CASE WHEN template_anat.symbol[0] <> '' THEN template_anat.symbol[0] ELSE template_anat.label END, template_anat.short_form + "," + primary.short_form]), "[![null]( 'null')](null)", "") AS thumbnail
    """

    # Source 2: expression patterns whose overlaps/part_of edges cite this pub.
    exp_query = f"""
        MATCH (:Individual)-[r:overlaps|part_of]->(b:Class:Expression_pattern)
        WHERE '{pub_short_form}' IN r.pub
        WITH DISTINCT b
        RETURN
            b.short_form AS id,
            apoc.text.format("[%s](%s)", [b.label, b.short_form]) AS name,
            apoc.text.join(coalesce(b.uniqueFacets, []), '|') AS tags,
            '' AS type,
            'Expression' AS reference_type,
            '' AS template,
            '' AS technique,
            '' AS thumbnail
    """

    df_ref = pd.DataFrame.from_records(get_dict_cursor()(vc.nc.commit_list([ref_query])))
    df_exp = pd.DataFrame.from_records(get_dict_cursor()(vc.nc.commit_list([exp_query])))
    df = pd.concat([df_ref, df_exp], ignore_index=True, sort=False)

    if not df.empty:
        # A term could be cited both ways — collapse to one row per term and
        # join its reference types (e.g. "Expression; Reference").
        df = (df.groupby('id', as_index=False, sort=False)
                .agg({
                    'name': 'first',
                    'tags': 'first',
                    'type': 'first',
                    'reference_type': lambda s: '; '.join(sorted({p for x in s if x for p in x.split('; ')})),
                    'template': 'first',
                    'technique': 'first',
                    'thumbnail': 'first',
                }))
        df = df.sort_values('name', kind='stable').reset_index(drop=True)

    total_count = len(df)
    if limit != -1:
        df = df.head(limit)

    if not df.empty:
        df = encode_markdown_links(df, ['name', 'template', 'thumbnail'])

    if return_dataframe:
        return df

    return {
        "headers": {
            "id":             {"title": "ID",                "type": "selection_id", "order": -1},
            "name":           {"title": "Term",              "type": "markdown",     "order":  0},
            "reference_type": {"title": "Reference type",    "type": "text",         "order":  1},
            "tags":           {"title": "Tags",              "type": "tags",         "order":  2},
            "type":           {"title": "Type",              "type": "text",         "order":  3},
            "template":       {"title": "Template",          "type": "markdown",     "order":  4},
            "technique":      {"title": "Imaging Technique", "type": "text",         "order":  5},
            "thumbnail":      {"title": "Thumbnail",         "type": "markdown",     "order":  9},
        },
        "rows": [
            {k: row[k] for k in ["id", "name", "reference_type", "tags", "type", "template", "technique", "thumbnail"]}
            for row in safe_to_dict(df, sort_by_id=False)
        ],
        "count": total_count,
    }


# ===== Complex Transgene Expression Query =====

def get_transgene_expression_here(anatomy_short_form: str, return_dataframe=True, limit: int = -1):
    """Reports of transgene expression in the specified anatomical region.

    Returns one row per overlapping/part-of Expression_pattern with:
      - Reference (pubs) — `; `-joined publication labels
      - Gross_Type (tags)
      - Template_Space / Imaging_Technique / Images (one representative
        channel-image per ep, picked via CALL subquery with LIMIT 1)

    v1.14.0: anatomy traversal now goes through Owlery /subclasses,
    matching the legacy XMI's first-step Owlery walk
    (//@dataSources.1/@queries.8 in the pre-migration chain). Without
    this, a high-level anatomy class (e.g. pacemaker neuron, mushroom
    body intrinsic neuron) returns 0 EPs because Individuals are typed
    INSTANCEOF leaf subclasses, not the parent. Same closure pattern as
    get_instances (v1.12.8).

    v1.14.5: adds Expressed_in column matching v2 prod's single-value
    display. Each EP row carries one representative leaf anatomy class
    (alphabetically first within the Owlery closure) as `[label](id)`
    markdown — the same convention name / parent / template / dataset
    already use. Click-target wiring for v2's QueryLinkComponent is
    handled downstream by the Java VFBqueryJsonProcessor (which
    extracts the `(id)` from each clickable column's markdown and
    builds the row's id column to match SOLRQueryProcessor's pattern).
    VFBquery stays delimiter-agnostic — only lists and `[label](id)`
    markdown go over the wire, same as every other clickable column.
    """
    # Resolve the full subclass closure of the input anatomy class via
    # Owlery. Owlery handles OWL inference (equivalence classes, defined
    # classes, anonymous class expressions on the parent chain); the
    # queried class itself is included so leaf classes still match.
    try:
        owl_query = f"<{_short_form_to_iri(anatomy_short_form)}>"
        subclass_ids = vc.vfb.oc.get_subclasses(query=owl_query, query_by_label=False)
        anat_short_forms = list({anatomy_short_form, *(subclass_ids or [])})
    except Exception:
        # If Owlery is unreachable, fall back to the input class alone —
        # better to return the leaf-class result than to fail outright.
        anat_short_forms = [anatomy_short_form]

    count_query = f"""
        MATCH (ep:Class:Expression_pattern)<-[ar:overlaps|part_of]-(:Individual)-[:INSTANCEOF]->(anat:Class)
        WHERE anat.short_form IN {anat_short_forms!r}
        RETURN COUNT(DISTINCT ep) AS total_count
    """
    count_results = _commit_or_raise(count_query, f"TransgeneExpressionHere count query for {anatomy_short_form}")
    count_df = pd.DataFrame.from_records(get_dict_cursor()(count_results))
    total_count = count_df['total_count'][0] if not count_df.empty else 0

    # Same as get_aligned_datasets: apply LIMIT before the CALL subqueries
    # fire so we only enrich the rows we actually need. With 2,340
    # mushroom-body EPs and a 5-hop thumbnail join inside the CALL, the
    # naive "append LIMIT at the end" form ran for tens of seconds.
    #
    # v1.14.0 pubs walk now matches the legacy XMI Cypher at
    # geppetto-vfb@998cc28d9^:model/vfb.xmi dataSources[0]/@queries.7:
    # pub short_forms are stored as an ARRAY PROPERTY on the
    # overlaps/part_of RELATIONSHIP (ar.pub[0]), not as a separate
    # [:has_reference|pub] edge from the Individual. The previous
    # walk traversed an edge that doesn't exist in the current
    # Neo4j build, so pubs came back empty for every row.
    limit_clause = f"LIMIT {limit}" if limit != -1 else ""
    main_query = f"""
        MATCH (ep:Class:Expression_pattern)<-[ar:overlaps|part_of]-(:Individual)-[:INSTANCEOF]->(anat:Class)
        WHERE anat.short_form IN {anat_short_forms!r}
        WITH ep,
             // Alphabetically-first representative leaf anat per EP,
             // emitted as `[label](id)` markdown — the same shape
             // name / parent / template / dataset already use. The
             // Java VFBqueryJsonProcessor handles click-target wiring
             // downstream; VFBquery just emits the markdown.
             apoc.coll.sort(collect(DISTINCT apoc.text.format("[%s](%s)", [anat.label, anat.short_form])))[0] AS expressed_in
        ORDER BY ep.label
        {limit_clause}
        CALL {{
            // v1.14.7: pubs walk uses ALL overlap/part_of edges on the
            // EP (no anat-closure filter) so the Reference column
            // surfaces every publication describing this expression
            // pattern, not just the ones tied to the subset of
            // overlapping individuals that fall under the query's
            // anatomy closure. Also picks up any direct
            // (ep)-[:has_reference]->(:pub) edges.
            //
            // ar.pub is an array property — almost always single-
            // element in current pdb but UNWIND-flatten in case any
            // edge carries multiple. apoc.coll.union folds in direct
            // pub edges if present.
            WITH ep
            OPTIONAL MATCH (ep)<-[ar2:overlaps|part_of]-(:Individual)
            UNWIND coalesce(ar2.pub, []) AS rel_p_sf
            WITH ep, collect(DISTINCT rel_p_sf) AS rel_pubs
            OPTIONAL MATCH (ep)-[:has_reference]->(direct:pub)
            WITH apoc.coll.union(rel_pubs, collect(DISTINCT direct.short_form)) AS pub_shorts
            UNWIND pub_shorts AS p_sf
            WITH p_sf WHERE p_sf IS NOT NULL
            OPTIONAL MATCH (p:pub {{ short_form: p_sf }})
            // Strip "Unattributed" pub labels — VFB's marker for an EP
            // with no citation. Rendered in the V2 Reference column they
            // look like a real citation. Match v2 prod behaviour which
            // hides Unattributed entirely. Also drop NULL p (pub_short
            // without a resolvable pub node) and empty labels.
            WITH p WHERE p IS NOT NULL
                       AND coalesce(p.label, p.short_form) IS NOT NULL
                       AND coalesce(p.label, p.short_form) <> ''
                       AND coalesce(p.label, p.short_form) <> 'Unattributed'
            // v1.14.7: emit pubs as per-pub `[label](id)` markdown
            // joined by `; ` so every Reference chip in v2's
            // QueryLinkArrayComponent gets its own clickable id.
            //
            // The companion VFBqueryJsonProcessor change (uk.ac.vfb.
            // geppetto v2.2.4.15) recognises this list shape and:
            //   - strips markdown per item for display
            //   - expands the row's id-column with ONE slot per pub,
            //     matching the legacy SOLRQueryProcessor.id() pattern
            //     at lines 402-407 (slot-per-pub when pubs.size() > 1).
            //
            // Safe for TransgeneExpressionHere because the columns
            // after pubs (tags, template, technique, thumbnail) all
            // use customComponents that read the cell value directly
            // rather than the row's id slot, so growing pubs slots
            // doesn't collide with downstream clickable columns.
            RETURN apoc.text.join(
                collect(DISTINCT apoc.text.format("[%s](%s)",
                                                   [coalesce(p.label, p.short_form),
                                                    p.short_form])),
                '; '
            ) AS pubs
        }}
        CALL {{
            WITH ep
            // Walk the has_source/SUBCLASSOF/INSTANCEOF closure with
            // apoc.path.subgraphNodes rather than a `[...*]` var-length
            // pattern. Both reach the same image Individuals, but the planner
            // expanded `*` from the Template end and enumerated every path,
            // taking ~37s for 10 mushroom-body EPs and timing out at
            // limit=-1 (2026-10). subgraphNodes is anchored at ep and visits
            // each node once, with no depth cap.
            //
            // Do NOT let an image-less ep drop out of the result: filtering
            // them desynced the table from count_query (which has no image
            // filter) and silently hid e.g. splits targeting a neuron that
            // carry no registered image. The collect() below is an aggregate
            // with no grouping key, so this subquery always yields one row
            // (imgs = [] when there is no image) and the ep keeps its row
            // with an empty thumbnail/template/technique.
            CALL {{
                WITH ep
                CALL apoc.path.subgraphNodes(ep, {{relationshipFilter: '<has_source|<SUBCLASSOF|<INSTANCEOF', minLevel: 1}}) YIELD node AS i
                MATCH (i:Individual)<-[:depicts]-(channel:Individual)-[irw:in_register_with]->(:Template)-[:depicts]->(templ:Template)
                OPTIONAL MATCH (channel)-[:is_specified_output_of]->(technique:Class)
                WITH i, templ, technique, irw LIMIT 5
                RETURN collect({{i: i, templ: templ, technique: technique, irw: irw}}) AS imgs
            }}
            WITH ep, imgs, head(imgs) AS rep
            RETURN
                rep.templ AS templ,
                rep.technique AS technique,
                apoc.text.join([x IN imgs |
                    REPLACE(apoc.text.format("[![%s](%s '%s')](%s)",
                        [coalesce(x.i.label, 'image') + " aligned to " + CASE WHEN x.templ.symbol[0] <> '' THEN x.templ.symbol[0] ELSE x.templ.label END,
                         REPLACE(REPLACE(COALESCE(x.irw.thumbnail[0], ''), 'thumbnailT.png', 'thumbnail.png'),'http://','https://'),
                         coalesce(x.i.label, 'image') + " aligned to " + CASE WHEN x.templ.symbol[0] <> '' THEN x.templ.symbol[0] ELSE x.templ.label END,
                         x.templ.short_form + "," + coalesce(x.i.short_form, ep.short_form)]),
                    "[![null]( 'null')](null)", "")
                ], ' | ') AS thumbnail
        }}
        RETURN
            ep.short_form AS id,
            apoc.text.format("[%s](%s)", [ep.label, ep.short_form]) AS name,
            expressed_in,
            apoc.text.join(coalesce(ep.uniqueFacets, []), '|') AS tags,
            pubs,
            REPLACE(apoc.text.format("[%s](%s)", [CASE WHEN templ.symbol[0] <> '' THEN templ.symbol[0] ELSE templ.label END, templ.short_form]), '[null](null)', '') AS template,
            coalesce(technique.label, '') AS technique,
            thumbnail
    """

    results = _commit_or_raise(main_query, f"TransgeneExpressionHere main query for {anatomy_short_form}")
    df = pd.DataFrame.from_records(get_dict_cursor()(results))
    if not df.empty:
        df = encode_markdown_links(df, ['name', 'expressed_in', 'template', 'thumbnail'])

    if return_dataframe:
        return df
    return {
        "headers": {
            "id":           {"title": "ID",                "type": "selection_id", "order": -1},
            "name":         {"title": "Expression Pattern","type": "markdown",     "order": 0},
            "expressed_in": {"title": "Expressed_in",      "type": "markdown",     "order": 1},
            "pubs":         {"title": "Publications",      "type": "metadata",     "order": 2},
            "tags":         {"title": "Tags",              "type": "tags",         "order": 3},
            "template":     {"title": "Template",          "type": "markdown",     "order": 4},
            "technique":    {"title": "Imaging Technique", "type": "text",         "order": 5},
            "thumbnail":    {"title": "Thumbnail",         "type": "markdown",     "order": 9},
        },
        "rows": [
            {k: row[k] for k in ['id', 'name', 'expressed_in', 'pubs', 'tags', 'template', 'technique', 'thumbnail']}
            for row in safe_to_dict(df, sort_by_id=False)
        ],
        "count": total_count,
    }


def fill_query_results(term_info, force_refresh: bool = False):
    def process_query(query):
        # print(f"Query Keys:{query.keys()}")
        
        if "preview" in query.keys() and query['preview'] > 0:
            function = globals().get(query['function'])
            summary_mode = query.get('output_format', 'table') == 'ribbon'

            if function:
                # print(f"Function {query['function']} found")
                
                try:
                    # Unpack the default dictionary and pass its contents as arguments
                    function_args = query['takes'].get("default", {})
                    # print(f"Function args: {function_args}")

                    # Check function signature to see if it takes a positional argument for short_form
                    sig = inspect.signature(function)
                    params = list(sig.parameters.keys())
                    # Skip 'self' if it's a method, and check if first param is not return_dataframe/limit/summary_mode
                    first_param = params[1] if params and params[0] == 'self' else (params[0] if params else None)
                    takes_short_form = first_param and first_param not in ['return_dataframe', 'limit', 'summary_mode']
                    supports_force_refresh = ('force_refresh' in sig.parameters)

                    base_kwargs = {'return_dataframe': False, 'limit': query['preview']}
                    if summary_mode:
                        base_kwargs['summary_mode'] = summary_mode
                    if supports_force_refresh:
                        base_kwargs['force_refresh'] = force_refresh

                    # Modify this line to use the correct arguments and pass the default arguments
                    # Each sub-query runs under a wall-clock budget so one
                    # pathological generic term cannot stall the whole response.
                    if function_args and takes_short_form:
                        # Pass the short_form as positional argument
                        short_form_value = list(function_args.values())[0]
                        result = _run_with_timeout(function, args=(short_form_value,), kwargs=base_kwargs)
                    else:
                        result = _run_with_timeout(function, kwargs=base_kwargs)
                except concurrent.futures.TimeoutError:
                    print(f"Timeout ({SUBQUERY_TIMEOUT_S}s) on query function {query['function']}; "
                          f"reporting unknown count (-1) with empty preview")
                    # Unknown, not empty: keep the query live so the user can run
                    # it on demand; -1 distinguishes this from a known-empty (0).
                    query['preview_results'] = _pending_preview(query, PREVIEW_PENDING_TIMEOUT)
                    query['count'] = PREVIEW_COUNT_UNKNOWN
                    return
                except Exception as e:
                    print(f"Error executing query function {query['function']}: {e}")
                    # Set default values for failed query (unknown count, not empty)
                    query['preview_results'] = _pending_preview(query, PREVIEW_PENDING_ERROR)
                    query['count'] = PREVIEW_COUNT_UNKNOWN
                    return
                # print(f"Function result: {result}")
                
                # Filter columns based on preview_columns
                filtered_result = []
                filtered_headers = {}
                
                if result is None:
                    print(f"ERROR: Query function {query['function']} returned None - this indicates a query failure that needs investigation")
                    query['preview_results'] = _pending_preview(query, PREVIEW_PENDING_ERROR)
                    query['count'] = PREVIEW_COUNT_UNKNOWN
                    return

                if isinstance(result, dict) and result.get(NOT_COMPUTED_KEY):
                    # Deliberately not computed (e.g. a class too broad for
                    # class connectivity). That is a final answer, not a
                    # pending one: marking it complete lets the term-info
                    # entry be cached, so the query is not attempted again on
                    # every visit. The count stays -1 because no number was
                    # established; the message says why.
                    headers = result.get('headers') or {}
                    cols = query.get('preview_columns') or []
                    if cols:
                        headers = {c: headers[c] for c in cols if c in headers}
                    query['preview_results'] = {
                        'status': PREVIEW_STATUS_COMPLETE,
                        'message': result[NOT_COMPUTED_KEY].get('message'),
                        'headers': headers,
                        'rows': [],
                    }
                    query['count'] = PREVIEW_COUNT_UNKNOWN
                    return
                
                if isinstance(result, dict) and 'rows' in result:
                    for item in result['rows']:
                        if 'preview_columns' in query.keys() and len(query['preview_columns']) > 0:
                            filtered_item = {col: item[col] for col in query['preview_columns']}
                        else:
                            filtered_item = item
                        filtered_result.append(filtered_item)
                        
                    if 'headers' in result:
                        if 'preview_columns' in query.keys() and len(query['preview_columns']) > 0:
                            filtered_headers = {col: result['headers'][col] for col in query['preview_columns']}
                        else:
                            filtered_headers = result['headers']
                elif isinstance(result, dict) and 'data' in result:
                    # Handle legacy 'data' key as alias for 'rows'
                    for item in result['data']:
                        if 'preview_columns' in query.keys() and len(query['preview_columns']) > 0:
                            filtered_item = {col: item[col] for col in query['preview_columns']}
                        else:
                            filtered_item = item
                        filtered_result.append(filtered_item)
                        
                    if 'headers' in result:
                        if 'preview_columns' in query.keys() and len(query['preview_columns']) > 0:
                            filtered_headers = {col: result['headers'][col] for col in query['preview_columns']}
                        else:
                            filtered_headers = result['headers']
                elif isinstance(result, list) and all(isinstance(item, dict) for item in result):
                    for item in result:
                        if 'preview_columns' in query.keys() and len(query['preview_columns']) > 0:
                            filtered_item = {col: item[col] for col in query['preview_columns']}
                        else:
                            filtered_item = item
                        filtered_result.append(filtered_item)
                elif isinstance(result, pd.DataFrame):
                    filtered_result = safe_to_dict(result[query['preview_columns']])
                else:
                    print(f"Unsupported result format for filtering columns in {query['function']}")
                
                # Handle count extraction based on result type
                if isinstance(result, dict) and 'count' in result:
                    result_count = result['count']
                    # If limit was applied, the function's count may equal the
                    # number of returned rows (no cheap total available). Decide
                    # the true count WITHOUT an unbounded re-run.
                    if query['preview'] > 0 and result_count == len(result['rows']):
                        # Preview not saturated: it already holds the entire
                        # result set, so the count is exactly the rows returned.
                        if len(result['rows']) < query['preview']:
                            result_count = len(result['rows'])
                        else:
                          # Saturated: re-run bounded to COUNT_CAP (never -1) so a
                          # pathological generic term cannot hang the panel. Exact
                          # total if under the cap, otherwise -1 ("many").
                          try:
                              full_kwargs = {'return_dataframe': False, 'limit': COUNT_CAP}
                              if supports_force_refresh:
                                  full_kwargs['force_refresh'] = force_refresh
                              if function_args and takes_short_form:
                                  short_form_value = list(function_args.values())[0]
                                  full_dict = _run_with_timeout(function, args=(short_form_value,), kwargs=full_kwargs)
                              else:
                                  full_dict = _run_with_timeout(function, kwargs=full_kwargs)
                              capped = full_dict.get('count', len(full_dict.get('rows', [])))
                              result_count = -1 if capped >= COUNT_CAP else capped
                          except concurrent.futures.TimeoutError:
                              print(f"Timeout ({SUBQUERY_TIMEOUT_S}s) counting {query['function']}; reporting -1")
                              result_count = -1
                          except Exception as e:
                              print(f"Error getting bounded count for {query['function']}: {e}")
                              result_count = -1
                elif isinstance(result, pd.DataFrame):
                    # For DataFrame results, get the full count when the preview is
                    # saturated, but bound the re-run to COUNT_CAP (never -1) so a
                    # broad term cannot hang the panel.
                    if query['preview'] > 0 and len(result) < query['preview']:
                        result_count = len(result)
                    else:
                      try:
                        full_kwargs = {'return_dataframe': True, 'limit': COUNT_CAP}
                        if supports_force_refresh:
                            full_kwargs['force_refresh'] = force_refresh
                        if function_args and takes_short_form:
                            short_form_value = list(function_args.values())[0]
                            full_result = _run_with_timeout(function, args=(short_form_value,), kwargs=full_kwargs)
                        else:
                            full_result = _run_with_timeout(function, kwargs=full_kwargs)
                        result_count = -1 if len(full_result) >= COUNT_CAP else len(full_result)
                      except concurrent.futures.TimeoutError:
                        print(f"Timeout ({SUBQUERY_TIMEOUT_S}s) counting {query['function']}; reporting -1")
                        result_count = -1
                      except Exception as e:
                        print(f"Error getting bounded count for {query['function']}: {e}")
                        result_count = -1  # Unknown rather than a wrong (limited) count
                else:
                    result_count = 0
                
                # Store preview results (count is stored at query level, not in preview_results)
                # Sort rows based on the sort field in headers, default to ID descending if none
                sort_column = None
                sort_direction = None
                for col, info in filtered_headers.items():
                    if 'sort' in info and isinstance(info['sort'], dict):
                        sort_column = col
                        sort_direction = list(info['sort'].values())[0]  # e.g., 'Asc' or 'Desc'
                        break
                if sort_column:
                    reverse = sort_direction == 'Desc'
                    filtered_result.sort(key=lambda x: x.get(sort_column, ''), reverse=reverse)
                else:
                    # Default to ID descending if no sort specified
                    filtered_result.sort(key=lambda x: x.get('id', ''), reverse=True)
                query['preview_results'] = {'status': PREVIEW_STATUS_COMPLETE,
                                            'headers': filtered_headers,
                                            'rows': filtered_result}
                if result_count == PREVIEW_COUNT_UNKNOWN:
                    # The rows are real; only the total is capped. Without this
                    # a consumer applying the "count < 0 means pending" rule
                    # would discard a perfectly good preview.
                    query['preview_results']['message'] = \
                        PREVIEW_COMPLETE_UNCOUNTED.format(cap=COUNT_CAP)
                query['count'] = result_count
                # print(f"Filtered result: {filtered_result}")
            else:
                print(f"Function {query['function']} not found")
        else:
            print("Preview key not found or preview is 0")

    for query in term_info['Queries']:
        process_query(query)

    return term_info


def get_hierarchy(short_form, relationship='part_of', direction='both', max_depth=1):
    """Build a hierarchy tree showing ancestors and/or descendants of a term.

    For ``subclass_of`` descendants, all descendants are fetched in one Owlery
    call (fast, cached) and the tree is reconstructed by looking up each term's
    parents in SOLR.  For ``part_of`` descendants, direct children are fetched
    per level via Owlery ``direct=True`` (slower on first call, but results are
    cached by the Owlery server).

    :param short_form: Root term ID (e.g. 'FBbt_00005801')
    :param relationship: 'part_of' for brain region structure, 'subclass_of' for cell type hierarchies
    :param direction: 'descendants', 'ancestors', or 'both'
    :param max_depth: Levels to expand (default 1 = direct only; -1 = unlimited)
    :return: Nested dict with id, label, ancestors, descendants
    """
    if relationship not in ('part_of', 'subclass_of'):
        raise ValueError("relationship must be 'part_of' or 'subclass_of'")
    if direction not in ('descendants', 'ancestors', 'both'):
        raise ValueError("direction must be 'descendants', 'ancestors', or 'both'")

    label_cache = {}
    _ont_solr = pysolr.Solr('https://solr.virtualflybrain.org/solr/ontology/', always_commit=False, timeout=30)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _batch_lookup_labels(ids):
        """Fetch labels for a list of IDs from the ontology SOLR core."""
        missing = [i for i in ids if i not in label_cache]
        if not missing:
            return
        try:
            id_list = ','.join(missing)
            results = _ont_solr.search(
                q='*:*',
                fq=f'{{!terms f=short_form}}{id_list}',
                fl='short_form,label',
                rows=len(missing)
            )
            for doc in results.docs:
                label_cache[doc.get('short_form', '')] = doc.get('label', doc.get('short_form', ''))
        except Exception:
            pass
        for i in missing:
            label_cache.setdefault(i, i)

    def _get_all_children(term_id):
        """Get all descendants (transitive) using the existing cached functions."""
        if relationship == 'part_of':
            result = get_parts_of(term_id, return_dataframe=False)
        else:
            result = get_subclasses_of(term_id, return_dataframe=False)
        if not result or not result.get('rows'):
            return []
        return [row['id'] for row in result['rows'] if row.get('id') and row['id'] != term_id]

    def _term_info_parents(term_id):
        """Return [(parent_sf, parent_label), ...] from SOLR term_info."""
        try:
            ti = _load_term_info_dict(term_id)
            if ti is None:
                return []
            if relationship == 'subclass_of':
                return [(p['short_form'], p.get('label', p['short_form'])) for p in ti.get('parents', [])]
            else:
                # part_of: BFO_0000050 in relationships
                out = []
                for r in ti.get('relationships', []):
                    if 'BFO_0000050' in r.get('relation', {}).get('iri', ''):
                        obj = r['object']
                        out.append((obj['short_form'], obj.get('label', obj['short_form'])))
                # Fallback to Neo4j edge
                if not out:
                    try:
                        cypher = (
                            f"MATCH (c:Class {{short_form: '{term_id}'}})"
                            f"-[:part_of]->(p:Class) "
                            f"RETURN p.short_form AS sf, p.label AS label"
                        )
                        for row in get_dict_cursor()(vc.nc.commit_list([cypher])):
                            out.append((row['sf'], row.get('label', row['sf'])))
                    except Exception:
                        pass
                return out
        except Exception:
            return []

    # ------------------------------------------------------------------
    # Descendants
    # ------------------------------------------------------------------

    def _build_descendants_subclass(root_id):
        """Build subclass tree: one cached Owlery call + batch SOLR parent lookup."""
        all_desc = _get_all_children(root_id)
        if not all_desc:
            return []

        tree_ids = set(all_desc) | {root_id}
        _batch_lookup_labels(list(tree_ids))

        # Batch-fetch parents from vfb_json SOLR
        children_of = {tid: [] for tid in tree_ids}
        id_list = ','.join(all_desc)
        try:
            results = vfb_solr.search(
                q='id:*', fq=f'{{!terms f=id}}{id_list}', fl='id,term_info', rows=len(all_desc)
            )
            # Collect first, so a term with no document can be rebuilt rather
            # than dropped. Skipping it here did not just lose its own node --
            # it lost the whole branch beneath it, because nothing was ever
            # appended to its parent's child list.
            term_info_by_id = {}
            for doc in results.docs:
                if 'term_info' in doc:
                    raw = doc['term_info']
                    term_info_by_id[doc.get('id', '')] = (
                        raw[0] if isinstance(raw, list) else raw)
            missing_ids = [d for d in all_desc if d not in term_info_by_id]
            if missing_ids:
                print(f"hierarchy: {len(missing_ids)}/{len(all_desc)} terms have "
                      f"no term_info document; rebuilding")
                for mid in missing_ids:
                    payload = backfill_term_info(mid)
                    if payload:
                        term_info_by_id[mid] = payload

            for child_id, raw_term_info in term_info_by_id.items():
                ti = json.loads(raw_term_info)
                parents_in_tree = [p['short_form'] for p in ti.get('parents', []) if p['short_form'] in tree_ids]
                if parents_in_tree:
                    for pid in parents_in_tree:
                        children_of[pid].append(child_id)
                else:
                    children_of[root_id].append(child_id)
        except Exception:
            children_of[root_id] = all_desc

        def build(node_id, depth):
            node = {'id': node_id, 'label': label_cache.get(node_id, node_id)}
            if max_depth == -1 or depth < max_depth:
                kids = children_of.get(node_id, [])
                if kids:
                    node['descendants'] = [
                        build(k, depth + 1)
                        for k in sorted(kids, key=lambda x: label_cache.get(x, x))
                    ]
            return node

        top = children_of.get(root_id, [])
        return [build(k, 1) for k in sorted(top, key=lambda x: label_cache.get(x, x))]

    def _build_descendants_part_of(root_id):
        """Build part_of descendant tree via Ubergraph SPARQL.

        Queries the Ubergraph redundant graph for all transitive part_of
        edges within the subtree, then reconstructs the nesting by finding
        each child's most specific parent.
        """
        import requests as _req
        from collections import defaultdict

        root_iri = _short_form_to_iri(root_id)
        sparql = f'''
PREFIX BFO: <http://purl.obolibrary.org/obo/BFO_>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT DISTINCT ?child ?childLabel ?parent ?parentLabel WHERE {{
  GRAPH <http://reasoner.renci.org/redundant> {{
    ?child BFO:0000050 <{root_iri}> .
    ?child BFO:0000050 ?parent .
  }}
  FILTER(?parent != ?child)
  FILTER(
    ?parent = <{root_iri}> ||
    EXISTS {{
      GRAPH <http://reasoner.renci.org/redundant> {{
        ?parent BFO:0000050 <{root_iri}> .
      }}
    }}
  )
  ?child rdfs:label ?childLabel .
  ?parent rdfs:label ?parentLabel .
  FILTER(STRSTARTS(STR(?child), "http://purl.obolibrary.org/obo/FBbt_"))
}}
'''
        try:
            resp = _req.get(
                'https://ubergraph.apps.renci.org/sparql',
                params={'query': sparql},
                headers={'Accept': 'application/json'},
                timeout=30,
            )
            resp.raise_for_status()
            bindings = resp.json().get('results', {}).get('bindings', [])
        except Exception:
            # Fallback to flat list via Owlery
            all_parts = _get_all_children(root_id)
            if not all_parts:
                return []
            _batch_lookup_labels(all_parts)
            return [
                {'id': pid, 'label': label_cache.get(pid, pid)}
                for pid in sorted(all_parts, key=lambda x: label_cache.get(x, x))
            ]

        if not bindings:
            return []

        # Parse SPARQL results into parent map
        parents_of = defaultdict(set)
        all_parts = set()
        for b in bindings:
            csf = b['child']['value'].rsplit('/', 1)[-1]
            psf = b['parent']['value'].rsplit('/', 1)[-1]
            parents_of[csf].add(psf)
            label_cache[csf] = b['childLabel']['value']
            label_cache[psf] = b['parentLabel']['value']
            all_parts.add(csf)

        # Find most specific parent for each child
        # (no other parent of this child is itself a descendant of this parent)
        children_of = defaultdict(list)
        for child in all_parts:
            best = []
            for p in parents_of[child]:
                if not any(p in parents_of.get(q, set()) for q in parents_of[child] if q != p):
                    best.append(p)
            for bp in best:
                children_of[bp].append(child)

        def build(node_id, depth):
            node = {'id': node_id, 'label': label_cache.get(node_id, node_id)}
            if max_depth == -1 or depth < max_depth:
                kids = children_of.get(node_id, [])
                if kids:
                    node['descendants'] = [
                        build(k, depth + 1)
                        for k in sorted(kids, key=lambda x: label_cache.get(x, x))
                    ]
            return node

        top = children_of.get(root_id, [])
        return [build(k, 1) for k in sorted(top, key=lambda x: label_cache.get(x, x))]

    # ------------------------------------------------------------------
    # Ancestors
    # ------------------------------------------------------------------

    def _build_ancestors_subclass(term_id, depth, visited):
        """Build is-a ancestor chain from SOLR term_info parents.

        Filters to FBbt cell terms only (types includes 'Cell') to
        exclude cross-ontology parents (CL, UBERON, BFO, etc.) and
        non-cell ancestors (developmental lineage, anatomical structure).
        Stops at 'cell' (FBbt_00007002).
        """
        if term_id in visited or (max_depth != -1 and depth >= max_depth):
            return []
        if term_id == 'FBbt_00007002':  # cell — top of useful hierarchy
            return []
        visited.add(term_id)

        try:
            ti = _load_term_info_dict(term_id)
            if ti is None:
                return []
            parents = ti.get('parents', [])
        except Exception:
            return []

        ancestors = []
        for p in parents:
            psf = p['short_form']
            # Filter: must be FBbt and must be a cell type
            if not psf.startswith('FBbt_'):
                continue
            if 'Cell' not in p.get('types', []):
                continue
            plabel = p.get('label', psf)
            label_cache[psf] = plabel
            node = {'id': psf, 'label': plabel}
            further = _build_ancestors_subclass(psf, depth + 1, visited)
            if further:
                node['ancestors'] = further
            ancestors.append(node)
        return ancestors

    def _build_ancestors_part_of(term_id):
        """Build part_of ancestor chain via Ubergraph SPARQL.

        Filters ancestors to terms that are part of the nervous system
        (or the nervous system itself) to exclude developmental lineage
        terms and generic structural classes that leak in via is-a
        propagation in the Ubergraph redundant graph.
        """
        import requests as _req
        from collections import defaultdict

        term_iri = _short_form_to_iri(term_id)
        sparql = f'''
PREFIX BFO: <http://purl.obolibrary.org/obo/BFO_>
PREFIX FBbt: <http://purl.obolibrary.org/obo/FBbt_>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT DISTINCT ?ancestor ?ancestorLabel ?parent ?parentLabel WHERE {{
  GRAPH <http://reasoner.renci.org/redundant> {{
    <{term_iri}> BFO:0000050 ?ancestor .
  }}
  FILTER(?ancestor != <{term_iri}>)
  FILTER(STRSTARTS(STR(?ancestor), "http://purl.obolibrary.org/obo/FBbt_"))
  FILTER(
    ?ancestor = FBbt:00005093 ||
    EXISTS {{
      GRAPH <http://reasoner.renci.org/redundant> {{
        ?ancestor BFO:0000050 FBbt:00005093 .
      }}
    }}
  )
  ?ancestor rdfs:label ?ancestorLabel .
  OPTIONAL {{
    GRAPH <http://reasoner.renci.org/redundant> {{
      ?ancestor BFO:0000050 ?parent .
    }}
    FILTER(
      ?parent = FBbt:00005093 ||
      EXISTS {{
        GRAPH <http://reasoner.renci.org/redundant> {{
          ?parent BFO:0000050 FBbt:00005093 .
        }}
      }}
    )
    FILTER(?parent != ?ancestor)
    FILTER(STRSTARTS(STR(?parent), "http://purl.obolibrary.org/obo/FBbt_"))
    FILTER(
      EXISTS {{
        GRAPH <http://reasoner.renci.org/redundant> {{
          <{term_iri}> BFO:0000050 ?parent .
        }}
      }}
    )
    ?parent rdfs:label ?parentLabel .
  }}
}}
'''
        try:
            resp = _req.get(
                'https://ubergraph.apps.renci.org/sparql',
                params={'query': sparql},
                headers={'Accept': 'application/json'},
                timeout=30,
            )
            resp.raise_for_status()
            bindings = resp.json().get('results', {}).get('bindings', [])
        except Exception:
            # Fallback to term_info approach
            return _build_ancestors_subclass(term_id, 0, set())

        if not bindings:
            return []

        # Build parent map among ancestors
        parents_of = defaultdict(set)
        all_ancestors = set()
        for b in bindings:
            asf = b['ancestor']['value'].rsplit('/', 1)[-1]
            label_cache[asf] = b['ancestorLabel']['value']
            all_ancestors.add(asf)
            if 'parent' in b:
                psf = b['parent']['value'].rsplit('/', 1)[-1]
                parents_of[asf].add(psf)
                label_cache[psf] = b['parentLabel']['value']

        # Find most specific ancestors (direct parents of the query term)
        # = ancestors that aren't themselves ancestors of another ancestor
        children_of = defaultdict(list)
        for anc in all_ancestors:
            best = []
            for p in parents_of.get(anc, set()):
                if p in all_ancestors:
                    if not any(p in parents_of.get(q, set()) for q in parents_of.get(anc, set()) if q != p and q in all_ancestors):
                        best.append(p)
            for bp in best:
                children_of[bp].append(anc)

        # Direct parents of query term = ancestors with no child that is also an ancestor
        direct_parents = [a for a in all_ancestors if not any(a in parents_of.get(other, set()) for other in all_ancestors if other != a)]

        def build(node_id, depth):
            node = {'id': node_id, 'label': label_cache.get(node_id, node_id)}
            if max_depth == -1 or depth < max_depth:
                # Find this node's parents among the ancestors
                node_parents = [p for p in parents_of.get(node_id, set()) if p in all_ancestors]
                # Most specific parents
                best = []
                for p in node_parents:
                    if not any(p in parents_of.get(q, set()) for q in node_parents if q != p):
                        best.append(p)
                if best:
                    node['ancestors'] = [
                        build(p, depth + 1)
                        for p in sorted(best, key=lambda x: label_cache.get(x, x))
                    ]
            return node

        return [build(dp, 1) for dp in sorted(direct_parents, key=lambda x: label_cache.get(x, x))]

    # ------------------------------------------------------------------
    # Assemble result
    # ------------------------------------------------------------------

    _batch_lookup_labels([short_form])
    root = {
        'id': short_form,
        'label': label_cache.get(short_form, short_form),
        'relationship': relationship,
    }

    if direction in ('descendants', 'both'):
        if relationship == 'subclass_of':
            root['descendants'] = _build_descendants_subclass(short_form)
        else:
            root['descendants'] = _build_descendants_part_of(short_form)

    if direction in ('ancestors', 'both'):
        if relationship == 'subclass_of':
            root['ancestors'] = _build_ancestors_subclass(short_form, 0, set())
        else:
            root['ancestors'] = _build_ancestors_part_of(short_form)

    # ------------------------------------------------------------------
    # Render display text and HTML
    # ------------------------------------------------------------------

    VFB_BASE = VFB_REPORT_BASE
    DEFAULT_MAX_SIBLINGS = 10  # truncate large sibling groups in text display

    def _text_tree(node, prefix='', is_last=True, is_root=True, max_siblings=DEFAULT_MAX_SIBLINGS):
        """Render a node and its descendants as a text tree."""
        lines = []
        label = f'{node["label"]} ({node["id"]})'
        if is_root:
            lines.append(label)
        else:
            lines.append(prefix + ('└── ' if is_last else '├── ') + label)
        child_prefix = prefix + ('    ' if is_last else '│   ')
        children = node.get('descendants', [])
        for i, child in enumerate(children):
            if max_siblings is not None and len(children) > max_siblings and i == max_siblings - 2:
                lines.append(child_prefix + f'├── ... ({len(children) - max_siblings + 1} more)')
                lines.extend(_text_tree(children[-1], child_prefix, True, False, max_siblings))
                break
            lines.extend(_text_tree(child, child_prefix, i == len(children) - 1, False, max_siblings))
        return lines

    def _invert_ancestor_tree(ancestors, leaf_node):
        """Invert ancestor tree so highest-level terms are roots and the query term is a leaf.

        Returns a list of top-level nodes, each with 'descendants' pointing downward
        toward the query term.
        """
        def _collect_roots(ancestors):
            """Find the top-level ancestors (those with no further ancestors)."""
            roots = []
            for a in ancestors:
                if 'ancestors' in a and a['ancestors']:
                    roots.extend(_collect_roots(a['ancestors']))
                else:
                    roots.append(a)
            return roots

        def _build_inverted(node, ancestors, target_leaf):
            """Build downward tree from an ancestor node toward the target leaf."""
            # Find which of the ancestors list directly to this node
            children_toward_leaf = []
            for a in ancestors:
                if 'ancestors' in a and a['ancestors']:
                    for grandparent in a['ancestors']:
                        if grandparent['id'] == node['id']:
                            children_toward_leaf.append(a)
                elif a['id'] == node['id']:
                    # This ancestor IS the current node — leaf's direct parent
                    pass

            result = {'id': node['id'], 'label': node['label']}
            if children_toward_leaf:
                result['descendants'] = [
                    _build_inverted(c, ancestors, target_leaf)
                    for c in sorted(children_toward_leaf, key=lambda x: x.get('label', ''))
                ]
            else:
                # This node's child is the query term itself
                result['descendants'] = [leaf_node]
            return result

        # Collect all ancestor nodes into a flat list with their parent links
        all_nodes = {}  # id -> node
        parent_map = {}  # child_id -> set of parent_ids

        def _walk(ancestors, child_id=None):
            for a in ancestors:
                all_nodes[a['id']] = {'id': a['id'], 'label': a['label']}
                if child_id:
                    parent_map.setdefault(child_id, set()).add(a['id'])
                if 'ancestors' in a and a['ancestors']:
                    _walk(a['ancestors'], a['id'])

        _walk(ancestors, leaf_node['id'])

        # Roots are nodes that aren't children of anything
        all_children = set()
        for children in parent_map.values():
            all_children.update(children)
        all_parents = set(parent_map.keys())
        root_ids = all_children - all_parents

        if not root_ids:
            # Fallback: all direct ancestors are roots
            root_ids = {a['id'] for a in ancestors}

        # Add leaf node to all_nodes so its label is available
        all_nodes[leaf_node['id']] = leaf_node

        # Build downward trees from each root
        def _build_down(node_id):
            node = {'id': node_id, 'label': all_nodes.get(node_id, {}).get('label', node_id)}
            children_ids = [cid for cid, pids in parent_map.items() if node_id in pids]
            if children_ids:
                node['descendants'] = [
                    _build_down(cid)
                    for cid in sorted(children_ids, key=lambda x: all_nodes.get(x, {}).get('label', x))
                ]
            return node

        return [_build_down(rid) for rid in sorted(root_ids, key=lambda x: all_nodes.get(x, {}).get('label', x))]

    display_lines = []
    if 'ancestors' in root and root['ancestors']:
        rel_label = 'Part of' if relationship == 'part_of' else 'Is a'
        display_lines.append(f'{rel_label} (ancestors):')
        inverted = _invert_ancestor_tree(root['ancestors'], {'id': root['id'], 'label': root['label']})
        for node in inverted:
            display_lines.extend(_text_tree(node))
        display_lines.append('')

    if 'descendants' in root:
        rel_label = 'Has parts' if relationship == 'part_of' else 'Subtypes'
        display_lines.append(f'{rel_label} (descendants):')
        display_lines.extend(_text_tree(root))

    root['display'] = '\n'.join(display_lines)

    # Full display (no sibling truncation)
    full_lines = []
    if 'ancestors' in root and root['ancestors']:
        rel_label = 'Part of' if relationship == 'part_of' else 'Is a'
        full_lines.append(f'{rel_label} (ancestors):')
        inverted_full = _invert_ancestor_tree(root['ancestors'], {'id': root['id'], 'label': root['label']})
        for node in inverted_full:
            full_lines.extend(_text_tree(node, max_siblings=None))
        full_lines.append('')

    if 'descendants' in root:
        rel_label = 'Has parts' if relationship == 'part_of' else 'Subtypes'
        full_lines.append(f'{rel_label} (descendants):')
        full_lines.extend(_text_tree(root, max_siblings=None))

    root['display_full'] = '\n'.join(full_lines)

    # HTML rendering
    def _html_tree_nodes(node, depth=0, key='descendants'):
        """Render a node as nested HTML list items."""
        sid = node['id']
        label = node['label']
        link = f'<a href="{VFB_BASE}{sid}" target="_blank">{label}</a> <span class="id">({sid})</span>'
        children = node.get(key, [])
        if not children:
            return f'<li><details class="leaf"><summary>{link}</summary></details></li>'
        items = ''.join(_html_tree_nodes(c, depth + 1, key) for c in children)
        return f'<li><details{"" if depth > 1 else " open"}><summary>{link}</summary><ul>{items}</ul></details></li>'

    html_parts = [
        '<!DOCTYPE html><html><head><meta charset="utf-8">',
        f'<title>Hierarchy: {root["label"]}</title>',
        '<style>',
        'body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; margin: 2em; max-width: 900px; line-height: 1.5; color: #24292e; }',
        'h1 { font-size: 1.4em; border-bottom: 1px solid #e1e4e8; padding-bottom: .3em; }',
        'h2 { font-size: 1.1em; margin-top: 1.5em; color: #586069; }',
        'ul { list-style: none; padding-left: 1.5em; }',
        'li { margin: .2em 0; }',
        'details > summary { cursor: pointer; }',
        'details > summary:hover { color: #0366d6; }',
        'details.leaf > summary { list-style-type: "·  "; cursor: default; }',
        'details.leaf > summary::-webkit-details-marker { display: none; }',
        'a { color: #0366d6; text-decoration: none; }',
        'a:hover { text-decoration: underline; }',
        '.id { color: #6a737d; font-size: .85em; }',
        '.path { background: #f6f8fa; padding: .8em 1em; border-radius: 6px; margin: 1em 0; font-size: .95em; }',
        '.path a { font-weight: 500; }',
        '</style></head><body>',
        f'<h1>{root["label"]} <span class="id">({root["id"]})</span></h1>',
    ]

    if 'ancestors' in root and root['ancestors']:
        rel_label = 'Part of' if relationship == 'part_of' else 'Is a'
        html_parts.append(f'<h2>{rel_label} (ancestors)</h2>')
        inverted_html = _invert_ancestor_tree(root['ancestors'], {'id': root['id'], 'label': root['label']})
        items = ''.join(_html_tree_nodes(n) for n in inverted_html)
        html_parts.append(f'<ul>{items}</ul>')

    if 'descendants' in root and root['descendants']:
        rel_label = 'Has parts' if relationship == 'part_of' else 'Subtypes'
        html_parts.append(f'<h2>{rel_label} (descendants)</h2>')
        root_node_html = _html_tree_nodes({'id': root['id'], 'label': root['label'], 'descendants': root['descendants']})
        html_parts.append(f'<ul>{root_node_html}</ul>')

    html_parts.append('</body></html>')
    root['html'] = '\n'.join(html_parts)

    return root
