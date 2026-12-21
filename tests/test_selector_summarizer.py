"""2단계 선별/채점 및 3단계 Book Riot 스타일 요약/인사이트 단위 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from book_newsletter.config import Settings
from book_newsletter.models import BookItem, SelectedBook
from book_newsletter.pipeline.selector import BookSelector
from book_newsletter.pipeline.summarizer import BookSummarizer
from book_newsletter.utils.llm import LLMClient


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_selector_scores_and_writes_selection_log_json(tmp_path: Path) -> None:
    books = [
        BookItem(
            isbn="9791100000010",
            title="AI 에이전트 실전 전략 가이드",
            author="김개발",
            publisher="테크북스",
            category="IT",
            published_date="2026-12-20",
            description=(
                "생성형 AI 에이전트의 설계 원칙과 자동화 파이프라인 구축 사례를 다룬 신간입니다. "
                "수집부터 검수, 발행까지 실무에 바로 적용할 수 있는 데이터 검증 전략을 상세히 안내합니다. "
                "조직 내 생산성 혁신을 고민하는 실무자에게 유익한 질문과 해답을 제시합니다."
            ),
            source="yes24",
            tags=["IT", "인공지능"],
        ),
        BookItem(
            isbn="",
            title="6 Must-Read Horror Books in Translation From Latin America",
            author="Book Riot",
            publisher="Book Riot",
            category="인문",
            published_date="2026-12-19",
            description=(
                "Latin American horror fiction in translation is experiencing a remarkable surge among global readers. "
                "These six must-read books blend folklore, social critique, and unforgettable psychological tension. "
                "Editors highlight why translated genre fiction is reshaping bestseller lists this year."
            ),
            source="bookriot_rss",
            tags=["Horror", "Lists", "Translation"],
        ),
        BookItem(
            isbn="",
            title="Book Riot’s Deals of the Day for December 20, 2026",
            author="Deals",
            publisher="Book Riot",
            category="인문",
            published_date="2026-12-20",
            description="Today's featured ebook deals under $2.99 including thrillers and romance titles.",
            source="bookriot_rss",
            tags=["Book Deals"],
        ),
        BookItem(
            isbn="",
            title="Unhinged Reading Resolution Ideas for 2027",
            author="Staff",
            publisher="Book Riot",
            category="인문",
            published_date="2026-12-18",
            description="A humorous list of silly and unhinged reading resolutions just for fun.",
            source="bookriot_rss",
            tags=["Humor", "Lifestyle", "Lists"],
        ),
        BookItem(
            isbn="9791100000099",
            title="짧은 소개 신간",
            author="박미상",
            publisher="소형출판",
            category="인문",
            published_date="2026-12-18",
            description="소개 부족",
            source="aladin_rss",
        ),
    ]

    log_path = tmp_path / "selection_log.json"
    selector = BookSelector(Settings(dry_run=True), top_k=2, min_score=6.0)
    selected, decisions = selector.select_with_decisions(books, log_path=log_path, save_log=True)

    assert len(selected) == 2
    assert {item.book.source for item in selected} == {"yes24", "bookriot_rss"}
    assert len(decisions) == 5
    assert log_path.exists()

    payload = json.loads(log_path.read_text(encoding="utf-8"))
    assert payload["scoring_scale"]["total_max"] == 10.0
    assert payload["summary"]["selected_count"] == 2
    assert payload["summary"]["rejected_count"] == 3
    rejected_titles = {row["title"] for row in payload["rejected"]}
    assert "Book Riot’s Deals of the Day for December 20, 2026" in rejected_titles
    assert "Unhinged Reading Resolution Ideas for 2027" in rejected_titles
    assert "짧은 소개 신간" in rejected_titles
    for row in payload["selected"] + payload["rejected"]:
        assert 0.0 <= row["total_score"] <= 10.0
        assert row["reason"]
        assert set(row["score_breakdown"].keys()) == {
            "relevance_trend",
            "interest_hook",
            "detail_specificity",
        }


def test_summarizer_enriches_short_bookriot_from_url() -> None:
    requested_urls: list[str] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /wp-admin/\n")
        return httpx.Response(
            200,
            text="""
            <html><body>
              <article><div class="entry-content">
                <p>Translated Latin American horror has grown into one of the most dynamic corners of international publishing this year.</p>
                <p>Independent presses are championing bold female authors who merge domestic realism with mythic dread and political memory.</p>
                <p>Readers seeking atmospheric stories beyond English-language tropes will find six standout releases highlighted here.</p>
              </div></article>
            </body></html>
            """,
        )

    captured_prompts: list[str] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_prompts.append(body["messages"][1]["content"])
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "one_line_hook": "영어권 호러가 익숙하다면, 이번 주엔 라틴아메리카 번역 호러 6권으로 시선을 돌려보세요.",
                                    "summary_lines": [
                                        "라틴아메리카 번역 호러가 올해 글로벌 출판 시장에서 가장 역동적인 장르로 떠올랐습니다.",
                                        "독립 출판사들이 일상적 사실주의와 신화적 공포, 정치적 기억을 결합한 여성 작가들을 적극 발굴 중입니다.",
                                        "기존 영어권 문법을 벗어난 강렬한 분위기의 작품 6편을 큐레이션합니다.",
                                    ],
                                    "target_audience": "익숙한 장르 소설을 넘어 세계 문학과 번역 트렌드를 탐험하고 싶은 독자",
                                    "trend_significance": "번역 문학의 대중화와 비영어권 장르물의 글로벌 확장을 보여주는 대표적 신호입니다.",
                                    "evidence_quotes": [
                                        "Translated Latin American horror has grown into one of the most dynamic corners of international publishing this year."
                                    ],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    settings = Settings(dry_run=False, gemini_api_key="test-key", llm_provider="gemini")
    summarizer = BookSummarizer(
        settings=settings,
        llm_client=LLMClient(settings, client=_mock_client(llm_handler)),
        http_client=_mock_client(http_handler),
        min_bookriot_chars=350,
    )

    short_book = SelectedBook(
        book=BookItem(
            isbn="",
            title="6 Must-Read Horror Books in Translation From Latin America",
            author="Book Riot",
            publisher="Book Riot",
            category="인문",
            published_date="2026-12-18",
            description="Short teaser about translated horror...",
            url="https://bookriot.com/latin-american-horror/",
            source="bookriot_rss",
        ),
        score=8.5,
        selection_reason="장르 큐레이션",
    )
    long_book = SelectedBook(
        book=BookItem(
            isbn="",
            title="Long Book Riot Post",
            author="Book Riot",
            publisher="Book Riot",
            category="인문",
            published_date="2026-12-18",
            description="Long enough summary. " * 25,
            url="https://bookriot.com/already-long/",
            source="bookriot_rss",
        ),
        score=8.0,
        selection_reason="장르 큐레이션",
    )

    drafts = summarizer.summarize([short_book, long_book])

    assert "https://bookriot.com/latin-american-horror/" in requested_urls
    assert "https://bookriot.com/already-long/" not in requested_urls
    assert drafts[0].enriched_from_url is True
    assert drafts[1].enriched_from_url is False
    assert "Independent presses are championing" in captured_prompts[0]
    assert len(drafts[0].summary_lines) == 3
    assert "Translated Latin American horror" in drafts[0].evidence_quotes[0]


def test_summarizer_llm_produces_four_structured_outputs() -> None:
    src_text = (
        "생성형 AI 에이전트가 검색부터 검수까지 업무 흐름을 자동화하고 있습니다. "
        "실무자가 직접 파이프라인을 설계할 때 필요한 품질 검증 기준을 담았습니다."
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
                                    "one_line_hook": "AI를 ‘대화 상대’가 아닌 ‘일하는 동료’로 쓰고 싶다면 이 책부터 펼쳐보세요.",
                                    "summary_lines": [
                                        "검색부터 검수까지 업무 흐름을 자동화하는 AI 에이전트 설계법을 다룹니다.",
                                        "실무자가 파이프라인 품질 검증 기준을 직접 세우는 방법을 안내합니다.",
                                    ],
                                    "target_audience": "AI 자동화를 팀 워크플로에 안정적으로 도입하려는 기획자·개발자",
                                    "trend_significance": "단순 생성형 AI 활용을 넘어 신뢰 가능한 에이전트 운영 역량이 핵심 경쟁력이 되고 있습니다.",
                                    "evidence_quotes": [
                                        "생성형 AI 에이전트가 검색부터 검수까지 업무 흐름을 자동화하고 있습니다.",
                                        "원문에 없는 가짜 인용 문장은 필터링되어야 합니다.",
                                    ],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    settings = Settings(dry_run=False, gemini_api_key="test-key", llm_provider="gemini")
    summarizer = BookSummarizer(
        settings=settings,
        llm_client=LLMClient(settings, client=_mock_client(llm_handler)),
    )
    selected = SelectedBook(
        book=BookItem(
            isbn="9791100000010",
            title="AI 에이전트 설계",
            author="김개발",
            publisher="테크북스",
            category="IT",
            published_date="2026-12-20",
            description=src_text,
            source="yes24",
        ),
        score=9.2,
        selection_reason="신간",
    )

    draft = summarizer.summarize([selected])[0]
    assert "일하는 동료" in draft.one_line_hook
    assert 1 <= len(draft.summary_lines) <= 3
    assert "기획자·개발자" in draft.target_audience
    assert "핵심 경쟁력" in draft.trend_significance
    assert draft.evidence_quotes == ["생성형 AI 에이전트가 검색부터 검수까지 업무 흐름을 자동화하고 있습니다."]


def test_summarizer_offline_fallback() -> None:
    settings = Settings(dry_run=True, gemini_api_key="")
    summarizer = BookSummarizer(settings=settings, use_llm=False)
    selected = SelectedBook(
        book=BookItem(
            isbn="9791100000011",
            title="오프라인 테스트 신간",
            author="이작가",
            publisher="북스",
            category="경제",
            published_date="2026-12-20",
            description="금리와 환율 변동이 가계 자산에 미치는 영향을 설명합니다. 장기 투자 원칙을 사례로 정리했습니다.",
            source="yes24",
        ),
        score=8.0,
        selection_reason="신간",
    )

    draft = summarizer.summarize([selected])[0]
    assert draft.one_line_hook
    assert 1 <= len(draft.summary_lines) <= 3
    assert draft.target_audience
    assert draft.trend_significance
    assert draft.evidence_quotes
