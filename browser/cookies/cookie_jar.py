import ipaddress
import re
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from time import time

from publicsuffixlist import PublicSuffixList

from browser.net.messages import HEADER_TOKEN
from browser.net.url import Url


PUBLIC_SUFFIXES = PublicSuffixList()
COOKIE_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*")


@dataclass(slots=True)
class Cookie:
    name: str
    value: str
    domain: str
    path: str
    expires: float | None
    secure: bool
    host_only: bool


def domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def path_matches(path: str, scope: str) -> bool:
    return path == scope or (path.startswith(scope) and (scope.endswith("/") or path[len(scope):].startswith("/")))


def expiration(attributes: dict[str, str], now: float) -> float | None:
    age = attributes.get("max-age", "")
    if re.fullmatch(r"-?[0-9]+", age):
        if age.startswith("-"):
            return now
        return now + int((age.lstrip("0") or "0")[:12])
    if "expires" in attributes:
        try:
            return parsedate_to_datetime(attributes["expires"]).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


class CookieJar:
    def __init__(self) -> None:
        self._cookies: dict[tuple[str, str, str], Cookie] = {}

    def set_cookie(self, url: Url, header: str) -> str | None:
        if len(header) > 4096:
            return None
        pair, *fields = header.split(";")
        name, separator, value = pair.partition("=")
        name, value = name.strip(), value.strip()
        quoted = value.startswith('"') and value.endswith('"') and len(value) >= 2
        if not separator or not HEADER_TOKEN.fullmatch(name) or not COOKIE_VALUE.fullmatch(value[1:-1] if quoted else value):
            return None
        attributes = {}
        for field in fields:
            key, _, argument = field.strip().partition("=")
            attributes[key.strip().lower()] = argument.strip()
        domain = url.host
        host_only = True
        if scope := attributes.get("domain"):
            try:
                scope = scope.removeprefix(".").encode("idna").decode("ascii").lower()
            except UnicodeError:
                return None
            if not domain_matches(url.host, scope):
                return None
            try:
                ipaddress.ip_address(url.host)
                is_ip = True
            except ValueError:
                is_ip = False
            if is_ip or PUBLIC_SUFFIXES.publicsuffix(scope) == scope:
                if scope != url.host:
                    return None
            else:
                domain, host_only = scope, False
        path = attributes.get("path", "")
        if not path.startswith("/"):
            path = url.path.partition("?")[0].rpartition("/")[0] or "/"
        secure = "secure" in attributes
        if secure and url.scheme != "https":
            return None
        if name.startswith("__Secure-") and not secure:
            return None
        if name.startswith("__Host-") and (not secure or "domain" in attributes or attributes.get("path") != "/"):
            return None
        now = time()
        expires = expiration(attributes, now)
        key = (name, domain, path)
        existing = self._cookies.get(key)
        if existing and existing.secure and url.scheme != "https":
            return None
        if expires is not None and expires <= now:
            self._cookies.pop(key, None)
            return f"Expired cookie {name} for {domain}{path}"
        self._cookies[key] = Cookie(name, value, domain, path, expires, secure, host_only)
        return f"Stored cookie {name} for {domain}{path}"

    def header(self, url: Url) -> str:
        path = url.path.partition("?")[0]
        now = time()
        stale = []
        matching = []
        for key, cookie in self._cookies.items():
            if cookie.expires is not None and cookie.expires <= now:
                stale.append(key)
                continue
            domain_ok = url.host == cookie.domain if cookie.host_only else domain_matches(url.host, cookie.domain)
            if domain_ok and path_matches(path, cookie.path) and (not cookie.secure or url.scheme == "https"):
                matching.append(cookie)
        for key in stale:
            del self._cookies[key]
        matching.sort(key=lambda cookie: len(cookie.path), reverse=True)
        return "; ".join(f"{cookie.name}={cookie.value}" for cookie in matching)
