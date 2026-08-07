import re
from dataclasses import dataclass
from pathlib import Path
import fitz  # PyMuPDF
from app.services.chunker import TextBlock

MATH_FONT_PATTERN = re.compile(
    r'CM[^R]|CMSY|CMMI|CMEX|MSAM|MSBM|Math|Symbol|MT2|LASY|CMR|^CMMI',
    re.IGNORECASE
)

NON_TRANSLATABLE_BLOCK_TYPES = {"formula", "header_footer"}
BODY_LEFT_MARGIN = 70.0
MAX_SAME_LINE_GAP = 36.0


@dataclass
class _Line:
    text: str
    bbox: tuple[float, float, float, float]
    min_size: float
    max_size: float
    fonts: set[str]
    bold: bool
    math_font: bool

    @property
    def x0(self) -> float:
        return self.bbox[0]

    @property
    def y0(self) -> float:
        return self.bbox[1]

    @property
    def x1(self) -> float:
        return self.bbox[2]

    @property
    def y1(self) -> float:
        return self.bbox[3]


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
        text_blocks = _build_layout_blocks(page)

        for tb in text_blocks:
            text = tb["text"].strip()
            if not text:
                continue
            bbox = tuple(float(v) for v in tb["bbox"])
            block_type = tb["block_type"]

            is_formula = (tb.get("math_font") or _detect_formula(page, bbox)) and _looks_like_formula_text(text)

            if is_formula:
                placeholder = f"{{{{f{len(formulas)}}}}}"
                formulas.append({"page": page_num, "bbox": bbox, "placeholder_id": f"f{len(formulas)}"})
                blocks.append(TextBlock(
                    id=bid, text=placeholder, page=page_num,
                    block_type="formula", bbox=bbox
                ))
            else:
                blocks.append(TextBlock(
                    id=bid, text=text, page=page_num,
                    block_type=block_type, bbox=bbox
                ))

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


def _build_layout_blocks(page: fitz.Page) -> list[dict]:
    lines = _merge_same_baseline(_extract_text_lines(page))
    blocks: list[dict] = []
    current: list[_Line] = []
    footnote: list[_Line] = []

    def flush_current():
        nonlocal current
        if current:
            blocks.append(_make_block(current, _group_block_type(current)))
            current = []

    def flush_footnote():
        nonlocal footnote
        if footnote:
            blocks.append(_make_block(footnote, "footnote"))
            footnote = []

    for line in lines:
        if _is_header_footer_line(page, line):
            flush_current()
            flush_footnote()
            blocks.append(_make_block([line], "header_footer"))
            continue

        if _is_footnote_line(page, line):
            flush_current()
            if footnote and _vertical_gap(footnote[-1], line) > 18:
                flush_footnote()
            footnote.append(line)
            continue

        flush_footnote()
        if current and _starts_new_text_block(current, line):
            flush_current()
        current.append(line)

    flush_current()
    flush_footnote()
    return blocks


def _extract_text_lines(page: fitz.Page) -> list[_Line]:
    lines: list[_Line] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = [span for span in line.get("spans", []) if span.get("text", "").strip()]
            if not spans:
                continue
            text = "".join(span.get("text", "") for span in spans).strip()
            if not text:
                continue
            sizes = [float(span.get("size", 0.0)) for span in spans]
            fonts = {str(span.get("font", "")) for span in spans}
            bbox = _union_bbox(
                tuple(float(v) for v in span.get("bbox", line.get("bbox"))) for span in spans
            )
            lines.append(
                _Line(
                    text=text,
                    bbox=bbox,
                    min_size=min(sizes) if sizes else 0.0,
                    max_size=max(sizes) if sizes else 0.0,
                    fonts=fonts,
                    bold=any("bold" in font.lower() for font in fonts),
                    math_font=any(MATH_FONT_PATTERN.search(font) for font in fonts),
                )
            )
    return sorted(lines, key=lambda line: (round(line.y0, 1), line.x0))


def _merge_same_baseline(lines: list[_Line]) -> list[_Line]:
    merged: list[_Line] = []
    for line in lines:
        if merged and _same_visual_line(merged[-1], line):
            merged[-1] = _merge_lines(merged[-1], line)
        else:
            merged.append(line)
    return merged


def _same_visual_line(left: _Line, right: _Line) -> bool:
    if abs(left.y0 - right.y0) > 2.5:
        return False
    if abs(left.y1 - right.y1) > 3.5:
        return False
    if right.x0 < left.x0:
        return False
    return right.x0 - left.x1 <= MAX_SAME_LINE_GAP


def _merge_lines(left: _Line, right: _Line) -> _Line:
    separator = " " if right.x0 - left.x1 > 1.0 else ""
    return _Line(
        text=f"{left.text.rstrip()}{separator}{right.text.lstrip()}",
        bbox=_union_bbox([left.bbox, right.bbox]),
        min_size=min(left.min_size, right.min_size),
        max_size=max(left.max_size, right.max_size),
        fonts=left.fonts | right.fonts,
        bold=left.bold or right.bold,
        math_font=left.math_font or right.math_font,
    )


def _starts_new_text_block(current: list[_Line], line: _Line) -> bool:
    previous = current[-1]
    gap = _vertical_gap(previous, line)
    if _is_heading_line(line) or _group_block_type(current) == "heading":
        return True
    if gap > max(6.0, previous.max_size * 0.85):
        return True
    if gap > 2.0 and _starts_numbered_or_bulleted_block(line.text):
        return True
    return False


def _group_block_type(lines: list[_Line]) -> str:
    if lines and all(_is_heading_line(line) for line in lines):
        return "heading"
    return "paragraph"


def _is_heading_line(line: _Line) -> bool:
    text = line.text.strip()
    if not line.bold:
        return False
    if len(text) > 140:
        return False
    if re.match(r"^(\d+(?:\.\d+)*|[A-Z])\s+\S", text):
        return True
    letters = [char for char in text if char.isalpha()]
    if letters and sum(1 for char in letters if char.isupper()) / len(letters) > 0.75:
        return True
    return len(text.split()) <= 8


def _starts_numbered_or_bulleted_block(text: str) -> bool:
    return bool(re.match(r"^(\d+(?:\.\d+)*|\.\d+)\s+\S", text.strip()))


def _is_header_footer_line(page: fitz.Page, line: _Line) -> bool:
    text = line.text.strip()
    height = float(page.rect.height)
    if _looks_like_document_path(text):
        return True
    if line.y0 > height - 55 and line.max_size <= 9.5:
        return True
    if line.y1 < 75 and re.search(r"\bMSC\.\d|Annex,\s*page", text, re.IGNORECASE):
        return True
    if page.number == 0 and line.y1 < 205 and _looks_like_cover_metadata(text):
        return True
    return False


def _looks_like_cover_metadata(text: str) -> bool:
    strong = re.search(
        r"\b(ALBERT EMBANKMENT|MSC\.1/Circ|June \d{4})\b", text, re.IGNORECASE
    )
    contact_hits = re.findall(
        r"\b(Telephone:|Fax:|LONDON SE1)\b", text, re.IGNORECASE
    )
    return bool(strong or len(contact_hits) >= 2)


def _looks_like_document_path(text: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:\\", text))


def _is_footnote_line(page: fitz.Page, line: _Line) -> bool:
    height = float(page.rect.height)
    if line.y0 < height - 115:
        return False
    if line.max_size <= 9.5 and (line.text.lstrip().startswith("*") or line.x0 > BODY_LEFT_MARGIN + 20):
        return True
    return False


def _make_block(lines: list[_Line], block_type: str) -> dict:
    return {
        "text": _join_lines(lines),
        "bbox": _union_bbox(line.bbox for line in lines),
        "block_type": block_type,
        "math_font": any(line.math_font for line in lines),
    }


def _join_lines(lines: list[_Line]) -> str:
    parts: list[str] = []
    for line in lines:
        text = line.text.strip()
        if not text:
            continue
        if parts and parts[-1].endswith("-"):
            parts[-1] = parts[-1][:-1] + text
        else:
            parts.append(text)
    return " ".join(parts)


def _vertical_gap(first: _Line, second: _Line) -> float:
    return second.y0 - first.y1


def _union_bbox(boxes) -> tuple[float, float, float, float]:
    boxes = list(boxes)
    return (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )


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


def _looks_like_formula_text(text: str) -> bool:
    stripped = (text or "").strip()
    if len(stripped) < 3:
        return False
    if re.search(r"[=∑√∫≤≥≈≠±×÷∞]", stripped):
        return True
    words = re.findall(r"[A-Za-z]{3,}", stripped)
    if len(words) >= 3:
        return False
    compact = re.sub(r"\s+", "", stripped)
    if not compact:
        return False
    operators = sum(1 for char in compact if char in "+-*/^_{}[]()=<>")
    return operators / len(compact) > 0.25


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
