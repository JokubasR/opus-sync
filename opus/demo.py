"""Reproducible, offline station feed and in-memory Spotify adapter."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

DEMO_NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)


def _play(minutes_ago: int, song: str) -> dict[str, str]:
    local = (DEMO_NOW - timedelta(minutes=minutes_ago)).astimezone(ZoneInfo("Europe/Vilnius"))
    return {"dt": local.strftime("%Y.%m.%d %H:%M"), "song": song}


DEMO_RECORDS = [
    _play(2, "Alda-Mėta - Static and Salt (2026)"),
    _play(14, "Coil Harbour / Inlet Grey - Paper Satellites"),
    _play(90, "Riverglass - Copper Lanterns"),
    _play(240, "Riverglass - Copper Lanterns"),
    _play(30 * 60, "Signal Finch - Glass Viaduct"),
    _play(36 * 60, "Polar Loom - No Catalogue Entry"),
    _play(75 * 60, "Riverglass - Juniper Receiver"),
    {"dt": "bad date", "song": "Station identification"},
]


def _uri(number: int) -> str:
    return f"spotify:track:Opus{number:018d}"


def _artist_id(number: int) -> str:
    return f"Band{number:018d}"


def _song(number: int, title: str, *artists: int) -> dict:
    names = ("Mirror Quay", "Riverglass", "Alda-Mėta", "Coil Harbour", "Inlet Grey", "Signal Finch")
    return {
        "type": "track",
        "uri": _uri(number),
        "id": _uri(number).split(":")[-1],
        "name": title,
        "artists": [{"id": _artist_id(i), "name": names[i]} for i in artists],
    }


class DemoSpotify:
    """A fresh catalogue and two playlists per instance. No network or credentials."""

    def __init__(self) -> None:
        # The first result for Glass Viaduct deliberately has the wrong artist.
        self._catalogue = [
            _song(0, "Glass Viaduct", 0),
            _song(1, "Copper Lanterns", 1),
            _song(2, "Static and Salt", 2),
            _song(3, "Paper Satellites", 3, 4),
            _song(4, "Glass Viaduct", 5),
            _song(5, "Juniper Receiver", 1),
        ]
        self._tracks = {track["uri"]: track for track in self._catalogue}
        self._tracks.update({_uri(i): _song(i, f"Archive {i}", 2) for i in range(100, 200)})
        self._lists = {
            "main": [(_uri(5), DEMO_NOW - timedelta(days=4)), (_uri(1), DEMO_NOW - timedelta(hours=4))],
            "dnb": [(_uri(i), DEMO_NOW - timedelta(hours=300 - i)) for i in range(100, 200)],
        }
        self._versions = {"main": 0, "dnb": 0}

    def search(self, q: str, type: str = "track", limit: int = 5) -> dict:
        if type != "track" or not 1 <= limit <= 10:
            raise ValueError("Invalid track search")
        hits = [t for t in self._catalogue if t["name"].casefold() in q.casefold()]
        return {"tracks": {"items": deepcopy(hits[:limit])}}

    def track(self, uri: str) -> dict:
        return deepcopy(self._tracks[uri])

    def artist(self, artist_id: str) -> dict:
        genre = {_artist_id(2): "jungle", _artist_id(4): "drum and bass"}
        return {"id": artist_id, "genres": [genre.get(artist_id, "indie")]}

    def playlist(self, playlist_id: str, fields: str = "snapshot_id") -> dict:
        return {"snapshot_id": f"{playlist_id}-{self._versions[playlist_id]}"}

    def playlist_items(
        self,
        playlist_id: str,
        limit: int = 50,
        offset: int = 0,
        additional_types: list[str] | None = None,
    ) -> dict:
        if offset < 0 or not 1 <= limit <= 50:
            raise ValueError("Invalid page")
        rows = self._lists[playlist_id]
        end = offset + limit
        return {
            "offset": offset,
            "limit": limit,
            "total": len(rows),
            "next": f"https://demo.invalid/{playlist_id}?offset={end}" if end < len(rows) else None,
            "items": [
                {"item": self.track(uri), "added_at": added.isoformat(), "is_local": False}
                for uri, added in rows[offset:end]
            ],
        }

    def playlist_add_items(self, playlist_id: str, items: list[str]) -> dict:
        if not 1 <= len(items) <= 100 or any(uri not in self._tracks for uri in items):
            raise ValueError("Invalid addition batch")
        self._lists[playlist_id].extend((uri, DEMO_NOW) for uri in items)
        self._versions[playlist_id] += 1
        return self.playlist(playlist_id)

    def playlist_remove_specific_occurrences_of_items(
        self,
        playlist_id: str,
        items: list[dict],
        snapshot_id: str,
    ) -> dict:
        if snapshot_id != self.playlist(playlist_id)["snapshot_id"]:
            raise ValueError("Stale snapshot")
        if not 1 <= len(items) <= 100 or any(not item["positions"] for item in items):
            raise ValueError("Invalid removal batch")
        rows = self._lists[playlist_id]
        positions: set[int] = set()
        for item in items:
            for pos in item["positions"]:
                if type(pos) is not int or pos in positions or not 0 <= pos < len(rows):
                    raise ValueError("Invalid track position")
                if rows[pos][0] != item["uri"]:
                    raise ValueError("Invalid track position")
                positions.add(pos)
        for pos in sorted(positions, reverse=True):
            rows.pop(pos)
        self._versions[playlist_id] += 1
        return self.playlist(playlist_id)
