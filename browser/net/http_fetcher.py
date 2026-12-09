import gzip
import io
import os
import re
import socket
import ssl
import sys
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from time import monotonic, perf_counter
from typing import BinaryIO

from browser.net.dns_client import DnsClient
from browser.net.messages import HEADER_TOKEN, Request, Response
from browser.net.url import Url
from browser.trace.trace_log import Step, TraceLog


MAX_LINE = 16 * 1024
MAX_HEADERS = 128 * 1024
MAX_BODY = 32 * 1024 * 1024


class HttpError(OSError):
    pass


class ConnectionLost(HttpError):
    pass


def default_tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if sys.platform == "win32" and not (os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")):
        import certifi

        # Windows may install public roots on demand, outside Python's TLS stack.
        context.load_verify_locations(cafile=certifi.where())
    return context


@dataclass(slots=True)
class Connection:
    sock: socket.socket
    reader: BinaryIO
    used_at: float = field(default_factory=monotonic)

    def close(self) -> None:
        try:
            self.reader.close()
        finally:
            self.sock.close()


def read_line(reader: BinaryIO) -> bytes:
    line = reader.readline(MAX_LINE + 1)
    if len(line) > MAX_LINE or (line and not line.endswith(b"\r\n")):
        raise HttpError("Invalid or oversized HTTP line.")
    return line


def read_headers(reader: BinaryIO) -> tuple[dict[str, list[str]], list[str]]:
    headers: dict[str, list[str]] = {}
    raw = []
    size = 0
    while (line := read_line(reader)) != b"\r\n":
        size += len(line)
        if not line or size > MAX_HEADERS:
            raise HttpError("Incomplete or oversized HTTP headers.")
        text = line[:-2].decode("latin-1")
        name, separator, value = text.partition(":")
        if not separator or not HEADER_TOKEN.fullmatch(name):
            raise HttpError("Malformed HTTP header.")
        headers.setdefault(name.lower(), []).append(value.strip(" \t"))
        raw.append(text)
    return headers, raw


def read_bytes(reader: BinaryIO, size: int) -> bytes:
    body = reader.read(size)
    if len(body) != size:
        raise HttpError("The server closed before sending the complete HTTP body.")
    return body


def header_tokens(headers: dict[str, list[str]], name: str) -> list[str]:
    return [token.strip().lower() for value in headers.get(name, []) for token in value.split(",")]


def read_body(reader: BinaryIO, headers: dict[str, list[str]]) -> tuple[bytes, bool]:
    transfer = header_tokens(headers, "transfer-encoding")
    if transfer:
        if transfer != ["chunked"]:
            raise HttpError(f"Unsupported HTTP transfer encoding: {', '.join(transfer)}.")
        body = bytearray()
        while True:
            length = read_line(reader).split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9a-fA-F]+", length):
                raise HttpError("Invalid HTTP chunk size.")
            size = int(length, 16)
            if size == 0:
                read_headers(reader)
                return bytes(body), True
            if len(body) + size > MAX_BODY:
                raise HttpError("The HTTP body exceeds 32 MiB.")
            body.extend(read_bytes(reader, size))
            if read_bytes(reader, 2) != b"\r\n":
                raise HttpError("Invalid HTTP chunk ending.")

    lengths = header_tokens(headers, "content-length")
    if lengths:
        if len(set(lengths)) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            raise HttpError("Invalid HTTP Content-Length.")
        length = lengths[0].lstrip("0") or "0"
        if len(length) > len(str(MAX_BODY)) or int(length) > MAX_BODY:
            raise HttpError("The HTTP body exceeds 32 MiB.")
        return read_bytes(reader, int(length)), True

    body = reader.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise HttpError("The HTTP body exceeds 32 MiB.")
    return body, False


def decode_body(body: bytes, encodings: list[str]) -> bytes:
    try:
        for encoding in reversed(encodings):
            if encoding in ("gzip", "x-gzip"):
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                    body = stream.read(MAX_BODY + 1)
            elif encoding == "deflate":
                try:
                    decoder = zlib.decompressobj()
                    decoded = decoder.decompress(body, MAX_BODY + 1)
                except zlib.error:
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    decoded = decoder.decompress(body, MAX_BODY + 1)
                if len(decoded) <= MAX_BODY and not decoder.eof:
                    raise HttpError("Incomplete deflate response body.")
                body = decoded
            elif encoding != "identity":
                raise HttpError(f"Unsupported HTTP content encoding: {encoding}.")
            if len(body) > MAX_BODY:
                raise HttpError("The decoded HTTP body exceeds 32 MiB.")
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise HttpError("The server sent an invalid compressed HTTP body.") from exc
    return body


class HttpFetcher:
    def __init__(self, dns: DnsClient | None = None, timeout: float = 8, ssl_context: ssl.SSLContext | None = None) -> None:
        self.dns = dns if dns is not None else DnsClient()
        self.timeout = timeout
        self.ssl_context = ssl_context
        self._connections: OrderedDict[tuple[str, str, int], Connection] = OrderedDict()

    def close(self) -> None:
        while self._connections:
            self._connections.popitem()[1].close()

    def _connect(self, url: Url, log: TraceLog) -> Connection:
        addresses = self.dns.resolve(url.host, log).addresses
        last_error = None
        for address in addresses:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            start = perf_counter()
            try:
                sock.connect((address, url.port))
            except OSError as exc:
                sock.close()
                last_error = exc
                log.add(Step.TCP, f"TCP connection to {address}, port {url.port} failed: {exc}",
                        (perf_counter() - start) * 1000, peer=url.host_header, outgoing=True)
                continue
            log.add(Step.TCP, f"Connected to {address}, port {url.port}", (perf_counter() - start) * 1000,
                    label=f"TCP connect · port {url.port}", peer=url.host_header, outgoing=True)
            try:
                if url.scheme == "https":
                    start = perf_counter()
                    try:
                        if self.ssl_context is None:
                            self.ssl_context = default_tls_context()
                        sock = self.ssl_context.wrap_socket(sock, server_hostname=url.host)
                    except ssl.SSLCertVerificationError as exc:
                        log.add(Step.TLS, f"Certificate rejected: {exc.verify_message}", (perf_counter() - start) * 1000,
                                peer=url.host_header, outgoing=False)
                        raise HttpError(f"TLS certificate verification failed for {url.host}: {exc.verify_message}") from exc
                    except OSError as exc:
                        log.add(Step.TLS, f"TLS handshake failed: {exc}", (perf_counter() - start) * 1000,
                                peer=url.host_header, outgoing=False)
                        raise
                    log.add(Step.TLS, f"{sock.version()} handshake completed. Certificate verified for {url.host}.",
                            (perf_counter() - start) * 1000, label=f"{sock.version()} handshake", peer=url.host_header, outgoing=True)
                return Connection(sock, sock.makefile("rb"))
            except BaseException:
                sock.close()
                raise
        raise HttpError(f"Could not connect to {url.host_header}: {last_error or 'no IP address available'}") from last_error

    @staticmethod
    def _request_head(request: Request) -> tuple[bytes, str, bool]:
        url = request.url
        if not HEADER_TOKEN.fullmatch(request.method) or any(not 33 <= ord(char) <= 126 for char in url.path):
            raise HttpError("Invalid HTTP method or request target.")
        request_line = f"{request.method} {url.path} HTTP/1.1"
        headers = {
            "user-agent": ("User-Agent", "CourseBrowser/1.0"),
            "accept": ("Accept", "*/*"),
            "accept-encoding": ("Accept-Encoding", "identity"),
            "connection": ("Connection", "keep-alive"),
        }
        for name, value in request.headers.items():
            if not HEADER_TOKEN.fullmatch(name) or any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value):
                raise HttpError("Invalid outgoing HTTP header.")
            headers[name.lower()] = (name, value)
        headers["host"] = ("Host", url.host_header)
        headers.pop("transfer-encoding", None)
        if request.body or "content-length" in headers or request.method in {"POST", "PUT", "PATCH"}:
            headers["content-length"] = ("Content-Length", str(len(request.body)))
        lines, displayed = [request_line], [request_line]
        for key, (name, value) in headers.items():
            lines.append(f"{name}: {value}")
            displayed.append(f"{name}: {'[hidden]' if key == 'authorization' else value}")
        try:
            raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        except UnicodeEncodeError as exc:
            raise HttpError("Outgoing HTTP headers must use Latin-1.") from exc
        closes = "close" in [value.strip().lower() for value in headers["connection"][1].split(",")]
        return raw, "\n".join(displayed), closes

    def fetch(self, request: Request, log: TraceLog) -> Response:
        raw, displayed, request_close = self._request_head(request)
        origin = request.url.origin
        conn = self._connections.pop(origin, None)
        if conn is not None and monotonic() - conn.used_at > 30:
            conn.close()
            conn = None
        reused = conn is not None
        if conn is None:
            conn = self._connect(request.url, log)

        try:
            try:
                response, keep = self._exchange(conn, request, raw, displayed, log)
            except ConnectionLost:
                if not reused or request.method not in {"GET", "HEAD", "OPTIONS"}:
                    raise
                log.add(Step.TCP, "The idle connection closed. Opening a new connection.", 0)
                conn.close()
                conn = self._connect(request.url, log)
                response, keep = self._exchange(conn, request, raw, displayed, log)
        except BaseException:
            conn.close()
            raise

        if keep and not request_close:
            conn.used_at = monotonic()
            self._connections[origin] = conn
            if len(self._connections) > 8:
                self._connections.popitem(last=False)[1].close()
        else:
            conn.close()
        return response

    @staticmethod
    def _exchange(conn: Connection, request: Request, raw: bytes, displayed: str, log: TraceLog) -> tuple[Response, bool]:
        peer = request.url.host_header
        start = perf_counter()
        try:
            conn.sock.sendall(raw + request.body)
        except OSError as exc:
            raise ConnectionLost(f"Could not send HTTP request: {exc}") from exc
        log.add(Step.REQUEST, displayed, (perf_counter() - start) * 1000, peer=peer, outgoing=True)
        start = perf_counter()
        try:
            line = read_line(conn.reader)
        except (ConnectionError, ssl.SSLEOFError) as exc:
            raise ConnectionLost(f"The connection closed before the HTTP response: {exc}") from exc
        if not line:
            raise ConnectionLost("The server closed without sending an HTTP response.")

        for _ in range(11):
            status_line = line[:-2].decode("latin-1")
            status_parts = re.fullmatch(r"HTTP/(1\.[01]) ([1-5][0-9]{2})(?: (.*))?", status_line)
            if status_parts is None:
                raise HttpError("Malformed or unsupported HTTP status line.")
            version, code, reason = status_parts.groups()
            status = int(code)
            headers, raw_headers = read_headers(conn.reader)
            if not 100 <= status < 200:
                break
            if status == 101:
                raise HttpError("HTTP protocol upgrades are unsupported.")
            log.add(Step.RESPONSE, "\n".join([status_line, *raw_headers]), (perf_counter() - start) * 1000,
                    peer=peer, outgoing=False)
            line = read_line(conn.reader)
        else:
            raise HttpError("Too many informational HTTP responses.")

        no_body = request.method == "HEAD" or status in {204, 304}
        wire_body, framed = (b"", True) if no_body else read_body(conn.reader, headers)
        connection = header_tokens(headers, "connection")
        keep = framed and "close" not in connection and (version == "1.1" or "keep-alive" in connection)
        label = f"{status} {reason or ''}".strip()
        detail = "\n".join([status_line, *raw_headers, "", f"Body received: {len(wire_body):,} bytes"])
        log.add(Step.RESPONSE, detail, (perf_counter() - start) * 1000, label=label, peer=peer, outgoing=False)
        body = decode_body(wire_body, header_tokens(headers, "content-encoding")) if not no_body else b""
        return Response(status, reason or "", headers, body), keep
