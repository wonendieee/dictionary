"""
Step 2: Terminology extraction from parsed IMO documents.
Uses spaCy NLP to extract professional terms: noun phrases, named entities,
acronyms, and technical compound terms. Ranks by TF-IDF-like scoring.
"""
import json
import csv
import re
import logging
from pathlib import Path
from collections import defaultdict, Counter
from dataclasses import dataclass, field

import spacy
from spacy.matcher import Matcher
from spacy.tokens import Doc

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
INPUT_FILE = DATA_DIR / "parsed_docs.jsonl"
OUTPUT_FILE = DATA_DIR / "extracted_terms.csv"

# ── Configuration ──────────────────────────────────────────────
MIN_DOC_FREQ = 5           # term must appear in at least N documents
MIN_GLOBAL_FREQ = 10        # term must appear at least N times total
MAX_TERMS = 0               # max terms to output (0 = no limit, output all)
MAX_WORDS = 2               # max words per term (1-2 word professional terms)
BATCH_SIZE = 200            # documents to process before logging progress
# ────────────────────────────────────────────────────────────────

# Stopwords: general English + maritime procedural
STOPWORDS = {
    # ── General English stopwords ──
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "from", "by", "as", "is", "was", "are", "were", "be",
    "been", "being", "have", "has", "had", "do", "does", "did", "will",
    "would", "could", "should", "may", "might", "shall", "can", "need",
    "dare", "ought", "used", "it", "its", "he", "she", "they", "them",
    "their", "his", "her", "my", "your", "our", "we", "you", "i", "me",
    "us", "who", "whom", "which", "what", "when", "where", "why", "how",
    "all", "each", "every", "both", "few", "more", "most", "other",
    "some", "such", "no", "not", "nor", "only", "own", "same", "so",
    "than", "too", "very", "just", "about", "above", "after", "again",
    "against", "between", "during", "before", "behind", "below",
    "beneath", "beside", "into", "through", "throughout", "toward",
    "towards", "under", "until", "up", "down", "out", "off", "over",
    "while", "if", "then", "else", "also", "any", "even", "still",
    "yet", "now", "here", "there", "this", "that", "these", "those",
    "one", "two", "three", "four", "five", "first", "second", "third",
    "new", "old", "high", "low", "many", "much", "well",
    # ── IMO procedural / bureaucratic stopwords ──
    "committee", "session", "document", "documents", "agenda", "item",
    "items", "secretariat", "mr", "ms", "mrs", "dr", "prof",
    "annex", "appendix", "paragraph", "paragraphs", "subparagraph",
    "regulation", "regulations", "chapter", "section", "sections",
    "part", "parts", "page", "pages", "figure", "figures", "table",
    "tables", "note", "notes", "proposal", "proposals", "submission",
    "submissions", "submitted", "consideration", "considered",
    "adoption", "adopted", "decision", "decisions", "meeting",
    "meetings", "report", "reports", "work", "working", "group",
    "groups", "correspondence", "correspondence", "drafting",
    "information", "member", "members", "government", "governments",
    "state", "states", "organization", "organizations", "delegation",
    "delegations", "admin", "istration", "administrations",
    "outcome", "outcomes", "update", "updates", "review", "reviews",
    "reviewed", "development", "developments", "progress", "status",
    "action", "actions", "request", "requests", "requested",
    "approval", "approved", "agreed", "agreement", "support",
    "supports", "supported", "provide", "provides", "provided",
    "include", "includes", "included", "including", "regard",
    "regarding", "accordance", "purpose", "purposes", "following",
    "follows", "order", "basis", "addition", "additional", "further",
    "furthermore", "recommend", "recommends", "recommended", "noted",
    "noting", "background", "introduction", "conclusion", "summary",
    "reference", "references", "annex", "annexes", "amendments",
    "amendment", "resolution", "resolutions", "circular", "circulars",
    "pursuant", "hereby", "thereby", "herein", "therein", "thereof",
    "hereof", "hereinafter", "aforesaid", "said", "appropriate",
    "relevant", "necessary", "important", "significant", "particular",
    "specific", "general", "various", "certain", "possible", "available",
    "present", "previous", "next", "final", "draft", "interim",
    "provisional", "revised", "original", "total", "number", "years",
    "year", "time", "date", "period", "level", "levels",
    "annex", "annexes", "priority", "priorities", "mandate", "mandates",
    "secretary", "general", "members", "international", "national",
    "regional", "global", "technical", "cooperation", "programme",
    "programmes", "ensure", "ensuring", "accordance", "regulations",
    "convention", "conventions", "accordance", "purpose",
}

# Patterns for extracting technical acronyms
ACRONYM_PATTERN = re.compile(r'\b[A-Z]{2,8}\b')
# Pattern for terms with numbers like "MARPOL Annex VI" or "phase 2"
TECH_PATTERN = re.compile(r'[A-Z][a-z]+ [A-Z0-9][a-zA-Z0-9]*|[A-Z]{2,}[-\s]\d+')


def load_documents(jsonl_path: Path) -> list[dict]:
    """Load parsed documents from JSONL file."""
    docs = []
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    docs.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    logger.info(f"Loaded {len(docs)} documents")
    return docs


def is_valid_term(term: str) -> bool:
    """Check if a term looks like a valid technical term."""
    term = term.strip().lower()
    if len(term) < 2:
        return False
    if len(term) > 80:
        return False
    # Exclude pure numbers/dates
    if re.match(r'^[\d\s\-/,\.:]+$', term):
        return False
    # Exclude generic stopwords
    if term in STOPWORDS:
        return False
    # Exclude single letters
    if len(term) == 1:
        return False
    # Must contain at least one letter
    if not re.search(r'[a-zA-Z]', term):
        return False
    # Exclude document reference numbers (e.g., MSC-MEPC.1/Circ.5/Rev.5, MSC.1/Circ.5)
    if re.search(r'/[a-z]+\.?\d', term, re.IGNORECASE):
        return False
    return True


def is_acronym(term: str) -> bool:
    """Check if term is a technical acronym (2-8 uppercase letters)."""
    return bool(ACRONYM_PATTERN.fullmatch(term.strip()))


def extract_terms_from_doc(doc_text: str, nlp, matcher: Matcher) -> list[str]:
    """
    Extract candidate terms from a single document using spaCy.
    Returns a list of normalized term strings.
    """
    terms = set()
    # Truncate very long documents for performance (first 15K chars capture key terms)
    text = doc_text[:15000]
    try:
        spacy_doc: Doc = nlp(text)
    except Exception:
        return []

    # 1. Named entities (organizations, products, laws, etc.)
    for ent in spacy_doc.ents:
        if ent.label_ in ("ORG", "PRODUCT", "LAW", "GPE", "WORK_OF_ART"):
            term = ent.text.strip()
            if is_valid_term(term):
                terms.add(term.lower())

    # 2. Noun chunks (noun phrases) - primary source for technical compounds
    try:
        for chunk in spacy_doc.noun_chunks:
            term = chunk.text.strip().lower()
            # Remove leading determiners
            term = re.sub(r'^(the|a|an|this|that|these|those|its|their|our|his|her)\s+', '', term)
            if is_valid_term(term) and len(term.split()) >= 1:
                terms.add(term)
    except Exception:
        pass  # noun_chunks can fail on some edge cases

    # 3. Match patterns for specific technical forms
    matches = matcher(spacy_doc)
    for match_id, start, end in matches:
        span = spacy_doc[start:end]
        term = span.text.strip().lower()
        if is_valid_term(term):
            terms.add(term)

    # 4. Extract standalone acronyms from the text
    for match in ACRONYM_PATTERN.finditer(text):
        acronym = match.group()
        if acronym not in STOPWORDS:
            terms.add(acronym.lower())

    return list(terms)


def build_spacy_matcher(nlp) -> Matcher:
    """Build spaCy Matcher with technical term patterns."""
    matcher = Matcher(nlp.vocab)

    # Pattern 1: Adjective + Noun sequence (e.g., "marine environment", "ballast water")
    adj_noun = [
        {"POS": "ADJ", "OP": "?"},
        {"POS": "NOUN"},
        {"POS": "NOUN", "OP": "?"},
    ]
    matcher.add("ADJ_NOUN_NOUN", [adj_noun])

    # Pattern 2: Noun + Noun compounds (e.g., "energy efficiency", "ship design")
    noun_compound = [
        {"POS": "NOUN"},
        {"POS": "NOUN"},
    ]
    matcher.add("NOUN_COMPOUND", [noun_compound])

    # Pattern 3: Proper noun sequences (e.g., "Marine Environment Protection Committee")
    proper_seq = [
        {"POS": "PROPN"},
        {"POS": "PROPN", "OP": "+"},
    ]
    matcher.add("PROPER_SEQ", [proper_seq])

    # Pattern 4: Acronym definition pattern "Full Name (ACRONYM)"
    # e.g., "Energy Efficiency Design Index (EEDI)"
    acronym_def = [
        {"POS": "PROPN", "OP": "+"},
        {"IS_PUNCT": True, "OP": "?"},
        {"TEXT": "("},
        {"TEXT": {"REGEX": "^[A-Z]{2,8}$"}},
        {"TEXT": ")"},
    ]
    matcher.add("ACRONYM_DEF", [acronym_def])

    return matcher


def compute_tfidf_scores(term_stats: dict, total_docs: int) -> dict[str, float]:
    """
    Compute a simplified TF-IDF score for each term.
    Uses log normalization for document frequency.
    """
    import math
    scores = {}
    for term, stats in term_stats.items():
        tf = stats["total_freq"]
        df = stats["doc_count"]
        # Simple TF-IDF: term_freq * log(total_docs / doc_freq)
        idf = math.log((total_docs + 1) / (df + 1)) + 1
        # Boost acronyms slightly (they're usually important domain terms)
        boost = 1.3 if is_acronym(term) else 1.0
        # Boost multi-word terms (more specific)
        word_count = len(term.split())
        if word_count >= 3:
            boost *= 1.2
        scores[term] = tf * idf * boost
    return scores


def main():
    # ── Load spaCy ──
    logger.info("Loading spaCy model en_core_web_sm...")
    nlp = spacy.load("en_core_web_sm", disable=["lemmatizer"])
    # Keep: tok2vec, tagger, parser (needed for noun_chunks), ner
    matcher = build_spacy_matcher(nlp)

    # ── Load documents ──
    docs = load_documents(INPUT_FILE)
    total_docs = len(docs)

    # ── Extract terms ──
    logger.info("Extracting terms from documents...")
    term_doc_count = Counter()      # term -> number of docs containing it
    term_total_freq = Counter()     # term -> total occurrence count
    term_contexts = defaultdict(list)  # term -> [up to 3 sample sentences]

    for i, doc in enumerate(docs):
        text = doc.get("text", "")
        if not text or len(text) < 100:
            continue

        text_lower = text.lower()
        candidate_terms = extract_terms_from_doc(text, nlp, matcher)
        unique_terms = set(candidate_terms)

        for term in unique_terms:
            # Filter by word count early
            if len(term.split()) > MAX_WORDS:
                continue
            # Count actual occurrences in the document
            actual_count = text_lower.count(term)
            if actual_count > 0:
                term_total_freq[term] += actual_count
                term_doc_count[term] += 1
                # Store sample context
                if len(term_contexts[term]) < 3:
                    idx = text_lower.find(term)
                    if idx >= 0:
                        start = max(0, idx - 60)
                        end = min(len(text), idx + len(term) + 60)
                        ctx = text[start:end].replace("\n", " ").strip()
                        term_contexts[term].append(f"...{ctx}...")

        if (i + 1) % BATCH_SIZE == 0:
            logger.info(f"  Processed {i + 1}/{total_docs} docs, {len(term_doc_count)} unique terms so far")

    logger.info(f"Extraction complete. {len(term_doc_count)} unique candidate terms found.")

    # ── Filter by thresholds ──
    logger.info("Filtering by frequency thresholds...")
    filtered_terms = {}
    for term in term_doc_count:
        doc_freq = term_doc_count[term]
        global_freq = term_total_freq[term]
        if doc_freq >= MIN_DOC_FREQ and global_freq >= MIN_GLOBAL_FREQ:
            filtered_terms[term] = {
                "total_freq": global_freq,
                "doc_count": doc_freq,
                "is_acronym": is_acronym(term),
                "word_count": len(term.split()),
                "samples": term_contexts.get(term, []),
            }

    logger.info(f"After filtering: {len(filtered_terms)} terms (≥{MIN_DOC_FREQ} docs, ≥{MIN_GLOBAL_FREQ} freq)")

    # ── Score and rank ──
    logger.info("Computing relevance scores...")
    scores = compute_tfidf_scores(filtered_terms, total_docs)
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)

    # ── Write output ──
    output_count = len(ranked) if MAX_TERMS == 0 else min(MAX_TERMS, len(ranked))
    logger.info(f"Writing {output_count} terms to {OUTPUT_FILE}")
    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["rank", "term", "total_freq", "doc_count", "score",
                          "is_acronym", "word_count", "sample_contexts"])
        for rank, (term, score) in enumerate(ranked[:output_count], 1):
            stats = filtered_terms[term]
            contexts = " | ".join(stats["samples"][:2])
            writer.writerow([
                rank, term, stats["total_freq"], stats["doc_count"],
                f"{score:.2f}", stats["is_acronym"], stats["word_count"], contexts
            ])

    # ── Summary ──
    logger.info(f"Done! Output: {OUTPUT_FILE}")
    acro_count = sum(1 for t, _ in ranked[:output_count] if filtered_terms[t]["is_acronym"])
    multi_count = sum(1 for t, _ in ranked[:output_count] if filtered_terms[t]["word_count"] >= 2)
    logger.info(f"Output {output_count} terms: {acro_count} acronyms, {multi_count} multi-word terms")
    logger.info(f"Top 30 terms:")
    for rank, (term, score) in enumerate(ranked[:30], 1):
        logger.info(f"  {rank:>3}. {term:<40} score={score:.1f} freq={filtered_terms[term]['total_freq']}")


if __name__ == "__main__":
    main()
