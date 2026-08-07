import os
from fastapi import APIRouter, HTTPException
from app.models.translation import LLMConfigModel
from app.services.llm_client import (
    LLM_PROVIDER_SETTINGS,
    normalize_base_url,
    normalize_model,
    normalize_provider,
)

router = APIRouter(prefix="/llm", tags=["llm"])


@router.get("/config")
async def get_config():
    """Return current LLM config without secrets."""
    provider = normalize_provider(os.getenv("LLM_PROVIDER", "deepseek"))
    if provider not in LLM_PROVIDER_SETTINGS:
        provider = "deepseek"
    key_env, url_env, model_env, default_url, default_model = LLM_PROVIDER_SETTINGS[provider]
    return {
        "provider": provider,
        "model": normalize_model(provider, os.getenv(model_env) or default_model) or default_model,
        "base_url": normalize_base_url(provider, os.getenv(url_env) or default_url) or default_url,
        "api_key_set": bool(key_env and os.getenv(key_env)),
    }


@router.put("/config")
async def update_config(config: LLMConfigModel):
    """Update LLM config in .env file (does NOT overwrite API key)."""
    from app.paths import get_project_root
    env_path = str(get_project_root() / ".env")

    provider = normalize_provider(config.provider)
    if provider not in LLM_PROVIDER_SETTINGS:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {config.provider}")

    with open(env_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    updates = {
        "LLM_PROVIDER": provider,
        f"{provider.upper()}_BASE_URL": normalize_base_url(provider, config.base_url) or config.base_url,
        f"{provider.upper()}_MODEL": normalize_model(provider, config.model) or config.model,
    }
    api_key = (config.api_key or "").strip()
    if api_key:
        updates[f"{provider.upper()}_API_KEY"] = api_key

    new_lines = []
    updated = set()
    for line in lines:
        stripped = line.strip()
        matched = False
        for key, val in updates.items():
            if stripped.startswith(f"{key}="):
                new_lines.append(f"{key}={val}\n")
                updated.add(key)
                matched = True
                break
        if not matched:
            new_lines.append(line)

    missing = [key for key in updates if key not in updated]
    if missing:
        if new_lines and new_lines[-1].strip():
            new_lines.append("\n")
        for key in missing:
            new_lines.append(f"{key}={updates[key]}\n")

    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)

    from dotenv import load_dotenv
    load_dotenv(env_path, override=True)

    return {"status": "ok"}


@router.post("/test")
async def test_connection():
    """Send a minimal API call to verify LLM config works."""
    import httpx
    from app.services.llm_client import LLMConfig, test_llm_connection

    config = LLMConfig.from_env()
    async with httpx.AsyncClient() as client:
        ok, msg = await test_llm_connection(client, config)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}
