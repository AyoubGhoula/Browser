import ipaddress
import re
from dataclasses import dataclass, replace
from urllib.parse import quote, urljoin, urlsplit


DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True, slots=True)
class Url:
    scheme: str
    host: str
    port: int
    path: str
    fragment: str = ""

    @classmethod
    def parse(cls, text: str) -> "Url":
        text = text.strip(" ")
        if not text or any(ord(char) < 32 or ord(char) == 127 for char in text) or "\\" in text:
            raise ValueError("Enter a valid HTTP or HTTPS address.")
        if text.startswith("//"):
            text = "http:" + text
        elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text) and not text.lower().startswith(("http:", "https:")):
            text = "http://" + text

        try:
            parts = urlsplit(text)
            scheme = parts.scheme.lower()
            if scheme not in DEFAULT_PORTS or not parts.hostname or parts.username is not None:
                raise ValueError
            if "[" in parts.netloc and not re.fullmatch(r"\[[^\[\]]+\](?::[0-9]+)?", parts.netloc):
                raise ValueError
            port = parts.port if parts.port is not None else DEFAULT_PORTS[scheme]
            if port == 0 or parts.netloc.endswith(":"):
                raise ValueError
            host = parts.hostname
            try:
                if "%" in host:
                    raise ValueError
                host = str(ipaddress.ip_address(host))
            except ValueError:
                host = host.removesuffix(".").encode("idna").decode("ascii").lower()
                if not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", host) or len(host) > 253:
                    raise ValueError
        except (ValueError, UnicodeError) as exc:
            raise ValueError("Enter a valid HTTP or HTTPS address.") from exc

        path = quote(parts.path or "/", safe="/:@!$&'()*+,;=-._~%")
        if parts.query or "?" in text.split("#", 1)[0]:
            path += "?" + quote(parts.query, safe="/:@!$&'()*+,;=?-._~%")
        fragment = quote(parts.fragment, safe="/:@!$&'()*+,;=?-._~%")
        return cls(scheme, host, port, path, fragment)

    @property
    def host_header(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == DEFAULT_PORTS[self.scheme] else f"{host}:{self.port}"

    @property
    def origin(self) -> tuple[str, str, int]:
        return self.scheme, self.host, self.port

    @property
    def network_url(self) -> str:
        return f"{self.scheme}://{self.host_header}{self.path}"

    @property
    def absolute(self) -> str:
        return f"{self.network_url}#{self.fragment}" if self.fragment else self.network_url

    def join(self, reference: str) -> "Url":
        joined = urljoin(self.absolute, reference)
        if urlsplit(joined).scheme not in DEFAULT_PORTS:
            raise ValueError("Enter a valid HTTP or HTTPS address.")
        url = Url.parse(joined)
        if reference.partition("#")[0].endswith("?"):
            return replace(url, path=url.path.partition("?")[0] + "?")
        return url
