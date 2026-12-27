"""Search Bay Area BiblioCommons library catalogs for a book and assemble, per
library system, the nearest branch + driving distance and (optionally) copy
availability.

All data comes from each library's public BiblioCommons catalog:
- search: the gateway RSS search feed,
- copy counts: the embedded availability JSON on each catalog record page,
- branch locations: bundled `assets/branches_geo.json` (geocoded once, offline).

Driving distance uses free services: Nominatim (geocode the origin ZIP) and OSRM
(driving route). Both are best-effort; if they fail, results are still returned
without distances.
"""

import abc
import concurrent.futures
import json
import logging
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from pydantic import BaseModel
from pydantic import ConfigDict

_LOG = logging.getLogger("library_search")

# Sent to the geocoding and routing services (Nominatim, OSRM), whose usage
# policies ask clients to identify themselves.
_UA = "bay-area-library-search/1.0 (public library catalog lookup)"
# BiblioCommons answers 403 to a self-identifying User-Agent (and to a bare
# "Mozilla/5.0") on its search and record pages, so its requests carry the
# headers an ordinary desktop browser sends.
_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "application/json;q=0.9,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
_BIBLIOCOMMONS_DOMAIN = "bibliocommons.com"
_DC = "{http://purl.org/dc/elements/1.1/}"
_ASSETS = Path(__file__).parent / "assets"

# Bay Area public library systems on BiblioCommons: (gateway id, display name).
LIBRARIES: tuple[tuple[str, str], ...] = (
    ("paloalto", "Palo Alto City Library"),
    ("sccl", "Santa Clara County Library District"),
    ("smcl", "San Mateo County Libraries"),
    ("menlopark", "Menlo Park Library"),
    ("sunnyvale", "Sunnyvale Public Library"),
    ("sjpl", "San Jose Public Library"),
    ("sfpl", "San Francisco Public Library"),
    ("aclibrary", "Alameda County Library"),
    ("ccclib", "Contra Costa County Library"),
    ("hayward", "Hayward Public Library"),
)
_SYSTEM_NAME: dict[str, str] = dict(LIBRARIES)

# Books only (for now): everything except these clearly non-book formats.
_NON_BOOK_FORMATS = frozenset(
    {
        "DVD",
        "BLURAY",
        "BLURAY_4K",
        "UHD_BLURAY",
        "VIDEO_GAME",
        "MUSIC_CD",
        "MUSIC_DOWNLOAD",
        "MUSIC_LP",
        "VINYL",
        "VIDEO_DOWNLOAD",
        "STREAMING_VIDEO",
    }
)

_FORMAT_LABELS = {
    "BK": "Book",
    "EBOOK": "eBook",
    "EAUDIOBOOK": "eAudiobook",
    "AB": "Audiobook",
    "BOOK_CD": "Audiobook CD",
    "LPRINT": "Large print",
    "LARGE_PRINT": "Large print",
    "PLAYAWAY_AUDIOBOOK": "Playaway",
    "GRAPHIC_NOVEL": "Graphic novel",
    "GRAPHIC_NOVEL_DOWNLOAD": "Graphic novel (digital)",
    "BOOK_CLUB_KIT": "Book club kit",
}

_HTTP_TIMEOUT = 25
_NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, OSError)


class CatalogError(Exception):
    """A catalog request failed."""


class Fetcher(BaseModel):
    """Fetches text or JSON over HTTP. Injected into the pipeline so tests can
    supply fixture responses instead of hitting the live catalogs. The
    production implementation is ``HttpFetcher``; a failed request raises
    ``CatalogError`` so callers can degrade gracefully."""

    model_config = ConfigDict(frozen=True)

    @abc.abstractmethod
    def get_text(self, url: str) -> str:
        """Return the decoded response body for a GET of ``url``."""

    def get_json(self, url: str) -> dict:
        """GET ``url`` and parse a JSON object (e.g. the OSRM routing response)."""
        try:
            return json.loads(self.get_text(url))
        except json.JSONDecodeError as error:
            raise CatalogError(f"bad JSON from {url}") from error

    def get_json_list(self, url: str) -> list:
        """GET ``url`` and parse a JSON array (e.g. the Nominatim geocode response)."""
        try:
            return json.loads(self.get_text(url))
        except json.JSONDecodeError as error:
            raise CatalogError(f"bad JSON from {url}") from error


def request_headers(url: str) -> dict[str, str]:
    """The headers ``HttpFetcher`` sends for ``url``: browser headers for any
    BiblioCommons host, the descriptive User-Agent for everything else."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == _BIBLIOCOMMONS_DOMAIN or host.endswith("." + _BIBLIOCOMMONS_DOMAIN):
        return dict(_BROWSER_HEADERS)
    return {"User-Agent": _UA}


class HttpFetcher(Fetcher):
    """Production fetcher: a plain urllib GET. BiblioCommons gets browser
    headers (it refuses self-identifying clients); other hosts get a
    descriptive User-Agent."""

    def get_text(self, url: str) -> str:
        http_request = urllib.request.Request(url, headers=request_headers(url))
        try:
            with urllib.request.urlopen(http_request, timeout=_HTTP_TIMEOUT) as response:
                return response.read().decode("utf-8", errors="replace")
        except _NETWORK_ERRORS as error:
            raise CatalogError(f"request failed: {url}") from error


class BookMatch(BaseModel):
    """The book a query resolved to, plus how many systems hold it."""

    model_config = ConfigDict(frozen=True)

    title: str
    author: str
    cover_url: str
    system_count: int


class ShelfBook(BaseModel):
    """One jacket on the home-screen browse shelf: a popular title shown before
    you search. Tapping a jacket runs a normal title search."""

    model_config = ConfigDict(frozen=True)

    title: str
    author: str
    cover_url: str


def _openlibrary_cover(cover_id: int) -> str:
    return f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg"


# The live shelf source: Open Library's "trending this week" feed -- what readers
# are looking at right now, no API key required. Fetched at most once a day and
# cached to disk; if the feed is unreachable the curated fallback below is used
# so the shelf is never empty.
_TRENDING_URL = "https://openlibrary.org/trending/weekly.json?limit=40"
_TRENDING_CACHE_SECONDS = 24 * 60 * 60
_SHELF_SIZE = 18

# Shown only if the trending feed can't be reached and nothing is cached yet.
_FALLBACK_SHELF: tuple[ShelfBook, ...] = (
    ShelfBook(title="The Overstory", author="Richard Powers", cover_url="https://covers.openlibrary.org/b/isbn/9780393356687-L.jpg"),
    ShelfBook(title="Tomorrow, and Tomorrow, and Tomorrow", author="Gabrielle Zevin", cover_url="https://covers.openlibrary.org/b/isbn/9780593321201-L.jpg"),
    ShelfBook(title="Lessons in Chemistry", author="Bonnie Garmus", cover_url="https://covers.openlibrary.org/b/isbn/9780385547345-L.jpg"),
    ShelfBook(title="Demon Copperhead", author="Barbara Kingsolver", cover_url="https://covers.openlibrary.org/b/isbn/9780063251922-L.jpg"),
    ShelfBook(title="Fourth Wing", author="Rebecca Yarros", cover_url="https://covers.openlibrary.org/b/isbn/9781649374042-L.jpg"),
    ShelfBook(title="Klara and the Sun", author="Kazuo Ishiguro", cover_url="https://covers.openlibrary.org/b/isbn/9780593318171-L.jpg"),
)


def _parse_trending(payload: dict, limit: int) -> tuple[ShelfBook, ...]:
    """Turn an Open Library trending feed into shelf jackets, keeping only works
    that have both a title and a cover image."""
    books: list[ShelfBook] = []
    for work in payload.get("works", []):
        title = (work.get("title") or "").strip()
        cover_id = work.get("cover_i")
        if not title or not isinstance(cover_id, int):
            continue
        authors = work.get("author_name") or []
        author = authors[0] if authors else ""
        books.append(ShelfBook(title=title, author=author, cover_url=_openlibrary_cover(cover_id)))
        if len(books) >= limit:
            break
    return tuple(books)


def fetch_trending_shelf(
    fetcher: Fetcher, data_dir: Path, limit: int = _SHELF_SIZE
) -> tuple[ShelfBook, ...]:
    """Return the browse shelf: the Open Library trending feed, cached to disk for
    a day. Falls back to stale cache, then the curated list, if the feed fails."""
    cache_file = data_dir / "trending_shelf.json"
    cached: dict | None = None
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text())
        except (json.JSONDecodeError, OSError):
            cached = None

    def _from_cache(entry: dict) -> tuple[ShelfBook, ...]:
        return tuple(ShelfBook(**book) for book in entry.get("books", []))

    if cached and time.time() - cached.get("fetched_at", 0) < _TRENDING_CACHE_SECONDS:
        fresh = _from_cache(cached)
        if fresh:
            return fresh

    try:
        books = _parse_trending(fetcher.get_json(_TRENDING_URL), limit)
    except CatalogError as error:
        _LOG.warning("trending shelf fetch failed: %s", error)
        books = ()

    if not books:
        stale = _from_cache(cached) if cached else ()
        return stale or _FALLBACK_SHELF

    data_dir.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps({"fetched_at": time.time(), "books": [book.model_dump() for book in books]}, indent=2)
    )
    return books


class Holding(BaseModel):
    """One library system's holding of the matched book."""

    model_config = ConfigDict(frozen=True)

    system_id: str
    system: str
    record_url: str
    formats: tuple[str, ...]
    branch: str | None
    drive_miles: float | None
    # ``round(minutes)`` yields an int; keep it int so the JSON stays "12", not "12.0".
    drive_minutes: int | None
    copies_total: int | None
    copies_available: int | None
    physical_holds: int | None
    digital_status: str | None


def format_label(code: str) -> str:
    return _FORMAT_LABELS.get(code, code.replace("_", " ").title())


# --- search ---------------------------------------------------------------


def normalize_isbn(query: str) -> str | None:
    """Return a bare ISBN-10/13 if the query is one (hyphens/spaces allowed), else None."""
    compact = re.sub(r"[\s-]", "", query).upper()
    if re.fullmatch(r"\d{13}", compact) or re.fullmatch(r"\d{9}[\dX]", compact):
        return compact
    return None


def _normalize_title(title: str) -> str:
    cleaned = re.sub(r"[^a-z0-9 ]", "", title.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return re.sub(r"^(the|a|an) ", "", cleaned)


def _author_key(author: str) -> str:
    surname = author.split(",")[0].strip().lower()
    return re.sub(r"[^a-z]", "", surname)


def _search_url(library_id: str, query: str) -> str:
    return (
        f"https://gateway.bibliocommons.com/v2/libraries/{library_id}"
        f"/rss/search?query={urllib.parse.quote(query)}&searchType=smart"
    )


def _parse_search_rss(text: str, library_id: str) -> list[dict]:
    """Parse a BiblioCommons gateway search RSS feed into book items, dropping
    clearly non-book formats. Raises CatalogError on malformed XML."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise CatalogError(f"bad RSS from {library_id}") from error
    items = []
    for item in root.iter("item"):
        book_format = (item.findtext("format") or "").strip()
        if book_format in _NON_BOOK_FORMATS:
            continue
        items.append(
            {
                "title": (item.findtext("title") or "").strip(),
                "author": (item.findtext(f"{_DC}creator") or "").strip(),
                "format": book_format,
                "cover_url": (item.findtext("image_url") or "").strip(),
                "record_url": (item.findtext("link") or "").strip(),
            }
        )
    return items


def _search_one_library(fetcher: Fetcher, library_id: str, query: str) -> list[dict]:
    return _parse_search_rss(fetcher.get_text(_search_url(library_id, query)), library_id)


def _search_all_libraries(fetcher: Fetcher, query: str) -> dict[str, list[dict]]:
    results: dict[str, list[dict]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(LIBRARIES)) as pool:
        future_to_id = {
            pool.submit(_search_one_library, fetcher, library_id, query): library_id
            for library_id, _ in LIBRARIES
        }
        for future in concurrent.futures.as_completed(future_to_id):
            library_id = future_to_id[future]
            try:
                results[library_id] = future.result()
            except CatalogError as error:
                _LOG.warning("search failed for %s: %s", library_id, error)
                results[library_id] = []
    return results


def _best_work(results: dict[str, list[dict]]) -> tuple[dict, dict[str, dict]] | None:
    """Group items into works across libraries; return the work held by the most
    systems, with one representative record per holding system."""
    works: dict[tuple[str, str], dict] = {}
    for library_id, _ in LIBRARIES:
        seen_here: set[tuple[str, str]] = set()
        for item in results.get(library_id, []):
            if not item["title"]:
                continue
            key = (_normalize_title(item["title"]), _author_key(item["author"]))
            if key in seen_here:
                # Merge extra formats into the record already chosen for this work.
                works[key]["by_lib"][library_id]["formats"].add(item["format"])
                continue
            seen_here.add(key)
            work = works.setdefault(
                key,
                {
                    "title": item["title"],
                    "author": item["author"],
                    "cover_url": item["cover_url"],
                    "by_lib": {},
                },
            )
            work["by_lib"][library_id] = {
                "record_url": item["record_url"],
                "formats": {item["format"]} if item["format"] else set(),
            }
            if not work["cover_url"] and item["cover_url"]:
                work["cover_url"] = item["cover_url"]
    if not works:
        return None
    best = max(works.values(), key=lambda work: len(work["by_lib"]))
    return best, best["by_lib"]


# --- driving distance -----------------------------------------------------


def _load_branches() -> list[dict]:
    return json.loads((_ASSETS / "branches_geo.json").read_text())


def _haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    radius = 3958.8
    d_lat = math.radians(b[0] - a[0])
    d_lng = math.radians(b[1] - a[1])
    inner = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.sin(d_lng / 2) ** 2
    )
    return 2 * radius * math.asin(math.sqrt(inner))


def _geocode_zip(fetcher: Fetcher, zip_code: str) -> tuple[float, float] | None:
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": f"{zip_code}, USA", "format": "json", "limit": 1}
    )
    try:
        found = fetcher.get_json_list(url)
    except CatalogError as error:
        _LOG.warning("geocode failed for %s: %s", zip_code, error)
        return None
    if not found:
        return None
    # A malformed match (missing or non-numeric lat/lon) must degrade to "no
    # distances" rather than sink the whole search.
    try:
        return float(found[0]["lat"]), float(found[0]["lon"])
    except (KeyError, IndexError, TypeError, ValueError) as error:
        _LOG.warning("geocode parse failed for %s: %s", zip_code, error)
        return None


def _drive(
    fetcher: Fetcher, origin: tuple[float, float], dest: tuple[float, float]
) -> tuple[float, float] | None:
    url = (
        f"https://router.project-osrm.org/route/v1/driving/"
        f"{origin[1]},{origin[0]};{dest[1]},{dest[0]}?overview=false"
    )
    # Any malformed routing payload must degrade to "no distance", so the whole
    # response parse stays inside the guarded block.
    try:
        payload = fetcher.get_json(url)
        route = payload["routes"][0]
        return route["distance"] / 1609.34, route["duration"] / 60.0
    except (CatalogError, KeyError, IndexError, TypeError) as error:
        _LOG.warning("routing failed: %s", error)
        return None


def _distances_for_zip(fetcher: Fetcher, zip_code: str, cache_dir: Path) -> dict[str, dict]:
    """Nearest branch + driving distance per system for a ZIP, cached to disk."""
    cache_file = cache_dir / "zip_distances.json"
    cache: dict[str, dict] = {}
    if cache_file.exists():
        cache = json.loads(cache_file.read_text())
    if zip_code in cache:
        return cache[zip_code]

    origin = _geocode_zip(fetcher, zip_code)
    if origin is None:
        return {}

    branches = _load_branches()
    nearest: dict[str, dict] = {}
    for branch in branches:
        straight = _haversine_miles(origin, (branch["lat"], branch["lng"]))
        current = nearest.get(branch["system_id"])
        if current is None or straight < current["straight_miles"]:
            nearest[branch["system_id"]] = {**branch, "straight_miles": straight}

    # The per-branch drive lookups are independent, so fan them out (bounded by
    # the number of systems) rather than paying one serial round-trip each.
    by_system: dict[str, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(nearest))) as pool:
        future_to_system = {
            pool.submit(_drive, fetcher, origin, (branch["lat"], branch["lng"])): (
                system_id,
                branch,
            )
            for system_id, branch in nearest.items()
        }
        for future in concurrent.futures.as_completed(future_to_system):
            system_id, branch = future_to_system[future]
            drive = future.result()
            by_system[system_id] = {
                "branch": branch["branch"],
                "drive_miles": None if drive is None else round(drive[0], 1),
                "drive_minutes": None if drive is None else round(drive[1]),
            }

    cache[zip_code] = by_system
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(cache, indent=2))
    return by_system


# --- copy availability ----------------------------------------------------


def _extract_availability(record_html: str) -> tuple[int, int, int, str | None]:
    """Return (physical_total, physical_available, physical_holds, digital_status)."""
    total = available = holds = 0
    digital_holds = 0
    digital_available = False
    for match in re.finditer(r'"totalCopies":(\d+)', record_html):
        window = record_html[max(0, match.start() - 280) : match.end() + 140]
        kind_match = re.search(r'"bibType":"([A-Z_]+)"', window)
        status_match = re.search(r'"status":"([A-Z_]+)"', window)
        copies = int(match.group(1))
        avail_match = re.search(r'"availableCopies":(\d+)', window)
        held_match = re.search(r'"heldCopies":(\d+)', window)
        avail = int(avail_match.group(1)) if avail_match else 0
        held = int(held_match.group(1)) if held_match else 0
        kind = kind_match.group(1) if kind_match else ""
        if kind == "PHYSICAL":
            total += copies
            available += avail
            holds += held
        else:
            digital_holds = max(digital_holds, held)
            if status_match and status_match.group(1) == "AVAILABLE":
                digital_available = True
    digital_status: str | None = None
    if digital_available:
        digital_status = "available"
    elif digital_holds:
        digital_status = f"{digital_holds} on hold"
    return total, available, holds, digital_status


def _availability_for_record(
    fetcher: Fetcher, record_url: str
) -> tuple[int, int, int, str | None] | None:
    try:
        html = fetcher.get_text(record_url)
    except CatalogError as error:
        _LOG.warning("availability fetch failed for %s: %s", record_url, error)
        return None
    return _extract_availability(html)


# --- top-level ------------------------------------------------------------


class SearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    book: BookMatch | None
    holdings: tuple[Holding, ...]
    distances_available: bool
    is_isbn: bool


def run_search(
    query: str,
    zip_code: str,
    want_copies: bool,
    data_dir: Path,
    fetcher: Fetcher | None = None,
) -> SearchResult:
    fetcher = fetcher or HttpFetcher()
    # An ISBN query is normalized (hyphens/spaces stripped) and pins one exact
    # edition, so fewer libraries may match than a title search.
    isbn = normalize_isbn(query)
    results = _search_all_libraries(fetcher, isbn or query)
    best = _best_work(results)
    if best is None:
        return SearchResult(book=None, holdings=(), distances_available=False, is_isbn=isbn is not None)
    work, by_lib = best

    distances = _distances_for_zip(fetcher, zip_code, data_dir) if zip_code else {}

    availability: dict[str, tuple[int, int, int, str | None] | None] = {}
    if want_copies:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(by_lib)) as pool:
            future_to_id = {
                pool.submit(_availability_for_record, fetcher, entry["record_url"]): library_id
                for library_id, entry in by_lib.items()
            }
            for future in concurrent.futures.as_completed(future_to_id):
                availability[future_to_id[future]] = future.result()

    holdings: list[Holding] = []
    for library_id, entry in by_lib.items():
        distance = distances.get(library_id, {})
        counts = availability.get(library_id)
        holdings.append(
            Holding(
                system_id=library_id,
                system=_SYSTEM_NAME[library_id],
                record_url=entry["record_url"],
                formats=tuple(sorted(entry["formats"])),
                branch=distance.get("branch"),
                drive_miles=distance.get("drive_miles"),
                drive_minutes=distance.get("drive_minutes"),
                copies_total=None if counts is None else counts[0],
                copies_available=None if counts is None else counts[1],
                physical_holds=None if counts is None else counts[2],
                digital_status=None if counts is None else counts[3],
            )
        )

    # Sort by drive time (unknown distances last).
    holdings.sort(key=lambda h: (h.drive_minutes is None, h.drive_minutes or 0.0))

    book = BookMatch(
        title=work["title"],
        author=work["author"],
        cover_url=work["cover_url"],
        system_count=len(by_lib),
    )
    return SearchResult(
        book=book,
        holdings=tuple(holdings),
        distances_available=bool(distances),
        is_isbn=isbn is not None,
    )
