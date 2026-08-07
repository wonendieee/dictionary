import os
import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

import httpx
from dotenv import load_dotenv

from app.services.translation_harness import (
    build_review_messages,
    build_review_repair_messages,
    build_translation_messages,
    build_translation_repair_messages,
    default_review_blocks,
    default_translation_blocks,
    parse_json_response as _harness_parse_json_response,
    parse_review_response,
    parse_translation_response,
)

load_dotenv()
logger = logging.getLogger(__name__)

LLM_PROVIDER_ALIASES = {
    "zhipu": "glm",
    "zhipuai": "glm",
}

LLM_PROVIDER_SETTINGS = {
    "openai": (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "https://api.openai.com/v1",
        "gpt-4o-mini",
    ),
    "anthropic": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "https://api.anthropic.com",
        "claude-sonnet-4-6",
    ),
    "deepseek": (
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
        "https://api.deepseek.com",
        "deepseek-v4-flash",
    ),
    "glm": (
        "GLM_API_KEY",
        "GLM_BASE_URL",
        "GLM_MODEL",
        "https://open.bigmodel.cn/api/paas/v4",
        "glm-5.2",
    ),
    "ollama": (
        "",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "http://localhost:11434",
        "qwen2.5:7b",
    ),
}

LLM_MODEL_ALIASES = {
    "deepseek": {
        "deepseek-chat": "deepseek-v4-flash",
        "deepseek-reasoner": "deepseek-v4-pro",
    },
}


def normalize_provider(provider: str | None) -> str:
    provider = (provider or "deepseek").strip().lower()
    return LLM_PROVIDER_ALIASES.get(provider, provider)


def normalize_model(provider: str, model: str | None) -> str | None:
    if not model:
        return model
    model = model.strip()
    return LLM_MODEL_ALIASES.get(provider, {}).get(model, model)


def normalize_base_url(provider: str, base_url: str | None) -> str | None:
    if not base_url:
        return base_url
    base_url = base_url.strip().rstrip("/")
    if provider == "deepseek" and base_url == "https://api.deepseek.com/v1":
        return "https://api.deepseek.com"
    return base_url


@dataclass
class LLMConfig:
    provider: str
    api_key: str
    base_url: str
    model: str
    max_tokens: int = 32768
    temperature: float = 0.3

    @classmethod
    def from_env(cls):
        provider = normalize_provider(os.getenv("LLM_PROVIDER", "deepseek"))
        if provider not in LLM_PROVIDER_SETTINGS:
            logger.warning("Unknown LLM provider '%s', falling back to deepseek", provider)
            provider = "deepseek"

        key_env, url_env, model_env, default_url, default_model = LLM_PROVIDER_SETTINGS[provider]
        api_key = os.getenv(key_env, "") if key_env else "ollama"
        base_url = normalize_base_url(provider, os.getenv(url_env) or default_url) or default_url
        model = normalize_model(provider, os.getenv(model_env) or default_model) or default_model
        return cls(provider=provider, api_key=api_key, base_url=base_url, model=model)


async def translate_blocks(
    client: httpx.AsyncClient,
    config: LLMConfig,
    blocks: list[dict],
    glossary: list[dict],
    source_lang: str = "English",
    target_lang: str = "Simplified Chinese",
    semaphore: Optional[asyncio.Semaphore] = None,
) -> list[dict]:
    """Translate text blocks using the translation harness."""
    system_prompt, user_msg = build_translation_messages(
        blocks, glossary, source_lang, target_lang
    )
    if semaphore:
        async with semaphore:
            return await _call_translation_harness(client, config, system_prompt, user_msg, blocks)
    return await _call_translation_harness(client, config, system_prompt, user_msg, blocks)


async def review_translation_blocks(
    client: httpx.AsyncClient,
    config: LLMConfig,
    blocks: list[dict],
    source_lang: str = "English",
    target_lang: str = "Simplified Chinese",
    semaphore: Optional[asyncio.Semaphore] = None,
) -> list[dict]:
    """Review translated blocks using the translation harness."""
    system_prompt, user_msg = build_review_messages(blocks, source_lang, target_lang)
    if semaphore:
        async with semaphore:
            return await _call_review_harness(client, config, system_prompt, user_msg, blocks)
    return await _call_review_harness(client, config, system_prompt, user_msg, blocks)


async def _call_translation_harness(
    client: httpx.AsyncClient,
    config: LLMConfig,
    system_prompt: str,
    user_msg: str,
    blocks: list[dict],
    max_retries: int = 3,
) -> list[dict]:
    default_blocks = default_translation_blocks(blocks)

    for attempt in range(max_retries):
        try:
            raw = await _call_model_raw(client, config, system_prompt, user_msg)
            if not raw:
                continue

            parsed = parse_translation_response(raw, blocks)
            if parsed.issues:
                logger.warning("Translation harness issues: %s", "; ".join(parsed.issues[:5]))
                repaired = await _repair_translation(client, config, blocks, raw, parsed.issues)
                if repaired and repaired.is_complete:
                    if repaired.issues:
                        logger.warning(
                            "Translation repair returned with remaining warnings: %s",
                            "; ".join(repaired.issues[:5]),
                        )
                    return repaired.blocks
                if parsed.is_complete:
                    return parsed.blocks

            if parsed.is_complete:
                return parsed.blocks
        except Exception as e:
            logger.warning("LLM call attempt %s failed: %s", attempt + 1, e)
            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)

    return default_blocks


async def _call_review_harness(
    client: httpx.AsyncClient,
    config: LLMConfig,
    system_prompt: str,
    user_msg: str,
    blocks: list[dict],
    max_retries: int = 2,
) -> list[dict]:
    default_blocks = default_review_blocks(blocks)

    for attempt in range(max_retries):
        try:
            raw = await _call_model_raw(client, config, system_prompt, user_msg)
            if not raw:
                continue

            parsed = parse_review_response(raw, blocks)
            if parsed.issues:
                logger.warning("Review harness issues: %s", "; ".join(parsed.issues[:5]))
                repaired = await _repair_review(client, config, blocks, raw, parsed.issues)
                if repaired and repaired.is_complete:
                    return repaired.blocks

            if parsed.is_complete:
                return parsed.blocks
        except Exception as e:
            logger.warning("LLM review attempt %s failed: %s", attempt + 1, e)
            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)

    return default_blocks


async def _call_model_raw(
    client: httpx.AsyncClient,
    config: LLMConfig,
    system_prompt: str,
    user_msg: str,
) -> str | None:
    if config.provider == "anthropic":
        return await _call_anthropic_raw(client, config, system_prompt, user_msg)
    return await _call_openai_compatible_raw(client, config, system_prompt, user_msg)


async def _repair_translation(
    client: httpx.AsyncClient,
    config: LLMConfig,
    blocks: list[dict],
    raw_response: str,
    issues: list[str],
):
    system_prompt, user_msg = build_translation_repair_messages(blocks, raw_response, issues)
    repaired_raw = await _call_model_raw(client, config, system_prompt, user_msg)
    if not repaired_raw:
        return None
    return parse_translation_response(repaired_raw, blocks)


async def _repair_review(
    client: httpx.AsyncClient,
    config: LLMConfig,
    blocks: list[dict],
    raw_response: str,
    issues: list[str],
):
    system_prompt, user_msg = build_review_repair_messages(blocks, raw_response, issues)
    repaired_raw = await _call_model_raw(client, config, system_prompt, user_msg)
    if not repaired_raw:
        return None
    return parse_review_response(repaired_raw, blocks)


def _parse_json_response(content: str) -> dict | None:
    """Backward-compatible export for term extraction code."""
    return _harness_parse_json_response(content)


async def _call_openai_compatible_raw(
    client: httpx.AsyncClient,
    config: LLMConfig,
    system_prompt: str,
    user_msg: str,
    payload: dict | None = None,
) -> str | None:
    if payload is None:
        payload = {
            "model": config.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ],
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "response_format": {"type": "json_object"},
        }
    headers = {"Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json"}
    r = await client.post(
        f"{config.base_url}/chat/completions",
        json=payload,
        headers=headers,
        timeout=300.0,
    )
    if r.status_code != 200:
        logger.warning("LLM API error %s: %s", r.status_code, r.text[:200])
        return None
    data = r.json()
    return data["choices"][0]["message"]["content"].strip()


async def _call_anthropic_raw(
    client: httpx.AsyncClient,
    config: LLMConfig,
    system_prompt: str,
    user_msg: str,
    payload: dict | None = None,
) -> str | None:
    if payload is None:
        payload = {
            "model": config.model,
            "max_tokens": config.max_tokens,
            "temperature": config.temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_msg}],
        }
    headers = {
        "x-api-key": config.api_key,
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    r = await client.post(
        f"{config.base_url}/v1/messages",
        json=payload,
        headers=headers,
        timeout=300.0,
    )
    if r.status_code != 200:
        logger.warning("Anthropic API error %s: %s", r.status_code, r.text[:200])
        return None
    data = r.json()
    return data["content"][0]["text"].strip()


async def test_llm_connection(client: httpx.AsyncClient, config: LLMConfig) -> tuple[bool, str]:
    """Test the LLM connection with a minimal request."""
    try:
        blocks = [{"id": 0, "text": "test"}]
        result = await translate_blocks(client, config, blocks, [], "English", "Chinese")
        text = (result[0].get("text", "") if result else "").strip()
        if text and not text.startswith("?translation failed"):
            return True, f"Connection OK (model: {config.model})"
        return False, "LLM returned a translation failure marker"
    except Exception as e:
        return False, str(e)
