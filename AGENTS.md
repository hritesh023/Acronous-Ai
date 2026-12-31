# Acronous AI — Agent Context

## Policy: FULLY SELF-HOSTED
- **Zero external/rate-limited model services.** No Workers AI, no Gemini, no OpenRouter in any request path.
- All LLM inference → Contabo VPS Ollama (`OLLAMA_BASE_URL` secret). All image ops → Contabo image-service (`EDITOR_SERVICE_URL`), including `/generate-image` (procedural scene engine) and `/generate-video` (multi-shot scenes + narration).
- Internet data is fine (DuckDuckGo/Wikipedia search runs in-worker) — that's data fetching, not a model service.
- The Workers AI `[ai]` binding has been REMOVED from wrangler.toml; never re-add it.
- Payments exception: Razorpay (orders + HMAC verify) is allowed — it's billing, not a model service. Keys via secrets only (`RAZORPAY_KEY_SECRET`), never in code.

## Billing / paywall (Razorpay + KV quotas — do not regress)
- Free caps (vars): `FREE_CHAT_PER_DAY=unlimited` (unlimited chats, limit -1), `FREE_IMAGE_PER_DAY=10`, `FREE_VIDEO_PER_DAY=1`. Counters in USER_MEMORY KV (`usage:<day>:<kind>:<id>`, 3-day TTL); Pro flag `pro:<id>` (`{until,...}`, 45-day TTL). Identity = JWT sub → `u:<id>`, else `CF-Connecting-IP` → `ip:<x>`, else shared `anon`.
- **Auth**: `getUserIdFromRequest` reads `Authorization: Bearer` header first, then falls back to `acronous_token` cookie (HttpOnly web sessions). Both paths decode the JWT payload for `sub`/`user_id`/`email`.
- **Tiered quotas**: `TIER_QUOTAS` maps each paid plan to daily allowances (chat/image/video/files). Free tier uses env caps. Paid tiers are never unlimited — Ultra is very high but finite. `activeAiPlan()` resolves the user's plan (direct sub, bundle, or legacy pro). `tierLimitFor(planId, kind, env)` returns the effective limit.
- `checkQuota(env, ctx, kind)` = 1 KV read hot path, increment via `ctx.waitUntil`. Over-quota → HTTP 402 `{type:'paywall',...}` via `paywallResponse` (includes `upgrade_url`, `product`, `tier_limits`). Enforced in: `/v1/chat`, `/v1/chat/stream`, `/v1/image/generate|edit|ultra-edit|smart-edit`, `/v1/video/generate`.
- GPU money guard: `tryGpuChat`/`tryGpuImageGen` serve Pro only when `GPU_PRO_ONLY=true` (default). `env._isPro` resolved once per request at top of `fetch`. Kill-switches: `GPU_ENABLED=false` or unset GPU URLs.
- Billing routes: `GET /v1/billing/status[?product=]` (includes `ai_plan`, `tier_quotas`, `upgrade_urls`), `POST /v1/billing/order {plan}` (401 unless signed in, 503 until Razorpay keys set, strict plan-only — no raw amounts), `POST /v1/billing/verify` (WebCrypto HMAC-SHA256 of `order|payment` + Razorpay order fetch binding amount/plan/user), `POST /v1/billing/webhook` (HMAC of raw body with RAZORPAY_WEBHOOK_SECRET; grants from order notes), `GET /v1/billing/entitlements` (public tier quotas + upgrade URLs), API keys `POST|GET|DELETE /v1/api/keys` + `GET /v1/api/usage`.
- Catalog = BILLING_CATALOG (mirrors Acronous-landing-page/billing/plans.json): AI starter 149 / plus 449* / pro 999 / ultra 2499; Nav 99 / 299* / 699 / 1499; Equyvo 79 / 149* / 499* / 1499; One bundle 699 (fans out to ai_plus+nav_plus+eq_premium); API packs 99→1k/499→6k/999→14k/2499→40k. `pro_monthly` + PRO_PRICE_INR=299 kept as legacy alias only.
- Entitlements: `sub:<product>:<quotaId>` (+ legacy `pro:` flipped for every AI tier so GPU gating + quota bypass work untouched); API credits `credits:<quotaId>`; keys `api_key:<id>` (hash) + index `api_keys:<quotaId>`. API-key requests (X-Api-Key or Bearer ak_…) resolve identity in fetch handler, get Pro routing with balance>0, and spend credits inside checkQuota (chat 1 / image 20 / video 50) — out-of-credit → 402 out_of_credits.
- CORS: `jsonOk` returns `Access-Control-Allow-Origin: *` + `Access-Control-Allow-Methods/Headers`. Never use `credentials: 'include'` with wildcard origin (browsers reject it).
- Flutter: `ApiClient.isPaywall/paywallMessage/paywallUpgradeUrl` + billing methods in `lib/api/client.dart`; `chat_provider` short-circuits 402 (no retry — retries burn quota) and rethrows 402 from smart-edit instead of legacy fallback. `PaywallBus` (lib/billing/paywall.dart) pushes PricingScreen on any 402.
- Error display: `_friendlyStatusMessage(status)` maps HTTP codes to human text (401 → "session expired", 402 → "quota exceeded", 502 → "bad gateway", etc.). Never show raw status codes to users.
- Full economics + setup: `contabo-vps/BILLING.md`. GPU deploy: `contabo-vps/RUNPOD_SERVERLESS.md`.

## Models (Contabo 24GB, 4-core Ampere CPU — measured)
| Model | tok/s | Use |
|---|---|---|
| qwen2.5:1.5b | 10.5 | too weak — refuses despite system prompt; avoid |
| qwen2.5:3b | 5.7 | chat default (`OLLAMA_MODEL`) |
| qwen3:4b | 4.5 | burns tokens on hidden `<think>` — empty content; avoid |
| qwen2.5-coder:7b | 2.6 | code queries (`OLLAMA_CODE_MODEL`) |
| qwen3:8b | 2.35 | caused 90s-timeout 500s; do not use |

- `keep_alive: '24h'` everywhere — cold model load costs ~20s, warm prefill ~0.2s.
- Warm chat round-trip ≈ 5–7s total; cold ≈ 25–40s until model loads once.
- Pure pleasantries ("hi", "thanks", "bye" — exact match via `instantSocialReply`)
  skip the model entirely and answer in ms from both `/v1/chat` and
  `/v1/chat/stream`. Anything with real content uses the normal pipeline.
- Codegen sampling (measured on qwen3.5:4b — do not "tune" blindly):
  temperature **0.7**, NO repeat penalty (1.2 mangles structural repetition
  into garbled pseudo-code), think:false, short dedicated code prompt (never
  the long general prompt — it causes rambling multi-version answers), last-4
  history only (full history drags in stale broken code the model mimics).
  Minimal-comments rule lives in the code prompts: no comments by default.

## Speed architecture (do not regress)
- `buildEnhancedSystemPrompt()` is **STATIC and COMPRESSED** (~150 tokens; every token costs CPU prefill) → Ollama prefix KV-cache stays warm. Per-request context goes through `buildDynamicContextBlock(tz, location, webData, userMemory)` injected as a system message AFTER stable history: `[sys(static)] + history + [sys(dynamic)] + [user]`.
- Prompt length rule: simple questions get 2-4 sentences, no preamble — cuts generation time ~5x on casual asks. Long answers reserved for explanations/how-tos/research/code.
- `classifyQuery()` skips the search phase for greetings/code/math/creative/advice.
- `isTimeSensitive()` forces web-data-first prompting for role/latest/version/price/score/weather/election queries; stale-memory tells ("my last update", "knowledge cutoff") trigger the vague-answer retry. `isReversedRoleQuery()` covers "Odisha CM" / "India PM" word order.
- Search phase hard-capped at **900ms** (`settleWithCap`). Wikipedia infobox lookup is gated to role queries only ("X of Y" pattern), 800ms cap — it used to add up to 1.5s to EVERY message.
- Measured warm TTFC ≈ **2.9s** (search 0.9s + fetch/prefill ~1.7s); first request after idle pays connection+cache cost (~6-17s if a long generation overlaps). Direct Ollama TTFT: 0.45s warm / 1.8s cold-cache with full prompt.
- Never race tryWorkersAIChat against callOllama — same box, doubles CPU load, halves throughput for zero benefit.
- callOllama uses stream:true internally and accumulates (see Chat endpoints).
- System prompt requires COMPLETE answers (no truncation; depth matched to the question). Old <80-words brevity rule removed — it caused cutoff complaints.

## Critical runtime landmines
- **Never reference try-scoped variables inside catch blocks** — hoist above try. This bit twice: tz/location/webData/message/history AND `sessionId` in BOTH `/v1/chat` and `/v1/chat/stream` (sessionId in catch caused `error code: 1101` on malformed JSON). Violation = opaque CF `1101`.
- **Register `ctx.waitUntil` BEFORE returning the Response.** Calling it inside a ReadableStream `start()` after `controller.close()` races worker shutdown and silently drops KV writes (this broke cross-chat memory once). Pattern: deferred promise resolved at stream end, `ctx.waitUntil(promise.then(...))` before return.
- Both handlers log real errors: `console.error('[/v1/chat...] original error:', ...)` — check `wrangler tail` when smoke tests fail fast.
- KV writes are eventual-consistent (~seconds); test harnesses should sleep ≥15–20s between write and recall.
- PowerShell 5.1 (`powershell -File`) mangles curl `-d $json` with spaces/quotes → always POST via temp file + `--data-binary "@file"`.

## Cross-chat memory
- KV namespace USER_MEMORY (`245e81f7...`), key `memory:<userId>` from JWT `sub` (no signature check needed for memory keying).
- `updateAndStoreUserMemory` stores QA pairs (capped `MEMORY_MAX_ENTRIES`, sanitized 250/400 chars). `formatMemoryForPrompt` injects last 20 entries with relative timestamps.
- Streaming path uses `num_ctx: 8192` (doubled from 4096) — model can see ~4x more conversation history, directly fixing mid-chat context loss.
- Dynamic context block now includes current date+time (UTC) with stronger "always use CURRENT info" instruction.
- `buildEnhancedSystemPrompt` includes explicit follow-up handling: "For follow-up messages like 'try again', 'what about the other one', 'tell me more' — use conversation history to understand context."
- Verified working end-to-end (write in session A → recall in session B).

## Image endpoints (all wired to real engines — no decline stubs)
- `/v1/image/generate` → `generateImageForChat()` + one retry; returns `{response: explanation, image_data, type: 'image_gen'}`.
- `/v1/image/smart-edit` → deterministic pre-check `isExplicitGenerateRequest()` (keyword classifier + detectImageGenerationIntent — both exclude edit/change/recolor phrasing) routes creation requests to generation BEFORE the LLM intent classifier runs; the 3B classifier otherwise misroutes "create X" to edit. Edit/redesign/recreate still go through `tryEditWithFallback`.
- `/v1/image/edit` + `/v1/image/ultra-edit` (legacy fallbacks the app also calls) share the same helpers: `tryGenerateEndpoint()` for explicit creation, clean failure wording without engine/infrastructure mentions.
- Failure text is always `IMAGE_GEN_UNAVAILABLE` ("couldn't create that image right now") — never mention deployment/backend/engine internals.
- Verified: creation phrases on all 3 edit endpoints return ~1.4MB generated images in 5-13s; genuine edit phrases return small edited files.

## Input hardening (all request payloads are untrusted)
- `safeText(v, max)` coerces any JSON type to a bounded string (message cap 16k chars); used for message/session_id/timezone/location/gps in both chat handlers and image endpoints.
- `sanitizeHistory()` — client-supplied `messages` arrays lose everything except user/assistant roles (fake "system" turns can't hijack the persona), each turn capped 4000 chars. Applied at ALL history parse sites (2 chat handlers + 6 multipart endpoints).
- `parseMultipartForm` rejects bodies > 12MB (`MAX_UPLOAD_BYTES`) via Content-Length pre-check + post-buffer check.
- `isHarmfulEditRequest` guards `/v1/image/generate`, `tryGenerateEndpoint` (explicit guideline refusal) and `renderVideoForChat` (falls back to chat path). List includes violence/gore/drugs/bomb terms + 'violence' spelling.
- Verified abuse matrix: malformed JSON → graceful 200 apology (was 1101); non-string message types coerced; 13MB upload → graceful error; harmful gen prompt → refusal; identity/chat regression unaffected.

## Redaction policy (scoped exception — do not "fix" back to blanket)
- Own infra tokens (ollama/qwen/llava/cloudflare/searxng/duckduckgo/rembg/edge-tts/…) are ALWAYS redacted server-side (`INFRA_REDACT_RE`) and client-side (`_ownInfraPattern`).
- Public third-party assistant names (GPT/Claude/Gemini/…) pass through ONLY when the user raised them as the topic (`userAskedAboutThirdParty` / `_thirdPartyTopicPattern`) — otherwise factual answers ("latest GPT is 5.6") get mangled into nonsense. First-person identity claims ("I am GPT") are ALWAYS rewritten to Acronous AI on both sides.
- Streaming deltas use `redactProviderMentions(delta, message)` — NEVER `sanitizeForClient` (its trim() glues BPE tokens: "Thefounderis…").

## Chat endpoints
- `/v1/chat` (JSON), `/v1/chat/stream` (SSE). SSE done event may carry `file_data`/`file_name`/`file_type` (video) or `image_data` (generated image) — Flutter client persists into the message as attachment.
- Video intent (`detectVideoGenerationIntent`) → self-hosted renderer with synthesized scenes + edge-tts narration; caption uses the parsed topic. Image-gen intent (`detectImageGenerationIntent`) → `generateImageForChat()` (Contabo scene engine) returning explanation + image; on failure returns type 'chat' with IMAGE_GEN_UNAVAILABLE (never type 'image_gen' with empty data).
- Identity queries (`detectIdentityQuery`) answered deterministically via IDENTITY_ANSWER — checked BEFORE greeting regex in BOTH handlers.
- callOllama uses stream:true internally and accumulates (non-streaming sends zero bytes → CF edge/nginx idle-kill long generations, which caused response:null). Never race tryWorkersAIChat against callOllama — same box, doubles CPU load.
- Both chat paths send `num_predict = generationBudget(message, isCode)` with
  NO fetch timeout on the Ollama call (streaming keeps bytes flowing, models
  stop at EOS) — answers complete fully, never cut off. The hard backstop is
  the 150s stream watchdog + repeat_penalty guardrails, not the token cap.
- Anti-refusal: cleanResponse strips "As an AI..." openers and apology lead-ins; system prompt forbids refusals.

## Generation UX (Flutter)
- Image gen / video gen / file gen / attached-image edit requests show a skeleton preview bubble with context-aware cycling status labels ("Changing background…", "Recording narration…", "Applying final touches…") derived from the user's text (`_buildProgressSteps`). Fields: ChatMessage.progressLabel/progressKind (transient). Widget: lib/widgets/generation_skeleton.dart. Engine: _startGenerationProgress/_finishGenerationProgress in ChatProvider.
- Normal text chat NEVER shows the media skeleton: `progressKind: 'chat'` renders `AiLoadingBubble` (lib/widgets/ai_loading_bubble.dart — animated gradient orb + self-cycling honest phase labels with cross-fade, optional `phases:` override per mode). The old 3-dots indicator was replaced everywhere. Skeleton is only for real media requests.
- `_isImageGenRequest` safety net (chat_provider.dart) matches visual nouns on
  WHOLE WORDS only (`\b…\b` — "photosynthesis"/"part of"/"overview" must not
  trigger it) and returns false for direct questions (`?`) and
  knowledge-seeking openers (what/who/why/explain/…): every explicit image
  pattern above already returned true before the net, so anything reaching it
  with `?` is a question, not a generation request.
- Generation budget (cloudflare-worker.js `generationBudget`, used by BOTH
  `/v1/chat` and `/v1/chat/stream` — there is no separate OLLAMA_CHAT_MAX_TOKENS):
  code 8192, list-style 512, simple 768, default 1536, long prompts 3072;
  temperature 0.5; Python brain mirrors (config.TEMPERATURE=0.5, server
  max_tokens cap 4096). Budgets are generous on purpose — the model stops at
  EOS on its own, so a bigger cap only costs time on genuinely long answers;
  too-small budgets caused cut-off complaints. Do not lower them.
- API keys: new keys seed 25 free credits (`credits:<quotaId>`) so they work immediately; per-key rate limit 60 req/min (KV `rate:<keyId>:<minute>`, HTTP 429).

## Python Image Service (Contabo VPS)
- URL: `EDITOR_SERVICE_URL=https://image-service.acronous.com`; compose dir `~/contabo-vps`, build context `~/image-service/`.
- Torch-free image (rembg onnx + Pillow + OpenCV + edge-tts). rembg models re-download on fresh container start (~minutes) — consider baking into image/volume later.
- `/generate-video`: multipart prompt/duration(6, clamp 2–20)/fps/width/height/images[] → Ken Burns slideshow or animated gradient title card (Pillow frames → ffmpeg h264). Returns `{video_data b64 mp4,...}`. `/capabilities.video = ffmpeg present`.
- **ffmpeg quirks**: pipe output needs `-f mp4` BUT mp4 muxer needs seekable output → write temp file, read bytes, delete in `finally`. Never `stdin.close()` then `communicate()` ("flush of closed file") → feeder thread pattern.
- `/tts`: edge-tts MP3. Voice playback also available fully on-device via flutter_tts (lib/services/tts_service.dart).
- Live-verified: video render (both modes), TTS, background replace (response key is `edited`), honest edit declines.

## Web Search
- In-worker only: DuckDuckGo HTML/lite/API, Wikipedia (+role/location infobox), capped 1500ms, relevance-validated then focused.

## Watermark / branding on generated media
- NO "Acronous AI" text watermark is drawn onto generated images/videos (`_finish_image` has no text block — user explicitly declined text watermarks).
- Images: `LogoWatermark` widget (lib/widgets/logo_watermark.dart — translucent dark pill + border around the logo) at 22px in chat preview (`chat_message.dart` `_buildGeneratedImage`) and 26px in `image_viewer.dart`, both bottom-right. Do not remove these.
- Videos: `_stamp_logo()` in app.py bakes a ~7%-height logo on a translucent dark rounded pill into EVERY frame of `_render_video_bytes` (bottom-right, margin ~1.8% width); asset at `/app/assets/logo.png` in the container. Verified visible via pixel probe.
- CAUTION: when adding Positioned overlays back into chat_message.dart, match the EXACT nesting — a previous edit landed a `Positioned` inside the user bubble's Row (renders as a white box). Verify with flutter analyze before deploy.
- Video narration speaks ONLY about the subject (`_narration_script`) — no "here is your video" meta lines, no branding; style sentence ("The piece is…") stripped.

## Photorealistic default (scene engine)
- `_parse_scene(prompt, style_override=None)` defaults `style='realistic'`; explicit art-style words only (neon/watercolor/pixel/anime/painterly/minimal/vivid/moody + cartoon/anime/comic/drawing/sketch/oil/illustration) switch styles. Worker sends `style` hint from RAW message via `detectArtStyleHint`.
- Realistic rendering: fractal value-noise cloud field (`_value_noise`, photoreal branch of `_clouds_layer`), smooth ridges (`_ridge_line(smooth=True)`), atmospheric haze band (`_haze_band`), ground texture noise, highlight bloom in `_finish_image`. NOTE: `rgba[..., 3] = np.broadcast_to(alphas[:, None], ...)` — assigning a 1-D array to a 2-D slice raises broadcast errors; keep the [:, None].

## Autonomous Learning (acronous_llm — shared brain)
- **3-phase learning cycle** runs continuously in background (even with zero user interaction):
  - Phase 1 — **Quick Scan** (every 5 min): Rotates through 32 knowledge domains (AI, science, tech, economics, etc.) + 7 real-time RSS feeds (Google News AI/Tech/Space/Health). Searches 6 engines, stores facts to SQLite + RAG + neural classifier.
  - Phase 2 — **Deep Dive** (every 30 min): Picks topics with most new facts, fetches full article content (not just snippets), extracts concepts, builds knowledge graph edges (co-occurrence relationships).
  - Phase 3 — **Self-Evaluation** (every 2 hours): Detects stale concepts (>14 days), underverified facts (single-source), prunes old seen-set entries, decays confidence on stale knowledge.
- **KnowledgeGraph**: In `core/internet_learner.py` — tracks concepts, relationships, freshness. Persisted to `data/models/knowledge_graph.json`.
- **32 Knowledge Domains**: AI news, ML breakthroughs, LLM updates, cybersecurity, quantum computing, space, medical, climate, physics, biology, economics, geopolitics, crypto, startups, energy, software engineering, history, philosophy, psychology, edtech, developer tools, NLP, computer vision, IoT, and more.
- **7 Real-time RSS Feeds**: Google News for AI, Tech, Science, AI/LLM specific, Breaking Tech, Space, Health.
- **Memory temporal awareness**: `memory.py` now tracks `fresh_knowledge_24h`, `total_knowledge`, `avg_confidence`. Confidence decays on facts >30 days old. `verify_knowledge()` boosts confidence when multiple sources confirm.
- **Endpoints**: `POST /v1/internet/learn` (quick scan), `POST /v1/internet/deep-dive`, `POST /v1/internet/self-evaluate`, `GET /v1/knowledge/graph`, `GET /v1/knowledge/gaps`, `GET /v1/knowledge/fresh`.
- Run standalone: `python -m acronous_llm.autonomous --interval 300`
- Default interval: 300s (5 min). Set `ACRONOUS_INTERNET_LEARN_INTERVAL` to override.
- **Key files**: `acronous_llm/core/internet_learner.py` (InternetLearner + KnowledgeGraph), `acronous_llm/core/memory.py` (MemorySystem), `acronous_llm/autonomous.py` (standalone runner), `acronous_llm/server.py` (FastAPI endpoints).

## Temperature Management (task-aware)
- `core/llm.py::sampling_for_task()` selects temperature + repeat_penalty per task, clamped by `ACRONOUS_TEMPERATURE_MAX=1.0`:
  * deterministic / folder / plan / extract / guardrail → `AGENTIC_TEMPERATURE_DETERMINISTIC=0.1`, `repeat_penalty=1.1` (prevents invented file facts/names).
  * chat / reasoning → `ACRONOUS_TEMPERATURE=0.5`, `LLM_REPEAT_PENALTY=1.2` (measured CPU-safe).
  * creative → `AGENTIC_TEMPERATURE_CREATIVE=0.7`; code → `AGENTIC_TEMPERATURE_CODE=0.7` with **repeat_penalty=1.0** (AGENTS.md codegen contract).
- Sampling is recorded on LLM spans (`meta.temperature` / `acronous.temperature` OTLP) alongside nested tool spans, latency and token spend.

## Self-Hosted Agentic Brain (CPU-only, no GPU required)
- Package `acronous_llm/agentic/` extends the shared brain with **Pydantic** schemas, **LangGraph**-compatible stateful graphs (deterministic fallback when `langgraph` is absent), **Agent-to-Agent (A2A)** + **CrewAI**-style specialist roles (native coordinator fallback), **context engineering** (budgeted static-first prompt assembly), and a bounded tool registry.
- **Memory backends**: local SQLite episodic/semantic/procedural default; optional self-hosted Mem0 / Letta / Zep via `ACRONOUS_MEMORY_BACKEND`.
- **Vector backends**: local NumPy/SQLite default; optional self-hosted Qdrant / pgvector / Milvus / Weaviate / Chroma via `ACRONOUS_VECTOR_BACKEND`.
- **Observability**: nested tool spans, latency and token spend in a local trace store (`GET /v1/agentic/traces`, `DATA_DIR/agentic/traces.jsonl`), plus optional self-hosted exporters for Langfuse, Arize Phoenix, Pydantic Logfire, W&B Weave, and LangSmith. All exporters are best-effort/off by default so the 24GB box stays fast.
- **Workflow automation**: self-hosted n8n / Dify / Flowise / Langflow connectors (`POST /v1/workflows/trigger`), opt-in services in `contabo-vps/docker-compose.agentic.yml` (`--profile agentic`) so default RAM budget is unchanged.
- **Acronous own MCP**: `POST /v1/mcp` (JSON-RPC 2.0 `initialize`, `tools/list`, `tools/call`) on `https://api.acronous.com`, authenticated with the API key created in the acronous.com API keys section (`X-Api-Key`). The brain also speaks MCP outbound via `ACRONOUS_MCP_URL` + `ACRONOUS_MCP_API_KEY`.
- **Brain endpoints**: `POST /v1/agentic/run`, `POST /v1/agentic/folder/analyze` (inline, read-only), `GET /v1/agentic/traces`, `GET /v1/agentic/capabilities`, `POST /v1/mcp`, `POST /v1/workflows/trigger`. Fast chat paths are unchanged.

## No Public VPS Folder Storage (removed)
- **VPS folders no longer exist in any plan.** `acronous_llm/agentic/workspace.py`, `/v1/agentic/folder/{create,plan,list,file,zip}`, `/v1/folder/{create,list,file,zip}`, MCP `acronous.folder.create|list`, and all `ACRONOUS_FOLDER_*` storage quotas were removed. The Contabo VPS is a **private brain/automation layer, never public cloud storage**.
- **Acronous AI plus menu (all plans, including Free)**: Gallery, Files, **Read Folder** (on-device local folder reading; text/code files sent inline to `POST /v1/folder/analyze`, no plan gate, no VPS storage) and **Create Folder** (deterministic starter project written directly to the user's own device via FilePicker on mobile/desktop, or a ZIP download on web). No VPS folder storage exists on any plan.
- **VPS privacy**: Only Cloudflare Workers (`api.acronous.com`, `navigwiz-ai.acronous.com`) are public. Nginx binds `127.0.0.1:80/443`, brain publishes only on the Docker gateway `172.18.0.1:8000`, and ALL origin routes require `X-Acronous-Internal-Key == ACRONOUS_INTERNAL_SECRET` (nginx map + FastAPI middleware, fail-closed). Workers inject that secret automatically on every origin fetch; no direct VPS IP fallbacks remain in any worker or client.

## Vision & Image Editing (CPU-only)
- **Analyze Image (CPU-fast, single-pass)**: `callOllamaVision()` → brain `/v1/vision/analyze` in `mode:"fast"` — PIL/NumPy extract spatial colour regions, layout grid, skin-tone hint, lighting, edge density and optional OCR in <1s, then the fast text LLM writes a grounded description. No synchronous deep VLM stall (the configured `qwen3-vl:2b-instruct` remains available via opt-in `mode:"deep"` / `background:true` async jobs) and no cascading fallbacks. Chat streaming uses an idle-stall watchdog only (no arbitrary total time bound).
- **Image edits**: `_style_to_realistic_intent()` detects style/material transfer (e.g. "animated suit → realistic cloth") and runs `_realistic_cloth_transfer()` (cloth-seg refined mask + fabric weave + local contrast + luminance match), preserving exact pose, folds, geometry and background. Genuine garment replacements use `_inpaint_garment_swap()` with **aspect-preserving** SD dimensions (`_sd_aspect_dims`), context-grounded prompts (`_describe_scene_context`) and a reduced padding/feather; no forced square resize or hardcoded "man in navy suit".
- On Windows, `D:\Users\Hritesh\.ssh\contabo_key` has loose ACLs — `redeploy-all.ps1` automatically uses an ACL-restricted temp copy.
- `camera_web` is pinned to `0.3.6` (transitive upgrade) so Flutter web builds succeed on the current Dart SDK (`0.3.5+3` fails with `@JS` annotation errors).
- **Image service model (Dec 2026)**: `image-service/ai_model_engine.py` runs the latest Apache 2.0 CPU-feasible open model **Z-Image Turbo (6B distilled DiT, 8 steps)** locally via `stable-diffusion.cpp` (`sd-cli`, Ubuntu 24.04 binary installed on VPS host), with FLUX.2 Klein 4B / ERNIE-Image Turbo registry entries and `IMAGE_AI_MODEL_SPEC` override for upcoming models. Weights persist in `DATA_DIR/image-models` (14GB cap, 30GB free-disk floor); SD-Turbo/procedural fallback preserved. Brain LLM is unchanged.
- Full ecosystem redeploy (laptop = deployment tool only): `powershell -ExecutionPolicy Bypass -File .\redeploy-all.ps1` (supports `-ValidateOnly`); post-deploy checks: `powershell -ExecutionPolicy Bypass -File .\verify-deploy.ps1`.

## Camera, attachments & code-fence UX (do not regress)
- **Camera first-open**: `lib/widgets/camera_screen.dart` requests `Permission.camera` BEFORE `availableCameras()` on mobile (web prompts via getUserMedia), ignores `AppLifecycleState.inactive` (permission dialogs/browser prompts fire it — disposing there was the "first tap fails, second works" bug; only `paused`/`hidden` release the controller), retries camera discovery briefly, falls back across resolution presets, and uses `enableAudio: false`. `CameraScreen` returns a `CameraCaptureResult` with `bytes` already read so the pending attachment chip renders a thumbnail immediately (like gallery picks). `ChatInput`'s camera icon fires on pointer-down so a keyboard-dismiss layout shift cannot cancel the first tap; `ChatProvider._cameraOpening` guards double-push.
- **Non-code answers never get code blocks**: `cloudflare-worker.js::isCodeQuery()` is deliberately conservative (language names, explicit code nouns, builder verbs; school prose like "write a note on the function of heart", "letter to the class teacher", "script for a play", "program for annual day" is rejected). `unwrapPlainTextCodeBlocks()` / `isProseCodeFence()` unwrap any fence whose content is prose (0 code lines, or prose majority, closed OR unclosed fence) while keeping real Python/Java/JS/SQL/HTML/CSS/Bash/JSON/C code intact; same heuristic is mirrored in `lib/utils/code_fence_sanitizer.dart`, called from `ChatProvider._sanitizeAssistantText` (streaming path) and `MarkdownRenderer`. `fixCodeBlockPlacement().isCodeLine` delegates to the strict classifier so markdown bullets/headings are never wrapped as code.
- **Poisoned RAG guard**: `brainAnswer()` rejects fallback/error answers via `isUsableRagAnswer()` and `brainLearn()` refuses to teach them back, so "I hit a snag…" can never be replayed as memory.
- **Android builds (latest Flutter only)**: project uses Flutter 3.50.3 (Dart 3.14.3) with Gradle wrapper 9.5.0, AGP 9.3.1 and Kotlin 2.4.20 in `android/settings.gradle.kts` / `gradle-wrapper.properties` (Flutter 3.50.3 rejects older Gradle). Plugins must compile against SDK 36: `file_picker ^13.6.3` (static API — `FilePicker.pickFiles` / `getDirectoryPath`, `PlatformFile.readAsBytes()`; `FilePicker.platform` no longer exists) and `permission_handler ^12.0.3` (13.x pulls permission_handler_android 14.x with compileSdk 37, which fails against Flutter's compileSdk 36). `android/app/build.gradle.kts` follows the current template: only `com.android.application` + `dev.flutter.flutter-gradle-plugin` plugins, `kotlin { compilerOptions { jvmTarget = JvmTarget.JVM_17 } }`, `android.newDsl=false` + `android.builtInKotlin=false` in `gradle.properties` (Flutter applies `kotlin-android` itself). Build env: `JAVA_HOME=D:\Program Files\Eclipse Adoptium\jdk-21.0.11.10-hotspot`, `ANDROID_HOME=D:\Users\Hritesh\AppData\Local\Android\Sdk`, `GRADLE_USER_HOME=D:\Users\Hritesh\.gradle`. Copy `gradlew`, `gradlew.bat`, `gradle/wrapper/gradle-wrapper.jar` from another Flutter project if missing (gitignored). No release keystore exists in the workspace, so release builds fall back to debug signing via `build.gradle.kts`.

## Common Commands
```sh
# Worker only
npx wrangler deploy cloudflare-worker.js --name acronous-ai

# Full ship (worker + pages)
powershell -ExecutionPolicy Bypass -File deploy-acronous.ps1

# Frontend rebuild
flutter build web --dart-define="API_BASE_URL=https://ai.acronous.com"
Copy-Item -LiteralPath "web/_worker.js" -Destination "build/web/_worker.js" -Force
npx wrangler pages deploy build/web --project-name=acronous-ai

# Contabo hot-patch app.py
scp -i "$env:USERPROFILE\.ssh\contabo_key" image-service/app.py ubuntu@167.86.104.155:~/image-service/app.py
ssh -i "$env:USERPROFILE\.ssh\contabo_key" ubuntu@167.86.104.155 "docker cp ~/image-service/app.py contabo-vps-image-service-1:/app/app.py && docker restart contabo-vps-image-service-1"

# Contabo full rebuild (slow; loses /root/.rembg cache)
scp -i "$env:USERPROFILE\.ssh\contabo_key" -r image-service/* ubuntu@167.86.104.155:~/image-service/
ssh -i "$env:USERPROFILE\.ssh\contabo_key" ubuntu@167.86.104.155 "cd ~/contabo-vps && docker compose build image-service && docker compose up -d image-service"

# Logs / KV / tail
npx wrangler tail acronous-ai --format json
npx wrangler kv key get --namespace-id 245e81f7a70c448d840cc399be821633 "memory:<userId>"
```

## Known analyzer noise (pre-existing, ignore)
- None currently — `flutter analyze` is clean. Web geolocation uses
  `dart:js_interop` + `package:web` typed API (`GeolocationPosition.coords`);
  do NOT reintroduce `dart:js_util` (removed in Dart 3.10).
