# LLM Hunter 🐕

> A tiny, dependency-light **watchdog for free LLM models**. It keeps your agent (built for [Hermes](https://github.com/NousResearch/hermes-agent), but usable anywhere) always running on the **best available free model** — and automatically falls back or returns to a stronger model the moment one dies or revives.

---

## Why?

Free model providers are flaky. A model that worked an hour ago can be:
- **rate-limited / throttled** → slow or empty replies
- **temporarily disabled** → 404 / 500
- **replaced** by a newer, smarter free tier

If your agent hard-codes one model and it goes down, you get silence. **LLM Hunter** solves this by continuously verifying a pool of free models and keeping `model.default` pointed at the **best one that is actually alive right now**.

---

## What it does

1. **Pings a prioritized pool** of *free* models (OmniRoute / B.ai / Gemini / opencode-free).
2. **Switches automatically** to the best living model if `model.default` dies — and sends a Telegram alert.
3. **Auto-upgrades**: if a *better* model comes back to life, it returns to it.
4. **Never switches onto a model that isn't 120% confirmed alive** — the switch target is *always* a model verified in the same run (strict: non-empty content, no `error` in body).
5. **Never interrupts a live request**: if the current model is alive and a request is in flight, the upgrade is deferred to the next tick.
6. **Daily pool refresh**: `update_model_pool.py` parallel-pings the catalog and rewrites the candidate list, so the pool stays current without manual edits.

> Only **free** models are used. Paid providers are intentionally excluded.

---

## How "alive" is decided (strict)

A model is considered **ALIVE** only if:
- it returns **HTTP 200**, **and**
- the response `content` is **non-empty**, **and**
- the response body does **not** contain the word `error`.

This matters: some providers (e.g. B.ai `hy3`) return `200 OK` with an **empty** `content` (only `reasoning_content`). That is correctly treated as **DEAD** — we never route real traffic to a model that won't answer.

---

## Project layout

```
llm-hunter/
├── llm_hunter.py        # the watchdog: pings, switches, alerts
├── update_model_pool.py # daily async refresh of the CANDIDATES pool
├── requirements.txt
└── README.md
```

---

## Install

Requires Python 3.10+.

```bash
pip install -r requirements.txt
```

`llm_hunter.py` needs `ruamel.yaml` (to safely edit your config without breaking formatting). The pool refresher needs `aiohttp`.

---

## Configure

Everything is overridable via environment variables (sensible defaults point at a homelab, change them to yours):

| Variable | Default | Purpose |
|---|---|---|
| `LLM_HUNTER_CONFIG` | `/opt/data/config.yaml` | Path to your agent's config (we only edit `model.default`) |
| `LLM_HUNTER_STATE_DB` | `/opt/data/state.db` | SQLite DB for Telegram chat lookup |
| `LLM_HUNTER_HERMES_URL` | `http://192.168.22.102:8642/v1/chat/completions` | Your own OpenAI-compatible API the gateway uses |
| `HERMES_API_KEY` | read from `/opt/data/.hermes_api_key` | API key for the above |
| `LLM_HUNTER_OMNI_KEY` | _(empty)_ | OmniRoute key (optional) |
| `LLM_HUNTER_GEMINI_KEY` | _(empty)_ | Gemini key (optional) |
| `LLM_HUNTER_BAI_KEY` | _(empty)_ | B.ai key (optional) |
| `LLM_HUNTER_LOG_DIR` | `/opt/data/logs` | Where run logs go |

### The candidate pool

Edit the `CANDIDATES` list at the top of `llm_hunter.py`:

```python
CANDIDATES = [
    ("omniroute", "hy3-free", 98),        # provider, model_id, quality_score
    ("omniroute", "nemotron-3-ultra-free", 92),
    ("omniroute", "gemma4_31b_free", 80),
    # ...
]
```

- `provider`: `omniroute` | `gemini` | `bai` | `opencode-free`
- `model_id`: model name expected by that provider
- `quality_score`: higher = better (used **only** for ranking living candidates)

`bai/hy3` is excluded on purpose (empty content).

---

## Run

Manual one-shot:

```bash
python llm_hunter.py
```

Refresh the pool (parallel ping, ~10-30s):

```bash
python update_model_pool.py
```

### Cron example (daily pool refresh + 10-min watchdog)

```cron
# Refresh the free-model pool every day at 03:00
0 3 * * *  /path/to/venv/bin/python /path/to/update_model_pool.py

# Watchdog every 10 minutes
*/10 * * * *  /path/to/venv/bin/python /path/to/llm_hunter.py
```

When a switch/upgrade happens, the script prints a one-line summary to stdout
(e.g. `LLM-HUNTER: switched -> omniroute/hy3-free (was ... DEAD)`), which is handy
for cron delivery to a chat. It also tries to send a Telegram alert if it can find
bot credentials in the host process environment.

---

## Safety properties

- **Config-safe**: only `model.default` is rewritten, via `ruamel.yaml`. Comments,
  quotes and key order in your config are preserved.
- **No blind switching**: the switch target is always a model confirmed alive in the
  same run. We never hop onto something merely "probably" working.
- **No interrupted calls**: if the current model is alive and a request is in flight,
  the upgrade is deferred until the API is free.

---

## License

MIT — do whatever you want, just don't blame the dog if a free model bites. 🐕
