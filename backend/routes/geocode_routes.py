import logging
import time

from flask import Blueprint, jsonify, request

from services.solr_service import query_address, query_reverse

logger = logging.getLogger(__name__)
geocode_bp = Blueprint("geocode", __name__)

# -------------------------------
# Forward Geocoding (POST + GET)
# -------------------------------
@geocode_bp.route("/geocode", methods=["POST", "GET"])
def geocode():
    """
    Forward geocoding:
    - POST: JSON body with address fields.
    - GET: Query parameters.
    """

    if request.method == "GET":
        # request.args is an ImmutableMultiDict
        raw_params = request.args.to_dict(flat=True)
    else:
        if request.is_json:
            raw_params = request.get_json() or {}
        else:
            raw_params = request.form.to_dict(flat=True)

    # Preserve the originally submitted values if desired
    original_params = raw_params.copy()

    # Lowercase every string value
    normalized_params = _normalize_input(raw_params)

    rows_value = normalized_params.get("rows")

    try:
        rows = min(max(int(rows_value), 1), 10) if rows_value is not None else 10
    except (TypeError, ValueError):
        rows = 10

    try:
        start = time.perf_counter()

        address_result = query_address(normalized_params, rows=rows)

        logger.debug("Forward geocoding completed duration_ms=%.3f", (time.perf_counter() - start) * 1000)

        final_response = {
            "input": original_params,
            "normalized_input": normalized_params,
        }
        final_response.update(address_result)

    except ValueError as e:
        return jsonify({
            "input": original_params,
            "normalized_input": normalized_params,
            "error": str(e),
        }), 400

    return jsonify(final_response), 200

# -------------------------------
# Reverse Geocoding (POST + GET)
# -------------------------------
@geocode_bp.route("/reverse", methods=["POST", "GET"])
def reverse_geocode():
    """
    Reverse geocoding:
    - POST: JSON body with {"lat": ..., "lon": ..., "rows": ..., "maxDistance": ...}
    - GET:  Query parameters (?lat=&lon=&rows=&maxDistance=)
    """
    if request.method == "POST":
        data = request.get_json()
        lat = data.get("lat")
        lon = data.get("lon")
        maxDistance = data.get("maxDistance")
        rows = data.get("rows")
    else:
        lat = request.args.get("lat")
        lon = request.args.get("lon")
        maxDistance = request.args.get("maxDistance")
        rows = request.args.get("rows")

    if not lat or not lon:
        return jsonify({"error": "Missing coordinates (lat, lon)."}), 400

    try:
        rows = min(int(rows),10) if rows is not None else 10
    except Exception:
        rows = 10

    if not maxDistance:
        maxDistance = 1

    try:
        result = query_reverse({"lat": lat, "lon": lon, "rows": rows, "maxDistance": maxDistance})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if result is None:
        return jsonify({"error": "No match found"}), 404

    return jsonify(result), 200


# Helperfunctions
def _normalize_input(value):
    """Recursively lowercase all string values."""
    chars = ['(',')']
    translation_table = str.maketrans({char: " " for char in chars})

    if isinstance(value, str):
        value = value.translate(translation_table).strip()
        return value.strip().lower()

    if isinstance(value, dict):
        return {
            key: _normalize_input(item)
            for key, item in value.items()
        }

    if isinstance(value, list):
        return [_normalize_input(item) for item in value]

    return value
