"""Read-only, same-origin HTTP endpoint for the Opus LAN dashboard."""

from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path
from threading import BoundedSemaphore, Lock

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
        self, interface: IPv4Interface, port: int, web: Path, database: Path, schedule: Path
    ) -> None:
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
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def status(self) -> bytes:
        with self.lock:
            if time.monotonic() >= self.expires:
                data = collect(self.database, self.schedule)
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
            [f"http://{host}"],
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True, type=lan_interface, metavar="IP/PREFIX")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--database", type=Path, default=Path("/data/track_cache.sqlite3"))
    parser.add_argument("--schedule", type=Path, default=Path("/schedule/schedule.json"))
    parser.add_argument("--web", type=Path, default=Path("/app/dashboard/web"))
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Use a TCP port from 1 to 65535")
    with DashboardServer(args.listen, args.port, args.web, args.database, args.schedule) as server:
        print(f"Opus dashboard listening on http://{server.host}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
