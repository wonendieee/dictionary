from pathlib import Path
import fitz


def build_translated_pdf(original_path: Path, translated: dict[int, str],
                         output_path: Path, formulas: list[dict] = None,
                         fontname: str = "china-s"):
    """Build PDF with translated text at original positions."""
    doc = fitz.open(str(original_path))

    for block_id, translation in translated.items():
        for page_num in range(len(doc)):
            page = doc[page_num]
            blocks = page.get_text("blocks")
            if block_id < len(blocks):
                tb = blocks[block_id]
                bbox = tb[:4]

                page.add_redact_annot(bbox)
                page.apply_redactions()

                rect = fitz.Rect(*bbox)
                line_height = 1.4 if _has_cjk(translation) else 1.2
                fontsize = 10
                rc = page.insert_textbox(
                    rect, translation,
                    fontname=fontname,
                    fontsize=fontsize,
                    align=fitz.TEXT_ALIGN_LEFT,
                )
                if rc < 0:
                    for fs in [9, 8, 7]:
                        rc = page.insert_textbox(
                            rect, translation, fontname=fontname,
                            fontsize=fs, align=fitz.TEXT_ALIGN_LEFT
                        )
                        if rc >= 0:
                            break
                break

    doc.save(str(output_path))
    doc.close()


def build_bilingual_pdf(original_path: Path, translated_path: Path, output_path: Path):
    """Build bilingual PDF: alternating original -> translated pages."""
    orig = fitz.open(str(original_path))
    trans = fitz.open(str(translated_path))
    dst = fitz.open()

    for i in range(len(orig)):
        dst.insert_pdf(orig, from_page=i, to_page=i)
        if i < len(trans):
            dst.insert_pdf(trans, from_page=i, to_page=i)

    dst.save(str(output_path))
    dst.close()
    orig.close()
    trans.close()


def _has_cjk(text: str) -> bool:
    """Check if text contains CJK characters."""
    return any('一' <= c <= '鿿' or '　' <= c <= '〿' for c in text)
