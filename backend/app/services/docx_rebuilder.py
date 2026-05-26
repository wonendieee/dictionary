from docx import Document
from pathlib import Path
from app.services.chunker import TextBlock


def build_translated_docx(original_path: Path, translated: dict[int, str],
                          output_path: Path):
    """Build translated DOCX preserving original structure."""
    doc = Document(str(original_path))

    bid = 0
    for para in doc.paragraphs:
        text = para.text.strip()
        if text and bid in translated:
            if para.runs:
                fmt = para.runs[0]
                para.clear()
                run = para.add_run(translated[bid])
                run.bold = fmt.bold
                run.italic = fmt.italic
                if fmt.font.size:
                    run.font.size = fmt.font.size
                if fmt.font.name:
                    run.font.name = fmt.font.name
            else:
                para.clear()
                para.add_run(translated[bid])
        bid += 1

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    text = para.text.strip()
                    if text and bid in translated:
                        para.clear()
                        para.add_run(translated[bid])
                    bid += 1

    doc.save(str(output_path))


def build_bilingual_docx(blocks: list[TextBlock], translated: dict[int, str],
                         output_path: Path):
    """Build bilingual two-column DOCX."""
    doc = Document()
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
        row.cells[1].text = translated.get(block.id, block.text)

    doc.save(str(output_path))
