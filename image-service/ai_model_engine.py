"""Latest open-source CPU image model engine for Acronous image-service ONLY.

Self-hosted on the Contabo VPS (Ubuntu 24.04 / AMD EPYC / 24GB RAM, CPU-only).
GENERAL POLICY: zero external/rate-limited model *services*. Model weights are
downloaded once from open-source Hugging Face repos into a persistent VPS
volume and then run locally via `stable-diffusion.cpp` (`sd-cli`).

Default model (as of Dec 2026):
  Tongyi-MAI/Z-Image-Turbo (Alibaba, Apache 2.0, 6.2B distilled DiT, 8 steps)
  - GGUF Q4_K: leejet/Z-Image-Turbo-GGUF/z_image_turbo-Q4_K.gguf (~3.86 GB, ~7.3 GB RAM)
  - Text encoder: unsloth/Qwen3-4B-Instruct-2507-GGUF/Qwen3-4B-Instruct-2507-Q4_K_M.gguf
  - VAE: Comfy-Org/z_image_turbo split_files/vae/ae.safetensors

Registry also tracks upcoming/optional Apache 2.0 models (FLUX.2 Klein 4B,
ERNIE-Image Turbo) and accepts a runtime JSON spec override so newer models can
be enabled without touching the brain or LLM stack.
"""
from __future__ import annotations

import json
import logging
import os
import random
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("acronous.image_model")

# Model registry — open-source, self-hosted, CPU-feasible on 24GB RAM.
# Update here (or via IMAGE_AI_MODEL_SPEC) as newer open models land.
MODEL_REGISTRY: Dict[str, Dict[str, Any]] = {
    "z-image-turbo": {
        "name": "Z-Image Turbo",
        "org": "Tongyi-MAI / Alibaba",
        "license": "apache-2.0",
        "params": "6.2B distilled DiT",
        "steps": 8,
        "min_ram_gb": 8,
        "files": [
            ("leejet/Z-Image-Turbo-GGUF", "z_image_turbo-Q4_K.gguf"),
            ("unsloth/Qwen3-4B-Instruct-2507-GGUF", "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"),
            ("Comfy-Org/z_image_turbo", "split_files/vae/ae.safetensors"),
        ],
        "cli": ["--diffusion-model", "{diffusion}", "--llm", "{llm}", "--vae", "{vae}"],
    },
    "flux2-klein": {
        "name": "FLUX.2 Klein 4B",
        "org": "Black Forest Labs",
        "license": "apache-2.0",
        "params": "4B rectified flow (generation + editing)",
        "steps": 4,
        "min_ram_gb": 8,
        "files": [
            ("black-forest-labs/FLUX.2-klein-4B-GGUF", "flux2-klein-4b-Q4_K.gguf"),
            ("unsloth/Qwen3-4B-Instruct-2507-GGUF", "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"),
            ("black-forest-labs/FLUX.1-schnell", "ae.safetensors"),
        ],
        "cli": ["--diffusion-model", "{diffusion}", "--llm", "{llm}", "--vae", "{vae}"],
    },
    "ernie-image-turbo": {
        "name": "ERNIE-Image Turbo",
        "org": "Baidu",
        "license": "apache-2.0",
        "params": "distilled turbo (strong text-in-image)",
        "steps": 8,
        "min_ram_gb": 8,
        "files": [
            ("baidu/ERNIE-Image-Turbo-GGUF", "ernie-image-turbo-Q4_K.gguf"),
            ("unsloth/Qwen3-4B-Instruct-2507-GGUF", "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"),
            ("black-forest-labs/FLUX.1-schnell", "ae.safetensors"),
        ],
        "cli": ["--diffusion-model", "{diffusion}", "--llm", "{llm}", "--vae", "{vae}"],
    },
}

_LOCK = threading.Lock()


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _models_dir() -> Path:
    path = Path(os.getenv("IMAGE_AI_MODELS_DIR", "/app/models")).resolve()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return path


def _spec() -> Dict[str, Any]:
    name = (os.getenv("IMAGE_AI_MODEL", "z-image-turbo") or "z-image-turbo").strip()
    spec = dict(MODEL_REGISTRY.get(name, MODEL_REGISTRY["z-image-turbo"]))
    override = os.getenv("IMAGE_AI_MODEL_SPEC", "").strip()
    if override:
        try:
            upd = json.loads(override)
            if isinstance(upd, dict):
                spec.update(upd)
        except Exception as exc:
            logger.warning("invalid IMAGE_AI_MODEL_SPEC: %s", exc)
    return spec


def _sd_cli() -> str:
    for candidate in (os.getenv("IMAGE_AI_SDCLI", ""), "sd-cli", "/usr/local/bin/sd-cli"):
        if candidate and shutil.which(candidate):
            return shutil.which(candidate) or candidate
    return ""


def _backend_env() -> Dict[str, str]:
    """stable-diffusion.cpp loads the CPU ggml backend via GGML_BACKEND_PATH."""
    env = os.environ.copy()
    if env.get("GGML_BACKEND_PATH"):
        return env
    explicit = os.getenv("IMAGE_AI_BACKEND_LIB", "").strip()
    candidates = [explicit] if explicit else [
        "/usr/local/lib/libggml-cpu-zen4.so",
        "/usr/local/lib/libggml-cpu-haswell.so",
        "/usr/local/lib/libggml-cpu-skylakex.so",
        "/usr/local/lib/libggml-cpu-sse42.so",
        "/usr/local/lib/libggml-cpu-x64.so",
    ]
    for path in candidates:
        if path and Path(path).is_file():
            env["GGML_BACKEND_PATH"] = path
            break
    return env


def _download_file(repo: str, filename: str, dest: Path) -> bool:
    if dest.exists() and dest.stat().st_size > 1024:
        return True
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://huggingface.co/{repo}/resolve/main/{filename}?download=true"
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        import requests
        with requests.get(url, stream=True, timeout=(15, 120)) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
        tmp.replace(dest)
        logger.info("downloaded %s/%s (%d bytes)", repo, filename, dest.stat().st_size)
        return True
    except Exception as exc:
        logger.warning("model download failed %s/%s: %s", repo, filename, exc)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def ensure_model(spec: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Download missing open weights once to the persistent VPS volume."""
    spec = spec or _spec()
    root = _models_dir()
    local: List[Path] = []
    # Guard fixed VPS storage: require >= 30GB free and cap model dir at 14GB.
    try:
        free_gb = shutil.disk_usage(root).free / (1024 ** 3)
        if free_gb < 30:
            return {"ready": False, "reason": "low_vps_disk"}
    except Exception:
        pass
    try:
        used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) / (1024 ** 3)
        if used > 14:
            return {"ready": False, "reason": "model_quota_exceeded"}
    except Exception:
        pass
    files = spec.get("files") or []
    if not files or not _sd_cli():
        return {"ready": False, "reason": "no_binary_or_spec"}
    for repo, filename in files:
        target = root / Path(filename).name
        if not _download_file(repo, filename, target):
            return {"ready": False, "reason": "download_failed", "file": filename}
        local.append(target)
    return {"ready": True, "paths": [str(p) for p in local]}


def status() -> Dict[str, Any]:
    spec = _spec()
    root = _models_dir()
    files = spec.get("files") or []
    present = all((root / Path(f).name).exists() for _, f in files)
    binary = _sd_cli()
    return {
        "enabled": _env_flag("IMAGE_AI_MODEL_ENABLED", True),
        "backend": "stable-diffusion.cpp",
        "binary": bool(binary),
        "model": spec.get("name"),
        "license": spec.get("license"),
        "params": spec.get("params"),
        "steps": int(os.getenv("IMAGE_AI_STEPS", str(spec.get("steps", 8)))),
        "weights_present": present,
        "ready": bool(binary and present and _env_flag("IMAGE_AI_MODEL_ENABLED", True)),
        "models_dir": str(root),
        "registry": list(MODEL_REGISTRY.keys()),
        "fallback": "sd-turbo / procedural_scene_engine",
    }


def generate(
    prompt: str,
    width: int = 512,
    height: int = 512,
    steps: Optional[int] = None,
    seed: Optional[int] = None,
    init_image: Optional[Any] = None,
) -> Optional[Any]:
    """Generate a PIL image locally with the open model; None on any failure.

    Callers always keep their existing fallback path, so a slow/absent model
    never breaks image generation. Bounded by IMAGE_AI_TIMEOUT_S and RAM cap.
    """
    if not _env_flag("IMAGE_AI_MODEL_ENABLED", True):
        return None
    cli = _sd_cli()
    if not cli:
        return None
    st = status()
    if not st["ready"]:
        prepared = ensure_model()
        if not prepared.get("ready"):
            logger.info("open image model not ready: %s", prepared.get("reason"))
            return None
    spec = _spec()
    root = _models_dir()
    paths = [root / Path(f).name for _, f in (spec.get("files") or [])]
    if len(paths) < 3:
        return None
    diffusion, llm, vae = paths[0], paths[1], paths[2]
    max_res = max(256, min(768, int(os.getenv("IMAGE_AI_MAX_RES", "384"))))
    w = max(256, min(max_res, int(width)))
    h = max(256, min(max_res, int(height)))
    # CPU reality: 384x384 / 4 steps keeps a 4-core EPYC generation ~5-7 min.
    n_steps = int(steps or st["steps"])
    timeout = float(os.getenv("IMAGE_AI_TIMEOUT_S", "900"))
    prompt = (prompt or "").strip()[:2000]
    if not prompt:
        return None

    with _LOCK:  # one CPU-bound generation at a time on this small box
        with tempfile.TemporaryDirectory(prefix="acronous-sd-") as td:
            out = Path(td) / "out.png"
            cmd = [cli] + [
                x.format(diffusion=str(diffusion), llm=str(llm), vae=str(vae))
                for x in (spec.get("cli") or [])
            ]
            cmd += [
                "-p", prompt,
                "--cfg-scale", "1.0",
                "--steps", str(n_steps),
                "-W", str(w), "-H", str(h),
                "--offload-to-cpu", "--mmap",
                "-o", str(out),
            ]
            if seed is not None:
                cmd += ["-s", str(int(seed))]
            elif os.getenv("IMAGE_AI_FIXED_SEED", ""):
                cmd += ["-s", str(int(os.getenv("IMAGE_AI_FIXED_SEED", "42")))]
            if init_image is not None:
                try:
                    init_path = Path(td) / "init.png"
                    init_image.convert("RGB").save(init_path)
                    cmd += ["-i", str(init_path)]
                except Exception:
                    pass
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=timeout,
                    check=False, env=_backend_env(),
                )
                if proc.returncode != 0 or not out.exists():
                    logger.warning("sd-cli failed rc=%s: %s",
                                   proc.returncode, (proc.stderr or "")[-500:])
                    return None
                from PIL import Image
                with Image.open(out) as im:
                    return im.convert("RGB").copy()
            except Exception as exc:
                logger.warning("open image model generation failed: %s", exc)
                return None


__all__ = ["MODEL_REGISTRY", "status", "ensure_model", "generate"]
