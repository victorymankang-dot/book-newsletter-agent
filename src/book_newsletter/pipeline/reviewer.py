"""4단계: 코드 검수 + LLM 검수 + 최대 2회 재작성/스킵 + verification_log.json 모듈."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from book_newsletter.config import Settings
from book_newsletter.models import BookDraft, BookItem, ReviewResult, SelectedBook
from book_newsletter.pipeline.sources.base import clean_text
from book_newsletter.utils.llm import LLMClient
from book_newsletter.utils.logger import get_logger

_PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "review.md"
_SPACE_RE = re.compile(r"\s+")

DraftRewriter = Callable[[BookDraft, Sequence[str], int], BookDraft]


def _norm_ws(text: str | None) -> str:
    return _SPACE_RE.sub(" ", clean_text(text or "")).strip()


def run_code_check(draft: BookDraft) -> tuple[bool, list[str]]:
    """코드 기반 검수: 제목, 저자/출처, 링크 일치 여부 및 형식·근거 문장을 확인합니다."""
    original = draft.selected.book
    issues: list[str] = []

    if _norm_ws(draft.book_title) != _norm_ws(original.title):
        issues.append(
            f"제목 불일치: 초안='{draft.book_title}' vs 원본='{original.title}'"
        )

    if original.author.strip() and _norm_ws(draft.book_author) != _norm_ws(original.author):
        issues.append(
            f"저자 불일치: 초안='{draft.book_author}' vs 원본='{original.author}'"
        )

    if original.publisher.strip() and _norm_ws(draft.book_publisher) != _norm_ws(original.publisher):
        issues.append(
            f"출판사/매체 불일치: 초안='{draft.book_publisher}' vs 원본='{original.publisher}'"
        )

    if _norm_ws(draft.book_source) != _norm_ws(original.source):
        issues.append(
            f"출처(source) 불일치: 초안='{draft.book_source}' vs 원본='{original.source}'"
        )

    draft_url = (draft.book_url or "").strip()
    orig_url = (original.url or "").strip()
    if draft_url != orig_url:
        issues.append(f"링크(URL) 불일치: 초안='{draft_url}' vs 원본='{orig_url}'")
    elif orig_url and not orig_url.startswith(("http://", "https://")):
        issues.append(f"링크(URL) 형식 오류: '{orig_url}'")

    if not (draft.one_line_hook or draft.headline).strip():
        issues.append("한 줄 추천사(헤드라인)가 비어 있습니다.")
    if len(draft.summary.strip()) < 10:
        issues.append("요약 내용이 너무 짧습니다(10자 미만).")
    if len(draft.summary_lines) > 3:
        issues.append(f"핵심 내용 요약이 3줄을 초과했습니다({len(draft.summary_lines)}줄).")
    if not draft.insights:
        issues.append("독자 인사이트가 최소 1개 이상 필요합니다.")

    source_text = draft.source_text_used or original.description
    if draft.evidence_quotes and source_text.strip():
        norm_source = _norm_ws(source_text).lower()
        for quote in draft.evidence_quotes:
            cleaned_quote = _norm_ws(quote).strip('"\'“”‘’')
            if not cleaned_quote:
                continue
            in_source = cleaned_quote.lower() in norm_source or (
                len(cleaned_quote) >= 24 and cleaned_quote[:24].lower() in norm_source
            )
            if not in_source:
                issues.append(f"근거 문장이 원문에 존재하지 않습니다: '{cleaned_quote[:60]}'")

    return len(issues) == 0, issues


def _render_review_prompt(template: str, draft: BookDraft) -> tuple[str, str]:
    book = draft.selected.book
    source_text = (draft.source_text_used or book.description)[:3500]
    summary_block = "\n".join(f"- {line}" for line in draft.summary_lines) or draft.summary
    quotes_block = "\n".join(f'- "{q}"' for q in draft.evidence_quotes) or "(없음)"

    system_prompt = (
        "당신은 팩트체크와 할루시네이션 검출을 담당하는 엄격한 뉴스레터 편집장입니다. "
        "반드시 순수 JSON 객체로만 응답하세요."
    )
    replacements = {
        "{{title}}": book.title,
        "{{author}}": book.author or "미상",
        "{{publisher}}": book.publisher or "미상",
        "{{source}}": book.source,
        "{{url}}": book.url or "-",
        "{{source_text}}": source_text,
        "{{one_line_hook}}": draft.one_line_hook or draft.headline,
        "{{summary_lines}}": summary_block,
        "{{target_audience}}": draft.target_audience or "-",
        "{{trend_significance}}": draft.trend_significance or "-",
        "{{evidence_quotes}}": quotes_block,
    }
    user_prompt = template
    for key, val in replacements.items():
        user_prompt = user_prompt.replace(key, val)
    return system_prompt, user_prompt


def save_verification_log(
    results: Sequence[ReviewResult],
    output_path: Path,
    min_pass_score: float,
    max_retries: int,
) -> Path:
    """4단계 자동 검수 결과를 verification_log.json으로 저장합니다."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    passed_count = sum(1 for r in results if r.passed)
    skipped_count = sum(1 for r in results if r.skipped)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "criteria": {
            "min_pass_score": min_pass_score,
            "max_retries": max_retries,
        },
        "summary": {
            "total_reviewed": len(results),
            "passed_count": passed_count,
            "skipped_count": skipped_count,
            "total_retries": sum(r.retries_used for r in results),
        },
        "results": [r.to_dict() for r in results],
    }
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return output_path


class DraftReviewer:
    """코드 검수 + LLM 검수 + 최대 2회 재작성 및 실패 건 skip을 수행합니다."""

    def __init__(
        self,
        settings: Settings,
        llm_client: LLMClient | None = None,
        min_pass_score: float = 0.8,
        max_retries: int = 2,
        use_llm: bool = True,
    ) -> None:
        self.settings = settings
        self.llm_client = llm_client or LLMClient(settings)
        self.min_pass_score = min_pass_score
        self.max_retries = max_retries
        self.use_llm = use_llm
        self.logger = get_logger(__name__, settings.log_level)
        self._prompt_template = (
            _PROMPT_PATH.read_text(encoding="utf-8") if _PROMPT_PATH.exists() else "{{source_text}}"
        )

    @property
    def default_log_path(self) -> Path:
        return self.settings.data_dir / "reviewed" / "verification_log.json"

    def run_llm_check(self, draft: BookDraft) -> tuple[bool, float, list[str]]:
        """LLM으로 원문에 없는 책 제목·사실·할루시네이션 포함 여부를 대조합니다."""
        should_call_llm = self.use_llm and not self.settings.dry_run and self.llm_client.is_configured()
        if not should_call_llm:
            return True, 1.0, []

        system_prompt, user_prompt = _render_review_prompt(self._prompt_template, draft)
        try:
            payload = self.llm_client.complete_json(system_prompt, user_prompt, temperature=0.0)
            llm_passed = bool(payload.get("passed", False))
            try:
                quality_score = float(payload.get("quality_score", 0.0))
            except (TypeError, ValueError):
                quality_score = 0.0
            quality_score = max(0.0, min(1.0, quality_score))

            issues: list[str] = []
            hallucinations = payload.get("hallucinated_claims", [])
            if isinstance(hallucinations, list):
                for claim in hallucinations:
                    cleaned = str(claim).strip()
                    if cleaned:
                        issues.append(f"원문 미기재/할루시네이션: {cleaned}")

            raw_issues = payload.get("issues", [])
            if isinstance(raw_issues, list):
                for issue in raw_issues:
                    cleaned = str(issue).strip()
                    if cleaned and cleaned not in issues:
                        issues.append(cleaned)

            if hallucinations:
                llm_passed = False
            if quality_score < self.min_pass_score:
                llm_passed = False
                if not issues:
                    issues.append(
                        f"LLM 품질 점수 미달({quality_score:.2f} < {self.min_pass_score:.2f})"
                    )

            return llm_passed, quality_score, issues
        except Exception as exc:
            self.logger.warning("LLM 검수 호출 실패 (%s): %s", draft.selected.book.title, exc)
            return False, 0.0, [f"LLM 검수 오류: {exc}"]

    def _evaluate_once(
        self,
        draft: BookDraft,
        attempt: int,
    ) -> tuple[bool, bool, list[str], bool, list[str], float, dict[str, Any]]:
        code_ok, code_issues = run_code_check(draft)
        llm_ok, llm_score, llm_issues = self.run_llm_check(draft)

        if not code_ok:
            score = round(min(llm_score, max(0.0, 0.7 - 0.15 * len(code_issues))), 3)
        else:
            score = round(llm_score, 3)

        passed = code_ok and llm_ok and score >= self.min_pass_score
        all_issues = [*code_issues, *llm_issues]
        record = {
            "attempt": attempt,
            "passed": passed,
            "quality_score": score,
            "code_check_passed": code_ok,
            "code_issues": list(code_issues),
            "llm_check_passed": llm_ok,
            "llm_issues": list(llm_issues),
        }
        return passed, code_ok, code_issues, llm_ok, llm_issues, score, record

    def review(
        self,
        drafts: list[BookDraft],
        rewriter: DraftRewriter | None = None,
        log_path: Path | None = None,
        save_log: bool | None = None,
    ) -> list[ReviewResult]:
        """초안들을 코드+LLM 검수하고 탈락 시 최대 2회 재작성 후 실패 건만 skip합니다."""
        self.logger.info(
            "[4단계: 자동 검수] %d건 검수 시작 (max_retries=%d, llm=%s)",
            len(drafts),
            self.max_retries,
            self.use_llm and not self.settings.dry_run and self.llm_client.is_configured(),
        )

        results: list[ReviewResult] = []
        for draft in drafts:
            current_draft = draft
            attempt_history: list[dict[str, Any]] = []
            retries_used = 0

            passed, code_ok, code_issues, llm_ok, llm_issues, score, record = self._evaluate_once(
                current_draft,
                attempt=0,
            )
            attempt_history.append(record)

            while not passed and rewriter is not None and retries_used < self.max_retries:
                retries_used += 1
                combined_issues = [*code_issues, *llm_issues]
                self.logger.info(
                    "[4단계: 재작성 %d/%d] %s — 사유: %s",
                    retries_used,
                    self.max_retries,
                    current_draft.selected.book.title[:40],
                    "; ".join(combined_issues)[:120],
                )
                try:
                    current_draft = rewriter(current_draft, combined_issues, retries_used)
                except Exception as exc:
                    self.logger.warning(
                        "[4단계: 재작성 실패] %s (%d회차): %s",
                        current_draft.selected.book.title[:40],
                        retries_used,
                        exc,
                    )
                    attempt_history.append(
                        {
                            "attempt": retries_used,
                            "passed": False,
                            "quality_score": 0.0,
                            "rewrite_error": str(exc),
                        }
                    )
                    break

                passed, code_ok, code_issues, llm_ok, llm_issues, score, record = (
                    self._evaluate_once(current_draft, attempt=retries_used)
                )
                attempt_history.append(record)

            skipped = not passed
            if skipped:
                self.logger.warning(
                    "[4단계: 검수 탈락/건너뜀] %s (재작성 %d회 후 실패)",
                    current_draft.selected.book.title[:45],
                    retries_used,
                )

            results.append(
                ReviewResult(
                    draft=current_draft,
                    passed=passed,
                    quality_score=score,
                    issues=[*code_issues, *llm_issues],
                    code_check_passed=code_ok,
                    code_issues=code_issues,
                    llm_check_passed=llm_ok,
                    llm_issues=llm_issues,
                    retries_used=retries_used,
                    skipped=skipped,
                    attempt_history=attempt_history,
                )
            )

        should_save = (not self.settings.dry_run or log_path is not None) if save_log is None else save_log
        if should_save:
            target_path = log_path or self.default_log_path
            save_verification_log(
                results,
                target_path,
                min_pass_score=self.min_pass_score,
                max_retries=self.max_retries,
            )
            self.logger.info("[4단계: 자동 검수] 로그 저장 완료: %s", target_path)

        passed_count = sum(1 for r in results if r.passed)
        skipped_count = sum(1 for r in results if r.skipped)
        self.logger.info(
            "[4단계: 자동 검수] 완료 (통과 %d / 건너뜀 %d / 전체 %d)",
            passed_count,
            skipped_count,
            len(results),
        )
        return results


def run_deliberate_error_test(
    settings: Settings,
    llm_client: LLMClient | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """일부러 틀린 메타데이터·가짜 사실을 넣어 4단계 검수가 걸러내는지 확인합니다."""
    original_book = BookItem(
        isbn="9791100009999",
        title="AI는 어디서 돈을 버는가",
        author="이소연 지음",
        publisher="성장출판",
        category="경제",
        published_date="2026-12-18",
        description=(
            "이 책은 토큰 한 개의 원가에서 출발해 AI 산업 전체의 돈 흐름을 읽는 안내서다. "
            "AI 산업을 칩과 메모리, 데이터센터와 전력, 클라우드, 모델, 서비스 등 여덟 층으로 나누고, "
            "구독료 1만 원이 층마다 어떻게 배분되는지 계산한다."
        ),
        price=19000,
        url="https://www.aladin.co.kr/shop/wproduct.aspx?itemID=409654905",
        source="aladin_rss",
    )
    selected = SelectedBook(book=original_book, score=9.4, selection_reason="자가 테스트용 샘플")

    # 케이스 1: 코드 검수 대상 (틀린 제목, 틀린 저자, 잘못된 링크, 가짜 인용문)
    tampered_code_draft = BookDraft(
        selected=selected,
        one_line_hook="AI 산업의 수익 구조를 파헤치는 책입니다.",
        summary_lines=[
            "토큰 원가에서 출발해 AI 산업 여덟 층의 돈 흐름을 분석합니다.",
        ],
        target_audience="AI 산업 구조를 알고 싶은 독자",
        trend_significance="빅테크 투자 회수 시점을 이해하는 데 도움이 됩니다.",
        evidence_quotes=["전 세계 1,000만 명이 열광한 역대 최고 베스트셀러입니다."],
        source_text_used=original_book.description,
        book_title="가짜로 변조된 제목",
        book_author="아무개 작가",
        book_url="https://wrong.example.com/fake-book",
    )

    # 케이스 2: LLM 검수 대상 (메타데이터는 정상이나 원문에 없는 책 제목·수상·통계 창작)
    hallucinated_llm_draft = BookDraft(
        selected=selected,
        one_line_hook="노벨 경제학상을 수상하며 전 세계 500만 부가 팔린 화제의 경제서!",
        summary_lines=[
            "2026년 노벨 경제학상 수상작인 이 책은 전 세계 500만 부 판매를 돌파했습니다.",
            "저자는 후속작 《존재하지 않는 환상의 경제학》과 함께 AI 반도체 무료 배포 정책을 예고했습니다.",
            "토큰 한 개의 원가에서 출발해 AI 산업의 돈 흐름을 설명합니다.",
        ],
        target_audience="AI 경제 트렌드에 관심 있는 독자",
        trend_significance="하버드 대학교 전 학부 필수 도서로 지정되며 교육계에 큰 반향을 일으켰습니다.",
        evidence_quotes=["이 책은 토큰 한 개의 원가에서 출발해 AI 산업 전체의 돈 흐름을 읽는 안내서다."],
        source_text_used=original_book.description,
    )

    reviewer = DraftReviewer(
        settings=settings,
        llm_client=llm_client,
        max_retries=0,
        use_llm=use_llm,
    )
    code_ok, code_issues = run_code_check(tampered_code_draft)
    llm_tested = use_llm and not settings.dry_run and reviewer.llm_client.is_configured()
    llm_ok, llm_score, llm_issues = reviewer.run_llm_check(hallucinated_llm_draft)

    return {
        "caught_code_error": not code_ok,
        "code_issues": code_issues,
        "llm_tested": llm_tested,
        "caught_llm_hallucination": (not llm_ok) if llm_tested else None,
        "llm_quality_score": llm_score if llm_tested else None,
        "llm_issues": llm_issues,
    }
