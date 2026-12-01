import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def request_proxy(path, *, method="GET", host="127.0.0.1"):
    request = Request(os.environ["SENTINEL_PROXY_URL"] + path, method=method, headers={"Host": host})
    try:
        response = urlopen(request, timeout=6)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read()


def test_dashboard_static_files_and_api_are_served_by_proxy():
    status, headers, body = request_proxy("/")
    assert status == 200
    assert headers["Server"] == "nginx"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert b"Service health" in body
    assert b"/static/dashboard.css" in body and b"/static/dashboard.js" in body
    assert request_proxy("/static/dashboard.css")[0] == 200
    assert request_proxy("/static/dashboard.js")[0] == 200
    assert request_proxy("/readyz")[0] == 200
    status, headers, body = request_proxy("/api/v1/services")
    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    assert isinstance(json.loads(body)["services"], list)


def test_proxy_preserves_405_and_rejects_external_host():
    status, headers, body = request_proxy("/api/v1/services", method="POST")
    assert status == 405
    assert "GET" in headers["Allow"].split(", ")
    assert json.loads(body)["error"]["code"] == "method_not_allowed"
    status, _, body = request_proxy("/livez", host="outside.example")
    assert status == 400
    assert json.loads(body)["error"]["code"] == "bad_request"
