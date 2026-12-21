"""CLI 실행 엔트리포인트."""

from __future__ import annotations

from book_newsletter.config import Settings
from book_newsletter.pipeline.orchestrator import NewsletterPipeline


def main() -> None:
    """환경변수를 로드하고 5단계 뉴스레터 파이프라인을 실행합니다."""
    settings = Settings.from_env()
    pipeline = NewsletterPipeline(settings=settings)
    result = pipeline.run()
    if result.dry_run and result.message:
        print("\n" + result.message)


if __name__ == "__main__":
    main()
