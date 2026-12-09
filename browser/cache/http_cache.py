from collections import OrderedDict
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from time import monotonic, time

from browser.net.messages import Request, Response, split_header_list


DEFAULT_CACHEABLE = {200, 203, 204, 300, 301, 308, 404, 405, 410, 414, 501}
EXCLUDED_STATUS = {206, 304, 401, 403, 407}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade",
}


def directives(values: list[str]) -> dict[str, str]:
    result = {}
    for value in values:
        for directive in split_header_list(value):
            key, _, argument = directive.partition("=")
            result[key.strip().lower()] = argument.strip().strip('"')
    return result


def seconds(value: str) -> int:
    if not value.isascii() or not value.isdecimal():
        return 0
    return int((value.lstrip("0") or "0")[:12])


def initial_age(response: Response) -> float:
    try:
        date = parsedate_to_datetime(response.header("date"))
        apparent = max(0, time() - date.timestamp())
    except (ValueError, OverflowError, OSError):
        apparent = 0
    return max(apparent, seconds(response.header("age")))


@dataclass(slots=True)
class CacheEntry:
    response: Response
    stored_at: float
    freshness: float
    vary: tuple[tuple[str, str], ...]

    @property
    def fresh(self) -> bool:
        return monotonic() - self.stored_at < self.freshness

    def validators(self) -> dict[str, str]:
        headers = {}
        if etag := self.response.header("etag"):
            headers["If-None-Match"] = etag
        if modified := self.response.header("last-modified"):
            headers["If-Modified-Since"] = modified
        return headers


class HttpCache:
    def __init__(self, capacity: int = 64, max_bytes: int = 48 * 1024 * 1024) -> None:
        self.capacity = capacity
        self.max_bytes = max_bytes
        self._bytes = 0
        self._entries: OrderedDict[tuple[str, tuple[tuple[str, str], ...]], CacheEntry] = OrderedDict()

    def lookup(self, request: Request) -> CacheEntry | None:
        if request.method != "GET" or request.header("authorization"):
            return None
        for key in reversed(self._entries):
            if key[0] == request.url.network_url and all(request.header(name) == value for name, value in key[1]):
                self._entries.move_to_end(key)
                return self._entries[key]
        return None

    def _discard(self, key: tuple[str, tuple[tuple[str, str], ...]]) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= len(entry.response.body)

    def store(self, request: Request, response: Response, previous: CacheEntry | None = None) -> None:
        if request.method != "GET" or request.header("authorization"):
            return
        url = request.url.network_url
        if previous is not None:
            self._discard((url, previous.vary))
        options = directives(response.values("cache-control"))
        if "no-store" in options or response.status in EXCLUDED_STATUS:
            return
        vary_names = {name.lower() for value in response.values("vary") for name in split_header_list(value)}
        if "*" in vary_names:
            return
        duration = seconds(options.get("max-age", ""))
        has_validators = bool(response.header("etag") or response.header("last-modified"))
        if response.status not in DEFAULT_CACHEABLE and "max-age" not in options:
            return
        if not has_validators and (duration == 0 or "no-cache" in options):
            return
        size = len(response.body)
        if size > self.max_bytes:
            return
        vary = tuple((name, request.header(name)) for name in sorted(vary_names))
        key = (url, vary)
        self._discard(key)
        freshness = 0 if "no-cache" in options else duration - initial_age(response)
        self._entries[key] = CacheEntry(response, monotonic(), freshness, vary)
        self._bytes += size
        while len(self._entries) > self.capacity or self._bytes > self.max_bytes:
            self._discard(next(iter(self._entries)))

    def revalidate(self, request: Request, entry: CacheEntry, update: Response) -> Response:
        skip = HOP_HEADERS | {"content-length", "content-encoding", "age"}
        skip.update(name.lower() for value in update.values("connection") for name in split_header_list(value))
        headers = {name: values.copy() for name, values in entry.response.headers.items() if name != "age"}
        headers.update((name, values.copy()) for name, values in update.headers.items() if name not in skip)
        if update.values("age"):
            headers["age"] = update.values("age").copy()
        response = Response(entry.response.status, entry.response.reason, headers, entry.response.body)
        self.store(request, response, entry)
        return response
