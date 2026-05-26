"""
Step 1: Batch document parser for IMO proposals.
Extracts text from 7800+ PDF and DOCX files, saves as JSONL with metadata.
"""
import os
import sys
import json
import time
import hashlib
import logging
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, asdict

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IMO_DIR = PROJECT_ROOT / "IMO提案（2020-）"
DATA_DIR = PROJECT_ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
OUTPUT_FILE = DATA_DIR / "parsed_docs.jsonl"
ERROR_LOG = DATA_DIR / "parse_errors.log"


@dataclass
class DocumentMeta:
    file_path: str
    file_name: str
    file_ext: str
    file_size: int
    committee: str
    session: str
    doc_id: str          # e.g. "MEPC 80-1"
    file_hash: str       # SHA256 first 16 chars


def extract_metadata(file_path: Path) -> dict:
    """Parse committee/session/doc_id from file path."""
    rel = file_path.relative_to(IMO_DIR)
    parts = rel.parts
    committee = parts[0] if len(parts) > 0 else "unknown"
    # If there are 2+ path components AND the second one is a directory (session subfolder)
    if len(parts) >= 3:
        session = parts[1]  # session subfolder name
    else:
        session = "N/A"  # files directly under committee folder

    # Try to extract document number from filename (e.g., "MEPC 80-1" or "MEPC 80-1-1")
    filename = file_path.stem
    doc_id = None
    for part in filename.split():
        if part and (part[0].isdigit() or "-" in part):
            # Potential doc number pattern like "80-1" or "80-1-1"
            if any(c.isdigit() for c in part):
                doc_id = part.strip("(),. ")
                break
    if not doc_id:
        doc_id = filename[:60]  # fallback: first 60 chars

    file_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()[:16]

    return {
        "file_path": str(file_path),
        "file_name": file_path.name,
        "file_ext": file_path.suffix.lower(),
        "file_size": file_path.stat().st_size,
        "committee": committee,
        "session": session,
        "doc_id": doc_id,
        "file_hash": file_hash,
    }


def clean_text(text: str) -> str:
    """Basic text cleanup: remove excessive whitespace, page artifacts."""
    lines = text.splitlines()
    cleaned = []
    for line in lines:
        line = line.strip()
        # Skip page number lines (typically just a number)
        if line.isdigit() and len(line) <= 4:
            continue
        # Skip empty lines
        if not line:
            continue
        # Skip lines that look like headers/footers (all caps, short, like "MEPC 80/1")
        if len(line) < 60 and line.isupper() and not any(c.isdigit() for c in line):
            continue
        cleaned.append(line)
    return "\n".join(cleaned)


def parse_pdf(file_path: Path) -> str:
    """Extract text from a PDF file using pdfplumber."""
    import pdfplumber
    texts = []
    try:
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                try:
                    page_text = page.extract_text()
                    if page_text:
                        texts.append(page_text)
                except Exception:
                    continue
    except Exception as e:
        raise RuntimeError(f"PDF parse error: {e}")
    return "\n".join(texts)


def parse_docx(file_path: Path) -> str:
    """Extract text from a DOCX file."""
    import docx
    try:
        doc = docx.Document(file_path)
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        return "\n".join(paragraphs)
    except Exception as e:
        raise RuntimeError(f"DOCX parse error: {e}")


def parse_single(file_path: Path) -> dict | None:
    """Parse a single document. Returns dict with metadata + text, or None on failure."""
    try:
        meta = extract_metadata(file_path)
        ext = meta["file_ext"]

        if ext == ".pdf":
            raw_text = parse_pdf(file_path)
        elif ext == ".docx":
            raw_text = parse_docx(file_path)
        else:
            return None

        text = clean_text(raw_text)
        if not text or len(text) < 50:
            return None  # skip documents with negligible text

        meta["text"] = text
        meta["char_count"] = len(text)
        return meta
    except Exception as e:
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"{file_path}\t{str(e)}\n")
        return None


def collect_files() -> list[Path]:
    """Collect all PDF and DOCX files from IMO directory."""
    files = []
    for ext in ("*.pdf", "*.docx"):
        files.extend(Path(IMO_DIR).rglob(ext))
    return sorted(files)


def main():
    files = collect_files()
    logger.info(f"Found {len(files)} files to process")

    # Process in parallel
    total = len(files)
    processed = 0
    success = 0
    start_time = time.time()

    with open(OUTPUT_FILE, "w", encoding="utf-8") as out:
        # Use ProcessPoolExecutor for CPU-bound PDF parsing
        with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as executor:
            futures = {executor.submit(parse_single, f): f for f in files}
            for future in as_completed(futures):
                processed += 1
                try:
                    result = future.result(timeout=120)  # 2 min timeout per file
                    if result:
                        out.write(json.dumps(result, ensure_ascii=False) + "\n")
                        success += 1
                except Exception:
                    fpath = futures[future]
                    with open(ERROR_LOG, "a", encoding="utf-8") as ef:
                        ef.write(f"{fpath}\ttimeout_or_future_error\n")

                if processed % 100 == 0:
                    elapsed = time.time() - start_time
                    speed = processed / elapsed
                    eta = (total - processed) / speed if speed > 0 else 0
                    logger.info(
                        f"Progress: {processed}/{total} ({processed*100/total:.1f}%) "
                        f"| Success: {success} | Speed: {speed:.0f} files/min | ETA: {eta:.0f}s"
                    )

    elapsed = time.time() - start_time
    logger.info(f"Done! Parsed {success}/{total} documents in {elapsed:.0f}s")
    logger.info(f"Output: {OUTPUT_FILE}")

    # Print error summary
    if ERROR_LOG.exists():
        error_count = sum(1 for _ in open(ERROR_LOG, encoding="utf-8"))
        logger.info(f"Errors logged: {error_count} (see {ERROR_LOG})")


if __name__ == "__main__":
    main()
