from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from pathlib import Path

import fitz

from app.services.protected_values import missing_protected_values

CJK_RE = re.compile(r"[\u3400-\u9fff]")
LATIN_RE = re.compile(r"[A-Za-z]{3,}")


@dataclass(frozen=True)
class ArtifactValidationResult:
    valid: bool
    failure_code: str | None
    message: str
    checks: tuple[dict, ...]
    metrics: dict

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def _document_text(doc: fitz.Document, pages: list[int] | None = None) -> str:
    selected = range(len(doc)) if pages is None else pages
    return "\n".join(doc[index].get_text() for index in selected)


def _normalized_words(text: str) -> str:
    return " ".join(
        re.findall(r"[A-Za-z\u3400-\u9fff0-9]+", text.casefold())
    )


def _page_ink_ratio(page: fitz.Page) -> float:
    pix = page.get_pixmap(
        matrix=fitz.Matrix(0.5, 0.5), colorspace=fitz.csGRAY, alpha=False
    )
    samples = memoryview(pix.samples)
    return sum(255 - value for value in samples) / (
        255 * max(1, len(samples))
    )


def _failure(
    code: str, message: str, checks: list[dict], metrics: dict
) -> ArtifactValidationResult:
    checks.append({"name": code, "passed": False, "message": message})
    return ArtifactValidationResult(False, code, message, tuple(checks), metrics)


def validate_translated_pdf(
    source_path: Path,
    output_path: Path,
    *,
    target_lang: str,
    protected_values: dict[str, list[str]],
) -> ArtifactValidationResult:
    checks: list[dict] = []
    metrics: dict = {}
    if not output_path.exists() or output_path.read_bytes()[:4] != b"%PDF":
        return _failure(
            "invalid_pdf",
            "Output is missing or has no PDF signature.",
            checks,
            metrics,
        )

    try:
        source = fitz.open(source_path)
        output = fitz.open(output_path)
    except Exception as exc:
        return _failure(
            "invalid_pdf", f"Output cannot be reopened: {exc}", checks, metrics
        )

    try:
        metrics["source_pages"] = len(source)
        metrics["output_pages"] = len(output)
        if len(output) != len(source):
            return _failure(
                "page_count",
                "Translated page count differs from source.",
                checks,
                metrics,
            )

        blank_pages = [
            index + 1
            for index, page in enumerate(output)
            if _page_ink_ratio(page) < 0.0005
        ]
        metrics["blank_pages"] = blank_pages
        if blank_pages:
            return _failure(
                "blank_page",
                f"Unexpected blank translated pages: {blank_pages}",
                checks,
                metrics,
            )

        source_text = _document_text(source)
        output_text = _document_text(output)
        metrics["cjk_chars"] = len(CJK_RE.findall(output_text))
        metrics["latin_words"] = len(LATIN_RE.findall(output_text))
        source_latin = len(LATIN_RE.findall(source_text))
        required_cjk = max(4, min(40, round(source_latin * 0.08)))
        metrics["required_cjk_chars"] = required_cjk
        if (
            "chinese" in target_lang.casefold()
            and metrics["cjk_chars"] < required_cjk
        ):
            return _failure(
                "target_language_missing",
                f"Expected at least {required_cjk} Chinese characters; "
                f"found {metrics['cjk_chars']}.",
                checks,
                metrics,
            )

        untranslated_pages = []
        if "chinese" in target_lang.casefold():
            for index in range(len(source)):
                source_words = len(LATIN_RE.findall(source[index].get_text()))
                output_cjk = len(CJK_RE.findall(output[index].get_text()))
                if source_words >= 6 and output_cjk < 4:
                    untranslated_pages.append(index + 1)
        metrics["untranslated_pages"] = untranslated_pages
        if untranslated_pages:
            return _failure(
                "page_translation_missing",
                f"Target-language text is missing from pages: {untranslated_pages}",
                checks,
                metrics,
            )

        similarity = SequenceMatcher(
            None, _normalized_words(source_text), _normalized_words(output_text)
        ).ratio()
        metrics["source_similarity"] = similarity
        if similarity >= 0.96:
            return _failure(
                "near_source_copy",
                f"Rendered artifact text is {similarity:.1%} similar to the source.",
                checks,
                metrics,
            )

        missing = missing_protected_values(protected_values, output_text)
        metrics["missing_protected_values"] = missing
        if missing:
            return _failure(
                "protected_values_missing",
                f"Protected values are missing: {missing}",
                checks,
                metrics,
            )

        checks.append(
            {
                "name": "final",
                "passed": True,
                "message": "Artifact passed all checks.",
            }
        )
        return ArtifactValidationResult(
            True, None, "Artifact is valid.", tuple(checks), metrics
        )
    finally:
        source.close()
        output.close()


def validate_bilingual_pdf(
    source_path: Path,
    bilingual_path: Path,
    translated_result: ArtifactValidationResult | None,
) -> ArtifactValidationResult:
    checks: list[dict] = []
    metrics: dict = {}
    if not bilingual_path.exists() or bilingual_path.read_bytes()[:4] != b"%PDF":
        return _failure(
            "invalid_pdf", "Bilingual PDF is missing or invalid.", checks, metrics
        )

    try:
        source = fitz.open(source_path)
        bilingual = fitz.open(bilingual_path)
    except Exception as exc:
        return _failure(
            "invalid_pdf",
            f"Bilingual PDF cannot be reopened: {exc}",
            checks,
            metrics,
        )

    try:
        metrics["source_pages"] = len(source)
        metrics["bilingual_pages"] = len(bilingual)
        same_page_layout = len(bilingual) == len(source)
        alternating_layout = len(bilingual) == len(source) * 2
        if not (same_page_layout or alternating_layout):
            return _failure(
                "bilingual_page_count",
                "Bilingual PDF page count is incompatible with the source.",
                checks,
                metrics,
            )
        if translated_result is not None and not translated_result.valid:
            return _failure(
                "translated_artifact_invalid",
                translated_result.message,
                checks,
                metrics,
            )

        if same_page_layout:
            width_ratios = [
                bilingual[index].rect.width
                / max(1.0, source[index].rect.width)
                for index in range(len(source))
            ]
            metrics["page_width_ratios"] = width_ratios
            if any(ratio < 1.5 for ratio in width_ratios):
                return _failure(
                    "bilingual_layout",
                    "Same-page bilingual PDF is not wide enough for side-by-side content.",
                    checks,
                    metrics,
                )

        bilingual_text = _document_text(bilingual)
        metrics["cjk_chars"] = len(CJK_RE.findall(bilingual_text))
        metrics["latin_words"] = len(LATIN_RE.findall(bilingual_text))
        if metrics["cjk_chars"] < 4 or metrics["latin_words"] < 3:
            return _failure(
                "bilingual_content_missing",
                "Bilingual PDF does not contain both source and target-language text.",
                checks,
                metrics,
            )
        return ArtifactValidationResult(
            True,
            None,
            "Bilingual artifact is valid.",
            (
                {
                    "name": "page_count",
                    "passed": True,
                    "message": "Page count is correct.",
                },
            ),
            metrics,
        )
    finally:
        source.close()
        bilingual.close()
