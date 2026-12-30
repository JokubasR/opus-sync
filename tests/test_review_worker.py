"""Use real review stores and simulated network endpoints. Never load a live credential."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

import pytest
import requests
from spotipy.exceptions import SpotifyException

from opus import review_worker as worker
from opus import reviews
from opus.demo import DEMO_NOW, DEMO_RECORDS, DemoSpotify
from opus.feed import Play
from opus.review_matching import History
from opus.store import open_store
from opus.sync import Targets, run

STAMP = int(DEMO_NOW.timestamp())
ORIGINAL = Play(DEMO_NOW, "Mirror Quay", "Glass Viadct")
FIX = replace(ORIGINAL, title="Glass Viaduct")
OTHER = Play(DEMO_NOW, "Polar Loom", "No Catalogue Entry")
TRACK = DemoSpotify().track("spotify:track:Opus000000000000000000")


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("External request"))
    path = tmp_path / "reviews.sqlite3"
    reviews.initialize(path)
    return path


def process(queue, search, plays=(ORIGINAL,), *, keys=(), now=STAMP, api_key="test-key", limit=20):
    # Each invocation uses a fresh connection, just like separate scheduled processes.
    with closing(sqlite3.connect(queue)) as db:
        return worker.process(
            queue, db, list(plays), History(keys), search, api_key=api_key, now=now, limit=limit
        )


@pytest.mark.parametrize(
    ("play", "keys", "method"),
    [(ORIGINAL, [FIX.key], "history"), (ORIGINAL, [], "local"), (FIX, [], "search")],
)
def test_local_hits_need_no_ai_and_never_resurrect_rejected_candidates(queue, play, keys, method):
    search = Mock(return_value=[TRACK])
    assert process(queue, search, [play], keys=keys) == ("ready", "ready")
    [item] = reviews.dashboard(queue)["candidates"]
    assert item["method"] == method and item["decision"] == "pending"
    assert item["title"] == play.title and item["track_id"] == TRACK["id"]
    assert not reviews.approved(queue)
    assert reviews.decision(queue, item["id"], 1, "rejected")
    search.reset_mock()
    process(queue, search, [play], keys=keys, now=STAMP + 60 * worker.DAY)
    search.assert_not_called()
    [saved] = reviews.dashboard(queue)["candidates"]
    assert saved["decision"] == "rejected"


def test_enabling_ai_after_local_miss_only_sends_station_credit_and_verifies_locally(
    queue, monkeypatch
):
    noise = {**TRACK, "name": "Private unrelated Spotify title"}
    search = Mock(side_effect=lambda q: [TRACK] if FIX.title in q else [noise])
    suggest = Mock(return_value={ORIGINAL.key: FIX})
    monkeypatch.setattr(worker.review_ai, "suggest", suggest)
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    assert process(queue, search, api_key="") == ("ready", "off")
    assert search.called and not suggest.called
    assert not reviews.dashboard(queue)["candidates"]
    assert process(queue, search, now=STAMP + 60) == ("ready", "ready")
    suggest.assert_called_once_with([ORIGINAL], "test-key", "test-model")
    [candidate] = reviews.dashboard(queue)["candidates"]
    assert candidate["method"] == "openai" and candidate["proposed_title"] == FIX.title
    assert candidate["track_id"] == TRACK["id"] and not reviews.approved(queue)
    search.reset_mock()
    process(queue, search, now=STAMP + 120)
    assert not search.called and suggest.call_count == 1


def test_ai_only_correction_survives_interrupted_spotify_verification(queue, monkeypatch):
    process(queue, Mock(return_value=[]), api_key="")
    suggest = Mock(return_value={ORIGINAL.key: FIX})
    monkeypatch.setattr(worker.review_ai, "suggest", suggest)
    with pytest.raises(worker.Paused):
        process(queue, Mock(side_effect=worker.Paused), now=STAMP + 60)
    process(queue, lambda q: [TRACK] if FIX.title in q else [], now=STAMP + 120)
    assert suggest.call_count == 1
    [item] = reviews.dashboard(queue)["candidates"]
    assert item["method"] == "openai" and item["decision"] == "pending"


def test_unverified_and_empty_answers_are_cached_but_never_approved(queue, monkeypatch):
    search = Mock(return_value=[{**TRACK, "name": "Glass Viaduct - Live"}])
    suggest = Mock(return_value={ORIGINAL.key: FIX})
    monkeypatch.setattr(worker.review_ai, "suggest", suggest)
    for day in (0, 1, 8, 16, 24):
        process(queue, search, [ORIGINAL, OTHER], now=STAMP + day * worker.DAY)
    assert suggest.call_count == 1
    assert sum(FIX.title in call.args[0] for call in search.call_args_list) >= 2
    assert not reviews.dashboard(queue)["candidates"]
    process(queue, search, [ORIGINAL, OTHER], now=STAMP + 32 * worker.DAY)
    assert suggest.call_count == 2


def test_model_failures_back_off_count_against_budget_and_do_not_block_new_local_work(
    queue, monkeypatch, capsys
):
    monkeypatch.setattr(worker, "MAX_REQUESTS", 1)
    suggest = Mock(side_effect=[requests.Timeout("private-token"), {}])
    monkeypatch.setattr(worker.review_ai, "suggest", suggest)
    search = Mock(return_value=[])
    assert process(queue, search) == ("ready", "error")
    assert process(queue, search, now=STAMP + 30) == ("ready", "error")
    assert process(queue, search, now=STAMP + 4000) == ("ready", "limited")
    assert suggest.call_count == 1
    search.return_value = [TRACK]
    state, _ = process(queue, search, [ORIGINAL, FIX], now=STAMP + 4100, limit=1)
    assert state == "limited"
    [fresh] = reviews.dashboard(queue)["candidates"]
    assert fresh["title"] == FIX.title
    assert process(queue, search, now=STAMP + worker.DAY) == ("ready", "ready")
    assert suggest.call_count == 2
    assert "private-token" not in repr(capsys.readouterr())


def test_ai_only_retries_do_not_postpone_weekly_local_search(queue, monkeypatch):
    suggest = Mock(side_effect=requests.Timeout())
    monkeypatch.setattr(worker.review_ai, "suggest", suggest)
    search = Mock(return_value=[])
    process(queue, search)
    search.reset_mock()
    for day in (1, 3, 6):
        process(queue, search, now=STAMP + day * worker.DAY)
    assert not search.called and suggest.call_count == 4
    search.return_value = [TRACK]
    process(queue, search, now=STAMP + 7 * worker.DAY)
    [item] = reviews.dashboard(queue)["candidates"]
    assert item["method"] == "local" and suggest.call_count == 4


def test_unprintable_spotify_credit_cannot_block_remaining_suggestions(queue):
    def search(query):
        return [
            TRACK
            if "polar" not in query.lower()
            else {**TRACK, "name": OTHER.title + "\u200b", "artists": [{"name": OTHER.artist}]}
        ]

    process(queue, search, [OTHER, ORIGINAL], api_key="")
    [item] = reviews.dashboard(queue)["candidates"]
    assert item["title"] == ORIGINAL.title


def test_song_limit_and_model_batch_size(queue, monkeypatch):
    batch = worker.review_ai.BATCH
    plays = [replace(OTHER, title=f"Missing song {i}") for i in range(batch + 2)]
    suggest = Mock(return_value={})
    monkeypatch.setattr(worker.review_ai, "suggest", suggest)
    search = Mock(return_value=[])
    assert process(queue, search, plays, limit=batch + 1)[0] == "limited"
    assert process(queue, search, plays, now=STAMP + 1)[0] == "ready"
    assert [call.args[0] for call in suggest.call_args_list] == [
        plays[:batch],
        plays[batch : batch + 1],
        plays[-1:],
    ]


@pytest.fixture
def source(tmp_path, monkeypatch):
    folder = tmp_path / "source"
    with open_store(folder / "track_cache.sqlite3") as store:
        run(
            DemoSpotify(),
            store,
            Targets("main"),
            DEMO_RECORDS,
            now=DEMO_NOW,
            dry_run=False,
            overrides={"riverglass - copper lanterns": None},
        )
    (folder / ".token-cache").write_text(
        json.dumps({"access_token": "fake", "expires_at": STAMP + 3600})
    )
    client = Mock(spec=["search"])
    client.search.return_value = {"tracks": {"items": []}}
    monkeypatch.setattr(worker.spotipy, "Spotify", lambda **kwargs: client)
    clock = Mock()
    clock.time.return_value = STAMP
    monkeypatch.setattr(worker, "time", clock)
    return folder, client.search, clock


def test_spotify_cooldown_survives_restarts_and_does_not_change_source(queue, source):
    folder, search, clock = source
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    search.side_effect = SpotifyException(429, 0, "limited", headers={"Retry-After": "120"})
    worker.run(queue, folder)
    assert reviews.dashboard(queue)["state"] == "limited"
    search.side_effect = None
    clock.time.return_value = STAMP + 120
    worker.run(queue, folder)
    assert search.call_count == 1
    clock.time.return_value = STAMP + 121
    worker.run(queue, folder)
    assert reviews.dashboard(queue)["state"] == "ready"
    assert search.call_count > 1
    assert all("polar loom" in call.kwargs["q"].lower() for call in search.call_args_list)
    assert before == {p.name: p.read_bytes() for p in folder.iterdir()}


def test_expiring_token_and_sync_cooldown_skip_both_providers(queue, source, monkeypatch):
    folder, search, clock = source
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    clock.time.return_value = STAMP + 3590
    worker.run(queue, folder)
    assert reviews.dashboard(queue)["state"] == "waiting"
    with open_store(folder / "track_cache.sqlite3") as store:
        store.pause("spotify", 4102444800)
    clock.time.return_value = STAMP
    worker.run(queue, folder)
    assert reviews.dashboard(queue)["state"] == "limited"
    search.assert_not_called()
