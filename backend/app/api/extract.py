"""API endpoints for LLM-based professional term extraction from uploaded document batches."""
import os
import json
import asyncio
import tempfile
import uuid
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse, StreamingResponse
import httpx

from app.database import (
    get_connection,
    create_extraction_job,
    get_extraction_job,
    update_extraction_job,
    save_extraction_terms,
    get_extraction_terms,
    get_extraction_jobs_list,
    delete_extraction_job,
)
from app.services.term_extractor import (
    extract_terms_from_blocks,
    aggregate_term_frequencies,
)
from app.services.llm_client import LLMConfig

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/extract", tags=["extract"])

ALLOWED_EXTENSIONS = {".pdf", ".docx"}
MAGIC_BYTES = {b"%PDF": "pdf", b"PK\x03\x04": "docx"}
MAX_FILE_SIZE = 100 * 1024 * 1024
from app.paths import get_project_root

UPLOAD_DIR = get_project_root() / "data" / "extractions"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def _validate_file(filename: str, content: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, f"Unsupported file type: {ext}")
    for magic, ftype in MAGIC_BYTES.items():
        if content.startswith(magic):
            return ftype
    raise HTTPException(400, "File content does not match extension")


def _parse_file_content(filepath: str, file_type: str) -> list[dict]:
    """Parse a file and return text blocks."""
    from app.services.pdf_parser import parse_pdf
    from app.services.docx_parser import parse_docx

    if file_type == "pdf":
        blocks, _, _ = parse_pdf(Path(filepath))
    else:
        blocks = parse_docx(Path(filepath))
    return [{"id": b.id, "text": b.text, "page": b.page} for b in blocks]


def _append_log(conn, job_id: int, msg: str):
    conn.execute(
        "UPDATE extraction_jobs SET progress_log = COALESCE(progress_log,'') || ? WHERE id=?",
        (msg + "\n", job_id),
    )
    conn.commit()


@router.post("/upload")
async def upload_files(files: list[UploadFile] = File(...)):
    """Upload multiple files, parse them, create extraction job. Returns job_id + preview."""
    if not files:
        raise HTTPException(400, "No files uploaded")

    file_infos = []
    all_blocks = []
    total_size = 0

    for f in files:
        content = await f.read()
        if len(content) > MAX_FILE_SIZE:
            raise HTTPException(400, f"{f.filename} exceeds 100MB limit")
        total_size += len(content)

        file_type = _validate_file(f.filename or "unknown", content)
        tmp_path = Path(tempfile.gettempdir()) / f"{uuid.uuid4().hex}_{f.filename}"
        tmp_path.write_bytes(content)

        try:
            blocks = _parse_file_content(str(tmp_path), file_type)
        finally:
            tmp_path.unlink(missing_ok=True)

        file_infos.append({"filename": f.filename, "file_type": file_type,
                          "size": len(content), "block_count": len(blocks)})
        all_blocks.append(blocks)

    conn = get_connection()
    try:
        # Flatten blocks with document index
        flat_blocks = []
        doc_index = []
        for doc_id, blocks in enumerate(all_blocks):
            for b in blocks:
                flat_blocks.append({"id": len(flat_blocks), "text": b["text"],
                                    "page": b.get("page", 0), "doc_id": doc_id})
            doc_index.extend([doc_id] * len(blocks))

        job_id = create_extraction_job(conn, file_infos, total_size)
        _append_log(conn, job_id, f"Uploaded {len(files)} files, {len(flat_blocks)} text blocks")

        # Store parsed text as JSON
        conn.execute(
            "UPDATE extraction_jobs SET parsed_text=? WHERE id=?",
            (json.dumps(flat_blocks, ensure_ascii=False), job_id),
        )
        conn.commit()

        # Build preview
        preview_lines = []
        chars = 0
        for b in flat_blocks:
            t = b["text"]
            if chars + len(t) > 5000:
                preview_lines.append(t[:5000 - chars] + "...")
                break
            preview_lines.append(t)
            chars += len(t) + 1

        return {
            "job_id": job_id,
            "file_count": len(files),
            "file_infos": file_infos,
            "total_blocks": len(flat_blocks),
            "total_size_bytes": total_size,
            "status": "pending",
            "text_preview": "\n\n".join(preview_lines),
        }
    except Exception as e:
        logger.exception("Upload failed")
        raise HTTPException(500, str(e))
    finally:
        conn.close()


@router.post("/{job_id}/start")
async def start_extraction(job_id: int):
    """Start LLM term extraction on a previously uploaded batch."""
    conn = get_connection()
    try:
        job = get_extraction_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] not in ("pending", "failed"):
            raise HTTPException(400, f"Job already in {job['status']} state")

        update_extraction_job(conn, job_id, "extracting", progress=0.05)
        _append_log(conn, job_id, "Starting LLM term extraction...")

        parsed = json.loads(job["parsed_text"] or "[]")
        asyncio.create_task(_run_extraction(job_id, parsed))
        return {"job_id": job_id, "status": "extracting", "progress": 0.05}
    finally:
        conn.close()


async def _run_extraction(job_id: int, blocks: list[dict]):
    """Run LLM extraction pipeline in background."""
    conn = get_connection()
    try:
        config = LLMConfig.from_env()
        _append_log(conn, job_id, f"LLM: {config.provider}/{config.model}")

        # Group blocks by document
        docs: dict[int, list[dict]] = {}
        for b in blocks:
            doc_id = b.get("doc_id", 0)
            docs.setdefault(doc_id, []).append(b)

        _append_log(conn, job_id, f"Processing {len(docs)} documents, {len(blocks)} blocks")

        concurrency = 3
        semaphore = asyncio.Semaphore(concurrency)
        all_terms: list[list[dict]] = []
        doc_index: list[int] = []
        doc_texts: list[str] = []

        async with httpx.AsyncClient() as client:
            tasks = []
            for doc_id, doc_blocks in docs.items():
                doc_text = "\n\n".join(b.get("text", "") for b in doc_blocks)
                doc_texts.append(doc_text)
                tasks.append((doc_id, extract_terms_from_blocks(
                    client, config, doc_blocks, semaphore
                )))
                doc_index.append(doc_id)

            total = len(tasks)
            raw_llm_term_count = 0
            for i, (doc_id, task) in enumerate(tasks):
                try:
                    terms = await task
                    all_terms.append(terms)
                    raw_llm_term_count += len(terms)
                except Exception as e:
                    logger.warning(f"Doc {doc_id} extraction failed: {e}")
                    all_terms.append([])

                progress = 0.05 + 0.70 * (i + 1) / total
                update_extraction_job(conn, job_id, "extracting", progress=progress)
                _append_log(conn, job_id, f"Extracted doc {i+1}/{total}: {len(terms)} raw LLM terms")

        _append_log(conn, job_id, f"LLM returned {raw_llm_term_count} raw candidate terms total")

        update_extraction_job(conn, job_id, "aggregating", progress=0.80)
        _append_log(conn, job_id, "Post-filtering: stopwords, length, word-count, frequency...")

        aggregated = aggregate_term_frequencies(all_terms, doc_index, doc_texts)
        _append_log(conn, job_id, f"After filtering: {len(aggregated)} professional terms (validated & ranked)")

        save_extraction_terms(conn, job_id, aggregated)
        update_extraction_job(conn, job_id, "completed", progress=1.0,
                              total_terms=len(aggregated))
        _append_log(conn, job_id, f"Done! {len(aggregated)} terms extracted.")

    except Exception as e:
        logger.exception(f"Extraction job {job_id} failed")
        _append_log(conn, job_id, f"ERROR: {e}")
        update_extraction_job(conn, job_id, "failed", progress=0.0)
    finally:
        conn.close()


@router.get("/{job_id}")
async def get_extraction_status(job_id: int):
    conn = get_connection()
    try:
        job = get_extraction_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        terms = get_extraction_terms(conn, job_id) if job["status"] == "completed" else []
        return {
            "job_id": job["id"],
            "status": job["status"],
            "progress": job["progress"],
            "total_files": job["total_files"],
            "total_terms": job["total_terms"],
            "file_list": json.loads(job["file_list"] or "[]"),
            "created_at": job["created_at"],
            "terms": terms,
        }
    finally:
        conn.close()


@router.get("/{job_id}/progress")
async def stream_extraction_progress(job_id: int):
    async def event_stream():
        conn = get_connection()
        try:
            last_progress = -1.0
            last_log_pos = 0
            while True:
                job = get_extraction_job(conn, job_id)
                if not job:
                    yield f"event: error\ndata: Job not found\n\n"
                    return

                current_progress = job["progress"] or 0.0
                if abs(current_progress - last_progress) > 0.005:
                    last_progress = current_progress
                    yield f"event: progress\ndata: {json.dumps({'progress': current_progress, 'status': job['status']})}\n\n"

                log_text = job.get("progress_log") or ""
                if len(log_text) > last_log_pos:
                    new_lines = log_text[last_log_pos:]
                    last_log_pos = len(log_text)
                    for line in new_lines.strip().split("\n"):
                        if line.strip():
                            yield f"event: log\ndata: {json.dumps({'msg': line.strip()})}\n\n"

                if job["status"] in ("completed", "failed", "cancelled"):
                    yield f"event: {'complete' if job['status'] == 'completed' else 'error'}\ndata: {json.dumps({'status': job['status']})}\n\n"
                    return
                await asyncio.sleep(0.3)
        finally:
            conn.close()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/{job_id}/export")
async def export_csv(job_id: int):
    """Export extracted terms as CSV."""
    conn = get_connection()
    try:
        job = get_extraction_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] != "completed":
            raise HTTPException(400, "Extraction not complete")

        terms = get_extraction_terms(conn, job_id)

        import csv as csv_mod
        import io

        output = io.StringIO()
        output.write('﻿')
        writer = csv_mod.writer(output, delimiter=',', lineterminator='\n', quoting=csv_mod.QUOTE_ALL)
        writer.writerow(["rank", "term", "translation", "frequency", "doc_count",
                         "score", "is_acronym", "word_count", "sample_contexts"])
        for i, t in enumerate(terms, 1):
            writer.writerow([i, t["term"], t.get("translation", ""),
                           t["frequency"], t["doc_count"],
                           t.get("score", ""), t.get("is_acronym", ""),
                           t.get("word_count", ""),
                           " | ".join(t.get("sample_contexts", []))])

        content = output.getvalue().encode('utf-8')
        from fastapi.responses import Response
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''extracted_terms_{job_id}.csv"}
        )
    finally:
        conn.close()


@router.post("/{job_id}/import")
async def import_to_dashboard(job_id: int):
    """Import extracted terms into the main dictionary (entries table)."""
    conn = get_connection()
    try:
        job = get_extraction_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] != "completed":
            raise HTTPException(400, "Extraction not complete")

        terms = get_extraction_terms(conn, job_id)
        imported = 0
        skipped = 0

        for t in terms:
            term = t["term"].strip()
            norm = term.lower()
            # Check if term already exists
            existing = conn.execute(
                "SELECT id FROM entries WHERE english_term_normalized = ?", (norm,)
            ).fetchone()
            if existing:
                skipped += 1
                continue

            translation = t.get("translation", "").strip()
            first_letter = norm[0].upper() if norm and norm[0].isalpha() else "#"
            conn.execute(
                """INSERT INTO entries (english_term, english_term_normalized,
                   chinese_translations, review_status, source, first_letter, term_length)
                   VALUES (?, ?, ?, 'llm_pending_review', 'extracted', ?, ?)""",
                (term, norm, translation, first_letter, len(norm.split())),
            )
            imported += 1

        conn.commit()
        return {"imported": imported, "skipped": skipped, "total": len(terms)}
    finally:
        conn.close()


@router.get("/history/list")
async def list_extraction_jobs():
    conn = get_connection()
    try:
        jobs = get_extraction_jobs_list(conn)
        return {"jobs": jobs}
    finally:
        conn.close()


@router.delete("/{job_id}")
async def remove_extraction_job(job_id: int):
    import shutil
    conn = get_connection()
    try:
        delete_extraction_job(conn, job_id)
        job_dir = UPLOAD_DIR / str(job_id)
        if job_dir.exists():
            shutil.rmtree(str(job_dir))
        return {"status": "ok"}
    finally:
        conn.close()
