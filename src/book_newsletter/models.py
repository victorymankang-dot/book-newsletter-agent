"""5단계 파이프라인 단계 간 데이터 교환을 위한 도메인 모델."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass
class BookItem:
    """1단계(수집)에서 수집한 신간 도서 메타데이터."""

    isbn: str
    title: str
    author: str
    publisher: str
    category: str
    published_date: str
    description: str = ""
    price: int | None = None
    url: str = ""
    source: str = "aladin"
    sources: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.sources and self.source:
            self.sources = [self.source]
        elif self.source and self.source not in self.sources:
            self.sources.insert(0, self.source)

    def to_dict(self) -> dict[str, Any]:
        """모든 수집 소스가 통일하는 공통 딕셔너리 형식으로 변환합니다."""
        return {
            "title": self.title,
            "author": self.author,
            "publisher": self.publisher,
            "published_date": self.published_date,
            "price": self.price,
            "description": self.description,
            "url": self.url,
            "isbn": self.isbn,
            "category": self.category,
            "source": self.source,
            "sources": list(self.sources),
            "tags": list(self.tags),
        }


@dataclass
class SelectionDecision:
    """2단계(선별) 개별 채점 결과 (선정·탈락 항목 모두 기록)."""

    book: BookItem
    selected: bool
    total_score: float
    score_breakdown: dict[str, float] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected": self.selected,
            "total_score": round(self.total_score, 2),
            "score_breakdown": {k: round(v, 2) for k, v in self.score_breakdown.items()},
            "reason": self.reason,
            "title": self.book.title,
            "author": self.book.author,
            "publisher": self.book.publisher,
            "category": self.book.category,
            "published_date": self.book.published_date,
            "source": self.book.source,
            "sources": list(self.book.sources),
            "tags": list(self.book.tags),
            "isbn": self.book.isbn,
            "url": self.book.url,
            "description_length": len(self.book.description.strip()),
        }


@dataclass
class SelectedBook:
    """2단계(선별)에서 선정된 추천 후보 도서."""

    book: BookItem
    score: float
    selection_reason: str
    score_breakdown: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 2),
            "selection_reason": self.selection_reason,
            "score_breakdown": {k: round(v, 2) for k, v in self.score_breakdown.items()},
            "book": self.book.to_dict(),
        }


@dataclass
class BookDraft:
    """3단계(요약/인사이트)에서 생성된 뉴스레터 섹션 초안."""

    selected: SelectedBook
    headline: str = ""
    summary: str = ""
    insights: list[str] = field(default_factory=list)
    target_audience: str = ""
    one_line_hook: str = ""
    summary_lines: list[str] = field(default_factory=list)
    trend_significance: str = ""
    evidence_quotes: list[str] = field(default_factory=list)
    enriched_from_url: bool = False
    source_text_used: str = ""
    book_title: str | None = None
    book_author: str | None = None
    book_publisher: str | None = None
    book_source: str | None = None
    book_url: str | None = None

    def __post_init__(self) -> None:
        book = self.selected.book
        if self.book_title is None:
            self.book_title = book.title
        if self.book_author is None:
            self.book_author = book.author
        if self.book_publisher is None:
            self.book_publisher = book.publisher
        if self.book_source is None:
            self.book_source = book.source
        if self.book_url is None:
            self.book_url = book.url

        if not self.one_line_hook and self.headline:
            self.one_line_hook = self.headline
        elif not self.headline and self.one_line_hook:
            self.headline = self.one_line_hook

        if not self.summary and self.summary_lines:
            self.summary = "\n".join(self.summary_lines[:3])
        elif not self.summary_lines and self.summary:
            self.summary_lines = [line.strip() for line in self.summary.splitlines() if line.strip()][:3]

        if not self.insights:
            derived: list[str] = []
            if self.target_audience:
                derived.append(f"이런 분께 추천합니다: {self.target_audience}")
            if self.trend_significance:
                derived.append(f"지금 주목할 의미: {self.trend_significance}")
            self.insights = derived

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.book_title,
            "author": self.book_author,
            "publisher": self.book_publisher,
            "source": self.book_source,
            "category": self.selected.book.category,
            "url": self.book_url,
            "score": round(self.selected.score, 2),
            "one_line_hook": self.one_line_hook,
            "summary_lines": list(self.summary_lines),
            "target_audience": self.target_audience,
            "trend_significance": self.trend_significance,
            "evidence_quotes": list(self.evidence_quotes),
            "enriched_from_url": self.enriched_from_url,
            "headline": self.headline,
            "summary": self.summary,
            "insights": list(self.insights),
        }


@dataclass
class ReviewResult:
    """4단계(자동 검수) 결과."""

    draft: BookDraft
    passed: bool
    quality_score: float
    issues: list[str] = field(default_factory=list)
    code_check_passed: bool = True
    code_issues: list[str] = field(default_factory=list)
    llm_check_passed: bool = True
    llm_issues: list[str] = field(default_factory=list)
    retries_used: int = 0
    skipped: bool = False
    attempt_history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        book = self.draft.selected.book
        return {
            "title": book.title,
            "source": book.source,
            "category": book.category,
            "url": book.url,
            "passed": self.passed,
            "skipped": self.skipped,
            "quality_score": round(self.quality_score, 3),
            "retries_used": self.retries_used,
            "code_check_passed": self.code_check_passed,
            "code_issues": list(self.code_issues),
            "llm_check_passed": self.llm_check_passed,
            "llm_issues": list(self.llm_issues),
            "issues": list(self.issues),
            "attempt_history": list(self.attempt_history),
        }


@dataclass
class PublishResult:
    """5단계(발행) 결과."""

    channel: str
    published: bool
    item_count: int
    dry_run: bool
    published_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    message: str = ""
