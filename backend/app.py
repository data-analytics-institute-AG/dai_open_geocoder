import logging
import os
import time

from flask import Flask, g, request
from flask_swagger_ui import get_swaggerui_blueprint

from routes.geocode_routes import geocode_bp
from routes.health_routes import health_bp

logger = logging.getLogger(__name__)

SWAGGER_URL = "/swagger"
SWAGGER_SPEC_URL = "/static/swagger.json"


def configure_logging():
    """Configure application logging from the environment."""
    configured_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = logging.getLevelName(configured_level)
    logging.basicConfig(
        level=level if isinstance(level, int) else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if not isinstance(level, int):
        logger.warning("Invalid LOG_LEVEL, using INFO")

    # Flask emits the access log. urllib3 debug messages include Solr queries.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def create_app():
    """Create the Flask app and register its routes and request logging."""
    configure_logging()
    app = Flask(__name__)
    app.json.sort_keys = False

    @app.before_request
    def start_request_timer():
        g.request_start_time = time.perf_counter()

    @app.after_request
    def log_request_time(response):
        start = g.get("request_start_time")
        if start is not None:
            duration_ms = (time.perf_counter() - start) * 1000
            level = logging.ERROR if response.status_code >= 500 else logging.INFO
            logger.log(
                level,
                "Request completed method=%s route=%s status=%d duration_ms=%.3f",
                request.method,
                request.url_rule.rule if request.url_rule else "<unmatched>",
                response.status_code,
                duration_ms,
            )

        return response

    swaggerui_blueprint = get_swaggerui_blueprint(
        SWAGGER_URL,
        SWAGGER_SPEC_URL,
        config={"app_name": "Geocoding API"},
    )

    app.register_blueprint(
        swaggerui_blueprint,
        url_prefix=SWAGGER_URL,
    )

    app.register_blueprint(health_bp)
    app.register_blueprint(geocode_bp)

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
