"""4단계 자동 검수(코드+LLM+재작성/스킵+verification_log.json) 및 5단계 발행 단위 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from book_newsletter.config import Settings
from book_newsletter.models import BookDraft, BookItem, ReviewResult, SelectedBook
from book_newsletter.pipeline.publisher import NewsletterPublisher
from book_newsletter.pipeline.reviewer import (
    DraftReviewer,
    run_code_check,
    run_deliberate_error_test,
)
from book_newsletter.utils.llm import LLMClient


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _sample_selected() -> SelectedBook:
    book = BookItem(
        isbn="9791100009999",
        title="AI는 어디서 돈을 버는가",
        author="이소연 지음",
        publisher="성장출판",
        category="경제",
        published_date="2026-12-18",
        description=(
            "이 책은 토큰 한 개의 원가에서 출발해 AI 산업 전체의 돈 흐름을 읽는 안내서다. "
            "AI 산업을 여덟 층으로 나누고 구독료 1만 원이 층마다 어떻게 배분되는지 계산한다."
        ),
        price=19000,
        url="https://www.aladin.co.kr/shop/wproduct.aspx?itemID=409654905",
        source="aladin_rss",
    )
    return SelectedBook(book=book, score=9.4, selection_reason="신간")


def test_reviewer_catches_tampered_metadata_code_check() -> None:
    selected = _sample_selected()
    tampered = BookDraft(
        selected=selected,
        one_line_hook="AI 산업의 수익 구조를 다룬 책입니다.",
        summary_lines=["토큰 원가에서 AI 산업 전체의 돈 흐름을 설명합니다."],
        target_audience="AI 비즈니스 독자",
        trend_significance="빅테크 투자 회수 시점을 짚어봅니다.",
        evidence_quotes=["원문에 없는 완전히 지어낸 문장입니다."],
        source_text_used=selected.book.description,
        book_title="변조된 책 제목",
        book_author="가짜 저자",
        book_source="wrong_source",
        book_url="https://fake.example.com/book",
    )

    ok, issues = run_code_check(tampered)
    assert ok is False
    joined = " ".join(issues)
    assert "제목 불일치" in joined
    assert "저자 불일치" in joined
    assert "출처(source) 불일치" in joined
    assert "링크(URL) 불일치" in joined
    assert "근거 문장이 원문에 존재하지 않습니다" in joined


def test_reviewer_catches_hallucinated_facts_llm_check() -> None:
    selected = _sample_selected()
    hallucinated = BookDraft(
        selected=selected,
        one_line_hook="노벨 경제학상 수상작!",
        summary_lines=["전 세계 500만 부를 돌파한 《가상의 경제학》 후속작입니다."],
        target_audience="경제 독자",
        trend_significance="하버드 필수 도서로 선정되었습니다.",
        evidence_quotes=["이 책은 토큰 한 개의 원가에서 출발해 AI 산업 전체의 돈 흐름을 읽는 안내서다."],
        source_text_used=selected.book.description,
    )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "passed": False,
                                    "quality_score": 0.25,
                                    "hallucinated_claims": [
                                        "노벨 경제학상 수상",
                                        "전 세계 500만 부 돌파",
                                        "《가상의 경제학》 후속작",
                                    ],
                                    "issues": ["원문에 없는 수상 이력과 책 제목이 포함되었습니다."],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    settings = Settings(dry_run=False, gemini_api_key="test-key", llm_provider="gemini")
    reviewer = DraftReviewer(settings, llm_client=LLMClient(settings, client=_mock_client(llm_handler)))
    ok, score, issues = reviewer.run_llm_check(hallucinated)

    assert ok is False
    assert score < 0.8
    assert any("노벨 경제학상" in i for i in issues)


def test_reviewer_retries_up_to_two_times_and_skips_failed_item(tmp_path: Path) -> None:
    selected = _sample_selected()
    # 첫 번째 초안: 최초 실패 -> 1회 재작성 후 통과
    recoverable = BookDraft(
        selected=selected,
        one_line_hook="초안 1",
        summary_lines=["짧은 요약이지만 메타데이터가 변조되었습니다."],
        target_audience="독자",
        trend_significance="의미",
        evidence_quotes=["이 책은 토큰 한 개의 원가에서 출발해 AI 산업 전체의 돈 흐름을 읽는 안내서다."],
        source_text_used=selected.book.description,
        book_title="틀린 제목",
    )
    # 두 번째 초안: 계속 실패 -> 최대 2회 재작성 후 skipped=True
    always_bad = BookDraft(
        selected=selected,
        one_line_hook="초안 2",
        summary_lines=["계속 실패할 초안입니다."],
        target_audience="독자",
        trend_significance="의미",
        evidence_quotes=["이 책은 토큰 한 개의 원가에서 출발해 AI 산업 전체의 돈 흐름을 읽는 안내서다."],
        source_text_used=selected.book.description,
        book_url="https://wrong.example.com",
    )

    rewrite_calls: dict[str, int] = {}

    def fake_rewriter(draft: BookDraft, issues, attempt: int) -> BookDraft:
        key = draft.one_line_hook
        rewrite_calls[key] = rewrite_calls.get(key, 0) + 1
        if draft.one_line_hook == "초안 1":
            return BookDraft(
                selected=draft.selected,
                one_line_hook="수정된 추천사",
                summary_lines=["토큰 원가에서 출발해 AI 산업 여덟 층의 돈 흐름을 설명합니다."],
                target_audience="AI 비즈니스 독자",
                trend_significance="AI 구독료 배분 구조를 이해하는 데 유용합니다.",
                evidence_quotes=["이 책은 토큰 한 개의 원가에서 출발해 AI 산업 전체의 돈 흐름을 읽는 안내서다."],
                source_text_used=draft.source_text_used,
            )
        return draft  # 계속 틀린 URL 유지

    log_path = tmp_path / "verification_log.json"
    settings = Settings(dry_run=True)
    reviewer = DraftReviewer(settings, max_retries=2, use_llm=False)
    results = reviewer.review(
        [recoverable, always_bad],
        rewriter=fake_rewriter,
        log_path=log_path,
        save_log=True,
    )

    assert len(results) == 2
    assert results[0].passed is True
    assert results[0].skipped is False
    assert results[0].retries_used == 1
    assert results[1].passed is False
    assert results[1].skipped is True
    assert results[1].retries_used == 2
    assert rewrite_calls["초안 1"] == 1
    assert rewrite_calls["초안 2"] == 2

    payload = json.loads(log_path.read_text(encoding="utf-8"))
    assert payload["summary"]["passed_count"] == 1
    assert payload["summary"]["skipped_count"] == 1
    assert payload["summary"]["total_retries"] == 3
    assert len(payload["results"][1]["attempt_history"]) == 3


def test_publisher_handles_zero_approved_items() -> None:
    selected = _sample_selected()
    rejected = ReviewResult(
        draft=BookDraft(
            selected=selected,
            one_line_hook="실패 초안",
            summary_lines=["검수 탈락 초안입니다."],
        ),
        passed=False,
        quality_score=0.2,
        issues=["검수 실패"],
        skipped=True,
    )
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(204)

    settings = Settings(
        dry_run=False,
        discord_webhook_url="https://discord.com/api/webhooks/123/abc",
    )
    publisher = NewsletterPublisher(settings, http_client=_mock_client(handler))
    result = publisher.publish([rejected], channel="discord", save_archive=False)

    assert called is False
    assert result.published is False
    assert result.item_count == 0
    assert result.channel == "none"
    assert "0건" in result.message


def test_publisher_sends_discord_and_slack_webhooks() -> None:
    selected = _sample_selected()
    approved = ReviewResult(
        draft=BookDraft(
            selected=selected,
            one_line_hook="AI 구독료 1만 원은 어디로 갈까?",
            summary_lines=[
                "토큰 원가에서 출발해 AI 산업 여덟 층의 돈 흐름을 설명합니다.",
                "구독료가 층마다 어떻게 배분되는지 계산합니다.",
            ],
            target_audience="AI 산업 구조를 알고 싶은 독자",
            trend_significance="빅테크 투자 회수 시점을 읽는 관점을 제공합니다.",
        ),
        passed=True,
        quality_score=0.95,
    )

    sent_payloads: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(204)

    settings = Settings(
        dry_run=False,
        discord_webhook_url="https://discord.com/api/webhooks/123/abc",
        slack_webhook_url="https://hooks.slack.com/services/T/B/X",
    )
    publisher = NewsletterPublisher(settings, http_client=_mock_client(handler))

    res_discord = publisher.publish([approved], channel="discord", save_archive=False)
    res_slack = publisher.publish([approved], channel="slack", save_archive=False)

    assert res_discord.published is True and res_discord.channel == "discord"
    assert res_slack.published is True and res_slack.channel == "slack"
    assert "embeds" in sent_payloads[0][1]
    assert "blocks" in sent_payloads[1][1]


def test_deliberate_error_test_helper() -> None:
    def llm_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "passed": False,
                                    "quality_score": 0.1,
                                    "hallucinated_claims": ["노벨 경제학상 수상"],
                                    "issues": ["원문에 없는 수상 이력이 포함되었습니다."],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    settings = Settings(dry_run=False, gemini_api_key="test-key", llm_provider="gemini")
    report = run_deliberate_error_test(
        settings=settings,
        llm_client=LLMClient(settings, client=_mock_client(llm_handler)),
        use_llm=True,
    )
    assert report["caught_code_error"] is True
    assert report["llm_tested"] is True
    assert report["caught_llm_hallucination"] is True
