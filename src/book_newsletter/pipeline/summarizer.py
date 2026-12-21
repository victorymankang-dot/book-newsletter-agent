"""3단계: Book Riot 스타일 도서 요약·인사이트 생성 및 원문 보강 모듈."""

from __future__ import annotations

import argparse
import json
import re
import urllib.robotparser
from pathlib import Path
from typing import Any, Sequence

import httpx
from bs4 import BeautifulSoup

from book_newsletter.config import Settings
from book_newsletter.models import BookDraft, BookItem, SelectedBook, SelectionDecision
from book_newsletter.pipeline.sources.base import clean_text
from book_newsletter.utils.llm import LLMClient
from book_newsletter.utils.logger import get_logger

_PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "summarize.md"
_BOOKRIOT_ROBOTS_URL = "https://bookriot.com/robots.txt"
_DEFAULT_UA = "BookNewsletterAgent/0.1 (+https://github.com/example/book-newsletter-agent)"

_SPACE_RE = re.compile(r"\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。？！])\s+|\n+")


def _norm_ws(text: str) -> str:
    return _SPACE_RE.sub(" ", (text or "")).strip()


def _is_bookriot_item(book: BookItem) -> bool:
    return book.source == "bookriot_rss" or "bookriot.com" in (book.url or "").lower()


def _needs_bookriot_enrichment(book: BookItem, min_chars: int = 350) -> bool:
    if not _is_bookriot_item(book) or not book.url:
        return False
    desc = book.description.strip()
    return len(desc) < min_chars or desc.endswith("...")


def _extract_article_body(html_text: str, max_chars: int = 3500) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    container = (
        soup.select_one("article .entry-content")
        or soup.select_one(".entry-content")
        or soup.select_one("article")
        or soup.select_one("main")
    )
    if not container:
        return ""

    for noise in container.select("script, style, nav, footer, aside, form"):
        noise.decompose()

    paragraphs: list[str] = []
    for p in container.select("p"):
        txt = clean_text(p.get_text(" ", strip=True))
        if len(txt) >= 35:
            paragraphs.append(txt)

    joined = " ".join(paragraphs) if paragraphs else clean_text(container.get_text(" ", strip=True))
    return joined[:max_chars].strip()


def _split_sentences(text: str) -> list[str]:
    candidates = [_norm_ws(part) for part in _SENTENCE_SPLIT_RE.split(text or "")]
    return [s for s in candidates if len(s) >= 20]


def _verify_evidence_quotes(raw_quotes: Any, source_text: str) -> list[str]:
    """LLM이 반환한 근거 문장이 실제 원문에 존재하는지 검증·보정합니다."""
    norm_source = _norm_ws(source_text).lower()
    verified: list[str] = []

    if isinstance(raw_quotes, list):
        for q in raw_quotes:
            cleaned = _norm_ws(str(q)).strip('"\'“”‘’')
            if len(cleaned) < 12:
                continue
            if cleaned.lower() in norm_source:
                verified.append(cleaned)
            elif len(cleaned) >= 24 and cleaned[:24].lower() in norm_source:
                verified.append(cleaned)
            if len(verified) >= 3:
                break

    if not verified:
        verified = _split_sentences(source_text)[:2]
    return verified


def _render_prompt(template: str, book: BookItem, source_text: str) -> tuple[str, str]:
    system_prompt = (
        "당신은 Book Riot 스타일의 친근하고 전문적인 도서 큐레이션 에디터입니다. "
        "반드시 요청된 JSON 스키마의 순수 JSON 객체로만 응답하세요."
    )
    replacements = {
        "{{title}}": book.title,
        "{{author}}": book.author or "미상",
        "{{publisher}}": book.publisher or "미상",
        "{{category}}": book.category,
        "{{source}}": book.source,
        "{{tags}}": ", ".join(book.tags) if book.tags else "-",
        "{{published_date}}": book.published_date or "-",
        "{{url}}": book.url or "-",
        "{{source_text}}": source_text[:3500],
    }
    user_prompt = template
    for key, val in replacements.items():
        user_prompt = user_prompt.replace(key, val)
    return system_prompt, user_prompt


class BookSummarizer:
    """선별된 도서/큐레이션 항목을 Book Riot 스타일 한국어 초안으로 요약·생성합니다."""

    def __init__(
        self,
        settings: Settings,
        llm_client: LLMClient | None = None,
        http_client: httpx.Client | None = None,
        use_llm: bool = True,
        enrich_short_bookriot: bool = True,
        min_bookriot_chars: int = 350,
    ) -> None:
        self.settings = settings
        self.llm_client = llm_client or LLMClient(settings)
        self._http_client = http_client
        self.use_llm = use_llm
        self.enrich_short_bookriot = enrich_short_bookriot
        self.min_bookriot_chars = min_bookriot_chars
        self.logger = get_logger(__name__, settings.log_level)
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._prompt_template = (
            _PROMPT_PATH.read_text(encoding="utf-8") if _PROMPT_PATH.exists() else "{{source_text}}"
        )

    def _is_bookriot_url_allowed(self, client: httpx.Client, url: str) -> bool:
        parser = self._robots_cache.get(_BOOKRIOT_ROBOTS_URL)
        if parser is None:
            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(_BOOKRIOT_ROBOTS_URL)
            try:
                resp = client.get(_BOOKRIOT_ROBOTS_URL)
                resp.raise_for_status()
                parser.parse(resp.text.splitlines())
            except Exception as exc:
                self.logger.warning("Book Riot robots.txt 조회 실패: %s", exc)
                return False
            self._robots_cache[_BOOKRIOT_ROBOTS_URL] = parser
        return parser.can_fetch(_DEFAULT_UA, url) and parser.can_fetch("*", url)

    def enrich_source_text(self, book: BookItem) -> tuple[str, bool]:
        """Book Riot 요약이 짧거나 절단된 경우 원문 URL에서 본문을 추가 수집합니다(근거 전용)."""
        base_text = book.description.strip()
        if not self.enrich_short_bookriot or not _needs_bookriot_enrichment(book, self.min_bookriot_chars):
            return base_text, False

        owns_client = self._http_client is None
        client = self._http_client or httpx.Client(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": _DEFAULT_UA},
        )
        try:
            if not self._is_bookriot_url_allowed(client, book.url):
                self.logger.warning("robots.txt 차단으로 Book Riot 원문 보강 건너뜀: %s", book.url)
                return base_text, False

            response = client.get(book.url)
            response.raise_for_status()
            article_text = _extract_article_body(response.text)
            if len(article_text) > len(base_text) + 80:
                self.logger.info(
                    "[3단계: 원문 보강] Book Riot 본문 추가 수집 완료 (%d자 -> %d자): %s",
                    len(base_text),
                    len(article_text),
                    book.title[:45],
                )
                return article_text, True
            return base_text, False
        except Exception as exc:
            self.logger.warning("Book Riot 원문 보강 실패 (%s): %s", book.url, exc)
            return base_text, False
        finally:
            if owns_client:
                client.close()

    def _fallback_summarize(
        self,
        selected: SelectedBook,
        source_text: str,
        enriched_from_url: bool,
    ) -> BookDraft:
        book = selected.book
        sentences = _split_sentences(source_text)
        summary_lines = sentences[:3] if sentences else [f"{book.author or '저자 미상'}의 신간 '{book.title}'을 소개합니다."]
        evidence_quotes = sentences[:2] if sentences else ([source_text[:180]] if source_text else [])
        one_line_hook = f"[{book.category}] 지금 펼쳐볼 만한 한 권, {book.title}"
        target_audience = f"{book.category} 분야의 최신 신간과 핵심 맥락을 빠르게 훑고 싶은 독자"
        trend_significance = (
            f"최근 {book.source}에서 주목받은 신간/큐레이션으로, "
            f"{book.category} 영역의 관심 흐름을 읽어볼 수 있습니다."
        )
        return BookDraft(
            selected=selected,
            one_line_hook=one_line_hook,
            summary_lines=summary_lines,
            target_audience=target_audience,
            trend_significance=trend_significance,
            evidence_quotes=evidence_quotes,
            enriched_from_url=enriched_from_url,
            source_text_used=source_text,
        )

    def _summarize_one(self, selected: SelectedBook) -> BookDraft:
        book = selected.book
        source_text, enriched_from_url = self.enrich_source_text(book)

        should_call_llm = self.use_llm and not self.settings.dry_run and self.llm_client.is_configured()
        if not should_call_llm:
            return self._fallback_summarize(selected, source_text, enriched_from_url)

        system_prompt, user_prompt = _render_prompt(self._prompt_template, book, source_text)
        try:
            result = self.llm_client.complete_json(system_prompt, user_prompt)
            one_line_hook = _norm_ws(str(result.get("one_line_hook", "")))
            raw_lines = result.get("summary_lines", [])
            if isinstance(raw_lines, list):
                summary_lines = [_norm_ws(str(line)) for line in raw_lines if _norm_ws(str(line))][:3]
            else:
                summary_lines = [_norm_ws(str(raw_lines))] if _norm_ws(str(raw_lines)) else []

            target_audience = _norm_ws(str(result.get("target_audience", "")))
            trend_significance = _norm_ws(str(result.get("trend_significance", "")))
            evidence_quotes = _verify_evidence_quotes(result.get("evidence_quotes"), source_text)

            if not one_line_hook or not summary_lines:
                self.logger.warning("LLM 응답 필드 부족으로 폴백 사용: %s", book.title)
                return self._fallback_summarize(selected, source_text, enriched_from_url)

            return BookDraft(
                selected=selected,
                one_line_hook=one_line_hook,
                summary_lines=summary_lines,
                target_audience=target_audience,
                trend_significance=trend_significance,
                evidence_quotes=evidence_quotes,
                enriched_from_url=enriched_from_url,
                source_text_used=source_text,
            )
        except Exception as exc:
            self.logger.warning("LLM 요약 생성 실패로 폴백 사용 (%s): %s", book.title, exc)
            return self._fallback_summarize(selected, source_text, enriched_from_url)

    def rewrite_draft(
        self,
        draft: BookDraft,
        review_issues: Sequence[str],
        attempt: int = 1,
    ) -> BookDraft:
        """4단계 검수 지적 사유를 반영해 초안을 재작성합니다."""
        selected = draft.selected
        book = selected.book
        source_text = draft.source_text_used or book.description.strip()
        should_call_llm = self.use_llm and not self.settings.dry_run and self.llm_client.is_configured()

        if not should_call_llm:
            return self._fallback_summarize(selected, source_text, draft.enriched_from_url)

        base_system, base_user = _render_prompt(self._prompt_template, book, source_text)
        issues_block = "\n".join(f"- {issue}" for issue in review_issues) or "- 근거 기반 정확성 강화"
        prev_json = json.dumps(
            {
                "one_line_hook": draft.one_line_hook,
                "summary_lines": draft.summary_lines,
                "target_audience": draft.target_audience,
                "trend_significance": draft.trend_significance,
                "evidence_quotes": draft.evidence_quotes,
            },
            ensure_ascii=False,
            indent=2,
        )
        rewrite_user = (
            f"{base_user}\n\n"
            f"## 재작성 요청 (시도 {attempt}회차)\n"
            f"이전 초안이 자동 검수에서 아래 사유로 탈락했습니다.\n"
            f"{issues_block}\n\n"
            f"원문에 없는 책 제목·저자·수상 이력·수치·주장을 모두 제거하고 "
            f"오직 원문 텍스트에 근거해 다시 작성하세요.\n\n"
            f"### 이전 초안\n{prev_json}"
        )

        try:
            result = self.llm_client.complete_json(base_system, rewrite_user, temperature=0.15)
            one_line_hook = _norm_ws(str(result.get("one_line_hook", "")))
            raw_lines = result.get("summary_lines", [])
            if isinstance(raw_lines, list):
                summary_lines = [_norm_ws(str(line)) for line in raw_lines if _norm_ws(str(line))][:3]
            else:
                summary_lines = [_norm_ws(str(raw_lines))] if _norm_ws(str(raw_lines)) else []
            target_audience = _norm_ws(str(result.get("target_audience", "")))
            trend_significance = _norm_ws(str(result.get("trend_significance", "")))
            evidence_quotes = _verify_evidence_quotes(result.get("evidence_quotes"), source_text)

            if not one_line_hook or not summary_lines:
                return self._fallback_summarize(selected, source_text, draft.enriched_from_url)

            return BookDraft(
                selected=selected,
                one_line_hook=one_line_hook,
                summary_lines=summary_lines,
                target_audience=target_audience,
                trend_significance=trend_significance,
                evidence_quotes=evidence_quotes,
                enriched_from_url=draft.enriched_from_url,
                source_text_used=source_text,
                book_title=book.title,
                book_author=book.author,
                book_publisher=book.publisher,
                book_source=book.source,
                book_url=book.url,
            )
        except Exception as exc:
            self.logger.warning("LLM 재작성 실패로 폴백 사용 (%s): %s", book.title, exc)
            return self._fallback_summarize(selected, source_text, draft.enriched_from_url)

    def summarize(self, selected_books: list[SelectedBook]) -> list[BookDraft]:
        """각 선별 도서에 대한 Book Riot 스타일 뉴스레터 초안을 생성합니다."""
        self.logger.info(
            "[3단계: 요약/인사이트] %d건 초안 생성 시작 (llm=%s, model=%s)",
            len(selected_books),
            self.use_llm and not self.settings.dry_run and self.llm_client.is_configured(),
            self.settings.llm_model,
        )
        drafts = [self._summarize_one(item) for item in selected_books]
        self.logger.info("[3단계: 요약/인사이트] %d건 초안 생성 완료", len(drafts))
        return drafts


def format_drafts_report(
    drafts: Sequence[BookDraft],
    decisions: Sequence[SelectionDecision] | None = None,
    log_path: Path | None = None,
) -> str:
    """2단계 선정/탈락 요약과 3단계 4가지 산출물을 콘솔 출력 형식으로 포맷합니다."""
    lines: list[str] = []
    lines.append("=" * 92)
    lines.append("[2~3단계: 선별·채점 및 Book Riot 스타일 요약/인사이트 리포트]")

    if decisions is not None:
        selected_cnt = sum(1 for d in decisions if d.selected)
        rejected_cnt = len(decisions) - selected_cnt
        lines.append(
            f"- 2단계 선별 결과: 전체 {len(decisions)}건 중 선정 {selected_cnt}건 / 탈락 {rejected_cnt}건"
        )
        if log_path is not None:
            lines.append(f"- selection_log.json 저장 경로: {log_path}")

    lines.append("=" * 92)
    for idx, draft in enumerate(drafts, start=1):
        book = draft.selected.book
        enrich_badge = "원문 URL 보강됨" if draft.enriched_from_url else "RSS/수집 원문 사용"
        lines.append(
            f"\n[{idx}] ({book.source} | {book.category} | {draft.selected.score:.2f}/10점 | {enrich_badge})"
        )
        lines.append(f"원제: {book.title} ({book.author or '저자 미상'} / {book.publisher or '출판사 미상'})")
        lines.append(f"1) 한 줄 추천사: {draft.one_line_hook}")
        lines.append("2) 핵심 내용 요약:")
        for line in draft.summary_lines:
            lines.append(f"   - {line}")
        lines.append("3) 독자 인사이트:")
        lines.append(f"   - 이런 분께 추천합니다: {draft.target_audience}")
        lines.append(f"   - 지금 이 책/트렌드가 갖는 의미: {draft.trend_significance}")
        lines.append("4) 검수용 원문 근거 문장:")
        for quote in draft.evidence_quotes:
            lines.append(f'   - "{quote}"')
        lines.append(f"   URL: {book.url}")

    lines.append("\n" + "=" * 92)
    return "\n".join(lines)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="1~3단계 (수집->선별->요약/인사이트) 실행기")
    parser.add_argument("--lookback-days", type=int, default=7)
    parser.add_argument("--sources", type=str, default="yes24,bookriot_rss,aladin_rss")
    parser.add_argument("--top-k", type=int, default=4)
    parser.add_argument("--min-score", type=float, default=6.0)
    parser.add_argument("--max-yes24-per-cat", type=int, default=6)
    parser.add_argument("--no-llm", action="store_true", help="LLM 호출 없이 오프라인 폴백 실행")
    parser.add_argument(
        "--save-drafts",
        action="store_true",
        help="3단계 생성 초안을 data/drafts/drafts_latest.json으로 저장",
    )
    return parser.parse_args()


def main() -> None:
    from dataclasses import replace

    from book_newsletter.pipeline.collector import BookCollector
    from book_newsletter.pipeline.selector import BookSelector

    args = _parse_args()
    settings = Settings.from_env()
    if not args.no_llm:
        settings = replace(settings, dry_run=False)

    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    collector = BookCollector(settings=settings, max_yes24_per_category=args.max_yes24_per_cat)
    report = collector.collect_with_report(
        lookback_days=args.lookback_days,
        enabled_sources=sources,
    )

    selector = BookSelector(settings=settings, top_k=args.top_k, min_score=args.min_score)
    log_path = selector.default_log_path
    selected_books, decisions = selector.select_with_decisions(
        report.books,
        log_path=log_path,
        save_log=True,
    )

    summarizer = BookSummarizer(settings=settings, use_llm=not args.no_llm)
    drafts = summarizer.summarize(selected_books)

    print(format_drafts_report(drafts, decisions=decisions, log_path=log_path))

    if args.save_drafts:
        out_path = settings.data_dir / "drafts" / "drafts_latest.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps([d.to_dict() for d in drafts], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"초안 저장 완료: {out_path}")


if __name__ == "__main__":
    main()
