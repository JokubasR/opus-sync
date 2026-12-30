"""Loopback review requests through the real TLS, SQLite and scheduled sync paths."""

import json
import sqlite3
import ssl
import subprocess
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPSConnection
from threading import Thread
from unittest.mock import Mock

import pytest
import requests

import opus_sync
from opus import dashboard_http as web
from opus import reviews
from opus.demo import DEMO_NOW, DEMO_RECORDS, DemoSpotify
from opus.store import history

TOKEN = b"test-only-review-token-for-loopback"
SONG = {
    "artist": "Mirror Quay",
    "title": "Glass Viadct",
    "proposed_artist": "Mirror Quay",
    "proposed_title": "Glass Viaduct",
    "method": "openai",
    "track_artist": "Mirror Quay",
    "track_title": "Glass Viaduct",
    "track_id": "Opus000000000000000000",
}
KEY = "mirror quay - glass viadct"
URI = "spotify:track:" + SONG["track_id"]


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    directory = tmp_path_factory.mktemp("tls")
    cert, key = directory / "cert.pem", directory / "key.pem"
    config = directory / "test.cnf"
    config.write_text(
        "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n"
        "[dn]\nCN=127.0.0.1\n[ext]\nsubjectAltName=IP:127.0.0.1\n"
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-config",
            str(config),
            "-out",
            str(cert),
            "-keyout",
            str(key),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(cafile=cert)
    return server, client


@pytest.fixture
def station(tmp_path, monkeypatch):
    cache, db, review = tmp_path, tmp_path / "track_cache.sqlite3", tmp_path / "reviews.sqlite3"
    reviews.initialize(review)
    reviews.add_candidate(review, SONG)
    records = [
        {**row, "song": "MIRROR QUAY - Glass Viadct"} if row["song"].startswith("Polar Loom") else row
        for row in DEMO_RECORDS
    ]
    client = DemoSpotify()
    monkeypatch.setenv("CACHE_DIR", str(cache))
    monkeypatch.setenv("PLAYLIST_ID", "main")
    monkeypatch.setenv("PLAYLIST_DNB_ID", "dnb")
    monkeypatch.setenv("OPUS_REVIEW_DB", str(review))
    for key in ("CACHE_DB", "SENTRY_DSN", "CLEAR_DNB_CACHE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(opus_sync, "load_dotenv", lambda: None)
    monkeypatch.setattr(opus_sync, "datetime", Mock(now=Mock(return_value=DEMO_NOW)))
    monkeypatch.setattr(opus_sync, "get_spotify", lambda path: client)
    monkeypatch.setattr(opus_sync, "fetch_opus", lambda: records)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("External request"))

    def sync(*, preview=False):
        return opus_sync.live(db, cache, dry_run=preview, allow_large=False, retry_misses=False)

    first = sync()
    assert first.status == "applied" and first.summary()["matched"] == 4
    assert URI not in first.plans["main"].additions
    return sync


@contextmanager
def serve(directory, **options):
    for name in ("index.html", "app.js", "app.css"):
        (directory / name).write_text(name)
    with web.DashboardServer(
        web.lan_interface("127.0.0.1/8"),
        0,
        directory,
        directory / "track_cache.sqlite3",
        directory / "schedule.json",
        review_db=directory / "reviews.sqlite3",
        **options,
    ) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)


@pytest.fixture
def admin(station, tmp_path, tls):
    server_context, client_context = tls
    with serve(tmp_path, tls=server_context, token=TOKEN) as server:
        yield server, client_context


def request(endpoint, path="/decision", payload=None, **headers):
    server, context = endpoint
    address = server.server_address
    if context:
        client = HTTPSConnection(*address, context=context, timeout=3)
    else:
        client = HTTPConnection(*address, timeout=3)
    try:
        if payload is None:
            client.request("GET", path)
        else:
            defaults = {
                "Authorization": "Bearer " + TOKEN.decode(),
                "Origin": server.origin,
                "Content-Type": "application/json",
            }
            fields = {k: v for k, v in (defaults | headers).items() if v is not None}
            client.request("POST", path, json.dumps(payload), fields)
        result = client.getresponse()
        body = result.read()
        assert TOKEN not in body and result.getheader("Cache-Control") == "no-store"
        return result.status, body
    finally:
        client.close()


def status(endpoint):
    code, body = request(endpoint, "/status.json")
    assert code == 200
    return json.loads(body)["review"]


def vote(item, action="approved"):
    return {"id": item["id"], "version": item["version"], "decision": action}


def test_admin_requires_tls_and_strong_token_together(tmp_path, tls):
    for options in ({"token": TOKEN}, {"tls": tls[0]}, {"tls": tls[0], "token": b"short"}):
        with pytest.raises(ValueError, match="HTTPS"), serve(tmp_path, **options):
            pytest.fail("Unsafe admin configuration accepted")


def test_http_is_read_only_even_with_valid_token(admin, tmp_path):
    server, _ = admin
    with serve(tmp_path, admin_port=server.server_port) as public:
        endpoint = public, None
        view = status(endpoint)
        assert not view["admin"] and view["admin_url"] == server.origin + "/#unmatched"
        [item] = view["candidates"]
        assert request(endpoint, payload=vote(item))[0] == 405
        assert request(endpoint, "/unlock", {})[0] == 405
    assert reviews.approved(server.review_db) == {}


def test_https_requires_origin_token_and_strict_decision_shape(admin):
    server, _ = admin
    assert request(admin, "/unlock", {})[0] == 200
    view = status(admin)
    assert view["admin"]
    [item] = view["candidates"]
    for path, data in [("/unlock", {}), ("/decision", vote(item))]:
        for origin in (None, "null", "https://example.org", "http://" + server.host):
            assert request(admin, path, data, Origin=origin)[0] == 403
        assert request(admin, path, data, Host="example.org")[0] == 403
        for token in (None, "Bearer wrong", TOKEN.decode()):
            assert request(admin, path, data, Authorization=token)[0] == 401
        assert request(admin, path, data, **{"Content-Type": "text/plain"})[0] == 400
    for payload in [
        {**vote(item), "uri": "spotify:track:" + "a" * 22},
        {**vote(item), "track_id": "b" * 22},
        {**vote(item), "version": True},
        {"id": item["id"]},
        vote(item, "invalid"),
        ["x" * 513],
    ]:
        assert request(admin, payload=payload)[0] == 400
    assert reviews.approved(server.review_db) == {}


def test_manual_review_to_sync_and_undo(admin, station):
    server, _ = admin
    [original] = status(admin)["candidates"]
    assert request(admin, payload=vote(original, "rejected"))[0] == 200
    [rejected] = status(admin)["candidates"]
    assert rejected["decision"] == "rejected" and rejected["version"] == 2
    assert request(admin, payload=vote(original))[0] == 409
    assert station().summary()["matched"] == 4
    assert request(admin, payload=vote(rejected, "pending"))[0] == 200
    [pending] = status(admin)["candidates"]
    assert request(admin, payload=vote(original))[0] == 409
    assert request(admin, payload=vote(pending))[0] == 200
    assert request(admin, payload=vote(pending))[0] == 409
    assert reviews.approved(server.review_db) == {KEY: URI}
    assert station(preview=True).plans["main"].additions == (URI,)
    applied = station()
    assert applied.plans["main"].additions == (URI,)
    assert applied.summary()["matched"] == 5
    assert station().status == "unchanged"
    # A decision must still be undoable once it has removed the credit from the miss list.
    server.expires = 0
    [approved] = status(admin)["candidates"]
    assert approved["decision"] == "approved"
    assert request(admin, payload=vote(approved, "pending"))[0] == 200
    assert reviews.approved(server.review_db) == {}
    assert station().summary()["matched"] == 4


@pytest.mark.parametrize("override", [None, "spotify:track:Opus000000000000000001"])
def test_approval_rechecks_latest_live_snapshot_even_when_dashboard_cache_is_warm(
    admin, station, tmp_path, override
):
    server, _ = admin
    [item] = status(admin)["candidates"]
    (tmp_path / "overrides.json").write_text(json.dumps({KEY: override}))
    assert station().summary()["sources"]["manual" if override else "ignored"] == 1
    assert request(admin, payload=vote(item))[0] == 409
    assert reviews.approved(server.review_db) == {}
    server.expires = 0
    assert not status(admin)["candidates"]


def test_manual_file_wins_over_reviewed_mapping(station, tmp_path):
    db = tmp_path / "reviews.sqlite3"
    [item] = reviews.dashboard(db)["candidates"]
    assert reviews.decision(db, item["id"], 1, "approved")
    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({KEY: None}))
    blocked = station()
    assert blocked.summary()["sources"]["ignored"] == 1 and not blocked.plans["main"].additions
    overrides.write_text(json.dumps({KEY: "spotify:track:Opus000000000000000001"}))
    corrected = station()
    assert corrected.summary()["matched"] == 5 and not corrected.plans["main"].additions
    assert reviews.approved(db) == {KEY: URI}


def test_missing_review_db_blocks_live_sync_but_not_demo_or_history(station, monkeypatch, tmp_path):
    missing = tmp_path / "missing.sqlite3"
    monkeypatch.setenv("OPUS_REVIEW_DB", str(missing))
    monkeypatch.setattr(opus_sync, "get_spotify", lambda path: pytest.fail("Unexpected Spotify access"))
    with pytest.raises(sqlite3.OperationalError):
        station()
    [failed] = history(tmp_path / "track_cache.sqlite3", limit=1)
    assert failed["status"] == "failed" and failed["calls"] == {}
    assert opus_sync.main(["--demo"]) == 0
    assert opus_sync.main(["--history"]) == 0
    assert not missing.exists()
