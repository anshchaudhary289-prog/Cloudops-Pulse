import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app.main import app, check_history, services

client = TestClient(app)


class _StatusHandler(BaseHTTPRequestHandler):
    """Serves a fixed status code; the code is set per test via the class attr."""

    status_code = 200

    def do_GET(self):
        self.send_response(self.status_code)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@contextmanager
def local_server(status_code: int):
    """Run a tiny HTTP server on an ephemeral localhost port."""
    _StatusHandler.status_code = status_code
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StatusHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _metric_value(text: str, name: str) -> float:
    for line in text.splitlines():
        if line.startswith(name + " ") or line.startswith(name + "{"):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"metric {name} not found in /metrics output")


@pytest.fixture(autouse=True)
def clean_state():
    services.clear()
    check_history.clear()
    yield
    services.clear()
    check_history.clear()


def test_root_returns_service_info():
    resp = client.get("/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["service"] == "CloudOps Pulse"
    assert "version" in data


def test_health_endpoint():
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert data["uptime_seconds"] >= 0
    assert data["version"]


def test_metrics_prometheus_format():
    client.get("/health")
    resp = client.get("/metrics")
    assert resp.status_code == 200
    text = resp.text
    assert "cloudops_requests_total" in text
    assert "cloudops_services_registered" in text
    assert "# TYPE" in text


def test_create_and_list_services():
    resp = client.post("/api/services", json={"name": "example", "url": "https://example.com"})
    assert resp.status_code == 201
    assert resp.json()["name"] == "example"

    listing = client.get("/api/services")
    assert listing.status_code == 200
    assert listing.json()["count"] == 1
    assert listing.json()["services"][0]["url"] == "https://example.com"


def test_create_duplicate_service_conflict():
    client.post("/api/services", json={"name": "dup", "url": "https://example.com"})
    resp = client.post("/api/services", json={"name": "dup", "url": "https://example.com"})
    assert resp.status_code == 409


def test_create_service_validation():
    resp = client.post("/api/services", json={"name": "bad"})
    assert resp.status_code == 422
    resp2 = client.post("/api/services", json={"name": "bad2", "url": "ftp://example.com"})
    assert resp2.status_code == 422


def test_get_and_delete_service():
    client.post("/api/services", json={"name": "temp", "url": "https://example.com"})
    got = client.get("/api/services/temp")
    assert got.status_code == 200
    deleted = client.delete("/api/services/temp")
    assert deleted.status_code == 204
    missing = client.get("/api/services/temp")
    assert missing.status_code == 404


def test_get_unknown_service_404():
    assert client.get("/api/services/nope").status_code == 404
    assert client.get("/api/services/nope/check").status_code == 404
    assert client.delete("/api/services/nope").status_code == 404


def test_check_unreachable_service_is_graceful():
    # Port 9 (discard) on localhost is effectively unreachable for HTTP.
    client.post("/api/services", json={"name": "downsvc", "url": "http://127.0.0.1:9"})
    resp = client.get("/api/services/downsvc/check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "down"
    assert data["healthy"] is False
    assert data["latency_ms"] is not None


def test_check_up_service_updates_last_status_and_uptime():
    with local_server(200) as url:
        client.post("/api/services", json={"name": "upsvc", "url": url})
        resp = client.get("/api/services/upsvc/check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "up"
    assert data["status_code"] == 200
    assert data["healthy"] is True
    assert data["latency_class"] in ("fast", "slow", "critical")
    assert data["uptime_percent"] == 100.0

    got = client.get("/api/services/upsvc")
    assert got.json()["last_status"] == "up"
    assert got.json()["uptime_percent"] == 100.0


def test_check_http_error_response_is_down():
    # An HTTP 500 is still a response (urllib HTTPError branch), not a crash.
    with local_server(500) as url:
        client.post("/api/services", json={"name": "errsvc", "url": url})
        resp = client.get("/api/services/errsvc/check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "down"
    assert data["status_code"] == 500
    assert data["healthy"] is False
    assert data["error"] is None

    got = client.get("/api/services/errsvc")
    assert got.json()["last_status"] == "down"
    assert got.json()["uptime_percent"] == 0.0


def test_health_reports_registered_service_count():
    assert client.get("/health").json()["services_registered"] == 0
    client.post("/api/services", json={"name": "counted", "url": "https://example.com"})
    assert client.get("/health").json()["services_registered"] == 1
    client.delete("/api/services/counted")
    assert client.get("/health").json()["services_registered"] == 0


def test_create_service_rejects_empty_and_overlong_name():
    resp_empty = client.post("/api/services", json={"name": "", "url": "https://example.com"})
    assert resp_empty.status_code == 422
    resp_long = client.post(
        "/api/services", json={"name": "x" * 65, "url": "https://example.com"}
    )
    assert resp_long.status_code == 422
    # 64 chars is the documented max and must still be accepted.
    resp_max = client.post(
        "/api/services", json={"name": "x" * 64, "url": "https://example.com"}
    )
    assert resp_max.status_code == 201


def test_metrics_reflect_registered_services_and_checks():
    with local_server(200) as url:
        client.post("/api/services", json={"name": "metricsvc", "url": url})
        text = client.get("/metrics").text
        assert _metric_value(text, "cloudops_services_registered") == 1
        assert 'cloudops_app_info{version="1.0.0"} 1' in text

        before = _metric_value(text, "cloudops_service_checks_total")
        client.get("/api/services/metricsvc/check")
        after = _metric_value(client.get("/metrics").text, "cloudops_service_checks_total")
    assert after == before + 1


def test_check_mixed_uptime_across_services():
    # One up service and one down service: the listing must keep each
    # service's own last_status / uptime_percent, not a shared value.
    with local_server(200) as up_url:
        client.post("/api/services", json={"name": "up-one", "url": up_url})
        client.get("/api/services/up-one/check")
    with local_server(500) as down_url:
        client.post("/api/services", json={"name": "down-one", "url": down_url})
        client.get("/api/services/down-one/check")

    listing = client.get("/api/services").json()
    assert listing["count"] == 2
    by_name = {s["name"]: s for s in listing["services"]}
    assert by_name["up-one"]["last_status"] == "up"
    assert by_name["up-one"]["uptime_percent"] == 100.0
    assert by_name["down-one"]["last_status"] == "down"
    assert by_name["down-one"]["uptime_percent"] == 0.0


def test_metrics_up_down_counters():
    before = client.get("/metrics").text
    up0 = _metric_value(before, "cloudops_service_checks_up")
    down0 = _metric_value(before, "cloudops_service_checks_down")

    with local_server(200) as up_url:
        client.post("/api/services", json={"name": "upcounter", "url": up_url})
        client.get("/api/services/upcounter/check")
    with local_server(500) as down_url:
        client.post("/api/services", json={"name": "downcounter", "url": down_url})
        client.get("/api/services/downcounter/check")

    after = client.get("/metrics").text
    assert _metric_value(after, "cloudops_service_checks_up") == up0 + 1
    assert _metric_value(after, "cloudops_service_checks_down") == down0 + 1


def test_delete_service_resets_history():
    # A deleted service's check history must not leak into a fresh
    # service registered later under the same name.
    with local_server(500) as url:
        client.post("/api/services", json={"name": "resetme", "url": url})
        client.get("/api/services/resetme/check")
    assert client.get("/api/services/resetme").json()["uptime_percent"] == 0.0

    assert client.delete("/api/services/resetme").status_code == 204
    client.post("/api/services", json={"name": "resetme", "url": "https://example.com"})
    got = client.get("/api/services/resetme").json()
    assert got["last_status"] is None
    assert got["uptime_percent"] == 100.0


def test_create_service_rejects_blank_name_and_trims_padding():
    # A whitespace-only name passes min_length but is unusable as a path key.
    resp = client.post("/api/services", json={"name": "   ", "url": "https://example.com"})
    assert resp.status_code == 422
    # Padded names are stored trimmed so the service is reachable by name.
    created = client.post(
        "/api/services", json={"name": "  padded  ", "url": "https://example.com"}
    )
    assert created.status_code == 201
    assert created.json()["name"] == "padded"
    assert client.get("/api/services/padded").status_code == 200


def test_create_service_rejects_hostless_url():
    # "http://" has the right prefix but no host to ever check.
    for bad_url in ("http://", "https:///path-only"):
        resp = client.post("/api/services", json={"name": "hostless", "url": bad_url})
        assert resp.status_code == 422, bad_url
    assert client.get("/api/services").json()["count"] == 0


def test_check_history_is_capped_at_100():
    with local_server(200) as url:
        client.post("/api/services", json={"name": "capped", "url": url})
        # Seed a full history of failures, then one real (up) check:
        # the cap must drop the oldest entry instead of growing past 100.
        check_history["capped"] = [False] * 100
        resp = client.get("/api/services/capped/check")
    assert resp.status_code == 200
    assert len(check_history["capped"]) == 100
    assert check_history["capped"][-1] is True
    assert resp.json()["uptime_percent"] == 1.0


def test_create_service_rejects_slash_in_name():
    # "a/b" would register fine but GET /api/services/a/b can never match
    # the single-segment {name} route, leaving the service unreachable.
    resp = client.post("/api/services", json={"name": "a/b", "url": "https://example.com"})
    assert resp.status_code == 422
    assert client.get("/api/services").json()["count"] == 0


def test_create_service_trims_url_and_rejects_spaces_inside():
    created = client.post(
        "/api/services", json={"name": "trimurl", "url": "  https://example.com  "}
    )
    assert created.status_code == 201
    assert created.json()["url"] == "https://example.com"
    resp = client.post(
        "/api/services", json={"name": "spaceurl", "url": "https://exam ple.com"}
    )
    assert resp.status_code == 422
