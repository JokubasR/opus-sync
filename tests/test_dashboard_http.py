"""Loopback-only checks for the LAN dashboard HTTP boundary."""

import json
import socket
import sys
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import Mock

import pytest

from opus import dashboard_http as web


@pytest.fixture
def assets(tmp_path):
    for name in ("index.html", "app.js", "app.css", ".env", ".token-cache", "track_cache.sqlite3"):
        (tmp_path / name).write_text(name)
    return tmp_path


@pytest.fixture
def server(assets):
    with web.DashboardServer(
        web.lan_interface("127.0.0.1/8"), 0, assets, assets / "track_cache.sqlite3", assets / "schedule"
    ) as instance:
        thread = Thread(target=instance.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield instance
        finally:
            instance.shutdown()
            thread.join(2)


def fetch(server, path, method="GET", **headers):
    host, port = server.server_address
    conn = HTTPConnection(host, port, timeout=2)
    try:
        conn.request(method, path, headers=headers)
        result = conn.getresponse()
        return result.status, result.headers, result.read()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "127.0.0.1/0",
        "224.1.1.1/24",
        "192.168.1.0/24",
        "192.168.1.255/24",
        "::1",
        "localhost",
    ],
)
def test_refuse_non_lan_or_unspecific_address(address):
    with pytest.raises(ValueError):
        web.lan_interface(address)


def test_verify_direct_peers(server):
    server.network = web.lan_interface("192.168.1.235/24").network
    assert server.verify_request(None, ("192.168.1.20", 5001))
    for host in ("192.168.2.12", "10.0.0.5", "203.0.113.1"):
        assert not server.verify_request(None, (host, 5001))


def test_read_only_site_handles_idle_socket_and_never_exposes_unlisted_files(server):
    with socket.create_connection(server.server_address, timeout=2):
        for path, body in [("/", b"index.html"), ("/app.css", b"app.css"), ("/app.js", b"app.js")]:
            status, headers, actual = fetch(server, path)
            assert status == 200 and actual == body
            assert headers["Cache-Control"] == "no-store"
            assert headers["X-Content-Type-Options"] == "nosniff"
            assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
            assert "Access-Control-Allow-Origin" not in headers
            assert "Set-Cookie" not in headers
            status, headers, actual = fetch(server, path, "HEAD")
            assert status == 200 and not actual and int(headers["Content-Length"]) == len(body)

    for path in ("/.env", "/.token-cache", "/track_cache.sqlite3", "/../.env", "/%2e%2e/.env", "/?x"):
        assert fetch(server, path)[0] == 404
    for method in ("POST", "DELETE", "OPTIONS", "PUT"):
        status, headers, _ = fetch(server, "/status.json", method)
        assert status == 405 and headers["Allow"] == "GET, HEAD"


def test_reject_cross_origin_and_host_mismatch(server):
    for headers in [
        {"Host": "127.0.0.1"},
        {"Host": "example.org"},
        {"Origin": "http://example.org"},
        {"Origin": "null"},
    ]:
        assert fetch(server, "/", **headers)[0] == 403
    assert fetch(server, "/", Origin=f"http://{server.host}")[0] == 200


def test_status_snapshot_cached_briefly_and_errors_redacted(server, monkeypatch):
    read = Mock(return_value={"health": "healthy", "runs": []})
    monkeypatch.setattr(web, "collect", read)
    status, headers, body = fetch(server, "/status.json")
    assert status == 200 and headers.get_content_type() == "application/json"
    assert json.loads(body) == read.return_value
    assert fetch(server, "/status.json", "HEAD")[2] == b""
    read.assert_called_once_with(server.database, server.schedule)
    server.expires = 0
    read.side_effect = ValueError("/data/.token-cache private")
    status, _, body = fetch(server, "/status.json")
    assert status == 503 and json.loads(body) == {"error": "Status unavailable"}
    assert fetch(server, "/")[0] == 200


def test_startup_rejects_asset_symlinks(assets):
    (assets / "app.js").rename(assets / "unused.js")
    (assets / "app.js").symlink_to(assets / ".env")
    with pytest.raises(ValueError, match="asset"):
        web.DashboardServer(web.lan_interface("127.0.0.1"), 0, assets, assets / "db", assets / "timer")


def test_cli_port_validation(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["dashboard", "--listen", "192.168.1.235/24", "--port", "65536"])
    with pytest.raises(SystemExit) as exc:
        web.main()
    assert exc.value.code == 2
