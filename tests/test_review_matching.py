from datetime import UTC, datetime

import pytest

from opus.feed import Play
from opus.review_matching import History, fallback_query, near_candidate, plausible, verify

NOW = datetime(2026, 12, 30, tzinfo=UTC)
ORIGINAL = Play(NOW, "FEVER RAY", "WAHT THEY CALL US (AME REMIX)")
PROPOSAL = Play(NOW, "FEVER RAY", "WHAT THEY CALL US (AME REMIX)")


def track(title="What They Call Us - Âme Remix", *artists, **updates):
    return {
        "name": title,
        "artists": [{"name": a} for a in (artists or ("Fever Ray", "Âme"))],
        "uri": "spotify:track:" + "A" * 22,
        **updates,
    }


def test_discovery_avoids_misspelling_but_still_checks_version():
    assert fallback_query(ORIGINAL) == "fever ray they"
    original, other, right = (
        track("What They Call Us"),
        track("What They Call Us - Other Remix"),
        track(),
    )
    assert verify(ORIGINAL, PROPOSAL, [original, other, right]) == right
    assert verify(ORIGINAL, ORIGINAL, [right]) is None
    suggestion, item = near_candidate(ORIGINAL, [original, other, right])
    assert suggestion.title == right["name"] and verify(ORIGINAL, suggestion, [right]) is item
    assert len(fallback_query(Play(NOW, "a" * 350, "b" * 350))) <= 250


def test_history_prefers_an_existing_credit_and_preserves_play_time():
    history = History(["Animatik - Downtown Waves", "London Elektricity - Other", "Other - Downtown"])
    assert history.suggestions(Play(NOW, "ANIMATIK", "DOWTOWN WAVES")) == [
        Play(NOW, "ANIMATIK", "Downtown Waves")
    ]
    assert history.suggestions(Play(NOW, "London Electricity", "Time To Think")) == [
        Play(NOW, "London Elektricity", "Time To Think")
    ]
    assert history.suggestions(Play(NOW, "Animatik", "Downtown Waves")) == []


def test_history_resists_ambiguous_names_and_handles_glued_credits():
    history = History(["One Name - Song", "One Fame - Song", "Carlita - One", "Julietta - Two"])
    assert history.suggestions(Play(NOW, "One Game", "New Song")) == []
    assert history.suggestions(Play(NOW, "One Name", "New Song")) == []
    assert history.suggestions(Play(NOW, "CARLITAJULIETTA", "Little Things")) == [
        Play(NOW, "Carlita/Julietta", "Little Things")
    ]


@pytest.mark.parametrize(
    ("artist", "title", "proposed_artist", "proposed_title"),
    [
        ("Animatik", "Dowtown Waves", "Animatik", "Downtown Waves"),
        ("John Maus", "Disppears", "John Maus", "Disappears"),
        ("Glitterer", "Little Backwards Glance", "Glitterer", "Little Backward Glance"),
        ("Lawrence Guy", "Yeh Good, You?", "Laurence Guy", "Yeh Good, You?"),
        ("Sonido Gallo Nefro", "Bocanegra", "Sonido Gallo Negro", "Bocanegra"),
        ("CarlitaJulietta", "Little Things", "Carlita/Julietta", "Little Things"),
        ("DJ Yoda/Blu", "Hello Luie", "DJ Yoda/Blu", "Hello Louie"),
    ],
)
def test_verified_one_field_corrections(artist, title, proposed_artist, proposed_title):
    source = Play(NOW, artist, title)
    proposal = Play(NOW, proposed_artist, proposed_title)
    item = track(proposed_title, *proposed_artist.split("/"))
    assert verify(source, proposal, [item]) == item
    assert near_candidate(source, [item]) == (proposal, item)


@pytest.mark.parametrize(
    ("artist", "title", "proposed_artist", "proposed_title"),
    [
        ("Singer", "Songs", "Singer", "Song"),
        ("Singer", "Sunset Live", "Singer", "Sunset Love"),
        ("Singer", "Sunset 1999", "Singer", "Sunset 1998"),
        ("Singer", "Sunset (Edit)", "Singer", "Sunset"),
        ("Singer", "Sunset (Live)", "Singer", "Sunset (Live Edit)"),
        ("Singer", "Live at A", "Singer", "Live B"),
        ("Singer", "Sunset (Night Remix)", "Singer", "Sunset (Night Mix)"),
        ("Singer", "Sunset (Day Remix)", "Singer", "Sunset (Ray Remix)"),
        ("Singer", "Sunset (Live)", "Ringer", "Sunsets (Live)"),
        ("Singer", "Sunset", "Completely unrelated", "Sunset"),
        ("Singer", "Sunset", "Singer", "Completely unrelated"),
        ("Singer/Partner", "Sunset", "Singer", "Sunset"),
        ("Singer", "Sunset", "Singer", ""),
    ],
)
def test_unrelated_or_changed_recording_rejected(artist, title, proposed_artist, proposed_title):
    source = Play(NOW, artist, title)
    proposal = Play(NOW, proposed_artist, proposed_title)
    assert not plausible(source, proposal)
    assert verify(source, proposal, [track(proposed_title, proposed_artist)]) is None


def test_complete_artist_and_lead_required():
    play = Play(NOW, "DJ Yoda/Blu", "Hello Louie")
    assert verify(play, play, [track("Hello Louie", "DJ Yoda")]) is None
    assert verify(play, play, [track("Hello Louie", "Other Band", "Blu", "DJ Yoda")]) is None
    right = track("Hello Louie", "Blu", "DJ Yoda")
    assert verify(play, play, [right]) is right


def test_duplicate_ids_do_not_count_as_ambiguity():
    item = track()
    assert verify(ORIGINAL, PROPOSAL, [item, item]) is item
    other = track(uri="spotify:track:" + "B" * 22)
    assert verify(ORIGINAL, PROPOSAL, [item, other]) is None
    assert near_candidate(ORIGINAL, [item, other]) is None


def test_unusable_tracks_do_not_produce_suggestions():
    invalid = [
        None,
        {},
        track(type="episode"),
        track(name=None),
        track(artists=[None]),
        track(artists=[{"name": ""}]),
        track(is_playable=False),
        track(restrictions={"reason": "market"}),
        track(is_local=True),
        track(uri="spotify:track:short"),
        track(id="B" * 22),
    ]
    assert verify(ORIGINAL, PROPOSAL, invalid) is None
    assert near_candidate(ORIGINAL, invalid) is None
