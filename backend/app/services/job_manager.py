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


async def process_job(job_id: int, file_path: Path, file_type: str,
                      source_lang: str, target_lang: str,
                      glossary_sources: list[str], output_formats: list[str]):
    """Run full translation pipeline for a job. Updates DB as it progresses."""
    conn = get_connection()
    try:
        update_job_status(conn, job_id, "parsing", progress=0.1)

        if file_type == "pdf":
            blocks, formulas, images = parse_pdf(file_path)
        else:
            blocks = parse_docx(file_path)
            formulas, images = [], []

        update_job_status(conn, job_id, "translating", progress=0.2)
        high_conf, low_conf = load_glossary(glossary_sources)
        all_matches = []
        for block in blocks:
            if block.block_type == "formula":
                continue
            new_text, matches = match_and_replace(block.text, high_conf)
            block.text = new_text
            all_matches.extend(matches)

        translatable = [b for b in blocks if b.block_type != "formula"]
        chunks = chunk_blocks(translatable, max_tokens=4000)

        config = LLMConfig.from_env()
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

        for chunk_results in all_results:
            for item in chunk_results:
                translated[item["id"]] = item.get("text", "")

        total_tokens = sum(len(b.text) for b in blocks) * 2

        update_job_status(conn, job_id, "assembling", progress=0.85)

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
                build_translated_docx(file_path, translated, Path(original_output))
            if bilingual_output:
                build_bilingual_docx(blocks, translated, Path(bilingual_output))
        else:
            if original_output:
                build_translated_pdf(file_path, translated, Path(original_output), formulas)
            if bilingual_output:
                tmp_translated = str(job_dir / "_tmp_translated.pdf")
                build_translated_pdf(file_path, translated, Path(tmp_translated), formulas)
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

    except Exception as e:
        logger.exception(f"Job {job_id} failed")
        update_job_status(conn, job_id, "failed", progress=0.0, error=str(e))
    finally:
        conn.close()


def create_job_from_upload(filepath: str, original_filename: str, file_type: str,
                           file_size: int, source_lang: str, target_lang: str,
                           glossary_sources: list[str], output_formats: list[str]) -> int:
    """Create job record and move file to uploads dir."""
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
