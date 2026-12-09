import ipaddress
import secrets
import socket
import struct
from dataclasses import dataclass
from time import monotonic, perf_counter

from browser.trace.trace_log import Step, TraceLog


class DnsError(OSError):
    pass


class DnsTruncated(DnsError):
    pass


@dataclass(slots=True)
class DnsAnswer:
    cnames: list[str]
    addresses: list[str]
    ttl_seconds: int


def encode_query(host: str, transaction_id: int) -> bytes:
    labels = host.rstrip(".").encode("idna").split(b".")
    if any(not 0 < len(label) < 64 for label in labels) or sum(len(label) + 1 for label in labels) >= 255:
        raise DnsError(f"Invalid DNS name: {host}")
    name = b"".join(bytes([len(label)]) + label for label in labels) + b"\0"
    return struct.pack("!6H", transaction_id, 0x0100, 1, 0, 0, 0) + name + struct.pack("!HH", 1, 1)


def read_name(packet: bytes, offset: int) -> tuple[str, int]:
    labels = []
    pointers = set()
    next_offset = None
    length = 0
    while offset < len(packet):
        size = packet[offset]
        if size == 0:
            return ".".join(labels).lower(), next_offset if next_offset is not None else offset + 1
        if size & 0xC0 == 0xC0 and offset + 1 < len(packet):
            if offset in pointers:
                break
            pointers.add(offset)
            if next_offset is None:
                next_offset = offset + 2
            offset = ((size & 0x3F) << 8) | packet[offset + 1]
            continue
        if size > 63 or offset + size >= len(packet):
            break
        length += size + 1
        if length >= 255:
            break
        try:
            labels.append(packet[offset + 1:offset + size + 1].decode("ascii"))
        except UnicodeError as exc:
            raise DnsError("Invalid DNS name in reply.") from exc
        offset += size + 1
    raise DnsError("Malformed DNS name in reply.")


def decode_reply(packet: bytes, transaction_id: int, host: str) -> DnsAnswer:
    if len(packet) < 12:
        raise DnsError("Incomplete DNS reply.")
    received_id, flags, questions, answers, _, _ = struct.unpack_from("!6H", packet)
    if received_id != transaction_id or flags & 0xF800 != 0x8000 or questions != 1:
        raise DnsError("DNS reply does not match the query.")
    question, offset = read_name(packet, 12)
    host = host.rstrip(".").encode("idna").decode("ascii").lower()
    if question != host or packet[offset:offset + 4] != b"\x00\x01\x00\x01":
        raise DnsError("DNS reply contains the wrong question.")
    offset += 4
    if flags & 0x0200:
        raise DnsTruncated("The DNS reply was truncated.")
    code = flags & 0xF
    if code == 3:
        raise DnsError(f"DNS could not find {host} (NXDOMAIN).")
    if code:
        raise DnsError(f"DNS returned error {code} for {host}.")

    aliases: dict[str, tuple[str, int]] = {}
    records: dict[str, list[tuple[str, int]]] = {}
    for _ in range(answers):
        name, offset = read_name(packet, offset)
        if offset + 10 > len(packet):
            raise DnsError("Incomplete DNS resource record.")
        kind, cls, ttl, length = struct.unpack_from("!HHIH", packet, offset)
        start = offset + 10
        offset = start + length
        if offset > len(packet):
            raise DnsError("Incomplete DNS resource data.")
        if cls == 1 and kind == 1 and length == 4:
            records.setdefault(name, []).append((str(ipaddress.IPv4Address(packet[start:offset])), ttl))
        elif cls == 1 and kind == 5:
            target, end = read_name(packet, start)
            if not target or end != offset:
                raise DnsError("Malformed DNS CNAME record.")
            aliases[name] = (target, ttl)

    cnames, ttls = [], []
    visited = {host}
    while host in aliases:
        host, ttl = aliases[host]
        if host in visited:
            raise DnsError("The DNS reply contains a CNAME loop.")
        visited.add(host)
        cnames.append(host)
        ttls.append(ttl)
    addresses = []
    for address, ttl in records.get(host, []):
        if address not in addresses:
            addresses.append(address)
        ttls.append(ttl)
    return DnsAnswer(cnames, addresses, min(ttls, default=0))


class DnsClient:
    def __init__(self, resolver: tuple[str, int] = ("8.8.8.8", 53), timeout: float = 1.2) -> None:
        self.resolver = resolver
        self.timeout = timeout
        self._cache: dict[str, tuple[float, DnsAnswer]] = {}

    def resolve(self, host: str, log: TraceLog) -> DnsAnswer:
        if host == "localhost":
            log.add(Step.DNS, "localhost → 127.0.0.1, ::1 (loopback)", 0)
            return DnsAnswer([], ["127.0.0.1", "::1"], 0)
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError:
            pass
        else:
            log.add(Step.DNS, f"IP address supplied directly: {address}", 0)
            return DnsAnswer([], [address], 0)

        cached = self._cache.get(host)
        if cached and cached[0] > monotonic():
            remaining = int(cached[0] - monotonic())
            log.add(Step.DNS, f"DNS cache: {host} → {', '.join(cached[1].addresses)} (TTL remaining {remaining} s)", 0)
            return DnsAnswer(cached[1].cnames.copy(), cached[1].addresses.copy(), max(remaining, 0))
        self._cache.pop(host, None)

        cnames, ttls = [], []
        name = host
        for _ in range(10):
            try:
                answer = self._query(name, log)
            except (TimeoutError, ConnectionError, DnsTruncated) as exc:
                return self._system_lookup(host, log, str(exc))
            ttls.append(answer.ttl_seconds)
            for alias in answer.cnames:
                if alias == host or alias in cnames:
                    raise DnsError(f"DNS found a CNAME loop for {host}.")
                cnames.append(alias)
            if answer.addresses:
                result = DnsAnswer(cnames, answer.addresses, min(ttls))
                if result.ttl_seconds:
                    self._cache[host] = (monotonic() + result.ttl_seconds, result)
                return result
            if not answer.cnames:
                raise DnsError(f"DNS returned no IPv4 address (A record) for {host}.")
            name = answer.cnames[-1]
        raise DnsError(f"Too many DNS aliases for {host}.")

    def _query(self, host: str, log: TraceLog) -> DnsAnswer:
        transaction_id = secrets.randbits(16)
        query = encode_query(host, transaction_id)
        address, port = self.resolver
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        peer = f"DNS {address}:{port}"
        detail = f"DNS query: A {host} over UDP to {address}:{port} (ID 0x{transaction_id:04x})"
        start = perf_counter()
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(self.timeout)
            try:
                sock.connect(self.resolver)
                sock.send(query)
            except OSError as exc:
                raise ConnectionError(str(exc)) from exc
            log.add(Step.DNS, detail, (perf_counter() - start) * 1000, label=f"A {host}?", peer=peer, outgoing=True)
            try:
                packet = sock.recv(65535)
            except TimeoutError:
                log.add(Step.DNS, f"DNS resolver did not reply for {host}.", (perf_counter() - start) * 1000)
                raise
            except OSError as exc:
                raise ConnectionError(str(exc)) from exc
        elapsed = (perf_counter() - start) * 1000
        try:
            answer = decode_reply(packet, transaction_id, host)
        except DnsError as exc:
            log.add(Step.DNS, str(exc), elapsed, peer=peer, outgoing=False)
            raise
        target = " → ".join([host, *answer.cnames, ", ".join(answer.addresses) or "no A record"])
        log.add(Step.DNS, f"DNS reply: {target} (TTL {answer.ttl_seconds} s)", elapsed,
                label=f"{target} · TTL {answer.ttl_seconds} s", peer=peer, outgoing=False)
        return answer

    @staticmethod
    def _system_lookup(host: str, log: TraceLog, reason: str) -> DnsAnswer:
        start = perf_counter()
        try:
            entries = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            log.add(Step.DNS, f"System DNS fallback failed for {host}: {exc}", (perf_counter() - start) * 1000)
            raise DnsError(f"DNS could not resolve {host}.") from exc
        addresses = list(dict.fromkeys(entry[4][0] for entry in entries))
        log.add(Step.DNS, f"System DNS fallback: {host} → {', '.join(addresses)} ({reason})", (perf_counter() - start) * 1000)
        return DnsAnswer([], addresses, 0)
