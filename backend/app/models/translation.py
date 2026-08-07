from __future__ import annotations
from pydantic import BaseModel, Field
from typing import Optional
from enum import Enum


class JobStatus(str, Enum):
    PENDING = "pending"
    PARSING = "parsing"
    TRANSLATING = "translating"
    ASSEMBLING = "assembling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TranslationJobCreate(BaseModel):
    source_lang: str = "en"
    target_lang: str = "zh"
    glossary_sources: list[str] = Field(default_factory=list)
    output_formats: list[str] = Field(default_factory=lambda: ["original", "bilingual"])


class TranslationJobResponse(BaseModel):
    id: int
    filename: str
    file_type: str
    file_size_bytes: Optional[int] = None
    source_lang: str
    target_lang: str
    status: JobStatus
    progress: float = 0.0
    error_message: Optional[str] = None
    total_terms_matched: int = 0
    llm_tokens_used: int = 0
    created_at: str
    completed_at: Optional[str] = None
    downloads: dict[str, str] = Field(default_factory=dict)


class SourceCreate(BaseModel):
    name: str
    display_name: Optional[str] = None
    parent_id: Optional[int] = None


class SourceInfo(BaseModel):
    id: int
    name: str
    display_name: Optional[str] = None
    parent_id: Optional[int] = None
    term_count: int = 0
    children: list[SourceInfo] = Field(default_factory=list)


class TermEntry(BaseModel):
    id: int
    english_term: str
    chinese_translations: str
    review_status: str
    source: str


class LLMConfigModel(BaseModel):
    provider: str
    model: str
    base_url: str
    api_key: Optional[str] = None
    temperature: float = 0.3
    max_tokens: int = 4096
