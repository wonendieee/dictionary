import json
import logging
from pathlib import Path

from app.database import (
    complete_translation_job, get_connection, create_job, get_job,
    update_job_status, update_job_outputs, update_job_progress,
    save_term_matches, delete_job,
)
from app.services.block_translation import translate_units
from app.services.llm_client import LLMConfig
from app.services.term_matcher import load_glossary, build_glossary_matcher, find_matches
from app.services.chunker import TextBlock
from app.services.docx_parser import parse_docx, get_docx_page_count
from app.services.docx_rebuilder import build_translated_docx, build_bilingual_docx
from app.services.pdf_parser import NON_TRANSLATABLE_BLOCK_TYPES, parse_pdf, is_small_file
from app.services.pdf_rebuilder import build_translated_pdf, build_bilingual_pdf
from app.services.pdf_translation_pipeline import run_pdf_translation_pipeline
from app.services.text_parser import parse_text, build_translated_text

logger = logging.getLogger(__name__)

from app.paths import get_project_root

UPLOAD_DIR = get_project_root() / "data" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_UNIT_CHARS = 6000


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

        if file_type == "pdf":
            update_job_progress(
                conn,
                job_id,
                status="parsing",
                stage="parsing",
                current=0,
                total=3,
                message="Parsing document",
            )
        else:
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
        if file_type == "pdf":
            update_job_progress(
                conn,
                job_id,
                status="parsing",
                stage="parsing",
                current=1,
                total=3,
                message=f"Parsed {len(blocks)} blocks",
            )

        if file_type != "pdf":
            update_job_status(conn, job_id, "translating", progress=0.2)
        high_conf, low_conf = load_glossary(glossary_sources)
        _append_log(conn, job_id, f"Loaded glossary: {len(high_conf)} high-confidence + {len(low_conf)} low-confidence terms")
        if file_type == "pdf":
            update_job_progress(
                conn,
                job_id,
                status="parsing",
                stage="parsing",
                current=2,
                total=3,
                message="Glossary loaded",
            )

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
        if file_type == "pdf":
            update_job_progress(
                conn,
                job_id,
                status="translating",
                stage="parsing",
                current=3,
                total=3,
                message=f"Matched {len(all_matches)} glossary terms",
            )

        config = LLMConfig.from_env()
        _append_log(conn, job_id, f"LLM: {config.provider}/{config.model}")

        if file_type == "pdf":
            _append_log(conn, job_id, "Using PDFMathTranslate layout-preserving PDF engine")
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

            def persist_pdf_progress(
                stage: str,
                current: int,
                total: int,
                message: str,
                fallback_used: bool,
            ):
                progress_conn = get_connection()
                try:
                    update_job_progress(
                        progress_conn,
                        job_id,
                        status="translating",
                        stage=stage,
                        current=current,
                        total=total,
                        message=message,
                        fallback_used=fallback_used,
                        allow_retry_update=fallback_used,
                    )
                    _append_log(progress_conn, job_id, message)
                finally:
                    progress_conn.close()

            pdf_result = await run_pdf_translation_pipeline(
                file_path,
                UPLOAD_DIR / str(job_id),
                blocks,
                formulas,
                units,
                unit_matches,
                low_conf,
                config,
                source_lang,
                target_lang,
                output_formats,
                translation_font,
                persist_pdf_progress,
            )
            complete_translation_job(
                conn,
                job_id,
                original_path=(
                    str(pdf_result.original_output)
                    if pdf_result.original_output
                    else None
                ),
                bilingual_path=(
                    str(pdf_result.bilingual_output)
                    if pdf_result.bilingual_output
                    else None
                ),
                parsed_text=parsed_json,
                term_map_used=term_map_json,
                terms_matched=len(all_matches),
                tokens_used=pdf_result.token_count,
                quality_notes=json.dumps(
                    pdf_result.quality_notes, ensure_ascii=False
                ),
                validation_result=pdf_result.validation.to_json(),
                fallback_used=pdf_result.fallback_used,
            )
            _append_log(conn, job_id, "Done!")
            return

        def report_block_progress(current: int, total: int):
            update_job_progress(
                conn,
                job_id,
                status="translating",
                stage="fallback_translation",
                current=current,
                total=total,
                message=f"Translated block chunk {current}/{total}",
            )
            _append_log(conn, job_id, f"Translated chunk {current}/{total}")

        block_result = await translate_units(
            units,
            unit_matches,
            low_conf,
            config,
            source_lang,
            target_lang,
            report_block_progress,
        )
        translated = block_result.translated
        quality_notes = block_result.quality_notes
        total_tokens = block_result.token_count
        _append_log(conn, job_id, f"Translation complete, ~{total_tokens} tokens used")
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
        update_job_status(conn, job_id, "failed", error=str(e))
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
