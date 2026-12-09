from dataclasses import dataclass
import re

from browser.net.url import Url


HEADER_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
LIST_ITEM = re.compile(r'[^,"\\]*(?:"(?:[^"\\]|\\.)*"[^,"\\]*)*')


def split_header_list(value: str) -> list[str]:
    return [part for match in LIST_ITEM.finditer(value) if (part := match[0].strip())]


@dataclass(slots=True)
class Request:
    method: str
    url: Url
    headers: dict[str, str]
    body: bytes = b""

    def header(self, name: str, default: str = "") -> str:
        name = name.lower()
        return next((value for field, value in self.headers.items() if field.lower() == name), default)


@dataclass(slots=True)
class Response:
    status: int
    reason: str
    headers: dict[str, list[str]]
    body: bytes

    def __post_init__(self) -> None:
        normalized: dict[str, list[str]] = {}
        for name, values in self.headers.items():
            normalized.setdefault(name.lower(), []).extend(values)
        self.headers = normalized

    def values(self, name: str) -> list[str]:
        return self.headers.get(name.lower(), [])

    def header(self, name: str, default: str = "") -> str:
        values = self.values(name)
        return values[-1] if values else default
