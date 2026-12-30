"""LAN dashboard with an optional, separately hosted TLS review endpoint."""

from __future__ import annotations

import argparse
import hmac
import json
import ssl
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path
from threading import BoundedSemaphore, Lock

from . import reviews
from .dashboard_export import collect

_PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))
_ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
}
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"
)


def lan_interface(address: str) -> IPv4Interface:
    interface = IPv4Interface(address)
    if not any(interface.network.subnet_of(network) for network in _PRIVATE):
        raise ValueError("Choose a private LAN or loopback IPv4 interface and prefix")
    if interface.network.prefixlen < 31 and interface.ip in (
        interface.network.network_address,
        interface.network.broadcast_address,
    ):
        raise ValueError("Choose a host address on the LAN")
    return interface


class DashboardServer(ThreadingHTTPServer):
    """Keep the request surface small even if the web directory contains other files."""

    def __init__(
        self,
        interface: IPv4Interface,
        port: int,
        web: Path,
        database: Path,
        schedule: Path,
        *,
        review_db: Path | None = None,
        admin_port: int | None = None,
        tls: ssl.SSLContext | None = None,
        token: bytes = b"",
    ) -> None:
        if bool(token) != bool(tls) or (tls and (len(token) < 32 or not review_db)):
            raise ValueError("Review writes require HTTPS, a private token and a review database")
        self.tls = tls
        self.token = token
        self.review_db = review_db
        self.admin_url = f"https://{interface.ip}:{admin_port}/#unmatched" if admin_port else None
        self.network = interface.network
        self.database = database
        self.schedule = schedule
        self.slots = BoundedSemaphore(16)
        self.lock = Lock()
        self.expires = 0.0
        self.payload = b""
        self.assets = {}
        for route, (name, mime) in _ASSETS.items():
            path = web / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Missing or invalid web asset {name}")
            self.assets[route] = (mime, path.read_bytes())
        super().__init__((str(interface.ip), port), DashboardHandler)
        self.host = (
            str(interface.ip) if self.server_port == 80 else f"{interface.ip}:{self.server_port}"
        )
        self.origin = ("https://" if tls else "http://") + self.host

    def verify_request(self, request, client_address):
        # Never trust forwarding headers. Only direct connections on the configured LAN.
        return IPv4Address(client_address[0]) in self.network

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            if self.tls:
                # Bound handshake time without blocking accept() on idle clients.
                request.settimeout(5)
                try:
                    request = self.tls.wrap_socket(request, server_side=True)
                except OSError:
                    request.close()
                    return
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def review_data(self, data: dict) -> dict:
        assert self.review_db
        review = reviews.dashboard(self.review_db)
        current = {
            (s["artist"].lower(), s["title"].lower())
            for s in (data.get("unmatched") or {}).get("songs", [])
            if s["source"] != "ignored"
        }
        review["candidates"] = [
            c
            for c in review["candidates"]
            if c["decision"] != "pending" or (c["artist"].lower(), c["title"].lower()) in current
        ]
        return {**review, "admin": bool(self.tls), "admin_url": self.admin_url}

    def status(self) -> bytes:
        with self.lock:
            if time.monotonic() >= self.expires:
                data = collect(self.database, self.schedule)
                if self.review_db and (self.tls or self.review_db.is_file()):
                    try:
                        data["review"] = self.review_data(data)
                    except Exception:
                        data["review"] = {
                            "admin": False,
                            "admin_url": None,
                            "ai": "waiting",
                            "state": "error",
                            "updated": None,
                            "candidates": [],
                        }
                self.payload = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
                self.expires = time.monotonic() + 3
            return self.payload


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    timeout = 5

    def log_message(self, *args):
        pass  # Do not log request paths, headers or query strings.

    def _respond(self, status: int, mime: str, body: bytes) -> None:
        self.send_response_only(status)
        self.send_header("Date", self.date_time_string())
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        if status == 405:
            self.send_header("Allow", "GET, HEAD")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self._respond(405 if code == 501 else code, "text/plain", b"Request rejected")

    def do_GET(self):
        host = self.server.host
        if self.headers.get_all("Host") != [host] or self.headers.get_all("Origin") not in (
            None,
            [self.server.origin],
        ):
            return self.send_error(403)
        if self.path == "/status.json":
            try:
                body = self.server.status()
            except Exception:
                return self._respond(503, "application/json", b'{"error":"Status unavailable"}')
            return self._respond(200, "application/json", body)
        if self.path in self.server.assets:
            return self._respond(200, *self.server.assets[self.path])
        return self.send_error(404)

    do_HEAD = do_GET

    def do_POST(self):
        server = self.server
        if not server.tls or not server.review_db:
            return self.send_error(405)
        if self.path not in ("/unlock", "/decision"):
            return self.send_error(404)
        if self.headers.get_all("Host") != [server.host] or self.headers.get_all("Origin") != [
            server.origin
        ]:
            return self.send_error(403)
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), b"Bearer " + server.token):
            return self.send_error(401)
        lengths = self.headers.get_all("Content-Length", [])
        if (
            self.headers.get_all("Content-Type") != ["application/json"]
            or "Transfer-Encoding" in self.headers
            or len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdigit()
            or len(lengths[0]) > 4
            or not 1 <= int(lengths[0]) <= 512
        ):
            return self.send_error(400)
        try:
            data = json.loads(self.rfile.read(int(lengths[0])))
            if self.path == "/unlock":
                if data != {}:
                    return self.send_error(400)
            else:
                if not isinstance(data, dict) or set(data) != {"id", "version", "decision"}:
                    return self.send_error(400)
                with server.lock:
                    if data["decision"] == "approved":
                        active = server.review_data(collect(server.database, server.schedule))
                        if not any(
                            c["id"] == data["id"] and c["decision"] == "pending"
                            for c in active["candidates"]
                        ):
                            return self.send_error(409)
                    if not reviews.decision(
                        server.review_db, data["id"], data["version"], data["decision"]
                    ):
                        return self.send_error(409)
                    server.expires = 0
        except (ValueError, TypeError, RecursionError):
            return self.send_error(400)
        except Exception:
            return self.send_error(503)
        return self._respond(200, "application/json", b'{"ok":true}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True, type=lan_interface, metavar="IP/PREFIX")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--database", type=Path, default=Path("/data/track_cache.sqlite3"))
    parser.add_argument("--schedule", type=Path, default=Path("/schedule/schedule.json"))
    parser.add_argument("--web", type=Path, default=Path("/app/dashboard/web"))
    parser.add_argument("--review-db", type=Path)
    parser.add_argument("--admin-port", type=int)
    parser.add_argument("--admin-dir", type=Path)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Use a TCP port from 1 to 65535")
    tls = None
    token = b""
    if args.admin_dir:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(args.admin_dir / "cert.pem", args.admin_dir / "key.pem")
        token = (args.admin_dir / "token").read_bytes().strip()
    with DashboardServer(
        args.listen,
        args.port,
        args.web,
        args.database,
        args.schedule,
        review_db=args.review_db,
        admin_port=args.admin_port,
        tls=tls,
        token=token,
    ) as server:
        print(f"Opus dashboard listening on {server.origin}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
