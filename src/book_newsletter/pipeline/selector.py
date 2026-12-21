"""2단계: 10점 만점 채점 기반 추천 도서 선별 및 selection_log.json 기록 모듈."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from book_newsletter.config import Settings
from book_newsletter.models import BookItem, SelectedBook, SelectionDecision
from book_newsletter.pipeline.sources.base import normalize_isbn, normalize_title_key
from book_newsletter.utils.logger import get_logger

_DEAL_KEYWORDS = (
    "deals of the day",
    "book deals",
    "featured book deals",
    "할인",
    "특가",
    "무료 배포",
    "수험서",
    "문제집",
    "기출문제",
    "모의고사",
    "자격증 수험",
)

_CHATTER_KEYWORDS = (
    "unhinged",
    "drumroll",
    "book riot newsletter",
    "resolution ideas",
    "humor",
    "lifestyle",
    "cartoon",
    "잡담",
)

_CURATION_TREND_KEYWORDS = (
    "must-read",
    "most read",
    "best books",
    "best ",
    "translation",
    "censorship",
    "banned books",
    "libraries",
    "literary activism",
    "breaking in books",
    "lists",
    "review",
    "신간",
    "트렌드",
    "출판",
    "큐레이션",
    "추천",
)

_INTEREST_HOOK_KEYWORDS = (
    "ai",
    "인공지능",
    "피지컬",
    "경제",
    "거시",
    "투자",
    "금융",
    "트레이더",
    "상속",
    "세무",
    "철학",
    "윤리",
    "쇼펜하우어",
    "심리",
    "전략",
    "혁신",
    "데이터",
    "경영",
    "리더십",
    "시장",
    "질문",
    "사례",
    "가이드",
    "분석",
    "전망",
    "censorship",
    "translation",
    "goodreads",
    "horror",
    "latin america",
    "mystery",
    "nonfiction",
    "economics",
    "philosophy",
    "history",
)

_SENTENCE_SPLIT_RE = re.compile(r"[.!?。？！]\s+|\n+")
_NUMBER_HOOK_RE = re.compile(r"\b\d{1,3}\s*(?:가지|개|권|문|대|must|best|books|ways|tips|reasons)\b", re.IGNORECASE)


def _score_relevance_and_trend(book: BookItem) -> tuple[float, bool, str]:
    """기준 1 (0~4점): 신간 추천, 장르 큐레이션, 주목할 출판 트렌드 여부."""
    title_lower = book.title.lower()
    tags_lower = " ".join(book.tags).lower()
    combined_meta = f"{title_lower} {tags_lower}"

    for kw in _DEAL_KEYWORDS:
        if kw in combined_meta:
            return 0.0, True, f"제외(단순 할인/프로모션 또는 수험서 키워드: '{kw}')"

    for kw in _CHATTER_KEYWORDS:
        if kw in combined_meta:
            return 0.8, True, f"제외(잡담성/유머/뉴스레터 메타 글 키워드: '{kw}')"

    matched_trend = [kw for kw in _CURATION_TREND_KEYWORDS if kw in f"{combined_meta} {book.description[:250].lower()}"]
    is_bookstore_new = book.source in {"yes24", "aladin_rss", "aladin", "naver", "google_books"}

    if is_bookstore_new:
        if matched_trend:
            return 4.0, False, "신간 도서 및 큐레이션/트렌드 키워드 충족"
        return 3.4, False, f"국내외 서점({book.source}) 최근 신간"

    # Book Riot 등 해외 매거진/RSS 피드
    if matched_trend:
        score = min(4.0, 3.0 + 0.35 * len(matched_trend))
        return round(score, 2), False, f"장르 큐레이션/출판 트렌드 콘텐츠({', '.join(matched_trend[:3])})"
    return 1.8, False, "신간/트렌드 큐레이션 신호 약함"


def _score_interest_hook(book: BookItem) -> tuple[float, str]:
    """기준 2 (0~3점): 독자 흥미를 끄는 구체적 키워드나 추천 포인트 유무."""
    text = f"{book.title} {' '.join(book.tags)} {book.description[:350]}".lower()
    hits = 0
    matched_samples: list[str] = []
    for kw in _INTEREST_HOOK_KEYWORDS:
        if len(kw) <= 3:
            found = bool(re.search(rf"\b{re.escape(kw)}\b", text)) if kw.isascii() else (kw in text)
        else:
            found = kw in text
        if found:
            hits += 1
            if len(matched_samples) < 3:
                matched_samples.append(kw)

    score = min(2.4, 0.4 + hits * 0.5)
    has_question = "?" in book.title or "왜 " in book.title or "why " in book.title.lower()
    has_number = bool(_NUMBER_HOOK_RE.search(book.title) or _NUMBER_HOOK_RE.search(book.description[:120]))
    if has_question:
        score += 0.3
    if has_number:
        score += 0.3
    score = round(min(3.0, score), 2)

    if matched_samples:
        return score, f"흥미 키워드({', '.join(matched_samples)})"
    return score, "구체적 추천 키워드 보통"


def _score_detail_specificity(book: BookItem) -> tuple[float, str]:
    """기준 3 (0~3점): 소개/요약 본문이 충분히 구체적인지."""
    desc = book.description.strip()
    length = len(desc)
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(desc) if len(s.strip()) >= 12]
    sentence_count = len(sentences)

    if length == 0:
        return 0.0, "소개 본문 없음"
    if length >= 400 and sentence_count >= 2:
        return 3.0, f"구체적 소개({length}자, {sentence_count}문장)"
    if length >= 200:
        return 2.4, f"충분한 소개({length}자)"
    if length >= 80:
        return 1.8, f"기본 소개({length}자)"
    if length >= 30:
        return 1.2, f"짧은 소개({length}자)"
    return 0.5, f"소개 매우 짧음({length}자)"


def save_selection_log(
    decisions: Sequence[SelectionDecision],
    output_path: Path,
    min_score: float,
    top_k: int,
) -> Path:
    """선정·탈락 항목 전체의 점수 및 이유를 selection_log.json으로 저장합니다."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    selected_entries = [d.to_dict() for d in decisions if d.selected]
    rejected_entries = [d.to_dict() for d in decisions if not d.selected]

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scoring_scale": {
            "total_max": 10.0,
            "relevance_trend_max": 4.0,
            "interest_hook_max": 3.0,
            "detail_specificity_max": 3.0,
        },
        "criteria": {
            "min_score": min_score,
            "top_k": top_k,
        },
        "summary": {
            "total_evaluated": len(decisions),
            "selected_count": len(selected_entries),
            "rejected_count": len(rejected_entries),
        },
        "selected": selected_entries,
        "rejected": rejected_entries,
    }
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return output_path


class BookSelector:
    """수집된 신간/큐레이션 항목을 10점 만점으로 채점하고 선정·탈락 로그를 저장합니다."""

    def __init__(
        self,
        settings: Settings,
        top_k: int = 5,
        min_score: float = 6.0,
        exclude_keywords: tuple[str, ...] = ("수험서", "문제집"),
        ensure_source_diversity: bool = True,
    ) -> None:
        self.settings = settings
        self.top_k = top_k
        self.min_score = min_score
        self.exclude_keywords = exclude_keywords
        self.ensure_source_diversity = ensure_source_diversity
        self.logger = get_logger(__name__, settings.log_level)

    @property
    def default_log_path(self) -> Path:
        return self.settings.data_dir / "selected" / "selection_log.json"

    def _evaluate_book(self, book: BookItem) -> tuple[float, dict[str, float], bool, str]:
        if any(keyword in book.title for keyword in self.exclude_keywords):
            breakdown = {
                "relevance_trend": 0.0,
                "interest_hook": 0.0,
                "detail_specificity": 0.0,
            }
            return 0.0, breakdown, True, "제외 키워드 포함(수험서/문제집 등)"

        rel_score, disqualified, rel_note = _score_relevance_and_trend(book)
        hook_score, hook_note = _score_interest_hook(book)
        detail_score, detail_note = _score_detail_specificity(book)

        breakdown = {
            "relevance_trend": rel_score,
            "interest_hook": hook_score,
            "detail_specificity": detail_score,
        }
        total = round(min(10.0, rel_score + hook_score + detail_score), 2)
        reason = f"{rel_note} / {hook_note} / {detail_note}"
        return total, breakdown, disqualified, reason

    def select_with_decisions(
        self,
        books: Sequence[BookItem],
        log_path: Path | None = None,
        save_log: bool = True,
    ) -> tuple[list[SelectedBook], list[SelectionDecision]]:
        """모든 항목을 개별 채점·선별하고 전체 의사결정 내역을 반환·저장합니다."""
        self.logger.info(
            "[2단계: 선별] 후보 %d건 10점 만점 개별 채점 시작 (top_k=%d, min_score=%.1f)",
            len(books),
            self.top_k,
            self.min_score,
        )

        seen_isbns: set[str] = set()
        seen_titles: set[str] = set()
        candidates: list[dict] = []
        rejected_early: list[SelectionDecision] = []

        for book in books:
            isbn_key = normalize_isbn(book.isbn)
            title_key = normalize_title_key(book.title)
            if (isbn_key and isbn_key in seen_isbns) or (title_key and title_key in seen_titles):
                rejected_early.append(
                    SelectionDecision(
                        book=book,
                        selected=False,
                        total_score=0.0,
                        score_breakdown={
                            "relevance_trend": 0.0,
                            "interest_hook": 0.0,
                            "detail_specificity": 0.0,
                        },
                        reason="탈락: 동일 ISBN 또는 제목 중복",
                    )
                )
                continue

            if isbn_key:
                seen_isbns.add(isbn_key)
            if title_key:
                seen_titles.add(title_key)

            total, breakdown, disqualified, reason = self._evaluate_book(book)
            candidates.append(
                {
                    "book": book,
                    "total": total,
                    "breakdown": breakdown,
                    "disqualified": disqualified,
                    "reason": reason,
                }
            )

        candidates.sort(key=lambda item: (item["total"], not item["disqualified"]), reverse=True)

        eligible = [c for c in candidates if not c["disqualified"] and c["total"] >= self.min_score]
        chosen_ids: set[int] = set()

        if self.ensure_source_diversity and self.top_k > 1 and eligible:
            # 합격 항목 중 소스별 최고점 1건씩 우선 배정해 국내+해외(Book Riot) 균형 확보
            seen_sources: set[str] = set()
            for entry in eligible:
                if len(chosen_ids) >= self.top_k:
                    break
                src = entry["book"].source
                if src not in seen_sources:
                    seen_sources.add(src)
                    chosen_ids.add(id(entry))

        for entry in eligible:
            if len(chosen_ids) >= self.top_k:
                break
            chosen_ids.add(id(entry))

        selected_books: list[SelectedBook] = []
        decisions: list[SelectionDecision] = []

        for entry in candidates:
            book = entry["book"]
            total = entry["total"]
            breakdown = entry["breakdown"]
            base_reason = entry["reason"]

            if id(entry) in chosen_ids:
                decision_reason = f"선정({total:.2f}/10점): {base_reason}"
                decisions.append(
                    SelectionDecision(
                        book=book,
                        selected=True,
                        total_score=total,
                        score_breakdown=breakdown,
                        reason=decision_reason,
                    )
                )
                selected_books.append(
                    SelectedBook(
                        book=book,
                        score=total,
                        selection_reason=decision_reason,
                        score_breakdown=breakdown,
                    )
                )
            elif entry["disqualified"]:
                decisions.append(
                    SelectionDecision(
                        book=book,
                        selected=False,
                        total_score=total,
                        score_breakdown=breakdown,
                        reason=f"탈락({total:.2f}/10점): {base_reason}",
                    )
                )
            elif total < self.min_score:
                decisions.append(
                    SelectionDecision(
                        book=book,
                        selected=False,
                        total_score=total,
                        score_breakdown=breakdown,
                        reason=f"탈락({total:.2f}/10점): 합격 기준({self.min_score:.1f}점) 미달 — {base_reason}",
                    )
                )
            else:
                decisions.append(
                    SelectionDecision(
                        book=book,
                        selected=False,
                        total_score=total,
                        score_breakdown=breakdown,
                        reason=(
                            f"탈락({total:.2f}/10점): 합격 기준({self.min_score:.1f}점) 충족했으나 "
                            f"상위 {self.top_k}건 정원 초과 — {base_reason}"
                        ),
                    )
                )

        decisions.extend(rejected_early)
        decisions.sort(key=lambda d: (not d.selected, -d.total_score))
        selected_books.sort(key=lambda s: s.score, reverse=True)

        if save_log:
            target_path = log_path or self.default_log_path
            save_selection_log(decisions, target_path, min_score=self.min_score, top_k=self.top_k)
            self.logger.info("[2단계: 선별] 의사결정 로그 저장 완료: %s", target_path)

        self.logger.info(
            "[2단계: 선별] 선정 %d건 / 탈락 %d건 (전체 %d건)",
            len(selected_books),
            len(decisions) - len(selected_books),
            len(decisions),
        )
        return selected_books, decisions

    def select(self, books: list[BookItem]) -> list[SelectedBook]:
        """오케스트레이터 호환용 선별 메서드."""
        selected, _ = self.select_with_decisions(books, save_log=not self.settings.dry_run)
        return selected
