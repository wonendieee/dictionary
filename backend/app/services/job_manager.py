import json
import asyncio
import logging
from pathlib import Path

import httpx

from app.database import (
    get_connection, create_job, get_job, update_job_status, update_job_outputs,
    save_term_matches, delete_job,
)
from app.services.llm_client import LLMConfig, translate_blocks
from app.services.term_matcher import load_glossary, match_and_replace
from app.services.chunker import chunk_blocks, TextBlock
from app.services.docx_parser import parse_docx, get_docx_page_count
from app.services.docx_rebuilder import build_translated_docx, build_bilingual_docx
from app.services.pdf_parser import parse_pdf, is_small_file
from app.services.pdf_rebuilder import build_translated_pdf, build_bilingual_pdf

logger = logging.getLogger(__name__)

UPLOAD_DIR = Path(__file__).resolve().parent.parent.parent.parent / "data" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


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
        else:
            blocks = parse_docx(dest)
            formulas, images = [], []

        page_count = max(b.page for b in blocks) + 1 if blocks else 1
        _append_log(conn, job_id, f"Extracted {len(blocks)} text blocks from {page_count} pages")

        parsed_json = json.dumps(
            [{"id": b.id, "text": b.text, "page": b.page, "type": b.block_type} for b in blocks],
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
        else:
            blocks = parse_docx(file_path)
            formulas, images = [], []
        _append_log(conn, job_id, f"Parsed {len(blocks)} blocks")

        update_job_status(conn, job_id, "translating", progress=0.2)
        high_conf, low_conf = load_glossary(glossary_sources)
        _append_log(conn, job_id, f"Loaded glossary: {len(high_conf)} high-confidence + {len(low_conf)} low-confidence terms")

        all_matches = []
        for block in blocks:
            if block.block_type == "formula":
                continue
            new_text, matches = match_and_replace(block.text, high_conf)
            block.text = new_text
            all_matches.extend(matches)
        _append_log(conn, job_id, f"Term matching: {len(all_matches)} replacements")

        translatable = [b for b in blocks if b.block_type != "formula"]
        chunks = chunk_blocks(translatable, max_tokens=2000)
        _append_log(conn, job_id, f"Split into {len(chunks)} chunks for LLM translation")

        config = LLMConfig.from_env()
        _append_log(conn, job_id, f"LLM: {config.provider}/{config.model}")

        translated: dict[int, str] = {}
        total_tokens = 0
        concurrency = 5 if len(chunks) > 1 else 1
        semaphore = asyncio.Semaphore(concurrency)

        async with httpx.AsyncClient() as client:
            async def translate_chunk(chunk):
                result = await translate_blocks(
                    client, config,
                    [{"id": b.id, "text": b.text} for b in chunk.blocks],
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

        for chunk_results in all_results:
            for item in chunk_results:
                translated[item["id"]] = item.get("text", "")

        total_tokens = sum(len(b.text) for b in blocks) * 2
        _append_log(conn, job_id, f"Translation complete, ~{total_tokens} tokens used")

        update_job_status(conn, job_id, "assembling", progress=0.85)
        _append_log(conn, job_id, "Assembling output files...")

        job_dir = UPLOAD_DIR / str(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        original_output = None
        bilingual_output = None
        if "original" in output_formats:
            original_output = str(job_dir / f"translated.{file_type}")
        if "bilingual" in output_formats:
            bilingual_output = str(job_dir / "bilingual.docx")

        if file_type == "docx":
            if original_output:
                build_translated_docx(file_path, translated, Path(original_output), translation_font)
            if bilingual_output:
                build_bilingual_docx(blocks, translated, Path(bilingual_output), translation_font)
        else:
            if original_output:
                build_translated_pdf(file_path, translated, Path(original_output), formulas, translation_font)
            if bilingual_output:
                tmp_translated = str(job_dir / "_tmp_translated.pdf")
                build_translated_pdf(file_path, translated, Path(tmp_translated), formulas, translation_font)
                build_bilingual_pdf(file_path, Path(tmp_translated), Path(bilingual_output))

        parsed_json = json.dumps(
            [{"id": b.id, "text": b.text, "page": b.page, "type": b.block_type} for b in blocks],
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
                          parsed_json, term_map_json, len(all_matches), total_tokens)
        update_job_status(conn, job_id, "completed", progress=1.0)
        _append_log(conn, job_id, "Done!")

    except Exception as e:
        logger.exception(f"Job {job_id} failed")
        _append_log(conn, job_id, f"ERROR: {e}")
        update_job_status(conn, job_id, "failed", progress=0.0, error=str(e))
    finally:
        conn.close()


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
