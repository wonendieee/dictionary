"""
Step 5: Human review web interface for dictionary verification.
Simple FastAPI + Jinja2 templates (upgradeable to React later).
"""
import csv
import math
import sqlite3
import asyncio
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Query, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader

from .paths import get_project_root
from .database import (
    get_connection, get_stats, get_pending_terms, get_all_terms,
    get_term_detail, approve_term, reject_term, update_term,
    search_terms, get_letters_distribution,
    run_migrations, seed_sources, seed_required_imo_terms,
    get_jobs_with_term_stats, get_job_term_frequencies,
)

app = FastAPI(title="Dictionary", version="0.1.0")


@app.on_event("startup")
async def startup():
    conn = get_connection()
    try:
        run_migrations(conn)
        seed_sources(conn)
        seed_required_imo_terms(conn)
    finally:
        conn.close()
    asyncio.create_task(_cleanup_loop())


async def _cleanup_loop():
    """Periodically clean up old translation jobs and files."""
    from app.services.job_manager import cleanup_old_jobs
    while True:
        await asyncio.sleep(3600)
        try:
            cleanup_old_jobs()
        except Exception:
            pass


BASE_DIR = get_project_root() / "backend"
jinja_env = Environment(loader=FileSystemLoader(str(BASE_DIR / "templates")))
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

from .api.llm import router as llm_router
from .api.sources import router as sources_router
from .api.translate import router as translate_router
from .api.extract import router as extract_router

app.include_router(llm_router, prefix="/api/v1")
app.include_router(sources_router, prefix="/api/v1")
app.include_router(translate_router, prefix="/api/v1")
app.include_router(extract_router, prefix="/api/v1")


def render_template(name: str, context: dict) -> HTMLResponse:
    """Render a Jinja2 template and return HTMLResponse."""
    template = jinja_env.get_template(name)
    return HTMLResponse(template.render(**context))


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Dashboard with statistics."""
    conn = get_connection()
    try:
        stats = get_stats(conn)
        return render_template("index.html", {
            "request": request,
            "stats": stats,
            "active_page": "dashboard",
        })
    finally:
        conn.close()


@app.get("/review", response_class=HTMLResponse)
async def review_list(
    request: Request,
    page: int = Query(1, ge=1),
    status: str = Query("llm_pending_review"),
    sort: str = Query(default="term"),
    order: str = Query(default="desc"),
    source: str = Query(default=""),
    letter: str = Query(default=""),
):
    """List terms pending review."""
    conn = get_connection()
    try:
        terms, total = get_pending_terms(
            conn, page=page, status_filter=status, sort_by=sort,
            order=order, source_filter=source,
            letter=letter if letter else None
        )
        total_pages = max(1, math.ceil(total / 50))
        letters = get_letters_distribution(conn)

        return render_template("review_list.html", {
            "request": request,
            "terms": terms,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "status_filter": status,
            "source_filter": source,
            "letter_filter": letter,
            "letters": letters,
            "active_page": "review",
            "sort": sort,
            "order": order,
        })
    finally:
        conn.close()


@app.get("/review/{entry_id}", response_class=HTMLResponse)
async def review_detail(
    request: Request,
    entry_id: int,
    sort: str = Query(default="term"),
    order: str = Query(default="desc"),
    status: str = Query(default=""),
    source: str = Query(default=""),
    letter: str = Query(default=""),
    page: int = Query(default=1),
):
    """Detail view of a single term for review, with sort-aware prev/next navigation."""
    conn = get_connection()
    try:
        term = get_term_detail(conn, entry_id)
        if not term:
            raise HTTPException(status_code=404, detail="Term not found")

        # Build sort column for navigation
        sort_map = {
            "term": "e.english_term_normalized",
            "freq": "COALESCE(it.total_freq, 0)",
            "docs": "COALESCE(it.doc_count, 0)",
        }
        sort_col = sort_map.get(sort, "COALESCE(it.total_freq, 0)")
        order_dir = "DESC" if order == "desc" else "ASC"
        if not status:
            status = term["review_status"]

        # Build filter conditions
        conditions = ["e.review_status = ?"]
        nav_params: list = [status]
        if letter:
            conditions.append("e.first_letter = ?")
            nav_params.append(letter.upper())
        msc_join = " LEFT JOIN imo_terms it ON it.merged_entry_id = e.id"
        msc_where = ""
        if source == "msc":
            msc_join = " JOIN imo_terms it ON it.merged_entry_id = e.id AND it.is_msc = 1"
            msc_where = " AND it.is_msc = 1"
        elif source:
            conditions.append("e.source = ?")
            nav_params.append(source)

        base_where = " WHERE " + " AND ".join(conditions)

        # Get current term's sort value for comparison
        cur = conn.execute(
            f"SELECT {sort_col} as sort_val FROM entries e "
            "LEFT JOIN imo_terms it ON it.merged_entry_id = e.id WHERE e.id = ?",
            (entry_id,)
        )
        current_val = cur.fetchone()["sort_val"]

        # Prev/next based on current sort order (secondary: id ASC within ties)
        if order_dir == "DESC":
            prev_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} > ? OR ({sort_col} = ? AND e.id < ?)
                ) ORDER BY {sort_col} ASC, e.id DESC LIMIT 1"""
            next_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} < ? OR ({sort_col} = ? AND e.id > ?)
                ) ORDER BY {sort_col} DESC, e.id ASC LIMIT 1"""
        else:
            prev_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} < ? OR ({sort_col} = ? AND e.id < ?)
                ) ORDER BY {sort_col} DESC, e.id DESC LIMIT 1"""
            next_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} > ? OR ({sort_col} = ? AND e.id > ?)
                ) ORDER BY {sort_col} ASC, e.id ASC LIMIT 1"""

        nav_params += [current_val, current_val, entry_id]
        cur = conn.execute(prev_sql, nav_params)
        prev_row = cur.fetchone()
        cur = conn.execute(next_sql, nav_params)
        next_row = cur.fetchone()

        prev_id = prev_row["id"] if prev_row else None
        next_id = next_row["id"] if next_row else None

        list_params = _build_params(letter, source, status, sort, order, page)
        detail_params = _build_params(letter, source, status, sort, order, page)

        return render_template("review_detail.html", {
            "request": request,
            "term": term,
            "prev_id": prev_id,
            "next_id": next_id,
            "list_params": list_params,
            "detail_params": detail_params,
            "active_page": "review",
            "sort": sort,
            "order": order,
            "status_filter": status,
            "source_filter": source,
            "letter_filter": letter,
            "page": page,
        })
    finally:
        conn.close()


@app.post("/review/{entry_id}/approve")
async def approve(
    entry_id: int,
    translation: str = Form(default=""),
    english_term: str = Form(default=""),
    redirect_to: str = Form(default="list"),
    sort: str = Form(default="freq"),
    order: str = Form(default="desc"),
    status: str = Form(default=""),
    source: str = Form(default=""),
    letter: str = Form(default=""),
    page: str = Form(default="1"),
):
    """Approve a term, optionally updating English and Chinese."""
    conn = get_connection()
    try:
        if english_term.strip():
            conn.execute("UPDATE entries SET english_term=?, english_term_normalized=? WHERE id=?",
                       (english_term.strip(), english_term.strip().lower(), entry_id))
            conn.execute("UPDATE imo_terms SET term=? WHERE merged_entry_id=?",
                       (english_term.strip().lower(), entry_id))
        approve_term(conn, entry_id, translation if translation.strip() else None)

        list_params = _build_params(letter, source, status, sort, order, page)
        if redirect_to == "detail":
            status_filter = status or "llm_pending_review"

            # Use same filter-aware logic as review_detail
            conditions = ["e.review_status IN ('llm_pending_review', 'needs_review')"]
            nav_params: list = []
            if letter:
                conditions.append("e.first_letter = ?")
                nav_params.append(letter.upper())
            msc_join = " LEFT JOIN imo_terms it ON it.merged_entry_id = e.id"
            msc_where = ""
            if source == "msc":
                msc_join = " JOIN imo_terms it ON it.merged_entry_id = e.id AND it.is_msc = 1"
                msc_where = " AND it.is_msc = 1"
            elif source:
                conditions.append("e.source = ?")
                nav_params.append(source)

            base_where = " WHERE " + " AND ".join(conditions)

            sort_map = {
                "term": "e.english_term_normalized",
                "freq": "COALESCE(it.total_freq, 0)",
                "docs": "COALESCE(it.doc_count, 0)",
            }
            sort_col = sort_map.get(sort, "COALESCE(it.total_freq, 0)")
            order_dir = "DESC" if order == "desc" else "ASC"

            cur = conn.execute(
                f"SELECT {sort_col} as sort_val FROM entries e "
                "LEFT JOIN imo_terms it ON it.merged_entry_id = e.id WHERE e.id = ?",
                (entry_id,)
            )
            row = cur.fetchone()
            current_val = row["sort_val"] if row else 0

            if order_dir == "DESC":
                next_sql = f"""SELECT e.id FROM entries e{msc_join}
                    {base_where}{msc_where} AND (
                        {sort_col} < ? OR ({sort_col} = ? AND e.id > ?)
                    ) ORDER BY {sort_col} DESC, e.id ASC LIMIT 1"""
            else:
                next_sql = f"""SELECT e.id FROM entries e{msc_join}
                    {base_where}{msc_where} AND (
                        {sort_col} > ? OR ({sort_col} = ? AND e.id > ?)
                    ) ORDER BY {sort_col} ASC, e.id ASC LIMIT 1"""

            cur = conn.execute(next_sql, nav_params + [current_val, current_val, entry_id])
            next_row = cur.fetchone()
            if next_row:
                return RedirectResponse(
                    f"/review/{next_row['id']}?{list_params}",
                    status_code=303
                )
            return RedirectResponse(f"/review?{list_params}", status_code=303)
        return RedirectResponse(f"/review?{list_params}", status_code=303)
    finally:
        conn.close()


@app.post("/review/{entry_id}/reject")
async def reject(
    entry_id: int,
    sort: str = Form(default="freq"),
    order: str = Form(default="desc"),
    status: str = Form(default=""),
    source: str = Form(default=""),
    letter: str = Form(default=""),
    page: str = Form(default="1"),
):
    """Reject a term, then navigate to next pending term using current sort."""
    conn = get_connection()
    try:
        reject_term(conn, entry_id)

        list_params = _build_params(letter, source, status, sort, order, page)

        # Filter-aware next-term navigation, same as review_detail
        conditions = ["e.review_status IN ('llm_pending_review', 'needs_review')"]
        nav_params: list = []
        if letter:
            conditions.append("e.first_letter = ?")
            nav_params.append(letter.upper())
        msc_join = " LEFT JOIN imo_terms it ON it.merged_entry_id = e.id"
        msc_where = ""
        if source == "msc":
            msc_join = " JOIN imo_terms it ON it.merged_entry_id = e.id AND it.is_msc = 1"
            msc_where = " AND it.is_msc = 1"
        elif source:
            conditions.append("e.source = ?")
            nav_params.append(source)

        base_where = " WHERE " + " AND ".join(conditions)

        sort_map = {
            "term": "e.english_term_normalized",
            "freq": "COALESCE(it.total_freq, 0)",
            "docs": "COALESCE(it.doc_count, 0)",
        }
        sort_col = sort_map.get(sort, "COALESCE(it.total_freq, 0)")
        order_dir = "DESC" if order == "desc" else "ASC"

        cur = conn.execute(
            f"SELECT {sort_col} as sort_val FROM entries e "
            "LEFT JOIN imo_terms it ON it.merged_entry_id = e.id WHERE e.id = ?",
            (entry_id,)
        )
        row = cur.fetchone()
        current_val = row["sort_val"] if row else 0

        if order_dir == "DESC":
            next_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} < ? OR ({sort_col} = ? AND e.id > ?)
                ) ORDER BY {sort_col} DESC, e.id ASC LIMIT 1"""
        else:
            next_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} > ? OR ({sort_col} = ? AND e.id > ?)
                ) ORDER BY {sort_col} ASC, e.id ASC LIMIT 1"""

        cur = conn.execute(next_sql, nav_params + [current_val, current_val, entry_id])
        next_row = cur.fetchone()
        if next_row:
            return RedirectResponse(
                f"/review/{next_row['id']}?{list_params}",
                status_code=303
            )
        return RedirectResponse(f"/review?{list_params}", status_code=303)
    finally:
        conn.close()


# ── Browse all entries ──

@app.get("/browse", response_class=HTMLResponse)
async def browse(
    request: Request,
    page: int = Query(1, ge=1),
    letter: str = Query(default=""),
    source: str = Query(default=""),
    status: str = Query(default=""),
    sort: str = Query(default="term"),
    order: str = Query(default="asc"),
):
    """Browse all dictionary entries with optional letter/source/status filtering and sorting."""
    conn = get_connection()
    try:
        terms, total = get_all_terms(
            conn,
            page=page,
            letter=letter if letter else None,
            source=source if source else None,
            status_filter=status if status else None,
            sort_by=sort,
            order=order,
        )
        total_pages = max(1, math.ceil(total / 50))
        letters = get_letters_distribution(conn)

        # Source counts for tabs
        source_counts = {}
        for src, cond in [("maritime_dict", "source='maritime_dict'"),
                          ("imo_extracted", "source='imo_extracted'"),
                          ("both", "source='both'")]:
            cur = conn.execute(f"SELECT COUNT(*) FROM entries WHERE {cond}")
            source_counts[src] = cur.fetchone()[0]
        try:
            cur = conn.execute("SELECT COUNT(*) FROM entries e JOIN imo_terms it ON it.merged_entry_id=e.id WHERE e.source='imo_extracted' AND it.is_msc=1")
            source_counts["msc"] = cur.fetchone()[0]
        except:
            source_counts["msc"] = 0

        return render_template("browse.html", {
            "request": request,
            "terms": terms,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "letter_filter": letter,
            "source_filter": source,
            "status_filter": status,
            "letters": letters,
            "source_counts": source_counts,
            "active_page": "browse",
            "sort": sort,
            "order": order,
        })
    finally:
        conn.close()


def _build_params(letter="", source="", status="", sort="term", order="asc", page=1) -> str:
    """Build URL query string, skipping empty values."""
    parts = []
    if letter:
        parts.append(f"letter={quote(letter)}")
    if source:
        parts.append(f"source={source}")
    if status:
        parts.append(f"status={status}")
    parts.append(f"sort={sort}")
    parts.append(f"order={order}")
    parts.append(f"page={page}")
    return "&".join(parts)


# ── Edit any entry ──

@app.get("/edit/{entry_id}", response_class=HTMLResponse)
async def edit_entry(
    request: Request,
    entry_id: int,
    letter: str = Query(default=""),
    source: str = Query(default=""),
    status: str = Query(default=""),
    sort: str = Query(default="term"),
    order: str = Query(default="asc"),
    page: int = Query(default=1),
):
    """Edit any dictionary entry, with filter-aware prev/next navigation."""
    conn = get_connection()
    try:
        term = get_term_detail(conn, entry_id)
        if not term:
            raise HTTPException(status_code=404, detail="Term not found")

        # Build filter conditions matching /browse
        conditions = []
        params = []
        if letter:
            conditions.append("e.first_letter = ?")
            params.append(letter.upper())
        if source == "msc":
            pass  # handled via JOIN
        elif source:
            conditions.append("e.source = ?")
            params.append(source)
        if status:
            conditions.append("e.review_status = ?")
            params.append(status)

        base_where = " WHERE " + " AND ".join(conditions) if conditions else " WHERE 1=1"

        # Sort column matching /browse
        sort_map = {
            "term": "e.english_term_normalized",
            "freq": "COALESCE(it.total_freq, 0)",
            "docs": "COALESCE(it.doc_count, 0)",
            "source": "e.source",
            "status": "e.review_status",
        }
        sort_col = sort_map.get(sort, "e.english_term_normalized")
        order_dir = "DESC" if order == "desc" else "ASC"

        # Get current term's sort value
        cur = conn.execute(
            f"SELECT {sort_col} as sort_val FROM entries e "
            "LEFT JOIN imo_terms it ON it.merged_entry_id = e.id WHERE e.id = ?",
            (entry_id,)
        )
        row = cur.fetchone()
        current_val = row["sort_val"] if row else ""

        # Prev/next within filtered set (id ASC within ties)
        msc_join = " JOIN imo_terms it ON it.merged_entry_id = e.id AND it.is_msc = 1" if source == "msc" else " LEFT JOIN imo_terms it ON it.merged_entry_id = e.id"
        msc_where = " AND it.is_msc = 1" if source == "msc" else ""

        if order_dir == "DESC":
            prev_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} > ? OR ({sort_col} = ? AND e.id < ?)
                ) ORDER BY {sort_col} ASC, e.id DESC LIMIT 1"""
            next_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} < ? OR ({sort_col} = ? AND e.id > ?)
                ) ORDER BY {sort_col} DESC, e.id ASC LIMIT 1"""
        else:
            prev_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} < ? OR ({sort_col} = ? AND e.id < ?)
                ) ORDER BY {sort_col} DESC, e.id DESC LIMIT 1"""
            next_sql = f"""SELECT e.id FROM entries e{msc_join}
                {base_where}{msc_where} AND (
                    {sort_col} > ? OR ({sort_col} = ? AND e.id > ?)
                ) ORDER BY {sort_col} ASC, e.id ASC LIMIT 1"""

        cur = conn.execute(prev_sql, params + [current_val, current_val, entry_id])
        prev_row = cur.fetchone()
        cur = conn.execute(next_sql, params + [current_val, current_val, entry_id])
        next_row = cur.fetchone()

        prev_id = prev_row["id"] if prev_row else None
        next_id = next_row["id"] if next_row else None

        list_params = _build_params(letter, source, status, sort, order, page)
        prev_params = _build_params(letter, source, status, sort, order, page)
        next_params = prev_params

        return render_template("edit_entry.html", {
            "request": request,
            "term": term,
            "prev_id": prev_id,
            "next_id": next_id,
            "list_params": list_params,
            "prev_params": prev_params,
            "next_params": next_params,
            "active_page": "browse",
            "letter_filter": letter,
            "source_filter": source,
            "status_filter": status,
            "sort": sort,
            "order": order,
            "page": page,
        })
    finally:
        conn.close()


@app.post("/edit/{entry_id}")
async def save_entry(
    entry_id: int,
    english_term: str = Form(...),
    chinese_translation: str = Form(...),
    action: str = Form(default="save"),
    letter: str = Form(default=""),
    source: str = Form(default=""),
    status: str = Form(default=""),
    sort: str = Form(default="term"),
    order: str = Form(default="asc"),
    page: str = Form(default="1"),
):
    """Save changes to an entry."""
    conn = get_connection()
    try:
        if action == "reject":
            reject_term(conn, entry_id)
        elif action == "approve":
            approve_term(conn, entry_id, chinese_translation)
        else:
            update_term(conn, entry_id, english_term, chinese_translation)

        list_params = _build_params(letter, source, status, sort, order, page)
        return RedirectResponse(f"/edit/{entry_id}?saved=1&{list_params}", status_code=303)
    finally:
        conn.close()


# ── Search ──

@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, q: str = Query(default="")):
    """Search dictionary entries."""
    results = []
    if q.strip():
        conn = get_connection()
        try:
            results = search_terms(conn, q.strip(), limit=100)
        finally:
            conn.close()

    return render_template("search.html", {
        "request": request,
        "query": q,
        "results": results,
        "active_page": "search",
    })


@app.get("/export", response_class=HTMLResponse)
async def export_page(request: Request):
    """Export form page."""
    conn = get_connection()
    try:
        source_counts = {}
        for src in ["maritime_dict", "imo_extracted", "both"]:
            cur = conn.execute(f"SELECT COUNT(*) FROM entries WHERE source=?", (src,))
            source_counts[src] = cur.fetchone()[0]
        try:
            cur = conn.execute("SELECT COUNT(*) FROM entries e JOIN imo_terms it ON it.merged_entry_id=e.id WHERE e.source='imo_extracted' AND it.is_msc=1")
            source_counts["msc"] = cur.fetchone()[0]
        except:
            source_counts["msc"] = 0
        return render_template("export.html", {
            "request": request, "source_counts": source_counts, "active_page": "export"
        })
    finally:
        conn.close()


@app.get("/export/download")
async def export_download(
    request: Request,
    source: str = Query(default="all"),
    freq: bool = Query(default=False),
    docs: bool = Query(default=False),
    format: str = Query(default="human"),
):
    """Export entries as CSV.

    format=human (default): section headers between sources, readable in Excel.
    format=sync: no section headers, includes english_term_normalized + review_status
                 columns — directly importable via /import/upload.
    """
    conn = get_connection()
    try:
        conditions = []
        params = []
        if source == "msc":
            conditions.append("e.source = 'imo_extracted' AND it.is_msc = 1")
        elif source != "all":
            conditions.append("e.source = ?")
            params.append(source)

        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        order_clause = "e.source, lower(e.english_term)" if source == "all" else "lower(e.english_term)"
        always_join = " LEFT JOIN imo_terms it ON it.merged_entry_id = e.id" if (source == "msc" or freq or docs or format == "sync") else ""

        is_sync = (format == "sync")

        cur = conn.execute(
            f"SELECT e.english_term, e.english_term_normalized, e.chinese_translations, "
            f"e.review_status, e.source, "
            f"COALESCE(it.total_freq,0) as total_freq, COALESCE(it.doc_count,0) as doc_count "
            f"FROM entries e{always_join}"
            f"{where} ORDER BY {order_clause}",
            params
        )

        from fastapi.responses import Response
        import csv, io

        output = io.StringIO()
        output.write('﻿')  # UTF-8 BOM
        writer = csv.writer(output, delimiter=',', lineterminator='\n', quoting=csv.QUOTE_ALL)

        if is_sync:
            headers = ["english_term", "english_term_normalized", "chinese_translations", "review_status", "source"]
        else:
            headers = ["english_term", "chinese_translations", "review_status", "source"]
        if freq: headers.append("total_freq")
        if docs: headers.append("doc_count")
        writer.writerow(headers)

        source_names = {"maritime_dict": "=== Maritime Dictionary ===", "imo_extracted": "=== IMO Extracted Terms ==="}
        last_source = None
        for row in cur.fetchall():
            if not is_sync and source == "all" and row['source'] != last_source:
                if last_source is not None:
                    writer.writerow([])
                label = source_names.get(row['source'], f"=== {row['source']} ===")
                writer.writerow([label] + [""] * (len(headers) - 1))
                last_source = row['source']

            en = row['english_term'].replace('\n', ' ').replace('\r', ' ').replace('"', "'")
            zh = row['chinese_translations'].replace('\n', ' ').replace('\r', ' ').replace('"', "'")
            if is_sync:
                r = [en.strip(), row['english_term_normalized'], zh.strip(), row['review_status'], row['source']]
            else:
                r = [en.strip(), zh.strip(), row['review_status'], row['source']]
            if freq: r.append(str(row['total_freq']))
            if docs: r.append(str(row['doc_count']))
            writer.writerow(r)

        content = output.getvalue().encode('utf-8')

        filename = f"dictionary_{source}_{format}.csv"
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"}
        )
    finally:
        conn.close()


@app.get("/export/download-db")
async def export_download_db(request: Request):
    """Download the full merged_dictionary.db file for migration/sync."""
    from fastapi.responses import FileResponse

    db_path = get_project_root() / "data" / "merged_dictionary.db"
    if not db_path.exists():
        raise HTTPException(status_code=404, detail="Database file not found")

    return FileResponse(
        path=str(db_path),
        media_type="application/octet-stream",
        filename="merged_dictionary.db",
        headers={"Content-Disposition": "attachment; filename=merged_dictionary.db"}
    )


# ── Import / Merge ──

STATUS_PRIORITY = {"approved": 4, "llm_pending_review": 3, "needs_review": 2, "rejected": 1}


@app.get("/import", response_class=HTMLResponse)
async def import_page(request: Request):
    """Import page with upload form."""
    return render_template("import.html", {
        "request": request,
        "active_page": "import",
    })


@app.post("/import/upload")
async def import_upload(request: Request):
    """Upload .db or .csv and merge into current DB.

    .db: optionally full-overwrite (replace all entries).
    .csv: optionally add new entries, remove unmatched entries.
    """
    from fastapi import UploadFile, File
    import tempfile, shutil, csv as csv_mod, io as io_mod

    form = await request.form()
    uploaded: UploadFile = form["file"]
    merge_chinese: bool = form.get("merge_chinese", "0") == "1"
    full_overwrite: bool = form.get("full_overwrite", "0") == "1"
    add_new: bool = form.get("add_new", "0") == "1"
    remove_unmatched: bool = form.get("remove_unmatched", "0") == "1"

    filename = (uploaded.filename or "").lower()
    ext = Path(filename).suffix if filename else ".db"

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
    try:
        shutil.copyfileobj(uploaded.file, tmp)
        tmp.close()
    except Exception as e:
        return HTMLResponse(f"<h1>Error reading uploaded file</h1><p>{e}</p>", status_code=400)

    results = {"updated": 0, "skipped": 0, "added": 0, "removed": 0,
               "total_src": 0, "errors": [], "file_type": ext}

    if ext == ".db":
        if full_overwrite:
            _full_overwrite_from_db(tmp.name, results, merge_chinese)
        else:
            _import_from_db(tmp.name, results, merge_chinese)
    elif ext == ".csv":
        _import_from_csv(tmp.name, results, merge_chinese)
        if add_new:
            _add_new_from_csv(tmp.name, results)
        if remove_unmatched:
            _remove_unmatched_from_csv(tmp.name, results)
    else:
        Path(tmp.name).unlink(missing_ok=True)
        return HTMLResponse(f"<h1>Unsupported file type</h1><p>Expected .db or .csv, got {ext}</p>", status_code=400)

    Path(tmp.name).unlink(missing_ok=True)

    return render_template("import_result.html", {
        "request": request,
        "results": results,
        "merge_chinese": merge_chinese,
        "full_overwrite": full_overwrite,
        "add_new": add_new,
        "remove_unmatched": remove_unmatched,
        "active_page": "import",
    })


def _import_from_db(db_path: str, results: dict, merge_chinese: bool):
    """Merge review progress from another SQLite database."""
    src_conn = sqlite3.connect(db_path)
    src_conn.row_factory = sqlite3.Row
    try:
        cur = src_conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='entries'")
        if not cur.fetchone():
            results["errors"].append("Uploaded DB has no 'entries' table.")
            return

        src_entries = src_conn.execute(
            "SELECT english_term_normalized, review_status, chinese_translations FROM entries"
        ).fetchall()

        conn = get_connection()
        try:
            _merge_entries(conn, src_entries, results, merge_chinese)
            conn.commit()
        except Exception as e:
            results["errors"].append(str(e))
        finally:
            conn.close()
    finally:
        src_conn.close()


def _import_from_csv(csv_path: str, results: dict, merge_chinese: bool):
    """Merge review progress from a CSV file (sync format export)."""
    rows = _parse_csv_rows(csv_path)
    if not rows:
        results["errors"].append("No valid data rows found in CSV.")
        return

    conn = get_connection()
    try:
        _merge_entries(conn, rows, results, merge_chinese)
        conn.commit()
    except Exception as e:
        results["errors"].append(str(e))
    finally:
        conn.close()


def _merge_entries(conn, src_entries, results: dict, merge_chinese: bool):
    """Core merge logic: iterate source entries, update current DB by priority."""
    for src_row in src_entries:
        results["total_src"] += 1
        norm = src_row["english_term_normalized"]
        src_status = src_row["review_status"]
        src_priority = STATUS_PRIORITY.get(src_status, 0)

        cur = conn.execute(
            "SELECT id, review_status, chinese_translations FROM entries WHERE english_term_normalized = ?",
            (norm,)
        )
        dst_row = cur.fetchone()
        if not dst_row:
            results["skipped"] += 1
            continue

        dst_status = dst_row["review_status"]
        dst_priority = STATUS_PRIORITY.get(dst_status, 0)
        dst_id = dst_row["id"]

        updated = False
        if src_priority > dst_priority:
            conn.execute(
                "UPDATE entries SET review_status = ?, updated_at = datetime('now') WHERE id = ?",
                (src_status, dst_id)
            )
            updated = True

        if merge_chinese and src_status == "approved" and dst_status != "approved":
            src_zh = src_row.get("chinese_translations", "")
            if src_zh and src_zh.strip():
                conn.execute(
                    "UPDATE entries SET chinese_translations = ?, updated_at = datetime('now') WHERE id = ?",
                    (src_zh.strip(), dst_id)
                )
                updated = True

        if updated:
            results["updated"] += 1
        else:
            results["skipped"] += 1


def _full_overwrite_from_db(db_path: str, results: dict, merge_chinese: bool):
    """Full overwrite: replace current entries with uploaded DB's entries.

    - Entries in both: update all fields from source
    - Entries only in source: insert
    - Entries only in current: delete
    """
    src_conn = sqlite3.connect(db_path)
    src_conn.row_factory = sqlite3.Row
    try:
        cur = src_conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='entries'")
        if not cur.fetchone():
            results["errors"].append("Uploaded DB has no 'entries' table.")
            return

        src_entries = src_conn.execute(
            "SELECT english_term, english_term_normalized, chinese_translations, "
            "review_status, source, first_letter, term_length FROM entries"
        ).fetchall()

        conn = get_connection()
        try:
            # Build sets of normalized terms
            src_norms = {r["english_term_normalized"] for r in src_entries}
            cur = conn.execute("SELECT english_term_normalized FROM entries")
            dst_norms = {r["english_term_normalized"] for r in cur.fetchall()}

            # Update existing + insert new
            for src_row in src_entries:
                norm = src_row["english_term_normalized"]
                results["total_src"] += 1
                cur = conn.execute(
                    "SELECT id FROM entries WHERE english_term_normalized = ?", (norm,)
                )
                existing = cur.fetchone()
                if existing:
                    conn.execute(
                        """UPDATE entries SET english_term=?, chinese_translations=?,
                           review_status=?, source=?, first_letter=?, term_length=?,
                           updated_at=datetime('now') WHERE id=?""",
                        (src_row["english_term"], src_row["chinese_translations"],
                         src_row["review_status"], src_row["source"],
                         src_row["first_letter"], src_row["term_length"],
                         existing["id"])
                    )
                    results["updated"] += 1
                else:
                    conn.execute(
                        """INSERT INTO entries (english_term, english_term_normalized,
                           chinese_translations, review_status, source, first_letter,
                           term_length) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (src_row["english_term"], norm, src_row["chinese_translations"],
                         src_row["review_status"], src_row["source"],
                         src_row["first_letter"], src_row["term_length"])
                    )
                    results["added"] += 1

            # Delete entries not in source
            to_remove = dst_norms - src_norms
            for norm in to_remove:
                conn.execute("DELETE FROM entries WHERE english_term_normalized = ?", (norm,))
            results["removed"] = len(to_remove)

            conn.commit()
        except Exception as e:
            results["errors"].append(str(e))
        finally:
            conn.close()
    finally:
        src_conn.close()


def _add_new_from_csv(csv_path: str, results: dict):
    """Add entries from CSV that don't exist in current DB."""
    rows = _parse_csv_rows(csv_path)
    if not rows:
        return

    conn = get_connection()
    try:
        for r in rows:
            norm = r["english_term_normalized"]
            cur = conn.execute("SELECT id FROM entries WHERE english_term_normalized = ?", (norm,))
            if cur.fetchone():
                continue  # already exists

            zh = r.get("chinese_translations", "")
            status = r.get("review_status", "llm_pending_review")
            en = r.get("english_term", norm)
            first_letter = norm[0].upper() if norm and norm[0].isalpha() else "#"

            conn.execute(
                """INSERT INTO entries (english_term, english_term_normalized,
                   chinese_translations, review_status, source, first_letter, term_length)
                   VALUES (?, ?, ?, ?, 'imo_extracted', ?, ?)""",
                (en, norm, zh, status, first_letter, len(norm.split()))
            )
            results["added"] += 1
        conn.commit()
    except Exception as e:
        results["errors"].append(str(e))
    finally:
        conn.close()


def _remove_unmatched_from_csv(csv_path: str, results: dict):
    """Delete entries in current DB that are NOT in the CSV."""
    rows = _parse_csv_rows(csv_path)
    if not rows:
        return

    csv_norms = {r["english_term_normalized"] for r in rows}

    conn = get_connection()
    try:
        cur = conn.execute("SELECT english_term_normalized FROM entries")
        dst_norms = {r["english_term_normalized"] for r in cur.fetchall()}

        to_remove = dst_norms - csv_norms
        for norm in to_remove:
            conn.execute("DELETE FROM entries WHERE english_term_normalized = ?", (norm,))
        results["removed"] = len(to_remove)
        conn.commit()
    except Exception as e:
        results["errors"].append(str(e))
    finally:
        conn.close()


def _parse_csv_rows(csv_path: str) -> list[dict]:
    """Parse CSV file into list of {english_term_normalized, review_status, ...} dicts."""
    rows = []
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = [h.strip() for h in next(reader)]

        col_map = {}
        for i, h in enumerate(header):
            col_map[h.lower()] = i

        norm_col = col_map.get("english_term_normalized")
        en_col = col_map.get("english_term")
        status_col = col_map.get("review_status")
        zh_col = col_map.get("chinese_translations")

        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue
            first = row[0].strip() if row[0] else ""
            if first.startswith("==="):
                continue

            norm = row[norm_col].strip() if norm_col is not None and norm_col < len(row) else ""
            if not norm and en_col is not None and en_col < len(row):
                norm = row[en_col].strip().lower()
            if not norm:
                continue

            status = row[status_col].strip() if status_col is not None and status_col < len(row) else ""
            zh = row[zh_col].strip() if zh_col is not None and zh_col < len(row) else ""
            en = row[en_col].strip() if en_col is not None and en_col < len(row) else norm

            rows.append({
                "english_term": en,
                "english_term_normalized": norm,
                "review_status": status,
                "chinese_translations": zh,
            })
    return rows


# ── High-Frequency Terms Extraction ──

@app.get("/terms", response_class=HTMLResponse)
async def terms_page(request: Request):
    """High-frequency term extraction page: upload batch, extract with LLM, export/import."""
    return render_template("terms.html", {
        "request": request,
        "active_page": "terms",
    })


# ── Translate ──

@app.get("/translate", response_class=HTMLResponse)
async def translate_page(request: Request):
    return render_template("translate.html", {"request": request, "active_page": "translate"})


@app.get("/translate/history", response_class=HTMLResponse)
async def translate_history_page(request: Request):
    return render_template("translate_history.html", {"request": request, "active_page": "translate_history"})


# ── Sources ──

@app.get("/sources", response_class=HTMLResponse)
async def sources_page(request: Request):
    return render_template("sources.html", {"request": request, "active_page": "sources"})


# ── Settings ──

@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    return render_template("settings.html", {"request": request, "active_page": "settings"})


if __name__ == "__main__":
    import sys
    import uvicorn
    if sys.platform.startswith("win"):
        policy_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if policy_cls is not None:
            asyncio.set_event_loop_policy(policy_cls())
    uvicorn.run(app, host="0.0.0.0", port=8765, reload=True)
