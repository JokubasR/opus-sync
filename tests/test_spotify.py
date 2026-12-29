"""Catalog decisions and transport policy, with real SQLite and no network."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, call

import pytest
import requests
from spotipy.exceptions import SpotifyException

from opus.catalog import Catalog, Match, load_overrides
from opus.demo import DemoSpotify
from opus.feed import Play
from opus.spotify import Gateway
from opus.store import open_store

NOW = datetime(2026, 12, 29, 21, 59, tzinfo=UTC)  # 23:59 in Vilnius
PLAY = Play(NOW, "Signal Finch", "Glass Viaduct")
URI = "spotify:track:" + "A" * 22
OTHER = "spotify:track:" + "B" * 22


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "cache.sqlite3") as cache:
        yield cache


@pytest.fixture
def clock(monkeypatch):
    fake = Mock()
    fake.time.return_value = NOW.timestamp()
    monkeypatch.setattr("opus.spotify.time", fake)
    return fake


def test_search_verifies_second_hit_and_reuses_metadata_after_restart(tmp_path):
    path = tmp_path / "cache.sqlite3"
    with open_store(path) as cache:
        gateway = Gateway(DemoSpotify(), cache, read_only=True)
        catalog = Catalog(gateway, cache, NOW, {}, classify=True)
        hit = catalog.resolve(PLAY)
        assert hit.source == "search" and hit.rank == 2 and hit.uri
        assert hit.dnb is False
        # The search payload supplies artist credits, no separate track request.
        assert gateway.calls == {"search": 1, "artist": 1}

    with open_store(path) as cache:
        gateway = Gateway(DemoSpotify(), cache, read_only=True)
        catalog = Catalog(gateway, cache, NOW, {}, classify=True)
        assert catalog.resolve(PLAY) == Match(PLAY, hit.uri, "cache", False)
        assert not gateway.calls


def test_fallback_search_skips_wrong_artist_and_caches_lead_artist_hit(store):
    client = Mock()
    play = Play(NOW, "Riverglass / Other Artist", "Copper Lanterns")
    track = {"uri": URI, "name": play.title, "artists": [{"name": "Riverglass"}]}
    wrong = {**track, "uri": OTHER, "artists": [{"name": "Someone Else"}]}
    client.search.side_effect = [
        {"tracks": {"items": [wrong]}},
        {"tracks": {"items": [track]}},
    ]
    gateway = Gateway(client, store, read_only=True)
    hit = Catalog(gateway, store, NOW, {}, classify=False).resolve(play)
    assert hit == Match(play, URI, "search", None, 1)
    assert store.lookup(play.key) == URI
    assert gateway.calls == {"search": 2}
    assert 'artist:"Riverglass"' in client.search.call_args.kwargs["q"]


def test_dnb_toggle_and_genre_reuse_after_clearing_track_flags(store):
    gateway = Gateway(DemoSpotify(), store, read_only=True)
    play = Play(NOW, "Coil Harbour / Inlet Grey", "Paper Satellites")
    hit = Catalog(gateway, store, NOW, {}, classify=False).resolve(play)
    assert hit.uri and hit.dnb is None
    assert gateway.calls == {"search": 1}
    catalog = Catalog(gateway, store, NOW, {}, classify=True)
    assert catalog.resolve(play).dnb is True  # only the second artist qualifies
    assert gateway.calls == {"search": 1, "track": 1, "artist": 2}
    store.clear_dnb()
    assert catalog.resolve(play).dnb is True
    assert gateway.calls == {"search": 1, "track": 2, "artist": 2}


def test_missing_genres_are_temporary_but_an_empty_list_is_a_known_negative(store):
    client = Mock()
    client.track.return_value = {"artists": [{"id": "artist"}]}
    client.artist.side_effect = [{}, {"genres": []}]
    gateway = Gateway(client, store, read_only=True)

    def classify(when):
        catalog = Catalog(gateway, store, when, {PLAY.key: URI}, classify=True)
        return catalog.resolve(PLAY).dnb

    assert classify(NOW) is None
    assert store.dnb(URI) is None and store.genres("artist") is None
    assert classify(NOW + timedelta(hours=23)) is None
    assert gateway.calls == {"track": 1, "artist": 1}
    assert classify(NOW + timedelta(days=1)) is False
    assert store.genres("artist") == []
    assert classify(NOW + timedelta(days=2)) is False
    assert gateway.calls == {"track": 2, "artist": 2}


@pytest.mark.parametrize("artists", [[], [{}], [{"id": None}]])
def test_incomplete_artist_credits_are_not_cached_as_false(store, artists):
    client = Mock()
    client.track.return_value = {"artists": artists}
    gateway = Gateway(client, store, read_only=True)
    catalog = Catalog(gateway, store, NOW, {PLAY.key: URI}, classify=True)
    assert catalog.resolve(PLAY).dnb is None
    assert store.dnb(URI) is None
    client.artist.assert_not_called()


@pytest.mark.parametrize(
    ("artist", "title", "source"),
    [
        ("Polar Loom", "No Catalogue Entry", "no results"),
        ("Other Band", "Glass Viaduct", "unverified"),
    ],
)
def test_negative_cache_resets_at_vilnius_midnight(store, artist, title, source):
    play = Play(NOW, artist, title)
    gateway = Gateway(DemoSpotify(), store, read_only=True)
    catalog = Catalog(gateway, store, NOW, {}, classify=True)
    assert catalog.resolve(play) == Match(play, None, source, None)
    searches = gateway.calls["search"]
    assert 1 <= searches <= 3
    assert catalog.resolve(play).source == "cached miss"
    assert gateway.calls["search"] == searches
    renewed = Catalog(gateway, store, NOW + timedelta(minutes=1), {}, classify=True)
    assert renewed.resolve(play).source == source
    assert gateway.calls == {"search": searches * 2}


def test_overrides_shadow_existing_hits_and_misses_without_poisoning_cache(store, tmp_path):
    path = tmp_path / "overrides.json"
    assert load_overrides(path) == {}
    ignored = Play(NOW, "Riverglass", "Copper Lanterns")
    store.remember(PLAY.key, None, "2026-12-29")
    store.remember(ignored.key, OTHER, "2026-12-29")
    path.write_text(json.dumps({f"  {PLAY.key.upper()}  ": URI, ignored.key: None}))
    gateway = Gateway(DemoSpotify(), store, read_only=True)
    catalog = Catalog(gateway, store, NOW, load_overrides(path), classify=False)
    assert catalog.resolve(PLAY) == Match(PLAY, URI, "manual", None)
    assert catalog.resolve(ignored) == Match(ignored, None, "ignored", None)
    unchanged = Catalog(gateway, store, NOW, {}, classify=False)
    assert unchanged.resolve(PLAY).source == "cached miss"
    assert unchanged.resolve(ignored).uri == OTHER
    assert not gateway.calls


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"solo": URI},
        {PLAY.key: URI, PLAY.key.upper(): OTHER},
        {PLAY.key: 12},
        {PLAY.key: "spotify:track:short"},
        {PLAY.key: "spotify:album:" + "C" * 22},
    ],
)
def test_reject_invalid_or_ambiguous_overrides(tmp_path, data):
    path = tmp_path / "overrides.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_overrides(path)


def test_transient_reads_retry_with_bounded_delays(store, clock):
    client = Mock()
    client.search.side_effect = [
        requests.Timeout(),
        SpotifyException(503, 0, "busy"),
        {"tracks": {"items": []}},
    ]
    gateway = Gateway(client, store, read_only=True)
    assert gateway.search("query") == []
    assert client.search.call_args_list == [call(q="query", type="track", limit=5)] * 3
    assert gateway.calls == {"search": 3}
    assert clock.sleep.call_args_list == [call(1), call(2)]


@pytest.mark.parametrize(
    ("failure", "attempts"),
    [
        (requests.ConnectionError(), 3),
        (SpotifyException(403, 0, "forbidden"), 1),
    ],
)
def test_failed_catalog_requests_do_not_become_misses(store, clock, failure, attempts):
    client = Mock()
    client.search.side_effect = failure
    gateway = Gateway(client, store, read_only=True)
    catalog = Catalog(gateway, store, NOW, {}, classify=True)
    with pytest.raises(type(failure)):
        catalog.resolve(PLAY)
    assert not store.missed(PLAY.key, catalog.day)
    assert gateway.calls == {"search": attempts}
    assert clock.sleep.call_count == attempts - 1


def test_malformed_search_response_is_not_a_miss(store):
    client = Mock()
    client.search.return_value = {"tracks": {"items": None}}
    catalog = Catalog(Gateway(client, store, read_only=True), store, NOW, {}, classify=True)
    with pytest.raises(ValueError):
        catalog.resolve(PLAY)
    assert not store.missed(PLAY.key, catalog.day)


@pytest.mark.parametrize("preview", [True, False])
def test_writes_are_never_replayed_or_sent_in_preview(store, clock, preview):
    client = Mock()
    client.playlist_add_items.side_effect = requests.Timeout()
    client.playlist_remove_specific_occurrences_of_items.side_effect = SpotifyException(
        502, 0, "bad gateway"
    )
    gateway = Gateway(client, store, read_only=preview)
    removal = [{"uri": URI, "positions": [3]}]
    with pytest.raises(RuntimeError if preview else requests.Timeout):
        gateway.playlist_add_items("main", [URI])
    with pytest.raises(RuntimeError if preview else SpotifyException):
        gateway.playlist_remove_specific_occurrences_of_items("main", removal, snapshot_id="r1")
    expected = [
        call.playlist_add_items("main", [URI]),
        call.playlist_remove_specific_occurrences_of_items("main", removal, snapshot_id="r1"),
    ]
    assert client.method_calls == ([] if preview else expected)
    assert sum(gateway.calls.values()) == (0 if preview else 2)
    clock.sleep.assert_not_called()


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({"Retry-After": "7200"}, 7200),
        ({"Retry-After": "invalid"}, 60),
        ({}, 60),
    ],
)
def test_429_cooldown_survives_failure_and_defers_reads_and_writes(tmp_path, clock, headers, seconds):
    path = tmp_path / "cache.sqlite3"
    client = Mock()
    client.search.side_effect = SpotifyException(429, 0, "rate limited", headers=headers)
    with pytest.raises(RuntimeError, match="quota"), open_store(path) as store:
        Gateway(client, store, read_only=True).search("query")
    client.search.assert_called_once()
    clock.sleep.assert_not_called()

    with open_store(path) as store:
        after = Gateway(client, store, read_only=False)
        clock.time.return_value += seconds - 1
        with pytest.raises(RuntimeError, match="cooldown"):
            after.playlist("main", fields="snapshot_id")
        with pytest.raises(RuntimeError, match="cooldown"):
            after.playlist_items("main", offset=0, limit=50)
        with pytest.raises(RuntimeError, match="cooldown"):
            after.playlist_add_items("main", [URI])
        assert not after.calls
        client.playlist_add_items.assert_not_called()
        clock.time.return_value += 2
        client.playlist.return_value = {"snapshot_id": "r1"}
        assert after.playlist("main", fields="snapshot_id") == {"snapshot_id": "r1"}
        client.playlist.assert_called_once_with("main", fields="snapshot_id")
