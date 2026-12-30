"""LRT Opus → Spotify. The default command runs one scheduled sync."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import requests
import sentry_sdk
from dotenv import load_dotenv
from spotipy.exceptions import SpotifyException, SpotifyOauthError

from opus.catalog import load_overrides
from opus.feed import fetch_opus
from opus.reviews import approved
from opus.spotify import get_spotify
from opus.store import history, open_store
from opus.sync import Result, Targets, run


def demo() -> list[Result]:
    """Exercise preview, verified writes and an unchanged run without credentials."""
    from opus.demo import DEMO_NOW, DEMO_RECORDS, DemoSpotify

    with tempfile.TemporaryDirectory() as temp, open_store(Path(temp) / "demo.sqlite3") as store:
        spotify = DemoSpotify()
        return [
            run(spotify, store, Targets("main", "dnb"), DEMO_RECORDS, now=DEMO_NOW, dry_run=dry)
            for dry in (True, False, False)
        ]


def live(path: Path, cache: Path, *, dry_run: bool, allow_large: bool, retry_misses: bool) -> Result:
    targets = Targets(
        os.getenv("PLAYLIST_ID", "").strip(), os.getenv("PLAYLIST_DNB_ID", "").strip() or None
    )
    if os.getenv("SENTRY_DSN"):
        sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], data_collection={"stack_frame_variables": False})
    with open_store(path) as store:
        start = datetime.now(UTC)
        try:
            # A missing configured review DB must not silently withdraw approvals.
            review_db = os.getenv("OPUS_REVIEW_DB")
            overrides: dict[str, str | None] = {}
            if review_db:
                overrides.update(approved(Path(review_db)))
            overrides.update(load_overrides(cache / "overrides.json"))
            client = get_spotify(cache / ".token-cache")
            records = fetch_opus()
            if os.getenv("CLEAR_DNB_CACHE", "").lower() in {"1", "true", "yes"}:
                store.clear_dnb()
        except Exception as exc:
            store.record(
                Result(
                    start,
                    "preview" if dry_run else "apply",
                    0,
                    status="failed",
                    reason=type(exc).__name__,
                ).summary()
            )
            raise
        return run(
            client,
            store,
            targets,
            records,
            now=datetime.now(UTC),
            dry_run=dry_run,
            overrides=overrides,
            allow_large=allow_large,
            retry_misses=retry_misses,
        )


def describe(record: dict) -> str:
    playlist_counts = [f"{name} +{p['add']} −{p['remove']}" for name, p in record["playlists"].items()]
    parts = [
        record["started"][:19] + " UTC",
        record["status"].upper(),
        f"{record['matched']}/{record['unique']} matched",
        *playlist_counts,
        f"{sum(record['calls'].values())} Spotify calls",
        record["reason"],
    ]
    return "  ·  ".join(filter(None, parts))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--demo", action="store_true", help="Run the offline preview, apply and repeat scenario"
    )
    mode.add_argument(
        "--dry-run", action="store_true", help="Update caches and preview with no playlist writes"
    )
    mode.add_argument(
        "--history", action="store_true", help="Show the last ten runs without network access"
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable results with per-song decisions"
    )
    parser.add_argument(
        "--retry-misses", action="store_true", help="Recheck today's misses against Spotify"
    )
    parser.add_argument("--report", type=Path, help="Write an interactive HTML report")
    parser.add_argument(
        "--allow-large-removal",
        action="store_true",
        help="Allow a reviewed removal of over half a playlist",
    )
    args = parser.parse_args(argv)
    if args.history and args.report:
        parser.error("Use --report with --demo, --dry-run or a live sync")
    if (args.allow_large_removal or args.retry_misses) and (args.history or args.demo):
        parser.error("--allow-large-removal and --retry-misses are for live sync and preview only")
    if args.report and args.report.suffix.lower() != ".html":
        parser.error("Use an .html path for --report")
    if not args.demo:
        load_dotenv()
    cache = Path(os.getenv("CACHE_DIR", "/data"))
    db = Path(os.getenv("CACHE_DB") or cache / "track_cache.sqlite3")
    if args.history:
        rows = history(db)
        print(
            json.dumps(rows, ensure_ascii=False)
            if args.json
            else ("\n".join(map(describe, rows)) or "No recorded runs.")
        )
        return 0
    results = (
        demo()
        if args.demo
        else [
            live(
                db,
                cache,
                dry_run=args.dry_run,
                allow_large=args.allow_large_removal,
                retry_misses=args.retry_misses,
            )
        ]
    )
    if args.json:
        print(json.dumps([r.detail() for r in results], ensure_ascii=False))
    else:
        if args.demo:
            print("OFFLINE DEMO  ·  fictional songs and simulated playlists")
        for r in results:
            print(describe(r.summary()))
    if args.report:
        from opus.report import render

        args.report.write_text(render([r.detail() for r in results], demo=args.demo), encoding="utf-8")
    return 2 if any(r.status == "blocked" for r in results) else 0


def cli() -> int:
    logging.basicConfig(format="%(levelname)s %(message)s")
    try:
        return main()
    except Exception as exc:
        # Keep credentials, response bodies and OAuth parameters out of scheduled logs.
        if isinstance(exc, SpotifyException):
            message = f"Spotify returned HTTP {exc.http_status}"
        elif isinstance(exc, SpotifyOauthError):
            message = "Spotify authorization failed. Check the app credentials."
        elif isinstance(exc, requests.RequestException):
            message = f"Network failure ({type(exc).__name__})"
        elif isinstance(exc, (ValueError, RuntimeError)):
            message = str(exc)
        else:
            message = type(exc).__name__
        logging.error("Sync failed. %s", message)
        if sentry_sdk.is_initialized():
            sentry_sdk.capture_message(f"Opus sync failed. {message}", level="error")
        return 1


if __name__ == "__main__":
    sys.exit(cli())
