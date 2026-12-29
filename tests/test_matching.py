from datetime import UTC, datetime

import pytest

from opus.feed import Play
from opus.matching import choose, queries

NOW = datetime(2026, 12, 29, tzinfo=UTC)


def track(title, *artists, **changes):
    return {
        "name": title,
        "artists": [{"name": a} for a in artists],
        "uri": "spotify:track:abc",
        **changes,
    }


def test_literal_and_artist_alias_and_quotes_in_field_search():
    play = Play(NOW, 'GandG Sindikatas/Lee "Scratch" Perry', "Up and Down")
    assert queries(play) == [
        'track:"Up and Down" artist:"G&G Sindikatas/Lee Scratch Perry"',
        'track:"Up and Down" artist:"G&G Sindikatas"',
        "g and g sindikatas up and down",
    ]
    assert choose(play, [track("Up & Down", "G&G Sindikatas")])


@pytest.mark.parametrize("joiner", [" / ", ", ", " and ", " Vs ", " vs. ", " & ", " ft. "])
def test_lead_artist_search_and_preference_for_complete_credit(joiner):
    play = Play(NOW, f"Band One{joiner}Band Two", "Song")
    assert queries(play)[1] == 'track:"Song" artist:"Band One"'
    lead = track("Song", "Band One")
    both = track("Song", "Band One", "Band Two")
    assert choose(play, [lead]) == lead
    assert choose(play, [lead, both]) == both


def test_queries_are_bounded_and_distinct():
    for play in (Play(NOW, "A", "B"), Play(NOW, "a" * 500, "b" * 500)):
        result = queries(play)
        assert 1 <= len(result) == len(set(result)) <= 3
        assert all(len(q) <= 250 for q in result)


def test_wrong_first_hit_is_rejected_and_original_beats_remaster():
    play = Play(NOW, "Dėmė", "Beyond and Back")
    wrong = track("Beyond and Back", "Echo Club")
    remaster = track("Beyond & Back - 2025 Remaster", "Deme")
    exact = track("Beyond and Back (feat. Friend)", "DEME", "Friend")
    assert choose(play, [wrong]) is None
    assert choose(play, [wrong, remaster]) == remaster
    assert choose(play, [wrong, remaster, exact]) == exact


@pytest.mark.parametrize(
    "candidate",
    [
        "Beyond and Back (Remix)",
        "Beyond and Back - Live",
        "Beyond and Back [Acoustic]",
        "Beyond and Back (Cover)",
        "Beyond and Back Too",
        "Beyond and Back - Radio Edit",
        "Beyond and Back - Instrumental",
        "Beyond and Back (Karaoke Version)",
    ],
)
def test_different_recordings_are_rejected(candidate):
    assert choose(Play(NOW, "Band", "Beyond and Back"), [track(candidate, "Band")]) is None


def test_remix_credits_must_match_even_after_discovery_fallback():
    play = Play(NOW, "FEVER RAY", "WAHT THEY CALL US (AME REMIX)")
    assert queries(play)[-1] == "fever ray waht they call us"
    original = track("What They Call Us", "Fever Ray")
    wrong = track("What They Call Us - Another Remix", "Fever Ray")
    right = track("What They Call Us - Âme Remix", "Fever Ray", "Âme")
    assert choose(play, [original, wrong]) is None
    assert choose(play, [original, wrong, right]) == right


def test_surname_first_and_diacritics():
    play = Play(NOW, "SMADAR Omri", "Smolyan (Night mix)")
    assert choose(play, [track("Smolyan - Night Mix", "Omri Smadar")])
    assert choose(Play(NOW, "SIGUR ROS", "SAEGLOPUR"), [track("Sæglópur", "Sigur Rós")])


def test_invalid_and_unplayable_candidates_are_ignored():
    play = Play(NOW, "A", "B")
    assert (
        choose(
            play,
            [
                None,
                {},
                track("B", "A", uri=None),
                track("B", "A", uri="spotify:episode:1"),
                track("B", "A", is_playable=False),
                track("B", "A", restrictions={"reason": "market"}),
                track("B", "A", is_local=True),
                track("B", "A", artists=None),
                track("B", "A", name=None),
            ],
        )
        is None
    )
