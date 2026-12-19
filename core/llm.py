"""LLM factories: the local Ollama model and Gemini, each call logged to api_calls
(core/api_log.py) under the `component` that made it.

Local: every local call uses the same model.

The Ollama box has an 8 GB GTX 1070, which holds one 8B model at a time - mixing
models would reload VRAM on every switch, so everything local shares one model.
qwen3:8b beat llama3.1 on narration quality at the same speed (2026-10-04
comparison); its "thinking" mode is turned off because it multiplies latency
without helping short routing/narration jobs. Override with OLLAMA_MODEL in .env.
"""
import json
import logging
import os
import re
import time

from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_ollama import ChatOllama

from core.api_log import UsageCallback

from core.db import load_env

env = load_env()

LOCAL_MODEL = env.get("OLLAMA_MODEL", "qwen3:8b")
# Keep the model in VRAM between chats instead of Ollama's default 5 minutes.
KEEP_ALIVE = "30m"
# One context size for every call: Ollama reloads the model whenever num_ctx changes.
# 8k fits local-only prompts (metrics + plan + reports, ~3-4k tokens) and, with the
# 8B weights, still fits the 8 GB card (~6.6 GB).
NUM_CTX = 8192


logger = logging.getLogger("AI_COACH_V1.llm")
GEMINI_MODEL = "gemini-pro-latest"
GEMINI_TIMEOUT_SEC = 180


def local_llm(component: str, **kwargs) -> ChatOllama:
    reasoning = {"reasoning": False} if LOCAL_MODEL.startswith("qwen3") else {}
    return ChatOllama(
        callbacks=[UsageCallback("ollama", component)],
        base_url=env.get("OLLAMA_BASE_URL", "http://localhost:11434"),
        model=LOCAL_MODEL,
        keep_alive=KEEP_ALIVE,
        num_ctx=NUM_CTX,
        **reasoning,
        **kwargs,
    )


def gemini_llm(component: str, temperature: float) -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(
        model=GEMINI_MODEL,
        google_api_key=env.get("GEMINI_API_KEY"),
        temperature=temperature,
        # A request that never returns (seen 2026-11-22) would otherwise block a timer or a chat forever.
        timeout=GEMINI_TIMEOUT_SEC,
        callbacks=[UsageCallback("gemini", component)],
    )


def _text(content) -> str:
    if isinstance(content, list):
        content = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content or "")


GEMINI_DOWN_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "gemini_down.json")
GEMINI_DOWN_MIN = 60   # after a credits/quota error, Claude answers directly for this long, then Gemini is tried again
QUOTA = re.compile(r"\b(402|429)\b|RESOURCE_EXHAUSTED|credits? (are )?(depleted|exhausted)|quota", re.IGNORECASE)


def gemini_down(now: float | None = None) -> bool:
    try:
        with open(GEMINI_DOWN_PATH) as f:
            return (now or time.time()) < json.load(f)["until"]
    except (OSError, ValueError, KeyError):
        return False


def _mark_gemini_down(error: str):
    try:
        os.makedirs(os.path.dirname(GEMINI_DOWN_PATH), exist_ok=True)
        tmp = f"{GEMINI_DOWN_PATH}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({"until": time.time() + GEMINI_DOWN_MIN * 60, "error": error[:200]}, f)
        os.replace(tmp, GEMINI_DOWN_PATH)
    except OSError as e:
        logger.warning(f"Couldn't mark Gemini down: {e}")


def write_text(component: str, prompt: str, temperature: float,
               system: str = "Answer with the requested text only.") -> str:
    """One-shot text from Gemini; when Gemini fails (credits or quota run out, an outage) the same prompt
    goes to Claude (flat-rate subscription, no tools). A credits/quota error switches every process to
    Claude for GEMINI_DOWN_MIN (state/gemini_down.json), so they don't each hit Gemini first.
    Raises only when both fail."""
    from core.claude_agent import ask_claude
    if not gemini_down():
        try:
            return _text(gemini_llm(component, temperature).invoke(prompt).content)
        except Exception as e:
            if QUOTA.search(str(e)):
                _mark_gemini_down(str(e))
            logger.warning(f"{component}: Gemini failed ({str(e)[:120]}) - trying Claude")
    return _text(ask_claude(component, system, [], [], prompt))
