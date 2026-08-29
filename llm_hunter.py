#!/usr/bin/env python3
"""
llm_hunter.py — watchdog for FREE LLM models, designed for the Hermes agent.

What it does
------------
1. Pings a prioritized pool of *free* models (OmniRoute / B.ai / Gemini / opencode-free).
2. If `model.default` in config.yaml is DEAD, it switches to the best living model
   from the pool and sends a Telegram alert.
3. If a *better* model comes back to life, it automatically returns to it
   (auto-upgrade), but only when no active request is in flight (see guard below).
4. Only free models are used. Paid providers are intentionally excluded.

CONFIG SAFETY
-------------
- Reading/writing config.yaml goes through `ruamel.yaml`, which preserves comments,
  indentation, quotes and key order. We only ever change `model.default`.
- We never do a full-file `yaml.safe_dump` (that used to wreck the formatting).

SAFETY GUARD AGAINST SWITCHING ONTO A MODEL THAT IS NOT 120% ALIVE
-----------------------------------------------------------------
- A model is considered ALIVE only if it returns a NON-EMPTY content body and the
  body does NOT contain the word "error". An empty 200 response (e.g. B.ai) is DEAD.
- We NEVER switch onto a model unless it has been explicitly confirmed alive in the
  same run. The "best available" candidate is always taken from the set of models
  that just passed the live ping. So the target of any switch/upgrade is, by
  construction, a model we have just verified works.
- If the current default is alive AND a better model is available, we first check
  `active_task_running()`. If a request is currently in flight we DEFER the upgrade
  (don't interrupt a live conversation) — and we re-verify on the next tick.
"""

import json
import re
import sqlite3
import urllib.request
import urllib.error
import os
from pathlib import Path

# --------------------------------------------------------------------------- #
# Configuration (overridable via environment variables)
# --------------------------------------------------------------------------- #
CONFIG_PATH = Path(os.environ.get("LLM_HUNTER_CONFIG", "/opt/data/config.yaml"))
STATE_DB = Path(os.environ.get("LLM_HUNTER_STATE_DB", "/opt/data/state.db"))

# Your own OpenAI-compatible API server (the gateway sees this endpoint).
# We ping THIS, not the upstream provider directly, so we observe the exact
# path the gateway uses.
HERMES_API_URL = os.environ.get(
    "LLM_HUNTER_HERMES_URL", "http://192.168.22.102:8642/v1/chat/completions"
)
# API key for the above (read from a file by default; override via env).
HERMES_API_KEY = os.environ.get("HERMES_API_KEY", "")
if not HERMES_API_KEY:
    try:
        HERMES_API_KEY = Path("/opt/data/.hermes_api_key").read_text().strip()
    except Exception:
        HERMES_API_KEY = ""

# Direct upstream endpoints (used only if you configure those providers).
OMNIROUTE_DIRECT_URL = "http://192.168.22.101:20128/v1/chat/completions"
OPENCODE_FREE_URL = "https://opencode.ai/zen/v1/chat/completions"

# Provider keys (all optional; leave empty to skip that provider).
KEY_OMNI = os.environ.get("LLM_HUNTER_OMNI_KEY", "")
KEY_GEMINI = os.environ.get("LLM_HUNTER_GEMINI_KEY", "")
KEY_BAI = os.environ.get("LLM_HUNTER_BAI_KEY", "")

# --------------------------------------------------------------------------- #
# CANDIDATES — dynamic pool of FREE models, sorted by QUALITY (descending).
#
# The hunter pings ALL of them, builds the list of LIVING models, and always
# targets the BEST living one. If the best "revives", it auto-returns to it.
#
# Tuple format: (provider, model_id, quality_score)
#   - provider: "omniroute" | "gemini" | "bai" | "opencode-free"
#   - model_id: model name as expected by the provider
#   - quality_score: higher = smarter/better (used ONLY for ranking living
#     candidates, never for filtering)
#
# `bai/hy3` is excluded on purpose: it returns an empty `content` (only
# `reasoning_content`), so it is useless for the voice gateway.
#
# This list is auto-refreshed daily by `update_model_pool.py`.
# --------------------------------------------------------------------------- #
CANDIDATES = [
    ("omniroute", "hy3-free", 98),
    ("omniroute", "nemotron-3-ultra-free", 92),
    ("omniroute", "nemotron-3-super-120b-a12b:free", 88),
    ("omniroute", "glm-5.2:free-high", 85),
    ("omniroute", "qwen3-235b:free", 82),
    ("omniroute", "gemma4_31b_free", 80),
    ("omniroute", "mistral-small-3.2:free", 78),
    ("omniroute", "nemotron-3.5-lightning:free", 75),
    ("omniroute", "llama-3.1-8b-instant:free", 60),
]


# --------------------------------------------------------------------------- #
# YAML helpers — ruamel preserves formatting, we only touch model.default
# --------------------------------------------------------------------------- #
def _yaml():
    from ruamel.yaml import YAML
    y = YAML()
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def current_default():
    """Read model.default through ruamel (no full rewrite of the file)."""
    try:
        y = _yaml()
        d = y.load(CONFIG_PATH.read_text())
        return d.get("model", {}).get("default")
    except Exception as e:
        print(f"ERR read default: {e}")
        return None


def set_default(model_id):
    """Change ONLY model.default, keeping the rest of the config intact."""
    try:
        y = _yaml()
        d = y.load(CONFIG_PATH.read_text())
        d.setdefault("model", {})["default"] = model_id
        y.dump(d, CONFIG_PATH)
        return True
    except Exception as e:
        print(f"ERR set default: {e}")
        return False


# --------------------------------------------------------------------------- #
# Response parsing — supports plain JSON and SSE streams ("data: {...}")
# --------------------------------------------------------------------------- #
def extract_content(text):
    """
    Pull the assistant's text out of either a plain JSON response or an
    SSE stream (lines like `data: {...}`). `reasoning_content` is treated as
    internal metadata and is NEVER counted as a valid answer.

    Returns an empty string if the body is non-JSON or doesn't contain a valid
    choices structure (e.g. HTML error pages).
    """
    text = text or ""
    chunks = re.findall(r"data:\s*(\{.*?\})\s*$", text, re.M)
    collected = []
    for ch in chunks:
        try:
            j = json.loads(ch)
            choices = j.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                continue
            delta = choices[0].get("delta") or {}
            msg = choices[0].get("message") or {}
            c = delta.get("content") or msg.get("content") or ""
            if c:
                collected.append(c)
        except Exception:
            continue
    if collected:
        return "".join(collected)

    try:
        j = json.loads(text)
        if isinstance(j, dict):
            choices = j.get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                c = msg.get("content") or ""
                return c if isinstance(c, str) else ""
    except Exception:
        pass

    return ""


def ping(provider, model):
    """
    Ping a single model. Returns (alive: bool, reason: str).
    `reason` is a human-readable explanation (logged for debugging).

    ALIVE criteria (strict):
      - HTTP 200
      - non-empty `content`
      - body does NOT contain the word "error"
    This guarantees we never treat an empty/mock response as a working model.
    """
    if provider == "omniroute":
        # Ping our own API server (the gateway's real entry point) so we see
        # exactly what the gateway would see. Our API expects the `oc/` prefix.
        url = HERMES_API_URL
        mid = model if model.startswith("oc/") else f"oc/{model}"
        headers = {"Authorization": f"Bearer {HERMES_API_KEY}", "Content-Type": "application/json"}
    elif provider == "gemini":
        if not KEY_GEMINI:
            return False, "no key"
        url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        mid = model
        headers = {"Authorization": f"Bearer {KEY_GEMINI}", "Content-Type": "application/json"}
    elif provider == "bai":
        if not KEY_BAI:
            return False, "no key"
        url = "https://api.b.ai/v1/chat/completions"
        mid = model
        # B.ai: key is sent WITHOUT the "Bearer" prefix, otherwise it 429/403s.
        headers = {"Authorization": KEY_BAI, "Content-Type": "application/json"}
    else:  # opencode-free — direct, keyless
        url = OPENCODE_FREE_URL
        mid = model
        headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (llm-hunter)"}

    # A meaningful prompt — an empty reply from a dead model must NOT count as ALIVE.
    payload = {
        "model": mid,
        "messages": [{"role": "user", "content": "Reply with a single word: hello"}],
        "max_tokens": 20,
        "temperature": 0.3,
    }
    data = json.dumps(payload).encode()
    try:
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            if r.status != 200:
                reason = f"HTTP {r.status}"
                print(f"  ping {provider}/{model} DEAD: {reason}")
                return False, reason
            body = r.read().decode("utf-8", errors="ignore")
            c = extract_content(body)
            # STRICT check: content must be non-empty and free of "error".
            # (B.ai returns 200 + empty body with no "error" -> dead but doesn't crash)
            if len(c.strip()) > 0 and "error" not in body.lower():
                return True, "OK"
            reason = f"empty/error body (len={len(c.strip())})"
            print(f"  ping {provider}/{model} DEAD: {reason}")
            return False, reason
    except urllib.error.HTTPError as e:
        reason = f"HTTP {e.code}: {e.reason}"
        print(f"  ping {provider}/{model} DEAD: {reason}")
        return False, reason
    except urllib.error.URLError as e:
        reason = f"URLError: {e.reason}"
        print(f"  ping {provider}/{model} DEAD: {reason}")
        return False, reason
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
        print(f"  ping {provider}/{model} DEAD: {reason}")
        return False, reason


# --------------------------------------------------------------------------- #
# Telegram alerting (optional)
# --------------------------------------------------------------------------- #
def tg_creds():
    """Find the Telegram bot token + chat id from process env or running Hermes process env."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")

    if not token and Path("/proc").exists():
        for p in Path("/proc").iterdir():
            if not p.name.isdigit():
                continue
            try:
                env = (p / "environ").read_text(errors="ignore")
                if "TELEGRAM_BOT_TOKEN=" in env:
                    token = dict(l.split("=", 1) for l in env.split("\0") if "=" in l).get("TELEGRAM_BOT_TOKEN")
                    break
            except Exception:
                continue

    if not chat:
        try:
            db = sqlite3.connect(str(STATE_DB))
            db.row_factory = sqlite3.Row
            r = db.execute(
                "SELECT chat_id FROM sessions WHERE source='telegram' AND chat_id IS NOT NULL "
                "ORDER BY last_activity_at DESC LIMIT 1"
            ).fetchone()
            if r:
                chat = r["chat_id"]
            db.close()
        except Exception:
            pass

    return token, chat


def tg_send(msg):
    token, chat = tg_creds()
    if not token or not chat:
        print("WARN: no tg creds, skipping notify")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = json.dumps({"chat_id": chat, "text": msg, "parse_mode": "HTML"}).encode()
    try:
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        print(f"ERR tg send: {e}")


# --------------------------------------------------------------------------- #
# Active-task guard — avoid interrupting a live request
# --------------------------------------------------------------------------- #
def active_task_running():
    """
    Heuristic: returns True if the API (8642) is currently busy (responds slowly).
    The hunter will NOT switch the model while the current one is alive AND loaded,
    so we never cut off an in-flight request. We only return to the better model
    once the API is free (and we re-verify it on the next tick).
    """
    import time
    BUSY_THRESHOLD = 1.5
    if not HERMES_API_KEY:
        return False
    t0 = time.time()
    try:
        req = urllib.request.Request(
            HERMES_API_URL,
            data=json.dumps({"model": "hy3-free", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 3}).encode(),
            headers={"Authorization": f"Bearer {HERMES_API_KEY}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=BUSY_THRESHOLD + 2) as r:
            r.read()
        return (time.time() - t0) > BUSY_THRESHOLD
    except Exception:
        # If the API is unreachable, no task is running (fallback handles it elsewhere).
        return False


# --------------------------------------------------------------------------- #
# Main logic
# --------------------------------------------------------------------------- #
def main():
    import logging
    from datetime import datetime

    log_dir = Path(os.environ.get("LLM_HUNTER_LOG_DIR", "/opt/data/logs"))
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / f"llm_hunter_{datetime.now().strftime('%Y-%m-%d')}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.FileHandler(log_file), logging.StreamHandler()],
    )
    log = logging.getLogger("hunter")

    default = current_default()
    log.info(f"current default model: {default}")

    # 1. Ping the ENTIRE candidate pool; build the list of living models (with quality).
    alive = []  # (provider, model, quality)
    for prov, mdl, q in CANDIDATES:
        ok, reason = ping(prov, mdl)
        log.info(f"  {prov}/{mdl}: {'ALIVE' if ok else 'dead'} ({reason})")
        if ok:
            alive.append((prov, mdl, q))

    if not alive:
        tg_send("🚨 <b>LLM-hunter:</b> ALL free models are DEAD! No answer possible. Manual intervention required.")
        print("LLM-HUNTER: ALL MODELS DEAD!")
        return

    # 2. BEST living model = highest quality score.
    alive.sort(key=lambda x: -x[2])
    best_prov, best_mdl, best_q = alive[0]
    best = f"{best_prov}/{best_mdl}"

    default_alive = default in [f"{p}/{m}" for p, m, _ in alive]

    def matches_model(cfg_val, prov, mdl):
        if not cfg_val:
            return False
        c_norm = cfg_val.lower().strip()
        if c_norm.startswith("oc/"):
            c_norm = c_norm[3:]
        full_spec = f"{prov}/{mdl}".lower()
        return c_norm == full_spec or c_norm == mdl.lower() or c_norm == f"oc/{mdl.lower()}"

    default_alive = any(matches_model(default, p, m) for p, m, _ in alive)

    # 3. If the current default is alive AND already the best — do nothing.
    if default_alive and matches_model(default, best_prov, best_mdl):
        log.info(f"default {default} is best available and alive, nothing to do")
        return

    # 4. If default is alive but a BETTER model has revived — return to it.
    #    First the guard: wait for any active task to finish (don't cut a live call).
    if default_alive and default != best:
        if active_task_running():
            log.info(f"default {default} alive, better model {best} available, "
                      f"but active task running — defer switch")
            return
        # No active task -> return to the best living model.
        if set_default(best):
            tg_send(f"✨ <b>LLM-hunter:</b> better model revived — returned to <code>{best}</code> (was {default}).")
            print(f"LLM-HUNTER: upgraded -> {best} (was {default})")
            log.info(f"upgraded default -> {best}")
        return

    # 5. default is DEAD -> switch to the best living model.
    log.warning(f"default {default} is DEAD, switching to best available {best}")
    if set_default(best):
        tg_send(f"⚠️ <b>LLM-hunter:</b> model <code>{default}</code> died. "
                f"Auto-switched to <code>{best}</code>. Back online.")
        print(f"LLM-HUNTER: switched -> {best} (was {default} DEAD)")
        log.info(f"switched default -> {best}")
    else:
        tg_send(f"🚨 <b>LLM-hunter:</b> <code>{default}</code> died but could not write config. Check permissions.")


if __name__ == "__main__":
    main()
