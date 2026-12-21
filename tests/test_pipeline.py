"""5단계 뉴스레터 파이프라인 스모크 테스트."""

from book_newsletter.config import Settings
from book_newsletter.pipeline.orchestrator import NewsletterPipeline


def test_pipeline_dry_run() -> None:
    settings = Settings(dry_run=True, log_level="WARNING")
    pipeline = NewsletterPipeline(settings=settings)

    result = pipeline.run()

    assert result.published is True
    assert result.dry_run is True
    assert result.item_count == 1
    assert "이번 주 신간 추천 뉴스레터" in result.message
