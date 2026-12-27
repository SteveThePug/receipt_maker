import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import receipt_sources
from receipt_sources import SourceError, fetch


@pytest.fixture
def server():
    """A local web server: /redirect goes to its other name, anything else answers JSON."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_port}/data")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"a": "internal"}')

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_port, hits
    httpd.shutdown()
    httpd.server_close()


def test_private_host_is_refused_without_a_request(server):
    port, hits = server

    with pytest.raises(SourceError, match="private network"):
        fetch(f"http://127.0.0.1:{port}/data")
    assert hits == []


def test_listed_host_is_read_but_not_its_redirect_elsewhere(server, monkeypatch):
    port, hits = server
    monkeypatch.setenv(receipt_sources.ALLOW_HOSTS_ENV, "example.test, 127.0.0.1")

    assert fetch(f"http://127.0.0.1:{port}/data") == b'{"a": "internal"}'
    with pytest.raises(SourceError, match="localhost is on a private network"):
        fetch(f"http://127.0.0.1:{port}/redirect")
    assert hits == ["/data", "/redirect"]


@pytest.mark.parametrize("address,public", [
    ("93.184.216.34", True), ("2606:4700::1111", True),
    ("127.0.0.1", False), ("0.0.0.0", False), ("192.168.1.1", False),  # noqa: S104
    ("169.254.169.254", False), ("100.100.1.2", False), ("::1", False), ("fd7a:115c::1", False),
    ("::ffff:127.0.0.1", False), ("fe80::1%eth0", False),
])
def test_public_addresses(address, public):
    assert receipt_sources._is_public(address) is public


def test_https_and_names_are_checked_too(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.100.1.2", 443)),
    ])

    with pytest.raises(SourceError, match="tailnet.test is on a private network"):
        fetch("https://tailnet.test/feed")
