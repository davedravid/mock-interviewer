"""Web search for company research, with a hard limit on how many searches run.

Tavily is the real search engine. Everything else talks to the small Searcher
interface, so tests can swap in a fake that costs nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol

from langsmith import traceable

from app.settings import env

log = logging.getLogger("mock_interviewer.research")

MAX_SEARCHES = 5
NEWS_DAYS = 180  # "recent news" means the last 6 months
RESULTS_PER_SEARCH = 5


@dataclass
class SearchResult:
    title: str
    url: str
    content: str
    published_date: str | None = None
    topic: str = ""  # which search found it, like "products"


class SearchFailed(Exception):
    """The search service could not answer (down, no key, timeout)."""


class Searcher(Protocol):
    def search(self, query: str, *, news: bool = False,
               include_domains: list[str] | None = None) -> list[SearchResult]: ...


class TavilySearcher:
    def __init__(self, api_key: str):
        from tavily import TavilyClient

        self._client = TavilyClient(api_key=api_key)

    @traceable(run_type="tool", name="tavily_search")
    def search(self, query: str, *, news: bool = False,
               include_domains: list[str] | None = None) -> list[SearchResult]:
        kwargs = {"max_results": RESULTS_PER_SEARCH, "search_depth": "basic", "timeout": 30}
        if news:
            kwargs.update(topic="news", days=NEWS_DAYS)
        if include_domains:
            kwargs.update(include_domains=include_domains)  # search only these sites
        try:
            data = self._client.search(query, **kwargs)
        except Exception as exc:  # noqa: BLE001
            raise SearchFailed(f"{type(exc).__name__}: {exc}") from exc
        return [
            SearchResult(
                title=(r.get("title") or "").strip(),
                url=(r.get("url") or "").strip(),
                content=(r.get("content") or "").strip(),
                published_date=r.get("published_date"),
            )
            for r in data.get("results", [])
            if r.get("url")
        ]


class NoKeySearcher:
    """Used when TAVILY_API_KEY is empty: every search fails clearly."""

    def search(self, query: str, *, news: bool = False,
               include_domains: list[str] | None = None) -> list[SearchResult]:
        raise SearchFailed("TAVILY_API_KEY is empty in .env")


def default_searcher() -> Searcher:
    key = env("TAVILY_API_KEY")
    return TavilySearcher(key) if key else NoKeySearcher()


@dataclass
class SearchBudget:
    """Counts searches across the whole brief so we never go over the limit."""

    limit: int = MAX_SEARCHES
    used: int = 0

    @property
    def left(self) -> int:
        return self.limit - self.used


@dataclass
class SearchRun:
    """Results of a group of searches, plus whether any of them failed."""

    results: list[SearchResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    searches: int = 0

    @property
    def clean(self) -> bool:
        """True only if every search answered. Only clean runs get cached."""
        return not self.errors

    def add(self, results: list[SearchResult]) -> None:
        seen = {same_page(r.url) for r in self.results}
        for r in results:
            if same_page(r.url) not in seen:
                self.results.append(r)
                seen.add(same_page(r.url))


def same_page(url: str) -> str:
    """http/https, www and a trailing slash do not make a different page."""
    u = url.strip().lower()
    for prefix in ("https://", "http://"):
        if u.startswith(prefix):
            u = u[len(prefix):]
    if u.startswith("www."):
        u = u[4:]
    return u.rstrip("/")


def is_recent(result: SearchResult, now: datetime, days: int = NEWS_DAYS) -> bool:
    """Drop news older than the window. Undated results are kept."""
    if not result.published_date:
        return True
    try:
        when = datetime.fromisoformat(result.published_date.replace("Z", "+00:00"))
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime

            when = parsedate_to_datetime(result.published_date)
        except Exception:  # noqa: BLE001
            return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when >= now - timedelta(days=days)


def run_search(searcher: Searcher, query: str, run: SearchRun, budget: SearchBudget, *, topic: str,
               news: bool = False, include_domains: list[str] | None = None,
               now: datetime | None = None) -> None:
    if budget.left <= 0:
        log.info("search budget used up, skipping: %s", query)
        return
    budget.used += 1
    run.searches += 1
    try:
        if include_domains:
            results = searcher.search(query, news=news, include_domains=include_domains)
        else:
            results = searcher.search(query, news=news)
    except SearchFailed as exc:
        run.errors.append(f"{query}: {exc}")
        log.warning("search failed: %s (%s)", query, exc)
        return
    if news:
        now = now or datetime.now(timezone.utc)
        results = [r for r in results if is_recent(r, now)]
    for r in results:
        r.topic = topic
    run.add(results)
