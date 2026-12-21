"""OpenAI 호환 LLM API 클라이언트 (Gemini / OpenAI 지원)."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from book_newsletter.config import Settings
from book_newsletter.pipeline.sources.base import is_placeholder_secret
from book_newsletter.utils.logger import get_logger

_GEMINI_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
_OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


class LLMClient:
    """설정된 제공자(`gemini`, `openai`)의 채팅 완성 JSON 호출을 담당합니다."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        self.settings = settings
        self._client = client
        self.logger = get_logger(__name__, settings.log_level)

    @property
    def provider(self) -> str:
        return (self.settings.llm_provider or "gemini").strip().lower()

    def _resolve_endpoint_and_key(self) -> tuple[str, str]:
        if self.provider == "openai":
            return _OPENAI_CHAT_URL, self.settings.openai_api_key
        return _GEMINI_OPENAI_URL, self.settings.gemini_api_key

    def is_configured(self) -> bool:
        """유효한 API 키가 설정되어 있는지 확인합니다."""
        _, api_key = self._resolve_endpoint_and_key()
        return self.provider in {"gemini", "openai"} and not is_placeholder_secret(api_key)

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.3,
        max_tokens: int = 1400,
    ) -> dict[str, Any]:
        """시스템/사용자 프롬프트를 전송하고 JSON 객체 응답을 파싱해 반환합니다."""
        endpoint, api_key = self._resolve_endpoint_and_key()
        if not self.is_configured():
            raise RuntimeError(f"LLM API 키가 설정되지 않았습니다 (provider={self.provider}).")

        payload: dict[str, Any] = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        owns_client = self._client is None
        client = self._client or httpx.Client(timeout=45.0)
        try:
            response = client.post(endpoint, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            return _parse_json_content(content)
        finally:
            if owns_client:
                client.close()


def _parse_json_content(raw_content: str) -> dict[str, Any]:
    cleaned = _CODE_FENCE_RE.sub("", (raw_content or "").strip())
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM 응답이 JSON 객체가 아닙니다.")
    return parsed
