"""
One-shot migration: import old-format CSV into current database.

Old CSV format (pre-update export):
    english_term, chinese_translations, total_freq, doc_count
    - Section headers like "=== IMO Extracted Terms ==="
    - NO review_status column
    - NO english_term_normalized column

Strategy:
    Match by english_term_normalized (derived from english_term).
    If chinese_translations differs from current DB, mark as reviewed (approved).
    If chinese_translations matches, skip (keep current status).

Usage:
    python migrate_old_csv.py path/to/old_export.csv [--dry-run]
"""
import csv
import re
import sqlite3
import sys
from pathlib import Path

# Fix encoding on Windows
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

PROJECT_ROOT = Path(__file__).resolve().parent
DB_PATH = PROJECT_ROOT / "data" / "merged_dictionary.db"


def normalize_term(term: str) -> str:
    term = term.strip().lower()
    term = re.sub(r'\s+', ' ', term)
    term = term.replace('\xa0', ' ')
    term = re.sub(r'[,.。，；;:：()（）\[\]]+$', '', term)
    term = re.sub(r'^[,.。，；;:：()（）\[\]]+', '', term)
    return term.strip()


def migrate(csv_path: str, dry_run: bool = False):
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    # Build index: normalized_term -> (id, current_zh, current_status)
    cur = conn.execute("SELECT id, english_term_normalized, chinese_translations, review_status FROM entries")
    db_index = {}
    for row in cur.fetchall():
        db_index[row["english_term_normalized"]] = {
            "id": row["id"],
            "zh": row["chinese_translations"],
            "status": row["review_status"],
        }

    stats = {"total": 0, "matched": 0, "updated": 0, "skipped": 0, "not_found": 0}

    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader)
        print(f"CSV columns: {header}")

        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue
            en = row[0].strip('"').strip() if row[0] else ""
            if not en or en.startswith("==="):
                continue

            stats["total"] += 1
            zh = row[1].strip('"').strip() if len(row) > 1 else ""
            norm = normalize_term(en)

            entry = db_index.get(norm)
            # Fallback: strip trailing parenthesized qualifier (normalize strips trailing ')')
            if not entry and '(' in norm:
                fallback = re.sub(r'\s*\([^)]*\)?\s*$', '', norm).strip()
                entry = db_index.get(fallback)
                if not entry:
                    entry = db_index.get(normalize_term(fallback))

            if not entry:
                stats["not_found"] += 1
                if stats["not_found"] <= 10:
                    try:
                        print(f"  NOT FOUND: '{en[:50]}'")
                    except Exception:
                        pass
                continue

            stats["matched"] += 1

            # If zh differs, mark as approved with the CSV's translation
            if zh and zh != entry["zh"]:
                if dry_run:
                    try:
                        print(f"  UPDATE #{entry['id']} '{en[:40]}'")
                    except Exception:
                        pass
                else:
                    conn.execute(
                        "UPDATE entries SET chinese_translations=?, review_status='approved', "
                        "updated_at=datetime('now') WHERE id=?",
                        (zh, entry["id"])
                    )
                stats["updated"] += 1
            else:
                stats["skipped"] += 1

    if not dry_run:
        conn.commit()
    conn.close()

    print(f"\nResults{' (DRY RUN)' if dry_run else ''}:")
    print(f"  Total CSV rows:       {stats['total']}")
    print(f"  Matched in DB:        {stats['matched']}")
    print(f"  Updated (approved):   {stats['updated']}")
    print(f"  Skipped (no change):  {stats['skipped']}")
    print(f"  Not found in DB:      {stats['not_found']}")
    return stats


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python migrate_old_csv.py <old_export.csv> [--dry-run]")
        sys.exit(1)

    csv_file = sys.argv[1]
    dry = "--dry-run" in sys.argv

    if not Path(csv_file).exists():
        print(f"File not found: {csv_file}")
        sys.exit(1)

    migrate(csv_file, dry_run=dry)
