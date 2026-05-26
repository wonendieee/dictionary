import os
from fastapi import APIRouter, HTTPException
from app.models.translation import LLMConfigModel

router = APIRouter(prefix="/llm", tags=["llm"])


@router.get("/config")
async def get_config():
    """Return current LLM config without secrets."""
    provider = os.getenv("LLM_PROVIDER", "deepseek")
    env_map = {
        "openai": "OPENAI_MODEL",
        "anthropic": "ANTHROPIC_MODEL",
        "deepseek": "DEEPSEEK_MODEL",
        "ollama": "OLLAMA_MODEL",
    }
    url_map = {
        "openai": "OPENAI_BASE_URL",
        "anthropic": "ANTHROPIC_BASE_URL",
        "deepseek": "DEEPSEEK_BASE_URL",
        "ollama": "OLLAMA_BASE_URL",
    }
    key_env = f"{provider.upper()}_API_KEY"
    return {
        "provider": provider,
        "model": os.getenv(env_map.get(provider, ""), ""),
        "base_url": os.getenv(url_map.get(provider, ""), ""),
        "api_key_set": bool(os.getenv(key_env)),
    }


@router.put("/config")
async def update_config(config: LLMConfigModel):
    """Update LLM config in .env file (does NOT overwrite API key)."""
    env_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", ".env")
    env_path = os.path.abspath(env_path)

    with open(env_path, "r") as f:
        lines = f.readlines()

    updates = {
        "LLM_PROVIDER": config.provider,
        f"{config.provider.upper()}_BASE_URL": config.base_url,
        f"{config.provider.upper()}_MODEL": config.model,
    }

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

    with open(env_path, "w") as f:
        f.writelines(new_lines)

    from dotenv import load_dotenv
    load_dotenv(override=True)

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
