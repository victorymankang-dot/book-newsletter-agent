"""알라딘 신간 RSS 수집 소스 (API 키 불필요)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date
from typing import Sequence

import httpx
from bs4 import BeautifulSoup

from book_newsletter.config import Settings
from book_newsletter.models import BookItem
from book_newsletter.pipeline.sources.base import (
    BaseBookSource,
    SourceFetchResult,
    clean_text,
    is_within_lookback,
    normalize_isbn,
    normalize_title_key,
    parse_date_str,
    parse_price,
)
from book_newsletter.utils.logger import get_logger

ALADIN_RSS_URL_TEMPLATE = "https://www.aladin.co.kr/rss/new_all/{category_id}"

# 세부 분야를 `인문`보다 먼저 조회해 교차 중복 시 세부 카테고리가 우선 유지되도록 정렬
ALADIN_RSS_CATEGORY_IDS: dict[str, int] = {
    "철학": 51387,
    "경영": 2172,
    "경제": 3057,
    "금융투자": 172,
    "IT": 351,
    "인문": 656,
}

_ISBN13_RE = re.compile(r"\b(97[89]\d{10})\b")
_LIST_PRICE_RE = re.compile(r"정가\s*:\s*(?:<[^>]+>)*\s*([\d,]+)\s*원?")
_SALE_PRICE_RE = re.compile(r"판매가\s*:\s*(?:<[^>]+>)*\s*([\d,]+)\s*원?")
_INTRO_SPLIT_RE = re.compile(r"<img[^>]*intro_t\.gif[^>]*>", re.IGNORECASE)
_END_MARKER_RE = re.compile(r"<img[^>]*(?:content_t|subject_t)\.gif[^>]*>", re.IGNORECASE)

DEFAULT_ALADIN_RSS_UA = "BookNewsletterAgent/0.1 (+https://github.com/example/book-newsletter-agent)"


def _extract_intro_text(raw_html: str) -> str:
    """알라딘 RSS `<description>` HTML에서 책소개(`intro_t.gif` ~ `content_t/subject_t.gif`)만 추출합니다."""
    if not raw_html:
        return ""

    parts = _INTRO_SPLIT_RE.split(raw_html, maxsplit=1)
    if len(parts) == 2:
        after_intro = parts[1]
        body_part = _END_MARKER_RE.split(after_intro, maxsplit=1)[0]
        return clean_text(body_part)

    # intro_t.gif가 없을 때 subject_t.gif 이전 본문에서 헤더 메타 줄을 제외해 정제
    before_subject = _END_MARKER_RE.split(raw_html, maxsplit=1)[0]
    if "</h2>" in before_subject:
        after_header = before_subject.split("</h2>", 1)[1]
        return clean_text(after_header)
    return clean_text(before_subject)


def _split_title_meta(raw_title: str) -> tuple[str, str, str]:
    """`제목/저자/출판사` 형식의 RSS title을 분리합니다."""
    parts = [part.strip() for part in raw_title.split("/")]
    if len(parts) >= 3:
        return clean_text("/".join(parts[:-2])), clean_text(parts[-2]), clean_text(parts[-1])
    if len(parts) == 2:
        return clean_text(parts[0]), clean_text(parts[1]), ""
    return clean_text(raw_title), "", ""


def _parse_category_tags(raw_category: str | None) -> list[str]:
    if not raw_category:
        return []
    return [clean_text(part) for part in raw_category.split(">") if clean_text(part)]


def _normalize_aladin_url(guid_text: str, link_text: str) -> str:
    raw = (guid_text or link_text or "").strip()
    if raw.startswith("http://www.aladin.co.kr/"):
        return raw.replace("http://", "https://", 1)
    return raw


class AladinRssSource(BaseBookSource):
    """알라딘 신간 RSS(`/rss/new_all/<CID>`) 기반 수집기 (API 키 불필요)."""

    name = "aladin_rss"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        user_agent: str = DEFAULT_ALADIN_RSS_UA,
    ) -> None:
        self.settings = settings
        self._client = client
        self.user_agent = user_agent
        self.logger = get_logger(__name__, settings.log_level)

    def _ordered_categories(self, categories: Sequence[str]) -> list[str]:
        wanted = set(categories)
        ordered = [cat for cat in ALADIN_RSS_CATEGORY_IDS if cat in wanted]
        for cat in categories:
            if cat not in ALADIN_RSS_CATEGORY_IDS:
                self.logger.warning("알라딘 RSS 미매핑 카테고리 건너뜀: %s", cat)
        return ordered

    def _parse_item(self, item: ET.Element, category: str, target_today: date, lookback_days: int) -> BookItem | None:
        pub_date = parse_date_str(item.findtext("pubDate"))
        if not is_within_lookback(pub_date, target_today, lookback_days):
            return None

        raw_title = (item.findtext("title") or "").strip()
        raw_desc = item.findtext("description") or ""
        soup = BeautifulSoup(raw_desc, "html.parser")

        meta_title, author, publisher = _split_title_meta(raw_title)
        h2_link = soup.select_one("h2 a")
        title = clean_text(h2_link.get_text(" ", strip=True)) if h2_link else meta_title

        isbn_el = soup.select_one("span.isbn13")
        isbn = normalize_isbn(isbn_el.get_text(strip=True)) if isbn_el else ""
        if not isbn:
            isbn_match = _ISBN13_RE.search(raw_desc)
            isbn = isbn_match.group(1) if isbn_match else ""

        price_match = _LIST_PRICE_RE.search(raw_desc) or _SALE_PRICE_RE.search(raw_desc)
        price = parse_price(price_match.group(1)) if price_match else None

        description = _extract_intro_text(raw_desc)
        url = _normalize_aladin_url(item.findtext("guid") or "", item.findtext("link") or "")
        tags = _parse_category_tags(item.findtext("category"))

        return BookItem(
            isbn=isbn,
            title=title,
            author=author,
            publisher=publisher,
            category=category,
            published_date=pub_date.isoformat() if pub_date else "",
            description=description,
            price=price,
            url=url,
            source=self.name,
            tags=tags,
        )

    def fetch(
        self,
        categories: Sequence[str],
        lookback_days: int = 7,
        today: date | None = None,
    ) -> SourceFetchResult:
        target_today = today or date.today()
        ordered_categories = self._ordered_categories(categories)
        if not ordered_categories:
            return SourceFetchResult(
                source=self.name,
                status="skipped",
                reason="매핑되는 알라딘 RSS 카테고리 없음",
            )

        raw_count = 0
        collected: list[BookItem] = []
        seen_isbns: set[str] = set()
        seen_titles: set[str] = set()

        owns_client = self._client is None
        client = self._client or httpx.Client(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )
        try:
            for category in ordered_categories:
                cid = ALADIN_RSS_CATEGORY_IDS[category]
                url = ALADIN_RSS_URL_TEMPLATE.format(category_id=cid)
                response = client.get(url)
                response.raise_for_status()
                root = ET.fromstring(response.text)

                for item in root.findall(".//item"):
                    raw_count += 1
                    parsed = self._parse_item(item, category, target_today, lookback_days)
                    if parsed is None:
                        continue

                    isbn_key = normalize_isbn(parsed.isbn)
                    title_key = normalize_title_key(parsed.title)
                    if (isbn_key and isbn_key in seen_isbns) or (
                        title_key and title_key in seen_titles
                    ):
                        continue

                    if isbn_key:
                        seen_isbns.add(isbn_key)
                    if title_key:
                        seen_titles.add(title_key)
                    collected.append(parsed)

            return SourceFetchResult(
                source=self.name,
                status="ok",
                raw_count=raw_count,
                items=collected,
            )
        except Exception as exc:
            self.logger.error("알라딘 RSS 수집 실패: %s", exc)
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
