# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Dictionary — maritime terminology management system."""

import sys
from pathlib import Path

PROJECT_ROOT = Path(SPECPATH)

a = Analysis(
    [str(PROJECT_ROOT / 'launcher.py')],
    pathex=[str(PROJECT_ROOT), str(PROJECT_ROOT / 'backend')],
    binaries=[],
    datas=[
        # Templates
        (str(PROJECT_ROOT / 'backend' / 'templates'), 'backend/templates'),
        # Static files (CSS, JS)
        (str(PROJECT_ROOT / 'backend' / 'static'), 'backend/static'),
        # Database (read-only copy; writable copy handled at runtime)
        (str(PROJECT_ROOT / 'data' / 'merged_dictionary.db'), 'data'),
        # .env.example for reference
        (str(PROJECT_ROOT / '.env.example'), '.'),
    ],
    hiddenimports=[
        # uvicorn workers / loops
        'uvicorn.loops.auto',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.protocols.http.httptools_impl',
        'uvicorn.protocols.websockets.wsproto_impl',
        'uvicorn.lifespan.on',
        # FastAPI / Starlette
        'starlette',
        # Jinja2
        'jinja2.ext',
        # spaCy
        'spacy',
        'spacy.lang.en',
        'en_core_web_sm',
        # PDF / DOCX
        'fitz',
        'docx',
        # Other
        'httpx',
        'multipart',
        'dotenv',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Dictionary',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='Dictionary',
)
