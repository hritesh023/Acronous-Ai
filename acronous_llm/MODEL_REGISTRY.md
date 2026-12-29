# Acronous Model Registry — Self-Upgrading Open-Source Models

The Acronous brain no longer hardcodes Qwen forever. It discovers what is
installed in the **private VPS Ollama**, benchmarks candidates on the real
24GB / 4-core CPU box, and auto-promotes any open-source model that
measurably beats the current champion — with hard safety gates.

**Policy: fully self-hosted.** Discovery and benchmarks talk only to local
Ollama (`http://ollama:11434`). No Workers AI, Gemini, OpenRouter, or any
external/rate-limited model service is used.

## How it works

1. **Discover** — `GET /api/tags` on local Ollama lists installed tags.
2. **Classify** — `model_catalog.json` holds curated priors + `family_rules`
   for future releases (`qwen3.5`, `gemma3`, `gemma3n`, `llama3.2`,
   `phi4-mini`, `deepseek-r1`, `qwen2.5vl`, …). Unknown new tags are
   auto-classified by family/size heuristics, so a newly released model works
   without a code edit. Blocked/slow/weak models are filtered out.
3. **Benchmark (max 1 candidate per hourly cycle)** — 6 fixed local probes
   (chat, factual, abstention, code, grounded fact, Indic) via native
   `/api/chat` with `think:false`, `num_ctx:4096`, `low temperature`.
   Measures quality, tok/s (from Ollama `eval_count`/`eval_duration`),
   TTFT, non-empty rate, refusal rate, `<think>` leakage.
4. **Gates** — RAM ≤ 85%, disk free ≥ 40GB, `tok_s ≥ min_speed_tps[role]`,
   100% non-empty, refusal ≤ 15%, zero `<think>` leakage, allowed license.
5. **Promote** — only if composite score
   (`0.55·quality + 0.30·speed + 0.15·reliability`) beats the current
   champion by ≥ `0.08`, written atomically to
   `DATA_DIR/model-registry/active.json`, with every event appended to
   `history.jsonl` and scores in `scores.json`.
6. **Propagate** — Python brain (`core/llm.py::model_for_task`) reads the
   active map; the Cloudflare Worker caches `GET /v1/models/active` for
   5 minutes and falls back to `wrangler.toml` seeds if unreachable.

## Public (private-brain gated) endpoints

All require `X-Acronous-Internal-Key` (injected automatically by the Worker).

| Endpoint | Purpose |
|---|---|
| `GET /v1/models/active` | Current model map + installed tags |
| `GET /v1/models/candidates` | Catalog + auto-classified candidates + policy |
| `GET /v1/models/scores` | Measured local CPU benchmark results |
| `POST /v1/models/refresh` | `{"force": true, "run_benchmark": true}` (background) |
| `POST /v1/models/benchmark` | `{"model": "gemma3:4b", "role": "chat"}` (background) |

## Environment flags

| Flag | Default | Meaning |
|---|---|---|
| `ACRONOUS_MODEL_AUTO_SELECT` | `true` | Enable auto-promotion |
| `ACRONOUS_MODEL_AUTO_PULL` | `false` | Auto `ollama pull` for catalog entries with `auto_pull: true` only, after RAM/disk guards |
| `ACRONOUS_MODEL_REFRESH_INTERVAL_S` | `3600` | Refresh cycle (1 benchmark max per cycle) |
| `ACRONOUS_MODEL_MIN_IMPROVEMENT` | `0.08` | Minimum composite score gain to replace champion |
| `ACRONOUS_MODEL_LOCK_CHAT/CODE/FAST/VISION` | unset | Pin a role, highest priority |
| `ACRONOUS_MODEL_OLLAMA_URL` | `http://ollama:11434` | Local Ollama base |
| `ACRONOUS_MODEL_ALLOW_UNKNOWN_FAMILIES` | `false` | Consider unknown model families (still license-gated) |

## Vision auto-upgrade (CPU-safe)
Vision candidates are marked `"vision": true` in `model_catalog.json` (e.g.
`qwen3-vl:2b-instruct`, multimodal `gemma3:4b`). `vision_max_params_b` is capped at 4.5
so 7B VLMs (which time out on a 4-core CPU) are blocked. On refresh, unmeasured
vision candidates are benchmarked first with a deterministic synthetic image
(red square, blue circle, "ACRONOUS" text) via `core/vision_pipeline.py`
(<=384px downscale, native `/api/chat`, `think:false`, 60s timeout) and promoted
only if they describe the shapes/text and meet the CPU speed gate.

To activate: `ollama pull qwen3-vl:2b-instruct` on the VPS, then
`POST /v1/models/refresh {"force":true,"run_benchmark":true}`.

## Adding a new open-source model

- **Already pulled to Ollama:** nothing to do. Next hourly refresh classifies
  and benchmarks it; if it wins, it promotes automatically.
- **Add a curated entry:** append to `candidates` in `model_catalog.json`
  (name, role, params_b, license, quality prior, `auto_pull`). Only set
  `auto_pull: true` for models you trust and have disk headroom for.
- **Pin / roll back:** set `ACRONOUS_MODEL_LOCK_CHAT=qwen3.5:2b` in
  `docker-compose.yml` and rebuild the brain container, or remove the
  champion entry from `active.json`.

## Safety notes

- `wrangler.toml` `OLLAMA_*` and `docker-compose.yml` `ACRONOUS_LLM_*` are
  **seeds/fallbacks**, not hard pins. Explicit `ACRONOUS_MODEL_LOCK_*` wins.
- Benchmarks never touch live user traffic; at most one model per cycle and
  skipped when RAM > 85% or free disk < 40GB.
- On any failure (brain unreachable, malformed `active.json`, unmeasured
  challenger), both brain and Worker fall back to the seeded models.
