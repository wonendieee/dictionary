from collections import defaultdict
from pathlib import Path
import re

import fitz

from app.services.chunker import TextBlock
from app.services.pdf_parser import NON_TRANSLATABLE_BLOCK_TYPES


NO_SOURCE_PLACEHOLDER_RE = re.compile(
    r"(无源文本|没有源文本|未提供源文本|无需翻译|请提供.*翻译.*文本|提供需要翻译的文本|no\s+source\s+text|source\s+text\s+(?:is\s+)?(?:not\s+)?provided)",
    re.IGNORECASE,
)


def build_translated_pdf(
    original_path: Path,
    translated: dict[int, str],
    output_path: Path,
    formulas: list[dict] | None = None,
    fontname: str = "china-s",
    blocks: list[TextBlock] | None = None,
):
    """Build a translated PDF using parsed block page/bbox metadata."""
    doc = fitz.open(str(original_path))
    try:
        if blocks:
            _replace_blocks_by_bbox(doc, blocks, translated, fontname)
        else:
            _replace_blocks_legacy(doc, translated, fontname)
        doc.save(str(output_path))
    finally:
        doc.close()


def build_bilingual_pdf(original_path: Path, translated_path: Path, output_path: Path):
    """Build bilingual PDF: alternating original -> translated pages."""
    orig = fitz.open(str(original_path))
    trans = fitz.open(str(translated_path))
    dst = fitz.open()

    try:
        for i in range(len(orig)):
            dst.insert_pdf(orig, from_page=i, to_page=i)
            if i < len(trans):
                dst.insert_pdf(trans, from_page=i, to_page=i)

        dst.save(str(output_path))
    finally:
        dst.close()
        orig.close()
        trans.close()


def _replace_blocks_by_bbox(
    doc: fitz.Document,
    blocks: list[TextBlock],
    translated: dict[int, str],
    fontname: str,
):
    by_page: dict[int, list[tuple[fitz.Rect, str, str]]] = defaultdict(list)

    for block in blocks:
        if block.block_type in NON_TRANSLATABLE_BLOCK_TYPES or block.id not in translated or not block.bbox:
            continue
        translation = _clean_translation_text(translated.get(block.id) or "")
        if not translation:
            continue
        by_page[block.page].append((fitz.Rect(*block.bbox), translation, block.block_type))

    pdf_font = _pdf_font_name(fontname)
    for page_num, items in by_page.items():
        if page_num < 0 or page_num >= len(doc):
            continue
        page = doc[page_num]
        items = sorted(items, key=lambda item: (item[0].y0, item[0].x0))

        for rect, _, _ in items:
            page.add_redact_annot(_pad_rect(rect, page, 0.8), fill=(1, 1, 1))
        page.apply_redactions()

        for idx, (rect, translation, block_type) in enumerate(items):
            next_rect = _next_lower_rect(items, idx)
            target_rect, align = _target_text_rect(page, rect, block_type, next_rect)
            _insert_text_fit(page, target_rect, translation, pdf_font, block_type, align)


def _replace_blocks_legacy(
    doc: fitz.Document,
    translated: dict[int, str],
    fontname: str,
):
    """Fallback for callers that do not pass parser metadata."""
    pdf_font = _pdf_font_name(fontname)
    flat_blocks: list[tuple[int, int, fitz.Rect]] = []
    for page_num in range(len(doc)):
        for local_idx, tb in enumerate(doc[page_num].get_text("blocks")):
            text = tb[4].strip() if len(tb) > 4 else ""
            if text:
                flat_blocks.append((page_num, local_idx, fitz.Rect(*tb[:4])))

    by_page: dict[int, list[tuple[fitz.Rect, str]]] = defaultdict(list)
    for global_idx, (page_num, _, rect) in enumerate(flat_blocks):
        if global_idx in translated:
            by_page[page_num].append((rect, translated[global_idx]))

    for page_num, items in by_page.items():
        page = doc[page_num]
        for rect, _ in items:
            page.add_redact_annot(_pad_rect(rect, page, 0.8), fill=(1, 1, 1))
        page.apply_redactions()
        for rect, translation in items:
            target_rect, align = _target_text_rect(page, rect, "paragraph", None)
            _insert_text_fit(page, target_rect, translation, pdf_font, "paragraph", align)


def _insert_text_fit(
    page: fitz.Page,
    rect: fitz.Rect,
    text: str,
    fontname: str,
    block_type: str = "paragraph",
    align: int = fitz.TEXT_ALIGN_LEFT,
):
    sizes = _font_sizes_for_block(block_type)
    for fontsize in sizes:
        rc = page.insert_textbox(
            rect,
            text,
            fontname=fontname,
            fontsize=fontsize,
            align=align,
        )
        if rc >= 0:
            return

    expanded = fitz.Rect(
        rect.x0,
        rect.y0,
        max(rect.x1, page.rect.x1 - 36),
        min(page.rect.y1 - 24, rect.y0 + max(rect.height * 3, 72)),
    )
    rc = page.insert_textbox(
        expanded,
        text,
        fontname=fontname,
        fontsize=5.5 if block_type == "footnote" else 6,
        align=align,
    )
    if rc < 0:
        page.insert_text((rect.x0, rect.y0 + 6), text[:500], fontname=fontname, fontsize=6)


def _font_sizes_for_block(block_type: str) -> list[float]:
    if block_type == "heading":
        return [11, 10.5, 10, 9.5, 9, 8.5, 8, 7.5, 7]
    if block_type == "footnote":
        return [8.5, 8, 7.5, 7, 6.5, 6, 5.5]
    return [10.5, 10, 9.5, 9, 8.5, 8, 7.5, 7, 6.5, 6]


def _target_text_rect(
    page: fitz.Page,
    rect: fitz.Rect,
    block_type: str,
    next_rect: fitz.Rect | None,
) -> tuple[fitz.Rect, int]:
    left_margin = 70.0
    right_margin = max(rect.x1, page.rect.x1 - 68.0)
    if block_type == "heading":
        if _is_centered_heading(rect, page):
            return (
                fitz.Rect(left_margin, rect.y0 - 1.0, page.rect.x1 - 68.0, rect.y1 + 8.0),
                fitz.TEXT_ALIGN_CENTER,
            )
        return (
            fitz.Rect(rect.x0, rect.y0 - 1.0, right_margin, rect.y1 + max(8.0, rect.height * 0.8)),
            fitz.TEXT_ALIGN_LEFT,
        )

    if block_type == "footnote":
        bottom = min(page.rect.y1 - 58.0, rect.y1 + 18.0)
        return (
            fitz.Rect(rect.x0, rect.y0 - 1.0, max(rect.x1, page.rect.x1 - 96.0), bottom),
            fitz.TEXT_ALIGN_LEFT,
        )

    bottom_limit = page.rect.y1 - 72.0
    if next_rect is not None:
        bottom_limit = min(bottom_limit, next_rect.y0 - 2.0)
    extra = min(max(rect.height * 0.75, 10.0), 42.0)
    bottom = min(bottom_limit, rect.y1 + extra)
    if bottom <= rect.y1:
        bottom = rect.y1 + 2.0
    return (
        fitz.Rect(rect.x0, rect.y0 - 1.0, right_margin, bottom),
        fitz.TEXT_ALIGN_LEFT,
    )


def _next_lower_rect(items: list[tuple[fitz.Rect, str, str]], idx: int) -> fitz.Rect | None:
    rect = items[idx][0]
    for candidate, _, _ in items[idx + 1:]:
        if candidate.y0 > rect.y0 + 1.0:
            return candidate
    return None


def _is_centered_heading(rect: fitz.Rect, page: fitz.Page) -> bool:
    page_center = (page.rect.x0 + page.rect.x1) / 2
    rect_center = (rect.x0 + rect.x1) / 2
    return abs(rect_center - page_center) < 24 and rect.width < page.rect.width * 0.7


def _pad_rect(rect: fitz.Rect, page: fitz.Page, padding: float) -> fitz.Rect:
    padded = fitz.Rect(rect)
    padded.x0 = max(page.rect.x0, padded.x0 - padding)
    padded.y0 = max(page.rect.y0, padded.y0 - padding)
    padded.x1 = min(page.rect.x1, padded.x1 + padding)
    padded.y1 = min(page.rect.y1, padded.y1 + padding)
    return padded


def _clean_translation_text(text: str) -> str:
    cleaned = (text or "").strip()
    compact = "".join(cleaned.split())
    if not compact:
        return ""
    if NO_SOURCE_PLACEHOLDER_RE.search(cleaned) or NO_SOURCE_PLACEHOLDER_RE.search(compact):
        return ""
    return cleaned


def _pdf_font_name(short_name: str) -> str:
    mapping = {
        "china-s": "china-s",
        "china-ss": "china-ss",
        "microsoft-yahei": "china-s",
        "simhei": "china-s",
        "simsun": "china-ss",
        "kaiti": "china-ss",
        "fangsong": "china-ss",
    }
    return mapping.get(short_name, "china-s")


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= c <= "\u9fff" or "\u3000" <= c <= "\u303f" for c in text)
