"""Vercel entrypoint.

Vercel turns every .py file in /api into a function at its file path, and
accepts a `handler` class derived from BaseHTTPRequestHandler. vercel.json
rewrites /* here, so the deployed site behaves like `--serve`.

Everything it answers with comes from recipeclean.py: home_page(), extract(),
render(), clean_upload(). If that import ever fails, the page says why instead
of Vercel's bare "a function needed by this page failed".
"""

import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.getcwd())


def _load():
    try:
        import recipeclean  # noqa: PLC0415
        return recipeclean, ""
    except Exception:  # noqa: BLE001 - the reason is the whole point here
        return None, traceback.format_exc()


rc, IMPORT_ERROR = _load()


def _explain() -> str:
    from html import escape  # noqa: PLC0415

    return (
        "<!doctype html><meta charset=utf-8><title>import failed</title>"
        "<pre style='font:14px/1.5 ui-monospace,monospace;padding:24px;"
        "white-space:pre-wrap'>recipeclean.py could not be imported:\n\n"
        + escape(IMPORT_ERROR)
        + "</pre>"
    )


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if IMPORT_ERROR:
            self._send(500, _explain())
            return
        url = (parse_qs(urlparse(self.path).query).get("u") or [""])[0].strip()
        if not url:
            self._send(200, rc.home_page())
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

    def do_POST(self) -> None:  # noqa: N802
        if IMPORT_ERROR:
            self._send(500, _explain())
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length else b""
        try:
            code, page = rc.clean_upload(self.headers.get("Content-Type") or "", body)
        except Exception as e:  # noqa: BLE001
            code, page = 500, rc.render_error("Something broke while cleaning that file.", repr(e))
        self._send(code, page)

    def _send(self, code: int, body: str) -> None:
        data = body.encode("utf-8", "replace")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("  %s\n" % (fmt % args))
