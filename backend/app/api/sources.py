import csv
import io
from fastapi import APIRouter, HTTPException, Query, UploadFile, File
from fastapi.responses import Response
from app.database import (
    get_connection, get_sources_tree, create_source, delete_source,
    get_source_terms,
)
from app.models.translation import SourceCreate, TermEntry

router = APIRouter(prefix="/sources", tags=["sources"])


@router.get("")
async def list_sources():
    conn = get_connection()
    try:
        return {"sources": get_sources_tree(conn)}
    finally:
        conn.close()


@router.post("")
async def add_source(body: SourceCreate):
    conn = get_connection()
    try:
        source_id = create_source(conn, body.name, body.display_name, body.parent_id)
        return {"id": source_id, "name": body.name}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@router.delete("/{source_id}")
async def remove_source(source_id: int):
    conn = get_connection()
    try:
        delete_source(conn, source_id)
        return {"status": "ok"}
    finally:
        conn.close()


@router.get("/{source_id}/terms")
async def list_terms(
    source_id: int,
    page: int = Query(1, ge=1),
    subcategory: str = Query(default=""),
):
    conn = get_connection()
    try:
        src = conn.execute("SELECT name FROM sources WHERE id=?", (source_id,)).fetchone()
        if not src:
            raise HTTPException(status_code=404, detail="Source not found")
        terms, total = get_source_terms(conn, src["name"], subcategory or None, page)
        return {"terms": terms, "total": total, "page": page, "per_page": 50}
    finally:
        conn.close()


@router.post("/{source_id}/terms")
async def add_term(source_id: int, body: TermEntry):
    conn = get_connection()
    try:
        src = conn.execute("SELECT name FROM sources WHERE id=?", (source_id,)).fetchone()
        if not src:
            raise HTTPException(status_code=404, detail="Source not found")
        conn.execute(
            "INSERT INTO entries (english_term, english_term_normalized, chinese_translations, "
            "review_status, source, first_letter, term_length) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (body.english_term, body.english_term.lower().strip(), body.chinese_translations,
             "approved", src["name"], body.english_term[0].upper() if body.english_term else "#",
             len(body.english_term.split()))
        )
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@router.put("/{source_id}/terms/{term_id}")
async def edit_term(source_id: int, term_id: int, body: TermEntry):
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE entries SET english_term=?, english_term_normalized=?, chinese_translations=?, "
            "updated_at=datetime('now') WHERE id=?",
            (body.english_term, body.english_term.lower().strip(), body.chinese_translations, term_id)
        )
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@router.post("/{source_id}/import")
async def import_csv(source_id: int, file: UploadFile = File(...)):
    conn = get_connection()
    try:
        src = conn.execute("SELECT name FROM sources WHERE id=?", (source_id,)).fetchone()
        if not src:
            raise HTTPException(status_code=404, detail="Source not found")

        content = await file.read()
        reader = csv.reader(io.StringIO(content.decode("utf-8-sig")))
        header = next(reader, None)
        if not header:
            raise HTTPException(status_code=400, detail="Empty CSV")

        added = 0
        for row in reader:
            if not row or not row[0].strip():
                continue
            en = row[0].strip()
            zh = row[1].strip() if len(row) > 1 else ""
            norm = en.lower().strip()
            existing = conn.execute(
                "SELECT id FROM entries WHERE english_term_normalized=?", (norm,)
            ).fetchone()
            if existing:
                continue
            conn.execute(
                "INSERT INTO entries (english_term, english_term_normalized, chinese_translations, "
                "review_status, source, first_letter, term_length) VALUES (?, ?, ?, 'approved', ?, ?, ?)",
                (en, norm, zh, src["name"], en[0].upper() if en else "#", len(en.split()))
            )
            added += 1
        conn.commit()
        return {"added": added}
    finally:
        conn.close()


@router.get("/{source_id}/export")
async def export_csv(source_id: int, subcategory: str = Query(default="")):
    conn = get_connection()
    try:
        src = conn.execute("SELECT name FROM sources WHERE id=?", (source_id,)).fetchone()
        if not src:
            raise HTTPException(status_code=404, detail="Source not found")

        terms, _ = get_source_terms(conn, src["name"], subcategory or None, page=1, per_page=1000000)
        output = io.StringIO()
        output.write('﻿')  # BOM
        writer = csv.writer(output)
        writer.writerow(["english_term", "chinese_translations", "review_status"])

        for t in terms:
            writer.writerow([t["english_term"], t["chinese_translations"], t["review_status"]])

        filename = f"{src['name']}{'_' + subcategory if subcategory else ''}.csv"
        return Response(
            content=output.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"}
        )
    finally:
        conn.close()
