import psycopg
from flask import Flask, Response, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from sentinel.config import is_service_id
from sentinel.db import (
    WEB_ROLE,
    DatabaseConfigError,
    connect_database,
    read_password,
    require_schema_version,
)
from sentinel.reports import WINDOWS, active_service_statuses, service_report

app = Flask(__name__)
app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]

HTTP_ERRORS = {
    400: ("bad_request", "The request is invalid."),
    404: ("not_found", "The requested resource was not found."),
    405: ("method_not_allowed", "This method is not supported for this resource."),
    500: ("internal_error", "The request could not be completed."),
}


def database_connection() -> psycopg.Connection:
    password = read_password("DB_WEB_PASSWORD_FILE", "db_web_password")
    return connect_database(WEB_ROLE, password)


def error_body(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(500)
def http_error(error: HTTPException) -> Response:
    response = error.get_response()
    response.set_data(app.json.dumps(error_body(*HTTP_ERRORS[response.status_code])))
    response.mimetype = "application/json"
    return response


@app.errorhandler(DatabaseConfigError)
@app.errorhandler(psycopg.Error)
def database_error(error: DatabaseConfigError | psycopg.Error) -> tuple[Response, int]:
    error_type = type(error).__name__
    if isinstance(error, psycopg.Error):
        error_type = error.sqlstate or error_type
    app.logger.warning("Database request failed for %s (%s)", request.endpoint, error_type)
    return jsonify(error_body("storage_unavailable", "Monitoring data is temporarily unavailable.")), 503


@app.after_request
def response_headers(response: Response) -> Response:
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.endpoint != "static":
        response.cache_control.no_store = True
    return response


@app.get("/")
def dashboard() -> str:
    return render_template("dashboard.html")


@app.get("/livez")
def live() -> Response:
    return jsonify(status="alive")


@app.get("/readyz")
def ready() -> Response:
    with database_connection() as connection:
        require_schema_version(connection)
    return jsonify(status="ready")


@app.get("/api/v1/services")
def services() -> Response:
    with database_connection() as connection:
        return jsonify(active_service_statuses(connection))


@app.get("/api/v1/services/<service_id>")
def service(service_id: str) -> Response | tuple[Response, int]:
    if not is_service_id(service_id):
        return jsonify(error_body("invalid_service_id", "Use a lowercase service slug of at most 63 characters.")), 400
    windows = request.args.getlist("window") or ["1h"]
    if len(windows) != 1 or windows[0] not in WINDOWS:
        return jsonify(error_body("invalid_window", "Choose one reporting window, 1h or 24h.")), 400
    with database_connection() as connection:
        report = service_report(connection, service_id, windows[0])
    if report is None:
        return jsonify(error_body("not_found", "The requested service was not found.")), 404
    return jsonify(report)
