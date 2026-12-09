import base64
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest


GIF = base64.b64decode("R0lGODlhAQABAIABAAAAAP///yH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==")


class OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers.items())))
        if self.path == "/fixed":
            self.reply(body=b"hello")
        elif self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"2;part=1\r\nhe\r\n3\r\nllo\r\n0\r\nX-Example: done\r\n\r\n")
        elif self.path == "/eof":
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"hello")
        elif self.path == "/idle-close":
            self.reply(body=b"hello")
            self.close_connection = True
        elif self.path in {"/loop-a", "/loop-b"}:
            self.reply(302, headers=[("Location", "/loop-b" if self.path.endswith("a") else "/loop-a")])
        elif self.path.startswith("/redirect/"):
            count = int(self.path.rsplit("/", 1)[1])
            self.reply(307, headers=[("Location", f"/redirect/{count + 1}")])
        elif self.path == "/start":
            self.reply(301, headers=[("Location", "course/page")])
        elif self.path == "/course/page":
            self.reply(body=(
                '<!doctype html><html><head><title>La leçon</title><link rel="stylesheet" href="site.css">'
                '<script>document.body.innerText="script ran"</script></head><body>'
                '<a href="next" style="position:absolute;left:18px;top:20px">Page suivante</a>'
                '<p style="margin-top:55px">français, café</p>'
                '<iframe src="/blocked"></iframe><img src="one.gif"><img src="two.gif">'
                '</body></html>'
            ).encode("iso-8859-1"), headers=[("Content-Type", "text/html; charset=iso-8859-1")])
        elif self.path == "/course/site.css":
            host, port = self.server.server_address
            self.reply(body=f'@import url("http://{host}:{port}/blocked"); p {{ color: #18334f; }}'.encode(),
                       headers=[("Content-Type", "text/css")])
        elif self.path == "/images":
            self.reply(body=b'<img src="/course/one.gif"><img srcset="/course/two.gif 1x">',
                       headers=[("Content-Type", "text/html")])
        elif self.path == "/large":
            self.reply(body=b"<!doctype html><!--" + b"x" * (2 * 1024 * 1024) + b"--><p>La le\xe7on</p>",
                       headers=[("Content-Type", "text/html; charset=iso-8859-1")])
        elif self.path in {"/course/one.gif", "/course/two.gif"}:
            self.reply(body=GIF, headers=[("Content-Type", "image/gif")])
        elif self.path == "/course/next":
            self.reply(body=b"<p>Next page</p>", headers=[("Content-Type", "text/html")])
        elif self.path in {"/fresh", "/validate", "/no-store", "/vary"}:
            mode = {"/fresh": "max-age=60", "/validate": "no-cache, max-age=3600", "/no-store": "no-store, max-age=3600",
                    "/vary": "max-age=3600"}[self.path]
            headers = [("Cache-Control", mode), ("ETag", '"lecture"'), ("Last-Modified", "Wed, 01 Jan 2025 00:00:00 GMT")]
            if self.path == "/vary":
                headers.append(("Vary", "Cookie"))
            if self.headers.get("If-None-Match") == '"lecture"':
                self.reply(304, headers=headers)
            else:
                self.reply(body=(self.headers.get("Cookie") or "Stored page").encode(), headers=headers)
        elif self.path == "/set-cookie":
            self.reply(headers=[("Set-Cookie", "course=network; Path=/"), ("Set-Cookie", "chapter=8; Path=/section")])
        elif self.path in {"/echo-cookie", "/section/echo-cookie"}:
            self.reply(body=(self.headers.get("Cookie") or "No cookie").encode(), headers=[("Content-Type", "text/plain")])
        elif self.path == "/protected":
            if self.headers.get("Authorization") == "Basic YXlvdWI6ZGVtbw==":
                self.reply(body=b"Welcome", headers=[("Content-Type", "text/plain")])
            else:
                self.reply(401, body=b"Sign-in required", headers=[("WWW-Authenticate", 'Basic realm="Course, demo"')])
        else:
            self.reply(404, body=b"Not found", headers=[("Content-Type", "text/plain")])

    def reply(self, status=200, body=b"", headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def serve():
    servers = []

    def start(context: ssl.SSLContext | None = None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
        server.requests = []
        if context:
            server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        servers.append((server, thread))
        return server

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def origin(serve):
    return serve()


@pytest.fixture
def site(origin):
    return f"http://127.0.0.1:{origin.server_port}"
