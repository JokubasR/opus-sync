from datetime import datetime, timedelta
from unittest.mock import Mock, call

import pytest

import opus_sync as sync


def page(uris):
    return {
        "items": [
            {"item": {"uri": f"spotify:track:{uri}"}, "added_at": "2025-01-01T00:00:00Z"}
            for uri in uris
        ],
        "next": None,
    }


def test_current_and_legacy_items_keep_real_positions():
    sp = Mock()
    sp.playlist_items.return_value = {"items": [{"item": None}, {
        "track": {"uri": "spotify:track:old"}, "added_at": None,
    }], "total": 3}
    sp.next.side_effect = [page(["new"]), None]
    snapshot = sync.playlist_snapshot(sp, "list")
    assert snapshot[0] == (1, None, "spotify:track:old")
    assert snapshot[1][0] == 2
    assert sync.remove_old(sp, snapshot, "list") == 1
    sp.playlist_remove_specific_occurrences_of_items.assert_called_once_with(
        "list", [{"uri": "spotify:track:new", "positions": [2]}]
    )


@pytest.mark.parametrize("response", [{"items": [{}]}, {"items": [], "total": 5}])
def test_invalid_or_incomplete_pages_abort_writes(response):
    sp = Mock()
    sp.playlist_items.return_value = response
    sp.next.return_value = None
    with pytest.raises(ValueError):
        sync.sync_playlist(sp, "list", ["spotify:track:new"])
    sp.playlist_add_items.assert_not_called()
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_preview_then_append_before_cleanup():
    sp = Mock()
    sp.playlist_items.return_value = page(["keep", "old"])
    sp.next.return_value = None
    uris = ["spotify:track:keep", "spotify:track:new", "spotify:track:new"]
    assert sync.sync_playlist(sp, "list", uris, dry_run=True) == (1, 1)
    sp.playlist_add_items.assert_not_called()
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()
    assert sync.sync_playlist(sp, "list", uris) == (1, 1)
    assert sp.mock_calls[-2:] == [
        call.playlist_add_items("list", ["spotify:track:new"]),
        call.playlist_remove_specific_occurrences_of_items(
            "list", [{"uri": "spotify:track:old", "positions": [1]}]),
    ]


def test_failed_append_never_removes_tracks():
    sp = Mock()
    sp.playlist_items.return_value = page(["old"])
    sp.next.return_value = None
    sp.playlist_add_items.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        sync.sync_playlist(sp, "list", ["spotify:track:new"])
    sp.playlist_remove_specific_occurrences_of_items.assert_not_called()


def test_delete_batches_keep_positions_valid():
    sp = Mock()
    old = datetime.now(sync.VILNIUS_TZ) - timedelta(days=10)
    rows = [(i, old, f"spotify:track:{i}") for i in range(220)]
    assert sync.remove_old(sp, rows, "list") == 220
    calls = sp.playlist_remove_specific_occurrences_of_items.call_args_list
    assert [len(c.args[1]) for c in calls] == [100, 100, 20]
    assert [track["positions"][0] for c in calls for track in c.args[1]] == list(range(219, -1, -1))


def test_dnb_limit_applies_after_new_songs():
    sp = Mock()
    sp.playlist_items.return_value = page(["a", "b", "c"])
    sp.next.return_value = None
    assert sync.sync_playlist(sp, "list", ["spotify:track:d"], max_tracks=3) == (1, 1)
    sp.playlist_remove_specific_occurrences_of_items.assert_called_once_with(
        "list", [{"uri": "spotify:track:a", "positions": [0]}]
    )


def test_artist_without_genres_does_not_cache_negative():
    sp, conn = Mock(), Mock()
    conn.execute.return_value.fetchone.return_value = None
    sp.artist.return_value = {"id": "a"}
    assert sync.is_dnb_track(sp, {"artists": [{"id": "a"}]}, conn) is None
    conn.commit.assert_not_called()
