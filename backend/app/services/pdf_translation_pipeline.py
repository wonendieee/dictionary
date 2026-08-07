from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.services.block_translation import BlockTranslationResult, translate_units
from app.services.pdf_rebuilder import build_bilingual_pdf, build_translated_pdf
from app.services.pdf_validator import (
    ArtifactValidationResult,
    validate_bilingual_pdf,
    validate_translated_pdf,
)
from app.services.pdfmath_adapter import translate_pdf_with_pdfmath
from app.services.protected_values import extract_protected_values

ProgressCallback = Callable[[str, int, int, str, bool], None]
MAX_FALLBACK_ATTEMPTS = 3


@dataclass(frozen=True)
class PdfPipelineResult:
    original_output: Path | None
    bilingual_output: Path | None
    translated: dict[int, str]
    quality_notes: list[dict]
    token_count: int
    validation: ArtifactValidationResult
    fallback_used: bool


async def run_pdf_translation_pipeline(
    source_path: Path,
    output_dir: Path,
    blocks: list,
    formulas: list[dict],
    units: list[dict],
    unit_matches: dict[str, list],
    low_conf: list[dict],
    config,
    source_lang: str,
    target_lang: str,
    output_formats: list[str],
    translation_font: str,
    progress: ProgressCallback,
) -> PdfPipelineResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    protected = extract_protected_values(
        "\n".join(block.text for block in blocks)
    )

    def page_progress(current: int, total: int, detail: str = ""):
        progress(
            "pdfmath",
            current,
            total,
            detail or f"PDF engine progress {current}/{total}",
            False,
        )

    primary_mono: Path | None = None
    primary_dual: Path | None = None
    try:
        primary_mono, primary_dual = await asyncio.to_thread(
            translate_pdf_with_pdfmath,
            source_path,
            output_dir,
            source_lang,
            target_lang,
            config,
            [
                entry
                for unit in units
                for entry in unit.get("required_glossary", [])
            ],
            page_progress,
        )
        progress(
            "primary_validation",
            0,
            1,
            "Validating PDFMathTranslate artifact",
            False,
        )
        primary_validation = validate_translated_pdf(
            source_path,
            primary_mono,
            target_lang=target_lang,
            protected_values=protected,
        )
        if primary_validation.valid and "bilingual" in output_formats:
            primary_bilingual_validation = validate_bilingual_pdf(
                source_path, primary_dual, primary_validation
            )
            if not primary_bilingual_validation.valid:
                primary_validation = primary_bilingual_validation
    except Exception as exc:
        primary_validation = ArtifactValidationResult(
            False,
            "primary_engine_failed",
            f"PDFMathTranslate failed: {exc}",
            (),
            {"error": str(exc)},
        )
    progress(
        "primary_validation",
        1,
        1,
        primary_validation.message,
        not primary_validation.valid,
    )

    translated: dict[int, str] = {}
    quality_notes: list[dict] = []
    token_count = 0
    fallback_used = not primary_validation.valid
    if fallback_used:
        validation_per_attempt = 2 if "bilingual" in output_formats else 1
        validation_total = MAX_FALLBACK_ATTEMPTS * validation_per_attempt
        final_validation = primary_validation
        last_failure = primary_validation
        mono = output_dir / "translated-attempt-1.pdf"
        dual = output_dir / "bilingual-attempt-1.pdf"

        for attempt in range(1, MAX_FALLBACK_ATTEMPTS + 1):
            progress(
                "fallback_translation",
                0,
                0,
                f"Fallback attempt {attempt}/{MAX_FALLBACK_ATTEMPTS}: "
                f"{last_failure.message}",
                True,
            )
            block_result: BlockTranslationResult = await translate_units(
                units,
                unit_matches,
                low_conf,
                config,
                source_lang,
                target_lang,
                lambda current, total: progress(
                    "fallback_translation",
                    current,
                    total,
                    f"Fallback attempt {attempt}/{MAX_FALLBACK_ATTEMPTS}, "
                    f"text block chunk {current}/{total}",
                    True,
                ),
                protected,
                review_timeout_seconds=60.0,
            )
            translated = block_result.translated
            quality_notes.extend(block_result.quality_notes)
            token_count += block_result.token_count
            mono = output_dir / f"translated-attempt-{attempt}.pdf"
            dual = output_dir / f"bilingual-attempt-{attempt}.pdf"
            assembly_total = (
                2 if "bilingual" in output_formats else 1
            )
            progress(
                "assembly",
                0,
                assembly_total,
                f"Fallback attempt {attempt}: building translated PDF",
                True,
            )
            build_translated_pdf(
                source_path,
                translated,
                mono,
                formulas,
                translation_font,
                blocks,
            )
            if "bilingual" in output_formats:
                progress(
                    "assembly",
                    1,
                    assembly_total,
                    f"Fallback attempt {attempt}: building bilingual PDF",
                    True,
                )
                build_bilingual_pdf(source_path, mono, dual)
            progress(
                "assembly",
                assembly_total,
                assembly_total,
                f"Fallback attempt {attempt}: PDF assembly complete",
                True,
            )

            completed_before = (attempt - 1) * validation_per_attempt
            progress(
                "final_validation",
                completed_before,
                validation_total,
                f"Validating fallback attempt {attempt}/{MAX_FALLBACK_ATTEMPTS}",
                True,
            )
            final_validation = validate_translated_pdf(
                source_path,
                mono,
                target_lang=target_lang,
                protected_values=protected,
            )
            validated_in_attempt = 0
            if final_validation.valid:
                validated_in_attempt = 1
                if "bilingual" in output_formats:
                    bilingual_validation = validate_bilingual_pdf(
                        source_path, dual, final_validation
                    )
                    if bilingual_validation.valid:
                        validated_in_attempt = 2
                    else:
                        last_failure = bilingual_validation
                else:
                    last_failure = final_validation
            else:
                last_failure = final_validation

            if final_validation.valid and validated_in_attempt == validation_per_attempt:
                progress(
                    "final_validation",
                    completed_before + validation_per_attempt,
                    validation_total,
                    f"Fallback attempt {attempt} produced valid artifacts",
                    True,
                )
                break

            quality_notes.append(
                {
                    "source_term": "artifact_validation",
                    "glossary_translation": "",
                    "final_translation": "",
                    "sentence": "",
                    "reason": (
                        f"Fallback attempt {attempt} failed validation: "
                        f"{last_failure.message}"
                    ),
                }
            )
            progress(
                "final_validation",
                completed_before + validated_in_attempt,
                validation_total,
                (
                    f"Fallback attempt {attempt} failed validation: "
                    f"{last_failure.message}; retrying"
                    if attempt < MAX_FALLBACK_ATTEMPTS
                    else (
                        f"Fallback attempt {attempt} failed validation: "
                        f"{last_failure.message}"
                    )
                ),
                True,
            )
        else:
            raise RuntimeError(
                "Unable to generate valid PDF after "
                f"{MAX_FALLBACK_ATTEMPTS} fallback attempts: "
                f"{last_failure.message}"
            )
    else:
        if primary_mono is None or primary_dual is None:
            raise RuntimeError("PDFMathTranslate returned no artifact paths")
        mono, dual = primary_mono, primary_dual
        final_validation = primary_validation
        validation_total = 2 if "bilingual" in output_formats else 1
        progress(
            "final_validation",
            validation_total,
            validation_total,
            "PDFMathTranslate artifacts validated",
            False,
        )
    return PdfPipelineResult(
        mono if "original" in output_formats else None,
        dual if "bilingual" in output_formats else None,
        translated,
        quality_notes,
        token_count,
        final_validation,
        fallback_used,
    )
