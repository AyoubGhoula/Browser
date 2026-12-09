import pytest
from bs4 import BeautifulSoup

from browser.page.page_loader import PageLoader
from browser.trace.trace_log import Step


@pytest.fixture
def loader(tmp_path):
    loader = PageLoader(tmp_path)
    yield loader
    loader.close()


def test_redirect_and_rendering(loader, site, origin):
    result = loader.load(site + "/start#part")
    assert result.address == site + "/course/page#part"
    assert result.title == "La leçon"
    assert result.source == "Network"
    soup = BeautifulSoup(result.file.read_text(encoding="utf-8"), "html.parser")
    assert soup.p.string == "français, café"
    assert soup.a["href"] == site + "/course/next"
    assert soup.meta["charset"] == "utf-8"
    assert not soup.find(["script", "iframe"])
    assert (result.file.parent / soup.link["href"]).is_file()
    assert all((result.file.parent / image["src"]).is_file() for image in soup.find_all("img"))
    assert [path for path, _ in origin.requests] == ["/start", "/course/page", "/course/site.css", "/course/one.gif", "/course/two.gif"]
    assert all(headers["Referer"] == site + "/course/page" for _, headers in origin.requests[2:])


def test_two_images_make_three_get_requests(loader, site):
    result = loader.load(site + "/images")
    assert sum(event.step is Step.REQUEST for event in result.trace.events) == 3
    assert sum(event.step is Step.TCP for event in result.trace.events) == 1


@pytest.mark.parametrize(("path", "message"), [("/loop-a", "Redirect loop"), ("/redirect/0", "10 redirects")])
def test_redirect_errors(loader, site, path, message):
    result = loader.load(site + path)
    assert result.source == "Error"
    assert message in result.file.read_text(encoding="utf-8")
    assert result.trace.events[-1].step is Step.ERROR


def test_fresh_cache_and_stale_304(loader, site, origin, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("browser.cache.http_cache.monotonic", lambda: clock[0])
    first = loader.load(site + "/fresh")
    second = loader.load(site + "/fresh")
    assert first.source == "Network"
    assert second.source == "Cache"
    assert [event.step for event in second.trace.events] == [Step.CACHE]
    assert len(origin.requests) == 1
    clock[0] += 61
    third = loader.load(site + "/fresh")
    assert third.source == "Revalidated (304)"
    assert third.file.read_bytes() == first.file.read_bytes()
    assert origin.requests[-1][1]["If-None-Match"] == '"lecture"'
    assert "If-Modified-Since" in origin.requests[-1][1]
    assert len(origin.requests) == 2


@pytest.mark.parametrize(("path", "expected"), [("/validate", "Revalidated (304)"), ("/no-store", "Network")])
def test_cache_bypasses_freshness_when_required(loader, site, origin, path, expected):
    loader.load(site + path)
    assert loader.load(site + path).source == expected
    assert len(origin.requests) == 2


def test_reload_revalidates_a_fresh_copy(loader, site):
    loader.load(site + "/fresh")
    assert loader.load(site + "/fresh", reload=True).source == "Revalidated (304)"


def test_cache_vary_keeps_cookie_variants_apart(loader, site):
    assert loader.load(site + "/vary").source == "Network"
    loader.load(site + "/set-cookie")
    result = loader.load(site + "/vary")
    assert result.source == "Network"
    assert "course=network" in result.file.read_text(encoding="utf-8")
    assert loader.load(site + "/vary").source == "Cache"


def test_cookies_scope_to_host_and_path(loader, origin, site):
    loader.load(site + "/set-cookie")
    local = loader.load(site + "/echo-cookie")
    section = loader.load(site + "/section/echo-cookie")
    another_host = loader.load(f"http://localhost:{origin.server_port}/echo-cookie")
    assert "course=network" in local.file.read_text(encoding="utf-8")
    assert "chapter=8" not in local.file.read_text(encoding="utf-8")
    assert "chapter=8; course=network" in section.file.read_text(encoding="utf-8")
    assert "No cookie" in another_host.file.read_text(encoding="utf-8")


def test_basic_authentication_hides_the_credential_in_trace(loader, site):
    prompts = []

    def ask(host, realm):
        prompts.append((host, realm))
        return "ayoub", "demo"

    result = loader.load(site + "/protected", credentials=ask)
    assert prompts == [(site.removeprefix("http://"), "Course, demo")]
    assert result.status == "200 OK"
    assert "Welcome" in result.file.read_text(encoding="utf-8")
    assert "Authorization: [hidden]" in result.trace.events[-2].detail
    assert "YXlvdWI6ZGVtbw==" not in result.trace.events[-2].detail
    assert sum(event.step is Step.TCP for event in result.trace.events) == 1
