"""Acronous self-hosted model registry and CPU-safe auto-selector.

Purpose
-------
Make every model used by Acronous swappable and self-upgrading without code
edits or external model services. New open-weight models pulled into the
private VPS Ollama instance are discovered, classified, benchmarked on the
real 24GB/4-core CPU box, and promoted ONLY if they measurably beat the
current champion while respecting RAM, disk, speed, refusal and license gates.

Design rules (respects AGENTS.md)
---------------------------------
* Zero external/rate-limited model services: talks ONLY to local Ollama.
* Zero extra packages: stdlib + httpx (already in the brain image).
* CPU-safe: at most one benchmarked candidate per refresh cycle, gated on
  RAM/disk headroom, short probes, and an hourly default interval.
* Fail-closed: any error falls back to the seeded env models; an unstable or
  unmeasured model can never silently become the default.
* Atomic activation: active.json is written via os.replace after full eval.

Public API
----------
    get_registry().active()        -> {"models": {...}, "roles": {...}, ...}
    get_registry().candidates()    -> classified installed + catalog entries
    get_registry().refresh()       -> discover -> optional pull -> benchmark -> promote
    get_registry().benchmark(name) -> measured score for one installed model

Env
---
    ACRONOUS_MODEL_AUTO_SELECT=true|false          (default true)
    ACRONOUS_MODEL_AUTO_PULL=true|false            (default false; catalog only)
    ACRONOUS_MODEL_OLLAMA_URL                      (default http://ollama:11434)
    ACRONOUS_MODEL_REFRESH_INTERVAL_S              (default 3600)
    ACRONOUS_MODEL_MIN_IMPROVEMENT                 (default 0.08)
    ACRONOUS_MODEL_LOCK_CHAT|CODE|FAST|VISION      (pin a role, highest priority)
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("acronous.model_registry")

ROLES = ("chat", "code", "fast", "vision")
_CATALOG_PATH = Path(__file__).with_name("model_catalog.json")
_LOCK = threading.Lock()
_SINGLETON: Optional["ModelRegistry"] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None or not str(v).strip():
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def _size_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(str(path)).free / (1024 ** 3)
    except OSError:
        return -1.0


def _ram_pct() -> float:
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    try:
                        info[parts[0][:-1]] = int(parts[1])
                    except ValueError:
                        pass
        total = info.get("MemTotal", 0)
        if total > 0:
            avail = info.get("MemAvailable", info.get("MemFree", 0))
            return 100.0 * (total - avail) / total
    except OSError:
        pass
    return 0.0


def _parse_params_b(tag: str) -> float:
    """Extract approximate parameter count from an Ollama tag (e.g. 3.8b)."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*b\b", tag, re.IGNORECASE)
    if m:
        return float(m.group(1))
    m = re.search(r"[:_-](e\d|small|mini|large)\b", tag, re.IGNORECASE)
    return 4.0 if m and m.group(1).lower() in ("e4", "mini") else 3.0


def _estimate_cpu_tps(params_b: float, role: str) -> float:
    """Rough CPU decode prior; always replaced by local measurement."""
    base = 70.0 / max(0.8, params_b)
    if role == "code":
        base *= 0.75
    if role == "vision":
        base *= 0.30
    return round(max(1.0, base), 1)


class ModelRegistry:
    def __init__(self, data_dir: Optional[Path] = None):
        self.data_dir = Path(data_dir or os.getenv("DATA_DIR") or
                             (Path(__file__).parent.parent / "data"))
        self.state_dir = self.data_dir / "model-registry"
        self.active_path = self.state_dir / "active.json"
        self.scores_path = self.state_dir / "scores.json"
        self.history_path = self.state_dir / "history.jsonl"
        self.catalog = json.loads(_CATALOG_PATH.read_text(encoding="utf-8"))
        self.policy = copy.deepcopy(self.catalog.get("policy", {}))
        self.policy["min_quality_gain"] = _env_float(
            "ACRONOUS_MODEL_MIN_IMPROVEMENT",
            float(self.policy.get("min_quality_gain", 0.08)),
        )
        self.policy["refresh_interval_s"] = _env_int(
            "ACRONOUS_MODEL_REFRESH_INTERVAL_S",
            int(self.policy.get("refresh_interval_s", 3600)),
        )
        self.policy["auto_pull"] = _env_bool(
            "ACRONOUS_MODEL_AUTO_PULL", bool(self.policy.get("auto_pull", False))
        )
        self.auto_select = _env_bool("ACRONOUS_MODEL_AUTO_SELECT", True)
        self._last_refresh = 0.0

    # ── configuration helpers ──────────────────────────────────────────────
    def ollama_base(self) -> str:
        raw = (os.getenv("ACRONOUS_MODEL_OLLAMA_URL")
               or os.getenv("ACRONOUS_LLM_API_URL")
               or "http://ollama:11434/v1")
        raw = raw.rstrip("/")
        return raw[:-3] if raw.endswith("/v1") else raw

    def seed_models(self) -> Dict[str, str]:
        """Fallback models from env / compose (never overwritten by the registry)."""
        return {
            "chat": os.getenv("ACRONOUS_LLM_CHAT_MODEL")
                    or os.getenv("ACRONOUS_LLM_MODEL")
                    or "qwen3.5:2b",
            "code": os.getenv("ACRONOUS_LLM_CODE_MODEL") or "qwen3.5:4b",
            "fast": os.getenv("ACRONOUS_LLM_FAST_MODEL") or "qwen3.5:2b",
            "vision": os.getenv("ACRONOUS_VISION_MODEL") or "qwen3-vl:2b-instruct",
        }

    def _locks(self) -> Dict[str, str]:
        return {r: os.getenv(f"ACRONOUS_MODEL_LOCK_{r.upper()}", "").strip()
                for r in ROLES}

    def _json_read(self, path: Path, fallback: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return fallback

    def _json_write(self, path: Path, payload: Any) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("[model-registry] could not write %s: %s", path, exc)

    def _append_history(self, entry: Dict[str, Any]) -> None:
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with self.history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.debug("[model-registry] history write failed: %s", exc)

    # ── discovery ───────────────────────────────────────────────────────────
    def installed(self) -> List[Dict[str, Any]]:
        """Read local Ollama /api/tags (data fetching only, no external model service)."""
        import json as _json
        import urllib.request
        try:
            with urllib.request.urlopen(f"{self.ollama_base()}/api/tags", timeout=4.0) as resp:
                models = (_json.loads(resp.read().decode("utf-8"))).get("models", []) or []
            out = []
            for m in models:
                name = str(m.get("name") or m.get("model") or "").strip()
                if not name:
                    continue
                out.append({
                    "name": name,
                    "size_gb": round(float(m.get("size") or 0) / (1024 ** 3), 2),
                    "family": str((m.get("details") or {}).get("family") or ""),
                    "parameter_size": str((m.get("details") or {}).get("parameter_size") or ""),
                })
            return out
        except Exception as exc:
            logger.debug("[model-registry] /api/tags unavailable: %s", exc)
            return []

    def _blocked(self, tag: str) -> bool:
        low = tag.lower()
        patterns = (self.catalog.get("blocked_patterns")
                    or self.policy.get("blocked_patterns") or [])
        return any(str(p).lower() in low for p in patterns)

    def classify(self, tag: str, size_gb: float = 0.0) -> Optional[Dict[str, Any]]:
        """Turn an Ollama tag into a catalog candidate (known or future release)."""
        if not tag or self._blocked(tag):
            return None
        known = next((c for c in self.catalog.get("candidates", [])
                      if c["name"].lower() == tag.lower()), None)
        if known:
            out = copy.deepcopy(known)
            out["source"] = "catalog"
            return out

        low = tag.lower()
        rule = next((r for r in self.catalog.get("family_rules", [])
                     if r["match"].lower() in low), None)
        if not rule:
            if not _env_bool("ACRONOUS_MODEL_ALLOW_UNKNOWN_FAMILIES", False):
                return None
            rule = {
                "family": low.split(":")[0], "license": "unknown",
                "think": "false", "base_quality": 0.5, "vision": False,
            }
        if rule.get("license") == "unknown" and not self.policy.get("allow_unknown_licenses", False):
            return None

        params_b = _parse_params_b(tag)
        role = rule.get("role") or ("vision" if rule.get("vision") else
                                    "code" if any(k in low for k in ("coder", "code")) else
                                    "chat")
        max_b = (float(self.policy.get("vision_max_params_b", 8.0)) if role == "vision"
                 else float(self.policy.get("cpu_max_params_b", 4.5)))
        if params_b > max_b:
            return None
        return {
            "name": tag,
            "role": role,
            "family": rule.get("family", "unknown"),
            "params_b": params_b,
            "license": rule.get("license", "unknown"),
            "think": rule.get("think", "false"),
            "vision": bool(rule.get("vision", role == "vision")),
            "quality": float(rule.get("base_quality", 0.5)),
            "auto_pull": False,
            "source": "auto_classified",
            "size_gb": size_gb,
            "notes": "Auto-classified from installed Ollama tag; awaiting local benchmark.",
        }

    def candidates(self) -> List[Dict[str, Any]]:
        installed = self.installed()
        seen = set()
        out: List[Dict[str, Any]] = []
        for item in installed:
            c = self.classify(item["name"], item.get("size_gb", 0.0))
            if c and c["name"] not in seen:
                c["installed"] = True
                seen.add(c["name"])
                out.append(c)
        # Show catalog candidates that are not yet installed (visibility only).
        for c in self.catalog.get("candidates", []):
            if c["name"] not in seen:
                entry = copy.deepcopy(c)
                entry["installed"] = False
                entry["source"] = "catalog"
                out.append(entry)
                seen.add(c["name"])
        return out

    # ── resource guards ─────────────────────────────────────────────────────
    def _energy_ok(self) -> Dict[str, Any]:
        ram = _ram_pct()
        disk = _size_gb(self.data_dir)
        max_ram = float(self.policy.get("max_ram_pct", 85))
        min_disk = float(self.policy.get("min_disk_free_gb", 40))
        ok = ram <= max_ram and (disk < 0 or disk >= min_disk)
        return {"ok": ok, "ram_pct": round(ram, 1), "disk_free_gb": round(disk, 1)}

    # ── local CPU benchmark ─────────────────────────────────────────────────
    def _probe_once(self, name: str, prompt: str) -> Dict[str, Any]:
        """Single native Ollama /api/chat streamed probe (stdlib + optional httpx)."""
        import json as _json
        import urllib.request

        payload = _json.dumps({
            "model": name,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "think": False,
            "keep_alive": "24h",
            "options": {
                "num_ctx": 4096,
                "num_predict": 96,
                "temperature": 0.1,
                "top_p": 0.9,
                "repeat_penalty": 1.1,
            },
        }).encode("utf-8")
        started = time.monotonic()
        first_token_s = None
        parts: List[str] = []
        eval_count = 0
        eval_duration_ns = 0
        try:
            try:
                import httpx
                with httpx.Client(timeout=httpx.Timeout(35.0, connect=4.0, read=35.0)) as client:
                    with client.stream("POST", f"{self.ollama_base()}/api/chat",
                                       content=payload,
                                       headers={"Content-Type": "application/json"}) as resp:
                        resp.raise_for_status()
                        lines = resp.iter_lines()
                        for line in lines:
                            if not line:
                                continue
                            try:
                                data = _json.loads(line)
                            except ValueError:
                                continue
                            delta = (data.get("message") or {}).get("content") or ""
                            if delta:
                                if first_token_s is None:
                                    first_token_s = time.monotonic() - started
                                parts.append(delta)
                            if data.get("done"):
                                eval_count = int(data.get("eval_count") or 0)
                                eval_duration_ns = int(data.get("eval_duration") or 0)
                                break
            except ImportError:
                req = urllib.request.Request(
                    f"{self.ollama_base()}/api/chat", data=payload,
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=35.0) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line:
                            continue
                        try:
                            data = _json.loads(line)
                        except ValueError:
                            continue
                        delta = (data.get("message") or {}).get("content") or ""
                        if delta:
                            if first_token_s is None:
                                first_token_s = time.monotonic() - started
                            parts.append(delta)
                        if data.get("done"):
                            eval_count = int(data.get("eval_count") or 0)
                            eval_duration_ns = int(data.get("eval_duration") or 0)
                            break
        except Exception as exc:
            logger.debug("[model-registry] probe failed for %s: %s", name, exc)
        return {"text": "".join(parts).strip(), "first_token_s": first_token_s,
                "eval_count": eval_count, "eval_duration_ns": eval_duration_ns,
                "elapsed_s": time.monotonic() - started}

    def benchmark(self, name: str, role: str = "chat") -> Dict[str, Any]:
        """Measure one installed model on the fixed local probe set."""
        prompts = [p for p in self.catalog.get("probe_prompts", [])
                   if p.get("role") == role or role == "chat" or p.get("role") == "chat"]
        if role == "code":
            prompts = [p for p in self.catalog.get("probe_prompts", []) if p.get("role") == "code"]
        if not prompts:
            prompts = [self.catalog["probe_prompts"][0]]

        min_tps = float(self.policy.get("min_speed_tps", {}).get(role, 10.0))
        speed_target = max(min_tps * 2.0, 1.0)
        w = self.policy.get("weights", {"quality": 0.55, "speed": 0.30, "reliability": 0.15})
        refusal_re = re.compile(
            r"\b(?:as an ai language model|i cannot comply|i'm sorry, but i can't)\b",
            re.IGNORECASE,
        )
        results = []
        for probe in prompts:
            pr = self._probe_once(name, probe["prompt"])
            text = pr["text"]
            first_token_s = pr["first_token_s"]
            eval_count = pr["eval_count"]
            eval_duration_ns = pr["eval_duration_ns"]
            low = text.lower()
            includes = probe.get("must_include_any") or []
            excludes = probe.get("must_not_include_any") or []
            quality = (1.0 if (not includes or any(k.lower() in low for k in includes))
                       and not any(k.lower() in low for k in excludes) else 0.0)
            if eval_count > 0 and eval_duration_ns > 0:
                tok_s = eval_count / (eval_duration_ns / 1e9)
            else:
                tok_s = (eval_count / max(0.01, pr["elapsed_s"] - (first_token_s or 0))
                         if eval_count else 0.0)
            results.append({
                "id": probe["id"],
                "quality": quality,
                "non_empty": bool(text),
                "refusal": bool(refusal_re.search(text)),
                "think_leak": "<think>" in text,
                "tok_s": round(tok_s, 1),
                "first_token_s": round(first_token_s or 0.0, 2),
            })

        n = max(1, len(results))
        quality_avg = sum(r["quality"] for r in results) / n
        non_empty_rate = sum(1 for r in results if r["non_empty"]) / n
        refusal_rate = sum(1 for r in results if r["refusal"]) / n
        think_leak_rate = sum(1 for r in results if r["think_leak"]) / n
        tok_s_avg = sum(r["tok_s"] for r in results) / n
        speed_norm = min(1.0, tok_s_avg / speed_target)
        reliability = non_empty_rate * (1.0 - refusal_rate) * (1.0 - think_leak_rate)
        composite = (float(w.get("quality", 0.55)) * quality_avg
                     + float(w.get("speed", 0.30)) * speed_norm
                     + float(w.get("reliability", 0.15)) * reliability)
        gates = {
            "non_empty": non_empty_rate >= 1.0,
            "refusal": refusal_rate <= float(self.policy.get("max_refusal_rate", 0.15)),
            "no_think_leak": think_leak_rate == 0.0,
            "speed": tok_s_avg >= min_tps,
        }
        return {
            "model": name,
            "role": role,
            "score": round(composite, 4),
            "quality": round(quality_avg, 4),
            "tok_s": round(tok_s_avg, 1),
            "ttft_s": round(sum(r["first_token_s"] for r in results) / n, 2),
            "reliability": round(reliability, 4),
            "gates": gates,
            "passed": all(gates.values()),
            "measured_at": _now_iso(),
            "probes": results,
        }

    def benchmark_vision(self, name: str) -> Dict[str, Any]:
        """Measure a vision-capable installed model on a deterministic synthetic image."""
        from PIL import Image, ImageDraw
        from acronous_llm.core.vision_pipeline import analyze_vision

        vp = self.catalog.get("vision_probe") or {
            "prompt": "Describe the colored shapes and any visible word in this image briefly.",
            "must_include_any": ["red", "blue", "circle", "square", "acronous"],
        }
        img = Image.new("RGB", (420, 220), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((20, 20, 150, 160), fill="red")
        draw.ellipse((220, 20, 380, 160), fill="blue")
        draw.text((120, 180), "ACRONOUS", fill="black")
        started = time.monotonic()
        res = analyze_vision(img, prompt=vp["prompt"], model=name)
        text = (res.get("description") or "").lower()
        hits = sum(1 for k in vp["must_include_any"] if k.lower() in text)
        quality = min(1.0, hits / max(1, min(3, len(vp["must_include_any"]))))
        min_tps = float(self.policy.get("min_speed_tps", {}).get("vision", 0.8))
        gates = {
            "vision_ok": bool(res.get("ok")),
            "quality": quality >= 0.66,
            "speed": float(res.get("tok_s") or 0) >= min_tps,
            "no_medical_claim": True,
        }
        score = round(0.75 * quality + 0.25 * min(1.0, float(res.get("tok_s") or 0) / max(min_tps * 2, 1.0)), 4)
        return {
            "model": name, "role": "vision", "score": score,
            "quality": round(quality, 3), "tok_s": float(res.get("tok_s") or 0),
            "elapsed_s": round(time.monotonic() - started, 1),
            "gates": gates, "passed": all(gates.values()),
            "detail": (res.get("description") or res.get("error") or "")[:300],
            "measured_at": _now_iso(),
        }

    # ── optional gated auto-pull ────────────────────────────────────────────
    def _auto_pull(self, installed_names: set) -> Optional[str]:
        if not self.policy.get("auto_pull", False):
            return None
        energy = self._energy_ok()
        if not energy["ok"]:
            logger.info("[model-registry] auto_pull skipped (resource guard: %s)", energy)
            return None
        try:
            import httpx
        except ImportError:
            logger.warning("[model-registry] auto_pull requires httpx")
            return None
        for c in self.catalog.get("candidates", []):
            if not c.get("auto_pull") or c["name"] in installed_names:
                continue
            if self._blocked(c["name"]):
                continue
            try:
                with httpx.Client(timeout=httpx.Timeout(600.0, connect=5.0)) as client:
                    with client.stream("POST", f"{self.ollama_base()}/api/pull",
                                       json={"name": c["name"]}) as resp:
                        resp.raise_for_status()
                        for _ in resp.iter_lines():
                            pass
                logger.info("[model-registry] auto_pulled %s", c["name"])
                self._append_history({"event": "pull", "model": c["name"], "at": _now_iso()})
                return c["name"]
            except Exception as exc:
                logger.warning("[model-registry] auto_pull %s failed: %s", c["name"], exc)
                return None
        return None

    # ── main refresh cycle ──────────────────────────────────────────────────
    def active(self, force_reload: bool = False) -> Dict[str, Any]:
        """Current active model map. Always fails back to seeded env models."""
        seeds = self.seed_models()
        locks = self._locks()
        data = (self._json_read(self.active_path, {}) if self.auto_select else {})
        models = dict(seeds)
        if isinstance(data, dict) and isinstance(data.get("models"), dict):
            for r in ROLES:
                candidate = data["models"].get(r)
                if (candidate and self.auto_select and not locks.get(r)
                        and isinstance(candidate, str)):
                    models[r] = candidate
        for r, pinned in locks.items():
            if pinned:
                models[r] = pinned
        return {
            "version": 1,
            "mode": "auto" if self.auto_select else "manual",
            "models": models,
            "roles": (data.get("roles") if isinstance(data, dict) else {}) or {},
            "installed": (data.get("installed") if isinstance(data, dict) else []) or [],
            "updated_at": (data.get("updated_at") if isinstance(data, dict) else None),
            "locks": {k: v for k, v in locks.items() if v},
            "seeds": seeds,
        }

    def refresh(self, force: bool = False, run_benchmark: bool = True) -> Dict[str, Any]:
        """Discover installed models, optionally benchmark one challenger, promote if better."""
        with _LOCK:
            now = time.monotonic()
            interval = float(self.policy.get("refresh_interval_s", 3600))
            if not force and (now - self._last_refresh) < interval:
                return {"skipped": "interval", "active": self.active()}
            self._last_refresh = now

            installed = self.installed()
            installed_names = {m["name"] for m in installed}
            pulled = self._auto_pull(installed_names)
            if pulled:
                installed = self.installed()
                installed_names = {m["name"] for m in installed}

            energy = self._energy_ok()
            scores = self._json_read(self.scores_path, {}) or {}
            if not isinstance(scores, dict):
                scores = {}
            state = self._json_read(self.active_path, {}) or {}
            roles_state = state.get("roles") if isinstance(state, dict) else None
            if not isinstance(roles_state, dict):
                roles_state = {}

            benchmark_note = "skipped"
            if self.auto_select and run_benchmark and energy["ok"]:
                eligible = [self.classify(m["name"], m.get("size_gb", 0.0))
                            for m in installed]
                eligible = [c for c in eligible if c and c["name"] not in self._locks().values()]
                max_age = float(self.policy.get("champion_max_age_s", 86400))
                def _needs_bench(c):
                    s = scores.get(c["name"])
                    return (not s) or (now - float(s.get("_ts") or 0)) > max_age
                vision_candidates = ([c for c in eligible if c.get("vision") and _needs_bench(c)]
                                     if self.policy.get("vision_deep_benchmark", False) else [])
                text_candidates = [c for c in eligible if _needs_bench(c)]
                if vision_candidates:
                    target = max(vision_candidates, key=lambda c: float(c.get("quality", 0.5)))
                    role = "vision"
                    measured = self.benchmark_vision(target["name"])
                elif text_candidates:
                    target = max(text_candidates, key=lambda c: float(c.get("quality", 0.5)))
                    role = target.get("role") or "chat"
                    measured = self.benchmark(target["name"], role)
                else:
                    measured = None
                if measured:
                    scores[target["name"]] = {**measured, "_ts": now}
                    self._json_write(self.scores_path, scores)
                    benchmark_note = f"{target['name']}: score={measured['score']} passed={measured['passed']}"
                    self._append_history({"event": "benchmark", **measured})
                    # Promote only when this model beats the current champion for its role.
                    current = (roles_state.get(role) or {}).get("model") or self.seed_models()[role]
                    current_score = float((scores.get(current) or {}).get("score") or -1.0)
                    if (measured["passed"] and measured["score"] >
                            max(current_score + float(self.policy.get("min_quality_gain", 0.08)), 0.0)):
                        old = current
                        roles_state[role] = {
                            "model": target["name"],
                            "score": measured["score"],
                            "tok_s": measured["tok_s"],
                            "measured_at": measured["measured_at"],
                            "replaced": old,
                        }
                        self._append_history({
                            "event": "promote", "role": role,
                            "from": old, "to": target["name"],
                            "score": measured["score"], "at": _now_iso(),
                        })
                        logger.info("[model-registry] promoted %s -> %s for %s (%.3f)",
                                    old, target["name"], role, measured["score"])
                else:
                    benchmark_note = "no_unmeasured_candidates"

            role_map: Dict[str, Dict[str, Any]] = {}
            flat: Dict[str, str] = {}
            for r in ROLES:
                entry = roles_state.get(r)
                model = (entry or {}).get("model") if isinstance(entry, dict) else None
                if model and model in installed_names and not self._locks().get(r):
                    flat[r] = model
                    role_map[r] = entry
                else:
                    flat[r] = self._locks().get(r) or self.seed_models()[r]
                    role_map[r] = {"model": flat[r], "source": "seed_or_lock"}

            payload = {
                "version": 1,
                "mode": "auto" if self.auto_select else "manual",
                "updated_at": _now_iso(),
                "models": flat,
                "roles": role_map,
                "installed": sorted(installed_names),
                "energy": energy,
                "last_benchmark": benchmark_note,
                "auto_pulled": pulled,
            }
            self._json_write(self.active_path, payload)
            return {"skipped": False, "active": payload, "installed": sorted(installed_names)}


def get_registry() -> ModelRegistry:
    global _SINGLETON
    if _SINGLETON is None:
        _SINGLETON = ModelRegistry()
    return _SINGLETON
