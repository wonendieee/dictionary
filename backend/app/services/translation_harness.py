"""Translation style harness for document translation and review.

This module owns prompt construction, response parsing, structural validation,
and one-shot repair prompts. Provider-specific HTTP calls stay in llm_client.py.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


DOC_TRANSLATION_SYSTEM_PROMPT = """You are a professional maritime/navigation translator for IMO documents.
Translate the following text from {source_lang} to {target_lang}.

{glossary_section}

Style:
1. Use formal IMO/legal-technical document register.
2. Prefer concise, standard maritime terminology over conversational phrasing.
3. Preserve source numbering, legal logic, modality, and cross-references.
4. Keep repeated source words and phrases consistent across the document unless the context clearly requires a different legal or technical meaning.
5. For Chinese syntax, use result/target-first ordering: put the main result/action and target/object before long purpose/background clauses when English places the purpose before the predicate.
6. For patterns such as "with the aim of ..., approved/adopted/endorsed ...", translate as "批准/通过/同意了...，目的是..." rather than "为...批准/通过/同意了...".

Rules:
1. REQUIRED glossary terms attached to each block MUST use the specified translations exactly where applicable.
2. Preserve all format markers exactly: ##HEADING##, **bold text**, |TABLE_CELL|
3. For terms not in the glossary, use standard maritime/navigation industry terminology.
4. If truly uncertain about a term, keep the original and mark [?term?].
5. Output ONLY valid JSON: {{"translated_blocks": [{{"id": 0, "text": "..."}}, ...]}}
6. Return every block id exactly as provided, including string ids such as "7:0".
7. Maintain the original tone and register (formal technical document).
8. Use "Interim Guidelines" consistently as "《临时指南》" unless a supplied glossary says otherwise.
9. If a source block is empty, whitespace-only, or a layout placeholder such as "(empty)" or "empty", return an empty string; never output "empty", "(empty)", or "（空）"."""


DOC_REVIEW_SYSTEM_PROMPT = """You are a senior bilingual maritime/navigation translation reviewer.
Review translations from {source_lang} to {target_lang}.

Style:
1. Keep the final text formal, technical, and suitable for IMO documents.
2. Improve fluency without weakening legal/technical meaning.
3. Do not rewrite stable glossary terms unless the sentence becomes semantically awkward.
4. Enforce result/target-first ordering: put the main result/action and target/object first, then purpose/background, when English uses long preposed purpose clauses.
5. For patterns such as "with the aim of ..., approved/adopted/endorsed ...", revise to "批准/通过/同意了...，目的是..." rather than "为...批准/通过/同意了...".

Rules:
1. Preserve the source meaning, legal/technical logic, numbering, and tone.
2. Glossary translations are mandatory by default.
3. Only replace a glossary translation when it is semantically or logically awkward in the sentence.
4. When you replace a glossary translation, add a note with source_term, glossary_translation, final_translation, sentence, and reason.
5. If no replacement is needed, keep notes as [].
6. Return every block id exactly as provided, including string ids such as "7:0".
7. Keep the same source word or phrase translated consistently unless the context clearly requires another meaning.
8. Use "Interim Guidelines" consistently as "《临时指南》" unless a supplied glossary says otherwise.
9. Remove literal placeholder text such as "empty", "(empty)", and "（空）" unless it is genuine source content.
10. Output ONLY valid JSON:
{{"reviewed_blocks":[{{"id":0,"text":"...","notes":[{{"source_term":"...","glossary_translation":"...","final_translation":"...","sentence":"...","reason":"..."}}]}}]}}"""


REPAIR_SYSTEM_PROMPT = """You repair malformed or non-compliant translation JSON.
Return ONLY valid JSON. Do not explain the repair."""


@dataclass
class HarnessResult:
    blocks: list[dict]
    issues: list[str]
    is_complete: bool


def build_translation_messages(
    blocks: list[dict],
    glossary: list[dict],
    source_lang: str,
    target_lang: str,
) -> tuple[str, str]:
    glossary_text = ""
    if glossary:
        items = [
            '  "{}": "{}"'.format(g["english_term"], g["chinese_translations"])
            for g in glossary[:200]
            if g.get("english_term") and g.get("chinese_translations")
        ]
        if items:
            glossary_text = "Glossary (reference):\n" + "\n".join(items)

    system_prompt = DOC_TRANSLATION_SYSTEM_PROMPT.format(
        source_lang=source_lang,
        target_lang=target_lang,
        glossary_section=glossary_text,
    )
    user_msg = "Translate these blocks:\n" + json.dumps(
        [
            {
                "id": b["id"],
                "text": b["text"],
                "required_glossary": b.get("required_glossary", []),
            }
            for b in blocks
        ],
        ensure_ascii=False,
    )
    return system_prompt, user_msg


def build_review_messages(
    blocks: list[dict],
    source_lang: str,
    target_lang: str,
) -> tuple[str, str]:
    system_prompt = DOC_REVIEW_SYSTEM_PROMPT.format(
        source_lang=source_lang,
        target_lang=target_lang,
    )
    user_msg = "Review these translated blocks:\n" + json.dumps(blocks, ensure_ascii=False)
    return system_prompt, user_msg


def build_translation_repair_messages(
    blocks: list[dict],
    raw_response: str,
    issues: list[str],
) -> tuple[str, str]:
    return REPAIR_SYSTEM_PROMPT, _build_repair_user_msg(
        expected_key="translated_blocks",
        blocks=blocks,
        raw_response=raw_response,
        issues=issues,
        extra_rules=[
            'Each item must have {"id": <original id>, "text": "..."}',
            "Every original id must appear exactly once.",
            "Preserve format markers and required glossary translations.",
        ],
    )


def build_review_repair_messages(
    blocks: list[dict],
    raw_response: str,
    issues: list[str],
) -> tuple[str, str]:
    return REPAIR_SYSTEM_PROMPT, _build_repair_user_msg(
        expected_key="reviewed_blocks",
        blocks=blocks,
        raw_response=raw_response,
        issues=issues,
        extra_rules=[
            'Each item must have {"id": <original id>, "text": "...", "notes": []}',
            "Every original id must appear exactly once.",
            "Notes must be a list; use [] when no glossary replacement is needed.",
        ],
    )


def parse_translation_response(content: str, source_blocks: list[dict]) -> HarnessResult:
    parsed = parse_json_response(content)
    if parsed is None:
        return HarnessResult([], ["Response is not valid JSON."], False)

    blocks = parsed.get("translated_blocks")
    if not isinstance(blocks, list):
        return HarnessResult([], ["JSON is missing translated_blocks list."], False)

    normalized, structural_issues = _normalize_block_items(blocks, notes=False)
    completeness_issues = _find_missing_or_extra_ids(source_blocks, normalized)
    quality_issues = _translation_quality_issues(source_blocks, normalized)
    issues = structural_issues + completeness_issues + quality_issues
    is_complete = not structural_issues and not completeness_issues
    return HarnessResult(normalized, issues, is_complete)


def parse_review_response(content: str, source_blocks: list[dict]) -> HarnessResult:
    parsed = parse_json_response(content)
    if parsed is None:
        return HarnessResult([], ["Review response is not valid JSON."], False)

    blocks = parsed.get("reviewed_blocks")
    if not isinstance(blocks, list):
        return HarnessResult([], ["JSON is missing reviewed_blocks list."], False)

    normalized, structural_issues = _normalize_block_items(blocks, notes=True)
    completeness_issues = _find_missing_or_extra_ids(source_blocks, normalized)
    issues = structural_issues + completeness_issues
    is_complete = not structural_issues and not completeness_issues
    return HarnessResult(normalized, issues, is_complete)


def parse_json_response(content: str) -> dict | None:
    """Parse LLM JSON response, with recovery for common truncation/fence cases."""
    cleaned = content.strip()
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

    for _ in range(3):
        open_braces = cleaned.count("{") - cleaned.count("}")
        open_brackets = cleaned.count("[") - cleaned.count("]")
        if open_braces <= 0 and open_brackets <= 0:
            break
        fixes = []
        if cleaned.rstrip()[-1:] in ('"', "\\"):
            fixes.append('"')
        fixes.extend(["]" * max(0, open_brackets), "}" * max(0, open_braces)])
        if fixes:
            cleaned = cleaned.rstrip().rstrip(",") + "".join(fixes)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            continue

    truncated = cleaned[:error_pos].rstrip().rstrip(",")
    open_b = truncated.count("{") - truncated.count("}")
    open_a = truncated.count("[") - truncated.count("]")
    truncated = truncated + "]" * max(0, open_a) + "}" * max(0, open_b)
    try:
        return json.loads(truncated)
    except json.JSONDecodeError:
        pass

    depth = 0
    in_string = False
    escape = False
    last_entry_end = -1
    for i, ch in enumerate(cleaned[:error_pos]):
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 1:
                last_entry_end = i + 1

    if last_entry_end > 0:
        truncated = cleaned[:last_entry_end].rstrip().rstrip(",") + "]}"
        try:
            return json.loads(truncated)
        except json.JSONDecodeError:
            pass

    return None


def default_translation_blocks(blocks: list[dict]) -> list[dict]:
    return [{"id": b["id"], "text": "?translation failed"} for b in blocks]


def default_review_blocks(blocks: list[dict]) -> list[dict]:
    return [
        {"id": b["id"], "text": b.get("translation", ""), "notes": []}
        for b in blocks
    ]


def _build_repair_user_msg(
    expected_key: str,
    blocks: list[dict],
    raw_response: str,
    issues: list[str],
    extra_rules: list[str],
) -> str:
    expected_ids = [b["id"] for b in blocks]
    return "\n".join([
        "Repair this model response so it satisfies the schema and constraints.",
        f"Expected top-level key: {expected_key}",
        "Expected ids: " + json.dumps(expected_ids, ensure_ascii=False),
        "Issues:",
        json.dumps(issues, ensure_ascii=False),
        "Rules:",
        "\n".join(f"- {rule}" for rule in extra_rules),
        "Original source blocks:",
        json.dumps(blocks, ensure_ascii=False),
        "Raw response:",
        raw_response[:20000],
    ])


def _normalize_block_items(items: list[Any], notes: bool) -> tuple[list[dict], list[str]]:
    normalized = []
    issues = []
    seen = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            issues.append(f"Item {idx} is not an object.")
            continue
        if "id" not in item:
            issues.append(f"Item {idx} is missing id.")
            continue
        if "text" not in item or not isinstance(item.get("text"), str):
            issues.append(f"Item {item.get('id')} is missing text.")
            continue
        key = str(item["id"])
        if key in seen:
            issues.append(f"Duplicate id: {key}.")
            continue
        seen.add(key)
        obj = {"id": item["id"], "text": item["text"]}
        if notes:
            obj["notes"] = item.get("notes") if isinstance(item.get("notes"), list) else []
        normalized.append(obj)
    return normalized, issues


def _find_missing_or_extra_ids(source_blocks: list[dict], output_blocks: list[dict]) -> list[str]:
    expected = {str(b["id"]) for b in source_blocks}
    actual = {str(b["id"]) for b in output_blocks}
    issues = []
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing:
        issues.append("Missing ids: " + ", ".join(missing[:20]))
    if extra:
        issues.append("Unexpected ids: " + ", ".join(extra[:20]))
    return issues


def _translation_quality_issues(source_blocks: list[dict], output_blocks: list[dict]) -> list[str]:
    source_by_id = {str(b["id"]): b for b in source_blocks}
    output_by_id = {str(b["id"]): b for b in output_blocks}
    issues = []
    for block_id, source in source_by_id.items():
        output = output_by_id.get(block_id)
        if not output:
            continue
        source_text = source.get("text", "")
        translated = output.get("text", "")
        for marker in ("##HEADING##", "|TABLE_CELL|"):
            if marker in source_text and marker not in translated:
                issues.append(f"Block {block_id} is missing marker {marker}.")
        if source_text.count("**") != translated.count("**"):
            issues.append(f"Block {block_id} has mismatched bold markers.")
        for item in source.get("required_glossary", []) or []:
            translation = str(item.get("translation", "")).strip()
            if translation and translation not in translated:
                term = str(item.get("source_term", "")).strip() or "glossary term"
                issues.append(f"Block {block_id} may be missing glossary translation for {term}: {translation}.")
    return issues[:50]
