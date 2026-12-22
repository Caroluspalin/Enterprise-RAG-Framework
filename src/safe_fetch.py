"""
safe_fetch.py

Download a public web page without letting the URL reach internal services.

The crawler fetches addresses that a user typed.  Without a check, a URL such
as http://169.254.169.254/ or http://localhost:8000/ would make the server
read its own network and put the answer into the vector store (SSRF).

The check is made on the IP address at the moment the socket is opened, not on
the URL text.  That covers redirects, because each hop opens a new connection,
and DNS answers that change between a check and the request, because the
address that was checked is the one that is connected to.
"""

import http.client
import ipaddress
import socket
import urllib.request
from urllib.parse import urlparse

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 15

# Addresses that wrap an IPv4 address inside IPv6 for translation (NAT64).
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class BlockedAddressError(OSError):
    """The URL points somewhere other than the public internet."""


def is_public_ip(address: str) -> bool:
    """Return True only for addresses on the public internet."""
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return is_public_ip(str(embedded))
    return ip.is_global and not ip.is_multicast


def _resolve_public(host: str, port: int) -> list[tuple]:
    """Resolve host and return its addresses, or raise if any is not public."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for info in infos:
        # A link-local IPv6 address can carry a zone, as in fe80::1%eth0.
        address = str(info[4][0]).split("%")[0]
        if not is_public_ip(address):
            raise BlockedAddressError(f"{host} resolves to a non-public address.")
    return infos


def _connect_public(address, timeout=TIMEOUT_SECONDS, source_address=None):
    """Replacement for socket.create_connection that refuses internal hosts."""
    host, port = address
    last_error: OSError | None = None
    for family, kind, proto, _, sockaddr in _resolve_public(host, port):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error or OSError(f"No addresses found for {host}")


class _PublicHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


def _build_opener() -> urllib.request.OpenerDirector:
    """An opener that knows http and https only: no file:, ftp: or proxies."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        _HTTPHandler(),
        _HTTPSHandler(),
        urllib.request.HTTPRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    ):
        opener.add_handler(handler)
    return opener


_opener = _build_opener()


def check_public_url(url: str) -> None:
    """Raise ValueError if url is not an http(s) address on the public internet.

    Used to give the caller a clear error before a crawl starts.  The
    protection itself is in _connect_public().
    """
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError as exc:
        raise ValueError("The URL is not valid.") from exc
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("The URL must start with http:// or https://.")
    try:
        _resolve_public(host, port or 443)
    except BlockedAddressError as exc:
        raise ValueError("The URL must point to a public website.") from exc
    except OSError as exc:
        raise ValueError("The website address could not be found.") from exc


def fetch_public_url(url: str) -> str:
    """Download a page and return it as text.  Raises OSError on failure."""
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; RAGBot/1.0)",
    })
    with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise OSError(f"Page is larger than {MAX_BYTES} bytes.")
        charset = response.headers.get_content_charset() or "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:  # the server named a charset Python does not know
        return body.decode("utf-8", errors="replace")
