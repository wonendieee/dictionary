import json
import asyncio
import logging
import re
import shutil
from pathlib import Path

import httpx

from app.database import (
    get_connection, create_job, get_job, update_job_status, update_job_outputs,
    save_term_matches, delete_job,
)
from app.services.llm_client import LLMConfig, translate_blocks, review_translation_blocks
from app.services.term_matcher import load_glossary, build_glossary_matcher, find_matches
from app.services.chunker import chunk_blocks, estimate_tokens, TextBlock
from app.services.docx_parser import parse_docx, get_docx_page_count
from app.services.docx_rebuilder import build_translated_docx, build_bilingual_docx
from app.services.pdf_parser import NON_TRANSLATABLE_BLOCK_TYPES, parse_pdf, is_small_file
from app.services.pdf_rebuilder import build_translated_pdf, build_bilingual_pdf
from app.services.pdfmath_adapter import translate_pdf_with_pdfmath
from app.services.text_parser import parse_text, build_translated_text

logger = logging.getLogger(__name__)

from app.paths import get_project_root

UPLOAD_DIR = get_project_root() / "data" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_UNIT_CHARS = 6000
MAX_CHUNK_TOKENS = 2000
EMPTY_PLACEHOLDER_RE = re.compile(r"^[\s()（）]*empty[\s()（）]*$", re.IGNORECASE)
PAREN_ONLY_RE = re.compile(r"^[\s()（）]+$")
CHINESE_EMPTY_PLACEHOLDERS = {"空", "(空)", "（空）"}


def _append_log(conn, job_id: int, msg: str):
    """Append a message to the job's progress log."""
    conn.execute(
        "UPDATE translation_jobs SET progress_log = COALESCE(progress_log,'') || ? WHERE id=?",
        (msg + "\n", job_id)
    )
    conn.commit()


def upload_and_parse(filepath: str, original_filename: str, file_type: str,
                     file_size: int) -> tuple[int, str, int]:
    """Upload file, create job, parse and return (job_id, preview_text, page_count)."""
    import shutil
    conn = get_connection()
    try:
        job_id = create_job(conn, original_filename, file_type, file_size,
                          "en", "zh", "[]", '["original","bilingual"]')
        job_dir = UPLOAD_DIR / str(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        dest = job_dir / original_filename
        shutil.move(filepath, str(dest))

        update_job_status(conn, job_id, "parsing", progress=0.05)
        _append_log(conn, job_id, f"Parsing {file_type.upper()} file: {original_filename}")

        if file_type == "pdf":
            blocks, formulas, images = parse_pdf(dest)
        elif file_type == "txt":
            blocks = parse_text(dest)
            formulas, images = [], []
        else:
            blocks = parse_docx(dest)
            formulas, images = [], []

        page_count = max(b.page for b in blocks) + 1 if blocks else 1
        _append_log(conn, job_id, f"Extracted {len(blocks)} text blocks from {page_count} pages")

        parsed_json = json.dumps(
            [
                {"id": b.id, "text": b.text, "page": b.page, "type": b.block_type, "bbox": b.bbox}
                for b in blocks
            ],
            ensure_ascii=False
        )
        conn.execute(
            "UPDATE translation_jobs SET parsed_text=?, status='pending', progress=0.1 WHERE id=?",
            (parsed_json, job_id)
        )
        conn.commit()

        # Build preview
        lines = []
        chars = 0
        for b in blocks:
            t = b.text
            if chars + len(t) > 5000:
                lines.append(t[:5000 - chars] + "...")
                break
            lines.append(t)
            chars += len(t) + 1
        preview_text = "\n\n".join(lines)

        return job_id, preview_text, page_count
    finally:
        conn.close()


async def process_job(job_id: int, file_path: Path, file_type: str,
                      source_lang: str, target_lang: str,
                      glossary_sources: list[str], output_formats: list[str],
                      translation_font: str = "china-s"):
    """Run full translation pipeline for a job. Updates DB as it progresses."""
    conn = get_connection()
    try:
        _append_log(conn, job_id, "Starting translation pipeline")

        update_job_status(conn, job_id, "parsing", progress=0.1)
        if file_type == "pdf":
            blocks, formulas, images = parse_pdf(file_path)
        elif file_type == "txt":
            blocks = parse_text(file_path)
            formulas, images = [], []
        else:
            blocks = parse_docx(file_path)
            formulas, images = [], []
        _append_log(conn, job_id, f"Parsed {len(blocks)} blocks")

        update_job_status(conn, job_id, "translating", progress=0.2)
        high_conf, low_conf = load_glossary(glossary_sources)
        _append_log(conn, job_id, f"Loaded glossary: {len(high_conf)} high-confidence + {len(low_conf)} low-confidence terms")

        matcher = build_glossary_matcher(high_conf)
        units = []
        all_matches = []
        unit_matches: dict[str, list] = {}
        for block in blocks:
            if block.block_type in NON_TRANSLATABLE_BLOCK_TYPES:
                continue
            for unit in _split_block_for_translation(block):
                matches = find_matches(unit["text"], matcher)
                unit["required_glossary"] = _matches_to_glossary(matches)
                units.append(unit)
                unit_matches[str(unit["id"])] = matches
                all_matches.extend(matches)
        _append_log(conn, job_id, f"Term matching: {len(all_matches)} exact matches")

        config = LLMConfig.from_env()
        _append_log(conn, job_id, f"LLM: {config.provider}/{config.model}")

        if file_type == "pdf":
            _append_log(conn, job_id, "Using PDFMathTranslate layout-preserving PDF engine")
            update_job_status(conn, job_id, "translating", progress=0.35)
            mono_pdf, dual_pdf = await asyncio.to_thread(
                translate_pdf_with_pdfmath,
                file_path,
                UPLOAD_DIR / str(job_id),
                source_lang,
                target_lang,
                config,
                [
                    {"term": m.term, "translation": m.translation}
                    for m in all_matches
                ],
            )

            job_dir = UPLOAD_DIR / str(job_id)
            original_output = None
            bilingual_output = None
            if "original" in output_formats:
                original_output = str(job_dir / "translated.pdf")
                if Path(original_output).resolve() != mono_pdf.resolve():
                    shutil.copyfile(mono_pdf, original_output)
            if "bilingual" in output_formats:
                bilingual_output = str(job_dir / "bilingual.pdf")
                if Path(bilingual_output).resolve() != dual_pdf.resolve():
                    shutil.copyfile(dual_pdf, bilingual_output)

            parsed_json = json.dumps(
                [
                    {"id": b.id, "text": b.text, "page": b.page, "type": b.block_type, "bbox": b.bbox}
                    for b in blocks
                ],
                ensure_ascii=False
            )
            term_map_json = json.dumps(
                [{"term": m.term, "translation": m.translation, "confidence": m.confidence,
                  "match_type": m.match_type, "count": m.count} for m in all_matches],
                ensure_ascii=False
            )
            save_term_matches(conn, job_id, [
                {"term": m.term, "translation": m.translation, "confidence": m.confidence,
                 "match_type": m.match_type, "count": m.count}
                for m in all_matches
            ])
            update_job_outputs(
                conn, job_id, original_output, bilingual_output,
                parsed_json, term_map_json, len(all_matches),
                sum(estimate_tokens(b.text) for b in blocks) * 2,
                json.dumps([{
                    "source_term": "PDFMathTranslate",
                    "glossary_translation": "",
                    "final_translation": "",
                    "sentence": "",
                    "reason": "PDF 文件使用 PDFMathTranslate/pdf2zh 版式保留引擎生成；该引擎不返回逐句术语替换审校日志。",
                }], ensure_ascii=False),
            )
            update_job_status(conn, job_id, "completed", progress=1.0)
            _append_log(conn, job_id, "Done!")
            return

        chunk_blocks_for_llm = [
            TextBlock(id=u["id"], text=u["text"], page=u.get("page", 0), block_type=u.get("block_type", "paragraph"))
            for u in units
        ]
        chunks = chunk_blocks(chunk_blocks_for_llm, max_tokens=MAX_CHUNK_TOKENS)
        _append_log(conn, job_id, f"Split into {len(chunks)} chunks for LLM translation")

        total_tokens = 0
        concurrency = 5 if len(chunks) > 1 else 1
        semaphore = asyncio.Semaphore(concurrency)

        async with httpx.AsyncClient() as client:
            async def translate_chunk(chunk):
                by_id = {str(u["id"]): u for u in units}
                result = await translate_blocks(
                    client, config,
                    [
                        {
                            "id": b.id,
                            "text": b.text,
                            "required_glossary": by_id.get(str(b.id), {}).get("required_glossary", []),
                        }
                        for b in chunk.blocks
                    ],
                    low_conf, source_lang, target_lang,
                    semaphore,
                )
                return result

            tasks = [translate_chunk(c) for c in chunks]
            all_results = []
            batch_size = concurrency
            for i in range(0, len(tasks), batch_size):
                batch = tasks[i:i + batch_size]
                batch_results = await asyncio.gather(*batch)
                all_results.extend(batch_results)
                progress = 0.2 + 0.6 * min(i + batch_size, len(tasks)) / len(tasks)
                update_job_status(conn, job_id, "translating", progress=progress)
                done = min(i + batch_size, len(tasks))
                _append_log(conn, job_id, f"Translated chunk {done}/{len(tasks)}")

        translated_units: dict[str, str] = {}
        for chunk_results in all_results:
            for item in chunk_results:
                if "id" not in item:
                    continue
                translated_units[str(item["id"])] = item.get("text", "")

        expected_ids = {str(u["id"]) for u in units}
        missing_ids = expected_ids - set(translated_units)
        failed_ids = {
            uid for uid, text in translated_units.items()
            if isinstance(text, str) and text.strip().startswith("?translation failed")
        }
        if missing_ids or failed_ids:
            raise RuntimeError(
                f"LLM translation incomplete: {len(missing_ids)} missing blocks, "
                f"{len(failed_ids)} failed blocks"
            )

        total_tokens = sum(estimate_tokens(u["text"]) for u in units) * 2
        _append_log(conn, job_id, f"Translation complete, ~{total_tokens} tokens used")

        update_job_status(conn, job_id, "translating", progress=0.82)
        _append_log(conn, job_id, "Reviewing semantic fluency and glossary fit...")
        async with httpx.AsyncClient() as review_client:
            reviewed_units, quality_notes = await _review_units(
                units, translated_units, unit_matches, review_client, config,
                source_lang, target_lang, semaphore
            )
        translated = _merge_reviewed_units(units, reviewed_units)
        translated = {
            block_id: _strip_empty_placeholder_text(text)
            for block_id, text in translated.items()
        }
        _append_log(conn, job_id, f"Quality review complete: {len(quality_notes)} glossary notes")

        update_job_status(conn, job_id, "assembling", progress=0.85)
        _append_log(conn, job_id, "Assembling output files...")

        job_dir = UPLOAD_DIR / str(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        original_output = None
        bilingual_output = None
        if "original" in output_formats:
            original_output = str(job_dir / ("translated.txt" if file_type == "txt" else f"translated.{file_type}"))
        if "bilingual" in output_formats:
            bilingual_output = str(job_dir / ("bilingual.pdf" if file_type == "pdf" else "bilingual.docx"))

        if file_type == "docx":
            if original_output:
                build_translated_docx(file_path, translated, Path(original_output), translation_font)
            if bilingual_output:
                build_bilingual_docx(blocks, translated, Path(bilingual_output), translation_font)
        elif file_type == "txt":
            if original_output:
                build_translated_text(blocks, translated, Path(original_output))
            if bilingual_output:
                build_bilingual_docx(blocks, translated, Path(bilingual_output), translation_font)
        else:
            if original_output:
                build_translated_pdf(file_path, translated, Path(original_output), formulas, translation_font, blocks)
            if bilingual_output:
                tmp_translated = str(job_dir / "_tmp_translated.pdf")
                build_translated_pdf(file_path, translated, Path(tmp_translated), formulas, translation_font, blocks)
                build_bilingual_pdf(file_path, Path(tmp_translated), Path(bilingual_output))

        parsed_json = json.dumps(
            [
                {"id": b.id, "text": b.text, "page": b.page, "type": b.block_type, "bbox": b.bbox}
                for b in blocks
            ],
            ensure_ascii=False
        )
        term_map_json = json.dumps(
            [{"term": m.term, "translation": m.translation, "confidence": m.confidence,
              "match_type": m.match_type, "count": m.count} for m in all_matches],
            ensure_ascii=False
        )

        save_term_matches(conn, job_id, [
            {"term": m.term, "translation": m.translation, "confidence": m.confidence,
             "match_type": m.match_type, "count": m.count}
            for m in all_matches
        ])
        update_job_outputs(conn, job_id, original_output, bilingual_output,
                          parsed_json, term_map_json, len(all_matches), total_tokens,
                          json.dumps(quality_notes, ensure_ascii=False))
        update_job_status(conn, job_id, "completed", progress=1.0)
        _append_log(conn, job_id, "Done!")

    except Exception as e:
        logger.exception(f"Job {job_id} failed")
        _append_log(conn, job_id, f"ERROR: {e}")
        update_job_status(conn, job_id, "failed", progress=0.0, error=str(e))
    finally:
        conn.close()


def _split_block_for_translation(block: TextBlock) -> list[dict]:
    parts = _split_text(block.text, MAX_UNIT_CHARS)
    if len(parts) == 1:
        return [{
            "id": str(block.id),
            "parent_id": block.id,
            "part": 0,
            "text": parts[0],
            "page": block.page,
            "block_type": block.block_type,
        }]
    return [
        {
            "id": f"{block.id}:{idx}",
            "parent_id": block.id,
            "part": idx,
            "text": part,
            "page": block.page,
            "block_type": block.block_type,
        }
        for idx, part in enumerate(parts)
    ]


def _split_text(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]

    parts = []
    current = ""
    paragraphs = text.splitlines(keepends=True)
    for para in paragraphs:
        if len(para) > max_chars:
            if current.strip():
                parts.append(current)
                current = ""
            for i in range(0, len(para), max_chars):
                parts.append(para[i:i + max_chars])
            continue
        if len(current) + len(para) > max_chars and current.strip():
            parts.append(current)
            current = para
        else:
            current += para
    if current.strip():
        parts.append(current)
    return parts or [text]


def _matches_to_glossary(matches: list) -> list[dict]:
    seen = set()
    items = []
    for match in matches:
        key = (match.term.lower(), match.translation)
        if key in seen:
            continue
        seen.add(key)
        items.append({
            "source_term": match.term,
            "translation": match.translation,
        })
    return items


async def _review_units(
    units: list[dict],
    translated_units: dict[str, str],
    unit_matches: dict[str, list],
    client: httpx.AsyncClient,
    config: LLMConfig,
    source_lang: str,
    target_lang: str,
    semaphore: asyncio.Semaphore,
) -> tuple[dict[str, str], list[dict]]:
    review_inputs = []
    for unit in units:
        unit_id = str(unit["id"])
        review_inputs.append({
            "id": unit_id,
            "source": unit["text"],
            "translation": translated_units[unit_id],
            "required_glossary": unit.get("required_glossary", []),
        })

    review_blocks = [
        TextBlock(id=item["id"], text=item["source"], page=0, block_type="paragraph")
        for item in review_inputs
    ]
    chunks = chunk_blocks(review_blocks, max_tokens=MAX_CHUNK_TOKENS)
    by_id = {str(item["id"]): item for item in review_inputs}

    reviewed_units: dict[str, str] = {}
    quality_notes: list[dict] = []
    for chunk in chunks:
        payload = [by_id[str(block.id)] for block in chunk.blocks]
        results = await review_translation_blocks(
            client, config, payload, source_lang, target_lang, semaphore
        )
        for result in results:
            if "id" not in result:
                continue
            unit_id = str(result["id"])
            reviewed_units[unit_id] = result.get("text", translated_units.get(unit_id, ""))
            for note in result.get("notes") or []:
                if not isinstance(note, dict):
                    continue
                note["unit_id"] = unit_id
                note["block_id"] = by_id.get(unit_id, {}).get("id", unit_id).split(":", 1)[0]
                quality_notes.append(note)

    for unit in units:
        unit_id = str(unit["id"])
        reviewed_units.setdefault(unit_id, translated_units[unit_id])
        _append_missing_glossary_notes(
            unit_id, reviewed_units[unit_id], unit_matches.get(unit_id, []), quality_notes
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
        quality_notes.append({
            "unit_id": unit_id,
            "block_id": unit_id.split(":", 1)[0],
            "source_term": match.term,
            "glossary_translation": match.translation,
            "final_translation": "",
            "sentence": _shorten(text, 180),
            "reason": "译文未直接包含词汇表译法；请人工复核是否为上下文审校替换。",
        })


def _merge_reviewed_units(units: list[dict], reviewed_units: dict[str, str]) -> dict[int, str]:
    grouped: dict[int, list[tuple[int, str]]] = {}
    for unit in units:
        parent_id = int(unit["parent_id"])
        grouped.setdefault(parent_id, []).append((
            int(unit["part"]),
            reviewed_units.get(str(unit["id"]), ""),
        ))
    return {
        parent_id: "".join(text for _, text in sorted(parts))
        for parent_id, parts in grouped.items()
    }


def _shorten(text: str, max_len: int) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= max_len:
        return compact
    return compact[:max_len - 3] + "..."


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


def create_job_from_upload(filepath: str, original_filename: str, file_type: str,
                           file_size: int, source_lang: str, target_lang: str,
                           glossary_sources: list[str], output_formats: list[str]) -> int:
    """Create job record and move file to uploads dir. (Kept for backward compat.)"""
    import shutil
    conn = get_connection()
    try:
        glossary_json = json.dumps(glossary_sources)
        output_json = json.dumps(output_formats)
        job_id = create_job(conn, original_filename, file_type, file_size,
                           source_lang, target_lang, glossary_json, output_json)
        job_dir = UPLOAD_DIR / str(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        dest = job_dir / original_filename
        shutil.move(filepath, str(dest))
        return job_id
    finally:
        conn.close()


def cleanup_old_jobs(max_age_days: int = 7):
    """Delete jobs and output files older than max_age_days."""
    import shutil
    conn = get_connection()
    try:
        old_jobs = conn.execute(
            "SELECT id FROM translation_jobs WHERE created_at < datetime('now', ?)",
            (f'-{max_age_days} days',)
        ).fetchall()
        for job in old_jobs:
            job_dir = UPLOAD_DIR / str(job["id"])
            if job_dir.exists():
                shutil.rmtree(str(job_dir))
            delete_job(conn, job["id"])
    finally:
        conn.close()
