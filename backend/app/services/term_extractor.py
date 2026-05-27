"""LLM-based professional term extraction from document batches.
Uses LLM to identify domain terms while filtering:
- Person names (English/Chinese/pinyin)
- Dates, times, timestamps
- File names, paths, URLs
- Generic place names
- Common everyday words
- Bureaucratic filler
"""
import json
import asyncio
import logging
from collections import Counter
from typing import Optional
import httpx

from app.services.llm_client import LLMConfig, _parse_json_response

logger = logging.getLogger(__name__)

TERM_EXTRACTION_SYSTEM_PROMPT = """You are a professional terminology extraction expert.
Extract professional/technical terms from the following text.

STRICTLY EXCLUDE (do NOT include in output):
- Person names (English names, Chinese names, pinyin romanization)
- Dates (Jan 2024, 15 March, etc.), times, timestamps, time expressions
- File names, file paths, URLs, email addresses
- Generic geographic names used as locations (countries, cities, ports unless part of a technical regulation name)
- Common everyday words and phrases (basic verbs, adjectives, greetings)
- Pure numbers, measurements, quantities without technical significance
- Document structure words (chapter, section, paragraph, page, annex, appendix, agenda item)
- Bureaucratic filler (submitted, considered, noted, reviewed, adopted, approved, etc.)
- Committee/meeting procedure terms (session, meeting, working group, secretariat, delegation)

INCLUDE only terms that are:
- Domain-specific technical/professional terminology
- Industry jargon and specialized vocabulary
- Technical acronyms and abbreviations (e.g., EEDI, SOLAS, MARPOL)
- Professional compound terms (e.g., "ballast water management", "energy efficiency design index")
- Names of specific regulations, conventions, codes (e.g., "MARPOL Annex VI", "Polar Code")
- Technical equipment, systems, procedures

Translation rules:
- For English terms: provide accurate Simplified Chinese translation
- For acronyms: provide the full expansion and Chinese translation if known
- Output ONLY valid JSON: {"terms": [{"term": "example", "translation": "示例"}]}
- If no professional terms found, return {"terms": []}"""


async def extract_terms_from_blocks(
    client: httpx.AsyncClient,
    config: LLMConfig,
    blocks: list[dict],
    semaphore: Optional[asyncio.Semaphore] = None,
) -> list[dict]:
    """Extract professional terms from text blocks using LLM."""
    text = "\n\n".join(b.get("text", "") for b in blocks)
    if not text.strip():
        return []

    user_msg = f"Extract all professional/technical terms from this text:\n\n{text[:8000]}"

    if semaphore:
        async with semaphore:
            return await _call_extraction(client, config, user_msg)
    return await _call_extraction(client, config, user_msg)


async def _call_extraction(
    client: httpx.AsyncClient,
    config: LLMConfig,
    user_msg: str,
    max_retries: int = 3,
) -> list[dict]:
    """Make LLM API call for term extraction with retries."""
    for attempt in range(max_retries):
        try:
            if config.provider == "anthropic":
                result = await _call_anthropic_extract(client, config, user_msg)
            else:
                result = await _call_openai_extract(client, config, user_msg)
            if result is not None:
                return result
        except Exception as e:
            logger.warning(f"Extraction call attempt {attempt+1} failed: {e}")
            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)
    return []


async def _call_openai_extract(
    client: httpx.AsyncClient, config: LLMConfig, user_msg: str
) -> list[dict] | None:
    payload = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": TERM_EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.2,
        "max_tokens": 8192,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json"}
    r = await client.post(
        f"{config.base_url}/chat/completions", json=payload, headers=headers, timeout=180.0
    )
    if r.status_code != 200:
        logger.warning(f"Extraction API error {r.status_code}: {r.text[:200]}")
        return None
    data = r.json()
    content = data["choices"][0]["message"]["content"].strip()
    parsed = _parse_json_response(content)
    if parsed is None:
        return None
    return parsed.get("terms", [])


async def _call_anthropic_extract(
    client: httpx.AsyncClient, config: LLMConfig, user_msg: str
) -> list[dict] | None:
    payload = {
        "model": config.model,
        "max_tokens": 8192,
        "temperature": 0.2,
        "system": TERM_EXTRACTION_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_msg}],
    }
    headers = {
        "x-api-key": config.api_key,
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    r = await client.post(
        f"{config.base_url}/v1/messages", json=payload, headers=headers, timeout=180.0
    )
    if r.status_code != 200:
        logger.warning(f"Anthropic extraction API error {r.status_code}: {r.text[:200]}")
        return None
    data = r.json()
    content = data["content"][0]["text"].strip()
    parsed = _parse_json_response(content)
    if parsed is None:
        return None
    return parsed.get("terms", [])


def aggregate_term_frequencies(
    all_terms: list[dict], doc_index: list[int]
) -> list[dict]:
    """Deduplicate terms, compute frequency and doc_count across batch."""
    term_freq: Counter = Counter()
    term_translation: dict[str, str] = {}
    term_docs: dict[str, set] = {}

    for i, terms in enumerate(all_terms):
        doc_id = doc_index[i] if i < len(doc_index) else 0
        seen_in_doc = set()
        for t in terms:
            term_key = t["term"].strip().lower()
            if not term_key or len(term_key) < 2:
                continue
            term_freq[term_key] += 1
            if term_key not in term_docs:
                term_docs[term_key] = set()
            term_docs[term_key].add(doc_id)
            # Keep the first non-empty translation
            if term_key not in term_translation or not term_translation[term_key]:
                translation = t.get("translation", "").strip()
                if translation:
                    term_translation[term_key] = translation

    result = []
    for term, freq in term_freq.most_common():
        result.append({
            "term": term,
            "translation": term_translation.get(term, ""),
            "frequency": freq,
            "doc_count": len(term_docs.get(term, set())),
        })
    return result
