"""Disposable HTTPS pages and origin-preserving proxies for monitoring tests."""

import base64
import http.client
import ssl
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

PAGE = b"""<!doctype html><meta charset=utf-8><title>Burbot browser fixture</title>
<link rel="stylesheet" href="/fixture.css">
<h1 id="notice">Waiting for script</h1><p id="font">A</p>
<img id="pixel" src="/pixel.png"><img id="vector" src="/vector.svg">
<img id="missing" src="/missing.png"><input type="password" value="fixture-private">
<script>fetch("/value").then(r => r.text()).then(value => {
  document.querySelector("#notice").textContent = value;
});</script>
"""
PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNQyZgEAAHSAR9ziBBNAAAAAElFTkSuQmCC"
)
# One original triangular A glyph, also used in the Firefox snapshot viewer tests.
FONT = base64.b64decode(
    "d09GRgABAAAAAAJ8AAoAAAAAAugAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAABPUy8yAAABZAAAAC4AAABgRSFENWNtYX"
    "AAAAGcAAAAKQAAADQADACUZ2x5ZgAAAdAAAAAaAAAAGgItOSVoZWFkAAAA9AAAADYAAAA2L8qKzmhoZWEAAAEsAAAA"
    "HwAAACQFegGwaG10eAAAAZQAAAAGAAAABgJ2AABsb2NhAAAByAAAAAYAAAAGAA0AAG1heHAAAAFMAAAAFgAAACAABA"
    "AFbmFtZQAAAewAAAB+AAAA2NoANQtwb3N0AAACbAAAAA8AAAAmACgAAAABAAAAAQAA8vwc8V8PPPUAAwPoAAAAAOcu"
    "I5kAAAAA5y4jmQAeAAACOgK8AAAAAwACAAAAAAAAeJxjYGRgYFb4b8HAwBTBIMcgx2TFABRBAYwAOz0CMAB4nGNgZG"
    "BgYGJgZgDRIBYaAAAA+QAKAAB4nGNgZopgnMDAysDCQBgwInPsgQBIOTI4Miv8t2BgYFZgOIGmXoGBAQDBXwTcAAAC"
    "WAAAAB4AAHicY2BgYGJgYGAGYhEgyQimWRgUgDQLEIL4jv//Q8j/B8B8BgBSlwadAAAAAAAAAAANAAAAAQAeAAACOg"
    "K8AAIAADMBAR4BDgEOArz9RAAAeJxVij0Kg0AQRt/qosSENIJYiaewF3IC8QIiiwpW60+ZsztrtthM8c2bNx+Q8UXh"
    "RvG6001EKteP48DrgBOe5PJV+iGmpPIc8abxHAdeB5xQ8GntOC+nqXuz7Z2ZjnWwXjlDi2VkZuHEUNNLbux0sicOVg"
    "Zp/Ld85wI8/hoEAAB4nGNgYsAPQPIqAACeACkA"
)
SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8">'
    b'<rect width="8" height="8"/></svg>'
)
STATIC = {
    "/fixture.css": (
        "text/css",
        b"""@font-face{font-family:Fixture;src:url(/letter.woff)}
#font{font-family:Fixture}#notice{color:rgb(18,52,86)}""",
    ),
    "/pixel.png": ("image/png", PIXEL),
    "/vector.svg": ("image/svg+xml", SVG),
    "/letter.woff": ("font/woff", FONT),
}
UPSTREAMS = {"burbot-api.test": ("bot", 8000), "burbot-storage.test": ("minio", 9000)}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Presigned URLs and agent credentials stay out of test logs.
        pass

    def reply(self, code, content_type="text/plain", data=b"", **headers):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def proxy(self, upstream):
        # Keep the signed Host, path, query and length on MinIO PUTs.
        connection = http.client.HTTPConnection(*upstream, timeout=30)
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        headers = {key: value for key, value in self.headers.items() if key.lower() != "connection"}
        try:
            connection.request(self.command, self.path, body=data, headers=headers)
            response = connection.getresponse()
            body = response.read()
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in {"transfer-encoding", "connection", "content-length"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            connection.close()

    def do_GET(self):
        host = self.headers.get("Host")
        if host in UPSTREAMS:
            self.proxy(UPSTREAMS[host])
            return
        path = urlsplit(self.path).path
        print(host, path, flush=True)
        if host != "example.org":
            self.reply(404)
        elif path == "/blocked-redirect":
            self.reply(302, Location="https://denied.example.org/redirect-target")
        elif path in ("/fixture", "/retry"):
            if path == "/retry" and not Path("/tmp/resume-retry").exists():
                time.sleep(45)
            self.reply(200, "text/html; charset=utf-8", PAGE)
        elif path == "/value":
            time.sleep(0.15)
            self.reply(200, "text/plain; charset=utf-8", b"Rendered by Firefox")
        elif path in STATIC:
            self.reply(200, *STATIC[path])
        else:
            self.reply(404)

    do_HEAD = do_GET
    do_POST = do_GET
    do_PUT = do_GET
    do_OPTIONS = do_GET


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 443), Fixture)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain("/test-config/fixture.pem", "/test-config/fixture-key.pem")
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
