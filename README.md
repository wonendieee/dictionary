# Dictionary — Maritime Terminology Management & Document Translation

A self-hosted maritime terminology dictionary system with LLM-powered document translation, professional term extraction, and human-in-the-loop review workflow.

---

## 中文说明

一个自托管的航海专业词典系统，支持基于大语言模型的文档翻译、专业术语提取，以及人工审核工作流。

### 功能特性

**词典管理**
- 词条浏览、搜索（FTS5 全文检索）、按字母/来源/状态筛选
- 人工审核队列：审核、修改、批准或拒绝 LLM 生成的翻译
- 导出 CSV（支持多种格式）、导入合并外部词典（CSV/SQLite）
- 多术语来源管理（航海专业词汇、IMO 公约术语、MSC 子分类）

**文档翻译**
- 上传 PDF/DOCX → 解析 → 术语表匹配 → LLM 翻译 → 输出
- 支持原版布局翻译 + 双语对照两种输出格式
- 可选用词表来源控制翻译风格
- 翻译字体选择（思源黑体/宋体/微软雅黑/楷体等）
- 实时 SSE 进度推送 + 步骤日志

**专业术语提取**
- 批量上传文件 → LLM 智能提取专业术语
- 自动过滤：人名、拼音、日期、地名、日常用语、官僚套话
- 批次内词频统计 + 文档分布
- 导出 CSV + 一键导入到词典 (Dashboard)

**LLM 支持**
- OpenAI / Anthropic (Claude) / DeepSeek / GLM / Ollama 本地模型
- 通过 Settings 页面配置 provider、model、API key
- 支持 temperature、max_tokens 调参

### 快速启动

```bash
# 1. 安装依赖
pip install -r requirements.txt
python -m spacy download en_core_web_sm

# 2. 配置 LLM
cp .env.example .env
# 编辑 .env 填入任意一个 provider 的 API key

# 3. 启动
python launcher.py
# 浏览器自动打开 http://127.0.0.1:8765
```

### 项目结构

```
Dictionary/
├── launcher.py              # 桌面启动器
├── backend/
│   ├── app/
│   │   ├── main.py          # FastAPI 主页 + 所有页面路由
│   │   ├── database.py      # SQLite 数据层 (CRUD, migrations)
│   │   ├── api/
│   │   │   ├── translate.py # 翻译 API
│   │   │   ├── extract.py   # 术语提取 API
│   │   │   ├── llm.py       # LLM 配置 API
│   │   │   └── sources.py   # 术语来源 API
│   │   ├── services/
│   │   │   ├── llm_client.py       # LLM 调用 (OpenAI/Anthropic/DeepSeek/GLM/Ollama)
│   │   │   ├── term_extractor.py   # LLM 术语提取
│   │   │   ├── term_matcher.py     # 术语表匹配
│   │   │   ├── job_manager.py      # 翻译流水线
│   │   │   ├── chunker.py          # 文本分块
│   │   │   ├── pdf_parser.py       # PDF 解析
│   │   │   ├── pdf_rebuilder.py    # PDF 输出
│   │   │   ├── docx_parser.py      # DOCX 解析
│   │   │   └── docx_rebuilder.py   # DOCX 输出
│   │   ├── templates/       # Jinja2 HTML 模板 (14 pages)
│   │   └── static/          # CSS + JS
│   └── data/                # 运行时数据目录（不上传 git）
└── scripts/
    ├── extract_terms.py     # spaCy + TF-IDF 术语提取（独立脚本）
    ├── llm_translate.py     # LLM 批量翻译脚本
    ├── merge_dictionaries.py # 词典合并
    └── parse_documents.py   # 文档解析脚本
```

### 技术栈

- **Backend**: FastAPI + Jinja2 + SQLite (FTS5)
- **Frontend**: Server-rendered HTML + vanilla JS + CSS
- **LLM**: OpenAI-compatible API / Anthropic API
- **NLP**: spaCy (en_core_web_sm)
- **Documents**: PyMuPDF (PDF) + python-docx (DOCX)

---

## English

A self-hosted maritime terminology dictionary system with LLM-powered document translation, professional term extraction, and human-in-the-loop review workflow.

### Features

**Dictionary Management**
- Browse, search (FTS5 full-text), filter by letter/source/status
- Review queue: approve, edit, or reject LLM-generated translations
- Export CSV (human-readable & sync formats), import/merge external dictionaries
- Multi-source glossary management (maritime, IMO, MSC subcategories)

**Document Translation**
- Upload PDF/DOCX → parse → glossary matching → LLM translation → rebuild
- Original layout translation + bilingual side-by-side output
- Glossary source selection for domain-specific terminology
- Font selection for CJK output (Source Han Sans/Serif, Microsoft YaHei, etc.)
- Real-time SSE progress stream with step-by-step logs

**Professional Term Extraction**
- Batch upload files → LLM extracts professional domain terms
- Filters out: person names, pinyin, dates, places, everyday words, bureaucratic filler
- Batch-scoped frequency & document distribution statistics
- Export CSV + one-click import to Dashboard

**LLM Support**
- OpenAI / Anthropic (Claude) / DeepSeek / GLM / Ollama local models
- Configure via Settings page (provider, model, API key, temperature, max_tokens)

### Quick Start

```bash
# 1. Install
pip install -r requirements.txt
python -m spacy download en_core_web_sm

# 2. Configure LLM
cp .env.example .env
# Edit .env to set API key for one provider

# 3. Launch
python launcher.py
# Browser opens at http://127.0.0.1:8765
```

### Project Structure & Tech Stack

See Chinese section above for directory layout.

- **Backend**: FastAPI + Jinja2 + SQLite (FTS5)
- **Frontend**: Server-rendered HTML + vanilla JS + CSS
- **LLM**: OpenAI-compatible API / Anthropic API
- **NLP**: spaCy (en_core_web_sm)
- **Documents**: PyMuPDF (PDF) + python-docx (DOCX)

### Notes

- The dictionary database (`data/merged_dictionary.db`) is not included. Run the import pipeline to build your own from maritime/IMO source materials.
- No API keys are included. Set `LLM_PROVIDER` and corresponding key/env vars in `.env`.
- The IMO proposal documents and the bundled dictionary file are excluded from this repo (see `.gitignore`).
