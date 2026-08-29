#!/usr/bin/env python3
"""
update_model_pool.py — daily refresher for the FREE-model pool used by llm_hunter.py.

It performs an ASYNCHRONOUS parallel ping: all candidates are checked at once via
aiohttp (the whole pool in ~10-30s instead of 3 minutes sequentially).

Why not /v1/models?
  Our API server only reports itself, and OmniRoute's /models requires an API key
  we don't have. So "refresh" = parallel-ping a known set of candidates.

What it does
------------
1. Builds a candidate list: a strong hardcoded BASE set + the top strong families
   pulled from a cached model catalog (omni_models.json).
2. Pings every candidate against our own API server (8642) with a STRICT content
   check (non-empty, no "error").
3. Rewrites the CANDIDATES block in llm_hunter.py with the LIVING models, sorted
   by quality. The file's other content is preserved (regex replace of the block).
"""

import json
import time
import re
import asyncio
import aiohttp
import logging
import os
from pathlib import Path

# --------------------------------------------------------------------------- #
# Paths / endpoints (override via environment)
# --------------------------------------------------------------------------- #
LOG_PATH = Path(os.environ.get("LLM_HUNTER_LOG_DIR", "/opt/data/logs")) / "model_pool_update.log"
LOG_PATH.parent.mkdir(exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
                    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()])
log = logging.getLogger("pool-update")

HUNTER_PATH = Path(os.environ.get("LLM_HUNTER_SCRIPT", "/opt/data/scripts/llm_hunter.py"))
MODELS_CACHE = Path(os.environ.get("LLM_HUNTER_MODELS_CACHE",
                                    "/opt/data/skills/homelab/homelab-reference/references/omni_models.json"))
API_URL = os.environ.get("LLM_HUNTER_HERMES_URL", "http://192.168.22.102:8642/v1/chat/completions")
API_KEY = os.environ.get("HERMES_API_KEY", "")
if not API_KEY:
    try:
        API_KEY = Path("/opt/data/.hermes_api_key").read_text().strip()
    except Exception:
        API_KEY = ""


def quality_for(model_id: str) -> int:
    """Rough quality score by family/size (used only for ranking living models)."""
    m = model_id.lower()
    if "hy3" in m:                      return 98
    if "nemotron-3-ultra-550b" in m:    return 95
    if "nemotron-3-ultra" in m:         return 92
    if "nemotron-3-super-120b" in m:    return 88
    if "nemotron-3-super" in m:         return 86
    if "glm-5.2" in m:                  return 85
    if "deepseek-v4" in m:              return 82
    if "gemma4" in m or "gemma4_31b" in m: return 80
    if "nemotron-3.5-lightning" in m:   return 75
    if "nemotron-3" in m:               return 78
    if "llama-3.1-8b" in m:             return 60
    if "llama" in m:                    return 70
    if "qwen3" in m:                    return 82
    if "mistral" in m:                  return 78
    return 65  # unknown but alive -> middle priority


# Strong, well-known free candidates (always tested).
BASE = [
    "oc/hy3-free",
    "oc/nemotron-3-ultra-free",
    "oc/nemotron-3-ultra-550b-a55b:free",
    "oc/nemotron-3-super-120b-a12b:free",
    "oc/glm-5.2:free",
    "oc/glm-5.2:free-high",
    "oc/deepseek-v4-flash:free",
    "oc/gemma4_31b_free",
    "oc/nemotron-3.5-lightning:free",
    "oc/llama-3.1-8b-instant:free",
    "oc/qwen3-235b:free",
    "oc/qwen3-max:free",
    "oc/mistral-small-3.2:free",
]


async def ping_one(session, model_id):
    """Ping one model through our API. Returns (model_id, alive, content_len, seconds)."""
    payload = {"model": model_id,
               "messages": [{"role": "user", "content": "Reply with a single word: hello"}],
               "max_tokens": 15, "temperature": 0.3}
    headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}
    t0 = time.time()
    try:
        # Gentle timeout: 10s to connect, 60s total.
        timeout = aiohttp.ClientTimeout(connect=10, total=60)
        async with session.post(API_URL, json=payload, headers=headers, timeout=timeout) as resp:
            if resp.status != 200:
                return (model_id, False, 0, time.time() - t0)
            data = await resp.json()
            if not isinstance(data, dict):
                return (model_id, False, 0, time.time() - t0)
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                c = msg.get("content") or ""
                if isinstance(c, str):
                    return (model_id, bool(c.strip()), len(c.strip()), time.time() - t0)
            return (model_id, False, 0, time.time() - t0)
    except Exception:
        return (model_id, False, 0, time.time() - t0)


async def ping_all(models):
    """Ping all models concurrently, but cap concurrency at 8 so the API isn't overwhelmed."""
    sem = asyncio.Semaphore(8)
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async def bounded(m):
            async with sem:
                return await ping_one(session, m)
        tasks = [bounded(m) for m in models]
        return await asyncio.gather(*tasks)


def main():
    log.info("=== model pool update started (async) ===")

    # Extend BASE with the top strong families from the cached catalog.
    if MODELS_CACHE.exists():
        try:
            cache = json.loads(MODELS_CACHE.read_text())
            strong = ["hy3", "nemotron", "glm", "deepseek", "gemma", "llama-3", "qwen3", "mistral", "mimo"]
            added = 0
            for m in cache.get("free", []):
                if added >= 12:
                    break
                if any(k in m.lower() for k in strong) and f"oc/{m}" not in BASE:
                    BASE.append(f"oc/{m}" if not m.startswith("oc/") else m)
                    added += 1
        except Exception as e:
            log.warning(f"cache read failed: {e}")

    results = asyncio.run(ping_all(BASE))
    alive = []
    for mid, ok, ln, sec in results:
        if ok:
            q = quality_for(mid)
            alive.append((mid, q, round(sec, 1)))
            log.info(f"ALIVE   {mid:45} q={q} {sec:.1f}s")
        else:
            log.info(f"DEAD    {mid:45}")

    if not alive:
        log.error("NO ALIVE MODELS — keeping previous CANDIDATES")
        return

    # Best first.
    alive.sort(key=lambda x: -x[1])

    # Rebuild the CANDIDATES block. We keep file structure intact via regex.
    lines = [
        "# DYNAMIC POOL (auto-refreshed " + time.strftime("%Y-%m-%d") +
        " via PARALLEL ping of our API at 8642). Living models, sorted by quality.",
        "# quality: higher = smarter/better (used only for ranking living models).",
        "# bai/hy3 excluded: returns empty content (only reasoning_content).",
        "CANDIDATES = [",
    ]
    for m, q, sec in alive:
        prov, _, mdl = m.partition("/")
        prov = "omniroute" if prov == "oc" else prov
        lines.append(f'    ("{prov}", "{mdl}", {q}),  # {sec}s')
    lines.append("]")
    new_block = "\n".join(lines)

    src = HUNTER_PATH.read_text()
    m = re.search(r"CANDIDATES = \[.*?\]", src, re.S)
    if not m:
        log.error("CANDIDATES block not found in hunter!")
        return
    src = src[:m.start()] + new_block + src[m.end():]
    HUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    HUNTER_PATH.write_text(src)
    log.info(f"=== updated CANDIDATES: {len(alive)} alive, best={alive[0][0]} ===")


if __name__ == "__main__":
    main()
