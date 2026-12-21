"""해외 도서 신간/리뷰 RSS 피드 수집 소스."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date
from typing import Sequence

import httpx

from book_newsletter.config import Settings
from book_newsletter.models import BookItem
from book_newsletter.pipeline.sources.base import (
    BaseBookSource,
    SourceFetchResult,
    clean_text,
    is_within_lookback,
    normalize_isbn,
    parse_date_str,
)
from book_newsletter.utils.logger import get_logger

_DC_CREATOR_TAG = "{http://purl.org/dc/elements/1.1/}creator"
_CONTENT_ENCODED_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"
_ISBN13_RE = re.compile(r"\b(97[89]\d{10})\b")
_TITLE_BY_AUTHOR_RE = re.compile(r",['’\"”]?\s+by\s+([^–—|]+)$", re.IGNORECASE)
_NOISE_TITLE_PATTERNS = ("deals of the day", "cartoon")

DEFAULT_RSS_USER_AGENT = "BookNewsletterAgent/0.1 (+https://github.com/example/book-newsletter-agent)"


@dataclass(frozen=True)
class RssFeedConfig:
    """개별 해외 도서 RSS 피드 설정."""

    name: str
    feed_url: str
    publisher_label: str
    default_category: str = "인문"
    prefer_content_encoded: bool = False
    max_description_chars: int = 1200
    skip_noise_titles: bool = True


RSS_FEED_PRESETS: dict[str, RssFeedConfig] = {
    "bookriot_rss": RssFeedConfig(
        name="bookriot_rss",
        feed_url="https://bookriot.com/feed",
        publisher_label="Book Riot",
        default_category="인문",
        prefer_content_encoded=True,
        max_description_chars=1200,
        skip_noise_titles=False,
    ),
    "bookbrowse_rss": RssFeedConfig(
        name="bookbrowse_rss",
        feed_url="https://www.bookbrowse.com/rss/book_news.rss",
        publisher_label="BookBrowse",
        default_category="인문",
    ),
    "nyt_books_rss": RssFeedConfig(
        name="nyt_books_rss",
        feed_url="https://rss.nytimes.com/services/xml/rss/nyt/Books/Review.xml",
        publisher_label="The New York Times Book Review",
        default_category="인문",
    ),
    "fivebooks_rss": RssFeedConfig(
        name="fivebooks_rss",
        feed_url="https://fivebooks.com/feed/",
        publisher_label="Five Books",
        default_category="인문",
    ),
    "publishers_weekly_rss": RssFeedConfig(
        name="publishers_weekly_rss",
        feed_url="https://www.publishersweekly.com/pw/feeds/recent/index.xml",
        publisher_label="Publishers Weekly",
        default_category="인문",
    ),
}

_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "IT",
        (
            "ai",
            "artificial intelligence",
            "computer",
            "software",
            "tech",
            "technology",
            "algorithm",
            "cyber",
            "programming",
            "machine learning",
            "silicon valley",
        ),
    ),
    (
        "금융투자",
        (
            "investing",
            "investment",
            "finance",
            "financial",
            "wall street",
            "stock",
            "crypto",
            "bitcoin",
            "wealth",
            "trading",
            "hedge fund",
            "banking",
        ),
    ),
    (
        "경제",
        (
            "economics",
            "economy",
            "economic",
            "capitalism",
            "inflation",
            "tariff",
            "trade",
            "macro",
            "inequality",
        ),
    ),
    (
        "경영",
        (
            "business",
            "management",
            "leadership",
            "strategy",
            "startup",
            "corporate",
            "entrepreneur",
            "ceo",
            "company",
        ),
    ),
    (
        "철학",
        (
            "philosophy",
            "philosopher",
            "ethics",
            "moral",
            "stoic",
            "existential",
            "metaphysics",
            "logic",
        ),
    ),
)


def _classify_english_category(
    title: str,
    description: str,
    feed_categories: Sequence[str],
    default_category: str,
) -> str:
    text = f"{title} {description[:300]} {' '.join(feed_categories)}".lower()
    for category, keywords in _CATEGORY_KEYWORDS:
        for keyword in keywords:
            if len(keyword) <= 3:
                if re.search(rf"\b{re.escape(keyword)}\b", text):
                    return category
            elif keyword in text:
                return category
    return default_category


def _extract_author(title: str, item: ET.Element) -> str:
    match = _TITLE_BY_AUTHOR_RE.search(title)
    if match:
        return clean_text(match.group(1))
    creator = item.findtext(_DC_CREATOR_TAG) or item.findtext("author") or ""
    return clean_text(creator)


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    cutoff = text.rfind(" ", 0, max_chars)
    if cutoff < int(max_chars * 0.7):
        cutoff = max_chars
    return text[:cutoff].rstrip(" ,;:-") + "..."


def _dedupe_tags(raw_tags: Sequence[str]) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        cleaned = clean_text(tag)
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            tags.append(cleaned)
    return tags


class GlobalBookRssSource(BaseBookSource):
    """해외 도서 신간/리뷰 RSS 피드 수집기."""

    def __init__(
        self,
        settings: Settings,
        feed_config: RssFeedConfig,
        client: httpx.Client | None = None,
        user_agent: str = DEFAULT_RSS_USER_AGENT,
    ) -> None:
        self.settings = settings
        self.feed_config = feed_config
        self.name = feed_config.name
        self._client = client
        self.user_agent = user_agent
        self.logger = get_logger(__name__, settings.log_level)

    def fetch(
        self,
        categories: Sequence[str],
        lookback_days: int = 7,
        today: date | None = None,
    ) -> SourceFetchResult:
        target_today = today or date.today()
        wanted_categories = set(categories)
        raw_count = 0
        collected: list[BookItem] = []

        owns_client = self._client is None
        client = self._client or httpx.Client(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )
        try:
            response = client.get(self.feed_config.feed_url)
            response.raise_for_status()
            root = ET.fromstring(response.text)

            for item in root.findall(".//item"):
                raw_count += 1
                title = clean_text(item.findtext("title"))
                if not title:
                    continue
                lowered_title = title.lower()
                if self.feed_config.skip_noise_titles and any(
                    pattern in lowered_title for pattern in _NOISE_TITLE_PATTERNS
                ):
                    continue

                pub_date = parse_date_str(item.findtext("pubDate"))
                if not is_within_lookback(pub_date, target_today, lookback_days):
                    continue

                raw_desc = item.findtext("description") or ""
                description = clean_text(raw_desc)
                encoded = clean_text(item.findtext(_CONTENT_ENCODED_TAG))

                if self.feed_config.prefer_content_encoded and len(encoded) > len(description):
                    description = encoded
                elif len(description) < 40 and len(encoded) > len(description):
                    description = encoded

                description = _truncate_text(description, self.feed_config.max_description_chars)

                feed_cats = _dedupe_tags([cat.text or "" for cat in item.findall("category")])
                category = _classify_english_category(
                    title=title,
                    description=description,
                    feed_categories=feed_cats,
                    default_category=self.feed_config.default_category,
                )
                if wanted_categories and category not in wanted_categories:
                    continue

                guid_text = item.findtext("guid") or ""
                isbn_match = _ISBN13_RE.search(f"{raw_desc} {guid_text}")
                isbn = normalize_isbn(isbn_match.group(1)) if isbn_match else ""

                collected.append(
                    BookItem(
                        isbn=isbn,
                        title=title,
                        author=_extract_author(title, item),
                        publisher=self.feed_config.publisher_label,
                        category=category,
                        published_date=pub_date.isoformat() if pub_date else "",
                        description=description,
                        price=None,
                        url=clean_text(item.findtext("link")),
                        source=self.name,
                        tags=feed_cats,
                    )
                )

            return SourceFetchResult(
                source=self.name,
                status="ok",
                raw_count=raw_count,
                items=collected,
            )
        except Exception as exc:
            self.logger.error("RSS 수집 실패 (%s): %s", self.name, exc)
            return SourceFetchResult(
                source=self.name,
                status="error",
                reason=str(exc),
                raw_count=raw_count,
                items=collected,
            )
        finally:
            if owns_client:
                client.close()
