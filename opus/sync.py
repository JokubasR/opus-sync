"""One run. Resolve and validate both playlist plans before the first write."""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .catalog import Catalog, Match
from .feed import window
from .playlist import Plan, RevisionChanged, apply_plan, plan, read_snapshot
from .spotify import Gateway
from .store import Store


@dataclass(frozen=True)
class Targets:
    main: str
    dnb: str | None = None

    def __post_init__(self):
        if not self.main or self.main == self.dnb:
            raise ValueError("Configure distinct main and optional DnB playlists")
        for value in (self.main, self.dnb):
            if value is not None and not re.fullmatch(r"[a-zA-Z0-9]+", value):
                raise ValueError("Use the plain Spotify playlist ID, without a URL or URI prefix")


@dataclass
class Result:
    started: datetime
    mode: str
    rows: int
    status: str = "planning"
    reason: str = ""
    unique: int = 0
    matches: list[Match] = field(default_factory=list)
    plans: dict[str, Plan] = field(default_factory=dict)
    verified: list[str] = field(default_factory=list)
    calls: Counter[str] = field(default_factory=Counter)
    elapsed_ms: int = 0

    def summary(self) -> dict:
        return {
            "started": self.started.isoformat(),
            "mode": self.mode,
            "status": self.status,
            "reason": self.reason,
            "elapsed_ms": self.elapsed_ms,
            "rows": self.rows,
            "unique": self.unique,
            "matched": sum(bool(m.uri) for m in self.matches),
            "distinct_tracks": len({m.uri for m in self.matches if m.uri}),
            "dnb": len({m.uri for m in self.matches if m.dnb}),
            "sources": dict(Counter(m.source for m in self.matches)),
            "calls": dict(self.calls),
            "verified": self.verified,
            "playlists": {
                name: {
                    "before": len(p.before.entries),
                    "add": len(p.additions),
                    "remove": len(p.removals),
                    "projected": len(p.before.entries) + len(p.additions) - len(p.removals),
                }
                for name, p in self.plans.items()
            },
        }

    def detail(self) -> dict:
        return {
            **self.summary(),
            "tracks": [
                {
                    "artist": m.play.artist,
                    "title": m.play.title,
                    "key": m.play.key,
                    "played": m.play.played_at.isoformat(),
                    "uri": m.uri,
                    "source": m.source,
                    "dnb": m.dnb,
                    "rank": m.rank,
                }
                for m in self.matches
            ],
            "changes": {
                name: {"add": list(p.additions), "remove": [e.uri for e in p.removals]}
                for name, p in self.plans.items()
            },
        }


def _guard(result: Result, *, allow_large: bool) -> str:
    matched = sum(bool(m.uri) for m in result.matches)
    if not matched:
        return "No songs matched Spotify"
    if matched * 2 < result.unique:
        return "Fewer than half the songs matched. Check the feed and catalog."
    for name, change in result.plans.items():
        count = len(change.removals)
        if not allow_large and count >= 10 and count * 2 > len(change.before.entries):
            return f"Review {name} removal of {count} tracks before using --allow-large-removal"
    return ""


def run(
    client: Any,
    store: Store,
    targets: Targets,
    records: list[dict],
    *,
    now: datetime,
    dry_run: bool,
    overrides: dict[str, str | None] | None = None,
    allow_large: bool = False,
    retry_misses: bool = False,
) -> Result:
    if now.utcoffset() is None:
        raise ValueError("An aware timestamp is required")
    now = now.astimezone(UTC)
    start = time.monotonic()
    sp = Gateway(client, store, read_only=dry_run)
    result = Result(now, "preview" if dry_run else "apply", len(records), calls=sp.calls)
    try:
        feed = window(records, now=now)
        plays = feed.plays
        result.unique = len(plays)
        if not plays or now - plays[-1].played_at > timedelta(hours=6):
            result.status, result.reason = "blocked", "LRT returned an empty or stale feed"
            return result
        if feed.valid_rows * 2 < len(records):
            result.status, result.reason = "blocked", "Fewer than half the LRT rows are usable"
            return result
        if feed.span < timedelta(hours=24):
            result.status, result.reason = "blocked", "LRT provided less than 24 hours of coverage"
            return result

        catalog = Catalog(
            sp, store, now, overrides or {}, classify=bool(targets.dnb), retry_misses=retry_misses
        )
        for play in plays:
            result.matches.append(catalog.resolve(play))
        store.checkpoint()

        for name, playlist_id, limit in [("main", targets.main, None), ("dnb", targets.dnb, 100)]:
            if not playlist_id:
                continue
            uris = [m.uri for m in result.matches if m.uri and (name == "main" or m.dnb)]
            if not uris:
                continue
            # A lost response can leave the original revision cached. Read the actual items.
            cached = None if store.has_pending_append(playlist_id) else store.snapshot(playlist_id)
            try:
                before = read_snapshot(sp, playlist_id, cached=cached)
            except RevisionChanged:
                # Discard mixed pages once, strictly before writes. An unstable second
                # read, a stale plan at write time or failed verification stops the run.
                before = read_snapshot(sp, playlist_id)
            if before is not cached:
                store.save_snapshot(before)
            result.plans[name] = plan(before, uris, now=now, max_tracks=limit)
            pending = store.unresolved(before).intersection(result.plans[name].additions)
            if pending:
                result.reason = (
                    f"Unverified {name} addition. Review before retrying: {', '.join(sorted(pending))}"
                )

        result.reason = result.reason or _guard(result, allow_large=allow_large)
        if result.reason:
            result.status = "blocked"
        elif dry_run:
            result.status = "preview"
        else:
            for name, change in result.plans.items():
                if change.changed:
                    after = apply_plan(sp, change, before_append=store.mark_append)
                    store.save_snapshot(after)
                store.clear_appends(change.before.playlist_id)
                store.checkpoint()
                result.verified.append(name)
            result.status = "applied" if any(p.changed for p in result.plans.values()) else "unchanged"
        return result
    except Exception as exc:
        # A partial sync is retried by replanning from Spotify on the next timer tick.
        result.status, result.reason = "failed", type(exc).__name__
        raise
    finally:
        result.elapsed_ms = round((time.monotonic() - start) * 1000)
        unmatched = None
        if result.mode == "apply" and result.status in ("applied", "unchanged"):
            # A cache hit describes how the lookup ran, not why the song was missed.
            reasons = store.miss_reasons(catalog.day)
            unmatched = [
                {
                    "artist": m.play.artist,
                    "title": m.play.title,
                    "played": m.play.played_at.isoformat(),
                    "source": reasons.get(m.play.key, m.source)
                    if m.source == "cached miss"
                    else m.source,
                }
                for m in reversed(result.matches)
                if not m.uri
            ]
        store.record(result.summary(), unmatched=unmatched)
