import re
import sqlite3
from pathlib import Path
from dataclasses import dataclass

DB_PATH = Path(__file__).resolve().parent.parent.parent.parent / "data" / "merged_dictionary.db"


@dataclass
class TermEntry:
    english_term: str
    english_term_normalized: str
    chinese_translations: str
    review_status: str


@dataclass
class MatchResult:
    term: str
    translation: str
    confidence: str
    match_type: str
    count: int = 1


def load_glossary(glossary_sources: list[str]) -> tuple[dict[str, TermEntry], list[dict]]:
    """Load terms from selected sources. Returns (high_confidence_dict, low_confidence_list)."""
    high_confidence: dict[str, TermEntry] = {}
    low_confidence: list[dict] = []

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        for source_spec in glossary_sources:
            parts = source_spec.split("/")
            source_name = parts[0]
            subcategory = parts[1] if len(parts) > 1 else None

            conditions = ["e.source = ?"]
            params = [source_name]
            if subcategory:
                conditions.append("it.subcategory = ? AND it.is_msc = 1")
                params.append(subcategory)

            where = " AND ".join(conditions)
            rows = conn.execute(
                "SELECT e.english_term, e.english_term_normalized, e.chinese_translations, "
                "e.review_status FROM entries e "
                "LEFT JOIN imo_terms it ON it.merged_entry_id=e.id WHERE " + where,
                params
            ).fetchall()

            for row in rows:
                entry = TermEntry(
                    english_term=row["english_term"],
                    english_term_normalized=row["english_term_normalized"],
                    chinese_translations=row["chinese_translations"],
                    review_status=row["review_status"],
                )
                if entry.review_status == "approved":
                    high_confidence[entry.english_term_normalized] = entry
                else:
                    low_confidence.append({
                        "english_term": entry.english_term,
                        "chinese_translations": entry.chinese_translations,
                    })
    finally:
        conn.close()

    return high_confidence, low_confidence


def match_and_replace(text: str, high_confidence: dict[str, TermEntry]) -> tuple[str, list[MatchResult]]:
    """Replace high-confidence terms directly in text. Returns (new_text, matches)."""
    matches: list[MatchResult] = []

    if not high_confidence:
        return text, matches

    # Sort keys by length descending for greedy longest-match
    sorted_keys = sorted(high_confidence.keys(), key=len, reverse=True)
    # Limit to 10000 terms for regex performance; enough for most glossaries
    pattern_keys = sorted_keys[:10000]
    pattern = r'\b(?:' + '|'.join(re.escape(k) for k in pattern_keys) + r')\b'

    def replacer(match):
        matched_text = match.group(0)
        norm = matched_text.strip().lower()
        if norm in high_confidence:
            entry = high_confidence[norm]
            matches.append(MatchResult(
                term=matched_text, translation=entry.chinese_translations,
                confidence="high", match_type="exact"
            ))
            return entry.chinese_translations
        return matched_text

    new_text = re.sub(pattern, replacer, text, flags=re.IGNORECASE)
    return new_text, matches
