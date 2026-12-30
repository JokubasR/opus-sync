"""The HTTP server and worker can update one queue while sync reads approved mappings."""

import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime

import pytest

from opus import reviews

SONG = {
    "artist": "Žalia",
    "title": "Static ad Salt (Night Mix)",
    "proposed_artist": "Žalia",
    "proposed_title": "Static and Salt (Night Mix)",
    "method": "local",
    "track_artist": "Žalia",
    "track_title": "Static and Salt - Night Mix",
    "track_id": "aB" * 11,
}


@pytest.fixture
def queue(tmp_path):
    path = tmp_path / "reviews" / "test #1?.sqlite3"
    reviews.initialize(path)
    return path


def test_unavailable_queue_never_creates_db_or_silently_disables_approved_tracks(tmp_path):
    path = tmp_path / "missing.sqlite3"
    data = reviews.dashboard(path)
    assert data == {"updated": None, "ai": "waiting", "state": "waiting", "candidates": []}
    with pytest.raises(sqlite3.OperationalError):
        reviews.approved(path)
    assert not path.exists()
    path.write_bytes(b"Invalid review database")
    assert reviews.dashboard(path) == {**data, "state": "error"}
    with pytest.raises(sqlite3.DatabaseError):
        reviews.approved(path)


def test_worker_retry_and_stale_reviews_never_replace_a_decision(queue):
    assert reviews.add_candidate(queue, SONG)
    [original] = reviews.dashboard(queue)["candidates"]
    token = original["id"]
    assert re.fullmatch("[0-9a-f]{32}", token)
    assert original == {**SONG, "id": token, "version": 1, "decision": "pending"}
    assert reviews.approved(queue) == {}
    updated = {**SONG, "artist": "ŽALIA", "method": "openai", "track_id": "Z" * 22}
    assert not reviews.add_candidate(queue, updated)
    assert reviews.decision(queue, token, 1, "approved")
    assert not reviews.decision(queue, token, 1, "rejected")
    assert not reviews.decision(queue, token, 2, "approved")
    assert not reviews.decision(queue, "f" * 32, 2, "pending")
    reviews.initialize(queue)
    assert not reviews.add_candidate(queue, updated)
    before = queue.read_bytes()
    assert reviews.approved(queue) == {
        "žalia - static ad salt (night mix)": "spotify:track:" + "aB" * 11
    }
    assert reviews.dashboard(queue)["candidates"] == [
        {**original, "version": 2, "decision": "approved"}
    ]
    assert queue.read_bytes() == before and list(queue.parent.iterdir()) == [queue]
    assert reviews.decision(queue, token, 2, "pending")
    assert reviews.approved(queue) == {}
    assert reviews.decision(queue, token, 3, "rejected")
    assert not reviews.add_candidate(queue, updated)
    assert reviews.approved(queue) == {}
    assert reviews.dashboard(queue)["candidates"] == [
        {**original, "version": 4, "decision": "rejected"}
    ]


def test_concurrent_reviewers_only_one_wins(queue):
    reviews.add_candidate(queue, SONG)
    [item] = reviews.dashboard(queue)["candidates"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        votes = {
            outcome: pool.submit(reviews.decision, queue, item["id"], 1, outcome)
            for outcome in ("approved", "rejected")
        }
    [winner] = [outcome for outcome, vote in votes.items() if vote.result()]
    [final] = reviews.dashboard(queue)["candidates"]
    assert final["decision"] == winner and final["version"] == 2
    assert bool(reviews.approved(queue)) == (winner == "approved")


def test_status_is_separate_from_private_worker_data(queue):
    reviews.add_candidate(queue, SONG)
    reviews.update_status(queue, state="limited", ai="off")
    with closing(sqlite3.connect(queue)) as db:
        db.execute("ALTER TABLE candidates ADD COLUMN debug TEXT DEFAULT 'secret'")
        db.execute("CREATE TABLE cache (private_data TEXT)")
        db.execute("INSERT INTO cache VALUES ('secret')")
        db.commit()
    data = reviews.dashboard(queue)
    assert "secret" not in repr(data)
    assert data["state"] == "limited" and data["ai"] == "off"
    assert datetime.fromisoformat(data["updated"]).tzinfo == UTC
    with pytest.raises(ValueError):
        reviews.update_status(queue, state="off", ai="ready")
    with pytest.raises(ValueError):
        reviews.update_status(queue, state="ready", ai="unknown")
    assert reviews.dashboard(queue) == data


@pytest.mark.parametrize(
    "update",
    [
        {"version": 7},
        {"decision": "approved"},
        {"track_id": "spotify:track:" + "x" * 22},
        {"track_id": "a" * 21},
        {"track_id": "/" * 22},
        {"track_id": None},
        {"title": "  "},
        {"track_title": "a" * 513},
        {"proposed_artist": "A\nB"},
        {"method": "unknown"},
    ],
)
def test_invalid_candidate_rejected(queue, update):
    with pytest.raises(ValueError):
        reviews.add_candidate(queue, {**SONG, **update})
    assert reviews.dashboard(queue)["candidates"] == []


@pytest.mark.parametrize(
    ("token", "version", "vote"),
    [
        ("bad", 1, "approved"),
        ("a" * 32, 0, "approved"),
        ("a" * 32, 2**64, "approved"),
        ("a" * 32, True, "approved"),
        ("a" * 32, 1, "accept"),
    ],
)
def test_invalid_decision_rejected(queue, token, version, vote):
    with pytest.raises(ValueError):
        reviews.decision(queue, token, version, vote)


def test_approved_read_fails_closed_on_corrupt_candidate(queue):
    reviews.add_candidate(queue, SONG)
    [original] = reviews.dashboard(queue)["candidates"]
    reviews.decision(queue, original["id"], 1, "approved")
    with closing(sqlite3.connect(queue)) as db:
        db.execute("UPDATE candidates SET track_id='invalid'")
        db.commit()
    with pytest.raises(ValueError):
        reviews.approved(queue)
    assert reviews.dashboard(queue)["state"] == "error"
    assert reviews.dashboard(queue)["candidates"] == []
