"""온라인 서점별 도서 수집 소스 패키지."""

from book_newsletter.pipeline.sources.aladin import AladinSource
from book_newsletter.pipeline.sources.aladin_rss import AladinRssSource
from book_newsletter.pipeline.sources.base import (
    TARGET_CATEGORIES,
    BaseBookSource,
    SourceFetchResult,
)
from book_newsletter.pipeline.sources.google_books import GoogleBooksSource
from book_newsletter.pipeline.sources.naver import NaverBookSource
from book_newsletter.pipeline.sources.rss import (
    RSS_FEED_PRESETS,
    GlobalBookRssSource,
    RssFeedConfig,
)
from book_newsletter.pipeline.sources.yes24 import Yes24Source

__all__ = [
    "TARGET_CATEGORIES",
    "BaseBookSource",
    "SourceFetchResult",
    "AladinSource",
    "AladinRssSource",
    "NaverBookSource",
    "Yes24Source",
    "GoogleBooksSource",
    "GlobalBookRssSource",
    "RssFeedConfig",
    "RSS_FEED_PRESETS",
]
