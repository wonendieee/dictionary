from __future__ import annotations

import re

EMAIL_RE = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE
)
IMO_RE = re.compile(r"\b\d{7}\b")
DATE_RE = re.compile(
    r"\b\d{1,2}[./-]\d{1,2}[./-](?:19|20)\d{2}\b"
)
CODE_RE = re.compile(r"\b\d{2,5}\b")
SHIP_LABEL_RE = re.compile(
    r"\bname\s+of\s+ship\s+(.+?)(?:\s+IMO\s+number|\s+\d{7}\b)",
    re.IGNORECASE,
)
SHIP_FORM_RE = re.compile(
    r"name\s+of\s*ship[\s\S]{0,120}?\n"
    r"([A-Z][A-Z0-9]*(?:[ \t]+[A-Z][A-Z0-9]*){1,5})"
    r"(?=[ \t]+[A-Z][a-z]+\b)"
)
PERSON_AUTH_RE = re.compile(
    r"\b([A-Z][A-Z ,]{4,60}?)\s*(?:Signature\s*)?"
    r"\((?i:duly\s+authorized)",
)
PERSON_AFTER_AUTH_RE = re.compile(
    r"(?i:Signature)\s*\([^)]*(?i:authorized)[^)]*\)\s*"
    r"([A-Z][A-Z ,]{4,60})"
)
MASTER_NAME_RE = re.compile(
    r"(?i:name)\s*\n\s*(?i:signature)\s*\n\s*"
    r"([A-Z][A-Z ,]{4,60})"
)
PHONE_RE = re.compile(
    r"(?i:\b(?:tel(?:ephone)?|fax|telefax))[ \t]*:?[ \t]*"
    r"(\+?\d[\d \t()-]{6,}\d)"
)


def _unique(matches) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in matches if value.strip()))


def extract_protected_values(text: str) -> dict[str, list[str]]:
    source = text or ""
    imo_numbers = _unique(IMO_RE.findall(source))
    dates = _unique(DATE_RE.findall(source))
    emails = _unique(EMAIL_RE.findall(source))
    excluded = set(
        imo_numbers
        + [part for date in dates for part in re.findall(r"\d+", date)]
    )
    codes = _unique(
        value for value in CODE_RE.findall(source) if value not in excluded
    )
    return {
        "ship_names": _unique(
            SHIP_LABEL_RE.findall(source) + SHIP_FORM_RE.findall(source)
        ),
        "person_names": _unique(
            PERSON_AUTH_RE.findall(source)
            + PERSON_AFTER_AUTH_RE.findall(source)
            + MASTER_NAME_RE.findall(source)
        ),
        "imo_numbers": imo_numbers,
        "dates": dates,
        "emails": emails,
        "contacts": _unique(PHONE_RE.findall(source)),
        "codes": codes,
    }


def _normalized(text: str) -> str:
    # PDF text extractors may encode visual word spacing as control characters
    # (for example ``\x03``). Treat every non-word separator consistently.
    return re.sub(r"[\W_]+", "", (text or "").casefold(), flags=re.UNICODE)


def missing_protected_values(
    values: dict[str, list[str]], output_text: str
) -> list[str]:
    normalized_output = _normalized(output_text)
    missing = []
    for group in values.values():
        for value in group:
            if _normalized(value) not in normalized_output:
                missing.append(value)
    return missing
