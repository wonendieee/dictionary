"""Database access layer for the review interface."""
import json
import sqlite3
from pathlib import Path

from .paths import get_project_root

DB_PATH = get_project_root() / "data" / "merged_dictionary.db"

REQUIRED_IMO_TERMS = (
    {
        "term": "authorities",
        "translation": "主管机关",
    },
)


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


# ═══════════════════════════════════════════════════════════════
#  Migration / seeding
# ═══════════════════════════════════════════════════════════════

def run_migrations(conn: sqlite3.Connection):
    """Create new tables if they don't exist."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sources (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            name         TEXT NOT NULL UNIQUE,
            display_name TEXT,
            parent_id    INTEGER REFERENCES sources(id),
            created_at   TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS translation_jobs (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            filename            TEXT NOT NULL,
            file_type           TEXT NOT NULL,
            file_size_bytes     INTEGER,
            source_lang         TEXT NOT NULL DEFAULT 'en',
            target_lang         TEXT NOT NULL DEFAULT 'zh',
            glossary_sources    TEXT NOT NULL DEFAULT '[]',
            output_formats      TEXT NOT NULL DEFAULT '["original","bilingual"]',
            status              TEXT NOT NULL DEFAULT 'pending',
            progress            REAL DEFAULT 0.0,
            progress_stage      TEXT DEFAULT 'parsing',
            progress_current    INTEGER DEFAULT 0,
            progress_total      INTEGER DEFAULT 0,
            progress_message    TEXT DEFAULT '',
            error_message       TEXT,
            parsed_text         TEXT,
            term_map_used       TEXT,
            output_original_path TEXT,
            output_bilingual_path TEXT,
            total_terms_matched INTEGER DEFAULT 0,
            llm_tokens_used     INTEGER DEFAULT 0,
            quality_notes       TEXT DEFAULT '[]',
            progress_log        TEXT DEFAULT '',
            validation_result   TEXT DEFAULT '{}',
            fallback_used       INTEGER DEFAULT 0,
            created_at          TEXT DEFAULT (datetime('now')),
            completed_at        TEXT
        );

        CREATE TABLE IF NOT EXISTS term_matches (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id      INTEGER REFERENCES translation_jobs(id),
            term        TEXT,
            translation TEXT,
            confidence  TEXT NOT NULL,
            match_type  TEXT NOT NULL,
            count       INTEGER DEFAULT 1,
            created_at  TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS extraction_jobs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            file_list       TEXT NOT NULL DEFAULT '[]',
            total_files     INTEGER DEFAULT 0,
            total_size_bytes INTEGER DEFAULT 0,
            status          TEXT NOT NULL DEFAULT 'pending',
            progress        REAL DEFAULT 0.0,
            progress_log    TEXT DEFAULT '',
            parsed_text     TEXT,
            total_terms     INTEGER DEFAULT 0,
            created_at      TEXT DEFAULT (datetime('now')),
            completed_at    TEXT
        );

        CREATE TABLE IF NOT EXISTS extraction_terms (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id      INTEGER REFERENCES extraction_jobs(id),
            term        TEXT NOT NULL,
            translation TEXT DEFAULT '',
            frequency   INTEGER DEFAULT 0,
            doc_count   INTEGER DEFAULT 0,
            UNIQUE(job_id, term)
        );
    """)

    # Add new columns to existing tables if missing.
    try:
        conn.execute("ALTER TABLE imo_terms ADD COLUMN subcategory TEXT")
    except sqlite3.OperationalError:
        pass

    # extraction_terms columns added for post-LLM filtering pipeline
    extraction_term_columns = {
        "score": "REAL DEFAULT 0.0",
        "is_acronym": "INTEGER DEFAULT 0",
        "word_count": "INTEGER DEFAULT 1",
        "sample_contexts": "TEXT DEFAULT ''",
    }
    for col, definition in extraction_term_columns.items():
        try:
            conn.execute(
                f"ALTER TABLE extraction_terms ADD COLUMN {col} {definition}"
            )
        except sqlite3.OperationalError:
            pass

    translation_job_columns = {
        "progress_log": "TEXT DEFAULT ''",
        "translation_font": "TEXT",
        "quality_notes": "TEXT DEFAULT '[]'",
        "progress_stage": "TEXT DEFAULT 'parsing'",
        "progress_current": "INTEGER DEFAULT 0",
        "progress_total": "INTEGER DEFAULT 0",
        "progress_message": "TEXT DEFAULT ''",
        "validation_result": "TEXT DEFAULT '{}'",
        "fallback_used": "INTEGER DEFAULT 0",
    }
    for column, definition in translation_job_columns.items():
        try:
            conn.execute(
                f"ALTER TABLE translation_jobs ADD COLUMN {column} {definition}"
            )
        except sqlite3.OperationalError:
            pass


def seed_sources(conn: sqlite3.Connection):
    """Insert default sources if sources table is empty."""
    cur = conn.execute("SELECT COUNT(*) FROM sources")
    if cur.fetchone()[0] > 0:
        return
    conn.execute(
        "INSERT INTO sources (name, display_name) VALUES ('maritime_dict', '航海及海运专业词汇')"
    )
    conn.execute(
        "INSERT INTO sources (name, display_name) VALUES ('imo_extracted', 'IMO 公约术语')"
    )
    conn.execute(
        "INSERT INTO sources (name, display_name, parent_id) "
        "VALUES ('MSC', '海上安全委员会', (SELECT id FROM sources WHERE name='imo_extracted'))"
    )
    # Set subcategory for existing MSC terms
    conn.execute(
        "UPDATE imo_terms SET subcategory='MSC' WHERE is_msc=1"
    )
    conn.commit()


def seed_required_imo_terms(conn: sqlite3.Connection):
    """Ensure manually approved IMO glossary entries required by translation policy."""
    for item in REQUIRED_IMO_TERMS:
        term = item["term"].strip()
        normalized = term.lower()
        translation = item["translation"].strip()
        first_letter = normalized[0].upper() if normalized and normalized[0].isalpha() else "#"

        row = conn.execute(
            """SELECT it.id AS imo_id, e.id AS entry_id, e.source
               FROM imo_terms it
               JOIN entries e ON e.id = it.merged_entry_id
               WHERE lower(it.term) = ?
               ORDER BY CASE e.source WHEN 'imo_extracted' THEN 0 WHEN 'both' THEN 1 ELSE 2 END
               LIMIT 1""",
            (normalized,),
        ).fetchone()

        if row:
            source = "both" if row["source"] == "maritime_dict" else row["source"]
            conn.execute(
                """UPDATE entries
                   SET chinese_translations = ?, review_status = 'approved',
                       source = ?, updated_at = datetime('now')
                   WHERE id = ?""",
                (translation, source, row["entry_id"]),
            )
            conn.execute(
                """UPDATE imo_terms
                   SET llm_translation = ?, translation_status = 'approved',
                       model_used = 'manual'
                   WHERE id = ?""",
                (translation, row["imo_id"]),
            )
            continue

        entry = conn.execute(
            """SELECT id FROM entries
               WHERE english_term_normalized = ? AND source IN ('imo_extracted', 'both')
               ORDER BY CASE source WHEN 'imo_extracted' THEN 0 ELSE 1 END
               LIMIT 1""",
            (normalized,),
        ).fetchone()

        if entry:
            entry_id = entry["id"]
            conn.execute(
                """UPDATE entries
                   SET chinese_translations = ?, review_status = 'approved',
                       updated_at = datetime('now')
                   WHERE id = ?""",
                (translation, entry_id),
            )
        else:
            cur = conn.execute(
                """INSERT INTO entries (
                       english_term, english_term_normalized, chinese_translations,
                       translation_count, first_letter, source, review_status, term_length
                   )
                   VALUES (?, ?, ?, 1, ?, 'imo_extracted', 'approved', ?)""",
                (term, normalized, translation, first_letter, len(normalized.split())),
            )
            entry_id = cur.lastrowid

        conn.execute(
            """INSERT INTO imo_terms (
                   term, total_freq, doc_count, score, llm_translation,
                   translation_status, model_used, is_acronym, sample_contexts,
                   merged_entry_id, is_msc, subcategory
               )
               VALUES (?, 0, 0, 0.0, ?, 'approved', 'manual', 0, ?, ?, 0, NULL)""",
            (
                normalized,
                translation,
                "Manual IMO glossary entry required by translation policy.",
                entry_id,
            ),
        )

    conn.commit()


# ═══════════════════════════════════════════════════════════════
#  Source accessors
# ═══════════════════════════════════════════════════════════════

def get_sources_tree(conn: sqlite3.Connection) -> list[dict]:
    """Get sources as nested tree with term counts."""
    sources = conn.execute(
        "SELECT s.*, "
        "CASE WHEN s.parent_id IS NULL THEN "
        "  (SELECT COUNT(*) FROM entries WHERE source = s.name) "
        "ELSE "
        "  (SELECT COUNT(*) FROM entries e "
        "   JOIN imo_terms it ON it.merged_entry_id = e.id "
        "   WHERE e.source = (SELECT name FROM sources WHERE id = s.parent_id) "
        "   AND it.subcategory = s.name AND it.is_msc = 1) "
        "END as term_count "
        "FROM sources s ORDER BY s.parent_id NULLS FIRST, s.name"
    ).fetchall()
    sources = [dict(row) for row in sources]
    # Build tree
    roots = [s for s in sources if s["parent_id"] is None]
    for root in roots:
        root["children"] = [s for s in sources if s["parent_id"] == root["id"]]
    return roots


def create_source(conn: sqlite3.Connection, name: str, display_name: str | None, parent_id: int | None) -> int:
    cur = conn.execute(
        "INSERT INTO sources (name, display_name, parent_id) VALUES (?, ?, ?)",
        (name, display_name, parent_id)
    )
    conn.commit()
    return cur.lastrowid


def delete_source(conn: sqlite3.Connection, source_id: int):
    """Delete source. If it has children, delete them too (cascade)."""
    children = conn.execute("SELECT id FROM sources WHERE parent_id=?", (source_id,)).fetchall()
    for child in children:
        delete_source(conn, child["id"])
    conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
    conn.commit()


def get_source_terms(
    conn: sqlite3.Connection, source_name: str, subcategory: str | None,
    page: int = 1, per_page: int = 50
) -> tuple[list[dict], int]:
    """Get paginated terms for a source, optionally filtered by subcategory."""
    offset = (page - 1) * per_page
    params: list = []
    conditions = ["e.source = ?"]
    params.append(source_name)

    if subcategory:
        conditions.append("it.subcategory = ?")
        params.append(subcategory)

    where = " AND ".join(conditions)
    total = conn.execute(
        f"SELECT COUNT(*) FROM entries e LEFT JOIN imo_terms it ON it.merged_entry_id=e.id WHERE {where}",
        params
    ).fetchone()[0]

    rows = conn.execute(
        f"SELECT e.*, it.subcategory FROM entries e "
        f"LEFT JOIN imo_terms it ON it.merged_entry_id=e.id "
        f"WHERE {where} ORDER BY e.english_term_normalized LIMIT ? OFFSET ?",
        params + [per_page, offset]
    ).fetchall()
    return [dict(r) for r in rows], total


# ═══════════════════════════════════════════════════════════════
#  Translation job accessors
# ═══════════════════════════════════════════════════════════════

def create_job(conn: sqlite3.Connection, filename: str, file_type: str, file_size: int,
               source_lang: str, target_lang: str, glossary_sources: str, output_formats: str) -> int:
    cur = conn.execute(
        """INSERT INTO translation_jobs (filename, file_type, file_size_bytes,
           source_lang, target_lang, glossary_sources, output_formats)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (filename, file_type, file_size, source_lang, target_lang, glossary_sources, output_formats)
    )
    conn.commit()
    return cur.lastrowid


def get_job(conn: sqlite3.Connection, job_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM translation_jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row else None


def update_job_progress(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    status: str,
    stage: str,
    current: int = 0,
    total: int = 0,
    message: str = "",
    fallback_used: bool | None = None,
    allow_retry_update: bool = False,
):
    """Persist structured progress without allowing stale updates to rewind it."""
    from app.services.translation_progress import stage_progress

    calculated_progress = stage_progress(stage, current, total)
    row = conn.execute(
        "SELECT progress FROM translation_jobs WHERE id=?", (job_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Translation job {job_id} does not exist")

    previous_progress = float(row["progress"] or 0.0)
    if (
        calculated_progress + 1e-9 < previous_progress
        and not allow_retry_update
    ):
        return

    assignments = [
        "status=?",
        "progress=?",
        "progress_stage=?",
        "progress_current=?",
        "progress_total=?",
        "progress_message=?",
    ]
    params: list = [
        status,
        max(previous_progress, calculated_progress),
        stage,
        max(0, int(current)),
        max(0, int(total)),
        message,
    ]
    if fallback_used is not None:
        assignments.append("fallback_used=?")
        params.append(1 if fallback_used else 0)
    if status == "completed":
        assignments.append("completed_at=datetime('now')")

    params.append(job_id)
    conn.execute(
        f"UPDATE translation_jobs SET {', '.join(assignments)} WHERE id=?", params
    )
    conn.commit()


def update_job_status(conn: sqlite3.Connection, job_id: int, status: str,
                      progress: float | None = None, error: str | None = None):
    if status == "completed":
        row = conn.execute(
            "SELECT file_type FROM translation_jobs WHERE id=?", (job_id,)
        ).fetchone()
        if row is not None and row["file_type"] == "pdf":
            raise ValueError("Use complete_translation_job for completed PDF jobs")
    parts = ["status = ?"]
    params: list = [status]
    if progress is not None:
        parts.append("progress = ?")
        params.append(progress)
    if error is not None:
        parts.append("error_message = ?")
        params.append(error)
    if status == "completed":
        parts.append("completed_at = datetime('now')")
    params.append(job_id)
    conn.execute(f"UPDATE translation_jobs SET {', '.join(parts)} WHERE id=?", params)
    conn.commit()


def update_job_outputs(conn: sqlite3.Connection, job_id: int,
                       original_path: str | None, bilingual_path: str | None,
                       parsed_text: str | None, term_map_used: str | None,
                       terms_matched: int, tokens_used: int,
                       quality_notes: str | None = None):
    conn.execute(
        """UPDATE translation_jobs SET output_original_path=?, output_bilingual_path=?,
           parsed_text=?, term_map_used=?, total_terms_matched=?, llm_tokens_used=?,
           quality_notes=COALESCE(?, quality_notes)
           WHERE id=?""",
        (original_path, bilingual_path, parsed_text, term_map_used,
         terms_matched, tokens_used, quality_notes, job_id)
    )
    conn.commit()


def complete_translation_job(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    original_path: str | None,
    bilingual_path: str | None,
    parsed_text: str,
    term_map_used: str,
    terms_matched: int,
    tokens_used: int,
    quality_notes: str,
    validation_result: str,
    fallback_used: bool,
):
    """Atomically publish only a PDF job whose final artifact passed validation."""
    validation = json.loads(validation_result)
    if validation.get("valid") is not True:
        raise ValueError(
            "Cannot complete translation job without passing validation"
        )
    conn.execute(
        """UPDATE translation_jobs SET output_original_path=?,
           output_bilingual_path=?, parsed_text=?, term_map_used=?,
           total_terms_matched=?, llm_tokens_used=?, quality_notes=?,
           validation_result=?, fallback_used=?, status='completed',
           progress=1.0, progress_stage='completed', progress_current=1,
           progress_total=1, progress_message='Translation complete',
           error_message=NULL, completed_at=datetime('now') WHERE id=?""",
        (
            original_path,
            bilingual_path,
            parsed_text,
            term_map_used,
            terms_matched,
            tokens_used,
            quality_notes,
            validation_result,
            1 if fallback_used else 0,
            job_id,
        ),
    )
    conn.commit()


def get_job_history(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM translation_jobs ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def delete_job(conn: sqlite3.Connection, job_id: int):
    conn.execute("DELETE FROM term_matches WHERE job_id=?", (job_id,))
    conn.execute("DELETE FROM translation_jobs WHERE id=?", (job_id,))
    conn.commit()


def save_term_matches(conn: sqlite3.Connection, job_id: int, matches: list[dict]):
    for m in matches:
        conn.execute(
            "INSERT INTO term_matches (job_id, term, translation, confidence, match_type, count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, m["term"], m["translation"], m["confidence"], m["match_type"], m["count"])
        )
    conn.commit()


def get_job_term_frequencies(conn: sqlite3.Connection, job_id: int) -> list[dict]:
    """Get high-frequency terms extracted from a specific translation job batch."""
    rows = conn.execute(
        """SELECT term, translation, SUM(count) as total_count, confidence, match_type
           FROM term_matches WHERE job_id = ?
           GROUP BY term ORDER BY total_count DESC""",
        (job_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_jobs_with_term_stats(conn: sqlite3.Connection) -> list[dict]:
    """Get all jobs that have term extraction data, with summary stats."""
    rows = conn.execute(
        """SELECT j.id, j.filename, j.file_type, j.status,
                  COUNT(DISTINCT tm.term) as unique_terms,
                  SUM(tm.count) as total_matches,
                  j.created_at
           FROM translation_jobs j
           JOIN term_matches tm ON tm.job_id = j.id
           GROUP BY j.id
           ORDER BY j.created_at DESC"""
    ).fetchall()
    return [dict(r) for r in rows]


# ═══════════════════════════════════════════════════════════════
#  Extraction job accessors
# ═══════════════════════════════════════════════════════════════

def create_extraction_job(conn: sqlite3.Connection, file_infos: list[dict],
                          total_size: int) -> int:
    cur = conn.execute(
        """INSERT INTO extraction_jobs (file_list, total_files, total_size_bytes)
           VALUES (?, ?, ?)""",
        (json.dumps(file_infos), len(file_infos), total_size),
    )
    conn.commit()
    return cur.lastrowid


def get_extraction_job(conn: sqlite3.Connection, job_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM extraction_jobs WHERE id=?", (job_id,)
    ).fetchone()
    return dict(row) if row else None


def update_extraction_job(conn: sqlite3.Connection, job_id: int, status: str,
                          progress: float | None = None, total_terms: int | None = None):
    parts = ["status = ?"]
    params: list = [status]
    if progress is not None:
        parts.append("progress = ?")
        params.append(progress)
    if total_terms is not None:
        parts.append("total_terms = ?")
        params.append(total_terms)
    if status == "completed":
        parts.append("completed_at = datetime('now')")
    params.append(job_id)
    conn.execute(
        f"UPDATE extraction_jobs SET {', '.join(parts)} WHERE id=?", params
    )
    conn.commit()


def _ensure_extraction_term_columns(conn: sqlite3.Connection):
    """Add new columns to extraction_terms if missing (survives no-restart)."""
    columns = {
        "score": "REAL DEFAULT 0.0",
        "is_acronym": "INTEGER DEFAULT 0",
        "word_count": "INTEGER DEFAULT 1",
        "sample_contexts": "TEXT DEFAULT ''",
    }
    for col, definition in columns.items():
        try:
            conn.execute(f"ALTER TABLE extraction_terms ADD COLUMN {col} {definition}")
        except sqlite3.OperationalError:
            pass


def save_extraction_terms(conn: sqlite3.Connection, job_id: int, terms: list[dict]):
    _ensure_extraction_term_columns(conn)
    conn.execute("DELETE FROM extraction_terms WHERE job_id=?", (job_id,))
    for t in terms:
        conn.execute(
            """INSERT OR REPLACE INTO extraction_terms
               (job_id, term, translation, frequency, doc_count,
                score, is_acronym, word_count, sample_contexts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, t["term"], t.get("translation", ""),
             t.get("frequency", 0), t.get("doc_count", 0),
             t.get("score", 0.0), int(t.get("is_acronym", False)),
             t.get("word_count", 1),
             " | ".join(t.get("sample_contexts", []))),
        )
    conn.commit()


def get_extraction_terms(conn: sqlite3.Connection, job_id: int) -> list[dict]:
    _ensure_extraction_term_columns(conn)
    rows = conn.execute(
        """SELECT term, translation, frequency, doc_count,
                  score, is_acronym, word_count, sample_contexts
           FROM extraction_terms WHERE job_id = ?
           ORDER BY score DESC""",
        (job_id,),
    ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["is_acronym"] = bool(d.get("is_acronym", 0))
        d["sample_contexts"] = (
            d.get("sample_contexts", "").split(" | ")
            if d.get("sample_contexts") else []
        )
        result.append(d)
    return result


def get_extraction_jobs_list(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT id, status, total_files, total_terms, total_size_bytes,
                  file_list, created_at, completed_at
           FROM extraction_jobs ORDER BY created_at DESC LIMIT 50"""
    ).fetchall()
    return [dict(r) for r in rows]


def delete_extraction_job(conn: sqlite3.Connection, job_id: int):
    conn.execute("DELETE FROM extraction_terms WHERE job_id=?", (job_id,))
    conn.execute("DELETE FROM extraction_jobs WHERE id=?", (job_id,))
    conn.commit()
