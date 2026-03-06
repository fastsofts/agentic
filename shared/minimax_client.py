"""
MiniMax AI Client — unified interface for all MiniMax model calls.
Handles: model selection from config, retries, circuit breaker, streaming.
"""
import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

from shared.config_loader import get_models_config, get_model_for_issue, get_model_for_task

logger = logging.getLogger(__name__)


class CircuitState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreaker:
    threshold: int = 5
    timeout: int = 60
    failures: int = 0
    state: CircuitState = CircuitState.CLOSED
    last_failure_time: float = 0.0

    def record_failure(self):
        self.failures += 1
        self.last_failure_time = time.time()
        if self.failures >= self.threshold:
            self.state = CircuitState.OPEN
            logger.warning("Circuit breaker OPENED for MiniMax API")

    def record_success(self):
        self.failures = 0
        self.state = CircuitState.CLOSED

    def can_attempt(self) -> bool:
        if self.state == CircuitState.CLOSED:
            return True
        if self.state == CircuitState.OPEN:
            if time.time() - self.last_failure_time > self.timeout:
                self.state = CircuitState.HALF_OPEN
                return True
            return False
        return True  # HALF_OPEN


@dataclass
class Message:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass
class AIResponse:
    content: str
    model_used: str
    usage: Dict[str, int] = field(default_factory=dict)
    finish_reason: str = "stop"
    latency_ms: float = 0.0


class MiniMaxClient:
    """
    Async client for MiniMax API.
    Model selection is driven entirely by config/models.json.
    """

    def __init__(self):
        cfg = get_models_config()
        api_cfg = cfg.get("api", {})
        self.base_url = api_cfg.get("base_url", "https://api.minimaxi.chat/v1")
        self.chat_endpoint = self.base_url + api_cfg.get("endpoints", {}).get("chat", "/text/chatcompletion_v2")
        self.api_key = os.getenv("MINIMAX_API_KEY", "")
        self.group_id = os.getenv("MINIMAX_GROUP_ID", "")
        self.retry_attempts = api_cfg.get("retry_attempts", 3)
        self.retry_delay = api_cfg.get("retry_delay_seconds", 2)
        self.circuit_breaker = CircuitBreaker(
            threshold=api_cfg.get("circuit_breaker_threshold", 5),
            timeout=api_cfg.get("circuit_breaker_timeout_seconds", 60)
        )
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=httpx.Timeout(120.0, connect=10.0)
            )
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def chat(
        self,
        messages: List[Message],
        system_prompt: Optional[str] = None,
        task_type: str = "complex_reasoning",
        issue_type: Optional[str] = None,
        message_length: int = 0,
        turn_count: int = 0,
        language: str = "en",
        temperature_override: Optional[float] = None,
        max_tokens_override: Optional[int] = None,
    ) -> AIResponse:
        """
        Send a chat request. Model is auto-selected from config unless overridden.
        """
        if not self.circuit_breaker.can_attempt():
            raise RuntimeError("MiniMax API circuit breaker is OPEN. Retry later.")

        # Select model
        if issue_type:
            model_cfg = get_model_for_issue(issue_type, message_length, turn_count)
        else:
            model_cfg = get_model_for_task(task_type)

        # Language override
        from shared.config_loader import get_languages_config
        lang_cfg_all = get_languages_config()
        lang_model_override = (
            lang_cfg_all.get("supported_languages", {})
            .get(language, {})
            .get("model_override")
        )
        if lang_model_override:
            models = get_models_config()["models"]
            model_cfg = models.get(lang_model_override, model_cfg)

        model_id = model_cfg["id"]
        temperature = temperature_override or model_cfg.get("temperature", 0.3)
        max_tokens = max_tokens_override or model_cfg.get("max_tokens", 4096)

        # Build payload
        payload_messages = []
        if system_prompt:
            payload_messages.append({"role": "system", "content": system_prompt})
        payload_messages.extend([{"role": m.role, "content": m.content} for m in messages])

        payload = {
            "model": model_id,
            "messages": payload_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": model_cfg.get("top_p", 0.9),
        }

        for attempt in range(self.retry_attempts):
            start = time.monotonic()
            try:
                client = await self._get_client()
                response = await client.post(self.chat_endpoint, json=payload)
                latency_ms = (time.monotonic() - start) * 1000

                if response.status_code == 200:
                    data = response.json()
                    self.circuit_breaker.record_success()

                    choice = data.get("choices", [{}])[0]
                    content = choice.get("message", {}).get("content", "")
                    usage = data.get("usage", {})

                    return AIResponse(
                        content=content,
                        model_used=model_id,
                        usage=usage,
                        finish_reason=choice.get("finish_reason", "stop"),
                        latency_ms=latency_ms,
                    )
                elif response.status_code == 429:
                    wait = self.retry_delay * (attempt + 1)
                    logger.warning(f"Rate limited. Waiting {wait}s (attempt {attempt + 1})")
                    await asyncio.sleep(wait)
                else:
                    logger.error(f"MiniMax API error {response.status_code}: {response.text}")
                    self.circuit_breaker.record_failure()
                    if attempt < self.retry_attempts - 1:
                        await asyncio.sleep(self.retry_delay)

            except (httpx.TimeoutException, httpx.ConnectError) as e:
                self.circuit_breaker.record_failure()
                logger.error(f"MiniMax request failed (attempt {attempt + 1}): {e}")
                if attempt < self.retry_attempts - 1:
                    await asyncio.sleep(self.retry_delay * (attempt + 1))

        raise RuntimeError(f"MiniMax API failed after {self.retry_attempts} attempts")

    async def stream_chat(
        self,
        messages: List[Message],
        system_prompt: Optional[str] = None,
        task_type: str = "complex_reasoning",
    ) -> AsyncGenerator[str, None]:
        """Stream tokens from the API."""
        model_cfg = get_model_for_task(task_type)
        model_id = model_cfg["id"]

        payload_messages = []
        if system_prompt:
            payload_messages.append({"role": "system", "content": system_prompt})
        payload_messages.extend([{"role": m.role, "content": m.content} for m in messages])

        payload = {
            "model": model_id,
            "messages": payload_messages,
            "temperature": model_cfg.get("temperature", 0.3),
            "max_tokens": model_cfg.get("max_tokens", 4096),
            "stream": True,
        }

        client = await self._get_client()
        async with client.stream("POST", self.chat_endpoint, json=payload) as response:
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        break
                    try:
                        data = json.loads(data_str)
                        delta = data.get("choices", [{}])[0].get("delta", {}).get("content", "")
                        if delta:
                            yield delta
                    except json.JSONDecodeError:
                        continue


# Singleton client — shared across all FastAPI endpoints
_minimax_client: Optional[MiniMaxClient] = None


def get_minimax_client() -> MiniMaxClient:
    global _minimax_client
    if _minimax_client is None:
        _minimax_client = MiniMaxClient()
    return _minimax_client
