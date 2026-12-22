"""Tests for the crawler's downloader (src/safe_fetch.py).

These use a real HTTP server on 127.0.0.1, because the point is what happens
when the socket is opened.
"""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import safe_fetch
from safe_fetch import BlockedAddressError, check_public_url, fetch_public_url, is_public_ip


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "172.16.0.1", "192.168.1.1", "0.0.0.0",
    "169.254.169.254",        # cloud metadata service
    "100.64.0.1",             # carrier-grade NAT
    "224.0.0.1",              # multicast
    "::1", "fe80::1", "fc00::1",
    "::ffff:127.0.0.1",       # IPv4 inside IPv6
    "64:ff9b::7f00:1",        # NAT64 form of 127.0.0.1
    "2002:7f00:1::",          # 6to4 form of 127.0.0.1
])
def test_internal_addresses_are_not_public(address):
    assert not is_public_ip(address)


@pytest.mark.parametrize("address", ["93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses(address):
    assert is_public_ip(address)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/", "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/", "http://localhost/", "http://2130706433/",
    "file:///etc/passwd", "ftp://example.com/", "example.com", "http://", "http://a:b/",
])
def test_check_rejects(url):
    with pytest.raises(ValueError):
        check_public_url(url)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.2:{self.server.server_port}/secret")
            self.end_headers()
            return
        if self.path == "/file-redirect":
            self.send_response(302)
            self.send_header("Location", "file:///etc/passwd")
            self.end_headers()
            return
        body = "päivää".encode("latin-1") if self.path == "/latin" else b"x" * 100
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=latin-1")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture()
def server():
    httpd = HTTPServer(("0.0.0.0", 0), _Handler)
    httpd.seen = []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture()
def only_first_ip_is_public(monkeypatch):
    """Pretend that 127.0.0.1 is a public site and everything else is not."""
    monkeypatch.setattr(safe_fetch, "is_public_ip", lambda address: address == "127.0.0.1")


def test_request_to_an_internal_server_is_never_sent(server):
    with pytest.raises(OSError):
        fetch_public_url(f"http://127.0.0.1:{server.server_port}/")
    assert server.seen == []


def test_page_is_decoded_with_its_own_charset(server, only_first_ip_is_public):
    assert fetch_public_url(f"http://127.0.0.1:{server.server_port}/latin") == "päivää"


def test_redirect_to_an_internal_address_is_blocked(server, only_first_ip_is_public):
    with pytest.raises(OSError, match="non-public"):
        fetch_public_url(f"http://127.0.0.1:{server.server_port}/redirect")
    assert server.seen == ["/redirect"]


def test_redirect_to_a_file_is_blocked(server, only_first_ip_is_public):
    with pytest.raises(OSError):
        fetch_public_url(f"http://127.0.0.1:{server.server_port}/file-redirect")


def test_oversized_page_is_refused(server, only_first_ip_is_public, monkeypatch):
    monkeypatch.setattr(safe_fetch, "MAX_BYTES", 10)
    with pytest.raises(OSError, match="larger"):
        fetch_public_url(f"http://127.0.0.1:{server.server_port}/")


def test_dns_answer_is_checked_when_connecting(monkeypatch):
    """A name that looked public a moment ago now points inside."""
    monkeypatch.setattr(
        safe_fetch.socket, "getaddrinfo",
        lambda host, port, **kwargs: [(2, 1, 6, "", ("10.0.0.5", port))],
    )
    with pytest.raises(BlockedAddressError):
        safe_fetch._connect_public(("rebind.example", 80))


def test_crawl_endpoint_refuses_internal_url(client, admin_user):
    from tests.helpers import auth
    resp = client.post(
        "/api/v1/crawl", json={"url": "http://169.254.169.254/"}, headers=auth(admin_user),
    )
    assert resp.status_code == 400
    assert "public website" in resp.json()["detail"]
