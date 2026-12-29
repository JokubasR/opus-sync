import json
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import opus_sync


@pytest.fixture
def auth(monkeypatch, tmp_path):
    cache = tmp_path / ".token-cache"
    monkeypatch.setattr(opus_sync, "CACHE_PATH", str(cache))
    monkeypatch.setenv("SPOTIPY_CLIENT_ID", "test-client")
    monkeypatch.setenv("SPOTIPY_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8000/callback")
    monkeypatch.delenv("SPOTIPY_REFRESH_TOKEN", raising=False)
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("interactive login")))
    post = Mock()
    monkeypatch.setattr(requests.Session, "post", post)
    return cache, post


def test_bootstrap_then_use_rotated_token(auth, monkeypatch):
    cache, post = auth
    monkeypatch.setenv("SPOTIPY_REFRESH_TOKEN", "old-refresh")
    post.return_value.json.return_value = {
        "access_token": "first-access", "refresh_token": "rotated", "expires_in": 3600,
    }
    opus_sync.get_spotify()
    assert post.call_args.kwargs["data"]["refresh_token"] == "old-refresh"
    assert json.loads(cache.read_text())["refresh_token"] == "rotated"

    client = opus_sync.get_spotify()
    assert post.call_count == 1
    # Expire the access token during a run. Spotipy must also retain the
    # current refresh token if the next response omits a replacement.
    monkeypatch.setattr(time, "time", Mock(return_value=time.time() + 3601))
    post.return_value.json.return_value = {"access_token": "new-access", "expires_in": 3600}
    assert client.auth_manager.get_access_token(as_dict=False) == "new-access"
    assert post.call_count == 2
    assert post.call_args.kwargs["data"]["refresh_token"] == "rotated"
    assert json.loads(cache.read_text())["refresh_token"] == "rotated"


@pytest.mark.parametrize("scope", [None, "playlist-read-private"])
def test_missing_cache_or_required_scope_never_prompts(auth, scope):
    cache, post = auth
    if scope:
        cache.write_text(json.dumps({"scope": scope, "refresh_token": "wrong-scope"}))
    with pytest.raises(RuntimeError, match="Reauthorize Spotify"):
        opus_sync.get_spotify()
    post.assert_not_called()


def test_revoked_token_does_not_retry_or_print_secrets(auth, monkeypatch, capsys, caplog):
    cache, post = auth
    cache.write_text(json.dumps({
        "scope": opus_sync.SCOPE, "expires_at": 0, "refresh_token": "revoked-token",
    }))
    monkeypatch.setenv("SPOTIPY_REFRESH_TOKEN", "old-refresh")
    response = post.return_value
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    response.json.return_value = {"error": "invalid_grant", "error_description": "revoked-token"}
    with pytest.raises(RuntimeError, match="invalid_grant.*Reauthorize Spotify") as exc:
        opus_sync.get_spotify()
    post.assert_called_once()
    assert post.call_args.kwargs["data"]["refresh_token"] == "revoked-token"
    output = capsys.readouterr()
    assert "revoked-token" not in str(exc.value) + output.out + output.err + caplog.text
