"""Plan invariants and the Spotipy request/response contract, entirely offline."""

from datetime import UTC, datetime, timedelta
from itertools import product
from unittest.mock import Mock, call
from zoneinfo import ZoneInfo

import pytest

from opus.playlist import (
    Entry,
    PlaylistError,
    Snapshot,
    apply_plan,
    plan,
    read_snapshot,
)

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
OLD = NOW - timedelta(days=4)


def uri(key):
    return f"spotify:track:{key}"


def snapshot(keys, *, date=OLD):
    return Snapshot("id", "v1", tuple(Entry(i, date, uri(k)) for i, k in enumerate(keys)))


def page(keys, *, offset=0, total=None, date=OLD):
    items = [{"item": {"uri": uri(k)}, "added_at": date.isoformat()} for k in keys]
    count = total if total is not None else offset + len(items)
    return {
        "items": items,
        "total": count,
        "offset": offset,
        "next": "page2" if offset + len(items) < count else None,
    }


def pages(keys):
    return [page(keys[i : i + 50], offset=i, total=len(keys)) for i in range(0, len(keys), 50)]


def client():
    sp = Mock()
    sp.playlist.return_value = {"snapshot_id": "v1"}
    return sp


def test_main_keeps_current_songs_even_if_added_long_ago_and_expires_the_rest():
    before = Snapshot(
        "id",
        "rev",
        (
            Entry(0, OLD, uri("keep")),
            Entry(1, OLD, uri("remove")),
            Entry(2, NOW - timedelta(hours=72), uri("boundary")),
            Entry(3, None, uri("unknown")),
        ),
    )
    wanted = list(map(uri, ["b", "keep", "a", "b"]))
    change = plan(before, wanted, now=NOW)
    assert change.additions == (uri("a"), uri("b"))
    assert change.removals == (before.entries[1],)
    assert not plan(before, [], now=NOW).changed


def test_invalid_inputs_cannot_trigger_cleanup():
    before = snapshot(["keep"])
    with pytest.raises(ValueError, match="max_tracks"):
        plan(before, [uri("new")], now=NOW, max_tracks=0)
    with pytest.raises(ValueError, match="track URIs"):
        plan(before, ["spotify:album:unwanted"], now=NOW)


@pytest.mark.parametrize(("month", "day", "expires"), [(3, 30, False), (10, 26, True)])
def test_age_uses_elapsed_hours_across_clock_changes(month, day, expires):
    now = datetime(2026, month, day, 12, tzinfo=ZoneInfo("Europe/Vilnius"))
    then = now - timedelta(hours=72, minutes=15)
    change = plan(snapshot(["old"], date=then), [uri("new")], now=now)
    assert bool(change.removals) == expires


def test_dnb_reserves_undated_entries_and_prioritizes_latest_plays():
    before = Snapshot(
        "dnb",
        "v1",
        (Entry(0, None, uri("unknown")), Entry(2, OLD, uri("hit")), Entry(3, NOW, uri("other"))),
    )
    change = plan(before, list(map(uri, ["tooOld", "hit", "new"])), now=NOW, max_tracks=3)
    assert change.additions == (uri("new"),)
    assert change.removals == (before.entries[2],)


def test_dnb_converges_in_one_run_even_with_repeats_and_tied_timestamps():
    # Exhaust every three-entry starting list and three-play feed over a tiny catalogue.
    for initial, incoming in product(product("abc", repeat=3), product("abcd", repeat=3)):
        before = snapshot(initial)
        wanted = list(map(uri, incoming))
        change = plan(before, wanted, now=NOW, max_tracks=3)
        retained = [e for e in before.entries if e not in change.removals]
        final = [e.uri for e in retained] + list(change.additions)
        assert len(final) == 3 and set(wanted) <= set(final)
        after = Snapshot("id", "v2", tuple(Entry(i, NOW, u) for i, u in enumerate(final)))
        assert not plan(after, wanted, now=NOW, max_tracks=3).changed


def test_page_offsets_include_local_and_unavailable_items_and_episodes():
    sp = client()
    first = page("abcde", total=6)
    first["items"] = [
        {"item": None},
        {"item": {"uri": "spotify:episode:xyz"}},
        {"is_local": True, "item": {"uri": "spotify:local:abc"}},
        {"track": {"uri": uri("old")}, "added_at": None},
        {"item": {"uri": uri("offline"), "is_playable": False}},
    ]
    sp.playlist_items.side_effect = [first, page("f", offset=5)]
    before = read_snapshot(sp, "id")
    assert before.entries == (
        Entry(3, None, uri("old")),
        Entry(4, None, uri("offline")),
        Entry(5, OLD, uri("f")),
    )
    assert sp.playlist_items.call_args.kwargs["offset"] == 5
    change = plan(before, [uri("old"), uri("offline")], now=NOW)
    assert change.removals == (before.entries[2],)
    assert not change.additions


def test_cache_requires_both_same_playlist_and_same_revision():
    sp = client()
    sp.playlist_items.return_value = page("xyz")
    cached = snapshot("abc")
    assert read_snapshot(sp, "id", cached=cached) is cached
    sp.playlist_items.assert_not_called()
    assert sp.playlist.call_args_list == [call("id", fields="snapshot_id")]
    assert read_snapshot(sp, "other", cached=cached).entries == snapshot("xyz").entries
    sp.playlist.return_value = {"snapshot_id": "v2"}
    assert read_snapshot(sp, "id", cached=cached).snapshot_id == "v2"
    assert sp.playlist_items.call_count == 2


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {**page("a"), "items": "oops"},
        {**page("a"), "items": [{}]},
        {**page("a"), "items": [{"item": {}}]},
        {**page("a"), "items": [{"item": {"uri": "spotify:track:"}}]},
        {**page("a"), "items": [{"item": {"uri": uri("a")}, "track": {"uri": uri("b")}}]},
        {**page("a"), "items": [{"item": {"uri": uri("a")}, "added_at": "2021-08-03"}]},
        {**page("a"), "next": "extra"},
        {**page("a"), "total": 2},
        page("", total=1),
        page("a", offset=1),
        page("a", total=0),
        page("a" * 51),
    ],
)
def test_bad_pages_never_become_snapshots(bad):
    sp = client()
    sp.playlist_items.return_value = bad
    with pytest.raises(PlaylistError):
        read_snapshot(sp, "id")


def test_inconsistent_total_or_revision_during_pagination():
    sp = client()
    sp.playlist_items.side_effect = [page("a", total=2), page("bc", offset=1)]
    with pytest.raises(PlaylistError):
        read_snapshot(sp, "id")
    sp.playlist.side_effect = [{"snapshot_id": "v1"}, {"snapshot_id": "v2"}]
    sp.playlist_items.side_effect = [page("a", total=2), page("b", offset=1)]
    with pytest.raises(PlaylistError, match="changed"):
        read_snapshot(sp, "id")


def test_noop_costs_nothing_and_a_stale_plan_cannot_write():
    sp = client()
    before = snapshot("a")
    assert apply_plan(sp, plan(before, [uri("a")], now=NOW)) is before
    assert sp.mock_calls == []
    sp.playlist.return_value = {"snapshot_id": "changed"}
    with pytest.raises(PlaylistError, match="changed"):
        apply_plan(sp, plan(before, [uri("b")], now=NOW))
    sp.playlist_add_items.assert_not_called()
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_additions_are_confirmed_before_removing_then_final_order_is_verified():
    sp = client()
    change = plan(snapshot("ab"), [uri("a"), uri("c")], now=NOW)
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1", "v2", "v2", "v2", "v3", "v3"]]
    sp.playlist_add_items.return_value = {"snapshot_id": "v2"}
    sp.playlist_remove_specific_occurrences_of_items.return_value = {"snapshot_id": "v3"}
    sp.playlist_items.side_effect = [page("abc"), page("ac")]
    after = apply_plan(sp, change)
    assert after.entries == snapshot("ac").entries and after.snapshot_id == "v3"
    sp.playlist_add_items.assert_called_once_with("id", [uri("c")])
    sp.playlist_remove_specific_occurrences_of_items.assert_called_once_with(
        "id", [{"uri": uri("b"), "positions": [1]}], snapshot_id="v2"
    )


def test_append_timeout_after_partial_success_is_not_replayed():
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1", "v2", "v2", "v2"]]
    sp.playlist_add_items.side_effect = [{"snapshot_id": "writeAck"}, TimeoutError()]
    keys = [*"old", *range(100)]
    sp.playlist_items.side_effect = pages(keys)
    wanted = [uri(i) for i in range(220)]
    with pytest.raises(TimeoutError):
        apply_plan(sp, plan(snapshot("old"), wanted, now=NOW))
    assert sp.playlist_add_items.call_args_list == [
        call("id", wanted[:100]),
        call("id", wanted[100:200]),
    ]
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_delayed_revision_and_stale_items_only_retry_reads(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr("opus.playlist.time.sleep", sleep)
    sp = client()
    # Preflight, stale metadata, current metadata with stale items, then a consistent read.
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1", "v1", "v2", "v2", "v2", "v2"]]
    sp.playlist_add_items.return_value = {"snapshot_id": "v2"}
    sp.playlist_items.side_effect = [page("a"), page("ab")]
    after = apply_plan(sp, plan(snapshot("a"), [uri("a"), uri("b")], now=NOW))
    assert after.snapshot_id == "v2" and after.entries == snapshot("ab").entries
    assert sleep.call_args_list == [call(2), call(8)]
    assert sp.playlist_items.call_count == 2
    sp.playlist_add_items.assert_called_once_with("id", [uri("b")])


def test_stale_revision_never_verifies_or_triggers_cleanup(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr("opus.playlist.time.sleep", sleep)
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1"] * 8]
    sp.playlist_add_items.return_value = {"snapshot_id": "v2"}
    with pytest.raises(PlaylistError, match="no stable new revision"):
        apply_plan(sp, plan(snapshot("a"), [uri("b")], now=NOW))
    assert sleep.call_args_list == [call(2), call(8), call(20), call(20), call(25), call(30)]
    sp.playlist_items.assert_not_called()
    sp.playlist_add_items.assert_called_once()
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_no_cleanup_if_append_is_acknowledged_but_content_does_not_match(monkeypatch):
    monkeypatch.setattr("opus.playlist.time.sleep", Mock())
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1"] + ["v2"] * 14]
    sp.playlist_add_items.return_value = {"snapshot_id": "v2"}
    sp.playlist_items.return_value = page("a")
    with pytest.raises(PlaylistError, match="verification"):
        apply_plan(sp, plan(snapshot("a"), [uri("b")], now=NOW))
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_no_cleanup_if_an_episode_insertion_shifts_track_positions_during_append():
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1", "v2", "v2"]]
    sp.playlist_add_items.return_value = {"snapshot_id": "v2"}
    shifted = page("xab")
    shifted["items"][0] = {"item": {"uri": "spotify:episode:z"}}
    sp.playlist_items.return_value = shifted
    with pytest.raises(PlaylistError, match="positions changed"):
        apply_plan(sp, plan(snapshot("a"), [uri("b")], now=NOW))
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_missing_revision_after_append_aborts_cleanup():
    sp = client()
    sp.playlist_add_items.return_value = {}
    with pytest.raises(PlaylistError, match="revision"):
        apply_plan(sp, plan(snapshot("a"), [uri("b")], now=NOW))
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_delete_batches_keep_positions_valid_and_verify_final_state(monkeypatch):
    monkeypatch.setattr("opus.playlist.time.sleep", Mock())
    sp = client()
    before = snapshot(["keep", *range(220)])
    sp.playlist.side_effect = [
        {"snapshot_id": r} for r in ["v1"] + ["v2"] * 3 + ["v3"] * 3 + ["v4"] * 14
    ]
    remove = sp.playlist_remove_specific_occurrences_of_items
    remove.side_effect = [{"snapshot_id": r} for r in ["v2", "v3", "v4"]]
    sp.playlist_items.side_effect = (
        pages(["keep", *range(120)]) + pages(["keep", *range(20)]) + [page(["wrong"])] * 7
    )
    with pytest.raises(PlaylistError, match="verification"):
        apply_plan(sp, plan(before, [uri("keep")], now=NOW))
    calls = remove.call_args_list
    assert [c.kwargs["snapshot_id"] for c in calls] == ["v1", "v2", "v3"]
    assert [len(c.args[1]) for c in calls] == [100, 100, 20]
    assert [min(x["positions"][0] for x in c.args[1]) for c in calls] == [121, 21, 1]


def test_stable_read_with_different_write_receipts_drives_safe_cleanup():
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1", "v2", "v2", "v2", "v3", "v3"]]
    sp.playlist_add_items.return_value = {"snapshot_id": "ack1"}
    remove = sp.playlist_remove_specific_occurrences_of_items
    remove.return_value = {"snapshot_id": "ack2"}
    sp.playlist_items.side_effect = [page("abc"), page("ac")]
    after = apply_plan(sp, plan(snapshot("ab"), [uri("a"), uri("c")], now=NOW))
    assert after.snapshot_id == "v3" and after.entries == snapshot("ac").entries
    assert remove.call_args.kwargs["snapshot_id"] == "v2"
    assert sp.playlist_add_items.call_count == remove.call_count == 1


def test_wrong_sequence_with_same_size_blocks_cleanup(monkeypatch):
    monkeypatch.setattr("opus.playlist.time.sleep", Mock())
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1"] + ["v3"] * 14]
    sp.playlist_add_items.return_value = {"snapshot_id": "v2"}
    sp.playlist_items.return_value = page("acb")
    with pytest.raises(PlaylistError, match="verification"):
        apply_plan(sp, plan(snapshot("ab"), [uri("a"), uri("c")], now=NOW))
    sp.playlist_add_items.assert_called_once()
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_concurrent_edit_after_verification_cancels_cleanup():
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1", "v2", "v2", "different"]]
    sp.playlist_add_items.return_value = {"snapshot_id": "receipt"}
    sp.playlist_items.return_value = page("abc")
    with pytest.raises(PlaylistError, match="changed"):
        apply_plan(sp, plan(snapshot("ab"), [uri("a"), uri("c")], now=NOW))
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_slow_delete_propagation_only_polls_metadata_while_stale(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr("opus.playlist.time.sleep", sleep)
    sp = client()
    sp.playlist.side_effect = [{"snapshot_id": r} for r in ["v1"] * 6 + ["v2"] * 2]
    sp.playlist_remove_specific_occurrences_of_items.return_value = {"snapshot_id": "v2"}
    sp.playlist_items.return_value = page("a")
    after = apply_plan(sp, plan(snapshot("ab"), [uri("a")], now=NOW))
    assert after.entries == snapshot("a").entries
    assert sum(c.args[0] for c in sleep.call_args_list) == 75
    sp.playlist_items.assert_called_once()
    sp.playlist_remove_specific_occurrences_of_items.assert_called_once()
