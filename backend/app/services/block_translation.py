from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from app.services.chunker import TextBlock, chunk_blocks, estimate_tokens
from app.services.llm_client import (
    LLMConfig,
    review_translation_blocks,
    translate_blocks,
)

MAX_CHUNK_TOKENS = 2000
EMPTY_PLACEHOLDER_RE = re.compile(
    r"^[\s()（）]*empty[\s()（）]*$", re.IGNORECASE
)
PAREN_ONLY_RE = re.compile(r"^[\s()（）]+$")
CHINESE_EMPTY_PLACEHOLDERS = {"空", "(空)", "（空）"}


@dataclass(frozen=True)
class BlockTranslationResult:
    translated: dict[int, str]
    quality_notes: list[dict]
    token_count: int


async def translate_units(
    units: list[dict],
    unit_matches: dict[str, list],
    low_conf: list[dict],
    config: LLMConfig,
    source_lang: str,
    target_lang: str,
    progress_callback: Callable[[int, int], None] | None,
    protected_values: dict[str, list[str]] | None = None,
    review_timeout_seconds: float | None = None,
) -> BlockTranslationResult:
    protection_map = _build_protection_map(protected_values or {})
    masked_units = [
        {**unit, "text": _mask_protected_values(unit["text"], protection_map)}
        for unit in units
    ]
    blocks = [
        TextBlock(
            id=unit["id"],
            text=unit["text"],
            page=unit.get("page", 0),
            block_type=unit.get("block_type", "paragraph"),
        )
        for unit in masked_units
    ]
    chunks = chunk_blocks(blocks, max_tokens=MAX_CHUNK_TOKENS)
    by_id = {str(unit["id"]): unit for unit in masked_units}
    concurrency = 5 if len(chunks) > 1 else 1
    semaphore = asyncio.Semaphore(concurrency)
    all_results: list[list[dict]] = []

    async with httpx.AsyncClient() as client:

        async def translate_chunk(chunk):
            payload = [
                {
                    "id": block.id,
                    "text": block.text,
                    "required_glossary": by_id[str(block.id)].get(
                        "required_glossary", []
                    ),
                }
                for block in chunk.blocks
            ]
            return await translate_blocks(
                client,
                config,
                payload,
                low_conf,
                source_lang,
                target_lang,
                semaphore,
            )

        for start in range(0, len(chunks), concurrency):
            batch = chunks[start : start + concurrency]
            all_results.extend(
                await asyncio.gather(
                    *(translate_chunk(chunk) for chunk in batch)
                )
            )
            if progress_callback:
                progress_callback(
                    min(start + len(batch), len(chunks)), len(chunks)
                )

    translated_units = {
        str(item["id"]): item.get("text", "")
        for results in all_results
        for item in results
        if "id" in item
    }
    expected = {str(unit["id"]) for unit in masked_units}
    missing = expected - set(translated_units)
    failed = {
        unit_id
        for unit_id, text in translated_units.items()
        if str(text).strip().startswith("?translation failed")
    }
    if missing or failed:
        raise RuntimeError(
            f"LLM translation incomplete: {len(missing)} missing blocks, "
            f"{len(failed)} failed blocks"
        )

    review_coro = _review_units(
        masked_units,
        translated_units,
        unit_matches,
        config,
        source_lang,
        target_lang,
        semaphore,
    )
    try:
        if review_timeout_seconds is None:
            reviewed_units, quality_notes = await review_coro
        else:
            reviewed_units, quality_notes = await asyncio.wait_for(
                review_coro, timeout=review_timeout_seconds
            )
    except TimeoutError:
        reviewed_units = dict(translated_units)
        quality_notes = [
            {
                "unit_id": "",
                "block_id": "",
                "source_term": "semantic_review",
                "glossary_translation": "",
                "final_translation": "",
                "sentence": "",
                "reason": "review_timeout",
            }
        ]
        for unit in masked_units:
            unit_id = str(unit["id"])
            _append_missing_glossary_notes(
                unit_id,
                reviewed_units[unit_id],
                unit_matches.get(unit_id, []),
                quality_notes,
            )
    translated = {
        block_id: _strip_empty_placeholder_text(
            _restore_protected_values(text, protection_map)
        )
        for block_id, text in _merge_reviewed_units(
            masked_units, reviewed_units
        ).items()
    }
    return BlockTranslationResult(
        translated,
        quality_notes,
        sum(estimate_tokens(unit["text"]) for unit in units) * 2,
    )


def _build_protection_map(
    protected_values: dict[str, list[str]],
) -> dict[str, str]:
    values = []
    for group in protected_values.values():
        values.extend(value for value in group if value)
    unique = sorted(set(values), key=len, reverse=True)
    return {f"{{{{pv_{index}}}}}": value for index, value in enumerate(unique)}


def _mask_protected_values(text: str, protection_map: dict[str, str]) -> str:
    masked = text
    for placeholder, value in protection_map.items():
        masked = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])",
            lambda _: placeholder,
            masked,
        )
    return masked


def _restore_protected_values(text: str, protection_map: dict[str, str]) -> str:
    restored = text
    for placeholder, value in protection_map.items():
        restored = restored.replace(placeholder, value)
    return restored


async def _review_units(
    units: list[dict],
    translated_units: dict[str, str],
    unit_matches: dict[str, list],
    config: LLMConfig,
    source_lang: str,
    target_lang: str,
    semaphore: asyncio.Semaphore,
) -> tuple[dict[str, str], list[dict]]:
    review_inputs = []
    for unit in units:
        unit_id = str(unit["id"])
        review_inputs.append(
            {
                "id": unit_id,
                "source": unit["text"],
                "translation": translated_units[unit_id],
                "required_glossary": unit.get("required_glossary", []),
            }
        )

    review_blocks = [
        TextBlock(
            id=item["id"],
            text=item["source"],
            page=0,
            block_type="paragraph",
        )
        for item in review_inputs
    ]
    chunks = chunk_blocks(review_blocks, max_tokens=MAX_CHUNK_TOKENS)
    by_id = {str(item["id"]): item for item in review_inputs}

    reviewed_units: dict[str, str] = {}
    quality_notes: list[dict] = []
    async with httpx.AsyncClient() as client:
        for chunk in chunks:
            payload = [by_id[str(block.id)] for block in chunk.blocks]
            results = await review_translation_blocks(
                client,
                config,
                payload,
                source_lang,
                target_lang,
                semaphore,
            )
            for result in results:
                if "id" not in result:
                    continue
                unit_id = str(result["id"])
                reviewed_units[unit_id] = result.get(
                    "text", translated_units.get(unit_id, "")
                )
                for note in result.get("notes") or []:
                    if not isinstance(note, dict):
                        continue
                    note["unit_id"] = unit_id
                    note["block_id"] = by_id.get(unit_id, {}).get(
                        "id", unit_id
                    ).split(":", 1)[0]
                    quality_notes.append(note)

    for unit in units:
        unit_id = str(unit["id"])
        reviewed_units.setdefault(unit_id, translated_units[unit_id])
        _append_missing_glossary_notes(
            unit_id,
            reviewed_units[unit_id],
            unit_matches.get(unit_id, []),
            quality_notes,
        )

    return reviewed_units, quality_notes


def _append_missing_glossary_notes(
    unit_id: str,
    text: str,
    matches: list,
    quality_notes: list[dict],
):
    noted_terms = {
        (str(note.get("unit_id")), str(note.get("source_term", "")).lower())
        for note in quality_notes
    }
    for match in matches:
        if match.translation and match.translation in text:
            continue
        key = (unit_id, match.term.lower())
        if key in noted_terms:
            continue
        quality_notes.append(
            {
                "unit_id": unit_id,
                "block_id": unit_id.split(":", 1)[0],
                "source_term": match.term,
                "glossary_translation": match.translation,
                "final_translation": "",
                "sentence": _shorten(text, 180),
                "reason": "译文未直接包含词汇表译法；请人工复核是否为上下文审校替换。",
            }
        )


def _merge_reviewed_units(
    units: list[dict], reviewed_units: dict[str, str]
) -> dict[int, str]:
    grouped: dict[int, list[tuple[int, str]]] = {}
    for unit in units:
        parent_id = int(unit["parent_id"])
        grouped.setdefault(parent_id, []).append(
            (int(unit["part"]), reviewed_units.get(str(unit["id"]), ""))
        )
    return {
        parent_id: "".join(text for _, text in sorted(parts))
        for parent_id, parts in grouped.items()
    }


def _shorten(text: str, max_len: int) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3] + "..."


def _strip_empty_placeholder_text(text: str) -> str:
    compact = "".join((text or "").split())
    if not compact:
        return text
    if EMPTY_PLACEHOLDER_RE.match(compact):
        return ""
    if compact in CHINESE_EMPTY_PLACEHOLDERS:
        return ""
    if PAREN_ONLY_RE.match(compact):
        return ""
    return text
