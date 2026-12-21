"""5단계: 뉴스레터 렌더링 및 멀티 채널(Discord / Slack / Email) 발행 모듈."""

from __future__ import annotations

import html
import smtplib
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Sequence

import httpx

from book_newsletter.config import Settings
from book_newsletter.models import PublishResult, ReviewResult
from book_newsletter.pipeline.sources.base import is_placeholder_secret
from book_newsletter.utils.logger import get_logger

SmtpFactory = Callable[[str, int], Any]


def _clamp(text: str, max_len: int) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


class NewsletterPublisher:
    """검수를 통과한 도서 초안을 Discord/Slack 웹훅 또는 이메일로 발행합니다."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.Client | None = None,
        smtp_factory: SmtpFactory | None = None,
        newsletter_title: str = "이번 주 신간 추천 뉴스레터",
    ) -> None:
        self.settings = settings
        self._http_client = http_client
        self._smtp_factory = smtp_factory
        self.newsletter_title = newsletter_title
        self.logger = get_logger(__name__, settings.log_level)

    def render_markdown(self, approved: Sequence[ReviewResult]) -> str:
        """검수 통과 도서 목록을 마크다운 뉴스레터 본문으로 렌더링합니다."""
        lines = [f"# {self.newsletter_title}", ""]
        for idx, item in enumerate(approved, start=1):
            draft = item.draft
            book = draft.selected.book
            title_line = draft.one_line_hook or draft.headline
            lines.append(f"## {idx}. {title_line}")
            author_pub = " / ".join(part for part in (book.author, book.publisher) if part)
            lines.append(f"- 원제: **{book.title}** ({author_pub or book.source})")
            lines.append(f"- 분류/출처: `{book.category}` | `{book.source}` | {book.published_date}")
            if book.url:
                lines.append(f"- 상세 링크: {book.url}")
            if draft.summary_lines:
                lines.append("- 핵심 요약:")
                for summary_line in draft.summary_lines[:3]:
                    lines.append(f"  - {summary_line}")
            else:
                lines.append(f"- 요약: {draft.summary}")
            for insight in draft.insights:
                lines.append(f"- 인사이트: {insight}")
            if draft.target_audience and not draft.insights:
                lines.append(f"- 추천 독자: {draft.target_audience}")
            lines.append("")
        return "\n".join(lines).strip()

    def render_html(self, approved: Sequence[ReviewResult]) -> str:
        """이메일 발송용 HTML 본문을 렌더링합니다."""
        sections = [f"<h1>{html.escape(self.newsletter_title)}</h1>"]
        for idx, item in enumerate(approved, start=1):
            draft = item.draft
            book = draft.selected.book
            title_line = html.escape(draft.one_line_hook or draft.headline)
            summary_items = "".join(
                f"<li>{html.escape(line)}</li>" for line in (draft.summary_lines[:3] or [draft.summary])
            )
            insight_items = "".join(f"<li>{html.escape(ins)}</li>" for ins in draft.insights)
            link_html = (
                f'<p><a href="{html.escape(book.url)}">원문/상세 보기</a></p>' if book.url else ""
            )
            sections.append(
                f"<section style='margin-bottom:24px;'>"
                f"<h2>{idx}. {title_line}</h2>"
                f"<p><strong>{html.escape(book.title)}</strong> "
                f"({html.escape(book.author)} / {html.escape(book.publisher)}) · "
                f"{html.escape(book.category)} · {html.escape(book.source)}</p>"
                f"<ul>{summary_items}</ul>"
                f"<ul>{insight_items}</ul>"
                f"{link_html}"
                f"</section>"
            )
        return "\n".join(sections)

    def build_discord_payload(self, approved: Sequence[ReviewResult]) -> dict[str, Any]:
        """Discord Webhook JSON 페이로드를 생성합니다."""
        embeds: list[dict[str, Any]] = []
        for idx, item in enumerate(approved[:10], start=1):
            draft = item.draft
            book = draft.selected.book
            summary_text = "\n".join(f"• {line}" for line in draft.summary_lines[:3]) or draft.summary
            fields: list[dict[str, Any]] = [
                {
                    "name": "핵심 요약",
                    "value": _clamp(summary_text, 1000),
                    "inline": False,
                },
            ]
            if draft.target_audience:
                fields.append(
                    {
                        "name": "이런 분께 추천합니다",
                        "value": _clamp(draft.target_audience, 500),
                        "inline": False,
                    }
                )
            if draft.trend_significance:
                fields.append(
                    {
                        "name": "지금 주목할 의미",
                        "value": _clamp(draft.trend_significance, 500),
                        "inline": False,
                    }
                )

            embed: dict[str, Any] = {
                "title": _clamp(f"{idx}. {draft.one_line_hook or draft.headline}", 250),
                "description": _clamp(
                    f"**{book.title}**\n{book.author} / {book.publisher} · `{book.category}` · `{book.source}`",
                    400,
                ),
                "color": 0x3B82F6,
                "fields": fields,
            }
            if book.url.startswith(("http://", "https://")):
                embed["url"] = book.url
            embeds.append(embed)

        return {
            "content": f"📚 **{self.newsletter_title}** ({len(approved)}건 검수 통과)",
            "embeds": embeds,
        }

    def build_slack_payload(self, approved: Sequence[ReviewResult]) -> dict[str, Any]:
        """Slack Incoming Webhook Block Kit 페이로드를 생성합니다."""
        blocks: list[dict[str, Any]] = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": _clamp(f"{self.newsletter_title} ({len(approved)}건)", 150),
                },
            },
            {"type": "divider"},
        ]
        for idx, item in enumerate(approved, start=1):
            draft = item.draft
            book = draft.selected.book
            summary_lines = "\n".join(f"• {line}" for line in draft.summary_lines[:3]) or draft.summary
            insights = "\n".join(f"> {ins}" for ins in draft.insights)
            link_line = f"<{book.url}|원문/상세 보기>" if book.url.startswith(("http://", "https://")) else ""
            section_text = (
                f"*{idx}. {draft.one_line_hook or draft.headline}*\n"
                f"*{book.title}* ({book.author} / {book.publisher} · `{book.category}` · `{book.source}`)\n"
                f"{summary_lines}\n"
                f"{insights}\n"
                f"{link_line}"
            ).strip()
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": _clamp(section_text, 2900)},
                }
            )
            blocks.append({"type": "divider"})

        return {
            "text": f"{self.newsletter_title} ({len(approved)}건 검수 통과)",
            "blocks": blocks,
        }

    def _has_discord(self) -> bool:
        return not is_placeholder_secret(self.settings.discord_webhook_url)

    def _has_slack(self) -> bool:
        return not is_placeholder_secret(self.settings.slack_webhook_url)

    def _has_email(self) -> bool:
        return (
            bool(self.settings.smtp_host)
            and not is_placeholder_secret(self.settings.smtp_user)
            and not is_placeholder_secret(self.settings.smtp_password)
            and bool(self.settings.newsletter_to_emails)
            and not any(is_placeholder_secret(e) for e in self.settings.newsletter_to_emails)
        )

    def _resolve_channel(self, requested: str) -> str | None:
        normalized = (requested or "auto").strip().lower()
        if normalized == "discord":
            return "discord" if self._has_discord() else None
        if normalized == "slack":
            return "slack" if self._has_slack() else None
        if normalized == "email":
            return "email" if self._has_email() else None
        if normalized == "auto":
            if self._has_discord():
                return "discord"
            if self._has_slack():
                return "slack"
            if self._has_email():
                return "email"
            return None
        self.logger.warning("알 수 없는 발행 채널: %s", requested)
        return None

    def _post_webhook(self, url: str, payload: dict[str, Any]) -> None:
        owns_client = self._http_client is None
        client = self._http_client or httpx.Client(timeout=15.0)
        try:
            response = client.post(url, json=payload)
            response.raise_for_status()
        finally:
            if owns_client:
                client.close()

    def _send_email(self, approved: Sequence[ReviewResult], markdown_body: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"[{date.today().isoformat()}] {self.newsletter_title}"
        from_addr = self.settings.newsletter_from_email or self.settings.smtp_user
        msg["From"] = from_addr
        msg["To"] = ", ".join(self.settings.newsletter_to_emails)
        msg.set_content(markdown_body)
        msg.add_alternative(self.render_html(approved), subtype="html")

        factory = self._smtp_factory or smtplib.SMTP
        with factory(self.settings.smtp_host, self.settings.smtp_port) as server:
            server.starttls()
            server.login(self.settings.smtp_user, self.settings.smtp_password)
            server.send_message(msg)

    def _save_archive(self, markdown_body: str) -> Path:
        out_dir = self.settings.data_dir / "published"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"newsletter_{date.today().strftime('%Y%m%d')}.md"
        out_path.write_text(markdown_body, encoding="utf-8")
        return out_path

    def publish(
        self,
        review_results: list[ReviewResult],
        channel: str = "auto",
        save_archive: bool | None = None,
    ) -> PublishResult:
        """검수를 통과한 항목만 선택 채널(Discord/Slack/Email)로 발행합니다."""
        approved = [r for r in review_results if r.passed]
        self.logger.info(
            "[5단계: 발행] 검수 통과 %d건 / 전체 %d건 발행 준비 (channel=%s, dry_run=%s)",
            len(approved),
            len(review_results),
            channel,
            self.settings.dry_run,
        )

        # 검수 통과 0건 예외 처리
        if not approved:
            self.logger.warning("[5단계: 발행] 검수 통과 도서가 0건이어서 발송을 건너뜁니다.")
            return PublishResult(
                channel="none",
                published=False,
                item_count=0,
                dry_run=self.settings.dry_run,
                message="검수를 통과한 도서가 0건이어서 뉴스레터 발행을 건너뛰었습니다.",
            )

        body = self.render_markdown(approved)
        should_archive = (not self.settings.dry_run) if save_archive is None else save_archive
        archive_path = self._save_archive(body) if should_archive else None

        if self.settings.dry_run:
            self.logger.info("[5단계: 발행] DRY_RUN 모드 — 외부 전송 없이 본문 렌더링 완료")
            return PublishResult(
                channel="dry_run",
                published=True,
                item_count=len(approved),
                dry_run=True,
                message=body,
            )

        resolved_channel = self._resolve_channel(channel)
        if resolved_channel is None:
            note = (
                f"발송 채널({channel}) 자격증명(웹훅 URL/SMTP)이 설정되지 않아 외부 발송을 건너뛰었습니다."
            )
            if archive_path is not None:
                note += f" 로컬 아카이브 저장: {archive_path}"
            self.logger.warning("[5단계: 발행] %s", note)
            return PublishResult(
                channel="local_archive" if archive_path else "none",
                published=False,
                item_count=len(approved),
                dry_run=False,
                message=note,
            )

        try:
            if resolved_channel == "discord":
                self._post_webhook(
                    self.settings.discord_webhook_url,
                    self.build_discord_payload(approved),
                )
            elif resolved_channel == "slack":
                self._post_webhook(
                    self.settings.slack_webhook_url,
                    self.build_slack_payload(approved),
                )
            elif resolved_channel == "email":
                self._send_email(approved, body)

            msg = f"{resolved_channel} 채널로 {len(approved)}건 발행 완료"
            if archive_path is not None:
                msg += f" (아카이브: {archive_path})"
            self.logger.info("[5단계: 발행] %s", msg)
            return PublishResult(
                channel=resolved_channel,
                published=True,
                item_count=len(approved),
                dry_run=False,
                message=msg,
            )
        except Exception as exc:
            err_msg = f"{resolved_channel} 발행 실패: {exc}"
            if archive_path is not None:
                err_msg += f" (로컬 아카이브 보존: {archive_path})"
            self.logger.error("[5단계: 발행] %s", err_msg)
            return PublishResult(
                channel=resolved_channel,
                published=False,
                item_count=len(approved),
                dry_run=False,
                message=err_msg,
            )
