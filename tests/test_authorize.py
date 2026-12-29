import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import authorize


@pytest.mark.parametrize("redirect", [
    "http://0.0.0.0:8000/callback",
    "http://127.0.0.1/callback",
    "http://127.0.0.1:8000/callback?query=1",
])
def test_reject_unsafe_redirect(monkeypatch, redirect):
    monkeypatch.setenv("SPOTIPY_REDIRECT_URI", redirect)
    with pytest.raises(ValueError, match="127.0.0.1"):
        authorize.authorize()


def test_loopback_authorization(monkeypatch, tmp_path, capsys, caplog):
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SPOTIPY_CLIENT_ID", "test-client")
    monkeypatch.setenv("SPOTIPY_CLIENT_SECRET", "test-secret")
    cache = tmp_path / ".token-cache"
    response = Mock()
    response.json.return_value = {
        "access_token": "private-access", "refresh_token": "private-refresh", "expires_in": 3600,
    }
    post = Mock(side_effect=[RuntimeError("private-error"), response])
    monkeypatch.setattr(requests.Session, "post", post)

    # Reserve an ephemeral port before starting the browser and server threads.
    with authorize.ThreadingHTTPServer(("127.0.0.1", 0), None) as server:
        host, port = server.server_address
        redirect = f"http://{host}:{port}/callback"
        monkeypatch.setenv("SPOTIPY_REDIRECT_URI", redirect)

        def listen(address, handler):
            assert address == server.server_address
            server.RequestHandlerClass = handler
            return server

        monkeypatch.setattr(authorize, "ThreadingHTTPServer", listen)
        clock = Mock()
        clock.monotonic.return_value = 0
        monkeypatch.setattr(authorize, "time", clock)
        bodies = []

        def get(path, status, **headers):
            client = HTTPConnection(host, port, timeout=3)
            try:
                client.request("GET", path, headers=headers)
                result = client.getresponse()
                bodies.append(result.read().decode())
                assert result.status == status
                assert result.getheader("Cache-Control") == "no-store"
                assert result.getheader("Referrer-Policy") == "no-referrer"
                return result.getheader("Location")
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(authorize.authorize)
            try:
                # Browsers can open an idle socket before the actual callback.
                with socket.create_connection(server.server_address, timeout=3):
                    start = urlsplit(get("/start", 302))
                    assert start.hostname == "accounts.spotify.com"
                    params = parse_qs(start.query)
                    assert params["scope"] == ["playlist-modify-public"]
                    assert params["redirect_uri"] == [redirect]
                    state = params["state"][0]
                    callback = f"/callback?state={state}"
                    get("/callback?state=wrong&code=private-code", 400)
                    get(callback + "&code=private-code", 400, Host="wrong.example")
                    get(callback + "&error=access_denied", 400)
                    post.assert_not_called()
                    get(callback + "&code=failed-code", 502)
                    assert not cache.exists()
                    get(callback + "&code=private-code", 200)
                job.result(timeout=3)
            finally:
                clock.monotonic.return_value = 1000  # Bound cleanup even on assertion failure.

    assert post.call_count == 2
    assert post.call_args.kwargs["data"]["code"] == "private-code"
    saved = json.loads(cache.read_text())
    assert saved["refresh_token"] == "private-refresh"
    assert saved["access_token"] == "private-access"
    assert saved["scope"] == "playlist-modify-public"
    output = capsys.readouterr()
    visible = output.out + output.err + caplog.text + "".join(bodies)
    for secret in (state, "test-secret", "private-code", "failed-code", "private-access",
                   "private-refresh", "private-error"):
        assert secret not in visible
