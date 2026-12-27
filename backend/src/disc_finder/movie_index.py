"""The movie holdings index: the app's single, cached view of which movies the
libraries hold on disc and whether they're borrowable right now.

The index exists to minimize BiblioCommons traffic. Per-format copy availability
lives only on a record's catalog page (the RSS feed doesn't carry copy counts), so
every "is it in?" question would otherwise cost a record fetch. Instead the daily
watch fetches each known record once and writes its disc availability here (stamped
with ``checked_at``); search, the "available now" browse, arrivals, and the
watchlist check then all read this index and make **zero** BiblioCommons calls in
the request path. The trade-off is that availability is as fresh as the last daily
run, which the UI surfaces honestly.

One entry per library record (the raw unit, preserved), keyed by ``record_url``.
Each entry carries the per-format breakdown (DVD / Blu-ray / 4K, each with total +
available copies) plus the aggregate ``total`` / ``available`` across formats. The
index grows organically from what the app actually touches -- new arrivals, movies
people search, and watchlisted titles -- rather than a broad catalog crawl.
"""

import json
from datetime import date, datetime, timezone
from pathlib import Path

from disc_finder import movies
from disc_finder.movies import DiscSearchResult
from disc_finder.store import title_key

_INDEX_FILE = "movie_index.json"


def _index_path(data_dir: Path) -> Path:
    return Path(data_dir) / _INDEX_FILE


def load_index(data_dir: Path) -> list[dict]:
    """Every indexed movie record. An empty list when the file is missing or malformed."""
    try:
        raw = json.loads(_index_path(data_dir).read_text())
    except (FileNotFoundError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict) and entry.get("record_url")]


def save_index(data_dir: Path, entries: list[dict]) -> None:
    path = _index_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2, sort_keys=True))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_formats(raw: object) -> list[dict]:
    """Coerce a stored/collected formats list into clean {label, css, total, available}."""
    formats: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not item.get("label"):
            continue
        formats.append(
            {
                "label": str(item.get("label", "")),
                "css": str(item.get("css", "")),
                "total": int(item.get("total", 0)),
                "available": int(item.get("available", 0)),
            }
        )
    return formats


def upsert_entries(data_dir: Path, new_entries: list[dict]) -> list[dict]:
    """Merge records into the index, keyed by record_url. An existing record keeps
    its original first_seen but takes the new title/formats/availability and a fresh
    checked_at; a new record is stamped with first_seen (today unless supplied).
    Returns the merged index."""
    by_url = {
        entry["record_url"]: entry
        for entry in load_index(data_dir)
        if entry.get("record_url")
    }
    today = date.today().isoformat()
    now = _now_iso()
    for entry in new_entries:
        record_url = entry.get("record_url")
        if not record_url:
            continue
        prior = by_url.get(record_url)
        formats = _normalize_formats(entry.get("formats"))
        by_url[record_url] = {
            "record_url": record_url,
            "system_id": entry.get("system_id", prior.get("system_id", "") if prior else ""),
            "library": entry.get("library", prior.get("library", "") if prior else ""),
            "title": entry.get("title", prior.get("title", "") if prior else ""),
            "formats": formats,
            "total": sum(f["total"] for f in formats),
            "available": sum(f["available"] for f in formats),
            "first_seen": (prior.get("first_seen") if prior else None)
            or entry.get("first_seen")
            or today,
            "checked_at": entry.get("checked_at") or now,
        }
    merged = list(by_url.values())
    save_index(data_dir, merged)
    return merged


def _active(entries: list[dict], active_ids: "frozenset[str] | None") -> list[dict]:
    if active_ids is None:
        return list(entries)
    return [entry for entry in entries if entry.get("system_id") in active_ids]


def pick_nearest_available(
    entries: list[dict],
    active_ids: "frozenset[str] | None",
    drive_minutes_by_system: dict[str, "int | None"],
) -> list[dict]:
    """One entry per title: the nearest active library that has a borrowable disc
    copy right now (falling back to the most-available library when no distances are
    known). This is the 'available now near me' selection."""
    best_by_title: dict[str, dict] = {}
    for entry in _active(entries, active_ids):
        if entry.get("available", 0) <= 0:
            continue
        key = title_key(entry.get("title", ""))
        if not key:
            continue
        minutes = drive_minutes_by_system.get(entry.get("system_id", ""))
        rank = (
            minutes if minutes is not None else float("inf"),
            -entry.get("available", 0),
        )
        current = best_by_title.get(key)
        if current is None or rank < current["_rank"]:
            best_by_title[key] = {**entry, "_rank": rank}
    return [
        {k: v for k, v in entry.items() if k != "_rank"}
        for entry in best_by_title.values()
    ]


def find_by_title(
    entries: list[dict], query: str, active_ids: "frozenset[str] | None"
) -> list[dict]:
    """The indexed disc holdings for a searched title -- one entry per active library
    that holds it (best-available record per library). Empty when the index hasn't
    seen the title yet, which is the caller's signal to fall back to a live search."""
    matches = [
        entry
        for entry in _active(entries, active_ids)
        if movies._title_matches(query, entry.get("title", ""))
    ]
    best_by_system: dict[str, dict] = {}
    for entry in matches:
        system_id = entry.get("system_id", "")
        current = best_by_system.get(system_id)
        if current is None or entry.get("available", 0) > current.get("available", 0):
            best_by_system[system_id] = entry
    return list(best_by_system.values())


def titles_available(
    entries: list[dict], active_ids: "frozenset[str] | None"
) -> dict[str, dict]:
    """For the watchlist check: the best borrowable holding per title_key among
    active libraries."""
    best: dict[str, dict] = {}
    for entry in _active(entries, active_ids):
        if entry.get("available", 0) <= 0:
            continue
        key = title_key(entry.get("title", ""))
        if not key:
            continue
        current = best.get(key)
        if current is None or entry.get("available", 0) > current.get("available", 0):
            best[key] = entry
    return best


def indexed_title_keys(entries: list[dict]) -> set[str]:
    return {title_key(entry.get("title", "")) for entry in entries if entry.get("title")}


def last_checked(entries: list[dict]) -> "str | None":
    """The most recent availability-refresh timestamp across the index."""
    stamps = [entry["checked_at"] for entry in entries if entry.get("checked_at")]
    return max(stamps) if stamps else None


def entries_from_search_result(result: DiscSearchResult) -> list[dict]:
    """The disc holdings from a live movie search, shaped as index entries so a
    fallback search can be cached into the index (one entry per library, carrying
    every format edition it holds)."""
    out: list[dict] = []
    for holding in result.holdings:
        formats = [
            {"label": f.label, "css": f.css, "total": f.total, "available": f.available}
            for f in holding.formats
        ]
        out.append(
            {
                "record_url": holding.record_url,
                "system_id": holding.system_id,
                "library": holding.system,
                "title": result.movie_title or "",
                "formats": formats,
            }
        )
    return out
