"""도서 수집 소스 공통 인터페이스 및 정제 유틸리티."""

from __future__ import annotations

import calendar
import html
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Sequence

from book_newsletter.models import BookItem

TARGET_CATEGORIES: tuple[str, ...] = ("인문", "철학", "경영", "경제", "IT", "금융투자")

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_LEADING_BRACKET_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")
_NON_ALNUM_KO_RE = re.compile(r"[^0-9a-z가-힣]+")
_ISBN_TOKEN_RE = re.compile(r"\b(?:97[89]\d{10}|\d{9}[\dXx])\b")
_YEAR_MONTH_RE = re.compile(r"^(\d{4})-(\d{1,2})$")


@dataclass
class SourceFetchResult:
    """개별 소스 수집 결과 및 진단 통계."""

    source: str
    status: str  # "ok" | "skipped" | "error"
    reason: str = ""
    raw_count: int = 0
    items: list[BookItem] = field(default_factory=list)


def is_placeholder_secret(value: str | None) -> bool:
    """빈 값 또는 `.env.example` 기본 플레이스홀더 여부를 판별합니다."""
    if not value:
        return True
    cleaned = value.strip().lower()
    if not cleaned:
        return True
    return cleaned.startswith("your_") or cleaned.endswith("_here") or "example.com" in cleaned


def clean_text(raw: str | None) -> str:
    """HTML 태그 및 엔티티를 제거하고 공백을 정규화합니다."""
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    # `<textarea>` 내부에 이중 이스케이프된 태그가 있는 경우를 위해 한 번 더 처리
    if "&lt;" in unescaped or "&gt;" in unescaped or "&amp;" in unescaped:
        unescaped = html.unescape(unescaped)
    stripped = _TAG_RE.sub(" ", unescaped)
    stripped = html.unescape(stripped)
    return _SPACE_RE.sub(" ", stripped).strip()


def normalize_isbn(raw: str | None) -> str:
    """ISBN 문자열에서 숫자(및 X)를 추출하며 ISBN-13(978/979)을 우선 반환합니다."""
    if not raw:
        return ""
    tokens = _ISBN_TOKEN_RE.findall(raw.replace("-", ""))
    if not tokens:
        digits = re.sub(r"[^0-9Xx]", "", raw)
        if len(digits) in (10, 13):
            return digits.upper()
        return ""
    for token in tokens:
        if len(token) == 13 and token.startswith(("978", "979")):
            return token
    return tokens[0].upper()


def normalize_title_key(title: str | None) -> str:
    """중복 비교를 위해 제목에서 머리말 태그·공백·특수문자를 제거합니다."""
    if not title:
        return ""
    cleaned = clean_text(title)
    without_tag = _LEADING_BRACKET_RE.sub("", cleaned)
    return _NON_ALNUM_KO_RE.sub("", without_tag.lower())


def parse_date_str(raw: str | None) -> date | None:
    """다양한 한국어/표준/RFC 2822 날짜 문자열을 `date` 객체로 변환합니다."""
    if not raw:
        return None
    text = raw.strip()
    patterns = (
        r"(\d{4})-(\d{1,2})-(\d{1,2})",
        r"(\d{4})\.(\d{1,2})\.(\d{1,2})",
        r"(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일",
        r"^(\d{4})(\d{2})(\d{2})$",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            try:
                year, month, day = (int(match.group(i)) for i in (1, 2, 3))
                return date(year, month, day)
            except ValueError:
                return None

    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError, IndexError):
        return None


def parse_google_books_date(
    raw: str | None,
    today: date,
    lookback_days: int = 7,
) -> tuple[str, bool]:
    """Google Books `publishedDate`(`YYYY-MM-DD`, `YYYY-MM`, `YYYY`)를 해석합니다.

    연·월(`YYYY-MM`)까지만 제공되는 도서는 해당 월이 `[today - lookback_days, today]`
    구간과 겹치면 허용하며, 연도(`YYYY`)만 있거나 파싱 불가 시 제외합니다.
    """
    if not raw:
        return "", False
    text = raw.strip()
    full_date = parse_date_str(text)
    if full_date is not None:
        return full_date.isoformat(), is_within_lookback(full_date, today, lookback_days)

    ym_match = _YEAR_MONTH_RE.match(text)
    if ym_match:
        try:
            year = int(ym_match.group(1))
            month = int(ym_match.group(2))
            last_day = calendar.monthrange(year, month)[1]
            month_start = date(year, month, 1)
            month_end = date(year, month, last_day)
            window_start = today - timedelta(days=lookback_days)
            overlaps = month_start <= today and month_end >= window_start
            return f"{year:04d}-{month:02d}", overlaps
        except ValueError:
            return text, False

    return text, False


def is_within_lookback(
    pub_date: date | None,
    today: date,
    lookback_days: int = 7,
) -> bool:
    """출간일이 `[today - lookback_days, today]` 범위인지 확인합니다."""
    if pub_date is None:
        return False
    start_date = today - timedelta(days=lookback_days)
    return start_date <= pub_date <= today


def parse_price(raw: Any) -> int | None:
    """가격 값(`20,700원`, `20700` 등)에서 양의 정수를 추출합니다."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = int(raw)
        return value if value > 0 else None
    digits = re.sub(r"[^\d]", "", str(raw))
    if not digits:
        return None
    value = int(digits)
    return value if value > 0 else None


class BaseBookSource(ABC):
    """모든 온라인 서점 수집 소스의 추상 기반 클래스."""

    name: str = ""

    @abstractmethod
    def fetch(
        self,
        categories: Sequence[str],
        lookback_days: int = 7,
        today: date | None = None,
    ) -> SourceFetchResult:
        """지정한 카테고리와 기간 내 신간 도서를 수집합니다."""
