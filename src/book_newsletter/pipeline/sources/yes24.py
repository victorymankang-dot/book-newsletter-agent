"""예스24 신간 페이지 수집 소스 (런타임 robots.txt 확인 준수).

실측 참고 (2026-12):
- 예스24 기존 RSS(`/_par_/Rss/KNU*.xml`)는 2025-06-08 이후 업데이트가 중단됨.
- 교보문고 `robots.txt`는 데이터 API(`/api/gw`)를 `Disallow`하고 `/new/`는 CSR 페이지임.
- 예스24 `robots.txt`는 `/Product/Category/NewProduct`와 `/product/goods/<id>`를 허용하며
  `/campaign/` 펀딩 링크 등을 차단하므로, 런타임 `RobotFileParser` 확인과 경로 정규식을
  이중으로 적용해 허용된 일반 도서 페이지만 수집한다.
"""

from __future__ import annotations

import re
import time
import urllib.robotparser
from datetime import date
from typing import Sequence
from urllib.parse import urljoin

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
    parse_date_str,
    parse_price,
)
from book_newsletter.utils.logger import get_logger

YES24_BASE_URL = "https://www.yes24.com"
YES24_ROBOTS_URL = f"{YES24_BASE_URL}/robots.txt"
YES24_NEW_PRODUCT_URL = f"{YES24_BASE_URL}/Product/Category/NewProduct"

DEFAULT_USER_AGENT = "BookNewsletterAgent/0.1 (+https://github.com/example/book-newsletter-agent)"

# (예스24 카테고리 번호, 기본 매핑 카테고리)
YES24_CATEGORY_PAGES: tuple[tuple[str, str], ...] = (
    ("001001019", "인문"),
    ("001001025", "경영"),
    ("001001003", "IT"),
)

_GOODS_PATH_RE = re.compile(r"^/product/goods/(\d+)$", re.IGNORECASE)
_ISBN13_RE = re.compile(r"\b(97[89]\d{10})\b")
_INTRO_HEADER_RE = re.compile(r"^책\s*소개\s*")

_PHILOSOPHY_KEYWORDS = (
    "철학",
    "사상",
    "니체",
    "칸트",
    "플라톤",
    "아리스토텔레스",
    "하이데거",
    "윤리",
    "인식론",
    "형이상학",
    "스토아",
)
_FINANCE_KEYWORDS = (
    "투자",
    "주식",
    "재테크",
    "트레이더",
    "펀드",
    "etf",
    "부동산",
    "금융",
    "채권",
    "코인",
    "비트코인",
    "캔들차트",
    "밸류업",
    "배당",
    "자산",
)
_ECONOMY_KEYWORDS = (
    "경제",
    "거시",
    "환율",
    "금리",
    "인플레이션",
    "거시경제",
    "시장",
    "무역",
    "관세",
    "자본주의",
)


def _classify_category(default_category: str, title: str, description: str, detail_cat: str) -> str:
    """세부 분류/제목/소개를 기준으로 6개 대상 카테고리 중 하나로 세분화합니다."""
    text = f"{detail_cat} {title} {description[:200]}".lower()
    if default_category == "인문":
        if any(keyword in text for keyword in _PHILOSOPHY_KEYWORDS):
            return "철학"
        return "인문"
    if default_category == "경영":
        if any(keyword in text for keyword in _FINANCE_KEYWORDS):
            return "금융투자"
        if any(keyword in text for keyword in _ECONOMY_KEYWORDS):
            return "경제"
        return "경영"
    return default_category


class Yes24Source(BaseBookSource):
    """예스24 신간 페이지 기반 수집기 (robots.txt 준수)."""

    name = "yes24"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        max_detail_per_category: int = 15,
        request_delay_sec: float = 0.2,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.settings = settings
        self._client = client
        self.max_detail_per_category = max_detail_per_category
        self.request_delay_sec = request_delay_sec
        self.user_agent = user_agent
        self.logger = get_logger(__name__, settings.log_level)

    def _load_robots_parser(self, client: httpx.Client) -> urllib.robotparser.RobotFileParser:
        parser = urllib.robotparser.RobotFileParser()
        parser.set_url(YES24_ROBOTS_URL)
        response = client.get(YES24_ROBOTS_URL)
        response.raise_for_status()
        parser.parse(response.text.splitlines())
        return parser

    def _is_allowed(self, parser: urllib.robotparser.RobotFileParser, url: str) -> bool:
        return parser.can_fetch(self.user_agent, url) and parser.can_fetch("*", url)

    def _parse_list_page(self, html_text: str) -> list[dict[str, str]]:
        soup = BeautifulSoup(html_text, "html.parser")
        seen_goods: set[str] = set()
        candidates: list[dict[str, str]] = []

        for unit in soup.select("div.itemUnit"):
            name_el = unit.select_one("a.gd_name")
            if not name_el:
                continue

            href = str(name_el.get("href", "")).strip()
            match = _GOODS_PATH_RE.match(href)
            if not match:
                # `/campaign/` 펀딩 페이지 등 허용되지 않거나 비정규 도서 링크 제외
                continue

            goods_no = match.group(1)
            if goods_no in seen_goods:
                continue
            seen_goods.add(goods_no)

            auth_el = unit.select_one("span.authPub.info_auth")
            pub_el = unit.select_one("span.authPub.info_pub")
            price_el = unit.select_one("strong.txt_num em.yes_b")
            candidates.append(
                {
                    "goods_no": goods_no,
                    "url": urljoin(YES24_BASE_URL, f"/product/goods/{goods_no}"),
                    "title": clean_text(name_el.get_text(" ", strip=True)),
                    "author": clean_text(auth_el.get_text(" ", strip=True)) if auth_el else "",
                    "publisher": clean_text(pub_el.get_text(" ", strip=True)) if pub_el else "",
                    "price": clean_text(price_el.get_text(" ", strip=True)) if price_el else "",
                }
            )

        return candidates

    def _extract_table_value(self, soup: BeautifulSoup, label_keyword: str) -> str:
        for row in soup.select("#infoset_specific tr"):
            th = row.select_one("th")
            td = row.select_one("td")
            if th and td and label_keyword.lower() in th.get_text(" ", strip=True).lower():
                return clean_text(td.get_text(" ", strip=True))
        return ""

    def _extract_description(self, soup: BeautifulSoup) -> str:
        intro = soup.select_one("#infoset_introduce")
        if intro:
            textarea = intro.select_one("textarea.txtContentText")
            if textarea:
                text = clean_text(textarea.get_text())
                if text:
                    return _INTRO_HEADER_RE.sub("", text).strip()

            inner = intro.select_one(".infoWrap_txtInner")
            if inner:
                text = clean_text(inner.get_text(" ", strip=True))
                if text:
                    return _INTRO_HEADER_RE.sub("", text).strip()

            text = clean_text(intro.get_text(" ", strip=True))
            if text:
                return _INTRO_HEADER_RE.sub("", text).strip()

        og_desc = soup.select_one('meta[property="og:description"]')
        if og_desc and og_desc.get("content"):
            return clean_text(str(og_desc["content"]))
        return ""

    def _extract_detail_category(self, soup: BeautifulSoup) -> str:
        cat_el = soup.select_one("#infoset_goodsCate")
        if cat_el:
            return clean_text(cat_el.get_text(" ", strip=True))
        return ""

    def _extract_price(self, soup: BeautifulSoup, fallback_price: str) -> int | None:
        # 정가 우선, 없으면 판매가 또는 목록 가격 사용
        for selector in (
            "tr.accentRow span.nor_price em.yes_m",
            "span.nor_price em.yes_m",
            "span.nor_price",
            "em.yes_m",
        ):
            el = soup.select_one(selector)
            if el:
                parsed = parse_price(el.get_text(" ", strip=True))
                if parsed:
                    return parsed
        return parse_price(fallback_price)

    def _parse_detail_page(
        self,
        html_text: str,
        candidate: dict[str, str],
        default_category: str,
    ) -> tuple[BookItem, date | None]:
        soup = BeautifulSoup(html_text, "html.parser")

        title_el = soup.select_one("h2.gd_name")
        auth_el = soup.select_one("span.gd_auth")
        pub_el = soup.select_one("span.gd_pub")
        date_el = soup.select_one("span.gd_date")

        title = clean_text(title_el.get_text(" ", strip=True)) if title_el else candidate["title"]
        author = clean_text(auth_el.get_text(" ", strip=True)) if auth_el else candidate["author"]
        publisher = (
            clean_text(pub_el.get_text(" ", strip=True)) if pub_el else candidate["publisher"]
        )

        raw_date = date_el.get_text(" ", strip=True) if date_el else ""
        if not raw_date:
            raw_date = self._extract_table_value(soup, "발행일")
        pub_date = parse_date_str(raw_date)

        isbn_text = self._extract_table_value(soup, "ISBN13")
        isbn = normalize_isbn(isbn_text)
        if not isbn:
            match = _ISBN13_RE.search(html_text)
            isbn = match.group(1) if match else ""

        description = self._extract_description(soup)
        detail_cat = self._extract_detail_category(soup)
        category = _classify_category(default_category, title, description, detail_cat)
        price = self._extract_price(soup, candidate["price"])

        item = BookItem(
            isbn=isbn,
            title=title,
            author=author,
            publisher=publisher,
            category=category,
            published_date=pub_date.isoformat() if pub_date else "",
            description=description,
            price=price,
            url=candidate["url"],
            source=self.name,
        )
        return item, pub_date

    def _select_category_pages(self, categories: Sequence[str]) -> list[tuple[str, str]]:
        wanted = set(categories)
        pages: list[tuple[str, str]] = []
        for code, default_cat in YES24_CATEGORY_PAGES:
            if default_cat == "인문" and (wanted & {"인문", "철학"}):
                pages.append((code, default_cat))
            elif default_cat == "경영" and (wanted & {"경영", "경제", "금융투자"}):
                pages.append((code, default_cat))
            elif default_cat == "IT" and "IT" in wanted:
                pages.append((code, default_cat))
        return pages

    def fetch(
        self,
        categories: Sequence[str],
        lookback_days: int = 7,
        today: date | None = None,
    ) -> SourceFetchResult:
        target_today = today or date.today()
        wanted_categories = set(categories)
        pages = self._select_category_pages(categories)
        if not pages:
            return SourceFetchResult(
                source=self.name,
                status="skipped",
                reason="요청 카테고리와 매핑되는 예스24 페이지 없음",
            )

        raw_count = 0
        collected: list[BookItem] = []

        owns_client = self._client is None
        client = self._client or httpx.Client(
            timeout=15.0,
            headers={"User-Agent": self.user_agent},
            follow_redirects=True,
        )
        try:
            robots = self._load_robots_parser(client)

            for category_code, default_category in pages:
                list_url = f"{YES24_NEW_PRODUCT_URL}?categoryNumber={category_code}"
                if not self._is_allowed(robots, list_url):
                    self.logger.warning("robots.txt 차단으로 목록 페이지 건너뜀: %s", list_url)
                    continue

                list_resp = client.get(list_url)
                list_resp.raise_for_status()
                candidates = self._parse_list_page(list_resp.text)[: self.max_detail_per_category]

                for candidate in candidates:
                    detail_url = candidate["url"]
                    if not self._is_allowed(robots, detail_url):
                        self.logger.warning("robots.txt 차단으로 상세 페이지 건너뜀: %s", detail_url)
                        continue

                    if self.request_delay_sec > 0:
                        time.sleep(self.request_delay_sec)

                    try:
                        detail_resp = client.get(detail_url)
                        detail_resp.raise_for_status()
                    except Exception as exc:
                        self.logger.warning("예스24 상세 조회 실패 (%s): %s", detail_url, exc)
                        continue

                    raw_count += 1
                    item, pub_date = self._parse_detail_page(
                        detail_resp.text,
                        candidate,
                        default_category,
                    )
                    if not is_within_lookback(pub_date, target_today, lookback_days):
                        continue
                    if wanted_categories and item.category not in wanted_categories:
                        continue
                    collected.append(item)

            return SourceFetchResult(
                source=self.name,
                status="ok",
                raw_count=raw_count,
                items=collected,
            )
        except Exception as exc:
            self.logger.error("예스24 수집 실패: %s", exc)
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
