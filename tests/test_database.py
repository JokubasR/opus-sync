"""SQLite compatibility and durability across separate scheduled runs."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest

from opus.playlist import Entry, Snapshot
from opus.store import history, open_store


def test_upgrades_populated_legacy_database_without_replacing_track_data(tmp_path):
    path = tmp_path / "cache #1.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE tracks (key TEXT PRIMARY KEY, uri TEXT);
            CREATE TABLE not_found (key TEXT PRIMARY KEY, last_search_date TEXT);
            CREATE TABLE artist_genres (artist_id TEXT PRIMARY KEY, genres TEXT);
            CREATE TABLE track_dnb_status (uri TEXT PRIMARY KEY, is_dnb INTEGER, track_data TEXT);
            INSERT INTO tracks VALUES ('first', 'spotify:track:1');
            INSERT INTO not_found VALUES ('second', '2026-03-02');
            INSERT INTO artist_genres VALUES ('artist', '["UK Garage"]');
            INSERT INTO track_dnb_status VALUES ('spotify:track:1', 0, '{"name":"Legacy"}');
        """)
    assert history(path) == []
    with open_store(path) as store:
        assert store.lookup("first") == "spotify:track:1"
        assert store.missed("second", "2026-03-02")
        assert store.genres("artist") == ["UK Garage"]
        assert store.dnb("spotify:track:1") is False
        store.set_dnb("spotify:track:1", True)
        store.set_dnb("spotify:track:2", False)
        store.remember("second", "spotify:track:2", "2026-03-02")
        store.record({"status": "unchanged"})

    assert history(path) == [{"status": "unchanged"}]
    with open_store(path) as store:
        assert store.lookup("second") == "spotify:track:2"
        assert not store.missed("second", "2026-03-02")
        assert store.dnb("spotify:track:1") is True
        assert store.db.execute("SELECT track_data FROM track_dnb_status ORDER BY uri").fetchall() == [
            ('{"name":"Legacy"}',),
            (None,),
        ]
        store.clear_dnb()
        assert store.dnb("spotify:track:1") is None
        assert store.lookup("first") == "spotify:track:1"
        assert store.genres("artist") == ["UK Garage"]


def test_lock_blocks_other_writers_and_releases_after_failure(tmp_path):
    path = tmp_path / "data" / "tracks.sqlite3"
    with pytest.raises(TimeoutError), open_store(path) as store:
        with pytest.raises(RuntimeError, match="lock"), open_store(path):
            pytest.fail("A concurrent job acquired the same cache")
        store.remember("done", "uri1", "2026-12-01")
        store.checkpoint()
        store.remember("pending", "uri2", "2026-12-01")
        raise TimeoutError

    with open_store(path) as store:
        assert store.lookup("done") == "uri1"
        assert store.lookup("pending") is None


def test_snapshots_preserve_positions_timezones_and_nulls(tmp_path):
    path = tmp_path / "tracks.sqlite3"
    stamp = datetime(2026, 12, 1, 7, tzinfo=timezone(timedelta(hours=2)))
    snapshot = Snapshot(
        "main",
        "v1",
        (Entry(0, stamp, "spotify:track:A"), Entry(3, None, "spotify:track:B")),
    )
    with open_store(path) as store:
        assert store.snapshot("main") is None
        store.save_snapshot(snapshot)
        store.save_snapshot(Snapshot("dnb", "v2", ()))
    with open_store(path) as store:
        cached = store.snapshot("main")
        assert cached == snapshot
        assert cached.entries[0].added_at == datetime(2026, 12, 1, 5, tzinfo=UTC)
        store.save_snapshot(Snapshot("main", "v3", ()))
        assert store.snapshot("main") == Snapshot("main", "v3", ())
        assert store.snapshot("dnb") == Snapshot("dnb", "v2", ())


def test_history_is_read_only_bounded_and_newest_first(tmp_path):
    path = tmp_path / "tracks.sqlite3"
    assert history(path) == []
    assert not path.exists()
    with open_store(path) as store:
        for i in range(103):
            store.record({"run": i, "calls": {"search": i}})
        # Readers must still work while the exclusive sync lock is held.
        assert history(path, limit=1) == [{"run": 102, "calls": {"search": 102}}]
    assert len(history(path)) == 10
    assert [row["run"] for row in history(path, limit=200)] == list(range(102, 2, -1))
