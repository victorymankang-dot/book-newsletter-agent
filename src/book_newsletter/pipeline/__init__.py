"""5단계 뉴스레터 파이프라인 패키지 (lazy export로 python -m 실행 경고 방지)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from book_newsletter.pipeline.collector import BookCollector
    from book_newsletter.pipeline.orchestrator import NewsletterPipeline
    from book_newsletter.pipeline.publisher import NewsletterPublisher
    from book_newsletter.pipeline.reviewer import DraftReviewer
    from book_newsletter.pipeline.selector import BookSelector
    from book_newsletter.pipeline.summarizer import BookSummarizer

__all__ = [
    "BookCollector",
    "BookSelector",
    "BookSummarizer",
    "DraftReviewer",
    "NewsletterPublisher",
    "NewsletterPipeline",
]

_EXPORT_MAP: dict[str, tuple[str, str]] = {
    "BookCollector": ("book_newsletter.pipeline.collector", "BookCollector"),
    "BookSelector": ("book_newsletter.pipeline.selector", "BookSelector"),
    "BookSummarizer": ("book_newsletter.pipeline.summarizer", "BookSummarizer"),
    "DraftReviewer": ("book_newsletter.pipeline.reviewer", "DraftReviewer"),
    "NewsletterPublisher": ("book_newsletter.pipeline.publisher", "NewsletterPublisher"),
    "NewsletterPipeline": ("book_newsletter.pipeline.orchestrator", "NewsletterPipeline"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORT_MAP.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = __import__(module_name, fromlist=[attr_name])
    value = getattr(module, attr_name)
    globals()[name] = value
    return value
