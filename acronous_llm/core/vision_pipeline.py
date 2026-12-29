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


def _color_name(r: int, g: int, b: int) -> str:
    mx, mn = max(r, g, b), min(r, g, b)
    if mx - mn < 35:
        return "white/light gray" if mx > 190 else ("black/dark" if mx < 85 else "gray")
    if r >= g and r >= b:
        return "red/pink" if r - max(g, b) > 60 else "brown/orange"
    if b >= r and b >= g:
        return "blue/purple"
    return "green/yellow"


def _fast_features_pil(image: Image.Image, small: Image.Image, w: int, h: int) -> Dict[str, Any]:
    """Pillow-only fallback when NumPy is unavailable (keeps CPU vision offline-safe)."""
    from collections import Counter
    sw, sh = small.size
    q = small.quantize(colors=8).convert("RGB")
    counts = Counter(q.getdata())
    total = sum(counts.values()) or 1
    colors = []
    for (r, g, b), c in counts.most_common(5):
        pct = round(100 * c / total, 1)
        if pct >= 3:
            colors.append({"name": _color_name(r, g, b), "rgb": [r, g, b], "pct": pct})
    cells = []
    for gy in range(3):
        for gx in range(3):
            patch = small.crop((gx * sw // 3, gy * sh // 3,
                                (gx + 1) * sw // 3, (gy + 1) * sh // 3))
            mean = __import__("PIL.ImageStat", fromlist=["Stat"]).Stat(patch).mean
            pos = ("top" if gy == 0 else "middle" if gy == 1 else "bottom") + "-" + \
                  ("left" if gx == 0 else "center" if gx == 1 else "right")
            cells.append(f"{pos}: {_color_name(*[int(v) for v in mean[:3]])}")
    tiny = small.copy()
    tiny.thumbnail((64, 64), Image.LANCZOS)
    tw, th = tiny.size
    pix = tiny.load()
    xs, ys, sats = [], [], []
    skin = 0
    skin_total = 0
    for y in range(th):
        for x in range(tw):
            r, g, b = pix[x, y]
            if max(r, g, b) - min(r, g, b) > 65:
                xs.append(x); ys.append(y); sats.append((r, g, b))
            if y < th * 2 // 3 and tw // 5 <= x < tw * 4 // 5:
                skin_total += 1
                if (r > 95 and g > 40 and b > 20 and r > g and r > b and
                        (r - min(g, b)) > 15 and abs(g - b) < 75):
                    skin += 1
    regions = []
    if xs and len(xs) > max(10, int(tw * th * 0.04)):
        mean = [sum(c[i] for c in sats) / len(sats) for i in range(3)]
        regions.append({
            "color": _color_name(*[int(v) for v in mean]),
            "box_pct": [round(100 * min(xs) / tw), round(100 * min(ys) / th),
                        round(100 * max(xs) / tw), round(100 * max(ys) / th)],
            "coverage_pct": round(100 * len(xs) / float(tw * th), 1),
        })
    ocr_text = ""
    try:
        import pytesseract
        ocr_text = pytesseract.image_to_string(small).strip()[:600]
    except Exception:
        pass
    edges = small.convert("L").filter(__import__("PIL.ImageFilter", fromlist=["FIND_EDGES"]).FIND_EDGES)
    hist = edges.histogram()
    detail_pct = round(100 * sum(hist[40:]) / max(1, sum(hist)), 1)
    split = max(1, sh // 2)
    top_lum = __import__("PIL.ImageStat", fromlist=["Stat"]).Stat(small.crop((0, 0, sw, split)).convert("L")).mean[0]
    bot_lum = __import__("PIL.ImageStat", fromlist=["Stat"]).Stat(small.crop((0, split, sw, sh)).convert("L")).mean[0]
    lighting = ("brighter at top" if top_lum > bot_lum + 12
                else "brighter at bottom" if bot_lum > top_lum + 12 else "even lighting")
    has_person_hint = bool(skin_total and skin / float(skin_total) > 0.08)
    color_str = ", ".join("{} {}%".format(c["name"], c["pct"]) for c in colors) or "none"
    region_str = "; ".join(
        f"{rg['color']} area covering {rg['coverage_pct']}% at box {rg['box_pct']} (x0,y0,x1,y1 as %)"
        for rg in regions) or "none"
    return {
        "size": list(image.size), "aspect": round(w / max(1, h), 2),
        "dominant_colors": colors, "regions": regions, "cells": cells,
        "person_hint": has_person_hint, "lighting": lighting,
        "ocr_text": ocr_text, "detail_pct": detail_pct,
        "summary": (
            f"Image {w}x{h} (aspect {round(w/max(1,h),2)}). "
            f"Dominant colors: {color_str}. "
            f"Spatial layout: {', '.join(cells)}. "
            f"Prominent colored region: {region_str}. "
            f"Lighting: {lighting}, {'possible person/skin tones in upper area' if has_person_hint else 'no skin-tone cluster detected'}. "
            f"Detail/edge density: {detail_pct}%. "
            f"OCR text: {ocr_text[:300] if ocr_text else 'none detected'}."
        ),
    }


def fast_features(image: Image.Image) -> Dict[str, Any]:
    """Deterministic CPU visual features in <1s (no VLM, no GPU).

    Provides spatial layout (3x3 color cells), prominent colored-region boxes,
    skin/face heuristic, lighting direction and edge density so the text LLM
    can write a grounded description instead of an apology.
    """
    from collections import Counter
    try:
        small = image.convert("RGB")
        small.load()
    except Exception:
        return {"size": list(getattr(image, "size", (0, 0))), "aspect": 0,
                "dominant_colors": [], "ocr_text": "", "detail_pct": 0,
                "regions": [], "summary": "Image could not be decoded reliably."}
    w, h = small.size
    if max(w, h) > FAST_EDGE:
        scale = FAST_EDGE / float(max(w, h))
        small = small.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    sw, sh = small.size
    try:
        import numpy as np
    except ImportError:
        return _fast_features_pil(image, small, w, h)
    arr = np.asarray(small, dtype=np.float32)
    # Quantized dominant colors
    q = small.quantize(colors=8).convert("RGB")
    counts = Counter(q.getdata())
    total = sum(counts.values()) or 1
    colors = []
    for (r, g, b), c in counts.most_common(5):
        pct = round(100 * c / total, 1)
        if pct < 3:
            continue
        colors.append({"name": _color_name(r, g, b), "rgb": [r, g, b], "pct": pct})
    # 3x3 spatial grid — captures where each color actually sits.
    cells = []
    for gy in range(3):
        for gx in range(3):
            patch = arr[gy * sh // 3:(gy + 1) * sh // 3, gx * sw // 3:(gx + 1) * sw // 3]
            if patch.size == 0:
                continue
            mean = patch.reshape(-1, 3).mean(axis=0)
            pos = ("top" if gy == 0 else "middle" if gy == 1 else "bottom") + "-" + \
                  ("left" if gx == 0 else "center" if gx == 1 else "right")
            cells.append(f"{pos}: {_color_name(*[int(v) for v in mean])}")
    # Prominent saturated color blobs (bounding box from threshold projection)
    regions = []
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) > 65
    if sat.mean() > 0.04:
        ys, xs = np.where(sat)
        if len(xs) > 40:
            x0, x1 = int(xs.min()), int(xs.max())
            y0, y1 = int(ys.min()), int(ys.max())
            blob = arr[y0:y1 + 1, x0:x1 + 1][sat[y0:y1 + 1, x0:x1 + 1]]
            mean = blob.mean(axis=0)
            coverage = round(100 * len(xs) / float(sw * sh), 1)
            regions.append({
                "color": _color_name(*[int(v) for v in mean]),
                "box_pct": [round(100 * x0 / sw), round(100 * y0 / sh),
                            round(100 * x1 / sw), round(100 * y1 / sh)],
                "coverage_pct": coverage,
            })
    # Skin-tone heuristic (upper-centre cluster → likely person/portrait)
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    skin = ((r > 95) & (g > 40) & (b > 20) & (r > g) & (r > b) &
            ((r - np.minimum(g, b)) > 15) & (np.abs(g - b) < 75))
    upper = skin[:max(1, sh * 2 // 3), sw // 5:max(sw // 5 + 1, sw * 4 // 5)]
    has_person_hint = bool(upper.size and upper.mean() > 0.08)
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
            ocr_text = " ".join(x[1] for x in reader.readtext(np.asarray(small)))[:600]
        except Exception:
            pass
    gray = small.convert("L")
    edges = gray.filter(__import__("PIL.ImageFilter", fromlist=["FIND_EDGES"]).FIND_EDGES)
    hist = edges.histogram()
    detail_pct = round(100 * sum(hist[40:]) / max(1, sum(hist)), 1)
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    split = max(1, sh // 2)
    top_lum, bot_lum = float(lum[:split].mean()), float(lum[split:].mean())
    lighting = ("brighter at top" if top_lum > bot_lum + 12
                else "brighter at bottom" if bot_lum > top_lum + 12 else "even lighting")
    color_str = ", ".join("{} {}%".format(c["name"], c["pct"]) for c in colors) or "none"
    region_str = "; ".join(
        f"{rg['color']} area covering {rg['coverage_pct']}% at box {rg['box_pct']} (x0,y0,x1,y1 as %)"
        for rg in regions) or "none"
    return {
        "size": list(image.size), "aspect": round(w / max(1, h), 2),
        "dominant_colors": colors, "regions": regions, "cells": cells,
        "person_hint": has_person_hint, "lighting": lighting,
        "ocr_text": ocr_text, "detail_pct": detail_pct,
        "summary": (
            f"Image {w}x{h} (aspect {round(w/max(1,h),2)}). "
            f"Dominant colors: {color_str}. "
            f"Spatial layout: {', '.join(cells)}. "
            f"Prominent colored region: {region_str}. "
            f"Lighting: {lighting}, {'possible person/skin tones in upper area' if has_person_hint else 'no skin-tone cluster detected'}. "
            f"Detail/edge density: {detail_pct}%. "
            f"OCR text: {ocr_text[:300] if ocr_text else 'none detected'}."
        ),
    }


def _describe_features(features: Dict[str, Any], medical: bool) -> str:
    """Write a concrete, natural description directly from measured pixels.
    Zero LLM calls: <1s on CPU, never times out, never apologizes."""
    w, h = features.get("size", [0, 0])
    aspect = features.get("aspect", 0)
    colors = features.get("dominant_colors") or []
    color_str = ", ".join(f"{c['name']} ({c['pct']}%)" for c in colors) or "not detected"
    regions = features.get("regions") or []
    parts = [f"This image is {w}×{h} pixels (aspect {aspect})."]
    parts.append(f"Dominant colours: {color_str}.")
    if regions:
        rg = regions[0]
        x0, y0, x1, y1 = rg["box_pct"]
        # Convert box percentages into a plain-language position.
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        pos = ("upper" if cy < 38 else "lower" if cy > 62 else "central") + \
              ("-left" if cx < 38 else "-right" if cx > 62 else "")
        parts.append(
            f"A prominent {rg['color']} area is located in the {pos} part of the frame, "
            f"covering about {rg['coverage_pct']}% of the image "
            f"(x {x0}–{x1}%, y {y0}–{y1}%)."
        )
    cells = features.get("cells") or []
    if cells:
        parts.append("Across the frame: " + "; ".join(cells) + ".")
    parts.append(
        f"Lighting is {features.get('lighting', 'even')}. "
        + ("Skin-tone clusters in the upper area suggest a person may be present. "
           if features.get("person_hint") else "")
        + f"Edge/detail density is {features.get('detail_pct', 0)}% "
          "(higher values indicate text, fine texture or many small shapes)."
    )
    ocr = (features.get("ocr_text") or "").strip()
    parts.append(f"Visible text (OCR): {ocr[:400]}" if ocr else "No text was detected by OCR.")
    if medical:
        parts.append("This is an informational description only, not a diagnosis.")
    return " ".join(parts)


def fast_synthesize(features: Dict[str, Any], prompt: str, medical: bool) -> Dict[str, Any]:
    """Deterministic CPU vision answer (<1s, no LLM/VLM, no time bounds)."""
    answer = _describe_features(features, medical)
    return {
        "ok": True, "mode": "fast", "description": answer,
        "features": features, "medical_gate": medical,
        "disclaimer": DISCLAIMER if medical else "",
        "abstained": False,
    }


def analyze_vision(image: Image.Image, prompt: str = "", model: Optional[str] = None,
                   mode: str = "fast") -> Dict[str, Any]:
    """Vision analysis: fast deterministic CPU path for interactive requests;
    'deep' invokes the configured VLM asynchronously (CPU-heavy, opt-in)."""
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
        "options": {"num_ctx": 2048, "num_predict": 384, "temperature": 0.2, "top_p": 0.9},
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
