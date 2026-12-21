"""Google Books API 해외 신간 수집 소스."""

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
    normalize_isbn,
    parse_google_books_date,
    parse_price,
)
from book_newsletter.utils.logger import get_logger

GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"

GOOGLE_BOOKS_CATEGORY_QUERIES: dict[str, str] = {
    "인문": "subject:humanities OR history",
    "철학": "subject:philosophy",
    "경영": "subject:business management",
    "경제": "subject:economics",
    "IT": "subject:computers OR artificial intelligence",
    "금융투자": "subject:finance OR investing",
}


def _extract_isbn(identifiers: list[dict[str, str]] | None) -> str:
    if not identifiers:
        return ""
    isbn13 = ""
    isbn10 = ""
    for entry in identifiers:
        id_type = str(entry.get("type", "")).upper()
        value = str(entry.get("identifier", ""))
        if id_type == "ISBN_13" and not isbn13:
            isbn13 = normalize_isbn(value)
        elif id_type == "ISBN_10" and not isbn10:
            isbn10 = normalize_isbn(value)
    return isbn13 or isbn10


class GoogleBooksSource(BaseBookSource):
    """Google Books API(`orderBy=newest`) 기반 해외 신간 수집기.

    API 키가 없어도 기본 호출을 시도하며, `.env`에 `GOOGLE_BOOKS_API_KEY`가
    설정되어 있으면 자동으로 `key` 파라미터를 전달합니다.
    """

    name = "google_books"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        max_results_per_category: int = 20,
        lang_restrict: str = "en",
    ) -> None:
        self.settings = settings
        self._client = client
        self.max_results_per_category = max_results_per_category
        self.lang_restrict = lang_restrict
        self.logger = get_logger(__name__, settings.log_level)

    def fetch(
        self,
        categories: Sequence[str],
        lookback_days: int = 7,
        today: date | None = None,
    ) -> SourceFetchResult:
        target_today = today or date.today()
        has_api_key = not is_placeholder_secret(self.settings.google_books_api_key)
        raw_count = 0
        collected: list[BookItem] = []

        owns_client = self._client is None
        client = self._client or httpx.Client(timeout=15.0)
        try:
            for category in categories:
                query = GOOGLE_BOOKS_CATEGORY_QUERIES.get(category)
                if not query:
                    self.logger.warning("Google Books 미매핑 카테고리 건너뜀: %s", category)
                    continue

                params: dict[str, str | int] = {
                    "q": query,
                    "orderBy": "newest",
                    "printType": "books",
                    "maxResults": self.max_results_per_category,
                }
                if self.lang_restrict:
                    params["langRestrict"] = self.lang_restrict
                if has_api_key:
                    params["key"] = self.settings.google_books_api_key

                response = client.get(GOOGLE_BOOKS_URL, params=params)
                if response.status_code == 429:
                    reason = (
                        "HTTP 429 쿼터 초과 — GOOGLE_BOOKS_API_KEY 확인 필요"
                        if has_api_key
                        else "익명 일일 쿼터 초과(HTTP 429) — .env에 GOOGLE_BOOKS_API_KEY 설정 권장"
                    )
                    self.logger.warning("Google Books 호출 중단: %s", reason)
                    return SourceFetchResult(
                        source=self.name,
                        status="error",
                        reason=reason,
                        raw_count=raw_count,
                        items=collected,
                    )

                response.raise_for_status()
                payload = response.json()

                for entry in payload.get("items", []):
                    raw_count += 1
                    volume = entry.get("volumeInfo", {})
                    published_date, in_range = parse_google_books_date(
                        volume.get("publishedDate"),
                        target_today,
                        lookback_days,
                    )
                    if not in_range:
                        continue

                    title = clean_text(volume.get("title"))
                    subtitle = clean_text(volume.get("subtitle"))
                    if subtitle:
                        title = f"{title}: {subtitle}" if title else subtitle

                    authors = ", ".join(
                        clean_text(author) for author in volume.get("authors", []) if clean_text(author)
                    )
                    sale_info = entry.get("saleInfo", {})
                    list_price = sale_info.get("listPrice") or {}
                    retail_price = sale_info.get("retailPrice") or {}
                    price = parse_price(list_price.get("amount")) or parse_price(
                        retail_price.get("amount")
                    )

                    collected.append(
                        BookItem(
                            isbn=_extract_isbn(volume.get("industryIdentifiers")),
                            title=title,
                            author=authors,
                            publisher=clean_text(volume.get("publisher")),
                            category=category,
                            published_date=published_date,
                            description=clean_text(volume.get("description")),
                            price=price,
                            url=str(
                                volume.get("infoLink") or volume.get("canonicalVolumeLink") or ""
                            ).strip(),
                            source=self.name,
                        )
                    )

            note = "" if has_api_key else "무키 호출"
            return SourceFetchResult(
                source=self.name,
                status="ok",
                reason=note,
                raw_count=raw_count,
                items=collected,
            )
        except Exception as exc:
            self.logger.error("Google Books 수집 실패: %s", exc)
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
