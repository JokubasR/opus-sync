"""Plan changes without network calls, then apply them to a specific Spotify revision."""

import logging
import re
import time
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Protocol


class PlaylistClient(Protocol):
    def playlist(self, playlist_id: str, *, fields: str) -> dict: ...
    def playlist_items(
        self, playlist_id: str, *, limit: int, offset: int, additional_types: list[str]
    ) -> dict: ...
    def playlist_add_items(self, playlist_id: str, items: list[str]) -> dict: ...
    def playlist_remove_specific_occurrences_of_items(
        self, playlist_id: str, items: list[dict], *, snapshot_id: str
    ) -> dict: ...


class PlaylistError(RuntimeError):
    """The playlist could not be read or changed reliably. Replan from a fresh read."""


class RevisionChanged(PlaylistError):
    """A playlist revision changed between requests."""


@dataclass(frozen=True, slots=True)
class Entry:
    position: int  # Includes gaps for episodes, local files and unavailable tracks.
    added_at: datetime | None
    uri: str


@dataclass(frozen=True, slots=True)
class Snapshot:
    playlist_id: str
    snapshot_id: str
    entries: tuple[Entry, ...]


@dataclass(frozen=True, slots=True)
class Plan:
    before: Snapshot
    additions: tuple[str, ...]
    removals: tuple[Entry, ...]

    @property
    def changed(self) -> bool:
        return bool(self.additions or self.removals)


def _track_uri(uri: object) -> bool:
    return isinstance(uri, str) and re.fullmatch(r"spotify:track:[A-Za-z0-9]+", uri) is not None


def _utc(value: datetime | None) -> datetime:
    if value is None or value.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return value.astimezone(UTC)


def plan(snapshot: Snapshot, uris: list[str], *, now: datetime, max_tracks: int | None = None) -> Plan:
    """Input is ordered by air time. Repeated songs take their most recent place."""
    if max_tracks is not None and max_tracks < 1:
        raise ValueError("max_tracks must be positive")
    if not uris:
        return Plan(snapshot, (), ())
    if not all(map(_track_uri, uris)):
        raise ValueError("Expected Spotify track URIs")

    entries = snapshot.entries
    present = {e.uri for e in entries}
    newest_first = dict.fromkeys(reversed(uris))
    dated = [e for e in entries if e.added_at is not None]
    if max_tracks is None:
        cutoff = _utc(now) - timedelta(hours=72)
        wanted = list(newest_first)
        expired = [e for e in dated if e.uri not in newest_first and _utc(e.added_at) < cutoff]
    else:
        # Undated songs occupy slots but cannot safely be aged out. Retain the newest
        # occurrence of each current request even if it is the oldest entry on Spotify.
        undated = {e.uri for e in entries if e.added_at is None}
        slots = max(0, max_tracks - (len(entries) - len(dated)))
        wanted = [uri for uri in newest_first if uri not in undated][:slots]
        dated.sort(key=lambda e: (_utc(e.added_at), e.position))
        latest = {e.uri: e for e in dated}
        protected = {latest[uri] for uri in wanted if uri in latest}
        spare = slots - len(wanted)
        candidates = [e for e in dated if e not in protected]
        expired = candidates[: max(0, len(candidates) - spare)]

    additions = tuple(uri for uri in reversed(wanted) if uri not in present)
    # A delete changes every subsequent position. Send the highest positions first.
    return Plan(snapshot, additions, tuple(sorted(expired, key=lambda e: -e.position)))


def _revision(response: dict) -> str:
    value = response.get("snapshot_id") if isinstance(response, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise PlaylistError("Missing Spotify playlist revision")
    return value


def _check_revision(sp: PlaylistClient, playlist_id: str, expected: str) -> None:
    if _revision(sp.playlist(playlist_id, fields="snapshot_id")) != expected:
        raise RevisionChanged("Playlist changed during sync. Replan from a fresh read.")


def _entry(raw: dict, position: int) -> Entry | None:
    if not isinstance(raw, dict) or not ({"item", "track"} & raw.keys()):
        raise PlaylistError("Unexpected Spotify playlist item schema")
    if raw.get("is_local"):
        return None
    # Spotify can return either field or both during migration.
    variants = [raw[k] for k in ("item", "track") if raw.get(k) is not None]
    if not variants:
        return None
    if not all(isinstance(t, dict) and isinstance(t.get("uri"), str) for t in variants):
        raise PlaylistError("Missing Spotify item URI")
    uri = variants[0]["uri"]
    if any(t["uri"] != uri for t in variants):
        raise PlaylistError("Conflicting Spotify item and track URIs")
    if uri.startswith(("spotify:episode:", "spotify:local:")) or any(
        t.get("is_local") for t in variants
    ):
        return None
    if not _track_uri(uri):
        raise PlaylistError("Unexpected Spotify track URI")
    # Remember a restricted URI to avoid repeatedly appending it. Treat it as
    # undated so it cannot be selected for cleanup.
    if any(t.get("is_playable") is False or t.get("restrictions") for t in variants):
        return Entry(position, None, uri)
    stamp = raw.get("added_at")
    try:
        added = _utc(datetime.fromisoformat(stamp)) if stamp is not None else None
    except (ValueError, TypeError) as exc:
        raise PlaylistError("Invalid Spotify added_at") from exc
    return Entry(position, added, uri)


def read_snapshot(
    sp: PlaylistClient,
    playlist_id: str,
    *,
    cached: Snapshot | None = None,
    previous_revision: str | None = None,
) -> Snapshot:
    """Reuse only an exact revision. Count every row when checking page continuity."""
    revision = _revision(sp.playlist(playlist_id, fields="snapshot_id"))
    if revision == previous_revision:
        raise RevisionChanged("Spotify still reports the pre-write revision")
    if cached and cached.playlist_id == playlist_id and cached.snapshot_id == revision:
        return cached

    entries = []
    total, offset = None, 0
    while True:
        page = sp.playlist_items(
            playlist_id, limit=50, offset=offset, additional_types=["track", "episode"]
        )
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise PlaylistError("Missing Spotify page items")
        rows = page["items"]
        count = page.get("total")
        if (
            type(count) is not int
            or count < 0
            or (total is not None and count != total)
            or type(page.get("offset")) is not int
            or page["offset"] != offset
            or len(rows) > 50
            or offset + len(rows) > count
        ):
            raise PlaylistError("Inconsistent Spotify page bounds")
        total = count
        for position, row in enumerate(rows, start=offset):
            if (entry := _entry(row, position)) is not None:
                entries.append(entry)
        offset += len(rows)
        if offset == total:
            if "next" not in page or page["next"] is not None:
                raise PlaylistError("Inconsistent Spotify final page")
            break
        if not rows or not isinstance(page.get("next"), str) or not page["next"]:
            raise PlaylistError("Incomplete Spotify playlist")
    _check_revision(sp, playlist_id, revision)
    return Snapshot(playlist_id, revision, tuple(entries))


def _verify(
    sp: PlaylistClient,
    before: Snapshot,
    acknowledged: str,
    retained: tuple[Entry, ...],
    additions: tuple[str, ...] = (),
) -> Snapshot:
    """Verify one batch by reading a complete, stable snapshot after the change."""
    expected = tuple(e.uri for e in retained) + additions
    # Playlist metadata can lag the mutation by over 30 s. Poll only the
    # revision until it advances. Bound the total sleep to 105 s per batch.
    for delay in (0, 2, 8, 20, 20, 25, 30):
        if delay:
            time.sleep(delay)
        try:
            after = read_snapshot(sp, before.playlist_id, previous_revision=before.snapshot_id)
        except RevisionChanged:
            mismatch = "no stable new revision"
            continue
        if tuple(e.uri for e in after.entries) != expected:
            mismatch = f"expected {len(expected)} tracks in order, received {len(after.entries)}"
            continue
        if after.entries[: len(retained)] != retained:
            raise PlaylistError("Spotify positions changed during update. Cleanup cancelled.")
        if after.snapshot_id != acknowledged:
            logging.getLogger(__name__).info(
                "Write and read revisions differ. Verified all %d tracks on a stable revision.",
                len(expected),
            )
        return after
    raise PlaylistError(f"Spotify playlist verification failed ({mismatch}). Replan from a fresh read.")


def apply_plan(
    sp: PlaylistClient,
    plan: Plan,
    *,
    before_append: Callable[[str, str, tuple[str, ...]], None] | None = None,
) -> Snapshot:
    """Use the verified GET revision for every following write. Never replay mutations."""
    current = plan.before
    pid = current.playlist_id
    for additions in batched(plan.additions, 100, strict=False):
        _check_revision(sp, pid, current.snapshot_id)
        if before_append:
            before_append(pid, current.snapshot_id, additions)
        receipt = _revision(sp.playlist_add_items(pid, list(additions)))
        current = _verify(sp, current, receipt, current.entries, additions)

    # Deleting high positions first keeps subsequent batches' offsets valid.
    for batch in batched(plan.removals, 100, strict=False):
        positions: dict[str, list[int]] = {}
        for entry in reversed(batch):
            positions.setdefault(entry.uri, []).append(entry.position)
        payload = [{"uri": uri, "positions": offsets} for uri, offsets in positions.items()]
        removed = sorted(e.position for e in batch)
        retained = tuple(
            Entry(e.position - bisect_left(removed, e.position), e.added_at, e.uri)
            for e in current.entries
            if e not in batch
        )
        _check_revision(sp, pid, current.snapshot_id)
        receipt = _revision(
            sp.playlist_remove_specific_occurrences_of_items(
                pid, payload, snapshot_id=current.snapshot_id
            )
        )
        current = _verify(sp, current, receipt, retained)
    return current
