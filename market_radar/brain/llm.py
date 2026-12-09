"""Lightweight async OpenAI-compatible LLM client for AI Decision Brain."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
from typing import Any

import httpx

LLM_PRESETS: list[dict[str, str]] = [
    {
        "key": "deepseek",
        "name": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    {
        "key": "qwen",
        "name": "通义千问 (DashScope)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    {
        "key": "gemini",
        "name": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
    },
    {
        "key": "openai",
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    {
        "key": "siliconflow",
        "name": "硅基流动 (SiliconFlow)",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "deepseek-ai/DeepSeek-V3",
    },
    {
        "key": "ollama",
        "name": "本地 Ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:14b",
    },
]


@dataclass
class LLMConfig:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    temperature: float = 0.2
    timeout_seconds: float = 60.0
    max_tokens: int = 2000

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url.strip() and self.model.strip())

    def chat_endpoint(self) -> str:
        url = self.base_url.strip().rstrip("/")
        if not url:
            raise ValueError("尚未配置大模型 Base URL")
        if url.endswith("/chat/completions"):
            return url
        if url.endswith("/v1") or url.endswith("/openai"):
            return f"{url}/chat/completions"
        return f"{url}/v1/chat/completions"


@dataclass
class LLMResult:
    data: dict[str, Any]
    raw_text: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0


def mask_api_key(key: str) -> str:
    raw = str(key or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return "*" * len(raw)
    return f"{raw[:4]}...{raw[-4:]}"


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first valid JSON object from raw LLM output (handles markdown fences)."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("大模型返回内容为空")

    # 1. Direct parse
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Fenced ```json ... ``` or ``` ... ```
    fence_match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw, re.IGNORECASE)
    if fence_match:
        try:
            parsed = json.loads(fence_match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    # 3. Balanced brace scan from first '{'
    start = raw.find("{")
    if start != -1:
        depth = 0
        in_str = False
        escape = False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = raw[start : i + 1]
                        try:
                            parsed = json.loads(candidate)
                            if isinstance(parsed, dict):
                                return parsed
                        except json.JSONDecodeError:
                            break
    raise ValueError(f"无法从大模型输出中解析有效 JSON：{raw[:240]}")


class LLMClient:
    """Async OpenAI-compatible chat completions client."""

    def __init__(self, config: LLMConfig, http_client: httpx.AsyncClient | None = None):
        self.config = config
        self._http_client = http_client

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResult:
        if not self.config.is_configured:
            raise ValueError("大模型尚未配置，请先在「AI 决策大脑」页面填写 Base URL、API Key 与模型名称")

        endpoint = self.config.chat_endpoint()
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
            "response_format": {"type": "json_object"},
        }

        t0 = time.monotonic()
        owned = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=httpx.Timeout(self.config.timeout_seconds))
        try:
            resp = await client.post(
                endpoint,
                headers=headers,
                json=payload,
                timeout=self.config.timeout_seconds,
            )
            # Fallback if provider/model rejects response_format=json_object
            if resp.status_code == 400 and "response_format" in resp.text.lower():
                payload.pop("response_format", None)
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json=payload,
                    timeout=self.config.timeout_seconds,
                )
            if resp.status_code >= 400:
                detail = resp.text.strip()[:300]
                raise RuntimeError(f"大模型接口返回 HTTP {resp.status_code}: {detail}")

            body = resp.json()
        finally:
            if owned:
                await client.aclose()

        latency_ms = int((time.monotonic() - t0) * 1000)
        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError(f"大模型响应缺少 choices 字段: {str(body)[:240]}")
        msg = choices[0].get("message") or {}
        raw_text = str(msg.get("content") or "").strip()
        usage = body.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))

        parsed = extract_json_object(raw_text)
        return LLMResult(
            data=parsed,
            raw_text=raw_text,
            model=str(body.get("model") or self.config.model),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
        )

    async def test_connection(self) -> dict[str, Any]:
        res = await self.complete_json(
            "你是一个连通性测试助手，请只输出 JSON：{\"ok\": true, \"reply\": \"connected\"}",
            "请确认连通性。",
            temperature=0.0,
            max_tokens=64,
        )
        return {
            "ok": True,
            "model": res.model,
            "latency_ms": res.latency_ms,
            "total_tokens": res.total_tokens,
            "reply": res.data.get("reply") or "connected",
        }
