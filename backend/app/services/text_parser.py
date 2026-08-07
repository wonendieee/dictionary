from pathlib import Path

from app.services.chunker import TextBlock


def parse_text(filepath: Path) -> list[TextBlock]:
    text = _read_text(filepath)
    blocks = []
    current = []
    bid = 0

    for line in text.splitlines():
        if line.strip():
            current.append(line)
            continue
        if current:
            blocks.append(TextBlock(id=bid, text="\n".join(current), block_type="paragraph"))
            bid += 1
            current = []
    if current:
        blocks.append(TextBlock(id=bid, text="\n".join(current), block_type="paragraph"))

    if not blocks and text.strip():
        blocks.append(TextBlock(id=0, text=text.strip(), block_type="paragraph"))
    return blocks


def build_translated_text(blocks: list[TextBlock], translated: dict[int, str], output_path: Path):
    parts = [translated.get(block.id, block.text) for block in blocks]
    output_path.write_text("\n\n".join(parts), encoding="utf-8")


def _read_text(filepath: Path) -> str:
    data = filepath.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("text", data, 0, min(1, len(data)), "unsupported text encoding")
