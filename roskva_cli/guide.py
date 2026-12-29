# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Serve the offline operator guide on loopback."""
from .environment import ROOT


def serve_docs(port):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    page = ROOT / "GETTING_STARTED.html"
    if page.is_file():
        content = page.read_bytes()
    else:
        from deployment.webdocs import render
        content = render()

    # Serve only the in-memory guide, never the working or installation directory.
    class Guide(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.partition("?")[0] not in ("/", "/index.html", "/GETTING_STARTED.html"):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(content)

        do_HEAD = do_GET

        def log_message(self, *_):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Guide)
    except OSError as exc:
        raise RuntimeError(f"cannot serve docs on port {port} ({exc.strerror}). "
                           "Try roskva docs --port 0 to choose a free port.") from exc
    with server:
        print(f"Local guide · http://127.0.0.1:{server.server_port}/", flush=True)
        print("Press Ctrl+C to stop the documentation server.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
