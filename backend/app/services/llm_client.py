import os
import json
import asyncio
import logging
from dataclasses import dataclass
from typing import Optional
import httpx
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

DOC_TRANSLATION_SYSTEM_PROMPT = """You are a professional maritime/navigation translator for IMO documents.
Translate the following text from {source_lang} to {target_lang}.

{glossary_section}

Rules:
1. Glossary terms above MUST use the specified translations where applicable.
2. Preserve all format markers exactly: ##HEADING##, **bold text**, |TABLE_CELL|
3. For terms not in the glossary, use standard maritime/navigation industry terminology.
4. If truly uncertain about a term, keep the original and mark [?term?].
5. Output ONLY valid JSON: {{"translated_blocks": [{{"id": 0, "text": "..."}}, ...]}}
6. Maintain the original tone and register (formal technical document)."""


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
        provider = os.getenv("LLM_PROVIDER", "deepseek").lower()
        providers = {
            "openai": ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "https://api.openai.com/v1", "gpt-4o-mini"),
            "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "https://api.anthropic.com", "claude-sonnet-4-6"),
            "deepseek": ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "https://api.deepseek.com/v1", "deepseek-chat"),
            "ollama": ("", "OLLAMA_BASE_URL", "OLLAMA_MODEL", "http://localhost:11434", "qwen2.5:7b"),
        }
        key_env, url_env, model_env, default_url, default_model = providers.get(provider, providers["deepseek"])
        api_key = os.getenv(key_env, "ollama") if key_env else "ollama"
        base_url = os.getenv(url_env, default_url)
        model = os.getenv(model_env, default_model)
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
    """Translate text blocks using LLM. Returns blocks with 'translated' field."""
    glossary_text = ""
    if glossary:
        items = ['  "{}": "{}"'.format(g["english_term"], g["chinese_translations"]) for g in glossary[:200]]
        glossary_text = "Glossary (reference):\n" + "\n".join(items)

    system_prompt = DOC_TRANSLATION_SYSTEM_PROMPT.format(
        source_lang=source_lang, target_lang=target_lang, glossary_section=glossary_text
    )

    blocks_json = json.dumps([{"id": b["id"], "text": b["text"]} for b in blocks], ensure_ascii=False)
    user_msg = f"Translate these blocks:\n{blocks_json}"

    if semaphore:
        async with semaphore:
            return await _call_llm(client, config, system_prompt, user_msg, len(blocks))
    return await _call_llm(client, config, system_prompt, user_msg, len(blocks))


async def _call_llm(client: httpx.AsyncClient, config: LLMConfig,
                    system_prompt: str, user_msg: str, block_count: int,
                    max_retries: int = 3) -> list[dict]:
    """Make API call with retry logic."""
    default_blocks = [{"id": i, "text": "?translation failed"} for i in range(block_count)]

    for attempt in range(max_retries):
        try:
            if config.provider == "anthropic":
                result = await _call_anthropic(client, config, system_prompt, user_msg)
            else:
                result = await _call_openai_compatible(client, config, system_prompt, user_msg)
            if result:
                return result
        except Exception as e:
            logger.warning(f"LLM call attempt {attempt+1} failed: {e}")
            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)
    return default_blocks


def _parse_json_response(content: str) -> dict | None:
    """Parse LLM JSON response, with recovery for truncation."""
    cleaned = content.strip()
    # Remove markdown code fences if present
    if cleaned.startswith("```"):
        lines = cleaned.split("\n")
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as e:
        error_pos = e.pos

    # Strategy 1: close unbalanced brackets at the end
    for _ in range(3):
        open_braces = cleaned.count("{") - cleaned.count("}")
        open_brackets = cleaned.count("[") - cleaned.count("]")
        if open_braces <= 0 and open_brackets <= 0:
            break
        fixes = []
        if cleaned.rstrip()[-1:] in ('"', '\\'):
            fixes.append('"')
        fixes.extend(["]" * max(0, open_brackets), "}" * max(0, open_braces)])
        if fixes:
            cleaned = cleaned.rstrip().rstrip(",") + "".join(fixes)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            continue

    # Strategy 2: truncate at the JSON error position, close structure
    truncated = cleaned[:error_pos].rstrip().rstrip(",")
    # Count open brackets in truncated portion and close them
    open_b = truncated.count("{") - truncated.count("}")
    open_a = truncated.count("[") - truncated.count("]")
    truncated = truncated + "]" * max(0, open_a) + "}" * max(0, open_b)
    try:
        return json.loads(truncated)
    except json.JSONDecodeError:
        pass

    # Strategy 3: scan backward from error position for last valid "}" closing an entry
    # Track nesting so we don't match braces inside strings
    depth = 0
    in_string = False
    escape = False
    last_entry_end = -1
    for i, ch in enumerate(cleaned[:error_pos]):
        if escape:
            escape = False
            continue
        if ch == '\\':
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 1:  # back to translated_blocks array level — entry just closed
                last_entry_end = i + 1

    if last_entry_end > 0:
        truncated = cleaned[:last_entry_end].rstrip().rstrip(",") + "]}"
        try:
            return json.loads(truncated)
        except json.JSONDecodeError:
            pass

    return None


async def _call_openai_compatible(client: httpx.AsyncClient, config: LLMConfig,
                                  system_prompt: str, user_msg: str) -> list[dict] | None:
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
    r = await client.post(f"{config.base_url}/chat/completions", json=payload, headers=headers, timeout=300.0)
    if r.status_code != 200:
        logger.warning(f"LLM API error {r.status_code}: {r.text[:200]}")
        return None
    data = r.json()
    content = data["choices"][0]["message"]["content"].strip()
    parsed = _parse_json_response(content)
    if parsed is None:
        logger.warning(f"LLM returned unparseable JSON (first 200): {content[:200]}")
        return None
    return parsed.get("translated_blocks", [])


async def _call_anthropic(client: httpx.AsyncClient, config: LLMConfig,
                           system_prompt: str, user_msg: str) -> list[dict] | None:
    payload = {
        "model": config.model,
        "max_tokens": config.max_tokens,
        "temperature": config.temperature,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_msg}],
    }
    headers = {"x-api-key": config.api_key, "Content-Type": "application/json", "anthropic-version": "2023-06-01"}
    r = await client.post(f"{config.base_url}/v1/messages", json=payload, headers=headers, timeout=300.0)
    if r.status_code != 200:
        logger.warning(f"Anthropic API error {r.status_code}: {r.text[:200]}")
        return None
    data = r.json()
    content = data["content"][0]["text"].strip()
    parsed = _parse_json_response(content)
    if parsed is None:
        logger.warning(f"Anthropic returned unparseable JSON (first 200): {content[:200]}")
        return None
    return parsed.get("translated_blocks", [])


async def test_llm_connection(client: httpx.AsyncClient, config: LLMConfig) -> tuple[bool, str]:
    """Test the LLM connection with a minimal request."""
    try:
        blocks = [{"id": 0, "text": "test"}]
        result = await translate_blocks(client, config, blocks, [], "English", "Chinese")
        if result and result[0].get("text"):
            return True, f"Connection OK (model: {config.model})"
        return False, "Empty response from LLM"
    except Exception as e:
        return False, str(e)
