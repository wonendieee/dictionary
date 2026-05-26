from docx import Document
from pathlib import Path
from app.services.chunker import TextBlock


def parse_docx(filepath: Path) -> list[TextBlock]:
    """Parse DOCX into TextBlock list preserving structure."""
    doc = Document(str(filepath))
    blocks = []
    bid = 0

    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style_name = para.style.name if para.style else ""
        block_type = "heading" if "heading" in (style_name or "").lower() else "paragraph"
        blocks.append(TextBlock(id=bid, text=text, block_type=block_type))
        bid += 1

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                text = cell.text.strip()
                if text:
                    blocks.append(TextBlock(id=bid, text=text, block_type="table_cell"))
                    bid += 1

    return blocks


def get_docx_page_count(filepath: Path) -> int:
    """Estimate page count from paragraph count."""
    doc = Document(str(filepath))
    para_count = len([p for p in doc.paragraphs if p.text.strip()])
    return max(1, para_count // 30)
