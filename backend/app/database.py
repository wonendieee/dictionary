"""Database access layer for the review interface."""
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "merged_dictionary.db"


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def get_stats(conn: sqlite3.Connection) -> dict:
    """Get dictionary statistics."""
    stats = {}
    cur = conn.execute("SELECT COUNT(*) as total FROM entries")
    stats["total_entries"] = cur.fetchone()["total"]

    cur = conn.execute(
        "SELECT review_status, COUNT(*) as count FROM entries "
        "GROUP BY review_status ORDER BY count DESC"
    )
    stats["by_status"] = {row["review_status"]: row["count"] for row in cur.fetchall()}

    cur = conn.execute(
        "SELECT source, COUNT(*) as count FROM entries "
        "GROUP BY source ORDER BY count DESC"
    )
    stats["by_source"] = {row["source"]: row["count"] for row in cur.fetchall()}

    return stats


def _has_imo_terms_table(conn: sqlite3.Connection) -> bool:
    """Check if imo_terms table exists in the database."""
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='imo_terms'"
    )
    return cur.fetchone() is not None


def get_pending_terms(
    conn: sqlite3.Connection,
    page: int = 1,
    per_page: int = 50,
    status_filter: str = "llm_pending_review",
    sort_by: str = "freq",
    order: str = "desc",
    source_filter: str = "",
    letter: str | None = None,
) -> tuple[list[dict], int]:
    """Get paginated list of terms pending review, optionally filtered by source and letter."""
    offset = (page - 1) * per_page

    conditions = ["e.review_status = ?"]
    params = [status_filter]

    if letter:
        conditions.append("e.first_letter = ?")
        params.append(letter.upper())
    if source_filter == "msc":
        conditions.append("it.is_msc = 1")
    elif source_filter:
        conditions.append("e.source = ?")
        params.append(source_filter)

    where = " AND ".join(conditions)

    if source_filter == "msc":
        cur = conn.execute(
            f"SELECT COUNT(*) as total FROM entries e JOIN imo_terms it ON it.merged_entry_id=e.id WHERE {where}", params
        )
    else:
        cur = conn.execute(
            f"SELECT COUNT(*) as total FROM entries e LEFT JOIN imo_terms it ON it.merged_entry_id=e.id WHERE {where}", params
        )
    total = cur.fetchone()["total"]

    sort_map = {
        "term": "e.english_term_normalized",
        "freq": "COALESCE(it.total_freq, 0)",
        "docs": "COALESCE(it.doc_count, 0)",
    }
    sort_col = sort_map.get(sort_by, "COALESCE(it.total_freq, 0)")
    order_dir = "DESC" if order == "desc" else "ASC"

    cur = conn.execute(
        f"""SELECT e.*, it.total_freq, it.doc_count, it.score, it.sample_contexts,
                  it.llm_translation as imo_llm_translation, it.is_msc
           FROM entries e
           LEFT JOIN imo_terms it ON it.merged_entry_id = e.id
           WHERE {where}
           ORDER BY {sort_col} {order_dir}
           LIMIT ? OFFSET ?""",
        params + [per_page, offset]
    )
    terms = [dict(row) for row in cur.fetchall()]
    return terms, total


def get_term_detail(conn: sqlite3.Connection, entry_id: int) -> dict | None:
    """Get detailed view of a single term."""
    if _has_imo_terms_table(conn):
        cur = conn.execute(
            """SELECT e.*, it.total_freq, it.doc_count, it.score, it.sample_contexts,
                      it.llm_translation as imo_llm_translation, it.model_used
               FROM entries e
               LEFT JOIN imo_terms it ON it.merged_entry_id = e.id
               WHERE e.id = ?""",
            (entry_id,)
        )
    else:
        cur = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,))
    row = cur.fetchone()
    return dict(row) if row else None


def approve_term(conn: sqlite3.Connection, entry_id: int, translation: str | None = None):
    """Approve a term's translation. Optionally update the translation first."""
    if translation:
        conn.execute(
            "UPDATE entries SET review_status = 'approved', chinese_translations = ?, "
            "updated_at = datetime('now') WHERE id = ?",
            (translation, entry_id)
        )
    else:
        conn.execute(
            "UPDATE entries SET review_status = 'approved', "
            "updated_at = datetime('now') WHERE id = ?",
            (entry_id,)
        )
    conn.commit()


def reject_term(conn: sqlite3.Connection, entry_id: int):
    """Reject a term (mark as rejected, keep in DB but exclude from active dict)."""
    conn.execute(
        "UPDATE entries SET review_status = 'rejected', "
        "updated_at = datetime('now') WHERE id = ?",
        (entry_id,)
    )
    conn.commit()


def get_all_terms(
    conn: sqlite3.Connection,
    page: int = 1,
    per_page: int = 50,
    letter: str | None = None,
    source: str | None = None,
    status_filter: str | None = None,
    sort_by: str = "term",
    order: str = "asc",
) -> tuple[list[dict], int]:
    """Get paginated list of all entries, optionally filtered and sorted."""
    offset = (page - 1) * per_page
    conditions = []
    params = []

    if letter:
        conditions.append("first_letter = ?")
        params.append(letter.upper())
    if source == "msc":
        if _has_imo_terms_table(conn):
            conditions.append("e.source = 'imo_extracted' AND it.is_msc = 1")
    elif source:
        conditions.append("source = ?")
        params.append(source)
    if status_filter:
        conditions.append("review_status = ?")
        params.append(status_filter)

    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    if source == "msc":
        cur = conn.execute(f"SELECT COUNT(*) as total FROM entries e JOIN imo_terms it ON it.merged_entry_id=e.id{where}", params)
    else:
        cur = conn.execute(f"SELECT COUNT(*) as total FROM entries{where}", params)
    total = cur.fetchone()["total"]

    # Build ORDER BY
    sort_map = {
        "term": "e.english_term_normalized",
        "freq": "COALESCE(it.total_freq, 0)",
        "docs": "COALESCE(it.doc_count, 0)",
        "source": "e.source",
        "status": "e.review_status",
    }
    sort_col = sort_map.get(sort_by, "e.english_term_normalized")
    order_dir = "DESC" if order == "desc" else "ASC"

    if _has_imo_terms_table(conn):
        cur = conn.execute(
            f"""SELECT e.*, it.total_freq, it.doc_count, it.score, it.is_msc
               FROM entries e
               LEFT JOIN imo_terms it ON it.merged_entry_id = e.id
               {where}
               ORDER BY {sort_col} {order_dir}
               LIMIT ? OFFSET ?""",
            params + [per_page, offset]
        )
    else:
        cur = conn.execute(
            f"""SELECT e.* FROM entries e
               {where}
               ORDER BY {sort_col} {order_dir}
               LIMIT ? OFFSET ?""",
            params + [per_page, offset]
        )
    terms = [dict(row) for row in cur.fetchall()]
    return terms, total


def update_term(conn: sqlite3.Connection, entry_id: int, english_term: str, chinese_translation: str):
    """Update an entry's English term and Chinese translation."""
    conn.execute(
        """UPDATE entries SET english_term = ?, english_term_normalized = ?,
           chinese_translations = ?, updated_at = datetime('now') WHERE id = ?""",
        (english_term, english_term.lower().strip(), chinese_translation, entry_id)
    )
    conn.commit()


def get_letters_distribution(conn: sqlite3.Connection) -> list[dict]:
    """Get count of entries per first letter."""
    cur = conn.execute(
        "SELECT first_letter, COUNT(*) as count FROM entries "
        "GROUP BY first_letter ORDER BY first_letter"
    )
    return [dict(row) for row in cur.fetchall()]


def search_terms(conn: sqlite3.Connection, query: str, limit: int = 50) -> list[dict]:
    """Full-text search via FTS5."""
    safe_query = query.replace('"', '""')
    cur = conn.execute(
        """SELECT e.*, rank
           FROM entries_fts fts
           JOIN entries e ON e.id = fts.rowid
           WHERE entries_fts MATCH ?
           ORDER BY rank
           LIMIT ?""",
        (f'"{safe_query}"', limit)
    )
    return [dict(row) for row in cur.fetchall()]
