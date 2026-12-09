import base64
import hashlib
import html
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from email.message import Message
from pathlib import Path, PurePosixPath
from shutil import rmtree
from tempfile import mkdtemp
from time import perf_counter

from bs4 import BeautifulSoup, Doctype

from browser.cache.http_cache import HttpCache
from browser.cookies.cookie_jar import CookieJar
from browser.net.http_fetcher import HttpError, HttpFetcher
from browser.net.messages import Request, Response, split_header_list
from browser.net.url import Url
from browser.trace.trace_log import Step, TraceLog


REDIRECTS = {301, 302, 303, 307, 308}
IMAGE_EXTENSIONS = {
    "image/avif": ".avif", "image/bmp": ".bmp", "image/gif": ".gif", "image/jpeg": ".jpg",
    "image/png": ".png", "image/svg+xml": ".svg", "image/webp": ".webp", "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico", "image/apng": ".png",
}
Credentials = Callable[[str, str], tuple[str, str] | None]
CancelCheck = Callable[[], bool]


class LoadCancelled(Exception):
    pass


@dataclass(slots=True)
class PageResult:
    address: str
    file: Path
    title: str
    status: str
    source: str
    trace: TraceLog


def decode_text(response: Response) -> str:
    message = Message()
    message["content-type"] = response.header("content-type", "text/html")
    charset = message.get_content_charset() or "utf-8"
    try:
        return response.body.decode("utf-8-sig" if charset == "utf-8" else charset, errors="replace")
    except (LookupError, ValueError):
        return response.body.decode("utf-8-sig", errors="replace")


def media_type(response: Response) -> str:
    return response.header("content-type").partition(";")[0].strip().lower()


def basic_challenge(response: Response) -> tuple[bool, str]:
    for value in response.values("www-authenticate"):
        for item in split_header_list(value):
            match = re.match(r"Basic(?:[ \t]+(.*))?$", item, re.IGNORECASE)
            if match:
                realm = re.search(r'\brealm\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))', match[1] or "", re.IGNORECASE)
                if realm:
                    return True, re.sub(r"\\(.)", r"\1", realm[1] if realm[1] is not None else realm[2])
                return True, ""
    return False, ""


def local_document(title: str, content: str) -> str:
    return (
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f"<title>{html.escape(title)}</title><style>"
        "body{margin:clamp(24px,8vw,96px);font:16px/1.55 system-ui;color:#192536;background:#f6f8fc}"
        "h1{font-size:clamp(26px,4vw,42px);line-height:1.2}p{max-width:68ch;overflow-wrap:anywhere}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere}img{display:block;max-width:100%;height:auto}"
        "</style>" + content
    )


class PageLoader:
    def __init__(self, directory: Path, fetcher: HttpFetcher | None = None) -> None:
        self.directory = directory
        self.fetcher = fetcher if fetcher is not None else HttpFetcher()
        self.cache = HttpCache()
        self.cookies = CookieJar()
        self._authorization: dict[tuple[tuple[str, str, int], str], str] = {}

    def close(self) -> None:
        self.fetcher.close()

    def load(self, address: str, *, reload: bool = False, credentials: Credentials | None = None,
             cancelled: CancelCheck | None = None) -> PageResult:
        log = TraceLog()
        start = perf_counter()
        url = None
        page_dir = Path(mkdtemp(prefix="page-", dir=self.directory))
        target = page_dir / "page.html"
        try:
            url = Url.parse(address)
            url, response, source = self._follow(url, log, reload, credentials, cancelled)
            status = f"{response.status} {response.reason}".strip()
            document, title = self._render(url, response, page_dir, log, reload, credentials, cancelled)
            self._check_cancelled(cancelled)
            target.write_text(document, encoding="utf-8-sig")
            return PageResult(url.absolute, target, title or url.host, status, source, log)
        except LoadCancelled:
            rmtree(page_dir, ignore_errors=True)
            raise
        except (OSError, ValueError) as exc:
            detail = str(exc)
            log.add(Step.ERROR, detail, (perf_counter() - start) * 1000)
            title = "Page could not load"
            target.write_text(local_document(title, f"<h1>{title}</h1><p>{html.escape(detail)}</p>"), encoding="utf-8-sig")
            return PageResult(url.absolute if url else address, target, title, "Load failed", "Error", log)

    @staticmethod
    def _check_cancelled(cancelled: CancelCheck | None) -> None:
        if cancelled and cancelled():
            raise LoadCancelled

    def _follow(self, url: Url, log: TraceLog, reload: bool, credentials: Credentials | None,
                cancelled: CancelCheck | None, referer: Url | None = None) -> tuple[Url, Response, str]:
        visited = {url.network_url}
        for redirects in range(11):
            self._check_cancelled(cancelled)
            response, source = self._get(url, log, reload, credentials, cancelled, referer)
            location = response.header("location")
            if response.status not in REDIRECTS or not location:
                return url, response, source
            next_url = url.join(location)
            if "#" not in location:
                next_url = replace(next_url, fragment=url.fragment)
            log.add(Step.REDIRECT, f"{response.status} {url.network_url} → {next_url.absolute}", 0)
            if next_url.network_url in visited:
                raise HttpError(f"Redirect loop detected at {next_url.network_url}.")
            if redirects == 10:
                raise HttpError("The server exceeded the limit of 10 redirects.")
            visited.add(next_url.network_url)
            url = next_url
        raise AssertionError("Redirect limit was not enforced.")

    def _get(self, url: Url, log: TraceLog, reload: bool, credentials: Credentials | None,
             cancelled: CancelCheck | None, referer: Url | None) -> tuple[Response, str]:
        headers = {}
        if referer and not (referer.scheme == "https" and url.scheme == "http"):
            headers["Referer"] = referer.network_url if referer.origin == url.origin else f"{referer.scheme}://{referer.host_header}/"
        if cookie := self.cookies.header(url):
            headers["Cookie"] = cookie
        path = url.path.partition("?")[0]
        scopes = [scope for origin, scope in self._authorization if origin == url.origin and path.startswith(scope)]
        auth_key = (url.origin, max(scopes, key=len)) if scopes else None
        if auth_key:
            headers["Authorization"] = self._authorization[auth_key]
        request = Request("GET", url, headers)
        entry = self.cache.lookup(request)
        if entry and entry.fresh and not reload:
            log.add(Step.CACHE, f"Fresh copy served from cache: {url.network_url}", 0)
            return entry.response, "Cache"
        validators = entry.validators() if entry else {}
        if validators:
            log.add(Step.CACHE, f"Revalidating cached copy: {url.network_url}", 0)
        elif entry is not None:
            log.add(Step.CACHE, f"Fetching a new copy: {url.network_url}", 0)

        response = self._fetch(Request("GET", url, headers | validators), log)
        if entry and validators and response.status == 304:
            log.add(Step.CACHE, f"304 Not Modified. Reusing the stored body: {url.network_url}", 0)
            return self.cache.revalidate(request, entry, response), "Revalidated (304)"
        if response.status == 401 and auth_key is not None:
            del self._authorization[auth_key]
        for _ in range(2):
            challenge, realm = basic_challenge(response)
            if response.status != 401 or not challenge or credentials is None:
                break
            self._check_cancelled(cancelled)
            login = credentials(url.host_header, realm)
            self._check_cancelled(cancelled)
            if login is None:
                break
            username, password = login
            token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
            cookie = self.cookies.header(url)
            if cookie:
                headers["Cookie"] = cookie
            else:
                headers.pop("Cookie", None)
            response = self._fetch(request, log)
            if response.status != 401:
                scope = path.rpartition("/")[0] + "/"
                self._authorization[url.origin, scope] = headers["Authorization"]
                break

        self.cache.store(request, response, entry)
        return response, "Network"

    def _fetch(self, request: Request, log: TraceLog) -> Response:
        if request.header("cookie"):
            log.add(Step.COOKIE, f"Sending cookies to {request.url.host_header}", 0)
        response = self.fetcher.fetch(request, log)
        for value in response.values("set-cookie"):
            if detail := self.cookies.set_cookie(request.url, value):
                log.add(Step.COOKIE, detail, 0)
        return response

    def _render(self, url: Url, response: Response, directory: Path, log: TraceLog, reload: bool,
                credentials: Credentials | None, cancelled: CancelCheck | None) -> tuple[str, str]:
        kind = media_type(response)
        if not response.body and response.status >= 400:
            status = f"{response.status} {response.reason}".strip()
            return local_document(status, f"<h1>{html.escape(status)}</h1>"), status
        if kind in IMAGE_EXTENSIONS:
            name = "image" + IMAGE_EXTENSIONS[kind]
            (directory / name).write_bytes(response.body)
            return local_document(url.host, f'<img src="{name}" alt="Image from {url.host}">'), url.host
        if kind and kind not in {"text/html", "application/xhtml+xml"}:
            if kind.startswith("text/") or kind in {"application/json", "application/xml"} or kind.endswith(("+json", "+xml")):
                content = f"<pre>{html.escape(decode_text(response))}</pre>"
            else:
                content = f"<h1>Unsupported page format</h1><p>{html.escape(kind)}</p>"
            return local_document(url.host, content), url.host

        soup = BeautifulSoup(decode_text(response), "html.parser")
        base = url
        if base_tag := soup.find("base", href=True):
            try:
                base = url.join(base_tag["href"])
            except ValueError:
                pass
        for tag in soup.find_all(["base", "script", "iframe", "frame", "object", "embed", "source"]):
            tag.decompose()
        for tag in soup.find_all("meta"):
            if tag.has_attr("charset") or tag.has_attr("http-equiv"):
                tag.decompose()
        charset = soup.new_tag("meta", charset="utf-8")
        if soup.head is not None:
            soup.head.insert(0, charset)
        elif soup.html is not None:
            head = soup.new_tag("head")
            head.append(charset)
            soup.html.insert(0, head)
        else:
            doctype = next((node for node in soup.contents if isinstance(node, Doctype)), None)
            if doctype is None:
                soup.insert(0, charset)
            else:
                doctype.insert_after(charset)
        for link in soup.find_all(["a", "area"], href=True):
            link.attrs.pop("target", None)
            link.attrs.pop("download", None)
            link.attrs.pop("ping", None)
            try:
                link["href"] = base.join(link["href"]).absolute
            except ValueError:
                del link["href"]

        resources: dict[tuple[str, str], str | None] = {}
        for tag in soup.find_all(["link", "img"]):
            style = tag.name == "link"
            attribute = "href" if style else "src"
            if style and "stylesheet" not in [rel.lower() for rel in tag.get("rel", [])]:
                tag.decompose()
                continue
            reference = tag.get(attribute, "").strip()
            if not style:
                candidates = tag.attrs.pop("srcset", "").split(maxsplit=1)
                if not reference and candidates:
                    reference = candidates[0].rstrip(",")
            if not style and reference.lower().startswith("data:image/"):
                tag[attribute] = reference
                continue
            tag.attrs.pop(attribute, None)
            if not reference:
                continue
            self._check_cancelled(cancelled)
            try:
                asset_url = base.join(reference)
            except ValueError:
                continue
            key = (asset_url.network_url, attribute)
            if key not in resources:
                resources[key] = self._asset(asset_url, url, directory, style, log, reload, credentials, cancelled)
            if name := resources[key]:
                tag[attribute] = name + (f"#{asset_url.fragment}" if asset_url.fragment else "")
                tag.attrs.pop("integrity", None)
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        return str(soup), title

    def _asset(self, url: Url, referer: Url, directory: Path, style: bool, log: TraceLog, reload: bool,
               credentials: Credentials | None, cancelled: CancelCheck | None) -> str | None:
        start = perf_counter()
        try:
            final, response, _ = self._follow(url, log, reload, credentials, cancelled, referer)
            if not 200 <= response.status < 300 or not response.body:
                raise HttpError(f"HTTP {response.status} {response.reason}".strip())
            suffix = PurePosixPath(final.path.partition("?")[0]).suffix.lower()
            if style:
                extension = ".css"
            else:
                extension = IMAGE_EXTENSIONS.get(media_type(response))
                if not extension:
                    extension = suffix if suffix in set(IMAGE_EXTENSIONS.values()) | {".jpeg"} else ".img"
            digest = hashlib.sha256(url.network_url.encode("ascii")).hexdigest()[:24]
            name = f"asset-{digest}{extension}"
            body = response.body
            if style and "charset" in response.header("content-type").lower():
                body = re.sub(r'^@charset\s+["\'][^"\']+["\']\s*;', "", decode_text(response), count=1,
                              flags=re.IGNORECASE).encode("utf-8-sig")
            (directory / name).write_bytes(body)
            return name
        except (OSError, ValueError) as exc:
            log.add(Step.ERROR, f"Resource failed: {url.network_url}\n{exc}", (perf_counter() - start) * 1000)
            return None
