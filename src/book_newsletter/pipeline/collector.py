"""1단계: 신간 도서 통합 수집, 중복 병합 및 진단 리포트 모듈."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Sequence

from book_newsletter.config import Settings
from book_newsletter.models import BookItem
from book_newsletter.pipeline.sources import (
    RSS_FEED_PRESETS,
    TARGET_CATEGORIES,
    AladinRssSource,
    AladinSource,
    BaseBookSource,
    GlobalBookRssSource,
    GoogleBooksSource,
    NaverBookSource,
    SourceFetchResult,
    Yes24Source,
)
from book_newsletter.pipeline.sources.base import normalize_isbn, normalize_title_key
from book_newsletter.utils.logger import get_logger


@dataclass
class DeduplicationStats:
    """중복 병합 통계."""

    total_before: int
    total_after: int
    merged_by_isbn: int
    merged_by_title: int


@dataclass
class CollectionReport:
    """전체 수집 결과 및 소스별 진단 리포트."""

    collected_at: str
    lookback_days: int
    categories: tuple[str, ...]
    source_results: list[SourceFetchResult]
    dedup_stats: DeduplicationStats
    books: list[BookItem]

    def to_common_dicts(self) -> list[dict[str, Any]]:
        """최종 도서 목록을 공통 딕셔너리 리스트로 반환합니다."""
        return [book.to_dict() for book in self.books]


def _merge_book_items(existing: BookItem, incoming: BookItem) -> BookItem:
    """동일 도서 두 건을 병합하며 더 풍부한 정보와 모든 출처를 유지합니다."""
    # ISBN이 있는 쪽을 기본 객체 기준으로 삼음
    primary, secondary = (
        (incoming, existing) if (not existing.isbn and incoming.isbn) else (existing, incoming)
    )

    merged_sources: list[str] = []
    for src in (*existing.sources, *incoming.sources):
        if src and src not in merged_sources:
            merged_sources.append(src)

    merged_tags: list[str] = []
    seen_tags: set[str] = set()
    for tag in (*existing.tags, *incoming.tags):
        tag_key = tag.strip().lower()
        if tag_key and tag_key not in seen_tags:
            seen_tags.add(tag_key)
            merged_tags.append(tag.strip())

    description = (
        primary.description
        if len(primary.description.strip()) >= len(secondary.description.strip())
        else secondary.description
    )

    return BookItem(
        isbn=normalize_isbn(primary.isbn or secondary.isbn),
        title=primary.title or secondary.title,
        author=primary.author or secondary.author,
        publisher=primary.publisher or secondary.publisher,
        category=primary.category or secondary.category,
        published_date=primary.published_date or secondary.published_date,
        description=description,
        price=primary.price if primary.price is not None else secondary.price,
        url=primary.url or secondary.url,
        source=primary.source or secondary.source,
        sources=merged_sources,
        tags=merged_tags,
    )


def deduplicate_books(books: Sequence[BookItem]) -> tuple[list[BookItem], DeduplicationStats]:
    """ISBN(1차) 및 정규화 제목(2차) 기준으로 중복 도서를 병합합니다."""
    merged: list[BookItem] = []
    isbn_index: dict[str, int] = {}
    title_index: dict[str, int] = {}
    merged_by_isbn = 0
    merged_by_title = 0

    for book in books:
        isbn_key = normalize_isbn(book.isbn)
        title_key = normalize_title_key(book.title)

        target_idx: int | None = None
        match_type: str | None = None

        if isbn_key and isbn_key in isbn_index:
            target_idx = isbn_index[isbn_key]
            match_type = "isbn"
        elif title_key and title_key in title_index:
            target_idx = title_index[title_key]
            match_type = "title"

        if target_idx is not None:
            combined = _merge_book_items(merged[target_idx], book)
            merged[target_idx] = combined
            if match_type == "isbn":
                merged_by_isbn += 1
            else:
                merged_by_title += 1

            combined_isbn = normalize_isbn(combined.isbn)
            combined_title = normalize_title_key(combined.title)
            if combined_isbn:
                isbn_index[combined_isbn] = target_idx
            if combined_title:
                title_index[combined_title] = target_idx
            continue

        new_idx = len(merged)
        normalized_book = BookItem(
            isbn=isbn_key,
            title=book.title,
            author=book.author,
            publisher=book.publisher,
            category=book.category,
            published_date=book.published_date,
            description=book.description,
            price=book.price,
            url=book.url,
            source=book.source,
            sources=list(book.sources),
            tags=list(book.tags),
        )
        merged.append(normalized_book)
        if isbn_key:
            isbn_index[isbn_key] = new_idx
        if title_key:
            title_index[title_key] = new_idx

    stats = DeduplicationStats(
        total_before=len(books),
        total_after=len(merged),
        merged_by_isbn=merged_by_isbn,
        merged_by_title=merged_by_title,
    )
    return merged, stats


def _desc_metrics(items: Sequence[BookItem], min_desc_len: int = 50) -> tuple[int, int, float]:
    if not items:
        return 0, 0, 0.0
    lengths = [len(item.description.strip()) for item in items]
    has_desc = sum(1 for length in lengths if length > 0)
    rich_desc = sum(1 for length in lengths if length >= min_desc_len)
    avg_len = sum(lengths) / len(lengths)
    return has_desc, rich_desc, avg_len


def format_collection_report(
    report: CollectionReport,
    min_desc_len: int = 50,
    sample_count: int = 5,
) -> str:
    """수집 결과와 책 소개(요약) 충실도를 콘솔 출력용 문자열로 포맷합니다."""
    lines: list[str] = []
    lines.append("=" * 96)
    lines.append("[1단계: 신간 도서 수집 리포트]")
    lines.append(
        f"- 기준일: {report.collected_at} | 기간: 최근 {report.lookback_days}일 "
        f"| 카테고리: {', '.join(report.categories)}"
    )
    lines.append("-" * 96)
    lines.append(
        f"{'소스':<18} {'상태':<8} {'원시수집':>8} {'기간내':>6} "
        f"{'소개보유':>8} {f'소개>={min_desc_len}자':>10} {'평균길이':>8}  비고"
    )
    lines.append("-" * 96)

    for res in report.source_results:
        has_desc, rich_desc, avg_len = _desc_metrics(res.items, min_desc_len)
        note = res.reason or "-"
        lines.append(
            f"{res.source:<18} {res.status:<8} {res.raw_count:>8} {len(res.items):>6} "
            f"{has_desc:>8} {rich_desc:>10} {avg_len:>7.1f}자  {note}"
        )

    dedup = report.dedup_stats
    lines.append("-" * 96)
    lines.append(
        f"- 중복 병합: 병합 전 {dedup.total_before}건 -> 최종 {dedup.total_after}건 "
        f"(ISBN 중복 {dedup.merged_by_isbn}건, 제목 중복 {dedup.merged_by_title}건 병합)"
    )

    total = len(report.books)
    if total > 0:
        has_desc, rich_desc, avg_len = _desc_metrics(report.books, min_desc_len)
        lengths = [len(b.description.strip()) for b in report.books]
        cat_counts = Counter(b.category for b in report.books)
        cat_summary = ", ".join(f"{cat} {cnt}권" for cat, cnt in cat_counts.most_common())
        lines.append(
            f"- 소개 충실도: 보유 {has_desc}/{total} ({has_desc / total * 100:.1f}%) | "
            f"{min_desc_len}자 이상 {rich_desc}/{total} ({rich_desc / total * 100:.1f}%) | "
            f"평균 {avg_len:.1f}자 (최소 {min(lengths)}자 / 최대 {max(lengths)}자)"
        )
        lines.append(f"- 카테고리 분포: {cat_summary}")
    else:
        lines.append("- 최종 수집된 도서가 없습니다.")

    if sample_count > 0 and report.books:
        lines.append("-" * 88)
        lines.append(f"[샘플 도서 미리보기 (상위 {min(sample_count, len(report.books))}권)]")
        for idx, book in enumerate(report.books[:sample_count], start=1):
            data = book.to_dict()
            desc_preview = data["description"][:120].strip()
            if len(data["description"]) > 120:
                desc_preview += "..."
            price_text = f"{data['price']:,}원" if data["price"] is not None else "가격미상"
            lines.append(
                f"{idx}. [{data['category']}] {data['title']} "
                f"| {data['author']} / {data['publisher']} | {data['published_date']} | {price_text}"
            )
            tags_text = f" | tags={data['tags'][:4]}" if data["tags"] else ""
            lines.append(
                f"   ISBN={data['isbn'] or '-'} | sources={data['sources']} | "
                f"소개길이={len(data['description'])}자{tags_text}"
            )
            lines.append(f"   URL={data['url']}")
            lines.append(f"   소개={desc_preview or '(없음)'}")

    lines.append("=" * 88)
    return "\n".join(lines)


class BookCollector:
    """알라딘, 네이버 도서, 예스24 3개 소스에서 신간 도서를 수집·병합합니다."""

    def __init__(
        self,
        settings: Settings,
        sources: Sequence[BaseBookSource] | None = None,
        max_yes24_per_category: int = 10,
    ) -> None:
        self.settings = settings
        self.logger = get_logger(__name__, settings.log_level)
        if sources is not None:
            self.sources: list[BaseBookSource] = list(sources)
        else:
            self.sources = [
                Yes24Source(settings, max_detail_per_category=max_yes24_per_category),
                GlobalBookRssSource(settings, RSS_FEED_PRESETS["bookriot_rss"]),
                AladinRssSource(settings),
            ]

    def _build_optional_source(self, key: str) -> BaseBookSource | None:
        if key == "aladin":
            return AladinSource(self.settings)
        if key == "naver":
            return NaverBookSource(self.settings)
        if key == "google_books":
            return GoogleBooksSource(self.settings)
        if key in RSS_FEED_PRESETS:
            return GlobalBookRssSource(self.settings, RSS_FEED_PRESETS[key])
        return None

    def _resolve_sources(self, enabled_sources: Sequence[str] | None) -> list[BaseBookSource]:
        if enabled_sources is None:
            return list(self.sources)

        by_name = {source.name.lower(): source for source in self.sources}
        resolved: list[BaseBookSource] = []
        for raw_name in enabled_sources:
            key = raw_name.strip().lower()
            if not key:
                continue
            if key in by_name:
                resolved.append(by_name[key])
                continue
            optional = self._build_optional_source(key)
            if optional is not None:
                resolved.append(optional)
            else:
                self.logger.warning("알 수 없는 수집 소스 건너뜀: %s", raw_name)
        return resolved

    def collect_with_report(
        self,
        categories: Sequence[str] | None = None,
        lookback_days: int = 7,
        enabled_sources: Sequence[str] | None = None,
        today: date | None = None,
    ) -> CollectionReport:
        """등록된 소스를 실행하고 중복 병합 및 진단 리포트를 반환합니다."""
        target_categories = tuple(categories) if categories else TARGET_CATEGORIES
        target_today = today or date.today()
        active_sources = self._resolve_sources(enabled_sources)

        self.logger.info(
            "[1단계: 수집] 시작 (기준일=%s, 최근 %d일, 카테고리=%s)",
            target_today.isoformat(),
            lookback_days,
            ", ".join(target_categories),
        )

        source_results: list[SourceFetchResult] = []
        raw_books: list[BookItem] = []

        for source in active_sources:
            result = source.fetch(
                categories=target_categories,
                lookback_days=lookback_days,
                today=target_today,
            )
            source_results.append(result)
            raw_books.extend(result.items)
            self.logger.info(
                "[1단계: 수집] %s -> status=%s, raw=%d, in_range=%d%s",
                result.source,
                result.status,
                result.raw_count,
                len(result.items),
                f" ({result.reason})" if result.reason else "",
            )

        deduped, dedup_stats = deduplicate_books(raw_books)
        deduped.sort(key=lambda item: (item.published_date, item.category, item.title), reverse=True)

        return CollectionReport(
            collected_at=target_today.isoformat(),
            lookback_days=lookback_days,
            categories=target_categories,
            source_results=source_results,
            dedup_stats=dedup_stats,
            books=deduped,
        )

    def collect_common_dicts(
        self,
        categories: Sequence[str] | None = None,
        lookback_days: int = 7,
        enabled_sources: Sequence[str] | None = None,
        today: date | None = None,
    ) -> list[dict[str, Any]]:
        """수집·병합된 도서 목록을 공통 딕셔너리 리스트로 반환합니다."""
        report = self.collect_with_report(
            categories=categories,
            lookback_days=lookback_days,
            enabled_sources=enabled_sources,
            today=today,
        )
        return report.to_common_dicts()

    def collect(self) -> list[BookItem]:
        """오케스트레이터(`NewsletterPipeline`) 연동용 수집 메서드."""
        self.logger.info("[1단계: 수집] 신간 도서 수집 시작 (dry_run=%s)", self.settings.dry_run)

        if self.settings.dry_run:
            self.logger.info("샘플 신간 데이터로 드라이런 수집을 수행합니다.")
            return [
                BookItem(
                    isbn="9791100000001",
                    title="AI 에이전트 설계와 실전 파이프라인",
                    author="김개발",
                    publisher="테크북스",
                    category="IT",
                    published_date=date.today().isoformat(),
                    description=(
                        "수집부터 선별, 요약/인사이트 생성, 자동 검수, 발행까지 이어지는 실전 AI 에이전트 "
                        "파이프라인 구축 가이드입니다. 실무 사례를 중심으로 데이터 품질 검증 전략과 자동화 "
                        "아키텍처 설계 원칙을 구체적으로 설명합니다."
                    ),
                    price=28000,
                    url="https://example.com/books/9791100000001",
                    source="sample",
                    tags=["IT", "인공지능", "신간"],
                ),
            ]

        return self.collect_with_report().books


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="1단계 신간 도서 수집 테스트 실행기")
    parser.add_argument("--lookback-days", type=int, default=7, help="최근 며칠 이내 신간을 수집할지 (기본: 7)")
    parser.add_argument(
        "--sources",
        type=str,
        default="yes24,bookriot_rss,aladin_rss",
        help="쉼표로 구분된 소스 목록 (추가 선택: aladin,naver,google_books,nyt_books_rss,fivebooks_rss,bookbrowse_rss,publishers_weekly_rss)",
    )
    parser.add_argument(
        "--categories",
        type=str,
        default=",".join(TARGET_CATEGORIES),
        help="쉼표로 구분된 카테고리 목록",
    )
    parser.add_argument(
        "--max-yes24-per-cat",
        type=int,
        default=10,
        help="예스24 카테고리별 최대 상세 조회 건수 (기본: 10)",
    )
    parser.add_argument("--samples", type=int, default=5, help="콘솔 미리보기 샘플 건수 (기본: 5)")
    parser.add_argument(
        "--save",
        action="store_true",
        help="수집 결과를 data/raw/books_YYYYMMDD.json에 공통 딕셔너리 JSON으로 저장",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    settings = Settings.from_env()
    collector = BookCollector(settings=settings, max_yes24_per_category=args.max_yes24_per_cat)

    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    categories = [c.strip() for c in args.categories.split(",") if c.strip()]

    report = collector.collect_with_report(
        categories=categories,
        lookback_days=args.lookback_days,
        enabled_sources=sources,
    )
    print(format_collection_report(report, sample_count=args.samples))

    if args.save:
        out_dir = settings.data_dir / "raw"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path: Path = out_dir / f"books_{report.collected_at.replace('-', '')}.json"
        out_path.write_text(
            json.dumps(report.to_common_dicts(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n저장 완료: {out_path}")


if __name__ == "__main__":
    main()
