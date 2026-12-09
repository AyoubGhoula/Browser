from browser.cookies.cookie_jar import CookieJar
from browser.net.url import Url


def test_secure_domain_and_expiry():
    jar = CookieJar()
    secure = Url.parse("https://site.example.com/area/start")
    assert jar.set_cookie(secure, "private=1; Domain=.example.com; Secure")
    assert jar.header(Url.parse("https://sub.example.com/area/child")) == "private=1"
    assert jar.header(Url.parse("http://sub.example.com/area/child")) == ""
    assert jar.header(Url.parse("https://sub.example.com/areaway")) == ""
    assert jar.header(Url.parse("https://badexample.com/area/child")) == ""
    assert jar.set_cookie(secure, "private=removed; Domain=example.com; Secure; Max-Age=0")
    assert jar.header(secure) == ""


def test_cookies_cannot_target_public_suffixes_or_other_domains():
    jar = CookieJar()
    source = Url.parse("https://student.github.io/")
    assert jar.set_cookie(source, "example=1; Domain=github.io") is None
    assert jar.set_cookie(source, "example=1; Domain=other.example") is None
    assert jar.set_cookie(source, "old=1; Expires=Wed, 01 Jan 2003 00:00:00 GMT")
    assert jar.header(source) == ""
