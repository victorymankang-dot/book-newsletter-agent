"""네이버 도서 검색 API 신간 수집 소스."""

from __future__ import annotations

from datetime import date
from typing import Sequence

import httpx

from book_newsletter.config import Settings
from book_newsletter.models import BookItem
from book_newsletter.pipeline.sources.base import (
    BaseBookSource,
    SourceFetchResult,
    clean_text,
    is_placeholder_secret,
    is_within_lookback,
    normalize_isbn,
    parse_date_str,
    parse_price,
)
from book_newsletter.utils.logger import get_logger

NAVER_BOOK_SEARCH_URL = "https://openapi.naver.com/v1/search/book.json"

NAVER_CATEGORY_QUERIES: dict[str, tuple[str, ...]] = {
    "인문": ("인문",),
    "철학": ("철학",),
    "경영": ("경영",),
    "경제": ("경제",),
    "IT": ("IT", "인공지능"),
    "금융투자": ("금융투자", "재테크"),
}


class NaverBookSource(BaseBookSource):
    """네이버 도서 검색 API(`sort=date`) 기반 최근 신간 수집기."""

    name = "naver"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        display_per_query: int = 50,
    ) -> None:
        self.settings = settings
        self._client = client
        self.display_per_query = display_per_query
        self.logger = get_logger(__name__, settings.log_level)

    def fetch(
        self,
        categories: Sequence[str],
        lookback_days: int = 7,
        today: date | None = None,
    ) -> SourceFetchResult:
        if is_placeholder_secret(self.settings.naver_client_id) or is_placeholder_secret(
            self.settings.naver_client_secret
        ):
            return SourceFetchResult(
                source=self.name,
                status="skipped",
                reason="NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 미설정",
            )

        target_today = today or date.today()
        raw_count = 0
        collected: list[BookItem] = []

        headers = {
            "X-Naver-Client-Id": self.settings.naver_client_id,
            "X-Naver-Client-Secret": self.settings.naver_client_secret,
        }

        owns_client = self._client is None
        client = self._client or httpx.Client(timeout=15.0)
        try:
            for category in categories:
                queries = NAVER_CATEGORY_QUERIES.get(category, (category,))
                for query in queries:
                    params = {
                        "query": query,
                        "display": self.display_per_query,
                        "start": 1,
                        "sort": "date",
                    }
                    response = client.get(NAVER_BOOK_SEARCH_URL, params=params, headers=headers)
                    response.raise_for_status()
                    payload = response.json()

                    for entry in payload.get("items", []):
                        raw_count += 1
                        pub_date = parse_date_str(entry.get("pubdate"))
                        if not is_within_lookback(pub_date, target_today, lookback_days):
                            continue

                        raw_author = str(entry.get("author", "")).replace("^", ", ")
                        item = BookItem(
                            isbn=normalize_isbn(entry.get("isbn")),
                            title=clean_text(entry.get("title")),
                            author=clean_text(raw_author),
                            publisher=clean_text(entry.get("publisher")),
                            category=category,
                            published_date=pub_date.isoformat() if pub_date else "",
                            description=clean_text(entry.get("description")),
                            price=parse_price(entry.get("discount")),
                            url=str(entry.get("link", "")).strip(),
                            source=self.name,
                        )
                        collected.append(item)

            return SourceFetchResult(
                source=self.name,
                status="ok",
                raw_count=raw_count,
                items=collected,
            )
        except Exception as exc:
            self.logger.error("네이버 도서 API 수집 실패: %s", exc)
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
