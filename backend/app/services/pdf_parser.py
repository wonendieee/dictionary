import re
from pathlib import Path
import fitz  # PyMuPDF
from app.services.chunker import TextBlock

MATH_FONT_PATTERN = re.compile(
    r'CM[^R]|CMSY|CMMI|CMEX|MSAM|MSBM|Math|Symbol|MT2|LASY|CMR|^CMMI',
    re.IGNORECASE
)


def parse_pdf(filepath: Path) -> tuple[list[TextBlock], list[dict], list[dict]]:
    """Parse PDF into TextBlocks + formula data + image data.

    Returns: (blocks, formulas, images)
    """
    doc = fitz.open(str(filepath))
    blocks = []
    formulas = []
    images = []
    bid = 0

    for page_num in range(len(doc)):
        page = doc[page_num]
        text_blocks = page.get_text("blocks")

        for tb in text_blocks:
            text = tb[4].strip() if len(tb) > 4 else ""
            if not text:
                continue
            bbox = tb[:4]

            is_formula = _detect_formula(page, bbox)

            if is_formula:
                placeholder = f"{{{{f{len(formulas)}}}}}"
                formulas.append({"page": page_num, "bbox": bbox, "placeholder_id": f"f{len(formulas)}"})
                blocks.append(TextBlock(id=bid, text=placeholder, page=page_num, block_type="formula"))
            else:
                blocks.append(TextBlock(id=bid, text=text, page=page_num, block_type="paragraph"))

            bid += 1

        # Extract images
        for img in page.get_images(full=True):
            xref = img[0]
            pix = fitz.Pixmap(doc, xref)
            if pix.n >= 5:
                pix = fitz.Pixmap(fitz.csRGB, pix)
            images.append({
                "page": page_num,
                "xref": xref,
                "width": pix.width,
                "height": pix.height,
                "samples": pix.samples,
                "n": pix.n,
            })

    doc.close()
    return blocks, formulas, images


def _detect_formula(page, bbox) -> bool:
    """Check if a text block appears to be a math formula based on font patterns."""
    text_dict = page.get_text("dict")
    for block_data in text_dict.get("blocks", []):
        for line in block_data.get("lines", []):
            for span in line.get("spans", []):
                if MATH_FONT_PATTERN.search(span.get("font", "")):
                    if _bboxes_overlap(bbox, span.get("bbox", [0, 0, 0, 0])):
                        return True
    return False


def is_small_file(filepath: Path) -> bool:
    """Check if file qualifies for synchronous processing."""
    size_mb = filepath.stat().st_size / (1024 * 1024)
    if size_mb > 5:
        return False
    doc = fitz.open(str(filepath))
    pages = len(doc)
    doc.close()
    return pages <= 30


def _bboxes_overlap(b1, b2, threshold=0.5) -> bool:
    """Check if two bounding boxes overlap significantly."""
    x_overlap = max(0, min(b1[2], b2[2]) - max(b1[0], b2[0]))
    y_overlap = max(0, min(b1[3], b2[3]) - max(b1[1], b2[1]))
    overlap_area = x_overlap * y_overlap
    b1_area = (b1[2] - b1[0]) * (b1[3] - b1[1])
    return b1_area > 0 and overlap_area / b1_area > threshold
