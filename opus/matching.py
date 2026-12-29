"""Generate bounded Spotify searches, then check recording identity locally."""

import re
import unicodedata

from .feed import Play

_COLLAB = re.compile(r"[,/]|(?:\s+(?:and|&|vs\.?|feat\.?|ft\.?|x)\s+)", re.IGNORECASE)
_FEAT = re.compile(r"[(\[]\s*(?:feat(?:uring)?|ft)\.?\s+[^)\]]+[)\]]", re.IGNORECASE)
_REMASTER = re.compile(r"\s+(?:\d{4} )?remaster(?:ed)?(?: \d{4})?$")
_CHARACTERS = str.maketrans(
    {
        "ø": "o",
        "ł": "l",
        "æ": "ae",
        "œ": "oe",
        "ð": "d",
        "&": " and ",
        "'": None,
        "’": None,
        "_": " ",
    }
)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold().translate(_CHARACTERS))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"\w+", text))


def _artist(artist: str) -> str:
    return re.sub(r"\bGandG\b", "G&G", artist, flags=re.IGNORECASE)


def _lead(artist: str) -> str:
    return _COLLAB.split(artist, 1)[0].strip()


def queries(play: Play) -> list[str]:
    """Full credits, lead artist, then plain words. Stop searching on a verified hit."""
    artist = _artist(play.artist)
    title = play.title
    lead = _lead(artist)

    # Embedded quotes in the broadcast name must not end a Spotify field filter.
    def field(text: str) -> str:
        return " ".join(text.replace('"', " ").replace("\\", " ").split())

    exact = [f'track:"{field(title)}" artist:"{field(a)}"' for a in (artist, lead)]
    # Relax a version suffix only for discovery. The candidate must still match it.
    base = re.split(r"\s*[(\[]|\s+[-–—]\s+", title, maxsplit=1)[0] or title
    plain = f"{_normalize(lead)} {_normalize(base)}"[:250].strip()
    return list(dict.fromkeys(q for q in [*exact, plain] if q and len(q) <= 250))


def _title_score(wanted: str, candidate: str) -> int:
    if not wanted or not candidate:
        return 0
    if candidate == wanted:
        return 4
    if candidate.replace(" ", "") == wanted.replace(" ", ""):
        return 3
    if _REMASTER.sub("", candidate) == wanted:
        return 2
    # Admit a single adjacent transposition in a long title (WAHT vs WHAT).
    # Substrings and generic edit-distance matches can silently swap versions.
    if len(wanted) == len(candidate) >= 12:
        changes = [i for i, (a, b) in enumerate(zip(wanted, candidate, strict=True)) if a != b]
        if len(changes) == 2:
            i, j = changes
            if (
                j == i + 1
                and wanted[i : j + 1].isalpha()
                and wanted[i : j + 1] == candidate[i : j + 1][::-1]
            ):
                return 1
    return 0


def _artist_score(artist: str, collaborators: list[str], names: list[str]) -> int:
    if not names or not artist:
        return 0
    if artist == names[0] or collaborators == names:
        return 4
    if len(collaborators) > 1 and set(collaborators).issubset(names):
        return 3
    if artist.replace(" ", "") == names[0].replace(" ", ""):
        return 3
    if len(artist.split()) == 2 and artist.split() == names[0].split()[::-1]:
        return 2  # Some Opus credits are surname first.
    if len(collaborators) > 1 and collaborators[0] == names[0]:
        return 1
    return 0


def choose(play: Play, items: list[dict]) -> dict | None:
    """Rank verified matches. Preserve Spotify's order for otherwise equal releases."""
    artist = _artist(play.artist)
    full = _normalize(artist)
    collaborators = [_normalize(part) for part in _COLLAB.split(artist)]
    title = _normalize(play.title)
    best = None
    best_score = (0, 0)
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("is_playable") is False
            or item.get("is_local")
            or item.get("restrictions")
        ):
            continue
        if not isinstance(item.get("uri"), str) or not re.fullmatch(
            r"spotify:track:[A-Za-z0-9]+", item["uri"]
        ):
            continue
        if not isinstance(item.get("name"), str) or not isinstance(item.get("artists"), list):
            continue
        if not all(isinstance(a, dict) and isinstance(a.get("name"), str) for a in item["artists"]):
            continue
        names = [_normalize(a["name"]) for a in item["artists"]]
        credit = _artist_score(full, collaborators, names)
        song = _title_score(title, _normalize(_FEAT.sub("", item["name"])))
        if song and credit and (song, credit) > best_score:
            best, best_score = item, (song, credit)
    return best
