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

MAX_EDGE = 384          # deep VLM downscale (vision-token prefill dominates CPU latency)
JPEG_QUALITY = 80
TIMEOUT_S = 300         # deep VLM is async-only on 4-core CPU (measured ~225s/image)
FAST_EDGE = 512         # deterministic fast path (color/shape/OCR + text LLM synthesis)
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
        return get_registry().active().get("models", {}).get("vision") or "qwen3-vl:2b-instruct"
    except Exception:
        return os.getenv("ACRONOUS_VISION_MODEL", "qwen3-vl:2b-instruct")


def fast_features(image: Image.Image) -> Dict[str, Any]:
    """Deterministic CPU image features in <1s (no VLM, no GPU)."""
    from collections import Counter
    try:
        small = image.convert("RGB")
        small.load()
    except Exception:
        return {"size": list(getattr(image, "size", (0, 0))), "aspect": 0,
                "dominant_colors": [], "ocr_text": "", "detail_pct": 0,
                "summary": "Image could not be decoded reliably; no visual features available."}
    w, h = small.size
    if max(w, h) > FAST_EDGE:
        scale = FAST_EDGE / float(max(w, h))
        small = small.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    # Quantized dominant colors
    q = small.quantize(colors=8).convert("RGB")
    counts = Counter(q.getdata())
    total = sum(counts.values()) or 1
    colors = []
    for (r, g, b), c in counts.most_common(5):
        pct = round(100 * c / total, 1)
        if pct < 3:
            continue
        # simple color name heuristic
        mx, mn = max(r, g, b), min(r, g, b)
        if mx - mn < 35:
            name = "white/gray" if mx > 190 else "black/dark"
        elif r >= g and r >= b:
            name = "red/pink" if r - max(g, b) > 60 else "brown/orange"
        elif b >= r and b >= g:
            name = "blue/purple"
        else:
            name = "green/yellow"
        colors.append({"name": name, "rgb": [r, g, b], "pct": pct})
    # OCR (optional; graceful if tesseract/easyocr absent)
    ocr_text = ""
    try:
        import pytesseract
        ocr_text = pytesseract.image_to_string(small).strip()[:600]
    except Exception:
        pass
    if not ocr_text:
        try:
            import easyocr
            reader = easyocr.Reader(["en"], gpu=False)
            ocr_text = " ".join(r[1] for r in reader.readtext(__import__("numpy").array(small)))[:600]
        except Exception:
            pass
    # Simple edge/detail density (high contrast variation ~ chart/text/detail indicator)
    gray = small.convert("L")
    edges = gray.filter(__import__("PIL.ImageFilter", fromlist=["FIND_EDGES"]).FIND_EDGES)
    hist = edges.histogram()
    detail_pct = round(100 * sum(hist[40:]) / max(1, sum(hist)), 1)
    color_str = ", ".join("{} {}%".format(c["name"], c["pct"]) for c in colors) or "none"
    return {
        "size": list(image.size), "aspect": round(w / max(1, h), 2),
        "dominant_colors": colors, "ocr_text": ocr_text,
        "detail_pct": detail_pct,
        "summary": (
            f"Image {w}x{h} (aspect {round(w/max(1,h),2)}). "
            f"Dominant colors: {color_str}. "
            f"Detail/edge density: {detail_pct}%. "
            f"OCR text: {ocr_text[:300] if ocr_text else 'none detected'}."
        ),
    }


def fast_synthesize(features: Dict[str, Any], prompt: str, medical: bool) -> Dict[str, Any]:
    """Let the fast 2B/4B text LLM answer from deterministic features (no VLM)."""
    disclaimer = DISCLAIMER if medical else ""
    instruction = (
        "Answer the user's question using ONLY the factual image features below. "
        "Never claim to see details that are not in the features. Say 'I cannot determine that from the available features' "
        "if the features are insufficient, especially for medical questions. Be concise (2-5 sentences)."
    )
    q = f"{instruction}\n\nUser question: {prompt or 'Describe this image.'}\n\nImage features:\n{features['summary']}"
    try:
        from acronous_llm.core.llm import LocalLLM
        from acronous_llm.config import AcronousConfig
        answer = LocalLLM(AcronousConfig()).generate(q, task="chat")
    except Exception as exc:
        logger.debug("[vision] fast synthesis failed: %s", exc)
        answer = ""
    if not answer:
        answer = features["summary"]
    return {
        "ok": True, "mode": "fast", "description": answer,
        "features": features, "medical_gate": medical, "disclaimer": disclaimer,
        "abstained": "cannot determine" in answer.lower(),
    }


def analyze_vision(image: Image.Image, prompt: str = "", model: Optional[str] = None,
                   mode: str = "fast") -> Dict[str, Any]:
    """Vision analysis: fast deterministic path (default) or async deep VLM path."""
    medical = is_medical_context(prompt)
    if mode == "fast":
        return fast_synthesize(fast_features(image), prompt, medical)
    target = model or active_vision_model()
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
        "options": {"num_ctx": 2048, "num_predict": 160, "temperature": 0.2, "top_p": 0.9},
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
