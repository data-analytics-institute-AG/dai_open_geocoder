import json
import logging
import math
import os
import re
from time import perf_counter_ns
from urllib.parse import urljoin

import Levenshtein
import requests

logger = logging.getLogger(__name__)
CONFIG = {}
LOADED_CONFIG = False
_SELECT = None
_TIMEOUT = 6
_session = requests.Session()


def load_geocoder_config(config_path=None):
    """Load the Solr configuration atomically or raise a useful exception.

    A failed load must not replace a previously valid configuration or mark
    the module as initialized. Resolve the environment variable on each call.
    """
    global CONFIG, _SELECT, LOADED_CONFIG

    if config_path is None:
        config_path = os.environ.get("OGC_CONFIG_FILE", "conf.json")

    with open(config_path, encoding="utf-8") as config_file:
        config = json.load(config_file)

    if not isinstance(config, dict):
        raise ValueError("Geocoder configuration must be a JSON object")

    # These values are mandatory for address queries; catch missing or empty
    # strategy definitions before they can result in an unrestricted Solr query.
    params = config.get("params")
    strategies = config.get("strategies")
    if (
        not isinstance(params, list)
        or not params
        or not all(isinstance(p, str) and p for p in params)
    ):
        raise ValueError(
            "Configuration 'params' must be a nonempty list of field names"
        )
    if not isinstance(strategies, list) or not strategies:
        raise ValueError("Configuration 'strategies' must be a nonempty list")

    for index, strategy in enumerate(strategies):
        if not isinstance(strategy, dict):
            raise ValueError(f"Strategy {index} must be an object")
        required = strategy.get("params")
        if not isinstance(required, list) or not required:
            raise ValueError(f"Strategy {index} must have nonempty 'params'")
        if not all(isinstance(p, str) and p in params for p in required):
            raise ValueError(
                f"Strategy {index} references a field absent from 'params'"
            )
        if strategy.get("func") not in ("exact", "exact_street", "fuzzy"):
            raise ValueError(f"Strategy {index} has an unknown 'func'")
        if not isinstance(strategy.get("name"), str):
            raise ValueError(f"Strategy {index} needs a string 'name'")

    config["solr_url"] = config.get("solr_url") or "http://solr:8983/solr/addresses"
    select_url = urljoin(config["solr_url"].rstrip("/") + "/", "select")

    CONFIG = config
    _SELECT = select_url
    LOADED_CONFIG = True


def _query_exact(rows=5, *, street_period_variants=False, **kwargs):
    """
    Build a scored exact-match Solr query from nonempty fields.

    Special handling:
    If CONFIG["housenumber_field"] is set, and kwargs contains:
      - that field name (e.g. "hnr")
      - "<field>_int" (e.g. "hnr_int")
    then they are combined as:
      (housenumber:hnr OR housenumber:hnr_int)

    All other fields remain exact matches:
      field:"value"
    """
    q_parts = []

    housenumber_field = CONFIG.get("housenumber_field")
    housenumber_int_field = f"{housenumber_field}_int" if housenumber_field else None

    # Handle housenumber special case once
    if housenumber_field:
        hnr = kwargs.get(housenumber_field)
        hnr_int = kwargs.get(housenumber_int_field)

        hnr_parts = []
        if hnr is not None and hnr != "":
            hnr_parts.append(f'{housenumber_field}:"{hnr}"')
        if hnr_int is not None and hnr_int != "":
            hnr_parts.append(f'{housenumber_field}:"{hnr_int}"')

        if hnr_parts:
            q_parts.append(f"({' OR '.join(hnr_parts)})")

    street_field = CONFIG.get("street_field", "stn")
    for field_name, value in kwargs.items():
        if _is_empty(value) or field_name in (housenumber_field, housenumber_int_field):
            continue
        clause = f'{field_name}:"{value}"'
        # Experimental: try the abbreviation period removed during input
        # normalization, so the exact street can win before fuzzy matching.
        if (
            street_period_variants
            and field_name == street_field
            and value[-1].isalnum()
        ):
            clause = f'({clause} OR {field_name}:"{value}.")'
        q_parts.append(clause)

    # Never turn missing query conditions into a match-all address search.
    if not q_parts:
        raise ValueError("Exact geocoding query has no usable conditions")
    q = " AND ".join(q_parts)

    params = {
        "q": q,
        "rows": rows,
        "wt": "json",
        "fl": "*,score",
    }

    return _solr_select(params)


def _query_exact_street(rows=5, **kwargs):
    """Run the experimental literal street lookup."""
    return _query_exact(rows=rows, street_period_variants=True, **kwargs)


def _query_fuzzy(rows=5, *, preferred_housenumber=None, **kwargs):
    """Dynamic fuzzy Solr query.

    Strategy callers can still pass ``preferred_housenumber``.
    House-number distance ranking happens in ``_run_address_strategy``.
    """
    configured_fields = set(CONFIG.get("params", []))
    fuzzy_field_map = CONFIG.get("params_fuzzy") or {}

    housenumber_field = CONFIG.get("housenumber_field")
    housenumber_int_field = f"{housenumber_field}_int" if housenumber_field else None

    parts = []

    hnr_clause = _build_housenumber_fuzzy_clause(
        kwargs=kwargs,
        housenumber_field=housenumber_field,
        housenumber_int_field=housenumber_int_field,
    )

    if hnr_clause:
        parts.append(hnr_clause)

    for fieldname, value in kwargs.items():
        if _is_empty(value):
            continue

        if fieldname in {housenumber_field, housenumber_int_field}:
            continue

        if fieldname not in configured_fields:
            continue

        solr_fieldname = fuzzy_field_map.get(fieldname, fieldname)

        clause = _dynamic_fuzzy(
            fieldname=solr_fieldname,
            token=value,
            use_multiword_variants=fieldname in fuzzy_field_map,
        )

        if clause:
            parts.append(clause)

    # A match-all fallback could return an arbitrary address as a valid match.
    if not parts:
        raise ValueError("Fuzzy geocoding query has no usable conditions")
    q = " AND ".join(parts)

    params = {
        "q": q,
        "sow": "true",
        "rows": rows,
        "wt": "json",
        "fl": "*,score",
    }

    # Candidate selection is based on Solr score. Numerical house-number
    # distance ranking is applied to the candidate set in Python.
    params["sort"] = "score desc"

    return _solr_select(params)


def query_address(data: dict, rows: int = 5):
    """Geocode an address using the configured strategies in priority order.

    Each strategy receives only its configured input fields. The first strategy
    returning documents wins; if none matches, return an empty result.
    """
    # Configuration becomes loaded only after a successful read and validation.
    if not LOADED_CONFIG:
        load_geocoder_config()

    cleaned = _prepare_address_input(data, CONFIG["params"])
    strategy_functions = _get_strategy_functions()

    for strategy in CONFIG["strategies"]:
        result = _run_address_strategy(
            strategy=strategy,
            cleaned=cleaned,
            params_cfg=CONFIG["params"],
            strategy_functions=strategy_functions,
            rows=rows,
        )
        if result is not None:
            return result

    return {"count": 0, "results": [], "strategy": None}


def _prepare_address_input(data: dict, params_cfg):
    """Clean configured input fields and prepare the numeric house-number form."""
    cleaned = {param: _clean_str(data.get(param)) for param in params_cfg}

    # A full stop at the end of a street abbreviation is punctuation rather
    # than part of the street name: "Josephsburgstr." == "Josephsburgstr".
    # Do not strip inner dots or punctuation from other configured fields.
    street_field = CONFIG.get("street_field", "stn")
    if street_field in cleaned and isinstance(cleaned[street_field], str):
        cleaned[street_field] = _normalize_street_input(cleaned[street_field])

    # House numbers may be queried as supplied and as their leading digits.
    # Keep the original condition: without a nonempty house number, do not
    # introduce the additional '<house-number-field>_int' key.
    housenumber_field = CONFIG.get("housenumber_field")
    if housenumber_field and cleaned.get(housenumber_field):
        integer_field = f"{housenumber_field}_int"
        match = re.match(r"^\d+", cleaned[housenumber_field].strip())
        cleaned[integer_field] = str(match.group()) if match else None

    return cleaned


def _has_required_strategy_params(strategy, values):
    """Check whether every parameter required by a strategy is nonempty."""
    return all(
        param in values and values[param] not in (None, "")
        for param in strategy["params"]
    )


def _build_strategy_kwargs(strategy, cleaned, params_cfg):
    """Copy inputs, clearing fields not used by this strategy.

    The numeric house-number variant is cleared together with its original
    field so it cannot influence a strategy that omits house numbers.
    """
    kwargs = cleaned.copy()
    housenumber_field = CONFIG.get("housenumber_field")

    for param in params_cfg:
        if param not in strategy["params"]:
            if param == housenumber_field:
                kwargs[f"{housenumber_field}_int"] = None
            kwargs[param] = None

    return kwargs


def _run_address_strategy(strategy, cleaned, params_cfg, strategy_functions, rows):
    """Execute one strategy and return its matches, if any.

    If the strategy omits the supplied numeric house number, request at least
    100 candidates. Rank by Solr score descending, then house-number distance
    ascending, before applying the requested result limit.
    """
    started_ns = perf_counter_ns()
    name = strategy["name"]
    outcome = "error"
    result_count = 0

    try:
        strategy_func = strategy_functions[strategy["func"]]
        if not _has_required_strategy_params(strategy, cleaned):
            outcome = "skipped_missing_params"
            return None

        kwargs = _build_strategy_kwargs(strategy, cleaned, params_cfg)

        hnr_field = CONFIG.get("housenumber_field")
        input_hnr = cleaned.get(hnr_field) if hnr_field else None
        input_hnr_int = _extract_first_int(input_hnr)
        sort_by_hnr_distance = (
            bool(hnr_field)
            and input_hnr_int is not None
            and hnr_field not in strategy["params"]
        )
        query_rows = max(rows, 100) if sort_by_hnr_distance else rows

        if strategy["func"] == "fuzzy":
            # Retain the existing call interface for compatibility.
            preferred_hnr = cleaned.get(f"{hnr_field}_int") if hnr_field else None
            response = strategy_func(
                rows=query_rows, preferred_housenumber=preferred_hnr, **kwargs
            )
        else:
            response = strategy_func(rows=query_rows, **kwargs)

        docs = response.get("response", {}).get("docs", [])
        result_count = len(docs)

        if not docs:
            outcome = "no_match"
            return None

        if sort_by_hnr_distance:
            result_field = CONFIG.get("result_field")

            def house_number_distance(doc):
                result_hnr = doc.get(hnr_field)
                if result_hnr is None and result_field and result_field in doc:
                    payload = doc[result_field]
                    values = (
                        json.loads(payload) if isinstance(payload, str) else payload
                    )
                    if isinstance(values, dict):
                        result_hnr = values.get(hnr_field)

                choices = result_hnr if isinstance(result_hnr, list) else [result_hnr]
                distances = [
                    abs(n - input_hnr_int)
                    for value in choices
                    if (n := _extract_first_int(value)) is not None
                ]
                return min(distances, default=float("inf"))

            docs = sorted(
                docs,
                key=lambda doc: (
                    -float(doc.get("score") or 0.0),
                    house_number_distance(doc),
                ),
            )

        # Limit only after the candidate ranking has been applied.
        docs = docs[:rows]

        # Query syntax escaping must not lower the similarity score of an
        # otherwise identical street or house number.
        quality_args = {
            field: _unescape_solr_value(value) if isinstance(value, str) else value
            for field, value in kwargs.items()
        }
        normalized = [_normalize_doc(doc, quality_args) for doc in docs]
        outcome = "matched"
        return {"count": len(normalized), "results": normalized, "strategy": name}

    finally:
        logger.debug(
            "Geocoding strategy completed strategy=%s duration_ms=%.3f outcome=%s candidate_count=%d",
            name,
            (perf_counter_ns() - started_ns) / 1_000_000,
            outcome,
            result_count,
        )


def query_reverse(data: dict):
    """Return nearest Solr documents for a latitude/longitude pair.

    ``max_results`` is the documented result limit; ``rows`` is accepted as a
    backward-compatible alias. Both default and maximum are in result counts;
    ``max_radius`` is expressed in kilometers.
    """
    if not LOADED_CONFIG:
        load_geocoder_config()

    coordinate_field = CONFIG.get("coordinate_field")
    if not coordinate_field:
        raise ValueError(
            "Missing Configuration: 'coordinate_field' needs to be configured in conf.json"
        )
    if "lat" not in data or "lon" not in data:
        raise ValueError("Missing coordinates: require 'lat' and 'lon'")

    lat = _coerce_float(data["lat"], "lat")
    lon = _coerce_float(data["lon"], "lon")
    max_results = max(
        min(
            _coerce_int(data.get("max_results", data.get("rows", 5)), "max_results"),
            100,
        ),
        1,
    )
    max_radius = _coerce_float(data.get("max_radius", 1.0), "max_radius")

    if max_radius <= 0:
        raise ValueError("max_radius must be > 0 (km)")

    # geofilt restricts candidates to max_radius km; geodist sorts them.
    params = {
        "q": "*:*",
        "rows": max_results,
        "wt": "json",
        "sort": "geodist() asc",
        "sfield": coordinate_field,
        "pt": f"{lat},{lon}",
        "fq": f"{{!geofilt sfield={coordinate_field} pt={lat},{lon} d={max_radius}}}",
        "fl": "*,distance_km:geodist()",
    }

    response = _solr_select(params)
    docs = response.get("response", {}).get("docs", [])
    return [_normalize_doc(doc) for doc in docs]


def _build_housenumber_fuzzy_clause(
    kwargs,
    housenumber_field,
    housenumber_int_field,
):
    if not housenumber_field:
        return None

    parts = []

    hnr = kwargs.get(housenumber_field)
    hnr_int = kwargs.get(housenumber_int_field)

    if not _is_empty(hnr):
        parts.append(
            _dynamic_fuzzy(
                fieldname=housenumber_field,
                token=hnr,
                use_multiword_variants=False,
            )
        )

    if not _is_empty(hnr_int):
        parts.append(
            _dynamic_fuzzy(
                fieldname=housenumber_field,
                token=hnr_int,
                use_multiword_variants=False,
            )
        )

    parts = [part for part in parts if part]

    if not parts:
        return None

    if len(parts) == 1:
        return parts[0]

    return f"({' OR '.join(parts)})"


def _dynamic_fuzzy(fieldname, token, use_multiword_variants=False):
    """
    Returns a Solr query with fuzziness per word.

    Multi-word tokens are split on whitespace, '-', '+', and '.'.

    If use_multiword_variants=True, this returns:
        (
          field:"original token"^10
          OR (field:word1~1 AND field:word2~2)
          OR field:word1word2~2
        )

    Otherwise:
        field:word1~1 AND field:word2~2
    """
    token = str(token).strip()

    if not token:
        return ""

    # Split the literal value, then escape each generated Lucene term.
    raw_token = _unescape_solr_value(token)
    words = _split_fuzzy_words(raw_token)

    if not words:
        return ""

    word_parts = [
        f"{fieldname}:{_escape_solr_value(word)}{_fuzzy_length(word)}" for word in words
    ]

    word_query = " AND ".join(word_parts)

    if not use_multiword_variants:
        return word_query

    allwords = _compact_fuzzy_token(raw_token)

    variants = [
        f'{fieldname}:"{_escape_solr_value(raw_token)}"^10',
        f"({word_query})",
    ]

    if allwords and allwords not in words:
        variants.append(
            f"{fieldname}:{_escape_solr_value(allwords)}{_fuzzy_length(allwords)}"
        )

    return f"({' OR '.join(variants)})"


def _normalize_doc(d, args=None):
    """Build the public result without changing the source Solr document.

    Similarity scores use unescaped input; Solr scores are included even when
    the caller (e.g. reverse geocoding) has no input fields to compare.
    """
    args = args or {}
    result_field = CONFIG.get("result_field")
    if result_field and result_field in d:
        values = json.loads(d[result_field])
        r = dict(values)
    else:
        r = d.copy()

    if args or "score" in d:
        # Avoid modifying an existing nested quality object from the source.
        r["quality"] = dict(r.get("quality") or {}) if not args else {}

    for field, input_value in args.items():
        if not _is_empty(input_value) and field in d:
            stored_value = d[field]
            choices = stored_value if isinstance(stored_value, list) else [stored_value]
            best_quality = max(
                (
                    math.ceil(
                        Levenshtein.ratio(str(input_value).lower(), str(choice).lower())
                        * 100
                    )
                    for choice in choices
                ),
                default=0,
            )
            r["quality"][field] = best_quality

    if "score" in d:
        r.setdefault("quality", {})["solr_score"] = d["score"]
    if "distance_km" in d:
        r["distance_km"] = d["distance_km"]
    return r


def _solr_select(params: dict):
    try:
        response = _session.get(_SELECT, params=params, timeout=_TIMEOUT)
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        # Requests exception messages can contain submitted addresses or coordinates.
        status = exc.response.status_code if exc.response is not None else None
        detail = f"Solr request failed ({type(exc).__name__}, status={status})"
        if isinstance(exc, requests.exceptions.JSONDecodeError):
            raise requests.exceptions.JSONDecodeError(detail, "", 0) from None
        raise type(exc)(detail, response=exc.response, request=exc.request) from None


def _split_fuzzy_words(token):
    return [word for word in re.split(r"[\s\-\+\.]+", token) if word]


def _compact_fuzzy_token(token):
    return re.sub(r"[\s\-\+\.]+", "", token)


def _fuzzy_length(word):
    """
    Solr/Lucene fuzzy edit distance is max 2.
    """
    length = len(word)

    if length <= 1:
        return ""

    if length <= 5:
        return "~1"

    return "~2"


def _is_empty(value):
    return value is None or value == ""


def _coerce_float(value, name):
    try:
        return float(value)
    except Exception:
        raise ValueError(f"Invalid {name}: {value!r}")


def _coerce_int(value, name):
    try:
        return int(value)
    except Exception:
        raise ValueError(f"Invalid {name}: {value!r}")


def _get_strategy_functions():
    return {
        "exact": _query_exact,
        "exact_street": _query_exact_street,
        "fuzzy": _query_fuzzy,
    }


def _escape_solr_value(value):
    """Escape Lucene query syntax in a literal value."""
    return re.sub(r'[+\-!(){}\[\]^"~*?:\\/|&]', r"\\\g<0>", value)


def _clean_str(value):
    if not value:
        return value
    return _escape_solr_value(value.strip())


def _extract_first_int(value):
    """
    Extract the first integer from a house-number-like value.
    """
    if _is_empty(value):
        return None

    match = re.search(r"\d+", str(value))
    if not match:
        return None

    return int(match.group(0))


def _unescape_solr_value(value):
    """Recover the literal value for tokenization or similarity scoring."""
    return re.sub(r"\\([+\-!(){}\[\]^\"~*?:\\/|&])", r"\1", value)


def _normalize_street_input(value):
    """Ignore a trailing abbreviation period without changing other punctuation."""
    return re.sub(r"(?<=\w)\.$", "", value)
