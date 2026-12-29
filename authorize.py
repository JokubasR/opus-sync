"""One-time Spotify authorization on the sync host over a loopback SSH tunnel."""

import os
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth


def authorize():
    redirect = urlsplit(os.environ["SPOTIPY_REDIRECT_URI"])
    if (
        redirect.scheme != "http"
        or redirect.hostname != "127.0.0.1"
        or not redirect.port
        or redirect.query
        or redirect.fragment
    ):
        raise ValueError("Use a registered http://127.0.0.1:PORT/callback redirect URI")
    cache = Path(os.getenv("CACHE_DIR", "/data")) / ".token-cache"
    state = secrets.token_urlsafe(32)
    oauth = SpotifyOAuth(
        scope="playlist-modify-public",
        state=state,
        open_browser=False,
        show_dialog=True,
        requests_timeout=15,
        cache_handler=CacheFileHandler(cache_path=str(cache)),
    )
    complete = False
    exchange = Lock()

    class Callback(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *args):
            pass  # The query string contains the one-time authorization code.

        def reply(self, status, message, location=None):
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(message.encode())

        def do_GET(self):
            nonlocal complete
            url = urlsplit(self.path)
            if self.headers.get("Host") != redirect.netloc:
                return self.reply(400, "Invalid host")
            if url.path == "/start":
                return self.reply(302, "", oauth.get_authorize_url())
            params = parse_qs(url.query)
            if url.path != redirect.path or params.get("state") != [state]:
                return self.reply(400, "Invalid or expired sign-in. Please start again.")
            if not params.get("code"):
                return self.reply(400, "Spotify access declined. You can close this tab.")
            if not exchange.acquire(blocking=False):
                return self.reply(409, "Sign-in already in progress.")
            try:
                access = oauth.get_access_token(
                    code=params["code"][0], check_cache=False, as_dict=False
                )
                token = oauth.cache_handler.get_cached_token()
                if not token or not token.get("refresh_token") or token.get("access_token") != access:
                    raise RuntimeError("Could not save credentials")
            except Exception as exc:
                exchange.release()
                print("Authorization failed:", type(exc).__name__, flush=True)
                return self.reply(502, "Spotify authorization failed. Please start again.")
            complete = True
            self.reply(200, "Spotify connected to Opus sync. You can close this tab.")

    with ThreadingHTTPServer((redirect.hostname, redirect.port), Callback) as server:
        server.timeout = 1
        deadline = time.monotonic() + 900
        print(f"Open http://{redirect.netloc}/start in your browser", flush=True)
        while not complete and time.monotonic() < deadline:
            server.handle_request()
    if not complete:
        raise SystemExit("Authorization timed out")
    print("Spotify authorization saved")


if __name__ == "__main__":
    authorize()
