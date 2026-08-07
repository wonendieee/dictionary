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

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".csv"}
MAGIC_BYTES = {b"%PDF": "pdf", b"PK\x03\x04": "docx"}
MAX_FILE_SIZE = 100 * 1024 * 1024


def _validate_file(filename: str, content: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, f"Unsupported file type: {ext}")
    for magic, ftype in MAGIC_BYTES.items():
        if content.startswith(magic):
            return ftype
    if ext in {".txt", ".md", ".csv"}:
        for encoding in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                content.decode(encoding)
                return "txt"
            except UnicodeDecodeError:
                continue
        raise HTTPException(400, "Text file encoding is not supported")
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
    translation_font: str = Form("china-s"),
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
               glossary_sources=?, output_formats=?, translation_font=?,
               status='pending', error_message=NULL,
               progress=0.0, progress_stage='parsing', progress_current=0,
               progress_total=0, progress_message='', validation_result='{}',
               fallback_used=0, output_original_path=NULL,
               output_bilingual_path=NULL, completed_at=NULL WHERE id=?""",
            (source_lang, target_lang, glossary_sources, output_formats, translation_font, job_id)
        )
        conn.commit()

        job_file = UPLOAD_DIR / str(job_id) / job["filename"]

        asyncio.create_task(
            process_job(job_id, job_file, job["file_type"],
                       source_lang, target_lang, glossary_list, output_list,
                       translation_font)
        )
        return {"job_id": job_id, "status": "processing", "progress": 0.0}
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
            last_state = None
            last_log_pos = 0
            while True:
                job = db_get_job(conn, job_id)
                if not job:
                    yield f"event: error\ndata: Job not found\n\n"
                    return

                payload = _progress_payload(job)
                current_state = tuple(payload.items())
                if current_state != last_state:
                    last_state = current_state
                    yield (
                        "event: progress\n"
                        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    )

                # Send new log lines
                log_text = job.get("progress_log") or ""
                if len(log_text) > last_log_pos:
                    new_lines = log_text[last_log_pos:]
                    last_log_pos = len(log_text)
                    for line in new_lines.strip().split("\n"):
                        if line.strip():
                            yield f"event: log\ndata: {json.dumps({'msg': line.strip()})}\n\n"

                if job["status"] in ("completed", "failed", "cancelled"):
                    evt = (
                        "complete"
                        if job["status"] == "completed"
                        else "failed"
                    )
                    yield (
                        f"event: {evt}\n"
                        f"data: {json.dumps({'status': job['status'], 'error': job.get('error_message')}, ensure_ascii=False)}\n\n"
                    )
                    return
                await asyncio.sleep(0.3)
        finally:
            conn.close()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/{job_id}/download/{format}")
async def download_result(job_id: int, format: str):
    if format not in ("original", "bilingual"):
        raise HTTPException(400, "Unsupported download format")

    conn = get_connection()
    try:
        job = db_get_job(conn, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] != "completed":
            raise HTTPException(400, "Translation not complete")
        if job["file_type"] == "pdf" and not _validated_pdf_job(job):
            raise HTTPException(409, "Translated PDF has not passed validation")

        field = "output_original_path" if format == "original" else "output_bilingual_path"
        path = job.get(field)
        if not path or not os.path.exists(path):
            raise HTTPException(404, "Output file not found")

        suffix, media_type = _detect_output_type(path)
        filename = f"{Path(job['filename']).stem}_{format}{suffix}"
        return FileResponse(path, filename=filename, media_type=media_type)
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
    validation_result = _parse_validation_result(job.get("validation_result"))
    artifact_is_valid = (
        job["file_type"] != "pdf" or validation_result.get("valid") is True
    )
    if job["status"] == "completed" and artifact_is_valid:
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

    progress_payload = _progress_payload(job)
    return {
        "id": job["id"],
        "filename": job["filename"],
        "file_type": job["file_type"],
        "file_size_bytes": job["file_size_bytes"],
        "source_lang": job["source_lang"],
        "target_lang": job["target_lang"],
        "status": job["status"],
        **progress_payload,
        "error_message": job["error_message"],
        "total_terms_matched": job["total_terms_matched"] or 0,
        "llm_tokens_used": job["llm_tokens_used"] or 0,
        "text_preview": text_preview,
        "created_at": job["created_at"],
        "completed_at": job["completed_at"],
        "quality_notes": _parse_quality_notes(job.get("quality_notes")),
        "quality_summary": _quality_summary(job.get("quality_notes")),
        "validation_result": validation_result,
        "downloads": downloads,
    }


def _progress_payload(job: dict) -> dict:
    return {
        "progress": float(job.get("progress") or 0.0),
        "status": job.get("status") or "pending",
        "stage": job.get("progress_stage") or "parsing",
        "current": int(job.get("progress_current") or 0),
        "total": int(job.get("progress_total") or 0),
        "message": job.get("progress_message") or "",
        "fallback_used": bool(job.get("fallback_used")),
    }


def _parse_validation_result(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _validated_pdf_job(job: dict) -> bool:
    return _parse_validation_result(job.get("validation_result")).get("valid") is True


def _detect_output_type(path: str) -> tuple[str, str | None]:
    try:
        with open(path, "rb") as f:
            header = f.read(4)
    except OSError:
        header = b""

    if header == b"%PDF":
        return ".pdf", "application/pdf"
    if header == b"PK\x03\x04":
        return ".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return Path(path).suffix, None


def _parse_quality_notes(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        notes = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return notes if isinstance(notes, list) else []


def _quality_summary(raw: str | None, limit: int = 3) -> str:
    notes = _parse_quality_notes(raw)
    if not notes:
        return ""
    lines = []
    for note in notes[:limit]:
        source = note.get("source_term") or ""
        glossary = note.get("glossary_translation") or ""
        final = note.get("final_translation") or ""
        reason = note.get("reason") or ""
        sentence = note.get("sentence") or ""
        parts = [p for p in [
            f"{source}: {glossary} -> {final}" if final else f"{source}: {glossary}",
            reason,
            f"句子：{sentence}" if sentence else "",
        ] if p]
        lines.append("；".join(parts))
    if len(notes) > limit:
        lines.append(f"另有 {len(notes) - limit} 条备注")
    return "\n".join(lines)
