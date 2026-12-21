#!/usr/bin/env python3
"""1~5단계(수집 -> 선별 -> 요약/인사이트 -> 자동 검수 -> 발행) 통합 실행기."""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from book_newsletter.config import Settings  # noqa: E402
from book_newsletter.pipeline.collector import BookCollector  # noqa: E402
from book_newsletter.pipeline.orchestrator import NewsletterPipeline  # noqa: E402
from book_newsletter.pipeline.publisher import NewsletterPublisher  # noqa: E402
from book_newsletter.pipeline.reviewer import DraftReviewer, run_deliberate_error_test  # noqa: E402
from book_newsletter.pipeline.selector import BookSelector  # noqa: E402
from book_newsletter.pipeline.summarizer import BookSummarizer  # noqa: E402


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="온라인 서점 신간 추천 뉴스레터 1~5단계 통합 실행기",
    )
    parser.add_argument("--lookback-days", type=int, default=7, help="수집 대상 기간(일, 기본: 7)")
    parser.add_argument(
        "--sources",
        type=str,
        default="yes24,bookriot_rss,aladin_rss",
        help="쉼표로 구분된 수집 소스 목록",
    )
    parser.add_argument("--top-k", type=int, default=4, help="선별할 최대 항목 수 (기본: 4)")
    parser.add_argument("--min-score", type=float, default=6.0, help="선별 합격 점수 (10점 만점, 기본: 6.0)")
    parser.add_argument(
        "--max-yes24-per-cat",
        type=int,
        default=6,
        help="예스24 카테고리당 최대 상세 조회 건수 (기본: 6)",
    )
    parser.add_argument(
        "--channel",
        type=str,
        default="auto",
        choices=("auto", "discord", "slack", "email"),
        help="5단계 발송 채널 선택 (기본: auto)",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="실제 웹훅/이메일 발송 활성화 (기본은 로컬 아카이브 및 콘솔 미리보기)",
    )
    parser.add_argument("--no-llm", action="store_true", help="LLM 호출 없이 오프라인 규칙 모드로 실행")
    parser.add_argument(
        "--test-review",
        action="store_true",
        help="일부러 틀린 메타데이터·할루시네이션을 넣어 4단계 검수가 걸러내는지 테스트",
    )
    return parser.parse_args()


def _print_deliberate_test(settings: Settings, use_llm: bool) -> int:
    print("=" * 84)
    print("[4단계 자동 검수 자가 테스트 — 의도적 오류/할루시네이션 검출]")
    result = run_deliberate_error_test(settings=settings, use_llm=use_llm)

    code_status = "검출 성공" if result["caught_code_error"] else "검출 실패"
    print(f"\n1) 코드 검수 (틀린 제목/저자/URL/가짜 인용문 주입): {code_status}")
    for issue in result["code_issues"]:
        print(f"   - {issue}")

    if result["llm_tested"]:
        llm_status = "검출 성공" if result["caught_llm_hallucination"] else "검출 실패"
        print(
            f"\n2) LLM 검수 (가짜 책 제목·수상 이력·통계 주입): {llm_status} "
            f"(quality_score={result['llm_quality_score']:.2f})"
        )
        for issue in result["llm_issues"]:
            print(f"   - {issue}")
        all_ok = bool(result["caught_code_error"] and result["caught_llm_hallucination"])
    else:
        print("\n2) LLM 검수: 건너뜀 (LLM 비활성 또는 API 키 미설정)")
        all_ok = bool(result["caught_code_error"])

    print("=" * 84)
    return 0 if all_ok else 1


def main() -> None:
    args = _parse_args()
    settings = Settings.from_env()
    use_llm = not args.no_llm
    if use_llm:
        settings = replace(settings, dry_run=False)

    if args.test_review:
        sys.exit(_print_deliberate_test(settings, use_llm=use_llm))

    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    collector = BookCollector(settings=settings, max_yes24_per_category=args.max_yes24_per_cat)
    selector = BookSelector(settings=settings, top_k=args.top_k, min_score=args.min_score)
    summarizer = BookSummarizer(settings=settings, use_llm=use_llm)
    reviewer = DraftReviewer(settings=settings, max_retries=2, use_llm=use_llm)
    publisher = NewsletterPublisher(settings=settings)

    # `--send`가 없고 dry_run이 False일 때는 외부 웹훅 오발송을 방지하기 위해 로컬 아카이브만 수행
    pipeline = NewsletterPipeline(
        settings=settings,
        collector=collector,
        selector=selector,
        summarizer=summarizer,
        reviewer=reviewer,
        publisher=publisher,
    )

    if not args.send and not settings.dry_run:
        # 1~4단계는 라이브(실제 수집/LLM)로 실행하고 5단계만 안전하게 로컬 아카이브 저장
        raw_report = collector.collect_with_report(
            lookback_days=args.lookback_days,
            enabled_sources=sources,
        )
        selected_books, decisions = selector.select_with_decisions(
            raw_report.books,
            log_path=selector.default_log_path,
            save_log=True,
        )
        drafts = summarizer.summarize(selected_books)
        review_results = reviewer.review(
            drafts,
            rewriter=summarizer.rewrite_draft,
            log_path=reviewer.default_log_path,
            save_log=True,
        )
        approved = [r for r in review_results if r.passed]
        markdown = publisher.render_markdown(approved) if approved else ""
        preview_pub = NewsletterPublisher(replace(settings, dry_run=True)).publish(
            review_results,
            channel=args.channel,
            save_archive=bool(approved),
        )
        passed_cnt = len(approved)
        skipped_cnt = sum(1 for r in review_results if r.skipped)
        retries_cnt = sum(r.retries_used for r in review_results)
        collected_cnt = len(raw_report.books)
        selected_cnt = len(selected_books)
        rejected_cnt = len(decisions) - len(selected_books)
        sel_log = selector.default_log_path
        ver_log = reviewer.default_log_path
    else:
        summary = pipeline.run_full(
            lookback_days=args.lookback_days,
            enabled_sources=sources,
            channel=args.channel,
            save_logs=True,
            save_archive=True,
        )
        preview_pub = summary.publish_result
        markdown = summary.newsletter_markdown
        passed_cnt = sum(1 for r in summary.review_results if r.passed)
        skipped_cnt = sum(1 for r in summary.review_results if r.skipped)
        retries_cnt = sum(r.retries_used for r in summary.review_results)
        collected_cnt = summary.collected_count
        selected_cnt = summary.selected_count
        rejected_cnt = summary.rejected_count
        sel_log = summary.selection_log_path
        ver_log = summary.verification_log_path

    print("\n" + "=" * 88)
    print("[1~5단계 신간 추천 뉴스레터 통합 실행 결과]")
    print(f"- 1단계 수집: {collected_cnt}건")
    print(f"- 2단계 선별: 선정 {selected_cnt}건 / 탈락 {rejected_cnt}건 (로그: {sel_log})")
    print(
        f"- 4단계 검수: 통과 {passed_cnt}건 / 건너뜀 {skipped_cnt}건 / 총 재작성 {retries_cnt}회 "
        f"(로그: {ver_log})"
    )
    print(
        f"- 5단계 발행: channel={preview_pub.channel} | published={preview_pub.published} | "
        f"items={preview_pub.item_count} | dry_run={preview_pub.dry_run}"
    )
    if not preview_pub.dry_run and preview_pub.message:
        print(f"  비고: {preview_pub.message}")
    print("=" * 88)

    if markdown:
        print("\n" + markdown)
    else:
        print("\n[안내] 검수를 통과한 항목이 0건이어서 뉴스레터 발행을 건너뛰었습니다.")


if __name__ == "__main__":
    main()
