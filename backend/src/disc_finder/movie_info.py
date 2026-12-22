"""Resolve a movie's poster, review scores, and rich details from the internet,
with a disk cache.

Art (poster) and a plain-text synopsis come from keyless Wikipedia (article search
+ REST page summary). Review scores -- IMDb, Rotten Tomatoes, Metacritic -- plus
the MPAA rating, runtime, genre, director, and cast come from OMDb (an OMDb API key
read at request time from ``OMDB_KEY_PATH``, so rotating the key needs no restart).
OMDb also backfills a poster when Wikipedia has none, and its ``s=`` search feeds
title autocomplete.

Everything is best-effort: a missing key or a network failure degrades to fewer
fields, never an error. Definitive results are cached per title; a transient
network failure is not cached, so it is retried on a later call. HTTP is injected
so tests never hit the network.
"""

import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

_WIKI_SEARCH_URL = "https://en.wikipedia.org/w/api.php?{}"
_WIKI_SUMMARY_URL = "https://en.wikipedia.org/api/rest_v1/page/summary/{}"
_OMDB_URL = "https://www.omdbapi.com/?{}"
_UA = "Mozilla/5.0 (compatible; disc-finder/1.0; library movie finder)"

# The OMDb API key file (8-char key). Read at request time so a rotated key takes
# effect without a restart; overridable via env for tests / alternate deployments.
OMDB_KEY_PATH = Path(os.environ.get("OMDB_API_KEY_FILE", "data/.secrets/omdb_api_key"))

_MAX_SUGGESTIONS = 8
# "Dune (2021 film)" -> "Dune"; "Ran (Japanese film)" -> "Ran".
_FILM_DISAMBIGUATOR = re.compile(r"\s*\((?:\d{4} )?(?:[A-Za-z]+ )?film\)$")

# An HTTP getter: (url, method) -> (status_code, body_bytes).
HttpGetter = Callable[[str, str], "tuple[int, bytes]"]

# Returned when the network failed (not a definitive miss), so the caller can retry
# later instead of caching the miss forever.
_TRANSIENT = object()

_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
# Wikipedia's short description reads like "2023 film by Christopher Nolan".
_WIKI_DIRECTOR_RE = re.compile(r"\bby ([A-Z][A-Za-z.\-' ]+)")
# A disambiguated film page title, e.g. "Oppenheimer (film)" or "Dune (2021 film)".
_FILM_PAREN_RE = re.compile(r"\s*\([^)]*film[^)]*\)$", re.IGNORECASE)
# A trailing "(...)" qualifier on a Wikipedia title, e.g. "Dune (2021 film)".
_TRAILING_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")
# Wikipedia pages that are *about* a work but are not the work itself -- their
# lead image is the wrong thing to use as poster art (e.g. an episode list or a
# "notable for negative reception" list).
_WIKI_META_RE = re.compile(
    r"\b(list of|discography|soundtrack|characters?|episodes?|filmography|awards|notable for)\b",
    re.IGNORECASE,
)

# Edition/format noise that carries no title-matching signal.
_STOPWORDS = frozenset({"the", "a", "an", "4k", "bluray", "dvd", "film", "movie"})

# OMDb rating-source labels normalized to short display names.
_RATING_SOURCE_NAMES = {
    "Internet Movie Database": "IMDb",
    "Rotten Tomatoes": "Rotten Tomatoes",
    "Metacritic": "Metacritic",
}


def _na(value: object) -> str | None:
    """OMDb writes absent fields as the string "N/A"; treat that (and blanks) as None."""
    text = str(value).strip() if value is not None else ""
    return text if text and text != "N/A" else None


def _norm_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[™®©]", " ", text)
    ascii_text = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9 ]", " ", ascii_text.lower()).split()
    return {w for w in words if w not in _STOPWORDS}


def _title_matches(query: str, candidate: str) -> bool:
    """True if the smaller title-token set is a subset of the larger -- guards a
    same-named different work from being accepted for the searched movie."""
    q = _norm_tokens(query)
    c = _norm_tokens(candidate)
    if not q or not c:
        return False
    small, big = (q, c) if len(q) <= len(c) else (c, q)
    return small.issubset(big)


def _default_http(url: str, method: str) -> "tuple[int, bytes]":
    request = urllib.request.Request(url, method=method, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return response.status, (b"" if method == "HEAD" else response.read())
    except urllib.error.HTTPError as error:
        return error.code, b""
    except (OSError, ValueError):
        # URLError, timeouts, connection resets, malformed URL: treat as status 0.
        return 0, b""


class MovieInfoResolver:
    """Resolve and cache a movie's poster, review scores, and details. Thread-safe
    enough for the app: the cache is a dict, and concurrent misses only cost a
    duplicate lookup, never corruption."""

    def __init__(
        self,
        cache_path: Path,
        http: HttpGetter | None = None,
        omdb_key_path: Path | None = None,
    ) -> None:
        self._cache_path = Path(cache_path)
        self._http = http or _default_http
        self._omdb_key_path = Path(omdb_key_path) if omdb_key_path is not None else None
        self._cache = self._load(self._cache_path)
        self._suggest_cache: dict[str, list[str]] = {}

    def _load(self, path: Path) -> dict:
        try:
            data = json.loads(path.read_text())
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def _save(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, sort_keys=True))

    def _omdb_key(self) -> str | None:
        path = self._omdb_key_path or OMDB_KEY_PATH
        try:
            return path.read_text().strip() or None
        except (FileNotFoundError, OSError):
            return None

    # -- OMDb -----------------------------------------------------------------

    def _omdb_by_title(self, title: str, kind: str | None = None) -> "dict | None | object":
        key = self._omdb_key()
        if not key:
            return None
        # No ``type`` filter by default: OMDb then returns its best match for the
        # title and its own ``Type`` (movie / series), so a TV box set like
        # "Breaking Bad" resolves to the series -- filtering to type=movie would
        # instead surface an obscure same-named film and hide the series.
        params = {"apikey": key, "t": title, "plot": "full"}
        if kind:
            params["type"] = kind
        query = urllib.parse.urlencode(params)
        status, body = self._http(_OMDB_URL.format(query), "GET")
        if status != 200:
            return _TRANSIENT
        if not body:
            return None
        try:
            data = json.loads(body)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("Response") != "True":
            return None
        return data

    def _parse_ratings(self, omdb: dict) -> "tuple[dict | None, list[dict]]":
        """Return (primary star rating from IMDb, [all scores as {source, value}])."""
        ratings: list[dict] = []
        for item in omdb.get("Ratings") or []:
            if not isinstance(item, dict):
                continue
            source = _RATING_SOURCE_NAMES.get(str(item.get("Source", "")).strip())
            value = _na(item.get("Value"))
            if source and value:
                ratings.append({"source": source, "value": value})
        primary = None
        imdb = _na(omdb.get("imdbRating"))
        if imdb:
            try:
                stars = round(float(imdb) / 2 * 2) / 2
            except ValueError:
                stars = None
            if stars is not None:
                primary = {"stars": stars, "score": imdb, "source": "IMDb", "suffix": "/10"}
        return primary, ratings

    # -- Wikipedia ------------------------------------------------------------

    def _wiki(self, title: str, kind: str = "movie", year_hint: "int | None" = None) -> "dict | None | object":
        """{'poster','synopsis','director','year','source_url','title'} for the
        movie's (or TV series') Wikipedia article, or None (no match) or _TRANSIENT.
        ``year_hint`` (OMDb's year for the title) breaks ties between same-named works
        of different years, e.g. Dune (1984 film) vs Dune (2021 film)."""
        is_series = kind == "series"
        term = f"{title} television series" if is_series else f"{title} film"
        query = urllib.parse.urlencode(
            {"action": "query", "format": "json", "list": "search", "srsearch": term, "srlimit": "5"}
        )
        status, body = self._http(_WIKI_SEARCH_URL.format(query), "GET")
        if status != 200:
            return _TRANSIENT
        try:
            hits = ((json.loads(body).get("query") or {}).get("search")) or []
        except ValueError:
            return None
        titles = [hit.get("title", "") for hit in hits if hit.get("title")]
        # Only trust a page whose title actually matches the searched title (once its
        # "(2021 film)"-style qualifier is stripped) and that is the work itself, not a
        # meta page about it. Otherwise Wikipedia's top hit for a fuzzy search is a
        # tangential page and we'd lift the wrong poster. No match -> caller falls back
        # to the title-exact OMDb poster.
        matching = [
            t for t in titles
            if not _WIKI_META_RE.search(t) and _title_matches(title, _TRAILING_PAREN_RE.sub("", t))
        ]
        if not matching:
            return None

        # Rank the matching pages: prefer the right designator (film / TV series),
        # then the one whose "(YYYY ...)" year is closest to OMDb's year for the title
        # (a page with no year sits between an exact and a wrong-year match).
        def _score(page_title: str) -> "tuple[int, int]":
            lower = page_title.lower()
            designated = (
                ("series" in lower or "television" in lower) if is_series else ("film" in lower)
            )
            year_match = _YEAR_RE.search(page_title)
            page_year = int(year_match.group(0)) if year_match else None
            if page_year is None:
                year_gap = 2 if year_hint else 0
            elif year_hint:
                year_gap = abs(page_year - year_hint)
            else:
                year_gap = 0
            return (0 if designated else 1, year_gap)

        page = min(matching, key=_score)

        slug = urllib.parse.quote(page, safe="")
        page_status, page_body = self._http(_WIKI_SUMMARY_URL.format(slug), "GET")
        if page_status != 200:
            return _TRANSIENT
        try:
            summary = json.loads(page_body)
        except ValueError:
            return None
        if not isinstance(summary, dict) or summary.get("type") == "disambiguation":
            return None
        raw_title = (summary.get("title") or "").strip()
        if not raw_title:
            return None
        description = _na(summary.get("description"))
        extract = _na(summary.get("extract"))
        image = (summary.get("originalimage") or {}).get("source") or (summary.get("thumbnail") or {}).get("source")
        source_url = ((summary.get("content_urls") or {}).get("desktop") or {}).get("page")

        year = None
        for text in (raw_title, description or "", extract or ""):
            match = _YEAR_RE.search(text)
            if match:
                year = int(match.group(0))
                break
        director = None
        if description:
            match = _WIKI_DIRECTOR_RE.search(description)
            if match:
                director = match.group(1).strip()
        return {
            "poster": image,
            "synopsis": extract,
            "director": director,
            "year": year,
            "source_url": source_url,
            "title": _FILM_PAREN_RE.sub("", raw_title).strip() or raw_title,
        }

    # -- assembly + public API ------------------------------------------------

    def _assemble(self, title: str, omdb: dict, wiki: dict, fallback: str | None) -> dict:
        # Art from Wikipedia first (per product decision), OMDb poster as backfill.
        poster = wiki.get("poster") or _na(omdb.get("Poster"))
        primary, ratings = self._parse_ratings(omdb)
        omdb_year = _na(omdb.get("Year"))
        year = wiki.get("year")
        if year is None and omdb_year:
            match = _YEAR_RE.search(omdb_year)
            year = int(match.group(0)) if match else None
        return {
            "cover": poster or fallback,
            "rating": primary,
            "ratings": ratings,
            "imdb_id": _na(omdb.get("imdbID")),
            "title": _na(omdb.get("Title")) or wiki.get("title") or title.strip(),
            "year": year,
            "rated": _na(omdb.get("Rated")),
            "runtime": _na(omdb.get("Runtime")),
            "genre": _na(omdb.get("Genre")),
            "director": _na(omdb.get("Director")) or wiki.get("director"),
            "actors": _na(omdb.get("Actors")),
            "synopsis": wiki.get("synopsis") or _na(omdb.get("Plot")),
            "source_url": wiki.get("source_url"),
            "kind": _na(omdb.get("Type")) or "movie",
            "total_seasons": _na(omdb.get("totalSeasons")),
        }

    def resolve(self, title: str, fallback: str | None = None) -> dict:
        """Poster + review scores + details for `title`. One OMDb call and one
        Wikipedia lookup, merged and cached. A transient network failure returns a
        partial (uncached) result; a definitive result is cached."""
        key = " ".join(sorted(_norm_tokens(title))) or title.strip().lower()
        if key not in self._cache:
            # One OMDb lookup with no type filter; classify by OMDb's own Type, so
            # box sets (Breaking Bad, The Sopranos, ...) resolve as TV series.
            omdb = self._omdb_by_title(title)
            omdb_dict = omdb if isinstance(omdb, dict) else {}
            kind = _na(omdb_dict.get("Type")) or "movie"
            omdb_year_match = _YEAR_RE.search(_na(omdb_dict.get("Year")) or "")
            omdb_year = int(omdb_year_match.group(0)) if omdb_year_match else None
            wiki = self._wiki(title, kind, year_hint=omdb_year)
            wiki_dict = wiki if isinstance(wiki, dict) else {}
            # Cache once we have a definitive answer. A Wikipedia hiccup (it throttles
            # under load) must not block caching an otherwise-good OMDb result, or the
            # app re-fetches every title on every load. Only skip caching when a
            # network failure actually hid data: OMDb itself failed, or OMDb had
            # nothing and Wikipedia failed too.
            if omdb is _TRANSIENT or (not isinstance(omdb, dict) and wiki is _TRANSIENT):
                return self._assemble(title, omdb_dict, wiki_dict, fallback)  # don't cache
            self._cache[key] = self._assemble(title, omdb_dict, wiki_dict, None)
            self._save(self._cache_path, self._cache)
        entry = self._cache[key]
        return {**entry, "cover": entry.get("cover") or fallback}

    def _wikipedia_suggest(self, query: str) -> list[str]:
        """Film titles starting with `query`, from Wikipedia, for when no OMDb key is
        set: Wikipedia pages whose title starts with the text and that carry a film
        infobox, most-read first, with the "(2021 film)" disambiguator dropped."""
        params = urllib.parse.urlencode(
            {
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "generator": "prefixsearch",
                "gpssearch": query,
                "gpslimit": "40",
                "prop": "templates",
                "tltemplates": "Template:Infobox film",
                "tllimit": "max",
                "redirects": "1",
            }
        )
        status, body = self._http(_WIKI_SEARCH_URL.format(params), "GET")
        if status != 200 or not body:
            return []
        try:
            pages = ((json.loads(body) or {}).get("query") or {}).get("pages") or []
        except ValueError:
            return []
        pages = sorted((p for p in pages if isinstance(p, dict)), key=lambda p: p.get("index", 0))
        names: list[str] = []
        for page in pages:
            title = str(page.get("title") or "")
            if not page.get("templates") or not title or "film series" in title:
                continue
            name = _FILM_DISAMBIGUATOR.sub("", title).strip()
            if name and name not in names:
                names.append(name)
            if len(names) >= _MAX_SUGGESTIONS:
                break
        return names

    def suggest(self, query: str) -> list[str]:
        """Up to a handful of movie titles matching `query`, from OMDb search (or
        Wikipedia when no OMDb key is set), for the search box. Cached per-process; a network failure yields no suggestions."""
        normalized = query.strip().lower()
        if not normalized:
            return []
        if normalized not in self._suggest_cache:
            key = self._omdb_key()
            if not key:
                names = self._wikipedia_suggest(query)
                if names:
                    self._suggest_cache[normalized] = names
                return names
            params = urllib.parse.urlencode({"apikey": key, "s": query, "type": "movie"})
            status, body = self._http(_OMDB_URL.format(params), "GET")
            if status != 200 or not body:
                return []  # don't cache a transient miss
            try:
                items = (json.loads(body) or {}).get("Search") or []
            except ValueError:
                return []
            names: list[str] = []
            for item in items:
                name = (item.get("Title") or "").strip() if isinstance(item, dict) else ""
                if name and name not in names:
                    names.append(name)
                if len(names) >= _MAX_SUGGESTIONS:
                    break
            self._suggest_cache[normalized] = names
        return list(self._suggest_cache[normalized])
