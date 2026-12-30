import json
import sqlite3
from contextlib import closing

import pytest

from opus.dashboard_data import load_data


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "cache #1?.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE runs (id INTEGER PRIMARY KEY, summary TEXT NOT NULL);
            CREATE TABLE appends (playlist_id TEXT, uri TEXT, revision TEXT);
            CREATE TABLE cooldowns (name TEXT PRIMARY KEY, until_epoch INTEGER NOT NULL);
        """)
        yield path, db


def insert(db, **updates):
    record = {
        "started": "2026-12-29T15:00:00+02:00",
        "mode": "apply",
        "status": "applied",
        "reason": "",
        "elapsed_ms": 7300,
        "rows": 900,
        "unique": 812,
        "matched": 740,
        "distinct_tracks": 738,
        "dnb": 23,
        "calls": {"search": 4, "playlist": 2, "playlist_items": 15},
        "sources": {"cache": 738, "search": 2, "cached miss": 72},
        "verified": ["main", "dnb"],
        "playlists": {
            "main": {"before": 741, "add": 4, "remove": 1, "projected": 744, "track": "secret"},
            "dnb": {"before": 100, "add": 1, "remove": 1, "projected": 100},
            "secret": {"secret": 99},
        },
        "client_token": "secret",
        **updates,
    }
    db.execute("INSERT INTO runs (summary) VALUES (?)", (json.dumps(record),))


def test_read_only_snapshot_excludes_private_data_and_uncommitted_rows(database):
    path, db = database
    insert(db)
    db.executemany("INSERT INTO appends VALUES ('secret', ?, 'secret')", [("secret1",), ("secret2",)])
    db.execute("INSERT INTO cooldowns VALUES ('spotify', 4102444800)")
    db.commit()
    before = path.read_bytes()
    insert(db, status="failed")
    data = load_data(path)
    assert path.read_bytes() == before
    assert "secret" not in json.dumps(data)
    assert data["pending"] == 2
    assert data["cooldown_until"] == "2100-01-01T00:00:00+00:00"
    [run] = data["runs"]
    assert run["started"] == "2026-12-29T13:00:00+00:00"
    assert run["calls"] == 21 and run["searches"] == 4 and run["cache"] == 738
    assert run["playlists"]["main"] == {"before": 741, "add": 4, "remove": 1, "projected": 744}
    assert run["verified"] == ["main", "dnb"]


def test_empty_history_and_expired_or_per_track_cooldowns(database):
    path, db = database
    db.execute(
        "INSERT INTO cooldowns VALUES ('spotify:track:secret', 4102444800), ('spotify', 1700000000)"
    )
    db.commit()
    assert load_data(path) == {"runs": [], "pending": 0, "cooldown_until": None, "unmatched": None}


SONG = {
    "artist": "Žalia",
    "title": "Wave (Night Remix)",
    "played": "2026-12-29T14:45:00+02:00",
    "source": "unverified",
}


def snapshot(db, songs):
    db.execute("CREATE TABLE unmatched (run_id INTEGER PRIMARY KEY, songs TEXT NOT NULL)")
    db.execute("INSERT INTO unmatched VALUES (1, ?)", (json.dumps(songs),))
    db.commit()


def test_unmatched_only_exports_latest_successful_live_snapshot(database):
    path, db = database
    insert(db, unique=741)
    insert(db, mode="preview", status="preview")
    insert(db, status="failed")
    insert(db, status="blocked")
    snapshot(db, [{**SONG, "uri": "secret", "debug": "secret"}])
    data = load_data(path)
    assert "secret" not in json.dumps(data)
    assert data["unmatched"] == {
        "started": "2026-12-29T13:00:00+00:00",
        "unique": 741,
        "matched": 740,
        "songs": [{**SONG, "played": "2026-12-29T12:45:00+00:00"}],
    }
    # A successful run by an older sync image cannot inherit stale song details.
    insert(db, status="unchanged", unique=741)
    db.commit()
    assert load_data(path)["unmatched"] is None


@pytest.mark.parametrize(
    "songs",
    [
        [],
        [SONG, SONG],
        [{"source": "unverified"}],
        [{**SONG, "played": "2026-12-29T14:45:00"}],
        [{**SONG, "artist": []}],
        [{**SONG, "source": "secret"}],
    ],
)
def test_invalid_song_details_hidden_without_losing_health(database, songs):
    path, db = database
    insert(db, unique=741)
    snapshot(db, songs)
    data = load_data(path)
    assert data["unmatched"] is None and data["runs"][0]["status"] == "applied"


def test_history_is_newest_first_bounded_and_includes_previews(database):
    path, db = database
    for i in range(110):
        insert(db, elapsed_ms=i)
    insert(db, mode="preview", status="preview", verified=[], calls={}, sources={})
    db.commit()
    preview, *runs = load_data(path)["runs"]
    assert preview["mode"] == preview["status"] == "preview"
    assert preview["verified"] == []
    assert preview["calls"] == preview["searches"] == preview["cache"] == 0
    assert [r["elapsed_ms"] for r in runs] == list(range(109, 10, -1))


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        ("failed", "PlaylistError", "verification"),
        ("failed", "ReadTimeout", "timed out"),
        ("failed", "unknown exception containing secret", "service log"),
        ("blocked", "LRT returned an empty or stale feed", "out of date"),
        ("blocked", "Review main removal of 400 tracks before using --allow-large-removal", "review"),
        ("blocked", "Unverified dnb addition. Review before retrying: secret", "verification"),
        ("blocked", "<script>secret</script>", "safety check"),
    ],
)
def test_reasons_use_controlled_messages(database, status, reason, expected):
    path, db = database
    insert(db, status=status, reason=reason, verified=["main", "secret"] if status == "failed" else [])
    db.commit()
    [run] = load_data(path)["runs"]
    assert expected in run["reason"] and "secret" not in json.dumps(run)
    assert run["verified"] == (["main"] if status == "failed" else [])


@pytest.mark.parametrize(
    "invalid",
    [
        {"started": "2026-12-29T13:00:00"},
        {"mode": "secret"},
        {"status": "secret"},
        {"verified": "secret"},
        {"calls": {"search": "secret"}},
        {"elapsed_ms": -1},
        {"matched": True},
        {"playlists": {"main": {}}},
    ],
)
def test_invalid_summary_fails_without_exposing_values(database, invalid):
    path, db = database
    insert(db, **invalid)
    db.commit()
    with pytest.raises(ValueError, match=r"^Invalid sync summary$"):
        load_data(path)


def test_missing_database_is_never_created(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        load_data(path)
    assert not path.exists()
