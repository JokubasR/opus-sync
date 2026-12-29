from datetime import UTC, datetime, timedelta

import pytest

from opus.feed import VILNIUS_TZ, Play, parse_records

NOW = datetime(2026, 12, 29, 12, 20, tzinfo=UTC)


@pytest.mark.parametrize(
    "stamp",
    [
        "2026.12.29 14:20",
        "2026-12-29 14:20:00",
        "2026-12-29T12:20:00Z",
        "2026-12-29T13:20:00+01:00",
        NOW.timestamp(),
        int(NOW.timestamp() * 1000),
        str(int(NOW.timestamp())),
    ],
)
def test_local_and_absolute_airtimes(stamp):
    assert parse_records([{"time": stamp, "name": "Artist - Song"}], now=NOW) == [
        Play(NOW, "Artist", "Song")
    ]


def test_latest_repeat_wins_in_airtime_order_for_unsorted_rows():
    rows = [
        {"dt": "2026.12.29 14:12", "song": "Artist - Song"},
        {"dt": "2026.12.29 14:00", "song": "ARTIST-SONG(2025)"},
        {"timestamp": NOW.timestamp() - 600, "song": "Singer-Title (ft. Guest)"},
    ]
    plays = parse_records(rows, now=NOW)
    assert [p.key for p in plays] == ["singer - title", "artist - song"]
    assert plays[1] == Play(NOW - timedelta(minutes=8), "Artist", "Song")


@pytest.mark.parametrize(
    ("raw", "artist", "title"),
    [
        ("Artist - Title (feat. Guest) (2024)", "Artist", "Title"),
        ("SMADAR Omri - Smolyan (ft. Nenor) (Night mix)", "SMADAR Omri", "Smolyan (Night mix)"),
        ("Fasil-i Jazz-SEKER OGALN(2026)", "Fasil-i Jazz", "SEKER OGALN"),
        ("AUREN-1-1=1(2020)", "AUREN", "1-1=1"),
        ("ARTIST-TITLE - Radio Edit (2026)", "ARTIST", "TITLE - Radio Edit"),
        ("Alda-Mėta — Static and Salt (2026)", "Alda-Mėta", "Static and Salt"),
        ("Alda-Mėta - Static and Salt (Club Mix)", "Alda-Mėta", "Static and Salt (Club Mix)"),
        ("Alda-Mėta - Live and Let Live", "Alda-Mėta", "Live and Let Live"),
        (
            "HOT CHIP/Fay MILTON/Brian ENO - OP-40 (aut. Paulius Kilbauskas)",
            "HOT CHIP/Fay MILTON/Brian ENO",
            "OP-40",
        ),
    ],
)
def test_artist_title_split_and_tag_cleanup(raw, artist, title):
    assert parse_records([{"dt": NOW.timestamp(), "song": raw}], now=NOW) == [Play(NOW, artist, title)]


def test_malformed_and_empty_records_are_skipped():
    rows = [None, "bad format", {}, {"dt": "???", "song": "Artist-Title"}]
    rows.extend(
        {"song": "A-B", "dt": bad}
        for bad in (
            None,
            True,
            10**400,
            [],
            {},
            float("nan"),
            float("inf"),
            "2026-12-29",
        )
    )
    rows.extend(
        {"dt": NOW.timestamp(), "song": bad}
        for bad in (
            [],
            True,
            {},
            "A:B",
            "-",
            "-Song",
            "TOPS-",
            "A-(2026)",
            "Artist - (feat. Guest)",
        )
    )
    assert parse_records(rows, now=NOW) == []
    with pytest.raises(ValueError, match="timezone-aware"):
        parse_records([], now=NOW.replace(tzinfo=None))


@pytest.mark.parametrize("month, day", [(3, 30), (10, 26)])
def test_window_uses_elapsed_hours_across_clock_changes(month, day):
    now = datetime(2026, month, day, 9, tzinfo=VILNIUS_TZ)
    rows = [
        {"dt": now.timestamp() - age, "song": f"A-{age}"}
        for age in (
            72 * 3600 + 1,
            72 * 3600,
            0,
            -1,
        )
    ]
    assert [p.title for p in parse_records(rows, now=now)] == ["259200", "0"]


def test_nonexistent_spring_wall_time_is_rejected():
    now = datetime(2026, 3, 29, 10, tzinfo=UTC)
    assert parse_records([{"dt": "2026.03.29 03:15", "song": "A-B"}], now=now) == []


def test_autumn_repeat_hour_accepts_both_iso_offsets_and_keeps_later_instant():
    now = datetime(2026, 10, 25, 10, tzinfo=UTC)
    rows = [{"dt": f"2026-10-25T03:15:00+0{offset}:00", "song": "A-B"} for offset in (2, 3)]
    assert parse_records(rows, now=now) == [Play(now.replace(hour=1, minute=15), "A", "B")]
