import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.services.block_translation import translate_units
from app.services.llm_client import LLMConfig


class BlockTranslationTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_timeout_keeps_completed_translation(self):
        units = [
            {
                "id": "0",
                "parent_id": 0,
                "part": 0,
                "text": "Deficiency rectified",
                "required_glossary": [],
            }
        ]

        async def slow_review(*args, **kwargs):
            await asyncio.sleep(1)
            return []

        with (
            patch(
                "app.services.block_translation.translate_blocks",
                new=AsyncMock(
                    return_value=[{"id": "0", "text": "缺陷已纠正"}]
                ),
            ),
            patch(
                "app.services.block_translation.review_translation_blocks",
                new=AsyncMock(side_effect=slow_review),
            ),
        ):
            result = await translate_units(
                units,
                {"0": []},
                [],
                LLMConfig("glm", "key", "url", "model"),
                "English",
                "Simplified Chinese",
                None,
                review_timeout_seconds=0.01,
            )

        self.assertEqual(result.translated, {0: "缺陷已纠正"})
        self.assertTrue(
            any(note.get("reason") == "review_timeout" for note in result.quality_notes)
        )

    async def test_masks_and_restores_protected_names(self):
        units = [
            {
                "id": "0",
                "parent_id": 0,
                "part": 0,
                "text": "Ship CMA CGM DALILA inspected",
                "required_glossary": [],
            }
        ]
        translated_payloads = []

        async def fake_translate(
            client, config, blocks, glossary, source_lang, target_lang, semaphore
        ):
            translated_payloads.extend(blocks)
            return [{"id": "0", "text": "船舶 {{pv_0}} 已检查"}]

        async def fake_review(
            client, config, blocks, source_lang, target_lang, semaphore
        ):
            return [
                {
                    "id": "0",
                    "text": blocks[0]["translation"],
                    "notes": [],
                }
            ]

        with (
            patch(
                "app.services.block_translation.translate_blocks",
                new=AsyncMock(side_effect=fake_translate),
            ),
            patch(
                "app.services.block_translation.review_translation_blocks",
                new=AsyncMock(side_effect=fake_review),
            ),
        ):
            result = await translate_units(
                units,
                {"0": []},
                [],
                LLMConfig("glm", "key", "url", "model"),
                "English",
                "Simplified Chinese",
                None,
                {"ship_names": ["CMA CGM DALILA"]},
            )

        self.assertNotIn("CMA CGM DALILA", translated_payloads[0]["text"])
        self.assertEqual(result.translated, {0: "船舶 CMA CGM DALILA 已检查"})

    async def test_returns_all_parent_blocks_and_reports_counter(self):
        units = [
            {
                "id": "0",
                "parent_id": 0,
                "part": 0,
                "text": "Deficiency rectified",
                "required_glossary": [],
            }
        ]
        progress = []
        with (
            patch(
                "app.services.block_translation.translate_blocks",
                new=AsyncMock(
                    return_value=[{"id": "0", "text": "缺陷已纠正"}]
                ),
            ),
            patch(
                "app.services.block_translation.review_translation_blocks",
                new=AsyncMock(
                    return_value=[
                        {"id": "0", "text": "缺陷已纠正", "notes": []}
                    ]
                ),
            ),
        ):
            result = await translate_units(
                units,
                {"0": []},
                [],
                LLMConfig("glm", "key", "url", "model"),
                "English",
                "Simplified Chinese",
                lambda current, total: progress.append((current, total)),
            )
        self.assertEqual(result.translated, {0: "缺陷已纠正"})
        self.assertEqual(progress[-1], (1, 1))

    async def test_missing_unit_is_terminal(self):
        units = [
            {
                "id": "0",
                "parent_id": 0,
                "part": 0,
                "text": "Translate me",
                "required_glossary": [],
            }
        ]
        with patch(
            "app.services.block_translation.translate_blocks",
            new=AsyncMock(return_value=[]),
        ):
            with self.assertRaisesRegex(RuntimeError, "1 missing blocks"):
                await translate_units(
                    units,
                    {"0": []},
                    [],
                    LLMConfig("glm", "key", "url", "model"),
                    "English",
                    "Simplified Chinese",
                    None,
                )


if __name__ == "__main__":
    unittest.main()
