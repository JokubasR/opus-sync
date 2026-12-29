"""Exercise command line modes with a local cache and a network-free catalog."""

import json
import re
import sys
from unittest.mock import Mock

import pytest
import requests

import opus_sync
from opus.demo import DEMO_NOW, DEMO_RECORDS, DemoSpotify
from opus.report import render


@pytest.fixture(autouse=True)
def isolate_cli(monkeypatch, tmp_path):
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "cache"))
    for key in ("CACHE_DB", "SENTRY_DSN", "CLEAR_DNB_CACHE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(opus_sync, "load_dotenv", lambda: None)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("Network access"))


@pytest.fixture
def station(monkeypatch):
    client = DemoSpotify()
    monkeypatch.setenv("PLAYLIST_ID", "main")
    monkeypatch.setenv("PLAYLIST_DNB_ID", "dnb")
    monkeypatch.setattr(opus_sync, "datetime", Mock(now=Mock(return_value=DEMO_NOW)))
    monkeypatch.setattr(opus_sync, "get_spotify", lambda path: client)
    monkeypatch.setattr(opus_sync, "fetch_opus", lambda: DEMO_RECORDS)
    return client


def report_payload(html):
    match = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    assert match
    return json.loads(match[1])


def test_offline_demo_report_matches_json_and_leaves_no_cache(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(opus_sync, "get_spotify", lambda path: pytest.fail("Live credentials"))
    report = tmp_path / "demo.html"
    assert opus_sync.main(["--demo", "--json", "--report", str(report)]) == 0
    runs = json.loads(capsys.readouterr().out)
    assert [r["status"] for r in runs] == ["preview", "applied", "unchanged"]
    payload = report_payload(report.read_text(encoding="utf-8"))
    assert payload["demo"] and payload["runs"] == runs
    assert not (tmp_path / "cache").exists()


def test_report_embeds_untrusted_titles_as_data():
    title = "</script><script>alert('Mėta & Friends')</script>"
    html = render([{"tracks": [{"title": title}]}], demo=False)
    assert title not in html
    assert report_payload(html)["runs"][0]["tracks"][0]["title"] == title


def test_preview_reuses_cache_and_history_needs_no_client(station, monkeypatch, capsys):
    before = [station.playlist(name) for name in ("main", "dnb")]
    for options in ([], ["--retry-misses"], []):
        assert opus_sync.main(["--dry-run", *options]) == 0
        assert "PREVIEW" in capsys.readouterr().out
    assert [station.playlist(name) for name in ("main", "dnb")] == before
    monkeypatch.setattr(opus_sync, "get_spotify", lambda path: pytest.fail("Live credentials"))
    assert opus_sync.main(["--history", "--json"]) == 0
    repeat, rechecked, first = json.loads(capsys.readouterr().out)
    assert repeat["calls"] == {"playlist": 2}
    assert 0 < rechecked["calls"]["search"] < first["calls"]["search"]
    assert first["playlists"]["main"]["add"] == 3


def test_empty_feed_reports_guard_exit_code(station, monkeypatch, capsys):
    monkeypatch.setattr(opus_sync, "fetch_opus", lambda: [])
    assert opus_sync.main(["--json"]) == 2
    [result] = json.loads(capsys.readouterr().out)
    assert result["status"] == "blocked" and not result["calls"]


def test_network_failure_redacts_diagnostics_and_records_failure(station, monkeypatch, capsys, caplog):
    monkeypatch.setattr(sys, "argv", ["opus_sync.py", "--dry-run"])
    monkeypatch.setattr(opus_sync, "fetch_opus", Mock(side_effect=requests.Timeout("private-token")))
    assert opus_sync.cli() == 1
    assert "Timeout" in caplog.text and "private-token" not in caplog.text
    assert opus_sync.main(["--history", "--json"]) == 0
    [failure] = json.loads(capsys.readouterr().out)
    assert failure["status"] == "failed" and failure["reason"] == "Timeout"
    assert "private-token" not in str(failure)


@pytest.mark.parametrize(
    "args",
    [
        ["--demo", "--dry-run"],
        ["--history", "--report", "history.html"],
        ["--history", "--retry-misses"],
        ["--demo", "--allow-large-removal"],
        ["--report", "cache.sqlite3"],
    ],
)
def test_incompatible_options_fail_before_authentication(args):
    with pytest.raises(SystemExit) as exc:
        opus_sync.main(args)
    assert exc.value.code == 2
