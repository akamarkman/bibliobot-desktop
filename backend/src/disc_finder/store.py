"""Server-side persistence for Rewind's user data: the active-library/ZIP settings
and the movie watchlist, both JSON under DATA_DIR.

The available library systems are read from ``library_search.catalog.LIBRARIES``
(never a hardcoded copy); the settings only *subset and reorder* that set and pin a
default ZIP. A missing or malformed store falls back to the Bay Area default (all
systems) rather than failing the app -- these files are written by the app, not
hand-authored config.

Both a movie's watchlist membership and its availability are keyed by a normalized
title (``title_key``), so a star set from search, arrivals, or the detail view all
refer to the same movie even though each surface carries a different record URL.
"""

import json
from datetime import date
from pathlib import Path

from library_search import catalog

_SETTINGS_FILE = "settings.json"
_WATCHLIST_FILE = "watchlist.json"


def title_key(title: str) -> str:
    """The stable identity for a movie across search, arrivals, and the watchlist."""
    return (title or "").strip().lower()


def available_libraries() -> list[list[str]]:
    """Every selectable library system as ``[id, display_name]``, catalog order."""
    return [[library_id, name] for library_id, name in catalog.LIBRARIES]


def _all_library_ids() -> list[str]:
    return [library_id for library_id, _ in catalog.LIBRARIES]


def default_settings() -> dict:
    """The Bay Area default: every catalog system active, no pinned ZIP, no
    streaming services picked yet."""
    return {"active_libraries": _all_library_ids(), "default_zip": "", "my_services": []}


def _clean_services(raw: object) -> list[str]:
    """A user's picked streaming services: a de-duplicated list of non-empty strings."""
    if not isinstance(raw, list):
        return []
    services: list[str] = []
    for item in raw:
        name = item.strip() if isinstance(item, str) else ""
        if name and name not in services:
            services.append(name)
    return services


def _settings_path(data_dir: Path) -> Path:
    return Path(data_dir) / _SETTINGS_FILE


def load_settings(data_dir: Path) -> dict:
    """The saved settings, normalized: active_libraries restricted to real catalog
    ids (in catalog order), default_zip a string. Falls back to the default when the
    file is missing or malformed."""
    try:
        raw = json.loads(_settings_path(data_dir).read_text())
    except (FileNotFoundError, ValueError):
        return default_settings()
    if not isinstance(raw, dict):
        return default_settings()
    valid_ids = set(_all_library_ids())
    requested = raw.get("active_libraries")
    if not isinstance(requested, list):
        active = _all_library_ids()
    else:
        # Keep the user's chosen ids that still exist; drop unknown ones. An empty or
        # fully-invalid selection falls back to all systems (never search nothing).
        chosen = [library_id for library_id in requested if library_id in valid_ids]
        active = chosen or _all_library_ids()
    default_zip = raw.get("default_zip")
    return {
        "active_libraries": active,
        "default_zip": default_zip if isinstance(default_zip, str) else "",
        "my_services": _clean_services(raw.get("my_services")),
    }


def save_settings(
    data_dir: Path,
    active_libraries: list[str],
    default_zip: str,
    my_services: "list[str] | None" = None,
) -> dict:
    """Persist and return the normalized settings (unknown ids dropped, empty
    selection falling back to all systems). ``my_services`` (the user's streaming
    services) is preserved from the existing settings when not supplied."""
    valid_ids = set(_all_library_ids())
    chosen = [library_id for library_id in active_libraries if library_id in valid_ids]
    services = (
        _clean_services(my_services)
        if my_services is not None
        else load_settings(data_dir)["my_services"]
    )
    settings = {
        "active_libraries": chosen or _all_library_ids(),
        "default_zip": (default_zip or "").strip(),
        "my_services": services,
    }
    path = _settings_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2))
    return settings


def active_library_ids(data_dir: Path) -> frozenset[str]:
    """The set of library system ids the app should currently search."""
    return frozenset(load_settings(data_dir)["active_libraries"])


def _watchlist_path(data_dir: Path) -> Path:
    return Path(data_dir) / _WATCHLIST_FILE


def load_watchlist(data_dir: Path) -> list[dict]:
    """The saved watchlist entries (title, record_url, cover, added), newest first.
    An empty list when the file is missing or malformed."""
    try:
        raw = json.loads(_watchlist_path(data_dir).read_text())
    except (FileNotFoundError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    entries = [
        entry
        for entry in raw
        if isinstance(entry, dict) and title_key(entry.get("title", ""))
    ]
    return sorted(entries, key=lambda entry: entry.get("added", ""), reverse=True)


def _write_watchlist(data_dir: Path, entries: list[dict]) -> None:
    path = _watchlist_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2))


def add_to_watchlist(data_dir: Path, title: str, record_url: str, cover: str) -> list[dict]:
    """Add (or refresh) a movie on the watchlist, keyed by normalized title. Adding
    an existing title updates its record_url/cover but keeps its original add date.
    Returns the updated watchlist, newest first."""
    key = title_key(title)
    if not key:
        return load_watchlist(data_dir)
    existing = load_watchlist(data_dir)
    kept = [entry for entry in existing if title_key(entry.get("title", "")) != key]
    prior = next(
        (entry for entry in existing if title_key(entry.get("title", "")) == key), None
    )
    entry = {
        "title": title.strip(),
        "record_url": record_url or (prior.get("record_url", "") if prior else ""),
        "cover": cover or (prior.get("cover", "") if prior else ""),
        "added": prior.get("added") if prior else date.today().isoformat(),
    }
    updated = [entry, *kept]
    _write_watchlist(data_dir, updated)
    return load_watchlist(data_dir)


def remove_from_watchlist(data_dir: Path, title: str) -> list[dict]:
    """Remove a movie from the watchlist by normalized title; returns the rest."""
    key = title_key(title)
    kept = [
        entry
        for entry in load_watchlist(data_dir)
        if title_key(entry.get("title", "")) != key
    ]
    _write_watchlist(data_dir, kept)
    return kept
