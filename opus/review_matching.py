"""Conservative suggestions for human review, separate from automatic playlist matching."""

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace

from .feed import Play
from .matching import _COLLAB, _FEAT, _artist, _lead, _normalize

_VERSION = re.compile(
    r"\b(?:live|remix|mix|edit|original|radio|rework|remaster(?:ed)?|acoustic|demo|"
    r"instrumental|cover|karaoke|dub|extended|version|session|mono|stereo)\b"
)


def _credit(artist: str) -> str:
    return " ".join(_normalize(part) for part in _COLLAB.split(_artist(artist))).strip()


def _near(a: str, b: str) -> bool:
    """Allow a spacing fix, a single letter or a transposition. Never change a number."""
    if min(len(a), len(b)) < 6 or abs(len(a) - len(b)) > 1:
        return False
    if a.replace(" ", "") == b.replace(" ", ""):
        return True
    if len(a) < len(b):
        a, b = b, a
    i = next((i for i in range(len(b)) if a[i] != b[i]), len(b))
    if len(a) > len(b):
        return a[i].isalpha() and a[i + 1 :] == b[i:]
    if not (a[i].isalpha() and b[i].isalpha()):
        return False
    return a[i + 1 :] == b[i + 1 :] or (
        a[i : i + 2].isalpha() and a[i : i + 2] == b[i : i + 2][::-1] and a[i + 2 :] == b[i + 2 :]
    )


def plausible(original: Play, proposed: Play) -> bool:
    """Require one unchanged field and retain all version markers."""
    artist, title = _credit(original.artist), _normalize(original.title)
    other, song = _credit(proposed.artist), _normalize(proposed.title)
    if not all((artist, title, other, song)):
        return False
    if title == song:
        return artist == other or _near(artist, other)
    # A one-letter change to the remixer's name can identify a different recording.
    parts = re.split(r"\s*[(\[]|\s+[-–—]\s+", original.title, maxsplit=1)
    if len(parts) == 2:
        version = _normalize(parts[1])
        if re.search(r"\b(remix|mix|edit|rework|dub)\b", version) and not song.endswith(" " + version):
            return False
    return artist == other and _VERSION.findall(title) == _VERSION.findall(song) and _near(title, song)


class History:
    """Index previous LRT credits once per review pass. Never reuse their Spotify IDs."""

    def __init__(self, keys: Iterable[str]):
        self.titles: dict[str, dict[str, str]] = defaultdict(dict)
        self.artists: dict[str, dict[str, str]] = defaultdict(dict)
        self.names: dict[str, str] = {}
        self.lengths: dict[int, set[str]] = defaultdict(set)
        for key in keys:
            artist, _, title = key.partition(" - ")
            a, t = _credit(artist), _normalize(title)
            if a and t:
                self.titles[a][t] = title
                self.artists[t][a] = artist
                self.names[a] = artist
                self.lengths[len(a)].add(a)

    def suggestions(self, play: Play) -> list[Play]:
        a, t = _credit(play.artist), _normalize(play.title)
        known = [
            replace(play, title=title)
            for other, title in self.titles.get(a, {}).items()
            if other != t and _near(t, other)
        ]
        if a not in self.names:
            known.extend(
                replace(play, artist=artist)
                for other, artist in self.artists.get(t, {}).items()
                if _near(a, other)
            )
        if known:
            return [p for p in known if plausible(play, p)][:2]
        if a in self.names or len(a) < 6:
            return []

        # Without title evidence require exactly one plausible spelling in the station archive.
        options = {
            self.names[name]
            for size in (len(a) - 1, len(a), len(a) + 1)
            for name in self.lengths.get(size, set())
            if _near(a, name)
        }
        for i in range(3, len(a) - 2):
            if a[:i] in self.names and a[i:] in self.names:
                options.add(f"{self.names[a[:i]]}/{self.names[a[i:]]}")
        return [replace(play, artist=options.pop())] if len(options) == 1 else []


def fallback_query(play: Play) -> str:
    """Leave a possibly mistyped first word out of discovery. Verify the full version later."""
    lead = _normalize(_lead(_artist(play.artist)))
    base = re.split(r"\s*[(\[]|\s+[-–—]\s+", play.title, maxsplit=1)[0]
    words = [w for w in _normalize(base).split() if w not in {"the", "a", "and", "of", "in"}]
    return f"{lead} {max(words[1:], key=len, default='')}"[:250].strip()


def _candidate(item: dict) -> tuple[list[str], str] | None:
    if not isinstance(item, dict) or item.get("type", "track") != "track":
        return None
    if item.get("is_playable") is False or item.get("is_local") or item.get("restrictions"):
        return None
    uri, title, artists = item.get("uri"), item.get("name"), item.get("artists")
    if not isinstance(uri, str) or not re.fullmatch(r"spotify:track:[A-Za-z0-9]{22}", uri):
        return None
    if item.get("id", uri[-22:]) != uri[-22:] or not isinstance(title, str):
        return None
    if not isinstance(artists, list) or not artists:
        return None
    names = []
    for artist in artists:
        if not isinstance(artist, dict):
            return None
        name = artist.get("name")
        if not isinstance(name, str) or not _normalize(name):
            return None
        names.append(name)
    if any(_VERSION.search(_normalize(feature)) for feature in _FEAT.findall(title)):
        return None
    return names, _FEAT.sub("", title).strip()


def _credited(artist: str, names: list[str]) -> bool:
    expected = _artist(artist)
    credits = {_normalize(part) for part in _COLLAB.split(expected)}
    actual = [_normalize(n) for n in names]
    return _normalize(expected) == actual[0] or (actual[0] in credits and credits.issubset(actual))


def verify(original: Play, proposed: Play, items: list[dict]) -> dict | None:
    """Return one playable recording with all proposed credits and the exact normalized title."""
    if not plausible(original, proposed):
        return None
    matches = {}
    title = _normalize(proposed.title)
    for item in items:
        candidate = _candidate(item)
        if candidate:
            names, song = candidate
            if _normalize(song) == title and _credited(proposed.artist, names):
                matches[item["uri"]] = item
    return next(iter(matches.values())) if len(matches) == 1 else None


def near_candidate(play: Play, items: list[dict]) -> tuple[Play, dict] | None:
    """Use Spotify spelling only for local review. Never pass it to the language model."""
    matches = {}
    for item in items:
        candidate = _candidate(item)
        if not candidate:
            continue
        names, title = candidate
        if _credited(play.artist, names):
            proposal = replace(play, title=title)
        elif _normalize(play.title) == _normalize(title):
            proposal = replace(play, artist=names[0])
            if not plausible(play, proposal):
                proposal = replace(play, artist="/".join(names))
        else:
            continue
        if verify(play, proposal, [item]):
            matches[item["uri"]] = (proposal, item)
    return next(iter(matches.values())) if len(matches) == 1 else None
