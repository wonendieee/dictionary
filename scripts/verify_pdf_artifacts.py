from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import fitz

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "backend"))

from app.services.pdf_validator import (  # noqa: E402
    validate_bilingual_pdf,
    validate_translated_pdf,
)
from app.services.protected_values import extract_protected_values  # noqa: E402


def latest_completed_job_query(filename: str) -> tuple[str, tuple[str]]:
    return (
        "SELECT filename, output_original_path, output_bilingual_path, "
        "target_lang, validation_result FROM translation_jobs "
        "WHERE filename=? AND status='completed' "
        "AND json_extract(validation_result, '$.valid') = 1 "
        "ORDER BY id DESC LIMIT 1",
        (filename,),
    )


def render_pdf(pdf_path: Path, render_dir: Path, prefix: str):
    doc = fitz.open(pdf_path)
    try:
        for index, page in enumerate(doc):
            page.get_pixmap(
                matrix=fitz.Matrix(1.5, 1.5), alpha=False
            ).save(render_dir / f"{prefix}-{index + 1}.png")
    finally:
        doc.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--filename", required=True)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--render-dir", required=True, type=Path)
    parser.add_argument(
        "--database",
        type=Path,
        default=PROJECT_ROOT / "data" / "merged_dictionary.db",
    )
    args = parser.parse_args()

    conn = sqlite3.connect(args.database)
    conn.row_factory = sqlite3.Row
    try:
        sql, params = latest_completed_job_query(args.filename)
        row = conn.execute(sql, params).fetchone()
    finally:
        conn.close()
    if row is None:
        print(f"No completed validated job found for {args.filename}")
        return 1

    translated = Path(row["output_original_path"])
    bilingual = (
        Path(row["output_bilingual_path"])
        if row["output_bilingual_path"]
        else None
    )
    source_doc = fitz.open(args.source)
    try:
        protected = extract_protected_values(
            "\n".join(page.get_text() for page in source_doc)
        )
    finally:
        source_doc.close()

    translated_result = validate_translated_pdf(
        args.source,
        translated,
        target_lang=row["target_lang"],
        protected_values=protected,
    )
    print(
        json.dumps(
            {
                "translated": translated_result.metrics,
                "message": translated_result.message,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not translated_result.valid:
        return 1
    if bilingual:
        bilingual_result = validate_bilingual_pdf(
            args.source, bilingual, translated_result
        )
        if not bilingual_result.valid:
            print(bilingual_result.message)
            return 1

    args.render_dir.mkdir(parents=True, exist_ok=True)
    render_pdf(
        translated,
        args.render_dir,
        Path(args.filename).stem + "-translated",
    )
    if bilingual:
        render_pdf(
            bilingual,
            args.render_dir,
            Path(args.filename).stem + "-bilingual",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
