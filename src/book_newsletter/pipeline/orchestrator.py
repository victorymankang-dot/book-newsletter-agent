"""5단계 파이프라인 전체 실행 오케스트레이터."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from book_newsletter.config import Settings
from book_newsletter.models import BookDraft, PublishResult, ReviewResult, SelectionDecision
from book_newsletter.pipeline.collector import BookCollector
from book_newsletter.pipeline.publisher import NewsletterPublisher
from book_newsletter.pipeline.reviewer import DraftReviewer
from book_newsletter.pipeline.selector import BookSelector
from book_newsletter.pipeline.summarizer import BookSummarizer
from book_newsletter.utils.logger import get_logger


@dataclass
class PipelineRunSummary:
    """1~5단계 전체 실행 결과 요약."""

    collected_count: int
    selected_count: int
    rejected_count: int
    drafts: list[BookDraft]
    review_results: list[ReviewResult]
    publish_result: PublishResult
    selection_log_path: Path | None = None
    verification_log_path: Path | None = None
    newsletter_markdown: str = ""
    decisions: list[SelectionDecision] | None = None


class NewsletterPipeline:
    """수집 -> 선별 -> 요약/인사이트 -> 자동 검수 -> 발행 파이프라인 실행기."""

    def __init__(
        self,
        settings: Settings,
        collector: BookCollector | None = None,
        selector: BookSelector | None = None,
        summarizer: BookSummarizer | None = None,
        reviewer: DraftReviewer | None = None,
        publisher: NewsletterPublisher | None = None,
    ) -> None:
        self.settings = settings
        self.logger = get_logger(__name__, settings.log_level)
        self.collector = collector or BookCollector(settings)
        self.selector = selector or BookSelector(settings)
        self.summarizer = summarizer or BookSummarizer(settings)
        self.reviewer = reviewer or DraftReviewer(settings)
        self.publisher = publisher or NewsletterPublisher(settings)

    def run_full(
        self,
        lookback_days: int = 7,
        enabled_sources: Sequence[str] | None = None,
        channel: str = "auto",
        save_logs: bool | None = None,
        save_archive: bool | None = None,
    ) -> PipelineRunSummary:
        """1~5단계 파이프라인을 순차 실행하고 단계별 결과와 로그 경로를 반환합니다."""
        should_save = (not self.settings.dry_run) if save_logs is None else save_logs
        self.logger.info("신간 추천 뉴스레터 5단계 파이프라인 실행 시작 (dry_run=%s)", self.settings.dry_run)

        # 1단계: 수집
        if self.settings.dry_run:
            raw_books = self.collector.collect()
        else:
            report = self.collector.collect_with_report(
                lookback_days=lookback_days,
                enabled_sources=enabled_sources,
            )
            raw_books = report.books

        # 2단계: 선별 & selection_log.json 저장
        sel_log_path = self.selector.default_log_path if should_save else None
        selected_books, decisions = self.selector.select_with_decisions(
            raw_books,
            log_path=sel_log_path,
            save_log=should_save,
        )

        # 3단계: 요약/인사이트
        drafts = self.summarizer.summarize(selected_books)

        # 4단계: 코드 + LLM 자동 검수 (최대 2회 재작성 + 실패 건 skip + verification_log.json)
        ver_log_path = self.reviewer.default_log_path if should_save else None
        review_results = self.reviewer.review(
            drafts,
            rewriter=self.summarizer.rewrite_draft,
            log_path=ver_log_path,
            save_log=should_save,
        )

        # 5단계: 발행 (검수 통과 0건 예외 처리 포함)
        approved = [r for r in review_results if r.passed]
        markdown = self.publisher.render_markdown(approved) if approved else ""
        publish_result = self.publisher.publish(
            review_results,
            channel=channel,
            save_archive=save_archive,
        )

        self.logger.info(
            "파이프라인 실행 종료 (published=%s, channel=%s, items=%d)",
            publish_result.published,
            publish_result.channel,
            publish_result.item_count,
        )
        return PipelineRunSummary(
            collected_count=len(raw_books),
            selected_count=len(selected_books),
            rejected_count=len(decisions) - len(selected_books),
            drafts=drafts,
            review_results=review_results,
            publish_result=publish_result,
            selection_log_path=sel_log_path,
            verification_log_path=ver_log_path,
            newsletter_markdown=markdown,
            decisions=decisions,
        )

    def run(self, channel: str = "auto") -> PublishResult:
        """기존 호출 호환용 엔트리 메서드."""
        return self.run_full(channel=channel).publish_result
