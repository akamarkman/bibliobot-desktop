"""Rewind: a movie launch pad -- search and track movies on disc at Bay Area libraries.

Services run from the repo root. Conventions:

- Persistent state (anything written and read across runs): read and write it under
  ``DATA_DIR`` (defined below), never a hardcoded path at the call site. ``DATA_DIR``
  defaults to ``data/.apps/disc-finder`` but honors ``DISC_FINDER_DATA_DIR``, so an
  editing agent can point a throwaway instance at a *copy* of the data (see the
  update-app skill). Do NOT use ``Path(__file__)``-based paths for state.
- Static assets shipped alongside this file: ``Path(__file__).parent / "assets/..."``.
- Listen port: bind ``PORT`` (below), overridable via ``DISC_FINDER_PORT``.

The search half reuses library_search's catalog engine via ``movies.run_search``
(which detects per-format DVD / Blu-ray / 4K availability). The new-arrivals half
reads the log the disc watcher (the disc_movies_watch module) appends to as
it discovers newly-available movies on disc across the Bay Area libraries.

Which library systems are searched (and the default ZIP) come from a user-editable
settings store (``store.py``); a watchlist of starred movies is persisted there too,
and the daily watcher alerts when a watchlisted movie becomes borrowable again.

Poster art, review scores (IMDb / Rotten Tomatoes / Metacritic), and details come
from the movie info resolver (``movie_info.py``: Wikipedia art + OMDb scores).

This is a synchronous Flask app served by the threaded Werkzeug server. The
system_interface proxy at ``/service/disc-finder/`` handles prefixing, so the app
serves at ``/``.
"""

import json
import os
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, Response, request
from library_search import catalog
from library_search.workspace_open import open_in_workspace
from werkzeug.serving import run_simple

from disc_finder import movie_index, movies, store, streaming
from disc_finder.movie_info import MovieInfoResolver

# Persistent state for this app lives under DATA_DIR (overridable via DISC_FINDER_DATA_DIR):
# the distance cache, the movie info cache, the holdings index, settings, watchlist.
DATA_DIR = Path(os.environ.get("DISC_FINDER_DATA_DIR", "data/.apps/disc-finder"))

# The disc watcher records newly-available titles to its own data dir; the arrivals
# feed reads that log. Overridable so a throwaway instance can point at a copy.
ARRIVALS_FILE = Path(
    os.environ.get("DISC_FINDER_ARRIVALS_FILE", "data/.apps/disc-movies-watch/new_movies.json")
)

# Listen port (overridable via DISC_FINDER_PORT).
PORT = int(os.environ.get("DISC_FINDER_PORT", "8097"))

app = Flask("disc_finder", static_folder=None)

_ASSETS = Path(__file__).parent / "assets"

# How many recent arrivals the grid shows.
_ARRIVALS_LIMIT = 30
# Concurrency for poster/rating lookups: snappy but gentle on the upstream APIs.
_LOOKUP_WORKERS = 4


def _data_dir() -> Path:
    return Path(app.config.get("disc_finder_data_dir", DATA_DIR))


def _resolver() -> MovieInfoResolver:
    """The shared movie info resolver, created lazily. Overridable via app.config so
    tests can inject one backed by a fake HTTP getter (no network)."""
    resolver = app.config.get("disc_finder_resolver")
    if resolver is None:
        resolver = MovieInfoResolver(_data_dir() / "movie_info_cache.json")
        app.config["disc_finder_resolver"] = resolver
    return resolver


def _streaming() -> streaming.StreamingClient:
    """The shared streaming (JustWatch) client, created lazily. Overridable via
    app.config so tests inject one backed by a fake poster (no network)."""
    client = app.config.get("disc_finder_streaming")
    if client is None:
        client = streaming.StreamingClient(_data_dir() / "streaming_cache.json")
        app.config["disc_finder_streaming"] = client
    return client


def _json(payload: dict, status: int = 200) -> Response:
    return Response(json.dumps(payload), status=status, mimetype="application/json")


@app.route("/")
def index() -> Response:
    return Response((_ASSETS / "app.html").read_text(), mimetype="text/html")


def _distances(zip_code: str, data_dir: Path, fetcher: "catalog.Fetcher | None") -> dict:
    """Nearest-branch drive info per system id for a ZIP, cached. Empty when no ZIP."""
    if not zip_code:
        return {}
    return catalog._distances_for_zip(fetcher or catalog.HttpFetcher(), zip_code, data_dir)


def _info_payload(info: dict) -> dict:
    """The subset of the resolver's info the client renders (poster, scores, facts)."""
    return {
        "poster_url": info.get("cover"),
        "rating": info.get("rating"),
        "ratings": info.get("ratings") or [],
        "year": info.get("year"),
        "rated": info.get("rated"),
        "runtime": info.get("runtime"),
        "genre": info.get("genre"),
        "director": info.get("director"),
        "actors": info.get("actors"),
        "synopsis": info.get("synopsis"),
        "source_url": info.get("source_url"),
        "imdb_id": info.get("imdb_id"),
        "kind": info.get("kind") or "movie",
        "total_seasons": info.get("total_seasons"),
    }


def _holding_from_index(entry: dict, distances: dict) -> dict:
    distance = distances.get(entry.get("system_id", ""), {})
    return {
        "system": entry.get("library", ""),
        "branch": distance.get("branch"),
        "drive_miles": distance.get("drive_miles"),
        "drive_minutes": distance.get("drive_minutes"),
        "record_url": entry.get("record_url", ""),
        "formats": movie_index._normalize_formats(entry.get("formats")),
    }


def _holding_from_live(holding: movies.DiscHolding) -> dict:
    return {
        "system": holding.system,
        "branch": holding.branch,
        "drive_miles": holding.drive_miles,
        "drive_minutes": holding.drive_minutes,
        "record_url": holding.record_url,
        "formats": [f.model_dump() for f in holding.formats],
    }


def _sort_by_drive(holdings: list[dict]) -> list[dict]:
    return sorted(holdings, key=lambda h: (h["drive_minutes"] is None, h["drive_minutes"] or 0))


def _build_search(title: str, zip_code: str) -> dict:
    """The search / detail payload for a movie title: resolved info (poster, scores,
    facts, synopsis) plus every active library holding it, sorted by drive time.

    Index-first: if the daily-built holdings index already knows the title, serve
    from it with zero BiblioCommons calls (availability as of the last daily refresh,
    surfaced via ``as_of``). On an index miss, one live search, then the holdings are
    cached into the index so the next lookup is free."""
    data_dir = _data_dir()
    fetcher = app.config.get("disc_finder_fetcher")
    active = store.active_library_ids(data_dir)

    entries = movie_index.load_index(data_dir)
    hits = movie_index.find_by_title(entries, title, active)
    if hits:
        titles = [hit.get("title", "") for hit in hits if hit.get("title")]
        movie_title = max(set(titles), key=titles.count) if titles else title
        distances = _distances(zip_code, data_dir, fetcher)
        info = _resolver().resolve(movie_title, fallback=None)
        holdings = _sort_by_drive([_holding_from_index(hit, distances) for hit in hits])
        return {
            "movie_title": movie_title,
            "distances_available": bool(distances),
            "info": _info_payload(info),
            "holdings": holdings,
            "as_of": movie_index.last_checked(hits),
        }

    result = movies.run_search(title, zip_code, data_dir, fetcher=fetcher, library_ids=active)
    movie_index.upsert_entries(data_dir, movie_index.entries_from_search_result(result))
    info = _resolver().resolve(result.movie_title or title, fallback=None)
    holdings = _sort_by_drive([_holding_from_live(h) for h in result.holdings])
    return {
        "movie_title": result.movie_title,
        "distances_available": result.distances_available,
        "info": _info_payload(info),
        "holdings": holdings,
        "as_of": None,
    }


@app.route("/api/search")
def api_search() -> Response:
    title = (request.args.get("title") or "").strip()
    zip_code = (request.args.get("zip") or "").strip()
    if not title:
        return _json({"error": "Enter a movie title to search."}, status=400)
    return _json(_build_search(title, zip_code))


@app.route("/api/movie")
def api_movie() -> Response:
    """Full detail for one movie (the arrivals/browse/watchlist detail popup):
    resolved info (poster, scores, synopsis, cast) plus every active library that
    holds it. Index-only -- it never triggers a live catalog sweep in the popup's
    request path, so opening a detail is always fast; a title the index has not seen
    yet returns no holdings (the user can search it to fetch them)."""
    title = (request.args.get("title") or "").strip()
    zip_code = (request.args.get("zip") or "").strip()
    if not title:
        return _json({"error": "Enter a movie title."}, status=400)

    data_dir = _data_dir()
    fetcher = app.config.get("disc_finder_fetcher")
    active = store.active_library_ids(data_dir)
    hits = movie_index.find_by_title(movie_index.load_index(data_dir), title, active)
    movie_title = title
    if hits:
        titles = [hit.get("title", "") for hit in hits if hit.get("title")]
        movie_title = max(set(titles), key=titles.count) if titles else title
    distances = _distances(zip_code, data_dir, fetcher) if hits else {}
    info = _resolver().resolve(movie_title, fallback=None)
    holdings = _sort_by_drive([_holding_from_index(hit, distances) for hit in hits])
    return _json(
        {
            "movie_title": movie_title,
            "distances_available": bool(distances),
            "info": _info_payload(info),
            "holdings": holdings,
            "as_of": movie_index.last_checked(hits),
            "record_url": holdings[0]["record_url"] if holdings else "",
        }
    )


def _load_arrivals(active_names: "frozenset[str] | None", index_by_url: dict[str, dict]) -> list[dict]:
    arrivals_file = app.config.get("disc_finder_arrivals_file", ARRIVALS_FILE)
    try:
        data = json.loads(Path(arrivals_file).read_text())
    except (FileNotFoundError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    # The log records one entry per library per title. Restrict to the active library
    # systems, keep each title once (the copy with the most availability wins, ties
    # broken toward most recently seen). Availability is overlaid from the daily
    # holdings index when the record is known, so the feed shows current copies.
    best_by_title: dict[str, dict] = {}
    for movie in data:
        if active_names is not None and (movie.get("library") or "") not in active_names:
            continue
        key = store.title_key(movie.get("title", ""))
        if not key:
            continue
        fresh = index_by_url.get(movie.get("record_url", ""))
        overlaid = (
            {**movie, "formats": fresh.get("formats", []), "total": fresh.get("total", 0), "available": fresh.get("available", 0)}
            if fresh is not None
            else movie
        )
        current = best_by_title.get(key)
        rank = (overlaid.get("available", 0), overlaid.get("first_seen", ""))
        if current is None or rank > (current.get("available", 0), current.get("first_seen", "")):
            best_by_title[key] = overlaid
    return sorted(best_by_title.values(), key=lambda g: g.get("first_seen", ""), reverse=True)


def _arrivals_last_checked() -> "str | None":
    arrivals_file = Path(app.config.get("disc_finder_arrivals_file", ARRIVALS_FILE))
    try:
        mtime = arrivals_file.stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


# A library disc title that names a season / complete set is a box set even if the
# info lookup didn't classify it (e.g. "Breaking Bad: The Complete Series").
_BOX_SET_TITLE_RE = re.compile(
    r"complete series|complete season|the complete|season\s+\d|seasons?\s+\d|first season|final season",
    re.IGNORECASE,
)


def _is_box_set(tile: dict) -> bool:
    """Whether an info-resolved tile is a TV box set: an OMDb-classified series with
    a real season count, or a title that literally names a season / complete set.
    (A bare 'series' with no season count is treated as a movie -- it's usually a
    mis-hit, e.g. a documentary that shares a name with some TV series.)"""
    if tile.get("kind") == "series" and tile.get("total_seasons"):
        return True
    return bool(_BOX_SET_TITLE_RE.search(tile.get("title", "")))


def _with_info(tile: dict) -> dict:
    """Attach a poster + review scores + a few facts to a grid tile, by title."""
    info = _resolver().resolve(tile.get("title", ""), fallback=tile.get("cover_url") or None)
    return {
        **tile,
        "cover_url": info.get("cover"),
        "rating": info.get("rating"),
        "ratings": info.get("ratings") or [],
        "year": info.get("year"),
        "rated": info.get("rated"),
        "genre": info.get("genre"),
        "kind": info.get("kind") or "movie",
        "total_seasons": info.get("total_seasons"),
    }


def _resolve_infos(items: list[dict]) -> list[dict]:
    """Attach poster + rating to each tile, concurrently (cached after first load)."""
    if not items:
        return items
    with ThreadPoolExecutor(max_workers=_LOOKUP_WORKERS) as pool:
        return list(pool.map(_with_info, items))


@app.route("/api/arrivals")
def api_arrivals() -> Response:
    data_dir = _data_dir()
    active_names = frozenset(
        catalog._SYSTEM_NAME[i] for i in store.active_library_ids(data_dir)
    )
    entries = movie_index.load_index(data_dir)
    index_by_url = {entry["record_url"]: entry for entry in entries if entry.get("record_url")}
    arrivals = _load_arrivals(active_names, index_by_url)[:_ARRIVALS_LIMIT]
    # TV box sets get their own tab, so keep the movie arrivals grid movies-only.
    arrivals = [a for a in _resolve_infos(arrivals) if not _is_box_set(a)]
    last_checked = movie_index.last_checked(entries) or _arrivals_last_checked()
    return _json({"arrivals": arrivals, "last_checked": last_checked})


@app.route("/api/browse")
def api_browse() -> Response:
    """The 'available now near me' view: every movie the index says is borrowable
    right now at an active library, one entry per title at its nearest such library.
    Reads the index only -- no BiblioCommons calls."""
    data_dir = _data_dir()
    zip_code = (request.args.get("zip") or "").strip()
    fetcher = app.config.get("disc_finder_fetcher")
    active = store.active_library_ids(data_dir)
    entries = movie_index.load_index(data_dir)
    distances = _distances(zip_code, data_dir, fetcher)
    drive_minutes_by_system = {sid: info.get("drive_minutes") for sid, info in distances.items()}
    picks = movie_index.pick_nearest_available(entries, active, drive_minutes_by_system)

    def _tile(entry: dict) -> dict:
        distance = distances.get(entry.get("system_id", ""), {})
        return {
            "title": entry.get("title", ""),
            "library": entry.get("library", ""),
            "record_url": entry.get("record_url", ""),
            "formats": movie_index._normalize_formats(entry.get("formats")),
            "total": entry.get("total", 0),
            "available": entry.get("available", 0),
            "branch": distance.get("branch"),
            "drive_miles": distance.get("drive_miles"),
            "drive_minutes": distance.get("drive_minutes"),
        }

    # Box sets live in their own tab; "available now" stays movies-only.
    movies_out = [m for m in _resolve_infos([_tile(entry) for entry in picks]) if not _is_box_set(m)]
    return _json({"movies": movies_out, "last_checked": movie_index.last_checked(entries)})


def _one_per_title(entries: list[dict], active_ids: "frozenset[str]") -> list[dict]:
    """One index entry per title among active libraries -- the copy with the most
    available (ties toward most total). Unlike the browse selection, this keeps
    titles that are fully checked out (box sets are few; we show them all)."""
    best_by_title: dict[str, dict] = {}
    for entry in entries:
        if entry.get("system_id") not in active_ids:
            continue
        key = store.title_key(entry.get("title", ""))
        if not key:
            continue
        current = best_by_title.get(key)
        rank = (entry.get("available", 0), entry.get("total", 0))
        if current is None or rank > (current.get("available", 0), current.get("total", 0)):
            best_by_title[key] = entry
    return list(best_by_title.values())


@app.route("/api/boxsets")
def api_boxsets() -> Response:
    """The 'Box sets' view: every TV series the libraries hold on disc (whether
    borrowable now or not), one entry per title. A title counts as a box set when
    the info resolver classifies it as a TV series (OMDb type=series). Reads the
    index only -- no BiblioCommons calls."""
    data_dir = _data_dir()
    zip_code = (request.args.get("zip") or "").strip()
    fetcher = app.config.get("disc_finder_fetcher")
    active = store.active_library_ids(data_dir)
    entries = movie_index.load_index(data_dir)
    distances = _distances(zip_code, data_dir, fetcher)

    def _tile(entry: dict) -> dict:
        distance = distances.get(entry.get("system_id", ""), {})
        return {
            "title": entry.get("title", ""),
            "library": entry.get("library", ""),
            "record_url": entry.get("record_url", ""),
            "formats": movie_index._normalize_formats(entry.get("formats")),
            "total": entry.get("total", 0),
            "available": entry.get("available", 0),
            "branch": distance.get("branch"),
            "drive_miles": distance.get("drive_miles"),
            "drive_minutes": distance.get("drive_minutes"),
        }

    tiles = _resolve_infos([_tile(entry) for entry in _one_per_title(entries, active)])
    box_sets = [t for t in tiles if _is_box_set(t)]
    return _json({"movies": box_sets, "last_checked": movie_index.last_checked(entries)})


@app.route("/api/streaming")
def api_streaming() -> Response:
    """Where a title streams / rents / sells online (JustWatch), for the detail
    popup's 'Where to stream' row. Lazy (called only when a popup opens) so it never
    slows the grids. Best-effort: a network failure returns an unchecked empty set."""
    title = (request.args.get("title") or "").strip()
    if not title:
        return _json({"error": "A title is required."}, status=400)
    year_raw = (request.args.get("year") or "").strip()
    year = int(year_raw) if year_raw.isdigit() else None
    prefer_show = (request.args.get("kind") or "").strip() == "series"
    offers = _streaming().offers(title, year=year, prefer_show=prefer_show)
    my_services = store.load_settings(_data_dir()).get("my_services", [])
    return _json({"offers": offers, "my_services": my_services})


@app.route("/api/watchlist", methods=["GET", "POST", "DELETE"])
def api_watchlist() -> Response:
    data_dir = _data_dir()
    if request.method == "GET":
        entries = store.load_watchlist(data_dir)
        enriched = _resolve_infos(
            [{**entry, "cover_url": entry.get("cover") or ""} for entry in entries]
        )
        return _json({"watchlist": enriched})

    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()
    if not title:
        return _json({"error": "A movie title is required."}, status=400)
    if request.method == "POST":
        entries = store.add_to_watchlist(
            data_dir, title, (body.get("record_url") or "").strip(), (body.get("cover") or "").strip()
        )
    else:  # DELETE
        entries = store.remove_from_watchlist(data_dir, title)
    return _json({"watchlist": [{"title": e["title"]} for e in entries]})


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings() -> Response:
    data_dir = _data_dir()
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        requested = body.get("active_libraries")
        active = (
            requested
            if isinstance(requested, list)
            else store.load_settings(data_dir)["active_libraries"]
        )
        requested_services = body.get("my_services")
        settings = store.save_settings(
            data_dir,
            active,
            str(body.get("default_zip") or ""),
            my_services=requested_services if isinstance(requested_services, list) else None,
        )
    else:
        settings = store.load_settings(data_dir)
    return _json(
        {
            "available": store.available_libraries(),
            "active_libraries": settings["active_libraries"],
            "default_zip": settings["default_zip"],
            "my_services": settings["my_services"],
            "streaming_services": list(streaming.COMMON_SERVICES),
        }
    )


@app.route("/api/suggest")
def api_suggest() -> Response:
    query = (request.args.get("q") or "").strip()
    if len(query) < 2:
        return _json({"suggestions": []})
    return _json({"suggestions": _resolver().suggest(query)})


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
        return _json({"ok": False, "error": "not a catalog url"}, status=400)
    opener = app.config.get("disc_finder_opener", open_in_workspace)
    return _json({"ok": opener(url)})


@app.route("/health")
def health() -> Response:
    return Response('{"status": "ok"}', mimetype="application/json")


def main() -> None:
    run_simple("127.0.0.1", PORT, app, threaded=True, use_reloader=False, use_debugger=False)


if __name__ == "__main__":
    main()
