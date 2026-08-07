"""
Step 3: Batch translation of extracted terms using LLM API.
Supports OpenAI, Anthropic, DeepSeek, GLM, and Ollama providers.
Configure via .env file or environment variables.
"""
import os
import csv
import json
import time
import asyncio
import logging
from pathlib import Path
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
INPUT_FILE = DATA_DIR / "extracted_terms_new_only.csv"
OUTPUT_FILE = DATA_DIR / "terms_with_translations.csv"

# ── Configuration ───────────────────────
BATCH_SIZE = 100           # terms per API call
REQUEST_DELAY = 0.05        # seconds between batches
MAX_RETRIES = 3
CONCURRENT_BATCHES = 10     # parallel batch requests (V4 Flash handles higher concurrency)
# ─────────────────────────────────────────


@dataclass
class LLMConfig:
    provider: str        # "openai" | "anthropic" | "deepseek" | "glm" | "ollama"
    api_key: str
    base_url: str
    model: str
    max_tokens: int = 4096
    temperature: float = 0.3

    @classmethod
    def from_env(cls) -> "LLMConfig":
        provider = os.getenv("LLM_PROVIDER", "deepseek").lower()
        provider = {"zhipu": "glm", "zhipuai": "glm"}.get(provider, provider)
        if provider == "openai":
            return cls(
                provider="openai",
                api_key=os.getenv("OPENAI_API_KEY", ""),
                base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            )
        elif provider == "anthropic":
            return cls(
                provider="anthropic",
                api_key=os.getenv("ANTHROPIC_API_KEY", ""),
                base_url=os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
                model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
            )
        elif provider == "glm":
            return cls(
                provider="glm",
                api_key=os.getenv("GLM_API_KEY", ""),
                base_url=os.getenv("GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"),
                model=os.getenv("GLM_MODEL", "glm-5.2"),
            )
        elif provider == "ollama":
            return cls(
                provider="ollama",
                api_key="ollama",
                base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
                model=os.getenv("OLLAMA_MODEL", "qwen2.5:7b"),
            )
        else:  # deepseek (default, cost-effective for batch translation)
            return cls(
                provider="deepseek",
                api_key=os.getenv("DEEPSEEK_API_KEY", ""),
                base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
                model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash"),
            )


TRANSLATION_SYSTEM_PROMPT = """You are a professional maritime terminology translator for the International Maritime Organization (IMO).
Translate English maritime, navigation, shipping, and marine engineering terms into Simplified Chinese using IMO standard terminology.

Standard translation examples (for reference):
- SOLAS → 国际海上人命安全公约
- MARPOL → 国际防止船舶造成污染公约
- STCW → 海员培训、发证和值班标准国际公约
- EEXI → 现有船舶能效指数
- CII → 碳强度指标
- EEDI → 新造船能效设计指数
- ballast water management → 压载水管理
- energy efficiency → 能效
- GHG emissions → 温室气体排放
- Marine Environment Protection Committee → 海上环境保护委员会
- Maritime Safety Committee → 海上安全委员会
- gross tonnage → 总吨位
- deadweight → 载重吨
- flag state → 船旗国
- port state control → 港口国监督

Rules:
1. Output ONLY the Chinese translation, one per line, in the same order as input
2. If a term has multiple meanings in maritime context, give the most common IMO-standard one
3. For acronyms, provide the Chinese full name (not just the abbreviation)
4. Use Chinese maritime industry standard terminology (航海/海事行业标准术语)
5. If you're truly unsure, prefix with "?" (e.g., "?不确定的翻译")
6. Do NOT add explanations, notes, or numbering
7. Do NOT translate procedural phrases literally — only translate if it's a technical maritime term"""


def load_terms(csv_path: Path, limit: int | None = None) -> list[dict]:
    """Load terms from extracted_terms.csv."""
    terms = []
    with open(csv_path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            terms.append(row)
            if limit and len(terms) >= limit:
                break
    logger.info(f"Loaded {len(terms)} terms for translation")
    return terms


async def translate_batch_openai(
    client: httpx.AsyncClient,
    config: LLMConfig,
    batch_terms: list[str],
) -> list[str]:
    """Translate a batch using OpenAI-compatible API (OpenAI, DeepSeek, GLM, Ollama)."""
    terms_text = "\n".join(batch_terms)
    payload = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": TRANSLATION_SYSTEM_PROMPT},
            {"role": "user", "content": f"Translate these terms:\n{terms_text}"},
        ],
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
    }
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }

    for attempt in range(MAX_RETRIES):
        try:
            response = await client.post(
                f"{config.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=120.0,
            )
            if response.status_code == 200:
                data = response.json()
                content = data["choices"][0]["message"]["content"].strip()
                # Parse lines from response
                translations = [line.strip() for line in content.split("\n") if line.strip()]
                # Remove numbering prefixes like "1. " or "1、"
                translations = [
                    t.split(". ", 1)[-1] if t[:2].rstrip(".").isdigit() else t
                    for t in translations
                ]
                # Pad if fewer translations returned
                while len(translations) < len(batch_terms):
                    translations.append("?翻译缺失")
                return translations[:len(batch_terms)]
            elif response.status_code == 429:
                wait = min(2 ** attempt * 5, 60)
                logger.warning(f"  Rate limited, waiting {wait}s (attempt {attempt+1})")
                await asyncio.sleep(wait)
            else:
                logger.warning(f"  API error {response.status_code}: {response.text[:200]}")
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)
        except Exception as e:
            logger.error(f"  Request failed: {e}")
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(2 ** attempt)

    # All retries exhausted
    return ["?API调用失败"] * len(batch_terms)


async def translate_batch_anthropic(
    client: httpx.AsyncClient,
    config: LLMConfig,
    batch_terms: list[str],
) -> list[str]:
    """Translate using Anthropic Messages API."""
    terms_text = "\n".join(batch_terms)
    payload = {
        "model": config.model,
        "max_tokens": config.max_tokens,
        "temperature": config.temperature,
        "system": TRANSLATION_SYSTEM_PROMPT,
        "messages": [
            {"role": "user", "content": f"Translate these terms:\n{terms_text}"},
        ],
    }
    headers = {
        "x-api-key": config.api_key,
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }

    for attempt in range(MAX_RETRIES):
        try:
            response = await client.post(
                f"{config.base_url}/v1/messages",
                json=payload,
                headers=headers,
                timeout=120.0,
            )
            if response.status_code == 200:
                data = response.json()
                content = data["content"][0]["text"].strip()
                translations = [line.strip() for line in content.split("\n") if line.strip()]
                translations = [
                    t.split(". ", 1)[-1] if t[:2].rstrip(".").isdigit() else t
                    for t in translations
                ]
                while len(translations) < len(batch_terms):
                    translations.append("?翻译缺失")
                return translations[:len(batch_terms)]
            elif response.status_code == 429:
                wait = min(2 ** attempt * 5, 60)
                logger.warning(f"  Rate limited, waiting {wait}s (attempt {attempt+1})")
                await asyncio.sleep(wait)
            else:
                logger.warning(f"  API error {response.status_code}: {response.text[:200]}")
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)
        except Exception as e:
            logger.error(f"  Request failed: {e}")
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(2 ** attempt)

    return ["?API调用失败"] * len(batch_terms)


async def translate_all(terms: list[dict], config: LLMConfig) -> list[dict]:
    """Translate all terms in batches with concurrency control."""
    terms_to_translate = [(i, t["term"]) for i, t in enumerate(terms)]
    total = len(terms_to_translate)

    # Split into batches
    batches = []
    for start in range(0, total, BATCH_SIZE):
        batch = terms_to_translate[start:start + BATCH_SIZE]
        batches.append(batch)

    logger.info(f"Translating {total} terms in {len(batches)} batches "
                f"(batch_size={BATCH_SIZE}, provider={config.provider}, model={config.model})")

    results = [None] * total
    semaphore = asyncio.Semaphore(CONCURRENT_BATCHES)

    async def process_batch(batch_idx: int, batch: list[tuple[int, str]]):
        async with semaphore:
            indices, term_texts = zip(*batch)
            logger.info(f"  Batch {batch_idx+1}/{len(batches)}: {len(batch)} terms...")

            async with httpx.AsyncClient() as client:
                if config.provider == "anthropic":
                    translations = await translate_batch_anthropic(client, config, list(term_texts))
                else:
                    translations = await translate_batch_openai(client, config, list(term_texts))

            for idx, trans in zip(indices, translations):
                results[idx] = trans

            await asyncio.sleep(REQUEST_DELAY)

    # Process in batches with concurrency
    tasks = []
    for i, batch in enumerate(batches):
        tasks.append(process_batch(i, batch))

    # Run with concurrency limit
    for i in range(0, len(tasks), CONCURRENT_BATCHES):
        chunk = tasks[i:i + CONCURRENT_BATCHES]
        await asyncio.gather(*chunk)

    # Merge translations back
    for i, term in enumerate(terms):
        term["llm_translation"] = results[i] if results[i] else "?翻译失败"
        term["translation_status"] = (
            "success" if results[i] and not results[i].startswith("?") else "failed"
        )
        term["model_used"] = config.model

    return terms


def main():
    # ── Load config ──
    config = LLMConfig.from_env()
    if not config.api_key and config.provider != "ollama":
        logger.error(f"API key not set! Set {config.provider.upper()}_API_KEY in .env file")
        logger.info("Example .env file:")
        logger.info("  LLM_PROVIDER=deepseek")
        logger.info("  DEEPSEEK_API_KEY=sk-your-key-here")
        logger.info("  # Or for OpenAI:")
        logger.info("  LLM_PROVIDER=openai")
        logger.info("  OPENAI_API_KEY=sk-your-key-here")
        logger.info("  # Or for GLM:")
        logger.info("  LLM_PROVIDER=glm")
        logger.info("  GLM_API_KEY=your-glm-key-here")
        return

    logger.info(f"Using provider: {config.provider}, model: {config.model}")

    # ── Load terms ──
    terms = load_terms(INPUT_FILE)
    if not terms:
        logger.error(f"No terms found in {INPUT_FILE}")
        return

    # ── Estimate cost ──
    total_chars = sum(len(t["term"]) for t in terms)
    est_tokens = total_chars * 2  # rough estimate: Chinese output ~2x input
    logger.info(f"Estimated total tokens: ~{est_tokens:,} (input ~{total_chars:,} chars)")

    # ── Translate ──
    start_time = time.time()
    translated = asyncio.run(translate_all(terms, config))
    elapsed = time.time() - start_time

    # ── Save ──
    fieldnames = list(terms[0].keys()) + ["llm_translation", "translation_status", "model_used"]
    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(translated)

    success_count = sum(1 for t in translated if t["translation_status"] == "success")
    logger.info(f"Done! {success_count}/{len(translated)} terms translated in {elapsed:.0f}s")
    logger.info(f"Output: {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
