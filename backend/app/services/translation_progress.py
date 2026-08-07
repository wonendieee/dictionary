from __future__ import annotations


STAGE_RANGES: dict[str, tuple[float, float]] = {
    "parsing": (0.0, 0.15),
    "pdfmath": (0.15, 0.60),
    "primary_validation": (0.60, 0.65),
    "fallback_translation": (0.65, 0.88),
    "assembly": (0.88, 0.95),
    "final_validation": (0.95, 0.99),
    "completed": (1.0, 1.0),
}


def stage_progress(stage: str, current: int = 0, total: int = 0) -> float:
    try:
        start, end = STAGE_RANGES[stage]
    except KeyError as exc:
        raise ValueError(f"Unknown translation stage: {stage}") from exc

    if stage == "completed":
        return 1.0

    fraction = 0.0 if total <= 0 else max(0.0, min(1.0, current / total))
    return min(0.99, start + (end - start) * fraction)
