"""알라딘 Open API 신간 수집 소스."""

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

ALADIN_ITEM_LIST_URL = "https://www.aladin.co.kr/ttb/api/ItemList.aspx"

ALADIN_CATEGORY_IDS: dict[str, int] = {
    "인문": 656,
    "철학": 51387,
    "경영": 2172,
    "경제": 3057,
    "IT": 351,
    "금융투자": 172,
}


class AladinSource(BaseBookSource):
    """알라딘 TTB ItemList API 기반 최근 신간 수집기."""

    name = "aladin"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        max_results_per_category: int = 50,
    ) -> None:
        self.settings = settings
        self._client = client
        self.max_results_per_category = max_results_per_category
        self.logger = get_logger(__name__, settings.log_level)

    def fetch(
        self,
        categories: Sequence[str],
        lookback_days: int = 7,
        today: date | None = None,
    ) -> SourceFetchResult:
        if is_placeholder_secret(self.settings.aladin_ttb_key):
            return SourceFetchResult(
                source=self.name,
                status="skipped",
                reason="ALADIN_TTB_KEY 미설정",
            )

        target_today = today or date.today()
        raw_count = 0
        collected: list[BookItem] = []

        owns_client = self._client is None
        client = self._client or httpx.Client(timeout=15.0)
        try:
            for category in categories:
                category_id = ALADIN_CATEGORY_IDS.get(category)
                if category_id is None:
                    self.logger.warning("알라딘 미매핑 카테고리 건너뜀: %s", category)
                    continue

                params = {
                    "ttbkey": self.settings.aladin_ttb_key,
                    "QueryType": "ItemNewAll",
                    "SearchTarget": "Book",
                    "CategoryId": category_id,
                    "MaxResults": self.max_results_per_category,
                    "start": 1,
                    "output": "js",
                    "Version": "20131101",
                }
                response = client.get(ALADIN_ITEM_LIST_URL, params=params)
                response.raise_for_status()
                payload = response.json()

                if "errorCode" in payload:
                    message = payload.get("errorMessage", f"errorCode={payload['errorCode']}")
                    self.logger.error("알라딘 API 오류 (%s): %s", category, message)
                    return SourceFetchResult(
                        source=self.name,
                        status="error",
                        reason=str(message),
                        raw_count=raw_count,
                        items=collected,
                    )

                for entry in payload.get("item", []):
                    raw_count += 1
                    pub_date = parse_date_str(entry.get("pubDate"))
                    if not is_within_lookback(pub_date, target_today, lookback_days):
                        continue

                    isbn = normalize_isbn(entry.get("isbn13") or entry.get("isbn"))
                    price = parse_price(entry.get("priceStandard")) or parse_price(
                        entry.get("priceSales")
                    )
                    item = BookItem(
                        isbn=isbn,
                        title=clean_text(entry.get("title")),
                        author=clean_text(entry.get("author")),
                        publisher=clean_text(entry.get("publisher")),
                        category=category,
                        published_date=pub_date.isoformat() if pub_date else "",
                        description=clean_text(entry.get("description")),
                        price=price,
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
            self.logger.error("알라딘 수집 실패: %s", exc)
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
