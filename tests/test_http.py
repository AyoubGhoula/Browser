from datetime import UTC, datetime, timedelta
import ssl

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from browser.net.http_fetcher import HttpError, HttpFetcher
from browser.net.messages import Request
from browser.net.url import Url
from browser.trace.trace_log import Step, TraceLog


@pytest.fixture
def fetcher():
    client = HttpFetcher()
    yield client
    client.close()


@pytest.mark.parametrize("path", ["/fixed", "/chunked", "/eof"])
def test_http_body_framing(fetcher, site, path):
    log = TraceLog()
    response = fetcher.fetch(Request("GET", Url.parse(site + path), {}), log)
    assert response.status == 200
    assert response.body == b"hello"
    assert [event.step for event in log.events if event.step is not Step.DNS] == [Step.TCP, Step.REQUEST, Step.RESPONSE]
    assert "Body received: 5 bytes" in log.events[-1].detail


def test_404_remains_a_response(fetcher, site):
    response = fetcher.fetch(Request("GET", Url.parse(site + "/missing"), {}), TraceLog())
    assert response.status == 404
    assert response.headers["content-length"] == ["9"]
    assert response.header("CONTENT-TYPE") == "text/plain"
    assert response.body == b"Not found"


def test_keep_alive_with_multiple_body_types(fetcher, site):
    log = TraceLog()
    for path in ("/chunked", "/fixed"):
        assert fetcher.fetch(Request("GET", Url.parse(site + path), {}), log).body == b"hello"
    assert [event.step for event in log.events].count(Step.TCP) == 1
    assert [event.step for event in log.events].count(Step.REQUEST) == 2


def test_idle_socket_is_reopened(fetcher, site):
    log = TraceLog()
    for path in ("/idle-close", "/fixed"):
        assert fetcher.fetch(Request("GET", Url.parse(site + path), {}), log).body == b"hello"
    assert any("idle connection closed" in event.detail for event in log.events)


@pytest.fixture
def tls_contexts(tmp_path):
    now = datetime.now(UTC)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    certificate = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False).sign(key, hashes.SHA256())
    )
    cert_file = tmp_path / "certificate.pem"
    key_file = tmp_path / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_file, key_file)
    return server, ssl.create_default_context(cafile=str(cert_file))


def test_https_certificate_and_name_verification(serve, tls_contexts, fetcher):
    server, trust = tls_contexts
    origin = serve(server)
    trusted = HttpFetcher(ssl_context=trust)
    try:
        url = Url.parse(f"https://localhost:{origin.server_port}/fixed")
        log = TraceLog()
        assert trusted.fetch(Request("GET", url, {}), log).body == b"hello"
        assert any(event.step is Step.TLS for event in log.events)
        with pytest.raises(HttpError, match="TLS certificate verification failed"):
            fetcher.fetch(Request("GET", url, {}), TraceLog())
        mismatched = Url.parse(f"https://127.0.0.1:{origin.server_port}/fixed")
        with pytest.raises(HttpError, match="TLS certificate verification failed"):
            trusted.fetch(Request("GET", mismatched, {}), TraceLog())
    finally:
        trusted.close()
