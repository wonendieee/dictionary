"""Run official PDFMathTranslate-next in an isolated supported runtime."""

from __future__ import annotations

import asyncio
import csv
import json
import sys
import tempfile
from pathlib import Path


EVENT_PREFIX = "PDF2ZH_EVENT "


def emit(payload: dict) -> None:
    print(EVENT_PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)


async def translate_request(request: dict) -> None:
    from pdf2zh_next.config import (
        BasicSettings,
        OllamaSettings,
        OpenAISettings,
        PDFSettings,
        SettingsModel,
        TranslationSettings,
    )
    from pdf2zh_next.high_level import do_translate_async_stream

    envs = request.get("envs") or {}
    service = request.get("service") or "openai"
    if service == "ollama":
        model = envs.get("OLLAMA_MODEL")
        engine_settings = OllamaSettings(
            ollama_model=model,
            ollama_host=envs.get("OLLAMA_HOST"),
        )
    else:
        model = envs.get("OPENAI_MODEL")
        engine_settings = OpenAISettings(
            openai_model=model,
            openai_base_url=envs.get("OPENAI_BASE_URL"),
            openai_api_key=envs.get("OPENAI_API_KEY"),
            openai_timeout="180",
        )
    emit(
        {
            "type": "engine",
            "engine": "pdf2zh-next",
            "version": "2.8.2",
            "service": service,
            "model": model,
        }
    )

    glossary_path: Path | None = None
    try:
        terms = request.get("glossary_terms") or []
        if terms:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8-sig",
                newline="",
                suffix=".csv",
                prefix="pdf2zh-glossary-",
                dir=request["output"],
                delete=False,
            ) as glossary_file:
                writer = csv.DictWriter(
                    glossary_file, fieldnames=["source", "target", "tgt_lng"]
                )
                writer.writeheader()
                for term in terms:
                    source = (term.get("term") or term.get("source_term") or "").strip()
                    target = (term.get("translation") or "").strip()
                    if source and target:
                        writer.writerow(
                            {
                                "source": source,
                                "target": target,
                                "tgt_lng": request["lang_out"],
                            }
                        )
                glossary_path = Path(glossary_file.name)

        settings = SettingsModel(
            basic=BasicSettings(debug=False),
            translation=TranslationSettings(
                lang_in=request["lang_in"],
                lang_out=request["lang_out"],
                output=request["output"],
                qps=int(request.get("thread") or 4),
                pool_max_workers=int(request.get("thread") or 4),
                ignore_cache=False,
                custom_system_prompt=request.get("system_prompt"),
                glossaries=str(glossary_path) if glossary_path else None,
                no_auto_extract_glossary=True,
            ),
            pdf=PDFSettings(
                translate_table_text=True,
                watermark_output_mode="no_watermark",
                enhance_compatibility=False,
            ),
            translate_engine_settings=engine_settings,
        )

        result_payload = None
        async for event in do_translate_async_stream(settings, request["input"]):
            event_type = event.get("type")
            if event_type in {"progress_start", "progress_update", "progress_end"}:
                overall = float(event.get("overall_progress") or 0.0)
                stage = str(event.get("stage") or "PDF translation")
                stage_current = int(event.get("stage_current") or 0)
                stage_total = int(event.get("stage_total") or 0)
                emit(
                    {
                        "type": "progress",
                        "current": max(0, min(999, round(overall * 10))),
                        "total": 1000,
                        "message": f"{stage} {stage_current}/{stage_total}",
                    }
                )
            elif event_type == "finish":
                result = event["translate_result"]
                result_payload = {
                    "type": "result",
                    "mono": str(Path(result.mono_pdf_path).resolve()),
                    "dual": str(Path(result.dual_pdf_path).resolve()),
                    "seconds": float(result.total_seconds),
                    "token_usage": event.get("token_usage") or {},
                }
            elif event_type == "error":
                raise RuntimeError(str(event.get("error") or "pdf2zh-next failed"))

        if result_payload is None:
            raise RuntimeError("pdf2zh-next did not return output files")
        emit(result_payload)
    finally:
        if glossary_path is not None:
            glossary_path.unlink(missing_ok=True)


def main(request_path: str) -> int:
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    asyncio.run(translate_request(request))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: pdf2zh_worker.py REQUEST.json")
    raise SystemExit(main(sys.argv[1]))
