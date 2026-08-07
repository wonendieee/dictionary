import logging
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import asyncio
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from string import Template
from contextlib import contextmanager

from app.services.llm_client import LLMConfig

logger = logging.getLogger(__name__)

EMPTY_PLACEHOLDER_RE = re.compile(r"^[\s()（）]*empty[\s()（）]*$", re.IGNORECASE)
PAREN_ONLY_RE = re.compile(r"^[\s()（）]+$")
CHINESE_EMPTY_PLACEHOLDERS = {"空", "(空)", "（空）"}
NO_SOURCE_PLACEHOLDER_RE = re.compile(
    r"(无源文本|没有源文本|未提供源文本|无需翻译|请提供.*翻译.*文本|提供需要翻译的文本|no\s+source\s+text|source\s+text\s+(?:is\s+)?(?:not\s+)?provided)",
    re.IGNORECASE,
)
CJK_RE = re.compile(r"[\u3400-\u9fff]")
LATIN_WORD_RE = re.compile(r"[A-Za-z]{3,}")
PageProgressCallback = Callable[[int, int], None]
_LEGACY_PDF2ZH_LOCK = threading.Lock()


class PDFMathTranslateUnavailable(RuntimeError):
    pass


def translate_pdf_with_pdfmath(
    input_path: Path,
    output_dir: Path,
    source_lang: str,
    target_lang: str,
    config: LLMConfig,
    glossary_terms: list[dict],
    progress_callback: PageProgressCallback | None = None,
) -> tuple[Path, Path]:
    """Translate PDF with PDFMathTranslate/pdf2zh preserving layout."""
    output_dir.mkdir(parents=True, exist_ok=True)
    service, envs = _pdf2zh_service_config(config)
    lang_in = _lang_code(source_lang)
    lang_out = _lang_code(target_lang)
    prompt = _build_prompt(glossary_terms)
    _clear_legacy_pdf2zh_cache()

    runtime_python = _pdf2zh_runtime_python()
    if runtime_python is not None:
        logger.info(
            "PDFMathTranslate primary engine: pdf2zh-next 2.8.2 via %s; "
            "LLM service=%s model=%s",
            runtime_python,
            service,
            envs.get("OPENAI_MODEL") or envs.get("OLLAMA_MODEL") or "default",
        )
        outputs = _translate_with_external_runtime(
            runtime_python,
            input_path,
            output_dir,
            lang_in,
            lang_out,
            service,
            envs,
            prompt,
            glossary_terms,
            progress_callback,
        )
    else:
        try:
            outputs = _translate_with_module(
                input_path,
                output_dir,
                lang_in,
                lang_out,
                service,
                envs,
                prompt,
                progress_callback,
            )
        except (ImportError, ModuleNotFoundError):
            outputs = _translate_with_cli(
                input_path,
                output_dir,
                lang_in,
                lang_out,
                service,
                envs,
                prompt,
                progress_callback,
            )
    for output in outputs:
        restored = _restore_missing_protected_values(input_path, output)
        if restored:
            logger.info(
                "Restored %d protected PDF values at source coordinates: %s",
                len(restored),
                restored,
            )
        _remove_empty_placeholders(output)
        _repair_untranslated_footnotes(
            input_path, output, lang_in, lang_out, config, glossary_terms
        )
        _remove_empty_placeholders(output)
    return outputs


def _restore_missing_protected_values(
    source_path: Path,
    output_path: Path,
) -> list[str]:
    """Restore identifiers dropped by the layout engine without retranslating."""
    if not source_path.is_file() or not output_path.is_file():
        return []

    import fitz
    from app.services.protected_values import (
        extract_protected_values,
        missing_protected_values,
    )

    source = fitz.open(source_path)
    output = fitz.open(output_path)
    tmp_path = output_path.with_name(f"{output_path.stem}.protected{output_path.suffix}")
    restored: list[str] = []
    try:
        if len(source) != len(output):
            return []
        source_text = _document_text_for_restore(source)
        output_text = _document_text_for_restore(output)
        protected = extract_protected_values(source_text)
        missing = missing_protected_values(protected, output_text)
        if not missing:
            return []

        insertions: dict[int, list[tuple[object, str, float]]] = {}
        for value in missing:
            for page_index, source_page in enumerate(source):
                rects = source_page.search_for(value)
                if not rects:
                    continue
                output_page = output[page_index]
                x_scale = output_page.rect.width / max(1.0, source_page.rect.width)
                y_scale = output_page.rect.height / max(1.0, source_page.rect.height)
                for source_rect in rects:
                    target = fitz.Rect(
                        source_rect.x0 * x_scale,
                        source_rect.y0 * y_scale,
                        source_rect.x1 * x_scale,
                        source_rect.y1 * y_scale,
                    )
                    fontsize = max(5.0, min(12.0, source_rect.height * y_scale * 0.8))
                    insertions.setdefault(page_index, []).append(
                        (target, value, fontsize)
                    )
                restored.append(value)
                break

        if not insertions:
            return []

        for page_index, items in insertions.items():
            page = output[page_index]
            for rect, _, _ in items:
                page.add_redact_annot(rect, fill=(1, 1, 1))
            page.apply_redactions()
            for rect, value, fontsize in items:
                baseline = (rect.x0, rect.y1 - max(0.5, rect.height * 0.12))
                page.insert_text(
                    baseline,
                    value,
                    fontname="helv",
                    fontsize=fontsize,
                    color=(0, 0, 0),
                )

        tmp_path.unlink(missing_ok=True)
        output.save(tmp_path, garbage=4, deflate=True)
    finally:
        source.close()
        output.close()

    if restored:
        tmp_path.replace(output_path)
    else:
        tmp_path.unlink(missing_ok=True)
    return list(dict.fromkeys(restored))


def _document_text_for_restore(document) -> str:
    return "\n".join(page.get_text() for page in document)


def _pdf2zh_runtime_python() -> Path | None:
    configured = (os.getenv("PDF2ZH_PYTHON") or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return candidate.resolve()
        raise PDFMathTranslateUnavailable(
            f"PDF2ZH_PYTHON does not point to a Python executable: {candidate}"
        )

    from app.paths import get_project_root

    executable = "python.exe" if os.name == "nt" else "python"
    candidate = get_project_root() / ".pdf2zh-runtime" / (
        "Scripts" if os.name == "nt" else "bin"
    ) / executable
    return candidate.resolve() if candidate.is_file() else None


def _parse_worker_event(line: str) -> dict | None:
    marker = "PDF2ZH_EVENT "
    offset = (line or "").find(marker)
    if offset < 0:
        return None
    payload = (line[offset + len(marker):]).strip()
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _translate_with_external_runtime(
    runtime_python: Path,
    input_path: Path,
    output_dir: Path,
    lang_in: str,
    lang_out: str,
    service: str,
    envs: dict,
    prompt: Template,
    glossary_terms: list[dict],
    progress_callback: PageProgressCallback | None,
) -> tuple[Path, Path]:
    worker = Path(__file__).with_name("pdf2zh_worker.py")
    if not worker.is_file():
        raise PDFMathTranslateUnavailable(f"pdf2zh worker not found: {worker}")

    request = {
        "input": str(input_path.resolve()),
        "output": str(output_dir.resolve()),
        "lang_in": lang_in,
        "lang_out": lang_out,
        "service": service,
        "thread": 4,
        "envs": {key: value for key, value in envs.items() if value is not None},
        "system_prompt": (
            "You are a professional maritime and port-state-control translator. "
            "Translate all headings, field labels, descriptions, notes, and action text. "
            "Preserve vessel/person names, IMO numbers, dates, contact details, codes, "
            "checkboxes, and formula placeholders exactly. Output translation only."
        ),
        "glossary_terms": glossary_terms,
    }
    request_path: Path | None = None
    process = None
    tail: list[str] = []
    result: dict | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".pdf2zh-request.json",
            prefix=".",
            dir=output_dir,
            delete=False,
        ) as handle:
            json.dump(request, handle, ensure_ascii=False)
            request_path = Path(handle.name)

        run_env = os.environ.copy()
        run_env["PYTHONUTF8"] = "1"
        process = subprocess.Popen(
            [str(runtime_python), str(worker), str(request_path)],
            cwd=str(output_dir),
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert process.stdout is not None
        for line in process.stdout:
            clean = line.rstrip()
            if clean:
                tail.append(clean)
                tail = tail[-80:]
            event = _parse_worker_event(clean)
            if event is None:
                continue
            if event.get("type") == "progress" and progress_callback:
                _notify_progress(
                    progress_callback,
                    int(event.get("current") or 0),
                    int(event.get("total") or 0),
                    str(event.get("message") or "PDF translation"),
                )
            elif event.get("type") == "result":
                result = event

        returncode = process.wait()
        if returncode != 0:
            raise RuntimeError(
                "PDFMathTranslate worker failed: " + "\n".join(tail)[-4000:]
            )
        if not result:
            raise RuntimeError(
                "PDFMathTranslate worker finished without output metadata: "
                + "\n".join(tail)[-2000:]
            )

        mono = Path(str(result.get("mono", "")))
        dual = Path(str(result.get("dual", "")))
        if not mono.is_file() or not dual.is_file():
            raise RuntimeError("PDFMathTranslate worker output PDFs were not found")
        return mono, dual
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        if request_path is not None:
            request_path.unlink(missing_ok=True)


def _notify_progress(
    callback: PageProgressCallback,
    current: int,
    total: int,
    message: str,
) -> None:
    try:
        callback(current, total, message)
    except TypeError:
        callback(current, total)


def _translate_with_module(
    input_path: Path,
    output_dir: Path,
    lang_in: str,
    lang_out: str,
    service: str,
    envs: dict,
    prompt: Template,
    progress_callback: PageProgressCallback | None,
) -> tuple[Path, Path]:
    try:
        from pdf2zh import translate
    except ImportError:
        return _translate_with_legacy_module(
            input_path,
            output_dir,
            lang_in,
            lang_out,
            service,
            envs,
            progress_callback,
        )

    page_count = _page_count(input_path)
    if progress_callback:
        progress_callback(0, page_count)
    result = translate(
        files=[str(input_path)],
        output=str(output_dir),
        lang_in=lang_in,
        lang_out=lang_out,
        service=service,
        thread=4,
        envs=envs,
        prompt=prompt,
        ignore_cache=True,
    )
    if not result:
        raise RuntimeError("PDFMathTranslate did not produce output files")
    if progress_callback:
        progress_callback(page_count, page_count)
    mono, dual = result[0]
    return Path(mono), Path(dual)


def _translate_with_legacy_module(
    input_path: Path,
    output_dir: Path,
    lang_in: str,
    lang_out: str,
    service: str,
    envs: dict,
    progress_callback: PageProgressCallback | None,
) -> tuple[Path, Path]:
    from pdf2zh import pdf2zh

    run_env = os.environ.copy()
    run_env.update({k: str(v) for k, v in envs.items() if v is not None})
    with (
        _LEGACY_PDF2ZH_LOCK,
        _legacy_progress_reporting(progress_callback),
        _patched_environ(run_env),
        _pushd(output_dir),
    ):
        pdf2zh.setup_log()
        pdf2zh.extract_text(
            files=[str(input_path.resolve())],
            lang_in=lang_in,
            lang_out=lang_out,
            service=_legacy_service_name(service, envs),
            thread=4,
        )

    stem = input_path.stem
    mono = output_dir / f"{stem}-zh.pdf"
    dual = output_dir / f"{stem}-dual.pdf"
    if not mono.exists() or not dual.exists():
        raise RuntimeError("PDFMathTranslate finished but output PDFs were not found")
    return mono, dual


def _translate_with_cli(
    input_path: Path,
    output_dir: Path,
    lang_in: str,
    lang_out: str,
    service: str,
    envs: dict,
    prompt: Template,
    progress_callback: PageProgressCallback | None,
) -> tuple[Path, Path]:
    exe = shutil.which("pdf2zh") or _venv_pdf2zh_exe()
    if not exe:
        raise PDFMathTranslateUnavailable(
            "PDF translation requires PDFMathTranslate/pdf2zh. "
            "Install it with `pip install pdf2zh` in a Python 3.11-3.12 environment, "
            "or put the official pdf2zh executable on PATH."
        )

    run_env = os.environ.copy()
    run_env.update({k: str(v) for k, v in envs.items() if v is not None})
    cmd = [
        exe,
        str(input_path.resolve()),
        "-li",
        lang_in,
        "-lo",
        lang_out,
        "-s",
        _legacy_service_name(service, envs),
        "-t",
        "4",
    ]
    page_count = _page_count(input_path)
    if progress_callback:
        progress_callback(0, page_count)
    completed = subprocess.run(
        cmd,
        env=run_env,
        cwd=str(output_dir),
        capture_output=True,
        text=True,
        timeout=3600,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "PDFMathTranslate failed: "
            + (completed.stderr or completed.stdout or "unknown error")[-2000:]
        )
    if progress_callback:
        progress_callback(page_count, page_count)

    stem = input_path.stem
    mono = output_dir / f"{stem}-zh.pdf"
    dual = output_dir / f"{stem}-dual.pdf"
    if not mono.exists() or not dual.exists():
        raise RuntimeError("PDFMathTranslate finished but output PDFs were not found")
    return mono, dual


def _with_page_progress(
    iterable: Iterable,
    total: int,
    callback: PageProgressCallback | None,
) -> Iterator:
    for current, item in enumerate(iterable, 1):
        yield item
        if callback:
            callback(current, total)


@contextmanager
def _legacy_progress_reporting(callback: PageProgressCallback | None):
    if callback is None:
        yield
        return

    import pdf2zh.high_level as high_level

    original_tqdm = high_level.tqdm.tqdm

    def reporting_tqdm(iterable, *args, total=None, **kwargs):
        wrapped = original_tqdm(iterable, *args, total=total, **kwargs)
        return _with_page_progress(wrapped, int(total or 0), callback)

    high_level.tqdm.tqdm = reporting_tqdm
    try:
        yield
    finally:
        high_level.tqdm.tqdm = original_tqdm


def _page_count(input_path: Path) -> int:
    import fitz

    document = fitz.open(input_path)
    try:
        return len(document)
    finally:
        document.close()


def _pdf2zh_service_config(config: LLMConfig) -> tuple[str, dict]:
    if config.provider in {"deepseek", "openai", "glm"}:
        return "openai", {
            "OPENAI_BASE_URL": config.base_url,
            "OPENAI_API_KEY": config.api_key,
            "OPENAI_MODEL": config.model,
            "OPENAI_STREAM": "false",
        }
    if config.provider == "ollama":
        return "ollama", {
            "OLLAMA_HOST": config.base_url,
            "OLLAMA_MODEL": config.model,
        }
    raise RuntimeError(
        f"PDFMathTranslate adapter does not support provider '{config.provider}'. "
        "Use an OpenAI-compatible provider such as DeepSeek/OpenAI/GLM, or Ollama."
    )


def _build_prompt(glossary_terms: list[dict]) -> Template:
    lines = []
    seen = set()
    for item in glossary_terms[:400]:
        source = (item.get("term") or item.get("source_term") or "").strip()
        target = (item.get("translation") or "").strip()
        if not source or not target:
            continue
        key = (source.lower(), target)
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"- {source} => {target}")

    glossary = "\n".join(lines) if lines else "(none)"
    return Template(
        "You are a professional maritime/navigation translator.\n"
        "Translate from $lang_in to $lang_out.\n"
        "Use the glossary translations exactly where they fit the sentence. "
        "If a glossary translation is semantically awkward, use the most fluent maritime term.\n"
        "Keep repeated source words and phrases translated consistently unless the context requires a different meaning. "
        "Use \"Interim Guidelines\" consistently as \"《临时指南》\" unless the glossary says otherwise.\n"
        "For Chinese output, use result/target-first ordering: place the main result/action and target/object before long purpose/background clauses. "
        "For patterns like \"with the aim of ..., approved/adopted/endorsed ...\", translate as \"批准/通过/同意了...，目的是...\".\n"
        "If the source text is empty, whitespace-only, or a layout placeholder such as \"(empty)\" or \"empty\", output nothing; never emit \"empty\", \"(empty)\", or \"（空）\".\n"
        "Translate short headings, annex labels, numbered headings, and footnotes even when they are short. "
        "Never answer that source text is missing when the source contains letters, numbers, or a footnote marker.\n"
        "Preserve formula placeholders such as {v1} and output only the translated text.\n"
        "Document paths, document numbers, and page headers/footers may remain unchanged. "
        "Footnote markers may remain unchanged, but complete footnote sentences must be translated.\n"
        "Glossary:\n"
        f"{glossary}\n\n"
        "Source Text:\n$text\n\n"
        "Translated Text:"
    )


def _remove_empty_placeholders(pdf_path: Path):
    if not pdf_path.exists():
        return

    try:
        import fitz
    except ImportError:
        return

    tmp_path = pdf_path.with_name(f"{pdf_path.stem}.cleaned{pdf_path.suffix}")
    changed = False
    try:
        doc = fitz.open(str(pdf_path))
        try:
            for page in doc:
                redactions = 0
                for block in page.get_text("dict").get("blocks", []):
                    for line in block.get("lines", []):
                        text = "".join(
                            span.get("text", "") for span in line.get("spans", [])
                        ).strip()
                        if not _is_empty_placeholder(text):
                            continue
                        rect = fitz.Rect(line.get("bbox"))
                        if rect.is_empty or rect.is_infinite:
                            continue
                        rect.x0 -= 1
                        rect.y0 -= 1
                        rect.x1 += 1
                        rect.y1 += 1
                        page.add_redact_annot(rect, fill=(1, 1, 1))
                        redactions += 1
                if redactions:
                    page.apply_redactions()
                    changed = True

            if changed:
                if tmp_path.exists():
                    tmp_path.unlink()
                doc.save(str(tmp_path), garbage=4, deflate=True)
        finally:
            doc.close()

        if changed:
            tmp_path.replace(pdf_path)
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        logger.warning("Failed to remove empty placeholders from %s: %s", pdf_path, exc)


def _is_empty_placeholder(text: str) -> bool:
    compact = "".join((text or "").split())
    if not compact:
        return False
    if EMPTY_PLACEHOLDER_RE.match(compact):
        return True
    if compact in CHINESE_EMPTY_PLACEHOLDERS:
        return True
    if (NO_SOURCE_PLACEHOLDER_RE.search(text or "") or NO_SOURCE_PLACEHOLDER_RE.search(compact)) and len(compact) <= 90:
        return True
    return bool(PAREN_ONLY_RE.match(compact))


def _repair_untranslated_footnotes(
    input_path: Path,
    output_path: Path,
    lang_in: str,
    lang_out: str,
    config: LLMConfig,
    glossary_terms: list[dict],
):
    if lang_out != "zh" or not output_path.exists():
        return

    try:
        import fitz
        from app.services.pdf_parser import parse_pdf

        blocks, _, _ = parse_pdf(input_path)
        footnotes = [
            block for block in blocks
            if block.block_type == "footnote" and block.bbox and _has_translatable_latin_text(block.text)
        ]
        if not footnotes:
            return

        candidates = []
        doc = fitz.open(str(output_path))
        try:
            for footnote in footnotes:
                if footnote.page < 0 or footnote.page >= len(doc):
                    continue
                page = doc[footnote.page]
                current_rect, current_text = _find_output_footnote(page, footnote)
                if current_rect is None:
                    continue
                if _needs_footnote_repair(footnote.text, current_text, lang_out):
                    candidates.append((footnote, current_rect))
        finally:
            doc.close()

        if not candidates:
            return

        translations = _translate_footnotes(
            [footnote for footnote, _ in candidates],
            lang_in,
            lang_out,
            config,
            glossary_terms,
        )
        if not translations:
            return

        _overlay_footnote_translations(output_path, candidates, translations)
    except Exception as exc:
        logger.warning("Failed to repair PDF footnotes in %s: %s", output_path, exc)


def _find_output_footnote(page, source_block):
    import fitz

    source_rect = fitz.Rect(*source_block.bbox)
    search_top = max(source_rect.y0 - 45.0, page.rect.y1 - 145.0)
    text_lines = []
    marker_lines = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            line_text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
            if not line_text:
                continue
            rect = fitz.Rect(line.get("bbox"))
            if rect.y0 < search_top:
                continue
            if _looks_like_footer_path(line_text):
                continue
            if line_text in {"*", "†", "‡"}:
                marker_lines.append((rect, line_text))
                continue
            if _has_translatable_latin_text(line_text):
                text_lines.append((rect, line_text))

    if not text_lines:
        return source_rect, page.get_textbox(source_rect).strip()

    rects = [rect for rect, _ in text_lines]
    for marker_rect, _ in marker_lines:
        if any(abs(marker_rect.y0 - rect.y0) < 35.0 or abs(marker_rect.y1 - rect.y0) < 35.0 for rect in rects):
            rects.append(marker_rect)
    current_rect = _union_rects(rects)
    current_text = " ".join(text for _, text in sorted(text_lines, key=lambda item: (item[0].y0, item[0].x0)))
    return current_rect, current_text


def _translate_footnotes(
    footnotes: list,
    lang_in: str,
    lang_out: str,
    config: LLMConfig,
    glossary_terms: list[dict],
) -> dict[int, str]:
    blocks = []
    for idx, footnote in enumerate(footnotes):
        blocks.append({
            "id": str(idx),
            "text": footnote.text,
            "required_glossary": _required_glossary_for_text(footnote.text, glossary_terms),
        })

    async def _run():
        import httpx
        from app.services.llm_client import translate_blocks

        async with httpx.AsyncClient() as client:
            return await translate_blocks(
                client,
                config,
                blocks,
                [],
                _language_name(lang_in),
                _language_name(lang_out),
            )

    results = _run_coroutine(_run)
    translations: dict[int, str] = {}
    for item in results or []:
        try:
            idx = int(str(item.get("id")))
        except (TypeError, ValueError):
            continue
        text = _clean_footnote_translation(str(item.get("text", "")))
        if text:
            translations[idx] = text
    return translations


def _overlay_footnote_translations(output_path: Path, candidates: list, translations: dict[int, str]):
    import fitz

    tmp_path = output_path.with_name(f"{output_path.stem}.footnotes{output_path.suffix}")
    doc = fitz.open(str(output_path))
    changed = False
    try:
        by_page: dict[int, list[tuple]] = {}
        for idx, (footnote, current_rect) in enumerate(candidates):
            translation = translations.get(idx)
            if not translation:
                continue
            by_page.setdefault(footnote.page, []).append((footnote, current_rect, translation))

        for page_num, items in by_page.items():
            if page_num < 0 or page_num >= len(doc):
                continue
            page = doc[page_num]
            for _, current_rect, _ in items:
                page.add_redact_annot(_pad_rect(current_rect, page, 1.0), fill=(1, 1, 1))
            page.apply_redactions()
            for footnote, _, translation in items:
                target = _footnote_insert_rect(page, footnote.bbox)
                _insert_footnote_text(page, target, _ensure_marker(footnote.text, translation))
                changed = True

        if changed:
            if tmp_path.exists():
                tmp_path.unlink()
            doc.save(str(tmp_path), garbage=4, deflate=True)
    finally:
        doc.close()

    if changed:
        tmp_path.replace(output_path)
    elif tmp_path.exists():
        tmp_path.unlink(missing_ok=True)


def _run_coroutine(factory):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())

    result = []
    error = []

    def runner():
        try:
            result.append(asyncio.run(factory()))
        except Exception as exc:  # pragma: no cover - defensive path for direct async callers
            error.append(exc)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return result[0] if result else None


def _insert_footnote_text(page, rect, text: str):
    for fontsize in (8, 7.5, 7, 6.5, 6, 5.5):
        rc = page.insert_textbox(
            rect,
            text,
            fontname="china-s",
            fontsize=fontsize,
            align=0,
        )
        if rc >= 0:
            return
    page.insert_text((rect.x0, rect.y0 + 7), text[:400], fontname="china-s", fontsize=6)


def _footnote_insert_rect(page, bbox) -> object:
    import fitz

    rect = fitz.Rect(*bbox)
    return fitz.Rect(
        rect.x0,
        max(page.rect.y0, rect.y0 - 1.0),
        max(rect.x1, page.rect.x1 - 96.0),
        min(page.rect.y1 - 58.0, rect.y1 + 18.0),
    )


def _pad_rect(rect, page, padding: float):
    import fitz

    padded = fitz.Rect(rect)
    padded.x0 = max(page.rect.x0, padded.x0 - padding)
    padded.y0 = max(page.rect.y0, padded.y0 - padding)
    padded.x1 = min(page.rect.x1, padded.x1 + padding)
    padded.y1 = min(page.rect.y1, padded.y1 + padding)
    return padded


def _union_rects(rects):
    import fitz

    merged = fitz.Rect(rects[0])
    for rect in rects[1:]:
        merged.include_rect(rect)
    return merged


def _needs_footnote_repair(source_text: str, current_text: str, lang_out: str) -> bool:
    if lang_out == "zh" and CJK_RE.search(current_text or ""):
        return False
    if _has_translatable_latin_text(current_text):
        return True
    return not (current_text or "").strip() and _has_translatable_latin_text(source_text)


def _has_translatable_latin_text(text: str) -> bool:
    return len(LATIN_WORD_RE.findall(text or "")) >= 3


def _looks_like_footer_path(text: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:\\", text or ""))


def _required_glossary_for_text(text: str, glossary_terms: list[dict]) -> list[dict]:
    lowered = (text or "").lower()
    required = []
    seen = set()
    for item in glossary_terms[:400]:
        source = (item.get("term") or item.get("source_term") or "").strip()
        target = (item.get("translation") or "").strip()
        if not source or not target or source.lower() not in lowered:
            continue
        key = (source.lower(), target)
        if key in seen:
            continue
        seen.add(key)
        required.append({"source_term": source, "translation": target})
    return required


def _clean_footnote_translation(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned or _is_empty_placeholder(cleaned):
        return ""
    return cleaned


def _ensure_marker(source_text: str, translation: str) -> str:
    marker_match = re.match(r"^\s*([*†‡])", source_text or "")
    if not marker_match:
        return translation
    marker = marker_match.group(1)
    return translation if translation.lstrip().startswith(marker) else f"{marker} {translation}"


def _language_name(code: str) -> str:
    if code == "zh":
        return "Simplified Chinese"
    if code == "en":
        return "English"
    return code


def _lang_code(lang: str) -> str:
    normalized = (lang or "").strip().lower()
    if "chinese" in normalized or normalized in {"zh", "cn"}:
        return "zh"
    if "english" in normalized or normalized == "en":
        return "en"
    return normalized[:2] or "en"


def _legacy_service_name(service: str, envs: dict) -> str:
    if service == "openai":
        model = envs.get("OPENAI_MODEL")
        return f"openai:{model}" if model else "openai"
    if service == "ollama":
        model = envs.get("OLLAMA_MODEL")
        return f"ollama:{model}" if model else "ollama"
    return service


def _clear_legacy_pdf2zh_cache():
    cache_dir = Path(tempfile.gettempdir()) / "cache" / _legacy_cache_key()
    if cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)


def _legacy_cache_key() -> str:
    import hashlib
    h = hashlib.sha256()
    h.update(str("PDFMathTranslate").encode())
    return h.hexdigest()[0:20]


def _venv_pdf2zh_exe() -> str | None:
    scripts_dir = Path(sys.executable).resolve().parent
    exe = scripts_dir / ("pdf2zh.exe" if os.name == "nt" else "pdf2zh")
    return str(exe) if exe.exists() else None


@contextmanager
def _pushd(path: Path):
    old = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


@contextmanager
def _patched_environ(values: dict):
    old = os.environ.copy()
    os.environ.clear()
    os.environ.update(values)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(old)
