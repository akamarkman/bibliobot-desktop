"""Search Bay Area BiblioCommons libraries for a video game and assemble, per
library system, which consoles hold it (with per-console copy availability) plus
the nearest-branch driving distance.

Console is not exposed by the search feed -- only by each edition's call number on
the record page (e.g. "793.932 HOGWART PS5 1DISC") -- so a record fetch per
library is required. Driving distance reuses the library_search pipeline (branch
cache + geocode + OSRM) via ``catalog``.
"""

import concurrent.futures
import html
import logging
import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

from library_search import catalog
from library_search.catalog import Fetcher, HttpFetcher
from pydantic import BaseModel, ConfigDict

_LOG = logging.getLogger("game_finder")

# Reuse the same 10 Bay Area systems as the book app.
LIBRARIES = catalog.LIBRARIES

# Console detection from a call number. (display label, filter family, css class,
# regex over the upper-cased call number with spaces stripped). Order matters --
# the most specific patterns come first. Xbox Series X / One both group to "Xbox".
_CONSOLE_PATTERNS: tuple[tuple[str, str, str, str], ...] = (
    ("PS5", "playstation", "ps", r"PS5|PLAYSTATION5"),
    ("PS4", "playstation", "ps", r"PS4|PLAYSTATION4"),
    ("PS3", "playstation", "ps", r"PS3|PLAYSTATION3"),
    ("Xbox", "xbox", "xbox", r"XBOX"),
    ("Switch", "nintendo", "switch", r"SWITCH"),
    ("Wii U", "nintendo", "switch", r"WIIU"),
    ("Wii", "nintendo", "switch", r"WII"),
    ("3DS", "nintendo", "switch", r"3DS"),
    ("DS", "nintendo", "switch", r"\bDS\b"),
)


class ConsoleAvailability(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    family: str
    css: str
    total: int
    available: int


class GameHolding(BaseModel):
    model_config = ConfigDict(frozen=True)

    system_id: str
    system: str
    record_url: str
    consoles: tuple[ConsoleAvailability, ...]
    branch: str | None
    drive_miles: float | None
    drive_minutes: int | None
    # Jacket cover image URL from the catalog search feed (Syndetics), when present.
    cover_url: str | None = None


class GameSearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    game_title: str | None
    holdings: tuple[GameHolding, ...]
    distances_available: bool


def _console_for(call_number: str) -> tuple[str, str, str] | None:
    compact = call_number.upper().replace(" ", "")
    for label, family, css, pattern in _CONSOLE_PATTERNS:
        if re.search(pattern, compact):
            return label, family, css
    return None


def _norm(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", ascii_text.lower())).strip()


_QUERY_STOPWORDS = frozenset(
    {"the", "ps5", "ps4", "playstation", "xbox", "switch", "nintendo"}
)


def _title_matches(query: str, title: str) -> bool:
    """True if the record title reasonably matches the query -- the smaller token
    set is a subset of the larger -- so a different game that happens to hold a
    console edition isn't mistaken for the one searched."""
    q = set(_norm(query).split()) - _QUERY_STOPWORDS
    t = set(_norm(title).split()) - {"the"}
    if not q or not t:
        return False
    small, big = (q, t) if len(q) <= len(t) else (t, q)
    return small.issubset(big)


def _consoles_on_record(record_html: str) -> dict[str, tuple[str, str, int, int]]:
    """Return {console_label: (family, css, total, available)} for a record page.
    Copies for editions that map to the same label (e.g. Xbox Series X + One) are
    summed."""
    # Each edition's metadataId follows its callNumber in the same brief object.
    console_by_id: dict[str, tuple[str, str, str]] = {}
    for match in re.finditer(
        r'"callNumber":"([^"]*)"[^{}]*?"metadataId":"(S\d+C\d+)"', record_html
    ):
        console = _console_for(html.unescape(match.group(1)))
        if console:
            console_by_id[match.group(2)] = console
    # Availability blocks are keyed by their own leading metadataId.
    avail_by_id: dict[str, tuple[int, int]] = {}
    for match in re.finditer(r'"totalCopies":(\d+)', record_html):
        window = record_html[max(0, match.start() - 320) : match.end() + 160]
        ids = re.findall(r'"(S\d+C\d+)"', window)
        bib_type = re.search(r'"bibType":"([A-Z_]+)"', window)
        available = re.search(r'"availableCopies":(\d+)', window)
        if ids and bib_type and bib_type.group(1) == "PHYSICAL":
            avail_by_id[ids[0]] = (
                int(match.group(1)),
                int(available.group(1)) if available else 0,
            )
    merged: dict[str, tuple[str, str, int, int]] = {}
    for metadata_id, (label, family, css) in console_by_id.items():
        total, available = avail_by_id.get(metadata_id, (0, 0))
        if label in merged:
            _, _, prev_total, prev_available = merged[label]
            merged[label] = (
                family,
                css,
                prev_total + total,
                prev_available + available,
            )
        else:
            merged[label] = (family, css, total, available)
    return merged


def _search_games(fetcher: Fetcher, library_id: str, query: str) -> list[dict]:
    try:
        root = ET.fromstring(fetcher.get_text(catalog._search_url(library_id, query)))
    except (catalog.CatalogError, ET.ParseError) as error:
        _LOG.warning("game search failed for %s: %s", library_id, error)
        return []
    games = []
    for item in root.iter("item"):
        if (item.findtext("format") or "").strip() != "VIDEO_GAME":
            continue
        games.append(
            {
                "title": (item.findtext("title") or "").strip(),
                "record_url": (item.findtext("link") or "").strip(),
                "cover_url": (item.findtext("image_url") or "").strip(),
            }
        )
    return games


_MAX_RECORDS_PER_LIBRARY = 6


def _check_library(
    fetcher: Fetcher, library_id: str, name: str, query: str
) -> dict | None:
    """Return {system_id, system, record_url, consoles, title} for a library that
    holds a matching game on any console, else None."""
    consoles: dict[str, tuple[str, str, int, int]] = {}
    record_url = ""
    matched_title = ""
    cover_url = ""
    checked = 0
    for game in _search_games(fetcher, library_id, query):
        if (
            not _title_matches(query, game["title"])
            or checked >= _MAX_RECORDS_PER_LIBRARY
        ):
            continue
        checked += 1
        try:
            found = _consoles_on_record(fetcher.get_text(game["record_url"]))
        except catalog.CatalogError as error:
            _LOG.warning("record fetch failed for %s: %s", game["record_url"], error)
            continue
        if found and not record_url:
            record_url = game["record_url"]
            matched_title = game["title"]
            cover_url = game.get("cover_url", "")
        for label, (family, css, total, available) in found.items():
            # Across linked records, keep the entry with the most copies for a
            # console (avoids double-counting the same holdings).
            if label not in consoles or total > consoles[label][2]:
                consoles[label] = (family, css, total, available)
    if not consoles:
        return None
    return {
        "system_id": library_id,
        "system": name,
        "record_url": record_url,
        "consoles": consoles,
        "title": matched_title,
        "cover_url": cover_url,
    }


# Order consoles within a row consistently: newest PlayStation, Xbox, Nintendo.
_CONSOLE_ORDER = {
    "PS5": 0,
    "PS4": 1,
    "PS3": 2,
    "Xbox": 3,
    "Switch": 4,
    "Wii U": 5,
    "Wii": 6,
    "3DS": 7,
    "DS": 8,
}


def run_search(
    query: str,
    zip_code: str,
    data_dir: Path,
    fetcher: Fetcher | None = None,
    # When given, restrict the search to these library system ids (a subset of
    # LIBRARIES); unknown ids are ignored. None searches all LIBRARIES.
    library_ids: "frozenset[str] | None" = None,
) -> GameSearchResult:
    fetcher = fetcher or HttpFetcher()
    libraries = tuple(
        lib for lib in LIBRARIES if library_ids is None or lib[0] in library_ids
    )
    if not libraries:
        return GameSearchResult(game_title=None, holdings=(), distances_available=False)
    raw: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(libraries)) as pool:
        future_to_id = {
            pool.submit(_check_library, fetcher, library_id, name, query): library_id
            for library_id, name in libraries
        }
        for future in concurrent.futures.as_completed(future_to_id):
            result = future.result()
            if result:
                raw.append(result)

    if not raw:
        return GameSearchResult(game_title=None, holdings=(), distances_available=False)

    distances = (
        catalog._distances_for_zip(fetcher, zip_code, data_dir) if zip_code else {}
    )

    holdings: list[GameHolding] = []
    for entry in raw:
        distance = distances.get(entry["system_id"], {})
        consoles = tuple(
            ConsoleAvailability(
                label=label, family=family, css=css, total=total, available=available
            )
            for label, (family, css, total, available) in sorted(
                entry["consoles"].items(),
                key=lambda item: _CONSOLE_ORDER.get(item[0], 99),
            )
        )
        holdings.append(
            GameHolding(
                system_id=entry["system_id"],
                system=entry["system"],
                record_url=entry["record_url"],
                consoles=consoles,
                branch=distance.get("branch"),
                drive_miles=distance.get("drive_miles"),
                drive_minutes=distance.get("drive_minutes"),
                cover_url=entry.get("cover_url") or None,
            )
        )
    holdings.sort(key=lambda h: (h.drive_minutes is None, h.drive_minutes or 0))

    # Display title: the most common matched record title, else the query.
    titles = [entry["title"] for entry in raw if entry["title"]]
    game_title = max(set(titles), key=titles.count) if titles else query
    return GameSearchResult(
        game_title=game_title,
        holdings=tuple(holdings),
        distances_available=bool(distances),
    )
