import pytest

from browser.net.url import Url


@pytest.mark.parametrize(
    ("address", "port", "target"),
    [("http://a.tn", 80, "/"), ("https://a.tn:8443/x?q=1", 8443, "/x?q=1")],
)
def test_parse(address, port, target):
    url = Url.parse(address)
    assert (url.host, url.port, url.path) == ("a.tn", port, target)


def test_address_bar_and_relative_urls():
    url = Url.parse("localhost:8000/élan?q=été#début")
    assert url.host_header == "localhost:8000"
    assert url.path == "/%C3%A9lan?q=%C3%A9t%C3%A9"
    assert url.join("../next#part").absolute == "http://localhost:8000/next#part"
    assert Url.parse("http://[::1]:8000").host_header == "[::1]:8000"
    assert Url.parse("https://café.example").host == "xn--caf-dma.example"
    assert Url.parse("example.com/?next=https://example.net/").host == "example.com"
    assert url.join("?#result").path == "/%C3%A9lan?"


def test_non_http_link_is_not_a_bare_address():
    with pytest.raises(ValueError):
        Url.parse("https://example.com").join("tel:123")


@pytest.mark.parametrize("address", ["", "ftp://host/", "http://", "http://a:0", "http://a:abc", "http://user@a/", "http://a/\r\nHost:b", "http://a\\b", "http://[::1]junk"])
def test_invalid_url(address):
    with pytest.raises(ValueError):
        Url.parse(address)
