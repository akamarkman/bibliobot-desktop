"""Resolve where a title streams, rents, or sells online, from JustWatch's own
public GraphQL endpoint (the same call the justwatch.com web app makes -- no API
key, no signup). This is the data TMDB's "watch providers" resells, straight from
the source.

One network call per (title, year, kind), cached to disk. Everything is
best-effort: a network failure or a no-match degrades to "no streaming info",
never an error, so the detail popup that calls this never breaks. HTTP is injected
so tests never hit the network.

Offers are grouped by how you pay for them:

- ``subscription`` -- included with a service you subscribe to (JustWatch FLATRATE)
- ``free``         -- free, ad-supported, or live (ADS / FREE / FAST)
- ``rent``         -- pay-per-view rental (RENT)
- ``buy``          -- purchase (BUY)

Each group is a de-duplicated, ordered list of provider display names (JustWatch's
``clearName``, e.g. "Netflix", "Amazon Prime Video", "Kanopy").
"""

import json
import re
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

_GRAPHQL_URL = "https://apis.justwatch.com/graphql"
_UA = "Mozilla/5.0 (compatible; disc-finder/1.0; library movie finder)"

# A poster: (url, json_body_bytes) -> (status_code, response_bytes). Injected so
# tests run without network; the default does a real HTTPS POST.
HttpPoster = Callable[[str, bytes], "tuple[int, bytes]"]

# The single search query the web client uses: title search with WEB offers.
_QUERY = """
query GetSearchTitles($country: Country!, $language: Language!, $first: Int!, $searchQuery: String!) {
  popularTitles(country: $country, first: $first, filter: {searchQuery: $searchQuery}) {
    edges { node {
      __typename
      ... on Movie {
        content(country: $country, language: $language) { title originalReleaseYear }
        offers(country: $country, platform: WEB) { monetizationType package { clearName } }
      }
      ... on Show {
        content(country: $country, language: $language) { title originalReleaseYear }
        offers(country: $country, platform: WEB) { monetizationType package { clearName } }
      }
    } }
  }
}
"""

# JustWatch monetization type -> our display group.
_GROUP_BY_MONETIZATION = {
    "FLATRATE": "subscription",
    "FLATRATE_AND_BUY": "subscription",
    "ADS": "free",
    "FREE": "free",
    "FAST": "free",
    "RENT": "rent",
    "BUY": "buy",
}
_GROUPS = ("subscription", "free", "rent", "buy")

# Common US subscription services people pick in settings, so the "Where to stream"
# row can highlight the ones they already pay for. Names match JustWatch clearNames.
# Kanopy and Hoopla are library services -- apt for a library app.
COMMON_SERVICES = (
    "Netflix",
    "Amazon Prime Video",
    "Hulu",
    "Max",
    "Disney Plus",
    "Apple TV+",
    "Paramount Plus",
    "Peacock",
    "Starz",
    "AMC+",
    "Criterion Channel",
    "MUBI",
    "Kanopy",
    "Hoopla",
    "Tubi",
    "Pluto TV",
)

_STOPWORDS = frozenset({"the", "a", "an", "4k", "bluray", "dvd", "film", "movie"})


def _norm_tokens(text: str) -> set[str]:
    ascii_text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9 ]", " ", ascii_text.lower()).split()
    return {w for w in words if w not in _STOPWORDS}


def _title_matches(query: str, candidate: str) -> bool:
    q, c = _norm_tokens(query), _norm_tokens(candidate)
    if not q or not c:
        return False
    small, big = (q, c) if len(q) <= len(c) else (c, q)
    return small.issubset(big)


def _default_post(url: str, body: bytes) -> "tuple[int, bytes]":
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"User-Agent": _UA, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""
    except (OSError, ValueError):
        return 0, b""


def empty_offers() -> dict:
    """The 'no streaming info' shape (every group empty), unchecked."""
    return {group: [] for group in _GROUPS} | {"checked": False}


class StreamingClient:
    """Resolve and cache a title's streaming/rent/buy offers from JustWatch."""

    def __init__(
        self,
        cache_path: Path,
        post: HttpPoster | None = None,
        country: str = "US",
        language: str = "en",
    ) -> None:
        self._cache_path = Path(cache_path)
        self._post = post or _default_post
        self._country = country
        self._language = language
        self._cache = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self._cache_path.read_text())
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def _save(self) -> None:
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._cache_path.write_text(json.dumps(self._cache, indent=2, sort_keys=True))

    def _cache_key(self, title: str, year: "int | None", prefer_show: bool) -> str:
        toks = " ".join(sorted(_norm_tokens(title))) or (title or "").strip().lower()
        return f"{self._country}|{'show' if prefer_show else 'movie'}|{year or ''}|{toks}"

    def _fetch(self, title: str) -> "list[dict] | None":
        """The raw candidate nodes for a search, or None on a network failure."""
        body = json.dumps(
            {
                "operationName": "GetSearchTitles",
                "query": _QUERY,
                "variables": {
                    "country": self._country,
                    "language": self._language,
                    "first": 8,
                    "searchQuery": title,
                },
            }
        ).encode("utf-8")
        status, raw = self._post(_GRAPHQL_URL, body)
        if status != 200 or not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        edges = (((data.get("data") or {}).get("popularTitles") or {}).get("edges")) or []
        return [edge["node"] for edge in edges if isinstance(edge, dict) and edge.get("node")]

    def _pick(self, nodes: list[dict], title: str, year: "int | None", prefer_show: bool) -> "dict | None":
        """The candidate best matching the wanted title -- preferring the right kind
        (movie vs show) and the closest release year."""
        wanted_type = "Show" if prefer_show else "Movie"
        scored: list[tuple[tuple, dict]] = []
        for node in nodes:
            content = node.get("content") or {}
            if not _title_matches(title, content.get("title", "")):
                continue
            type_miss = 0 if node.get("__typename") == wanted_type else 1
            node_year = content.get("originalReleaseYear")
            year_gap = abs(node_year - year) if (year and node_year) else 99
            scored.append(((type_miss, year_gap), node))
        if not scored:
            return None
        scored.sort(key=lambda item: item[0])
        return scored[0][1]

    def _group(self, node: dict) -> dict:
        grouped: dict[str, list[str]] = {group: [] for group in _GROUPS}
        for offer in node.get("offers") or []:
            group = _GROUP_BY_MONETIZATION.get(str(offer.get("monetizationType", "")))
            name = ((offer.get("package") or {}).get("clearName") or "").strip()
            if group and name and name not in grouped[group]:
                grouped[group].append(name)
        for group in _GROUPS:
            grouped[group].sort()
        grouped["checked"] = True
        return grouped

    def offers(self, title: str, year: "int | None" = None, prefer_show: bool = False) -> dict:
        """Where `title` streams / rents / sells online, grouped by payment type.
        Returns ``empty_offers()`` (unchecked) on a network failure so the caller can
        retry later, or a checked result (possibly all-empty) that is cached."""
        title = (title or "").strip()
        if not title:
            return empty_offers()
        cache_key = self._cache_key(title, year, prefer_show)
        if cache_key not in self._cache:
            nodes = self._fetch(title)
            if nodes is None:
                return empty_offers()  # network failure: don't cache
            node = self._pick(nodes, title, year, prefer_show)
            self._cache[cache_key] = self._group(node) if node else empty_offers() | {"checked": True}
            self._save()
        return dict(self._cache[cache_key])
