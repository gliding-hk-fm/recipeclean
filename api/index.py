"""Vercel entrypoint.

Vercel turns every .py file in /api into a function, at its file path, and
accepts a `handler` class derived from BaseHTTPRequestHandler. vercel.json
rewrites /* to this file, so the deployed site behaves like `--serve`.

Nothing here is Vercel-specific beyond that: it is the same extract + render
path the CLI and the local server use.
"""

import os
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import recipeclean as rc  # noqa: E402  (path has to be set first)


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        query = parse_qs(urlparse(self.path).query)
        url = (query.get("u") or [""])[0].strip()
        if not url:
            self._send(200, rc.HOME.format(css=rc.CSS))
            return
        try:
            recipe = rc.extract(url)
            page = rc.render(recipe, image_uri=rc.inline_image(recipe.image))
        except rc.CleanError as e:
            self._send(422, rc.render_error(str(e), url))
            return
        except Exception as e:  # noqa: BLE001 - never show a traceback
            self._send(500, rc.render_error("Something broke while cleaning that page.", repr(e)))
            return
        self._send(200, page)

    def _send(self, code: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("  %s\n" % (fmt % args))
