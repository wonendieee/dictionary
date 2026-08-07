from dataclasses import dataclass, field


@dataclass
class TextBlock:
    id: int
    text: str
    page: int = 0
    block_type: str = "paragraph"
    bbox: tuple[float, float, float, float] | None = None


@dataclass
class Chunk:
    id: int
    blocks: list[TextBlock] = field(default_factory=list)
    context: str = ""

    @property
    def combined_text(self) -> str:
        return "\n\n".join(
            f"[{b.block_type.upper()}]{b.text}" if b.block_type != "paragraph" else b.text
            for b in self.blocks
        )


def estimate_tokens(text: str) -> int:
    """Rough token estimate: ~1.3 tokens per word for English, ~1.5 per char for Chinese."""
    words = len(text.split())
    return int(words * 1.3)


def chunk_blocks(blocks: list[TextBlock], max_tokens: int = 4000) -> list[Chunk]:
    """Split blocks into chunks on block boundaries, keeping under max_tokens."""
    chunks = []
    current_blocks = []
    current_tokens = 0

    for block in blocks:
        block_tokens = estimate_tokens(block.text)
        if current_tokens + block_tokens > max_tokens and current_blocks:
            chunks.append(Chunk(id=len(chunks), blocks=list(current_blocks)))
            current_blocks = []
            current_tokens = 0
        current_blocks.append(block)
        current_tokens += block_tokens

    if current_blocks:
        chunks.append(Chunk(id=len(chunks), blocks=list(current_blocks)))

    # Fill context from previous chunk's last block
    for i in range(1, len(chunks)):
        if chunks[i-1].blocks:
            chunks[i].context = chunks[i-1].blocks[-1].text[:200]

    return chunks
