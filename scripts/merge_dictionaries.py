"""
Step 4: Merge maritime dictionary + IMO extracted terms into a unified SQLite FTS5 database.
Handles deduplication, conflict resolution, and source tracking.
"""
import csv
import re
import sqlite3
import logging
from pathlib import Path
from collections import defaultdict

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
MARITIME_DICT = PROJECT_ROOT / "data" / "dictionary_cleaned.txt"
EXTRACTED_TERMS = DATA_DIR / "terms_with_translations.csv"
DB_FILE = DATA_DIR / "merged_dictionary.db"


def normalize_term(term: str) -> str:
    """Normalize a term for comparison: lowercase, strip, normalize whitespace."""
    term = term.strip().lower()
    term = re.sub(r'\s+', ' ', term)           # collapse whitespace
    term = term.replace('\xa0', ' ')            # non-breaking space → space
    term = re.sub(r'[,.。，；;:：()（）\[\]]+$', '', term)  # strip trailing punct
    term = re.sub(r'^[,.。，；;:：()（）\[\]]+', '', term)  # strip leading punct
    term = term.strip()
    return term


def load_maritime_dict(path: Path) -> dict[str, list[str]]:
    """Load the 195K maritime dictionary.
    Returns: {normalized_english_term: [chinese_translations]}
    """
    entries = defaultdict(list)
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t", 1)
            if len(parts) == 2:
                en = normalize_term(parts[0])
                zh = parts[1].strip()
                if en and zh:
                    entries[en].append(zh)
    logger.info(f"Loaded {len(entries)} unique entries from maritime dictionary")
    return entries


def load_extracted_terms(path: Path) -> list[dict]:
    """Load LLM-translated extracted terms."""
    terms = []
    with open(path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            terms.append(row)
    logger.info(f"Loaded {len(terms)} extracted terms with LLM translations")
    return terms


def create_database(db_path: Path):
    """Create SQLite database with FTS5 support."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")

    conn.executescript("""
        -- Core dictionary entries
        CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            english_term TEXT NOT NULL,
            english_term_normalized TEXT NOT NULL,
            chinese_translations TEXT NOT NULL,
            translation_count INTEGER NOT NULL DEFAULT 1,
            first_letter TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'maritime_dict',
            review_status TEXT NOT NULL DEFAULT 'approved',
            domain TEXT DEFAULT NULL,
            term_length INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_entries_first_letter ON entries(first_letter);
        CREATE INDEX IF NOT EXISTS idx_entries_source ON entries(source);
        CREATE INDEX IF NOT EXISTS idx_entries_review ON entries(review_status);

        -- FTS5 virtual table for full-text search
        CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
            english_term,
            chinese_translations,
            content='entries',
            content_rowid='id',
            prefix='1,2,3',
            tokenize='unicode61 remove_diacritics 2'
        );

        -- Triggers to keep FTS5 in sync
        CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
            INSERT INTO entries_fts(rowid, english_term, chinese_translations)
            VALUES (new.id, new.english_term, new.chinese_translations);
        END;

        CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
            INSERT INTO entries_fts(entries_fts, rowid, english_term, chinese_translations)
            VALUES ('delete', old.id, old.english_term, old.chinese_translations);
        END;

        CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
            INSERT INTO entries_fts(entries_fts, rowid, english_term, chinese_translations)
            VALUES ('delete', old.id, old.english_term, old.chinese_translations);
            INSERT INTO entries_fts(rowid, english_term, chinese_translations)
            VALUES (new.id, new.english_term, new.chinese_translations);
        END;

        -- IMO extracted terms with their metadata
        CREATE TABLE IF NOT EXISTS imo_terms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            term TEXT NOT NULL,
            total_freq INTEGER DEFAULT 0,
            doc_count INTEGER DEFAULT 0,
            score REAL DEFAULT 0.0,
            llm_translation TEXT,
            translation_status TEXT,
            model_used TEXT,
            is_acronym INTEGER DEFAULT 0,
            sample_contexts TEXT,
            merged_entry_id INTEGER REFERENCES entries(id),
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_imo_terms_score ON imo_terms(score DESC);
        CREATE INDEX IF NOT EXISTS idx_imo_terms_merged ON imo_terms(merged_entry_id);

        -- Review queue for pending translations
        CREATE VIEW IF NOT EXISTS pending_review AS
        SELECT * FROM entries WHERE review_status IN ('llm_pending_review', 'needs_review')
        ORDER BY created_at DESC;

        -- Statistics view
        CREATE VIEW IF NOT EXISTS dict_stats AS
        SELECT
            source,
            review_status,
            COUNT(*) as count
        FROM entries
        GROUP BY source, review_status;
    """)

    conn.commit()
    return conn


def merge_and_import(
    conn: sqlite3.Connection,
    maritime_dict: dict[str, list[str]],
    extracted_terms: list[dict],
):
    """Merge maritime dictionary with extracted terms and import into database."""
    cursor = conn.cursor()

    # ── Phase 1: Import maritime dictionary ──
    logger.info("Importing maritime dictionary entries...")
    maritime_count = 0
    batch = []
    for en_term, zh_list in maritime_dict.items():
        zh_combined = " | ".join(zh_list)
        first_letter = en_term[0].upper() if en_term and en_term[0].isalpha() else "#"
        batch.append((
            en_term, en_term, zh_combined, len(zh_list),
            first_letter, "maritime_dict", "approved",
            len(en_term.split())
        ))
        if len(batch) >= 2000:
            cursor.executemany(
                """INSERT INTO entries (english_term, english_term_normalized, chinese_translations,
                   translation_count, first_letter, source, review_status, term_length)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                batch
            )
            maritime_count += len(batch)
            batch = []
    if batch:
        cursor.executemany(
            """INSERT INTO entries (english_term, english_term_normalized, chinese_translations,
               translation_count, first_letter, source, review_status, term_length)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            batch
        )
        maritime_count += len(batch)
    conn.commit()
    logger.info(f"  Imported {maritime_count} maritime dictionary entries")

    # ── Phase 2: Match and import IMO extracted terms ──
    logger.info("Matching and importing IMO extracted terms...")
    new_count = 0
    matched_count = 0
    conflict_count = 0

    batch_imo = []
    batch_new_entries = []

    for term_data in extracted_terms:
        en_term = normalize_term(term_data.get("term", ""))
        llm_trans = term_data.get("llm_translation", "")
        if not en_term:
            continue

        # Check match against maritime dictionary
        maritime_match = en_term in maritime_dict

        if maritime_match:
            # Exact match: term exists in maritime dict
            matched_count += 1
            merged_entry_id = None  # Will be looked up
            # Update the existing entry to note it was also found in IMO docs
            cursor.execute(
                """UPDATE entries SET source = 'both'
                   WHERE english_term_normalized = ? AND source = 'maritime_dict'""",
                (en_term,)
            )
            # Get the entry id
            cursor.execute(
                "SELECT id FROM entries WHERE english_term_normalized = ?",
                (en_term,)
            )
            row = cursor.fetchone()
            if row:
                merged_entry_id = row[0]
        else:
            # New term: add to entries with LLM translation
            if llm_trans and not llm_trans.startswith("?"):
                review_status = "llm_pending_review"
            else:
                review_status = "needs_review"

            first_letter = en_term[0].upper() if en_term and en_term[0].isalpha() else "#"

            cursor.execute(
                """INSERT INTO entries (english_term, english_term_normalized, chinese_translations,
                   translation_count, first_letter, source, review_status, term_length)
                   VALUES (?, ?, ?, 1, ?, 'imo_extracted', ?, ?)""",
                (en_term, en_term, llm_trans, first_letter, review_status, len(en_term.split()))
            )
            merged_entry_id = cursor.lastrowid
            new_count += 1

        # Record in imo_terms table
        batch_imo.append((
            en_term,
            int(term_data.get("total_freq", 0)),
            int(term_data.get("doc_count", 0)),
            float(term_data.get("score", 0)),
            llm_trans,
            term_data.get("translation_status", ""),
            term_data.get("model_used", ""),
            1 if term_data.get("is_acronym", "").lower() == "true" else 0,
            term_data.get("sample_contexts", ""),
            merged_entry_id,
        ))

        if len(batch_imo) >= 1000:
            cursor.executemany(
                """INSERT INTO imo_terms (term, total_freq, doc_count, score, llm_translation,
                   translation_status, model_used, is_acronym, sample_contexts, merged_entry_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                batch_imo
            )
            batch_imo = []

    if batch_imo:
        cursor.executemany(
            """INSERT INTO imo_terms (term, total_freq, doc_count, score, llm_translation,
               translation_status, model_used, is_acronym, sample_contexts, merged_entry_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            batch_imo
        )

    conn.commit()

    logger.info(f"  Matched (already in dict): {matched_count}")
    logger.info(f"  New (added with LLM translation): {new_count}")
    logger.info(f"  Conflicts flagged: {conflict_count}")

    # ── Phase 3: Print stats ──
    cursor.execute("SELECT source, review_status, COUNT(*) FROM entries GROUP BY source, review_status")
    logger.info("Dictionary composition:")
    for source, status, count in cursor.fetchall():
        logger.info(f"  {source:<20} {status:<25} {count:>8}")

    cursor.execute("SELECT COUNT(*) FROM entries")
    total = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM entries_fts")
    fts_count = cursor.fetchone()[0]
    logger.info(f"Total entries: {total}, FTS indexed: {fts_count}")


def main():
    # ── Load source data ──
    maritime_dict = load_maritime_dict(MARITIME_DICT)

    if EXTRACTED_TERMS.exists():
        extracted_terms = load_extracted_terms(EXTRACTED_TERMS)
    else:
        logger.warning(f"Extracted terms not found at {EXTRACTED_TERMS}")
        logger.info("Creating DB with maritime dictionary only...")
        extracted_terms = []

    # ── Create database ──
    if DB_FILE.exists():
        DB_FILE.unlink()
        logger.info(f"Removed existing {DB_FILE}")
    conn = create_database(DB_FILE)

    # ── Merge and import ──
    merge_and_import(conn, maritime_dict, extracted_terms)

    # ── Verify ──
    conn.close()
    logger.info(f"Database created: {DB_FILE} ({DB_FILE.stat().st_size / 1024 / 1024:.1f} MB)")


if __name__ == "__main__":
    main()
