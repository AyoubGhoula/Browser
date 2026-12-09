import socket
import struct
from threading import Thread

import pytest

from browser.net.dns_client import DnsClient, DnsError, decode_reply, encode_query
from browser.net.http_fetcher import HttpFetcher
from browser.page.page_loader import PageLoader
from browser.trace.trace_log import Step, TraceLog


HOST = "www.example.test"


def reply(query: bytes, *, flags: int = 0x8180, with_answers: bool = True) -> bytes:
    alias = b"\x04edge\xc0\x10"
    answer_offset = len(query) + 12
    answers = (
        b"\xc0\x0c" + struct.pack("!HHIH", 5, 1, 90, len(alias)) + alias
        + struct.pack("!H", 0xC000 | answer_offset) + struct.pack("!HHIH", 1, 1, 45, 4) + b"\xc0\x00\x02\x05"
    )
    return query[:2] + struct.pack("!5H", flags, 1, 2 if with_answers else 0, 0, 0) + query[12:] + (answers if with_answers else b"")


def test_compressed_cname_and_address_packet():
    query = encode_query(HOST, 4242)
    answer = decode_reply(reply(query), 4242, HOST)
    assert answer.cnames == ["edge.example.test"]
    assert answer.addresses == ["192.0.2.5"]
    assert answer.ttl_seconds == 45
    with pytest.raises(DnsError, match="does not match"):
        decode_reply(reply(query), 4243, HOST)


def test_real_udp_dns_and_ttl_cache():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as resolver:
        resolver.bind(("127.0.0.1", 0))
        resolver.settimeout(2)

        def answer_query():
            query, client = resolver.recvfrom(512)
            resolver.sendto(reply(query), client)

        thread = Thread(target=answer_query, daemon=True)
        thread.start()
        client = DnsClient(resolver.getsockname())
        log = TraceLog()
        first = client.resolve(HOST, log)
        thread.join(timeout=2)
        second = client.resolve(HOST, log)
    assert second.addresses == first.addresses
    assert [event.outgoing for event in log.events] == [True, False, None]
    assert "DNS cache" in log.events[-1].detail


def test_dns_timeout_labels_system_fallback(monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as resolver:
        resolver.bind(("127.0.0.1", 0))
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.2", 0)),
        ])
        log = TraceLog()
        answer = DnsClient(resolver.getsockname(), timeout=0.05).resolve(HOST, log)
    assert answer.addresses == ["192.0.2.2"]
    assert "System DNS fallback" in log.events[-1].detail


def test_unknown_name_shows_error_page(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as resolver:
        resolver.bind(("127.0.0.1", 0))
        resolver.settimeout(2)

        def answer_query():
            query, client = resolver.recvfrom(512)
            resolver.sendto(reply(query, flags=0x8183, with_answers=False), client)

        thread = Thread(target=answer_query, daemon=True)
        thread.start()
        loader = PageLoader(tmp_path, HttpFetcher(dns=DnsClient(resolver.getsockname())))
        try:
            result = loader.load("http://missing.example.test/")
        finally:
            loader.close()
            thread.join(timeout=2)
    assert result.source == "Error"
    assert "NXDOMAIN" in result.file.read_text(encoding="utf-8")
    assert result.trace.events[-1].step is Step.ERROR
