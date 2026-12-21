"""Search Bay Area BiblioCommons libraries for a movie on physical disc and
assemble, per library system, which formats (DVD / Blu-ray / 4K Blu-ray) hold it
with per-format copy availability, plus the nearest-branch driving distance.

DVD and Blu-ray appear as separate results in the search feed, but a single movie
record embeds every format edition, so one record fetch per library yields all
per-format copy counts (read from each edition's call number + availability block).
Driving distance reuses the library_search pipeline via ``catalog``.
"""

import concurrent.futures
import html
import re
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

from pydantic import BaseModel
from pydantic import ConfigDict

from library_search import catalog
from library_search.catalog import Fetcher
from library_search.catalog import HttpFetcher

LIBRARIES = catalog.LIBRARIES
_SYSTEM_NAME = dict(LIBRARIES)

# Formats we surface, and the css class each maps to. 4K Ultra HD discs are coded
# BLURAY by BiblioCommons, so they are distinguished by the call number, not the
# search feed's format field.
_DISC_FEED_FORMATS = frozenset({"DVD", "BLURAY"})


class FormatAvailability(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    css: str
    total: int
    available: int


class DiscHolding(BaseModel):
    model_config = ConfigDict(frozen=True)

    system_id: str
    system: str
    record_url: str
    formats: tuple[FormatAvailability, ...]
    branch: str | None
    drive_miles: float | None
    drive_minutes: int | None


class DiscSearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    movie_title: str | None
    holdings: tuple[DiscHolding, ...]
    distances_available: bool


def _format_from_call_number(call_number: str) -> tuple[str, str] | None:
    """Return (display label, css class) for a disc call number, else None."""
    upper = call_number.upper()
    if re.search(r"4K|ULTRA ?HD|UHD", upper):
        return "4K Blu-ray", "uhd"
    if "BLU" in upper:
        return "Blu-ray", "bluray"
    if "DVD" in upper:
        return "DVD", "dvd"
    return None


def _norm(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", ascii_text.lower())).strip()


_QUERY_STOPWORDS = frozenset({"the", "a", "an", "4k", "bluray", "dvd"})


def _title_matches(query: str, title: str) -> bool:
    q = set(_norm(query).split()) - _QUERY_STOPWORDS
    t = set(_norm(title).split()) - {"the", "a", "an"}
    if not q or not t:
        return False
    small, big = (q, t) if len(q) <= len(t) else (t, q)
    return small.issubset(big)


def _formats_on_record(record_html: str) -> dict[str, tuple[str, int, int]]:
    """{format_label: (css, total, available)} from a movie record's per-edition
    call numbers + availability blocks."""
    format_by_id: dict[str, tuple[str, str]] = {}
    for match in re.finditer(r'"callNumber":"([^"]*)"[^{}]*?"metadataId":"(S\d+C\d+)"', record_html):
        fmt = _format_from_call_number(html.unescape(match.group(1)))
        if fmt:
            format_by_id[match.group(2)] = fmt
    avail_by_id: dict[str, tuple[int, int]] = {}
    for match in re.finditer(r'"totalCopies":(\d+)', record_html):
        window = record_html[max(0, match.start() - 320) : match.end() + 160]
        ids = re.findall(r'"(S\d+C\d+)"', window)
        bib_type = re.search(r'"bibType":"([A-Z_]+)"', window)
        available = re.search(r'"availableCopies":(\d+)', window)
        if ids and bib_type and bib_type.group(1) == "PHYSICAL":
            avail_by_id[ids[0]] = (int(match.group(1)), int(available.group(1)) if available else 0)
    merged: dict[str, tuple[str, int, int]] = {}
    for metadata_id, (label, css) in format_by_id.items():
        total, available = avail_by_id.get(metadata_id, (0, 0))
        if label in merged:
            _, prev_total, prev_available = merged[label]
            merged[label] = (css, prev_total + total, prev_available + available)
        else:
            merged[label] = (css, total, available)
    return merged


def _check_library(fetcher: Fetcher, library_id: str, name: str, query: str) -> dict | None:
    url = (
        f"https://gateway.bibliocommons.com/v2/libraries/{library_id}"
        f"/rss/search?query={urllib.parse.quote(query)}&searchType=smart"
    )
    try:
        root = ET.fromstring(fetcher.get_text(url))
    except (catalog.CatalogError, ET.ParseError):
        return None
    record_url = ""
    matched_title = ""
    for item in root.iter("item"):
        if (item.findtext("format") or "").strip() not in _DISC_FEED_FORMATS:
            continue
        title = (item.findtext("title") or "").strip()
        if not _title_matches(query, title):
            continue
        record_url = (item.findtext("link") or "").strip()
        matched_title = title
        break
    if not record_url:
        return None
    try:
        formats = _formats_on_record(fetcher.get_text(record_url))
    except catalog.CatalogError:
        return None
    if not formats:
        return None
    return {"system_id": library_id, "system": name, "record_url": record_url, "formats": formats, "title": matched_title}


_FORMAT_ORDER = {"4K Blu-ray": 0, "Blu-ray": 1, "DVD": 2}


def run_search(
    query: str,
    zip_code: str,
    data_dir: Path,
    fetcher: Fetcher | None = None,
    library_ids: "frozenset[str] | None" = None,
) -> DiscSearchResult:
    """Search the Bay Area libraries for a movie on disc. ``library_ids`` restricts
    the search to a subset of catalog systems (matching ids in ``LIBRARIES``);
    unknown ids are ignored, and None searches every system."""
    fetcher = fetcher or HttpFetcher()
    libraries = [lib for lib in LIBRARIES if library_ids is None or lib[0] in library_ids]
    raw: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(libraries), 1)) as pool:
        future_to_id = {
            pool.submit(_check_library, fetcher, library_id, name, query): library_id
            for library_id, name in libraries
        }
        for future in concurrent.futures.as_completed(future_to_id):
            result = future.result()
            if result:
                raw.append(result)

    if not raw:
        return DiscSearchResult(movie_title=None, holdings=(), distances_available=False)

    distances = catalog._distances_for_zip(fetcher, zip_code, data_dir) if zip_code else {}

    holdings: list[DiscHolding] = []
    for entry in raw:
        distance = distances.get(entry["system_id"], {})
        formats = tuple(
            FormatAvailability(label=label, css=css, total=total, available=available)
            for label, (css, total, available) in sorted(
                entry["formats"].items(), key=lambda item: _FORMAT_ORDER.get(item[0], 9)
            )
        )
        holdings.append(
            DiscHolding(
                system_id=entry["system_id"],
                system=entry["system"],
                record_url=entry["record_url"],
                formats=formats,
                branch=distance.get("branch"),
                drive_miles=distance.get("drive_miles"),
                drive_minutes=distance.get("drive_minutes"),
            )
        )
    holdings.sort(key=lambda h: (h.drive_minutes is None, h.drive_minutes or 0))

    titles = [entry["title"] for entry in raw if entry["title"]]
    movie_title = max(set(titles), key=titles.count) if titles else query
    return DiscSearchResult(
        movie_title=movie_title,
        holdings=tuple(holdings),
        distances_available=bool(distances),
    )
