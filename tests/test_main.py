"""Run the whole sync against a stateful Spotify double and a real on-disk cache."""

from datetime import timedelta

import pytest
import requests

from opus.dashboard_data import load_data
from opus.demo import DEMO_NOW, DEMO_RECORDS, DemoSpotify
from opus.playlist import PlaylistError, read_snapshot
from opus.store import history, open_store
from opus.sync import Targets, run

BOTH = Targets("main", "dnb")


@pytest.fixture
def spotify():
    return DemoSpotify()


@pytest.fixture
def database(tmp_path):
    return tmp_path / "cache.sqlite3"


@pytest.fixture
def sync(spotify, database):
    # Reopen the store each time, as the timer starts a new process per run.
    def invoke(*, records=DEMO_RECORDS, now=DEMO_NOW, targets=BOTH, dry_run=False, **kwargs):
        with open_store(database) as store:
            return run(spotify, store, targets, records, now=now, dry_run=dry_run, **kwargs)

    return invoke


def revisions(spotify):
    return [spotify.playlist(name)["snapshot_id"] for name in ("main", "dnb")]


def test_unmatched_preserves_search_reason_across_cache_and_skips_previews(database, sync):
    records = [*DEMO_RECORDS, {**DEMO_RECORDS[0], "song": "Other Band - Glass Viaduct"}]
    sync(records=records, dry_run=True)
    assert load_data(database)["unmatched"] is None
    result = sync(records=records, overrides={"riverglass - copper lanterns": None})
    assert result.summary()["sources"]["cached miss"] == 2
    saved = load_data(database)["unmatched"]
    assert saved["unique"] == 6 and saved["matched"] == 3
    assert [(s["artist"], s["source"]) for s in saved["songs"]] == [
        ("Other Band", "unverified"),
        ("Riverglass", "ignored"),
        ("Polar Loom", "no results"),
    ]
    sync(dry_run=True)
    sync(records=[])
    assert load_data(database)["unmatched"] == saved
    sync(overrides={"polar loom - no catalogue entry": "spotify:track:Opus000000000000000001"})
    assert load_data(database)["unmatched"]["songs"] == []


def test_misses_from_legacy_cache_do_not_invent_reasons(database, sync):
    with open_store(database) as store:
        store.remember("polar loom - no catalogue entry", None, DEMO_NOW.date().isoformat())
    sync()
    [song] = load_data(database)["unmatched"]["songs"]
    assert song["source"] == "cached miss"


def test_preview_then_apply_then_repeat(spotify, database, sync):
    initial = revisions(spotify)
    preview = sync(dry_run=True)
    assert preview.status == "preview"
    assert preview.verified == [] and revisions(spotify) == initial
    summary = preview.summary()
    assert summary["rows"] == 8 and summary["unique"] == 5
    assert summary["matched"] == 4 and summary["dnb"] == 2
    assert summary["playlists"] == {
        "main": {"before": 2, "add": 3, "remove": 1, "projected": 4},
        "dnb": {"before": 100, "add": 2, "remove": 2, "projected": 100},
    }
    selected = next(m for m in preview.matches if m.play.artist == "Signal Finch")
    assert selected.rank == 2
    assert spotify.track(selected.uri)["artists"][0]["name"] == "Signal Finch"

    applied = sync()
    assert applied.status == "applied"
    assert applied.verified == ["main", "dnb"]
    assert applied.detail()["changes"] == preview.detail()["changes"]
    after = revisions(spotify)
    assert all(a != b for a, b in zip(initial, after, strict=True))
    for name, change in preview.plans.items():
        current = read_snapshot(spotify, name)
        actual = [entry.uri for entry in current.entries]
        assert len(actual) == len(set(actual)) == summary["playlists"][name]["projected"]
        assert set(change.additions) <= set(actual)
        assert not {entry.uri for entry in change.removals}.intersection(actual)

    repeat = sync()
    assert repeat.status == "unchanged" and revisions(spotify) == after
    assert repeat.calls == {"playlist": 2}
    assert repeat.summary()["sources"] == {"cache": 4, "cached miss": 1}
    assert history(database) == [r.summary() for r in (repeat, applied, preview)]


def test_recover_after_spotify_applied_second_append_but_response_was_lost(
    spotify, sync, database, monkeypatch
):
    append = spotify.playlist_add_items

    def lose_response(playlist_id, items):
        response = append(playlist_id, items)
        if playlist_id == "dnb":
            raise requests.Timeout("private exception details")
        return response

    with monkeypatch.context() as patch:
        patch.setattr(spotify, "playlist_add_items", lose_response)
        with pytest.raises(requests.Timeout):
            sync()

    failed = history(database)[0]
    assert failed["status"] == "failed" and failed["verified"] == ["main"]
    assert failed["reason"] == "Timeout" and "private exception details" not in str(failed)
    assert failed["calls"]["playlist_add_items"] == 2
    assert len(read_snapshot(spotify, "dnb").entries) == 102
    main_revision = spotify.playlist("main")

    retry = sync()
    assert retry.status == "applied" and not retry.plans["main"].changed
    assert not retry.plans["dnb"].additions and len(retry.plans["dnb"].removals) == 2
    assert retry.calls["playlist_add_items"] == 0
    assert spotify.playlist("main") == main_revision
    assert len(read_snapshot(spotify, "dnb").entries) == 100
    assert sync().status == "unchanged"


def test_invalid_second_playlist_aborts_before_first_write(spotify, sync, monkeypatch):
    original = spotify.playlist_items
    before = revisions(spotify)

    def inconsistent(playlist_id, **kwargs):
        page = original(playlist_id, **kwargs)
        if playlist_id == "dnb":
            page["total"] += 1
        return page

    monkeypatch.setattr(spotify, "playlist_items", inconsistent)
    with pytest.raises(PlaylistError):
        sync()
    assert revisions(spotify) == before


def test_guard_against_large_removal_and_explicit_recovery(sync, spotify):
    # The demo archive has 100 tracks older than 72 hours. Use it as the rolling list.
    targets = Targets("dnb")
    before = revisions(spotify)
    blocked = sync(targets=targets)
    assert blocked.status == "blocked" and "--allow-large-removal" in blocked.reason
    assert len(blocked.plans["main"].removals) == 100
    assert revisions(spotify) == before

    approved = sync(targets=targets, allow_large=True)
    assert approved.status == "applied"
    assert approved.plans == blocked.plans
    assert len(read_snapshot(spotify, "dnb").entries) == 4
    assert sync(targets=targets).status == "unchanged"


def song(hours_ago, name):
    return {"dt": (DEMO_NOW - timedelta(hours=hours_ago)).isoformat(), "song": name}


@pytest.mark.parametrize(
    ("records", "reason"),
    [
        ([], "empty"),
        ([{"dt": "bad date", "song": "Unknown"}], "empty"),
        ([song(7, "A - One"), song(40, "B - Two")], "stale"),
        ([song(0, "A - One"), song(23, "B - Two")], "24 hours"),
    ],
)
def test_feed_guards_run_before_spotify_even_with_override(sync, database, records, reason):
    result = sync(records=records, allow_large=True)
    assert result.status == "blocked" and reason in result.reason
    assert not result.calls and not result.plans
    assert history(database) == [result.summary()]


@pytest.mark.parametrize(
    ("fresh", "reason"),
    [("Alda-Mėta - Static and Salt", "half"), ("Unknown - Other", "No songs")],
)
def test_bad_catalog_coverage_blocks_both_playlists(sync, spotify, fresh, reason):
    before = revisions(spotify)
    records = [song(0, fresh), song(26, "Unknown - First"), song(34, "Unknown - Second")]
    blocked = sync(records=records, allow_large=True)
    assert blocked.status == "blocked" and reason in blocked.reason
    assert revisions(spotify) == before


def test_misses_are_retried_after_vilnius_midnight(sync):
    # 21:59 and 22:01 UTC are on different dates in Vilnius in December.
    now = DEMO_NOW.replace(hour=21, minute=59)
    records = [*DEMO_RECORDS, song(-9, "Riverglass - Copper Lanterns")]
    first = sync(now=now, records=records, dry_run=True)
    assert first.summary()["sources"]["no results"] == 1
    same_day = sync(now=now, records=records, dry_run=True)
    assert same_day.calls["search"] == 0
    next_day = sync(now=now + timedelta(minutes=2), records=records, dry_run=True)
    assert next_day.calls["search"] > 0
    assert next_day.summary()["sources"] == {"cache": 4, "no results": 1}


def test_external_edit_invalidates_only_one_cached_snapshot(sync, spotify):
    sync()
    before = read_snapshot(spotify, "main")
    entry = before.entries[0]
    spotify.playlist_remove_specific_occurrences_of_items(
        "main", [{"uri": entry.uri, "positions": [entry.position]}], snapshot_id=before.snapshot_id
    )
    preview = sync(dry_run=True)
    assert preview.calls["playlist_items"] == 1
    assert preview.plans["main"].additions == (entry.uri,)
    assert not preview.plans["dnb"].changed
    assert sync().status == "applied"
    assert sync().calls == {"playlist": 2}


@pytest.mark.parametrize("unstable", [False, True])
def test_revision_change_restarts_planning_once_before_any_write(sync, spotify, monkeypatch, unstable):
    original = spotify.playlist
    reads = []
    initial = revisions(spotify)

    def changing(name, **kwargs):
        assert name == "main"
        reads.append(name)
        if unstable or len(reads) == 1:
            return {"snapshot_id": f"other-{len(reads)}"}
        return original(name, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(spotify, "playlist", changing)
        if unstable:
            with pytest.raises(PlaylistError, match="changed"):
                sync(targets=Targets("main"))
        else:
            preview = sync(targets=Targets("main"), dry_run=True)
            assert preview.calls["playlist_items"] == 2
            assert preview.plans["main"].before.snapshot_id == initial[0]
    assert len(reads) == 4 and revisions(spotify) == initial


def test_main_only_avoids_classification_and_dnb_calls(sync, spotify):
    before = spotify.playlist("dnb")
    applied = sync(targets=Targets("main"))
    assert applied.verified == ["main"]
    assert not applied.calls["artist"] and not applied.calls["track"]
    assert spotify.playlist("dnb") == before
    assert sync(targets=Targets("main")).calls == {"playlist": 1}


def test_missing_genres_are_temporary_and_do_not_block_the_main_playlist(sync, spotify, monkeypatch):
    before = spotify.playlist("dnb")
    with monkeypatch.context() as patch:
        patch.setattr(spotify, "artist", lambda artist_id: {"id": artist_id})
        first = sync()
    assert first.verified == ["main"]
    assert spotify.playlist("dnb") == before
    assert all(match.dnb is None for match in first.matches)
    assert sync().calls == {"playlist": 1}
    # Keep one fresh play in the sample so the 24h classification cooldown can lapse.
    records = [*DEMO_RECORDS, song(-24, "Riverglass - Copper Lanterns")]
    later = sync(now=DEMO_NOW + timedelta(days=1), records=records)
    assert later.verified == ["main", "dnb"]
    assert len(later.plans["dnb"].additions) == 2


def test_manual_review_overrides_positive_and_negative_cache_without_poisoning_either(sync):
    preview = sync(dry_run=True)
    missing = next(m for m in preview.matches if not m.uri)
    known = next(m for m in preview.matches if m.uri)
    corrected = sync(dry_run=True, overrides={missing.play.key: known.uri, known.play.key: None})
    assert corrected.summary()["sources"] == {"cache": 3, "ignored": 1, "manual": 1}
    assert corrected.calls == {"playlist": 2}
    restored = sync(dry_run=True)
    assert restored.summary()["sources"] == {"cache": 4, "cached miss": 1}
    assert restored.plans == preview.plans


def test_invalid_clock_is_rejected_before_sync(sync):
    with pytest.raises(ValueError, match="aware"):
        sync(now=DEMO_NOW.replace(tzinfo=None))


def test_targets_must_be_distinct():
    with pytest.raises(ValueError):
        Targets("same", "same")


def test_unavailable_append_is_not_replayed_after_ambiguous_success(sync, spotify, monkeypatch):
    original = spotify.playlist_items

    def opaque(name, **kwargs):
        page = original(name, **kwargs)
        if name == "main" and page["total"] > 2:
            page["items"][-1]["item"] = None
        return page

    with monkeypatch.context() as patch:
        patch.setattr(spotify, "playlist_items", opaque)
        patch.setattr("opus.playlist.time.sleep", lambda _: None)
        with pytest.raises(PlaylistError):
            sync()
        after = revisions(spotify)
        for _ in range(2):
            retry = sync()
            assert retry.status == "blocked" and "Unverified" in retry.reason
            assert revisions(spotify) == after
    assert sync().calls["playlist_add_items"] == 1  # Only DnB still needs appending.
    assert sync().status == "unchanged"


def test_repeated_airplay_measures_actual_span_and_malformed_does_not(sync):
    rows = [song(25, "Riverglass - Copper Lanterns"), song(0, "Riverglass - Copper Lanterns")]
    assert sync(records=rows, dry_run=True).status == "preview"
    broken = sync(records=rows + [{}] * 100)
    assert broken.status == "blocked" and not broken.calls


def test_recheck_only_misses(sync):
    sync()
    rechecked = sync(retry_misses=True, dry_run=True)
    assert rechecked.calls["search"] == 2
    assert rechecked.summary()["sources"] == {"cache": 4, "no results": 1}


@pytest.mark.parametrize("target", ["spotify:playlist:same", "https://open.spotify.com/playlist/same"])
def test_targets_cannot_alias_the_same_playlist(target):
    with pytest.raises(ValueError):
        Targets("same", target)
