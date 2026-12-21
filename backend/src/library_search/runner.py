"""Search Bay Area BiblioCommons library catalogs at once for a book, with copies and driving distance.

Services run from /home/user/workspace (the repo root). Conventions:

- Persistent state (anything written and read across runs -- cursors,
  caches, snapshots, user records): read and write it under ``DATA_DIR``
  (defined below), never a hardcoded ``data/.apps/library-search/`` at the call
  site. ``DATA_DIR`` defaults to ``data/.apps/library-search/`` but honors the
  ``LIBRARY_SEARCH_DATA_DIR`` env var, so an editing agent can point a throwaway
  instance at a *copy* of the data instead of the live store (see the
  update-app skill). Do NOT use ``Path(__file__)``-based paths for
  state -- the bug to avoid is one process writing to
  ``/home/user/workspace/runtime/...`` while another reads from
  ``/home/user/workspace/libs/<pkg>/runtime/...``.
- Static assets shipped alongside this file (templates, default
  configs, bundled JSON): ``Path(__file__).parent / "assets/..."`` is
  fine and is the right pattern.
- Listen port: bind ``PORT`` (defined below), which defaults to this
  service's assigned port but honors the ``LIBRARY_SEARCH_PORT`` env var, so
  an editing agent can boot a throwaway instance on a *spare* port
  alongside the live one (see the update-app skill). Never hardcode
  the port at the ``run_simple`` call.

This is a synchronous Flask app served by the threaded Werkzeug server.
The system_interface proxy at ``/service/library-search/`` rewrites absolute
paths in served HTML and installs a scoped service worker that prepends
the prefix to the page's own fetches, so the app can serve at ``/`` and
still work behind the proxy. Use ``flask_sock`` if you need WebSockets.
"""

import json
import os
import urllib.parse
from pathlib import Path

from flask import Flask, Response, request
from werkzeug.serving import run_simple

from library_search import catalog
from library_search.workspace_open import open_in_workspace

# Persistent state for this service lives under DATA_DIR. It defaults to
# ``data/.apps/library-search/`` but is overridable via the ``LIBRARY_SEARCH_DATA_DIR`` env var so a
# throwaway instance can run against a *copy* of the data while editing --
# see the update-app skill. Always read/write state through DATA_DIR;
# never hardcode ``data/.apps/library-search/`` at a call site, or the override is
# bypassed. A writing call site should ``DATA_DIR.mkdir(parents=True,
# exist_ok=True)`` before writing.
DATA_DIR = Path(os.environ.get("LIBRARY_SEARCH_DATA_DIR", "data/.apps/library-search"))

# Listen port. Defaults to this service's assigned port but is overridable via
# the ``LIBRARY_SEARCH_PORT`` env var so an editing agent can boot a throwaway
# instance on a spare port next to the live one (see the update-app skill).
# Never hardcode the port at the ``run_simple`` call, or the override is bypassed.
PORT = int(os.environ.get("LIBRARY_SEARCH_PORT", "8095"))

app = Flask("library_search", static_folder=None)


_ASSETS = Path(__file__).parent / "assets"


@app.route("/")
def index() -> Response:
    return Response((_ASSETS / "app.html").read_text(), mimetype="text/html")


@app.route("/api/browse")
def api_browse() -> Response:
    # Same overridable data dir / fetcher as the search route, so a test or
    # throwaway instance can supply fixtures and a scratch cache dir.
    data_dir = app.config.get("library_search_data_dir", DATA_DIR)
    fetcher = app.config.get("library_search_fetcher") or catalog.HttpFetcher()
    books = catalog.fetch_trending_shelf(fetcher, data_dir)
    payload = {
        "books": [
            {"title": book.title, "author": book.author, "cover_url": book.cover_url}
            for book in books
        ]
    }
    return Response(json.dumps(payload), mimetype="application/json")


@app.route("/api/search")
def api_search() -> Response:
    title = (request.args.get("title") or "").strip()
    zip_code = (request.args.get("zip") or "").strip()
    want_copies = request.args.get("copies") == "1"
    if not title:
        return Response(json.dumps({"error": "Enter a book title to search."}), status=400, mimetype="application/json")

    # DATA_DIR and the live HttpFetcher are the defaults; both are overridable via
    # app.config so a test (or a throwaway editing instance) can point at a copy of
    # the data and supply fixture responses instead of hitting the live catalogs.
    data_dir = app.config.get("library_search_data_dir", DATA_DIR)
    fetcher = app.config.get("library_search_fetcher")
    result = catalog.run_search(title, zip_code, want_copies, data_dir, fetcher=fetcher)
    payload = {
        "book": result.book.model_dump() if result.book else None,
        "want_copies": want_copies,
        "distances_available": result.distances_available,
        "is_isbn": result.is_isbn,
        "holdings": [
            {
                "system": h.system,
                "branch": h.branch,
                "drive_miles": h.drive_miles,
                "drive_minutes": h.drive_minutes,
                "formats": [catalog.format_label(code) for code in h.formats],
                "record_url": h.record_url,
                "copies_total": h.copies_total,
                "copies_available": h.copies_available,
                "physical_holds": h.physical_holds,
                "digital_status": h.digital_status,
            }
            for h in result.holdings
        ],
    }
    return Response(json.dumps(payload), mimetype="application/json")


def _is_catalog_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname is not None and parsed.hostname.endswith(".bibliocommons.com")


@app.route("/api/open-catalog", methods=["POST"])
def api_open_catalog() -> Response:
    url = (request.args.get("url") or "").strip()
    if not _is_catalog_url(url):
        return Response(json.dumps({"ok": False, "error": "not a catalog url"}), status=400, mimetype="application/json")
    # The workspace opener is overridable via app.config so tests exercise the
    # route without POSTing to the live layout server.
    opener = app.config.get("library_search_opener", open_in_workspace)
    return Response(json.dumps({"ok": opener(url)}), mimetype="application/json")


@app.route("/health")
def health() -> Response:
    return Response('{"status": "ok"}', mimetype="application/json")


def main() -> None:
    run_simple(
        "127.0.0.1", PORT, app, threaded=True, use_reloader=False, use_debugger=False
    )


if __name__ == "__main__":
    main()
