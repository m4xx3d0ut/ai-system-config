import os, httpx, asyncio
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Body
from pydantic import BaseModel

# Optional external providers (disabled when no keys)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

# vLLM base URLs (in-cluster service)
VLLM_BASE = os.getenv("VLLM_BASE_URL", "http://vllm.ai.svc.cluster.local:8000").rstrip("/")
CACHECTL = os.getenv("CACHECTL_URL", "http://vllm.ai.svc.cluster.local:8081").rstrip("/")

# Allowlist of repo_ids we’re OK to load (simple guard)
ALLOW_MODELS = [
    "zai-org/GLM-4.5-Air",
    "zai-org/glm-edge-1.5b-chat",
    "zai-org/glm-edge-4b-chat",
]

# ----- SDKs: only configure when keys are present
use_openai = False
use_gemini = False
if OPENAI_API_KEY:
    try:
        from openai import OpenAI
        openai_client = OpenAI(api_key=OPENAI_API_KEY)
        use_openai = True
    except Exception:
        pass

if GEMINI_API_KEY:
    try:
        import google.generativeai as genai
        genai.configure(api_key=GEMINI_API_KEY)
        use_gemini = True
    except Exception:
        pass

app = FastAPI(title="AI Gateway", version="0.2.0")

class ChatMessage(BaseModel):
    role: str
    content: str

class ChatRequest(BaseModel):
    model: Optional[str] = None   # "local:<repo_id>" | "openai:<model>" | "gemini:<model>"
    messages: List[ChatMessage]
    temperature: Optional[float] = 0.7
    max_tokens: Optional[int] = 512
    stream: Optional[bool] = False

# ---- Helpers for vLLM MMS management
async def vllm_list_models():
    async with httpx.AsyncClient(timeout=30) as cx:
        r = await cx.get(f"{VLLM_BASE}/v1/models")
        r.raise_for_status()
        return r.json()

async def vllm_load_model(repo_id: str):
    if repo_id not in ALLOW_MODELS:
        raise HTTPException(400, f"model not allowed: {repo_id}")
    payload = {"model": repo_id}
    async with httpx.AsyncClient(timeout=600) as cx:
        r = await cx.post(f"{VLLM_BASE}/v1/models", json=payload)
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return r.json()

async def vllm_unload_model(repo_id: str):
    async with httpx.AsyncClient(timeout=120) as cx:
        r = await cx.delete(f"{VLLM_BASE}/v1/models/{repo_id}")
        # Some vLLM builds expect the served-name; try raw repo_id first
        if r.status_code == 404:
            raise HTTPException(404, f"model not loaded: {repo_id}")
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return {"ok": True}

async def vllm_chat_openai_compat(req: ChatRequest, served_name: str):
    # forward to vLLM OpenAI-compatible endpoint
    payload = req.model_dump()
    payload["model"] = served_name
    async with httpx.AsyncClient(timeout=600) as cx:
        r = await cx.post(f"{VLLM_BASE}/v1/chat/completions", json=payload)
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return r.json()

@app.get("/healthz")
async def healthz():
    return {"ok": True}

@app.get("/v1/models")
async def list_models():
    # try vLLM but don't fail health if it's not ready
    models = {"data": []}
    try:
        models = await vllm_list_models()
    except Exception:
        models = {"data": []}

    data = []
    loaded_set = {m.get("id") for m in models.get("data", [])}
    for m in models.get("data", []):
        data.append({"id": f"local:{m.get('id')}", "provider": "local", "ready": True})
    for repo in ALLOW_MODELS:
        if repo not in loaded_set:
            data.append({"id": f"local:{repo}", "provider": "local", "ready": False})
    if use_openai:
        data.append({"id": "openai:gpt-4o-mini", "provider": "openai", "ready": True})
    if use_gemini:
        data.append({"id": "gemini:gemini-1.5-pro", "provider": "gemini", "ready": True})
    return {"data": data}

class HotloadReq(BaseModel):
    model: str  # e.g. "local:zai-org/glm-edge-4b-chat"

@app.post("/admin/hotload")
async def hotload(req: HotloadReq):
    if not req.model.startswith("local:"):
        raise HTTPException(400, "hotload supports only local models")
    repo = req.model.split("local:", 1)[1]
    return await vllm_load_model(repo)

@app.post("/admin/unload")
async def unload(req: HotloadReq):
    if not req.model.startswith("local:"):
        raise HTTPException(400, "unload supports only local models")
    repo = req.model.split("local:", 1)[1]
    return await vllm_unload_model(repo)

@app.post("/admin/purge-cache")
async def purge_cache(req: HotloadReq):
    if not req.model.startswith("local:"):
        raise HTTPException(400, "purge-cache supports only local models")
    repo = req.model.split("local:", 1)[1]
    # Require the model to be unloaded before purging (safer)
    try:
        await vllm_unload_model(repo)
    except HTTPException as e:
        if e.status_code != 404:
            raise
    async with httpx.AsyncClient(timeout=120) as cx:
        r = await cx.get(f"{CACHECTL}/purge", params={"repo_id": repo})
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return r.json()

@app.post("/v1/chat/completions")
async def chat(req: ChatRequest = Body(...)):
    # Routed (default): require an explicit local model; we avoid guessing in PoC
    if not req.model:
        raise HTTPException(400, "please specify model, e.g. local:zai-org/GLM-4.5-Air")

    provider, name = req.model.split(":", 1) if ":" in req.model else ("local", req.model)

    if provider == "local":
        # name can be repo_id or served-name; vLLM accepts repo_id once loaded
        # Ensure it's loaded (fast-path if already loaded)
        try:
            await vllm_load_model(name)
        except HTTPException as e:
            if e.status_code not in (409, 422):  # already loaded-ish
                raise
        return await vllm_chat_openai_compat(req, name)

    elif provider == "openai":
        if not use_openai:
            raise HTTPException(501, "OpenAI disabled (no API key configured)")
        # SDK: OpenAI
        resp = openai_client.chat.completions.create(
            model=name,
            messages=[m.model_dump() for m in req.messages],
            temperature=req.temperature, max_tokens=req.max_tokens, stream=req.stream
        )
        return resp.model_dump()

    elif provider == "gemini":
        if not use_gemini:
            raise HTTPException(501, "Gemini disabled (no API key configured)")
        import google.generativeai as genai
        model = genai.GenerativeModel(name)
        prompt = "\n".join([f"{m.role}: {m.content}" for m in req.messages])
        out = model.generate_content(prompt, generation_config={"temperature": req.temperature, "max_output_tokens": req.max_tokens})
        text = out.text or ""
        # Adapt to OpenAI-like shape
        return {
            "id":"chatcmpl_gemini","object":"chat.completion","model":req.model,
            "choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":"stop"}],
        }
    else:
        raise HTTPException(400, f"unknown provider {provider}")

