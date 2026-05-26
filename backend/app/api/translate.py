import os
import json
import asyncio
import tempfile
import uuid
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse, StreamingResponse
from app.database import get_connection, get_job as db_get_job, get_job_history, delete_job, update_job_status
from app.services.job_manager import (
    process_job, upload_and_parse, UPLOAD_DIR,
)
from app.services.pdf_parser import is_small_file

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/translate", tags=["translate"])

ALLOWED_EXTENSIONS = {".pdf", ".docx"}
MAGIC_BYTES = {b"%PDF": "pdf", b"PK\x03\x04": "docx"}
MAX_FILE_SIZE = 100 * 1024 * 1024


def _validate_file(filename: str, content: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, f"Unsupported file type: {ext}")
    for magic, ftype in MAGIC_BYTES.items():
        if content.startswith(magic):
            return ftype
    raise HTTPException(400, "File content does not match extension")


@router.post("")
async def upload_file(file: UploadFile = File(...)):
    """Upload file, parse it, return job_id + preview. Does NOT start translation."""
    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(400, "File exceeds 100MB limit")

    file_type = _validate_file(file.filename or "unknown", content)

    tmp_path = Path(tempfile.gettempdir()) / f"{uuid.uuid4().hex}_{file.filename}"
    tmp_path.write_bytes(content)

    try:
        job_id, preview_text, page_count = upload_and_parse(
            str(tmp_path), file.filename, file_type, len(content)
        )
        return {
            "job_id": job_id,
            "filename": file.filename,
            "file_type": file_type,
            "file_size_bytes": len(content),
            "status": "pending",
            "text_preview": preview_text,
            "page_count": page_count,
        }
    except Exception as e:
        logger.exception("Upload+parse failed")
        raise HTTPException(500, str(e))


@router.post("/{job_id}/start")
async def start_translation(
    job_id: int,
    source_lang: str = Form("English"),
    target_lang: str = Form("Simplified Chinese"),
    glossary_sources: str = Form("[]"),
    output_formats: str = Form('["original","bilingual"]'),
):
    """Start translation on a previously uploaded job."""
    conn = get_connection()
    try:
        job = db_get_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] not in ("pending", "failed"):
            raise HTTPException(400, f"Job already in {job['status']} state")

        glossary_list = json.loads(glossary_sources)
        output_list = json.loads(output_formats)

        # Update job with translation settings
        conn.execute(
            """UPDATE translation_jobs SET source_lang=?, target_lang=?,
               glossary_sources=?, output_formats=?, status='pending', error_message=NULL,
               progress=0.0 WHERE id=?""",
            (source_lang, target_lang, glossary_sources, output_formats, job_id)
        )
        conn.commit()

        job_file = UPLOAD_DIR / str(job_id) / job["filename"]

        if job["file_type"] == "pdf" and not is_small_file(job_file):
            asyncio.create_task(
                process_job(job_id, job_file, job["file_type"],
                           source_lang, target_lang, glossary_list, output_list)
            )
            return {"job_id": job_id, "status": "processing", "progress": 0.0}

        await process_job(job_id, job_file, job["file_type"],
                         source_lang, target_lang, glossary_list, output_list)
        return _build_response(job_id)
    finally:
        conn.close()


@router.get("/{job_id}")
async def get_translation_status(job_id: int):
    return _build_response(job_id)


@router.get("/{job_id}/progress")
async def stream_progress(job_id: int):
    async def event_stream():
        conn = get_connection()
        try:
            last_progress = -1.0
            last_log_pos = 0
            while True:
                job = db_get_job(conn, job_id)
                if not job:
                    yield f"event: error\ndata: Job not found\n\n"
                    return

                current_progress = job["progress"] or 0.0
                if abs(current_progress - last_progress) > 0.005:
                    last_progress = current_progress
                    yield f"event: progress\ndata: {json.dumps({'progress': current_progress, 'status': job['status']})}\n\n"

                # Send new log lines
                log_text = job.get("progress_log") or ""
                if len(log_text) > last_log_pos:
                    new_lines = log_text[last_log_pos:]
                    last_log_pos = len(log_text)
                    for line in new_lines.strip().split("\n"):
                        if line.strip():
                            yield f"event: log\ndata: {json.dumps({'msg': line.strip()})}\n\n"

                if job["status"] in ("completed", "failed", "cancelled"):
                    evt = "complete" if job["status"] == "completed" else "error"
                    yield f"event: {evt}\ndata: {json.dumps({'status': job['status'], 'error': job.get('error_message')})}\n\n"
                    return
                await asyncio.sleep(0.3)
        finally:
            conn.close()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/{job_id}/download/{format}")
async def download_result(job_id: int, format: str):
    conn = get_connection()
    try:
        job = db_get_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] != "completed":
            raise HTTPException(400, "Translation not complete")

        field = "output_original_path" if format == "original" else "output_bilingual_path"
        path = job.get(field)
        if not path or not os.path.exists(path):
            raise HTTPException(404, "Output file not found")

        filename = f"{Path(job['filename']).stem}_{format}{Path(path).suffix}"
        return FileResponse(path, filename=filename)
    finally:
        conn.close()


@router.get("/history/list")
async def list_history():
    conn = get_connection()
    try:
        jobs = get_job_history(conn)
        return {"jobs": [_job_dict(j) for j in jobs]}
    finally:
        conn.close()


@router.delete("/{job_id}")
async def remove_job(job_id: int):
    import shutil
    conn = get_connection()
    try:
        delete_job(conn, job_id)
        job_dir = UPLOAD_DIR / str(job_id)
        if job_dir.exists():
            shutil.rmtree(str(job_dir))
        return {"status": "ok"}
    finally:
        conn.close()


def _build_response(job_id: int) -> dict:
    conn = get_connection()
    try:
        job = db_get_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        return _job_dict(job)
    finally:
        conn.close()


def _job_dict(job: dict) -> dict:
    downloads = {}
    if job["status"] == "completed":
        if job.get("output_original_path"):
            downloads["original"] = f"/api/v1/translate/{job['id']}/download/original"
        if job.get("output_bilingual_path"):
            downloads["bilingual"] = f"/api/v1/translate/{job['id']}/download/bilingual"

    text_preview = ""
    parsed = job.get("parsed_text")
    if parsed:
        try:
            blocks = json.loads(parsed)
            lines = []
            chars = 0
            for b in blocks:
                t = b.get("text", "")
                if chars + len(t) > 5000:
                    lines.append(t[:5000 - chars] + "...")
                    break
                lines.append(t)
                chars += len(t) + 1
            text_preview = "\n\n".join(lines)
        except (json.JSONDecodeError, TypeError):
            pass

    return {
        "id": job["id"],
        "filename": job["filename"],
        "file_type": job["file_type"],
        "file_size_bytes": job["file_size_bytes"],
        "source_lang": job["source_lang"],
        "target_lang": job["target_lang"],
        "status": job["status"],
        "progress": job["progress"],
        "error_message": job["error_message"],
        "total_terms_matched": job["total_terms_matched"] or 0,
        "llm_tokens_used": job["llm_tokens_used"] or 0,
        "text_preview": text_preview,
        "created_at": job["created_at"],
        "completed_at": job["completed_at"],
        "downloads": downloads,
    }
