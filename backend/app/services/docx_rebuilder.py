from docx import Document
from docx.shared import Pt
from pathlib import Path
from app.services.chunker import TextBlock


def _docx_font_name(short_name: str) -> str:
    """Map short font names to Windows font names for DOCX output."""
    mapping = {
        "china-s": "Microsoft YaHei",
        "china-ss": "SimSun",
        "microsoft-yahei": "Microsoft YaHei",
        "simsun": "SimSun",
        "simhei": "SimHei",
        "kaiti": "KaiTi",
        "fangsong": "FangSong",
    }
    return mapping.get(short_name, "Microsoft YaHei")


def build_translated_docx(original_path: Path, translated: dict[int, str],
                          output_path: Path, fontname: str = "china-s"):
    """Build translated DOCX preserving original structure."""
    doc = Document(str(original_path))
    target_font = _docx_font_name(fontname)

    bid = 0
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        if bid in translated:
            if para.runs:
                fmt = para.runs[0]
                para.clear()
                run = para.add_run(translated[bid])
                run.bold = fmt.bold
                run.italic = fmt.italic
                if fmt.font.size:
                    run.font.size = fmt.font.size
                run.font.name = target_font
            else:
                para.clear()
                run = para.add_run(translated[bid])
                run.font.name = target_font
        bid += 1

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                text = cell.text.strip()
                if not text:
                    continue
                if bid in translated:
                    for para in cell.paragraphs:
                        if para.text.strip():
                            para.clear()
                            run = para.add_run(translated[bid])
                            run.font.name = target_font
                bid += 1

    doc.save(str(output_path))


def build_bilingual_docx(blocks: list[TextBlock], translated: dict[int, str],
                         output_path: Path, fontname: str = "china-s"):
    """Build bilingual two-column DOCX."""
    doc = Document()
    target_font = _docx_font_name(fontname)
    table = doc.add_table(rows=1, cols=2)
    table.style = "Table Grid"
    hdr = table.rows[0]
    hdr.cells[0].text = "Original"
    hdr.cells[1].text = "Translation"
    for cell in hdr.cells:
        for p in cell.paragraphs:
            if p.runs:
                p.runs[0].bold = True

    for block in blocks:
        row = table.add_row()
        row.cells[0].text = block.text
        cell = row.cells[1]
        cell.text = ""
        run = cell.paragraphs[0].add_run(translated.get(block.id, block.text))
        run.font.name = target_font

    doc.save(str(output_path))
