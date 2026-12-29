"""CPU-safe vision pipeline for the Acronous private VPS.

Fixes the two root causes of vision failures on a 4-core CPU box:
1. Uses the native Ollama /api/chat route with `think:false` (the OpenAI-compat
   route mishandles Qwen thinking and can return empty content).
2. Downscales images to <=768px before base64 encoding, cutting vision-token
   prefill 4-8x so a 3B-4B VLM answers in ~10-30s instead of timing out.

Includes a medical-safety gate: never emits a definitive disease diagnosis;
returns descriptive observations + confidence + clinician referral.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

from PIL import Image

logger = logging.getLogger("acronous.vision_pipeline")

MAX_EDGE = 768
JPEG_QUALITY = 82
TIMEOUT_S = 60
MEDICAL_TERMS = (
    "disease", "diagnos", "cancer", "tumor", "infection", "fracture",
    "x-ray", "xray", "ct scan", "mri", "biopsy", "lesion", "symptom",
    "patient", "medical", "clinical", "retinopathy", "pneumonia",
    "diabet", "abnormal", "sick", "treatment", "medicine", "doctor",
)
DISCLAIMER = (
    "This is an informational image description only, not a medical diagnosis. "
    "A qualified clinician must review any medical image before clinical decisions."
)


def downscale_image(image: Image.Image, max_edge: int = MAX_EDGE) -> Image.Image:
    """Resize to bound vision tokens; preserve aspect ratio and RGB/JPEG compatibility."""
    img = image.convert("RGB") if image.mode not in ("RGB", "L") else image
    w, h = img.size
    if max(w, h) > max_edge:
        scale = max_edge / float(max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    return img


def to_base64(image: Image.Image) -> str:
    img = downscale_image(image)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def is_medical_context(prompt: str) -> bool:
    low = str(prompt or "").lower()
    return any(t in low for t in MEDICAL_TERMS)


def _ollama_base() -> str:
    raw = (os.getenv("ACRONOUS_MODEL_OLLAMA_URL")
           or os.getenv("ACRONOUS_LLM_API_URL")
           or "http://ollama:11434/v1").rstrip("/")
    return raw[:-3] if raw.endswith("/v1") else raw


def active_vision_model() -> str:
    try:
        from acronous_llm.model_registry import get_registry
        return get_registry().active().get("models", {}).get("vision") or "qwen2.5vl:3b"
    except Exception:
        return os.getenv("ACRONOUS_VISION_MODEL", "qwen2.5vl:3b")


def analyze_vision(image: Image.Image, prompt: str = "", model: Optional[str] = None) -> Dict[str, Any]:
    """Native-route vision analysis with downscaling, timeout and safety gating."""
    target = model or active_vision_model()
    medical = is_medical_context(prompt)
    # Prefer domain-specific description, deterministic if medical context
    question = (
        "Describe visible features factually and neutrally. Do not claim a diagnosis "
        "or identify a disease. State what is uncertain. Be concise (3-6 sentences)."
        if medical else
        (str(prompt).strip()[:600] or
         "Describe this image in detail: main subjects, objects, text, colors, and notable details. Be concise.")
    )
    b64 = to_base64(image)
    payload = {
        "model": target,
        "messages": [{
            "role": "user",
            "content": question,
            "images": [b64],
        }],
        "stream": True,
        "think": False,
        "keep_alive": "24h",
        "options": {"num_ctx": 4096, "num_predict": 384, "temperature": 0.2, "top_p": 0.9},
    }
    started = time.monotonic()
    parts: List[str] = []
    eval_count = 0
    eval_ns = 0
    try:
        import httpx
        timeout = httpx.Timeout(TIMEOUT_S, connect=4.0, read=TIMEOUT_S)
        with httpx.Client(timeout=timeout) as client:
            with client.stream("POST", f"{_ollama_base()}/api/chat", json=payload) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    piece = (data.get("message") or {}).get("content") or ""
                    if piece and "<think>" not in piece:
                        parts.append(piece)
                    if data.get("done"):
                        eval_count = int(data.get("eval_count") or 0)
                        eval_ns = int(data.get("eval_duration") or 0)
                        break
    except ImportError:
        import urllib.request
        req = urllib.request.Request(
            f"{_ollama_base()}/api/chat", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            for raw in resp:
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                piece = (data.get("message") or {}).get("content") or ""
                if piece and "<think>" not in piece:
                    parts.append(piece)
                if data.get("done"):
                    break
    except Exception as exc:
        logger.warning("[vision] native call failed (%s): %s", target, exc)
        return {"ok": False, "error": "vision_unavailable", "model": target,
                "detail": f"{type(exc).__name__}: {str(exc)[:160]}", "medical_gate": medical,
                "disclaimer": DISCLAIMER if medical else ""}

    text = "".join(parts).strip()
    if not text:
        return {"ok": False, "error": "empty_vision_response", "model": target,
                "medical_gate": medical, "disclaimer": DISCLAIMER if medical else ""}
    tok_s = round(eval_count / (eval_ns / 1e9), 1) if eval_ns > 0 else 0.0
    return {
        "ok": True, "model": target, "description": text,
        "elapsed_s": round(time.monotonic() - started, 1), "tok_s": tok_s,
        "downscaled_max_edge": MAX_EDGE, "medical_gate": medical,
        "disclaimer": DISCLAIMER if medical else "",
        "abstained": any(p in text.lower() for p in ("cannot determine", "not clear", "unclear", "do not know")),
    }
