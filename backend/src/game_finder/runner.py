"""Search Bay Area BiblioCommons libraries for a video game across consoles, with availability and driving distance.

Services run from /home/user/workspace (the repo root). Conventions:

- Persistent state (anything written and read across runs -- cursors,
  caches, snapshots, user records): read and write it under ``DATA_DIR``
  (defined below), never a hardcoded ``data/.apps/game-finder/`` at the call
  site. ``DATA_DIR`` defaults to ``data/.apps/game-finder/`` but honors the
  ``GAME_FINDER_DATA_DIR`` env var, so an editing agent can point a throwaway
  instance at a *copy* of the data instead of the live store (see the
  update-app skill). Do NOT use ``Path(__file__)``-based paths for
  state -- the bug to avoid is one process writing to
  ``/home/user/workspace/runtime/...`` while another reads from
  ``/home/user/workspace/libs/<pkg>/runtime/...``.
- Static assets shipped alongside this file (templates, default
  configs, bundled JSON): ``Path(__file__).parent / "assets/..."`` is
  fine and is the right pattern.
- Listen port: bind ``PORT`` (defined below), which defaults to this
  service's assigned port but honors the ``GAME_FINDER_PORT`` env var, so
  an editing agent can boot a throwaway instance on a *spare* port
  alongside the live one (see the update-app skill). Never hardcode
  the port at the ``run_simple`` call.

This is a synchronous Flask app served by the threaded Werkzeug server.
The system_interface proxy at ``/service/game-finder/`` rewrites absolute
paths in served HTML and installs a scoped service worker that prepends
the prefix to the page's own fetches, so the app can serve at ``/`` and
still work behind the proxy. Use ``flask_sock`` if you need WebSockets.
"""

import json
import os
import urllib.parse
from pathlib import Path

from flask import Flask, Response, request
from library_search.workspace_open import open_in_workspace
from werkzeug.serving import run_simple

from game_finder import games

# Persistent state for this service lives under DATA_DIR. It defaults to
# ``data/.apps/game-finder/`` but is overridable via the ``GAME_FINDER_DATA_DIR`` env var so a
# throwaway instance can run against a *copy* of the data while editing --
# see the update-app skill. Always read/write state through DATA_DIR;
# never hardcode ``data/.apps/game-finder/`` at a call site, or the override is
# bypassed. A writing call site should ``DATA_DIR.mkdir(parents=True,
# exist_ok=True)`` before writing.
DATA_DIR = Path(os.environ.get("GAME_FINDER_DATA_DIR", "data/.apps/game-finder"))

# Listen port. Defaults to this service's assigned port but is overridable via
# the ``GAME_FINDER_PORT`` env var so an editing agent can boot a throwaway
# instance on a spare port next to the live one (see the update-app skill).
# Never hardcode the port at the ``run_simple`` call, or the override is bypassed.
PORT = int(os.environ.get("GAME_FINDER_PORT", "8096"))

app = Flask("game_finder", static_folder=None)


_ASSETS = Path(__file__).parent / "assets"


@app.route("/")
def index() -> Response:
    return Response((_ASSETS / "app.html").read_text(), mimetype="text/html")


@app.route("/api/search")
def api_search() -> Response:
    title = (request.args.get("title") or "").strip()
    zip_code = (request.args.get("zip") or "").strip()
    if not title:
        return Response(json.dumps({"error": "Enter a game title to search."}), status=400, mimetype="application/json")

    data_dir = app.config.get("game_finder_data_dir", DATA_DIR)
    fetcher = app.config.get("game_finder_fetcher")
    result = games.run_search(title, zip_code, data_dir, fetcher=fetcher)
    payload = {
        "game_title": result.game_title,
        "distances_available": result.distances_available,
        "holdings": [
            {
                "system": h.system,
                "branch": h.branch,
                "drive_miles": h.drive_miles,
                "drive_minutes": h.drive_minutes,
                "record_url": h.record_url,
                "consoles": [c.model_dump() for c in h.consoles],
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
    opener = app.config.get("game_finder_opener", open_in_workspace)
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
