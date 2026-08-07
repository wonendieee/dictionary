"""LLM-based professional term extraction from document batches.
Two-layer defense:
  1. LLM identifies candidate domain terms from text
  2. Programmatic post-filter enforces hard constraints (stopwords, length,
     frequency, word count, acronym validation) recovered from the original
     standalone spaCy pipeline (scripts/extract_terms.py).

Filters applied in post-processing:
  - Person names, dates, file names, URLs, pure numbers
  - Generic place names, common everyday words
  - Bureaucratic filler, committee/meeting procedure terms
  - Document structure words
"""
from __future__ import annotations

import json
import math
import re
import asyncio
import logging
from collections import Counter
from typing import Optional

import httpx

from app.services.llm_client import LLMConfig, _parse_json_response

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════
# Configuration (recovered from scripts/extract_terms.py)
# ═══════════════════════════════════════════════════════════════════
MIN_DOC_FREQ = 1                # term must appear in at least N documents within batch
MIN_GLOBAL_FREQ = 2             # term must appear at least N times total in batch
MAX_WORDS = 2                   # max words per term (1-2 word professional terms)
ACRONYM_PATTERN = re.compile(r'\b[A-Z]{2,8}\b')

# ── Stopwords: general English + maritime procedural ──
STOPWORDS: set[str] = {
    # General English stopwords
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "from", "by", "as", "is", "was", "are", "were", "be",
    "been", "being", "have", "has", "had", "do", "does", "did", "will",
    "would", "could", "should", "may", "might", "shall", "can", "need",
    "dare", "ought", "used", "it", "its", "he", "she", "they", "them",
    "their", "his", "her", "my", "your", "our", "we", "you", "i", "me",
    "us", "who", "whom", "which", "what", "when", "where", "why", "how",
    "all", "each", "every", "both", "few", "more", "most", "other",
    "some", "such", "no", "not", "nor", "only", "own", "same", "so",
    "than", "too", "very", "just", "about", "above", "after", "again",
    "against", "between", "during", "before", "behind", "below",
    "beneath", "beside", "into", "through", "throughout", "toward",
    "towards", "under", "until", "up", "down", "out", "off", "over",
    "while", "if", "then", "else", "also", "any", "even", "still",
    "yet", "now", "here", "there", "this", "that", "these", "those",
    "one", "two", "three", "four", "five", "first", "second", "third",
    "new", "old", "high", "low", "many", "much", "well",
    # IMO procedural / bureaucratic stopwords
    "committee", "session", "document", "documents", "agenda", "item",
    "items", "secretariat", "mr", "ms", "mrs", "dr", "prof",
    "annex", "appendix", "paragraph", "paragraphs", "subparagraph",
    "regulation", "regulations", "chapter", "section", "sections",
    "part", "parts", "page", "pages", "figure", "figures", "table",
    "tables", "note", "notes", "proposal", "proposals", "submission",
    "submissions", "submitted", "consideration", "considered",
    "adoption", "adopted", "decision", "decisions", "meeting",
    "meetings", "report", "reports", "work", "working", "group",
    "groups", "correspondence", "drafting",
    "information", "member", "members", "government", "governments",
    "state", "states", "organization", "organizations", "delegation",
    "delegations", "admin", "istration", "administrations",
    "outcome", "outcomes", "update", "updates", "review", "reviews",
    "reviewed", "development", "developments", "progress", "status",
    "action", "actions", "request", "requests", "requested",
    "approval", "approved", "agreed", "agreement", "support",
    "supports", "supported", "provide", "provides", "provided",
    "include", "includes", "included", "including", "regard",
    "regarding", "accordance", "purpose", "purposes", "following",
    "follows", "order", "basis", "addition", "additional", "further",
    "furthermore", "recommend", "recommends", "recommended", "noted",
    "noting", "background", "introduction", "conclusion", "summary",
    "reference", "references", "annexes",
    "amendment", "amendments", "resolution", "resolutions", "circular", "circulars",
    "pursuant", "hereby", "thereby", "herein", "therein", "thereof",
    "hereof", "hereinafter", "aforesaid", "said", "appropriate",
    "relevant", "necessary", "important", "significant", "particular",
    "specific", "general", "various", "certain", "possible", "available",
    "present", "previous", "next", "final", "draft", "interim",
    "provisional", "revised", "original", "total", "number", "years",
    "year", "time", "date", "period", "level", "levels",
    "priority", "priorities", "mandate", "mandates",
    "secretary", "international", "national",
    "regional", "global", "technical", "cooperation", "programme",
    "programmes", "ensure", "ensuring", "convention", "conventions",
}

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


# ═══════════════════════════════════════════════════════════════════
# Programmatic validation (recovered from scripts/extract_terms.py)
# ═══════════════════════════════════════════════════════════════════

def is_acronym(term: str) -> bool:
    """Check if term is a technical acronym (2-8 uppercase letters)."""
    return bool(ACRONYM_PATTERN.fullmatch(term.strip()))


def is_valid_term(term: str) -> bool:
    """Hard-constraint validation for a candidate term."""
    term = term.strip().lower()
    if len(term) < 2:
        return False
    if len(term) > 80:
        return False
    # Exclude pure numbers/dates/punctuation
    if re.match(r'^[\d\s\-/,.:;]+$', term):
        return False
    # Exclude generic stopwords
    if term in STOPWORDS:
        return False
    # Must contain at least one letter
    if not re.search(r'[a-zA-Z]', term):
        return False
    # Exclude document reference numbers (e.g., MSC-MEPC.1/Circ.5/Rev.5, MSC.1/Circ.5)
    if re.search(r'/[a-z]+\.?\d', term, re.IGNORECASE):
        return False
    return True


def _extract_context(text: str, term: str, max_samples: int = 3) -> list[str]:
    """Find up to `max_samples` sample contexts for a term in text."""
    samples: list[str] = []
    text_lower = text.lower()
    term_lower = term.lower()
    pos = 0
    while len(samples) < max_samples:
        idx = text_lower.find(term_lower, pos)
        if idx < 0:
            break
        start = max(0, idx - 60)
        end = min(len(text), idx + len(term) + 60)
        ctx = text[start:end].replace("\n", " ").strip()
        samples.append(f"...{ctx}...")
        pos = idx + 1
    return samples


# ═══════════════════════════════════════════════════════════════════
# LLM extraction calls
# ═══════════════════════════════════════════════════════════════════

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


# ═══════════════════════════════════════════════════════════════════
# Post-LLM filtering & aggregation
# ═══════════════════════════════════════════════════════════════════

def compute_tfidf_scores(
    term_stats: dict[str, dict], total_docs: int
) -> dict[str, float]:
    """Simplified TF-IDF with acronym and multi-word boosts."""
    scores: dict[str, float] = {}
    for term, stats in term_stats.items():
        tf = stats["total_freq"]
        df = stats["doc_count"]
        idf = math.log((total_docs + 1) / (df + 1)) + 1
        # Boost acronyms (important domain terms)
        boost = 1.3 if is_acronym(term) else 1.0
        # Boost multi-word terms (more specific)
        word_count = len(term.split())
        if word_count >= 3:
            boost *= 1.2
        scores[term] = tf * idf * boost
    return scores


def aggregate_term_frequencies(
    all_terms: list[list[dict]],
    doc_index: list[int],
    doc_texts: Optional[list[str]] = None,
) -> list[dict]:
    """Deduplicate, validate, filter, score, and rank terms across batch.

    Post-LLM filtering pipeline:
      1. is_valid_term() — hard constraints (length, stopwords, pure numbers)
      2. MAX_WORDS — exclude overly long phrases
      3. MIN_DOC_FREQ / MIN_GLOBAL_FREQ — frequency thresholds
      4. TF-IDF scoring with acronym/multi-word boosts
    """
    term_freq: Counter = Counter()
    term_translation: dict[str, str] = {}
    term_docs: dict[str, set] = {}

    total_docs = len(all_terms)

    for i, terms in enumerate(all_terms):
        doc_id = doc_index[i] if i < len(doc_index) else 0
        for t in terms:
            term_key = t["term"].strip().lower()
            # ── Hard-constraint validation ──
            if not is_valid_term(term_key):
                continue
            # ── Word-count limit ──
            if len(term_key.split()) > MAX_WORDS:
                continue
            term_freq[term_key] += 1
            if term_key not in term_docs:
                term_docs[term_key] = set()
            term_docs[term_key].add(doc_id)
            # Keep first non-empty translation
            if term_key not in term_translation or not term_translation[term_key]:
                translation = t.get("translation", "").strip()
                if translation:
                    term_translation[term_key] = translation

    # ── Frequency threshold filtering ──
    filtered: dict[str, dict] = {}
    for term in term_freq:
        doc_freq = len(term_docs.get(term, set()))
        global_freq = term_freq[term]
        if doc_freq >= MIN_DOC_FREQ and global_freq >= MIN_GLOBAL_FREQ:
            filtered[term] = {
                "total_freq": global_freq,
                "doc_count": doc_freq,
                "is_acronym": is_acronym(term),
                "word_count": len(term.split()),
            }

    # ── Score and rank ──
    scores = compute_tfidf_scores(filtered, total_docs)
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)

    # ── Build result with context samples ──
    result: list[dict] = []
    for term, score in ranked:
        entry: dict = {
            "term": term,
            "translation": term_translation.get(term, ""),
            "frequency": filtered[term]["total_freq"],
            "doc_count": filtered[term]["doc_count"],
            "score": round(score, 2),
            "is_acronym": filtered[term]["is_acronym"],
            "word_count": filtered[term]["word_count"],
        }
        # Extract sample contexts if doc_texts provided
        if doc_texts:
            contexts: list[str] = []
            for text in doc_texts:
                ctx = _extract_context(text, term, max_samples=1)
                contexts.extend(ctx)
            entry["sample_contexts"] = contexts[:3]
        result.append(entry)

    logger.info(
        "aggregate: %d raw unique → %d after validation → %d after freq filter → %d ranked",
        len(term_freq) + sum(1 for t in term_freq if not is_valid_term(t)),
        len(term_freq),
        len(filtered),
        len(result),
    )
    return result
