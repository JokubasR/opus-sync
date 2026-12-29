import re

import pytest

from opus.demo import DemoSpotify


def test_playlist_pages_and_search_are_isolated():
    sp = DemoSpotify()
    first = sp.playlist_items("dnb")
    last = sp.playlist_items("dnb", offset=50)
    assert first["next"] and last["next"] is None
    uris = {r["item"]["uri"] for r in first["items"] + last["items"]}
    assert len(uris) == first["total"] == 100
    assert all(re.fullmatch(r"spotify:track:[A-Za-z0-9]{22}", uri) for uri in uris)

    choices = sp.search('track:"GLASS VIADUCT" artist:"Signal Finch"')["tracks"]["items"]
    assert [t["artists"][0]["name"] for t in choices] == ["Mirror Quay", "Signal Finch"]
    choices[1]["name"] = "local edit"
    assert sp.track(choices[1]["uri"])["name"] == "Glass Viaduct"
    assert sp.search("No Catalogue Entry")["tracks"]["items"] == []


def test_mutations_require_current_snapshot_and_valid_positions():
    sp = DemoSpotify()
    before = sp.playlist("main")["snapshot_id"]
    uri = sp.playlist_items("main")["items"][0]["item"]["uri"]
    with pytest.raises(ValueError, match="batch"):
        sp.playlist_add_items("main", [uri] * 101)
    assert sp.playlist("main")["snapshot_id"] == before
    revision = sp.playlist_add_items("main", [uri])["snapshot_id"]
    assert revision != before
    remove = sp.playlist_remove_specific_occurrences_of_items
    with pytest.raises(ValueError, match="Stale"):
        remove("main", [{"uri": uri, "positions": [0]}], snapshot_id=before)
    for bad in ([0, 1], [0, 0], [-1], [3], []):
        with pytest.raises(ValueError):
            remove("main", [{"uri": uri, "positions": bad}], snapshot_id=revision)
    assert sp.playlist_items("main")["total"] == 3
    after = remove("main", [{"uri": uri, "positions": [0, 2]}], snapshot_id=revision)
    assert after["snapshot_id"] != revision
    assert sp.playlist_items("main")["total"] == 1
    assert DemoSpotify().playlist_items("main")["total"] == 2
