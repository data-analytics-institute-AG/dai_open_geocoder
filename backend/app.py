import time
from flask import Flask, request, g

from routes.geocode_routes import geocode_bp
from routes.health_routes import health_bp
from flask_swagger_ui import get_swaggerui_blueprint


def create_app():
    app = Flask(__name__)
    app.json.sort_keys = False

    @app.before_request
    def start_request_timer():
        g.request_start_time = time.perf_counter()

        app.logger.info(
            "REQUEST START method=%s path=%s remote=%s",
            request.method,
            request.path,
            request.remote_addr,
        )

    @app.after_request
    def log_request_time(response):
        if hasattr(g, "request_start_time"):
            duration = time.perf_counter() - g.request_start_time

            app.logger.warning(
                "REQUEST END method=%s path=%s status=%s duration=%.3fs",
                request.method,
                request.path,
                response.status_code,
                duration,
            )

        return response

    # Swagger
    SWAGGER_URL = "/swagger"
    API_URL = "/static/swagger.json"

    swaggerui_blueprint = get_swaggerui_blueprint(
        SWAGGER_URL,
        API_URL,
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
