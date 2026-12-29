# Acronous AI Image Editing Guide

## Architecture Overview (fully self-hosted, CPU-only)

```
User uploads image + request (Flutter chat_provider.dart)
  └─► POST /v1/image/smart-edit  (Cloudflare Worker, cloudflare-worker.js)
        ├─ Empty message  ─► analyzeImageWithVision()
        │                      ├─ tryBrainVision(mode="deep")  [qwen3-vl:2b-instruct, <=384px]
        │                      ├─ direct native Ollama /api/chat (stream:true, think:false)
        │                      └─ tryBrainVision(mode="fast")  [deterministic CPU features]
        ├─ Analyze intent ─► fastVisionFromMessages() → same native vision pipeline
        ├─ Generate intent ─► tryGenerateEndpoint() → image-service /generate-image
        └─ Edit / Redesign ─► tryEditWithFallback()
                               ├─ Whole-image restyle → /edit-diffusion (aspect-preserving)
                               ├─ Background change  → /background/edit (rembg + compositing)
                               ├─ Python editing     → /edit (async job polling)
                               └─ Vision-localized   → /vision/edit (bbox localization)
```

No external/rate-limited model services are used. All inference runs on the private Contabo VPS.

## Python Image Service (`image-service/app.py`)

- **Segmentation** (CPU): `rembg` (`u2net`, `u2net_cloth_seg`), person/cloth/skin masks.
- **Style/material transfer** (CPU, geometry-safe): `_style_to_realistic_intent()` + `_realistic_cloth_transfer()`
  — for prompts like "change this animated suit to realistic cloth", keeps the exact silhouette,
  folds, pose, lighting and background while adding realistic woven-fabric detail.
- **Garment replacement** (CPU): `_inpaint_garment_swap()` with `_sd_aspect_dims()` (no square stretch),
  `_refine_cloth_mask()` (cloth-seg ∩ person silhouette ∩ skin protection),
  and `_build_inpaint_garment_prompt()` grounded in `_describe_scene_context()` (lighting/palette).
- **Recolor, remove, background replace, upscale, TTS, video** — all local.

### Key helpers
| Helper | Purpose |
|---|---|
| `normalizeVisionMessages()` (worker) | Converts OpenAI `image_url` parts to Ollama native `images:[b64]` |
| `callOllamaVision()` (worker) | Brain deep VLM → direct native Ollama → deterministic fallback |
| `tryBrainVision()` (worker) | Calls brain `/v1/vision/analyze` with `mode:"deep"` or `"fast"` |
| `_sd_aspect_dims()` (app.py) | Aspect-preserving multiples-of-8 SD dimensions |
| `_style_to_realistic_intent()` | Distinguishes material transfer from garment-type replacement |
| `_realistic_cloth_transfer()` | Fabric weave + CLAHE + luminance harmonization (no geometry change) |
| `_refine_cloth_mask()` | Combines proportional mask with `u2net_cloth_seg` and person silhouette |
| `_describe_scene_context()` | Derives lighting/temperature cues from the source photo |
| `parseEditTarget()` (worker) | Classifies prompt into clothing/background/face/hair/color/auto |

### Deploy to Contabo VPS
```bash
cd contabo-vps
cp .env.example .env
# set EDITOR_SERVICE_URL, ACRONOUS_INTERNAL_SECRET, ACRONOUS_SYNC_SECRET
docker compose up -d --build
```

## Working Edit Examples
- "change this animated suit to realistic cloth" (geometry-preserving fabric transfer)
- "replace the dress with a formal suit" (aspect-preserving SD garment inpaint)
- "change the background to a beach sunset"
- "make this look like an oil painting"
- "change the shirt to blue"
- "remove the person in the background"
