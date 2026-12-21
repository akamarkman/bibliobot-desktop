"""Daily watch for newly-acquired movies on disc (DVD / Blu-ray / 4K) across the
Bay Area BiblioCommons libraries, delivering new arrivals as a chat message.

Source: each library's BiblioCommons gateway RSS search, queries "dvd" and
"blu-ray", sorted newly-acquired, kept to DVD/BLURAY formats. Each candidate record
is confirmed to have a disc edition via the shared disc_finder format detection.
Records already seen (by URL) are skipped, so only genuinely new discs are reported.
State lives under DATA_DIR/seen.json.

Usage:
  uv run --no-sync --project system/apps/disc_finder disc-movies-watch --once            # one check, deliver to chat
  uv run --no-sync --project system/apps/disc_finder disc-movies-watch --once --no-deliver  # print only (testing)
  uv run --no-sync --project system/apps/disc_finder disc-movies-watch --backfill        # seed the arrivals feed
  uv run --no-sync --project system/apps/disc_finder disc-movies-watch --daemon          # loop, once per day
"""

import argparse
import json
import os
import re
import subprocess
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from library_search import catalog
from library_search.catalog import Fetcher, HttpFetcher

from disc_finder import movie_index, movies, store
from disc_finder.movie_info import MovieInfoResolver

DATA_DIR = Path(os.environ.get("DISC_WATCH_DATA_DIR", "data/.apps/disc-movies-watch"))
# The Rewind app owns the watchlist + active-library settings; the watch reads them
# from there. Overridable so a test/throwaway run can point at a copy.
DISC_FINDER_DATA_DIR = Path(os.environ.get("DISC_FINDER_DATA_DIR", "data/.apps/disc-finder"))
# The chat the daily digest is delivered to.
_CHAT_AGENT = os.environ.get("DISC_WATCH_CHAT_AGENT") or os.environ.get("MNGR_AGENT_NAME", "bibliobots")
_MAX_DIGEST = 20
# Fire daily at 6 PM Pacific (DST-aware).
_RUN_TZ = ZoneInfo("America/Los_Angeles")
_RUN_HOUR = 18

# The BiblioCommons feed format fields that denote a physical disc.
_DISC_FORMATS = frozenset({"DVD", "BLURAY"})
_FEED_TERMS = ("dvd", "blu-ray")


def _seconds_until_next_run() -> float:
    now = datetime.now(_RUN_TZ)
    target = now.replace(hour=_RUN_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _feed_url(library_id: str, term: str) -> str:
    return (
        f"https://gateway.bibliocommons.com/v2/libraries/{library_id}"
        f"/rss/search?query={urllib.parse.quote(term)}"
        f"&searchType=smart&sort=newly_acquired"
    )


def _feed_movies(fetcher: Fetcher, library_id: str) -> list[dict]:
    """Newly-acquired disc items (title, record_url, cover_url) for a library,
    de-duplicated by record URL across the DVD and Blu-ray feed queries."""
    by_url: dict[str, dict] = {}
    for term in _FEED_TERMS:
        try:
            root = ET.fromstring(fetcher.get_text(_feed_url(library_id, term)))
        except (catalog.CatalogError, ET.ParseError):
            continue
        for item in root.iter("item"):
            if (item.findtext("format") or "").strip() not in _DISC_FORMATS:
                continue
            url = (item.findtext("link") or "").strip()
            if not url or url in by_url:
                continue
            by_url[url] = {
                "title": (item.findtext("title") or "").strip(),
                "record_url": url,
                "cover_url": (item.findtext("image_url") or "").strip(),
            }
    return list(by_url.values())


def _disc_formats(fetcher: Fetcher, record_url: str) -> list[dict]:
    """Current per-format holdings for a record as [{label, css, total, available}],
    or [] if the fetch failed or the record has no disc edition."""
    try:
        formats = movies._formats_on_record(fetcher.get_text(record_url))
    except catalog.CatalogError:
        return []
    return [
        {"label": label, "css": css, "total": total, "available": available}
        for label, (css, total, available) in formats.items()
    ]


def _load_seen() -> set[str]:
    path = DATA_DIR / "seen.json"
    if path.exists():
        return set(json.loads(path.read_text()))
    return set()


def _save_seen(seen: set[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "seen.json").write_text(json.dumps(sorted(seen), indent=2))


# The Rewind app's "New arrivals" feed reads this log. Cap it so it can't grow
# without bound; the feed only shows the most recent entries anyway.
_ARRIVALS_LOG = "new_movies.json"
_ARRIVALS_MAX = 200


def _log_arrivals(new_movies: list[dict]) -> None:
    if not new_movies:
        return
    path = DATA_DIR / _ARRIVALS_LOG
    try:
        existing = json.loads(path.read_text())
        if not isinstance(existing, list):
            existing = []
    except (FileNotFoundError, ValueError):
        existing = []
    seen_urls = {g.get("record_url") for g in existing}
    today = datetime.now(_RUN_TZ).date().isoformat()
    for movie in new_movies:
        if movie.get("record_url") in seen_urls:
            continue
        existing.append({**movie, "first_seen": today})
        seen_urls.add(movie.get("record_url"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing[-_ARRIVALS_MAX:], indent=2))


def _all_feed_urls(fetcher: Fetcher) -> set[str]:
    """Every current newly-acquired disc record URL across all libraries. Used to
    seed the baseline on first run without fetching each record."""
    urls: set[str] = set()
    for library_id, _ in catalog.LIBRARIES:
        for movie in _feed_movies(fetcher, library_id):
            if movie["record_url"]:
                urls.add(movie["record_url"])
    return urls


def _aggregate(formats: list[dict]) -> tuple[int, int]:
    return sum(f["total"] for f in formats), sum(f["available"] for f in formats)


def find_new_discs(fetcher: Fetcher, seen: set[str]) -> tuple[list[dict], set[str]]:
    """Return (new disc movies, updated seen). A movie is new if its record URL was
    not already seen; only unseen records are fetched (keeps daily load small)."""
    new_movies: list[dict] = []
    updated = set(seen)
    for library_id, name in catalog.LIBRARIES:
        for movie in _feed_movies(fetcher, library_id):
            url = movie["record_url"]
            if not url or url in updated:
                continue
            updated.add(url)
            formats = _disc_formats(fetcher, url)
            if not formats:
                continue
            total, available = _aggregate(formats)
            new_movies.append(
                {
                    "title": movie["title"],
                    "library": name,
                    "system_id": library_id,
                    "record_url": url,
                    "cover_url": movie.get("cover_url", ""),
                    "formats": formats,
                    "total": total,
                    "available": available,
                }
            )
    return new_movies, updated


def _new_arrivals_message(new_movies: list[dict]) -> str | None:
    """The chat message for newly-added discs -- but only about ones borrowable
    now (available > 0), so the daily ping is actionable. Returns None when
    nothing new is borrowable (the checked-out arrivals still went to the grid)."""
    borrowable = [g for g in new_movies if g.get("available", 0) > 0]
    if not borrowable:
        return None
    digest = format_digest(borrowable)
    checked_out = len(new_movies) - len(borrowable)
    if checked_out:
        digest += f"\n\n(+{checked_out} more added but checked out — see the app's arrivals grid.)"
    return digest


def _title_key(title: str) -> str:
    """Normalize a title for grouping: drop a trailing bracket tag and a leading
    article, so "The Lucille Ball Specials" and "Lucille Ball Specials" (and the
    same record listed at several libraries) collapse to one entry."""
    key = re.sub(r"\s*\[[^\]]*\]\s*$", "", title).strip().lower()
    return re.sub(r"^(the|a|an)\s+", "", key)


def _dedupe_by_title(new_movies: list[dict]) -> list[dict]:
    """Collapse the same title held at multiple libraries / as multiple records
    into one entry: keep the most-available copy and note how many libraries."""
    groups: dict[str, list[dict]] = {}
    for movie in new_movies:
        groups.setdefault(_title_key(movie["title"]), []).append(movie)
    out: list[dict] = []
    for entries in groups.values():
        best = max(entries, key=lambda e: e.get("available", 0))
        libraries: list[str] = []
        for entry in entries:
            if entry["library"] not in libraries:
                libraries.append(entry["library"])
        out.append({**best, "libraries": libraries})
    return out


def format_digest(new_movies: list[dict]) -> str:
    movies_ = _dedupe_by_title(new_movies)
    lines = [f"New movies on disc to borrow ({len(movies_)} new since last check):", ""]
    for g in movies_[:_MAX_DIGEST]:
        labels = ", ".join(f["label"] for f in g.get("formats", [])) or "disc"
        avail = f"{g['available']} of {g['total']} available" if g["total"] else "checked in soon"
        others = len(g.get("libraries") or [g["library"]]) - 1
        where = g["library"] if others <= 0 else f"{g['library']} (+{others} more)"
        lines.append(f"- {g['title']} — {where} [{labels}] ({avail})\n  {g['record_url']}")
    if len(movies_) > _MAX_DIGEST:
        lines.append(f"\n…and {len(movies_) - _MAX_DIGEST} more.")
    return "\n".join(lines)


def _deliver(message: str) -> None:
    # --start: the chat is usually dormant between digests, and mngr message drops
    # a message to a stopped agent ("Agent is not running") without it.
    subprocess.run(["uv", "run", "--no-sync", "mngr", "message", "--start", _CHAT_AGENT, "-m", message], check=False)


# Prior disc availability per watchlisted title, so alerts fire only on the
# checked-out -> available transition (not every day a movie stays borrowable).
_WATCHLIST_STATE = "watchlist_availability.json"


def _load_watchlist_state() -> dict[str, bool]:
    path = DATA_DIR / _WATCHLIST_STATE
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return {str(k): bool(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _save_watchlist_state(state: dict[str, bool]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / _WATCHLIST_STATE).write_text(json.dumps(state, indent=2, sort_keys=True))


def _first_available_holding(result: movies.DiscSearchResult) -> "movies.DiscHolding | None":
    """The nearest library holding with a borrowable disc copy, or None. Holdings
    come back sorted by drive time, so the first hit is the closest."""
    for holding in result.holdings:
        if any(f.available > 0 for f in holding.formats):
            return holding
    return None


# The holdings index feeds the app's search / "available now" browse / watchlist
# check. Refreshing availability for every known active-library record is the one
# recurring BiblioCommons cost; cap it (stalest first) as a safety valve.
_INDEX_REFRESH_MAX = 500
_INDEX_REFRESH_WORKERS = 6


def refresh_index(fetcher: Fetcher, disc_finder_data_dir: Path, seed_entries: list[dict]) -> list[dict]:
    """Refresh the holdings index: fold in the just-found new arrivals (already
    fetched -- no extra call), then re-fetch each other known active-library record
    once to update its availability. Returns the merged index."""
    active = store.active_library_ids(disc_finder_data_dir)
    existing = movie_index.load_index(disc_finder_data_dir)
    seed_urls = {entry.get("record_url") for entry in seed_entries}
    stale_first = sorted(
        (
            entry
            for entry in existing
            if entry.get("system_id") in active and entry.get("record_url") not in seed_urls
        ),
        key=lambda entry: entry.get("checked_at", ""),
    )[:_INDEX_REFRESH_MAX]

    def _refreshed(entry: dict) -> "dict | None":
        formats = _disc_formats(fetcher, entry["record_url"])
        if not formats:  # transient failure or no disc now: leave the entry as-is
            return None
        return {
            "record_url": entry["record_url"],
            "system_id": entry.get("system_id", ""),
            "library": entry.get("library", ""),
            "title": entry.get("title", ""),
            "formats": formats,
        }

    with ThreadPoolExecutor(max_workers=_INDEX_REFRESH_WORKERS) as pool:
        refreshed = [entry for entry in pool.map(_refreshed, stale_first) if entry is not None]
    # Seed entries carry a formats list already (from the feed record fetch).
    seeds = [
        {
            "record_url": e["record_url"],
            "system_id": e.get("system_id", ""),
            "library": e.get("library", ""),
            "title": e.get("title", ""),
            "formats": e.get("formats", []),
        }
        for e in seed_entries
    ]
    return movie_index.upsert_entries(disc_finder_data_dir, [*seeds, *refreshed])


def compute_watchlist_alerts(
    fetcher: Fetcher, prior_state: dict[str, bool], data_dir: Path
) -> tuple[list[dict], dict[str, bool]]:
    """Check each watchlisted title's disc availability, reading the holdings index
    (no BiblioCommons calls) for titles it already knows and only falling back to a
    live search for a title the index has never seen (then caching it). Return
    (alerts, new_state): an alert per title that went checked-out -> available since
    the prior state; a first observation just seeds the baseline."""
    watchlist = store.load_watchlist(data_dir)
    active = store.active_library_ids(data_dir)
    entries = movie_index.load_index(data_dir)
    available_by_title = movie_index.titles_available(entries, active)
    known_titles = movie_index.indexed_title_keys(entries)
    alerts: list[dict] = []
    new_state: dict[str, bool] = {}
    discovered: list[dict] = []
    for entry in watchlist:
        title = entry.get("title", "")
        key = store.title_key(title)
        if not key:
            continue
        if key in available_by_title:
            hit = available_by_title[key]
            is_available, library, record_url = True, hit["library"], hit["record_url"]
        elif key in known_titles:
            is_available, library, record_url = False, None, None
        else:
            result = movies.run_search(title, "", data_dir, fetcher=fetcher, library_ids=active)
            discovered.extend(movie_index.entries_from_search_result(result))
            holding = _first_available_holding(result)
            is_available = holding is not None
            library = holding.system if holding else None
            record_url = holding.record_url if holding else None
        new_state[key] = is_available
        if is_available and prior_state.get(key) is False:
            alerts.append({"title": title, "library": library, "record_url": record_url})
    if discovered:
        movie_index.upsert_entries(data_dir, discovered)
    return alerts, new_state


def format_watchlist_alerts(alerts: list[dict]) -> str:
    lines = [
        f"Back in at your library ({len(alerts)} watchlisted {'movie' if len(alerts) == 1 else 'movies'} available now):",
        "",
    ]
    for alert in alerts:
        lines.append(f"- {alert['title']} — {alert['library']}\n  {alert['record_url']}")
    return "\n".join(lines)


def run_watchlist_check(fetcher: Fetcher, deliver: bool, persist: bool, data_dir: Path) -> list[dict]:
    prior_state = _load_watchlist_state()
    alerts, new_state = compute_watchlist_alerts(fetcher, prior_state, data_dir)
    if persist:
        _save_watchlist_state(new_state)
    if alerts:
        message = format_watchlist_alerts(alerts)
        if deliver:
            _deliver(message)
        else:
            print(message)
    return alerts


def warm_info_cache(data_dir: Path) -> int:
    """Resolve poster / scores / kind for every indexed title so the app's read
    paths (arrivals, browse, box sets, search) serve from a warm cache instead of
    paying a cold network lookup on first view -- this is what keeps the Box sets
    tab snappy. Cache-first, so only titles never seen before actually hit the
    network. Returns the number of titles warmed."""
    entries = movie_index.load_index(data_dir)
    titles = sorted({(entry.get("title") or "").strip() for entry in entries if entry.get("title")})
    if not titles:
        return 0
    resolver = MovieInfoResolver(data_dir / "movie_info_cache.json")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda title: resolver.resolve(title, fallback=None), titles))
    return len(titles)


def run_once(fetcher: Fetcher, deliver: bool, persist: bool) -> list[dict]:
    seen = _load_seen()
    first_run = not seen
    if first_run:
        updated = _all_feed_urls(fetcher)
        if persist:
            _save_seen(updated)
        note = (
            f"Rewind disc watch is live — tracking {len(updated)} current disc records across your "
            "Bay Area libraries. I'll message you here when new movies on disc show up."
        )
        if deliver:
            _deliver(note)
        else:
            print(note)
        run_watchlist_check(fetcher, deliver=deliver, persist=persist, data_dir=DISC_FINDER_DATA_DIR)
        return []

    new_movies, updated = find_new_discs(fetcher, seen)
    if persist:
        _save_seen(updated)
        _log_arrivals(new_movies)  # every new arrival still lands in the app's grid
    message = _new_arrivals_message(new_movies)
    if message:
        if deliver:
            _deliver(message)
        else:
            print(message)
    elif not deliver:
        print(f"No borrowable new discs ({len(new_movies)} added but all checked out).")
    if persist:
        refresh_index(fetcher, DISC_FINDER_DATA_DIR, seed_entries=new_movies)
        warm_info_cache(DISC_FINDER_DATA_DIR)
    run_watchlist_check(fetcher, deliver=deliver, persist=persist, data_dir=DISC_FINDER_DATA_DIR)
    return new_movies


def backfill(fetcher: Fetcher) -> list[dict]:
    """Seed the arrivals feed from every disc title currently in the libraries'
    newly-added feeds (treating nothing as seen). Logs them all as arrivals and
    records their URLs in seen.json so the daily watch won't re-announce them. No
    chat message is sent. Also seeds the holdings index. Returns the movies logged."""
    new_movies, updated = find_new_discs(fetcher, set())
    _log_arrivals(new_movies)
    _save_seen(updated)
    refresh_index(fetcher, DISC_FINDER_DATA_DIR, seed_entries=new_movies)
    warm_info_cache(DISC_FINDER_DATA_DIR)
    return new_movies


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run a single check")
    parser.add_argument("--daemon", action="store_true", help="loop, once per day")
    parser.add_argument(
        "--backfill", action="store_true", help="seed the arrivals feed from current newly-added discs (no chat message)"
    )
    parser.add_argument("--no-deliver", action="store_true", help="print instead of messaging chat")
    parser.add_argument("--no-persist", action="store_true", help="do not update seen.json (testing)")
    args = parser.parse_args()

    fetcher = HttpFetcher()
    deliver = not args.no_deliver
    persist = not args.no_persist

    if args.backfill:
        logged = backfill(fetcher)
        print(f"Backfilled {len(logged)} disc arrivals into the feed.")
    elif args.daemon:
        while True:  # noqa: daemon loop
            time.sleep(_seconds_until_next_run())  # wake at 6 PM Pacific
            run_once(fetcher, deliver=True, persist=True)
    else:
        run_once(fetcher, deliver=deliver, persist=persist)


if __name__ == "__main__":
    main()
